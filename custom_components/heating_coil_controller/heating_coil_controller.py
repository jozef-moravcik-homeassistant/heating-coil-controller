"""The Heating Coil Controller
Author: Jozef Moravcik
email: jozef.moravcik@moravcik.eu

heating_coil_controller.py

Coordinator for Heating Coil Controller.
"""
from __future__ import annotations

import logging
import dataclasses
import time
import math

from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.dispatcher import async_dispatcher_send
#from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.const import STATE_OFF, STATE_UNKNOWN, STATE_UNAVAILABLE
from .const import *
from .heating_coil_power_automation import HeatingCoilPowerAutomation
from .modbus_node import MODBUS_CMD_WRITE_MULTIPLE, MODBUS_CMD_WRITE_SINGLE
from .helpers import (
    get_all_entry_data,
    get_entry_data,
    get_modbus_node_instance,
    get_shared_data,
    get_slave_entry_ids,
)

LOGGER = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Linearizačná krivka výkonu (SSR s fázovým riadením + špirála)
# ---------------------------------------------------------------------------
# Namerané na reálnej špirále 7300 W pri Gamma = 0 a lineárnom DAC:
#   nastavený výkon (%) → reálny výkon (W)
# Nelinearita vzniká hlavne v SSR (orezávanie polvĺn na 3 fázach).
# Krivka sa invertuje (monotónna kubická interpolácia PCHIP / Fritsch-Carlson),
# takže pri Gamma = 0 je reálny výkon úmerný požadovanému výkonu
# (odchýlka voči nameraným bodom < 0,1 %, bez korekcie až 8,3 %).
_LIN_MEASURED_SET_PERCENT = (0, 10, 20, 30, 40, 50, 60, 70, 80, 90, 100)
_LIN_MEASURED_REAL_POWER_W = (0, 350, 880, 1610, 2580, 3600, 4660, 5380, 6050, 6700, 7300)


def _pchip_slopes(xs: tuple[float, ...], ys: tuple[float, ...]) -> tuple[float, ...]:
    """Derivácie v uzloch pre monotónnu kubickú interpoláciu (Fritsch-Carlson)."""
    n = len(xs)
    h = [xs[i + 1] - xs[i] for i in range(n - 1)]
    d = [(ys[i + 1] - ys[i]) / h[i] for i in range(n - 1)]
    m = [0.0] * n
    for i in range(1, n - 1):
        if d[i - 1] * d[i] > 0:
            w1 = 2 * h[i] + h[i - 1]
            w2 = h[i] + 2 * h[i - 1]
            m[i] = (w1 + w2) / (w1 / d[i - 1] + w2 / d[i])

    def _end(h0: float, h1: float, d0: float, d1: float) -> float:
        mm = ((2 * h0 + h1) * d0 - h0 * d1) / (h0 + h1)
        if mm * d0 <= 0:
            return 0.0
        if d0 * d1 <= 0 and abs(mm) > abs(3 * d0):
            return 3 * d0
        return mm

    m[0] = _end(h[0], h[1], d[0], d[1])
    m[-1] = _end(h[-1], h[-2], d[-1], d[-2])
    return tuple(m)


# Inverzná krivka: požadovaný podiel reálneho výkonu (0..1) → riadiaca hodnota (0..1)
_LIN_REAL: tuple[float, ...] = tuple(p / _LIN_MEASURED_REAL_POWER_W[-1] for p in _LIN_MEASURED_REAL_POWER_W)
_LIN_SET: tuple[float, ...] = tuple(s / 100.0 for s in _LIN_MEASURED_SET_PERCENT)
_LIN_SLOPES: tuple[float, ...] = _pchip_slopes(_LIN_REAL, _LIN_SET)


def linearize_power_fraction(fraction: float) -> float:
    """Prevedie požadovaný podiel reálneho výkonu (0..1) na riadiacu hodnotu (0..1)
    podľa nameranej krivky SSR + špirály (monotónna, 0 → 0, 1 → 1)."""
    v = max(0.0, min(1.0, fraction))
    xs, ys, ms = _LIN_REAL, _LIN_SET, _LIN_SLOPES
    i = 0
    while i < len(xs) - 2 and v > xs[i + 1]:
        i += 1
    h = xs[i + 1] - xs[i]
    s = (v - xs[i]) / h
    s2, s3 = s * s, s * s * s
    out = (
        (2 * s3 - 3 * s2 + 1) * ys[i]
        + (s3 - 2 * s2 + s) * h * ms[i]
        + (-2 * s3 + 3 * s2) * ys[i + 1]
        + (s3 - s2) * h * ms[i + 1]
    )
    return max(0.0, min(1.0, out))


class HeatingCoilControllerInstance:

    def __init__(self) -> None:
#        self._Data = self.Data()
        self.settings = self.Settings()
        self._is_running = False
        self._immediate_update_pending = False  # požiadavka na okamžitý cyklus prišla počas behu
        self._first_cycle_done = False  # Ochrana prvého cyklu – preskočiť total power limit
        self._power_automation = HeatingCoilPowerAutomation()
        self._ramp_cancel_callback = None  # Cancel handle pre naplánovaný ramp callback
        self._last_dac_count: int | None = None  # Posledná odoslaná DAC hodnota (pre deduplikáciu)
        self._last_dac_value: float | None = None  # posledná úspešne zapísaná DAC hodnota (0-100 %), None = neznáma
        self._pending_dac_value: float | None = None  # odložené ZVÝŠENIE DAC (odošle sa až po zníženiach ostatných)
        self._pending_sensor_values: tuple[float, float] | None = None  # (%, kW) zobrazí sa až s odloženým zvýšením
        self._last_automation_output: float | None = None  # výstup stratégie (pred total power limitom) z posledného plného cyklu
        self._waiting_for_lock: bool = False  # top-level cyklus čaká na controller_lock
        self._warned_keys: set[str] = set()  # senzory/vstupy, ktorých výpadok už bol zalogovaný
        self._dac_problem: str | None = None  # posledný problém so zápisom do DAC (log len raz)
        self._last_dac_write_time: float = 0.0  # monotonic time of the last successful DAC write
        self._shutdown: bool = False  # set on unload / HA stop – controller no longer runs
        self._thermal_sensor_unavailable_since: float | None = None  # monotonic time since the thermal sensor is unusable
        self._prev_solar_w: float | None = None  # Predchádzajúca hodnota solárneho senzora [W] pre nezávislú detekciu
        self._prev_solar_w_s2: float | None = None  # Predchádzajúca hodnota solárneho senzora [W] pre Strategy 2
        self._was_enabled: bool = False  # Predchádzajúci stav enable switcha pre detekciu OFF→ON
        self._was_auto_power_control: bool | None = None  # predchádzajúci stav auto_power_control (detekcia OFF→ON)

        self.hass = None
        self._entry_id = None # Budete potrebovat ulozit entry_id aj sem
        
        # Ukladaci priestor pre stavy senzorov
        self.sensor_states = {
            ENTITY_OUTPUT_POWER_PERCENT: None,
            ENTITY_OUTPUT_POWER_KW: None,
            ENTITY_ENABLE: None,
            ENTITY_MAX_POWER: None,
            ENTITY_THERMAL_PROTECTION_ACTIVE: False,
            ENTITY_BATTERY_CHARGING_STALLED: False,
        }

        # Stav bezpečnostnej poistky – interná premenná
        self._thermal_protection_active: bool = False

        # Virtualne operacne premenne pre sensory
        self.output_power_percent = None
        self.output_power_kw = None
        self.enable = None
        self.max_power = None
        self._requested_power_percent: float = 0.0  # požadovaný výkon pred aplikáciou total power limitu
    
    @property
    def SWITCH_ENTITY_ENABLE(self) -> str | None:
        """Entity ID of the ON/OFF switch of this coil (resolved from the entity registry)."""
        if self.hass is None or self._entry_id is None:
            return None
        return er.async_get(self.hass).async_get_entity_id(
            "switch", DOMAIN, f"{self._entry_id}_{ENTITY_ENABLE}"
        )

    def close_modbus_client(self):
        """Zatvorí Modbus klienta – deleguje na referovaný Modbus Node."""
        modbus_node = self._get_modbus_node()
        if modbus_node is not None:
            modbus_node.close_modbus_client()

    def _get_modbus_node(self):
        """Vráti ModbusNodeInstance pre tento Heating Coil."""
        if self.hass is None or self._entry_id is None:
            return None
        entry_data = get_entry_data(self.hass, self._entry_id)
        modbus_node_entry_id = entry_data.get(CONF_MODBUS_NODE_ENTRY_ID, "")
        if not modbus_node_entry_id:
            return None
        return get_modbus_node_instance(self.hass, modbus_node_entry_id)

    def _get_master_instance(self):
        """Vráti inštanciu Master Heating Coil pre tento slave.

        Returns:
            HeatingCoilControllerInstance mastera alebo None ak nemá mastera.
        """
        if self.hass is None or self._entry_id is None:
            return None
        if self.settings.master_heating_coil_id == DEFAULT_MASTER_HEATING_COIL_ID:
            return None

        domain_data = get_all_entry_data(self.hass)
        master_data = domain_data.get(self.settings.master_heating_coil_id, {})
        if not isinstance(master_data, dict):
            return None
        return master_data.get("instance")

    def _get_slave_instances(self):
        """Vráti zoznam inštancií Slave Heating Coil pre tohto mastera.

        Returns:
            list[HeatingCoilControllerInstance] slave špirál (prázdny ak nemá slaves).
        """
        if self.hass is None or self._entry_id is None:
            return []

        slave_entry_ids = get_slave_entry_ids(self.hass, self._entry_id)
        if not slave_entry_ids:
            return []

        domain_data = get_all_entry_data(self.hass)
        slaves = []
        for sid in slave_entry_ids:
            sdata = domain_data.get(sid, {})
            if isinstance(sdata, dict):
                inst = sdata.get("instance")
                if inst is not None:
                    slaves.append(inst)
        return slaves


    @dataclasses.dataclass
    class Settings:
        # === Nastavenia dynamických parametrov ===

        # Základné konfiguračné parametre
        device_name: str = DEFAULT_DEVICE_NAME                          # názov zariadenia
        virtual_heating_coil: bool = DEFAULT_VIRTUAL_HEATING_COIL        # virtuálna špirála (bez Modbus komunikácie)
        grid_export_status_entity = DEFAULT_CONF_GRID_EXPORT_STATUS_ENTITY            # referencia na externu entitu stavu exportu do siete
        grid_export_status_entity_available: bool = False                              # dostupnosť entity stavu exportu do siete
        grid_export_status_value = None
        output_power_during_day_only: bool = DEFAULT_OUTPUT_POWER_DURING_DAY_ONLY  # výkon len cez deň

        # Modbus konfiguračné parametre
        modbus_connection_type: str = DEFAULT_MODBUS_CONNECTION_TYPE    # typ pripojenia: existing_node / usb / tcp / udp
        modbus_node_name: str = ""                                       # názov existujúceho Modbus nodu
        port: str = ""                                                   # USB port alebo TCP/UDP port (str kvôli USB napr. /dev/ttyUSB0)
        baudrate: int = DEFAULT_MODBUS_BAUDRATE                         # (baudrate) - len pre USB
        bytesize: int = DEFAULT_MODBUS_BYTESIZE                         # (bytesize) - len pre USB
        stopbits: int = DEFAULT_MODBUS_STOPBITS                         # (stopbits) - len pre USB
        parity: str = DEFAULT_MODBUS_PARITY                             # (parity) - len pre USB
        delay: int = DEFAULT_MODBUS_DELAY                               # (delay) - len pre USB
        message_wait_millisecond: int = DEFAULT_MODBUS_MESSAGE_WAIT     # (message_wait_millisecond)
        timeout: float = DEFAULT_MODBUS_TIMEOUT                         # (timeout) – sekundy, povolené desatinné
        host: str = ""                                                   # (host) - len pre TCP/UDP
        modbus_device_id: int = DEFAULT_MODBUS_DEVICE_ID              # Modbus Device ID (1-254)
        dac_output_port_id: int = DEFAULT_DAC_OUTPUT_PORT_ID           # ID portu analógového výstupu (1-32)
        dac_output_type: str = DEFAULT_DAC_OUTPUT_TYPE                 # Typ analógového výstupu
        minimum_power_point: int = DEFAULT_MINIMUM_POWER_POINT         # Bod minimálneho (štartovacieho) výkonu pri 1 % [%]
        maximum_power_point: int = DEFAULT_MAXIMUM_POWER_POINT         # Bod maximálneho výkonu [%]
        gamma: int = DEFAULT_GAMMA                                   # Gamma [%]
        heating_coil_power: float = DEFAULT_HEATING_COIL_POWER         # Výkon špirály [kW]
        heating_coil_total_power: float = DEFAULT_HEATING_COIL_TOTAL_POWER  # Súčtový limit výkonu [kW] – zdieľaný
        # Power control strategy
        power_control_strategy: str = DEFAULT_POWER_CONTROL_STRATEGY
        # Master heating coil
        master_heating_coil_id: str = DEFAULT_MASTER_HEATING_COIL_ID
        # Solar sensor
        solar_sensor_entity: str = DEFAULT_SOLAR_SENSOR_ENTITY
        solar_sensor_entity_available: bool = False
        solar_sensor_unit: str = DEFAULT_SENSOR_UNIT
        maximum_solar_radiation_value: float = DEFAULT_MAXIMUM_SOLAR_RADIATION_VALUE  # vždy vo W (prepočítané z kW ak treba)
        solar_radiation_value_percent: float = 0.0  # aktuálna hodnota solárneho senzora v % voči maximu
        solar_sensor_attenuation: int = DEFAULT_SOLAR_SENSOR_ATTENUATION
        solar_sensor_ramp_up_power_step: int = DEFAULT_SOLAR_SENSOR_RAMP_UP_POWER_STEP
        solar_sensor_ramp_up_power_cycle: int = DEFAULT_SOLAR_SENSOR_RAMP_UP_POWER_CYCLE
        solar_sensor_ramp_down_power_step: int = DEFAULT_SOLAR_SENSOR_RAMP_DOWN_POWER_STEP
        solar_sensor_ramp_down_power_cycle: int = DEFAULT_SOLAR_SENSOR_RAMP_DOWN_POWER_CYCLE
        # PV power
        pv_power_entity: str = DEFAULT_PV_POWER_ENTITY
        pv_power_entity_available: bool = False
        pv_power_unit: str = DEFAULT_SENSOR_UNIT
        pv_power_max_power: float = DEFAULT_PV_POWER_MAX_POWER  # vždy vo W (prepočítané z kW ak treba)
        pv_power_max_power_percent: float = 0.0  # aktuálna hodnota PV výkonu v % voči maximu
        pv_power_ratio: int = DEFAULT_PV_POWER_RATIO
        pv_power_ramp_up_power_step: int = DEFAULT_PV_POWER_RAMP_UP_POWER_STEP
        pv_power_ramp_up_power_cycle: int = DEFAULT_PV_POWER_RAMP_UP_POWER_CYCLE
        pv_power_ramp_down_power_step: int = DEFAULT_PV_POWER_RAMP_DOWN_POWER_STEP
        pv_power_ramp_down_power_cycle: int = DEFAULT_PV_POWER_RAMP_DOWN_POWER_CYCLE
        # Power grid
        power_grid_entity: str = DEFAULT_POWER_GRID_ENTITY
        power_grid_entity_available: bool = False
        power_grid_unit: str = DEFAULT_SENSOR_UNIT
        power_grid_value_w: float = 0.0  # aktuálna hodnota z elektromera vo W (kladná=export, záporná=import)
        power_grid_dead_zone_w: int = DEFAULT_POWER_GRID_DEAD_ZONE_W  # mŕtva zóna [W]
        power_grid_offset_w: int = DEFAULT_POWER_GRID_OFFSET_W  # offset [W]
        power_grid_offset_export_limit_w: int = DEFAULT_POWER_GRID_OFFSET_EXPORT_LIMIT_W  # offset pre export limit [W]
        power_grid_ramp_up_power_step: int = DEFAULT_POWER_GRID_RAMP_UP_POWER_STEP
        power_grid_ramp_up_power_cycle: int = DEFAULT_POWER_GRID_RAMP_UP_POWER_CYCLE
        power_grid_ramp_down_power_step: int = DEFAULT_POWER_GRID_RAMP_DOWN_POWER_STEP
        power_grid_ramp_down_power_cycle: int = DEFAULT_POWER_GRID_RAMP_DOWN_POWER_CYCLE
        # Battery power
        battery_power_entity: str = DEFAULT_BATTERY_POWER_ENTITY
        battery_power_entity_available: bool = False
        battery_power_unit: str = DEFAULT_SENSOR_UNIT
        battery_power_value_w: float = 0.0  # aktuálna hodnota z batérie vo W (kladná=nabíjanie, záporná=vybíjanie)
        battery_power_dead_zone_w: int = DEFAULT_BATTERY_POWER_DEAD_ZONE_W
        battery_power_offset_w: int = DEFAULT_BATTERY_POWER_OFFSET_W
        battery_power_ramp_up_power_step: int = DEFAULT_BATTERY_POWER_RAMP_UP_POWER_STEP
        battery_power_ramp_up_power_cycle: int = DEFAULT_BATTERY_POWER_RAMP_UP_POWER_CYCLE
        battery_power_ramp_down_power_step: int = DEFAULT_BATTERY_POWER_RAMP_DOWN_POWER_STEP
        battery_power_ramp_down_power_cycle: int = DEFAULT_BATTERY_POWER_RAMP_DOWN_POWER_CYCLE


        # Strategy 1 (synchronous variant of Strategy 2 – no per-ramp cycles)
        strategy_1_ramp_up_fast_power_step: int = DEFAULT_STRATEGY_1_RAMP_UP_FAST_POWER_STEP
        strategy_1_ramp_up_slow_power_step: int = DEFAULT_STRATEGY_1_RAMP_UP_SLOW_POWER_STEP
        strategy_1_ramp_down_fast_power_step: int = DEFAULT_STRATEGY_1_RAMP_DOWN_FAST_POWER_STEP
        strategy_1_ramp_down_slow_power_step: int = DEFAULT_STRATEGY_1_RAMP_DOWN_SLOW_POWER_STEP
        strategy_1_power_grid_ramp_up_fast_threshold: int = DEFAULT_STRATEGY_1_POWER_GRID_RAMP_UP_FAST_THRESHOLD
        strategy_1_power_grid_ramp_down_fast_threshold: int = DEFAULT_STRATEGY_1_POWER_GRID_RAMP_DOWN_FAST_THRESHOLD
        strategy_1_battery_ramp_up_fast_threshold: int = DEFAULT_STRATEGY_1_BATTERY_RAMP_UP_FAST_THRESHOLD
        strategy_1_battery_ramp_down_fast_threshold: int = DEFAULT_STRATEGY_1_BATTERY_RAMP_DOWN_FAST_THRESHOLD
        strategy_1_solar_sensor_ramp_down_fast_threshold: int = DEFAULT_STRATEGY_1_SOLAR_SENSOR_RAMP_DOWN_FAST_THRESHOLD
        # Strategy 1 – part 1
        strategy_1_grid_export_status_entity: str = DEFAULT_STRATEGY_1_GRID_EXPORT_STATUS_ENTITY
        strategy_1_grid_export_status_entity_available: bool = False
        strategy_1_grid_export_status_value = None
        strategy_1_power_grid_entity: str = DEFAULT_STRATEGY_1_POWER_GRID_ENTITY
        strategy_1_power_grid_entity_available: bool = False
        strategy_1_power_grid_unit: str = DEFAULT_STRATEGY_1_POWER_GRID_UNIT
        strategy_1_power_grid_value_w: float = 0.0
        strategy_1_power_grid_dead_zone_w: int = DEFAULT_STRATEGY_1_POWER_GRID_DEAD_ZONE_W
        strategy_1_power_grid_offset_w: int = DEFAULT_STRATEGY_1_POWER_GRID_OFFSET_W
        strategy_1_power_grid_offset_export_limit_w: int = DEFAULT_STRATEGY_1_POWER_GRID_OFFSET_EXPORT_LIMIT_W
        strategy_1_battery_charging_enablement_state: str = DEFAULT_STRATEGY_1_BATTERY_CHARGING_ENABLEMENT_STATE
        strategy_1_battery_charging_enablement_state_available: bool = False
        strategy_1_battery_charging_enablement_state_value: str | None = None
        strategy_1_battery_state_of_charge: str = DEFAULT_STRATEGY_1_BATTERY_STATE_OF_CHARGE
        strategy_1_battery_state_of_charge_available: bool = False
        strategy_1_battery_state_of_charge_value: float = 0.0
        strategy_1_battery_max_charge_current_entity: str = DEFAULT_STRATEGY_1_BATTERY_MAX_CHARGE_CURRENT_ENTITY
        strategy_1_battery_max_charge_current_entity_available: bool = False
        strategy_1_battery_max_charge_current_value_a: float = 0.0
        strategy_1_battery_charge_current_limit_entity: str = DEFAULT_STRATEGY_1_BATTERY_CHARGE_CURRENT_LIMIT_ENTITY
        strategy_1_battery_charge_current_limit_entity_available: bool = False
        strategy_1_battery_charge_current_limit_value_a: float = 0.0
        strategy_1_battery_voltage_entity: str = DEFAULT_STRATEGY_1_BATTERY_VOLTAGE_ENTITY
        strategy_1_battery_voltage_entity_available: bool = False
        strategy_1_battery_voltage_value_v: float = 0.0
        strategy_1_battery_max_power_w: float = -1.0
        strategy_1_battery_power_entity: str = DEFAULT_STRATEGY_1_BATTERY_POWER_ENTITY
        strategy_1_battery_power_entity_available: bool = False
        strategy_1_battery_power_unit: str = DEFAULT_STRATEGY_1_BATTERY_POWER_UNIT
        strategy_1_battery_power_value_w: float = 0.0
        strategy_1_battery_power_dead_zone_w: int = DEFAULT_STRATEGY_1_BATTERY_POWER_DEAD_ZONE_W
        strategy_1_battery_power_dead_zone_idle_w: int = DEFAULT_STRATEGY_1_BATTERY_POWER_DEAD_ZONE_IDLE_W
        strategy_1_battery_power_offset_w: int = DEFAULT_STRATEGY_1_BATTERY_POWER_OFFSET_W
        strategy_1_battery_stall_threshold_w: int = DEFAULT_STRATEGY_1_BATTERY_STALL_THRESHOLD_W
        strategy_1_battery_stall_duration_s: int = DEFAULT_STRATEGY_1_BATTERY_STALL_DURATION_S
        only_use_power_above_export_limit: bool = False
        strategy_1_solar_sensor_entity: str = DEFAULT_STRATEGY_1_SOLAR_SENSOR_ENTITY
        strategy_1_solar_sensor_entity_available: bool = False
        strategy_1_solar_sensor_unit: str = DEFAULT_STRATEGY_1_SOLAR_SENSOR_UNIT
        strategy_1_maximum_solar_radiation_value: float = DEFAULT_STRATEGY_1_MAXIMUM_SOLAR_RADIATION_VALUE
        strategy_1_solar_radiation_value_percent: float = 0.0
        strategy_1_solar_sensor_value_w: float = 0.0
        strategy_1_solar_sensor_attenuation: int = DEFAULT_STRATEGY_1_SOLAR_SENSOR_ATTENUATION

        # Thermal protection (safety fuse)
        thermal_protection_sensor_entity: str = DEFAULT_THERMAL_PROTECTION_SENSOR_ENTITY
        thermal_protection_max_temp: int = DEFAULT_THERMAL_PROTECTION_MAX_TEMP

        # ---------------------------------------------------------------
        # Strategy 2 – Grid + Solar (bez batérie)
        # ---------------------------------------------------------------
        strategy_2_grid_export_status_entity: str = DEFAULT_STRATEGY_2_GRID_EXPORT_STATUS_ENTITY
        strategy_2_grid_export_status_entity_available: bool = False
        strategy_2_grid_export_status_value: str | None = None

        strategy_2_power_grid_entity: str = DEFAULT_STRATEGY_2_POWER_GRID_ENTITY
        strategy_2_power_grid_unit: str = DEFAULT_STRATEGY_2_POWER_GRID_UNIT
        strategy_2_power_grid_entity_available: bool = False
        strategy_2_power_grid_value_w: float = 0.0
        strategy_2_power_grid_dead_zone_w: int = DEFAULT_STRATEGY_2_POWER_GRID_DEAD_ZONE_W
        strategy_2_power_grid_offset_w: int = DEFAULT_STRATEGY_2_POWER_GRID_OFFSET_W
        strategy_2_power_grid_offset_export_limit_w: int = DEFAULT_STRATEGY_2_POWER_GRID_OFFSET_EXPORT_LIMIT_W

        strategy_2_solar_sensor_entity: str = DEFAULT_STRATEGY_2_SOLAR_SENSOR_ENTITY
        strategy_2_solar_sensor_entity_available: bool = False
        strategy_2_solar_sensor_unit: str = DEFAULT_STRATEGY_2_SOLAR_SENSOR_UNIT
        strategy_2_maximum_solar_radiation_value: float = DEFAULT_STRATEGY_2_MAXIMUM_SOLAR_RADIATION_VALUE
        strategy_2_solar_radiation_value_percent: float = 0.0
        strategy_2_solar_sensor_value_w: float = 0.0
        strategy_2_solar_sensor_attenuation: int = DEFAULT_STRATEGY_2_SOLAR_SENSOR_ATTENUATION

        strategy_2_ramp_up_fast_power_step: int = DEFAULT_STRATEGY_2_RAMP_UP_FAST_POWER_STEP
        strategy_2_ramp_up_slow_power_step: int = DEFAULT_STRATEGY_2_RAMP_UP_SLOW_POWER_STEP
        strategy_2_ramp_down_fast_power_step: int = DEFAULT_STRATEGY_2_RAMP_DOWN_FAST_POWER_STEP
        strategy_2_ramp_down_slow_power_step: int = DEFAULT_STRATEGY_2_RAMP_DOWN_SLOW_POWER_STEP
        strategy_2_power_grid_ramp_up_fast_threshold: int = DEFAULT_STRATEGY_2_POWER_GRID_RAMP_UP_FAST_THRESHOLD
        strategy_2_power_grid_ramp_down_fast_threshold: int = DEFAULT_STRATEGY_2_POWER_GRID_RAMP_DOWN_FAST_THRESHOLD
        strategy_2_solar_sensor_ramp_down_fast_threshold: int = DEFAULT_STRATEGY_2_SOLAR_SENSOR_RAMP_DOWN_FAST_THRESHOLD


# ******************************************************************************************
# ********************** Heating Coil Controller - Controller *********************************
# ******************************************************************************************

    async def my_controller(self, _notify_others: bool = True):
        """Main My Controller logic.

        Hodnota pre DAC sa v cykle neodosiela hneď, ale uloží do _pending_dac_value.
        Top-level cyklus (_notify_others=True) po prepočte všetkých špirál odošle všetky
        čakajúce zápisy naraz (_commit_dac_writes): najprv zníženia, potom zvýšenia,
        súvislé registre jedného DAC jedným paketom 0x10 (ak je povolený multiple_register).

        Args:
            _notify_others: True = top-level cyklus (plné vyhodnotenie stratégie, notifikácia
                ostatných a odoslanie zápisov do DAC); False = prepočet na podnet inej špirály
        """
        LOGGER.debug("=== MY CONTROLLER - START ===")

        if self._shutdown:
            LOGGER.debug("Controller is shut down, skipping cycle")
            return

        # Mode: single - prevent concurrent runs for this instance
        # _is_running je True aj počas ČAKANIA na controller_lock – inak by sa pri pomalej
        # Modbus komunikácii každý periodický tick zaradil do fronty na lock a cykly by sa
        # hromadili (zmena výkonu by sa prejavila až po desiatkach sekúnd).
        # Výnimka: notifikácia z inej špirály (ktorá drží controller_lock) sa vykoná aj vtedy,
        # keď vlastný top-level cyklus tejto špirály len ČAKÁ na lock – inak by táto špirála
        # neznížila výkon a súčtový limit by sa krátkodobo prekročil.
        if self._is_running and (_notify_others or not self._waiting_for_lock):
            LOGGER.debug("Already running or waiting for controller lock, skipping this cycle")
            return

        self._is_running = True

        # Domain-level lock – serializuje beh naprieč všetkými Heating Coil inštanciami
        # Acquiruje sa len pri top-level volaní, nie pri vnútornom volaní z _notify_other_coils
        controller_lock = None
        if _notify_others:
            shared = get_shared_data(self.hass)
            controller_lock = shared.get("controller_lock")
            if controller_lock is not None:
                self._waiting_for_lock = True
                try:
                    await controller_lock.acquire()
                except BaseException:
                    # Zrušenie počas čakania na lock – lock nebol získaný
                    self._waiting_for_lock = False
                    self._is_running = False
                    raise
                self._waiting_for_lock = False

        if self._shutdown:
            LOGGER.debug("Controller shut down while waiting for lock, skipping cycle")
            self._is_running = False
            if controller_lock is not None and controller_lock.locked():
                controller_lock.release()
            return

# ******************************************************************************************
# ********************** LOAD CONFIGURATION ************************************************
# ******************************************************************************************

        try:
            LOGGER.debug("Cycle started")

        # Get INTERNAL ENTITIES states (Internal Entities created by this integration, Entity IDs are generated from entity names, not unique_ids)
            try:
                
                entry_data = get_entry_data(self.hass, self._entry_id)
                switches = entry_data.get("switches", {})
                numbers  = entry_data.get("numbers", {})

                switch_enable = switches.get(ENTITY_ENABLE)
                switch_export = switches.get(ENTITY_ONLY_USE_POWER_ABOVE_EXPORT_LIMIT)
                switch_auto_power_control = switches.get(ENTITY_AUTO_POWER_CONTROL)
                number_max_power = numbers.get(ENTITY_MAX_POWER)

                if switch_enable is None or number_max_power is None:
                    LOGGER.warning(
                        "Internal entities not yet ready (enable=%s, max_power=%s), skipping cycle",
                        switch_enable, number_max_power,
                    )
                    return

                self.enable = switch_enable.is_on
                self.settings.only_use_power_above_export_limit = (
                    switch_export.is_on if switch_export is not None else False
                )
                if number_max_power.native_value is None:
                    LOGGER.debug("max_power entity value is None, skipping cycle")
                    return
                self.max_power = float(number_max_power.native_value)

                # Ak je auto_power_control vypnutý, riadiť výkon len manuálne
                # bez ohľadu na stratégiu v konfigurácii – platí len pre tento cyklus
                auto_power_control_on = switch_auto_power_control.is_on if switch_auto_power_control is not None else True
                effective_strategy = self.settings.power_control_strategy
                if not auto_power_control_on:
                    effective_strategy = POWER_CONTROL_STRATEGY_MANUAL
                    LOGGER.debug("auto_power_control OFF – overriding strategy to MANUAL for this cycle")

                LOGGER.debug("Internal Entity States: self.enable=%s, self.max_power=%s, auto_power_control=%s, effective_strategy=%s",
                            self.enable, self.max_power, auto_power_control_on, effective_strategy)

            except Exception as e:
                LOGGER.error("Failed to load entities created by this integration. Error details: %s", e)
                return

        # Prechod auto_power_control OFF → ON (návrat z manuálneho režimu): stratégia sa
        # rozbehne od 0 % – nie od manuálnej hodnoty (napr. 100 %), ktorú by inak musela
        # postupne znižovať (zbytočné vybíjanie batérie / odber zo siete)
            if auto_power_control_on and self._was_auto_power_control is False:
                self._power_automation.sync_output(0.0)
                self._last_automation_output = 0.0
                LOGGER.debug("auto_power_control switched ON – resetting ramp to 0%%")
            self._was_auto_power_control = auto_power_control_on

        # Ak je špirála vypnutá, preskočiť celý algoritmus
        # Platí aj pri notifikácii z inej špirály (_notify_others=False) – vypnutá špirála
        # nemá čo prepočítavať. DAC=0 sa reálne odošle len raz: _send_dac_value preskočí
        # zápis, ak už bola 0 úspešne zapísaná (a znova ju pošle až po DAC_REFRESH_INTERVAL).
            if not self.enable:
                was_enabled = self._was_enabled
                self._requested_power_percent = 0.0
                self._power_automation.sync_output(0.0)
                # Posledná požiadavka stratégie už neplatí – po opätovnom zapnutí sa
                # výkon musí rozbiehať od 0 %, nie od hodnoty spred vypnutia
                self._last_automation_output = 0.0
                if self.settings.virtual_heating_coil:
                    self.sensor_states[ENTITY_OUTPUT_POWER_PERCENT] = 0.0
                    self.sensor_states[ENTITY_OUTPUT_POWER_KW] = 0.0
                else:
                    # DAC=0 je zníženie – odošle sa v prvej fáze _commit_dac_writes;
                    # senzory ukážu 0 až v okamihu skutočného zápisu do DAC
                    self._pending_dac_value = 0.0
                    self._pending_sensor_values = (0.0, 0.0)
                self._was_enabled = False
                # Práve vypnutá špirála: uvoľnený výkon hneď a konzistentne prerozdeliť
                # medzi ostatné špirály (nie postupne v ich nezávislých periodických cykloch)
                if _notify_others and was_enabled:
                    await self._notify_other_coils()
                if _notify_others:
                    await self._commit_dac_writes()
                LOGGER.debug("Coil disabled, skipping algorithm")
                return

        # Detekcia prechodu OFF → ON: resetovať internú rampu na 0
            if self.enable and not self._was_enabled:
                self._power_automation.sync_output(0.0)
                # Aj prepočet na podnet inej špirály (pred vlastným cyklom) musí začať od 0 %
                self._last_automation_output = 0.0
                LOGGER.debug("Coil just enabled, resetting ramp to 0%%")
            self._was_enabled = self.enable

        # Dynamické nastavenie heating_coil_power pre Master špirály (súčet výkonov Slave špirál)
        # + jednosmerná synchronizácia output_power_during_day_only z Master na Slave
            slave_instances = self._get_slave_instances()
            if slave_instances:
                # Master: heating_coil_power = súčet Slave heating_coil_power
                sum_slave_power = sum(s.settings.heating_coil_power for s in slave_instances)
                if sum_slave_power > 0:
                    self.settings.heating_coil_power = sum_slave_power
                    LOGGER.debug(
                        "Master: heating_coil_power dynamically set to %.1f kW (sum of %d slaves)",
                        sum_slave_power, len(slave_instances),
                    )

                # Synchronizácia output_power_during_day_only z Master na Slave
                for slave in slave_instances:
                    if slave.settings.output_power_during_day_only != self.settings.output_power_during_day_only:
                        slave.settings.output_power_during_day_only = self.settings.output_power_during_day_only
                        LOGGER.debug(
                            "Master→Slave sync: output_power_during_day_only = %s",
                            self.settings.output_power_during_day_only,
                        )

        # Get EXTERNAL ENTITIES states (External Entities defined by user in the configuration of this integration)
        # Používa _get_sensor_value() ktorý preferuje priemerované hodnoty z debounce periódy

        # **** Get grid export status entity **************************************************************
            try:
                if self.settings.grid_export_status_entity:
                    val = self._get_sensor_value(self.settings.grid_export_status_entity)
                    if val is not None:
                        self.settings.grid_export_status_entity_available = True
                        self._clear_warning(self.settings.grid_export_status_entity)
                        self.settings.grid_export_status_value = str(val) if not isinstance(val, str) else val
                        LOGGER.debug("Grid export status value = %s", self.settings.grid_export_status_value)
                    else:
                        self._warn_once(self.settings.grid_export_status_entity, "Sensor %s is not available!", self.settings.grid_export_status_entity)
                        self.settings.grid_export_status_entity_available = False
                        self.settings.grid_export_status_value = None
                else:
                    self.settings.grid_export_status_entity_available = False
                    self.settings.grid_export_status_value = None

            except (ValueError, TypeError) as e:
                self._warn_once(self.settings.grid_export_status_entity, "Could not convert grid_export_status sensor: %s", e)
                self.settings.grid_export_status_entity_available = False
                self.settings.grid_export_status_value = None

        # **** Get solar sensor entity ****************************************************************
            try:
                if self.settings.solar_sensor_entity:
                    val = self._get_sensor_value(self.settings.solar_sensor_entity)
                    if val is not None and isinstance(val, (int, float)):
                        self.settings.solar_sensor_entity_available = True
                        self._clear_warning(self.settings.solar_sensor_entity)
                        solar_value_raw = float(val)
                        if self.settings.solar_sensor_unit == "kW":
                            solar_value_w = solar_value_raw * 1000
                        else:
                            solar_value_w = solar_value_raw
                        if self.settings.maximum_solar_radiation_value > 0:
                            self.settings.solar_radiation_value_percent = max(0.0, min(100.0, round(
                                (solar_value_w / self.settings.maximum_solar_radiation_value) * 100, 2
                            )))
                        else:
                            self.settings.solar_radiation_value_percent = 0.0
                        LOGGER.debug("Solar sensor: raw=%.2f, value_w=%.1f, percent=%.2f%%",
                                    solar_value_raw, solar_value_w, self.settings.solar_radiation_value_percent)
                    else:
                        self._warn_once(self.settings.solar_sensor_entity, "Sensor %s is not available!", self.settings.solar_sensor_entity)
                        self.settings.solar_sensor_entity_available = False
                        self.settings.solar_radiation_value_percent = 0.0
                else:
                    self.settings.solar_sensor_entity_available = False
                    self.settings.solar_radiation_value_percent = 0.0

            except (ValueError, TypeError) as e:
                self._warn_once(self.settings.solar_sensor_entity, "Could not check solar_sensor_entity: %s", e)
                self.settings.solar_sensor_entity_available = False
                self.settings.solar_radiation_value_percent = 0.0

        # **** Get PV power entity ********************************************************************
            try:
                if self.settings.pv_power_entity:
                    val = self._get_sensor_value(self.settings.pv_power_entity)
                    if val is not None and isinstance(val, (int, float)):
                        self.settings.pv_power_entity_available = True
                        self._clear_warning(self.settings.pv_power_entity)
                        pv_value_raw = float(val)
                        if self.settings.pv_power_unit == "kW":
                            pv_value_w = pv_value_raw * 1000
                        else:
                            pv_value_w = pv_value_raw
                        if self.settings.pv_power_max_power > 0:
                            self.settings.pv_power_max_power_percent = max(0.0, min(100.0, round(
                                (pv_value_w / self.settings.pv_power_max_power) * 100, 2
                            )))
                        else:
                            self.settings.pv_power_max_power_percent = 0.0
                        LOGGER.debug("PV power: raw=%.2f, value_w=%.1f, percent=%.2f%%",
                                    pv_value_raw, pv_value_w, self.settings.pv_power_max_power_percent)
                    else:
                        self._warn_once(self.settings.pv_power_entity, "Sensor %s is not available!", self.settings.pv_power_entity)
                        self.settings.pv_power_entity_available = False
                        self.settings.pv_power_max_power_percent = 0.0
                else:
                    self.settings.pv_power_entity_available = False
                    self.settings.pv_power_max_power_percent = 0.0

            except (ValueError, TypeError) as e:
                self._warn_once(self.settings.pv_power_entity, "Could not check pv_power_entity: %s", e)
                self.settings.pv_power_entity_available = False
                self.settings.pv_power_max_power_percent = 0.0

        # **** Get power grid entity ******************************************************************
            try:
                if self.settings.power_grid_entity:
                    val = self._get_sensor_value(self.settings.power_grid_entity)
                    if val is not None and isinstance(val, (int, float)):
                        self.settings.power_grid_entity_available = True
                        self._clear_warning(self.settings.power_grid_entity)
                        power_grid_raw = float(val)
                        if self.settings.power_grid_unit == "kW":
                            self.settings.power_grid_value_w = power_grid_raw * 1000
                        else:
                            self.settings.power_grid_value_w = power_grid_raw
                        LOGGER.debug("Power grid: raw=%.2f, value_w=%.1f",
                                    power_grid_raw, self.settings.power_grid_value_w)
                    else:
                        self._warn_once(self.settings.power_grid_entity, "Sensor %s is not available!", self.settings.power_grid_entity)
                        self.settings.power_grid_entity_available = False
                        self.settings.power_grid_value_w = 0.0
                else:
                    self.settings.power_grid_entity_available = False
                    self.settings.power_grid_value_w = 0.0

            except (ValueError, TypeError) as e:
                self._warn_once(self.settings.power_grid_entity, "Could not check power_grid_entity: %s", e)
                self.settings.power_grid_entity_available = False
                self.settings.power_grid_value_w = 0.0

        # **** Get battery power entity ***************************************************************
            try:
                if self.settings.battery_power_entity:
                    val = self._get_sensor_value(self.settings.battery_power_entity)
                    if val is not None and isinstance(val, (int, float)):
                        self.settings.battery_power_entity_available = True
                        self._clear_warning(self.settings.battery_power_entity)
                        battery_power_raw = float(val)
                        if self.settings.battery_power_unit == "kW":
                            self.settings.battery_power_value_w = battery_power_raw * 1000
                        else:
                            self.settings.battery_power_value_w = battery_power_raw
                        LOGGER.debug("Battery power: raw=%.2f, value_w=%.1f",
                                    battery_power_raw, self.settings.battery_power_value_w)
                    else:
                        self._warn_once(self.settings.battery_power_entity, "Sensor %s is not available!", self.settings.battery_power_entity)
                        self.settings.battery_power_entity_available = False
                        self.settings.battery_power_value_w = 0.0
                else:
                    self.settings.battery_power_entity_available = False
                    self.settings.battery_power_value_w = 0.0

            except (ValueError, TypeError) as e:
                self._warn_once(self.settings.battery_power_entity, "Could not check battery_power_entity: %s", e)
                self.settings.battery_power_entity_available = False
                self.settings.battery_power_value_w = 0.0


        # **** Get Strategy 1 sensor entities (ak je aktívna Strategy 1) ****
            if self.settings.power_control_strategy == POWER_CONTROL_STRATEGY_1:
                try:
                    # Grid export status
                    if self.settings.strategy_1_grid_export_status_entity:
                        val = self._get_sensor_value(self.settings.strategy_1_grid_export_status_entity)
                        if val is not None:
                            self.settings.strategy_1_grid_export_status_entity_available = True
                            self._clear_warning(self.settings.strategy_1_grid_export_status_entity)
                            self.settings.strategy_1_grid_export_status_value = str(val) if not isinstance(val, str) else val
                        else:
                            self._warn_once(self.settings.strategy_1_grid_export_status_entity, "Strategy 1 grid export status entity %s is not available", self.settings.strategy_1_grid_export_status_entity)
                            self.settings.strategy_1_grid_export_status_entity_available = False
                            self.settings.strategy_1_grid_export_status_value = None
                    else:
                        self.settings.strategy_1_grid_export_status_entity_available = False
                        self.settings.strategy_1_grid_export_status_value = None

                    # Solar sensor
                    if self.settings.strategy_1_solar_sensor_entity:
                        val = self._get_sensor_value(self.settings.strategy_1_solar_sensor_entity)
                        if val is not None and isinstance(val, (int, float)):
                            self.settings.strategy_1_solar_sensor_entity_available = True
                            self._clear_warning(self.settings.strategy_1_solar_sensor_entity)
                            s1_solar_raw = float(val)
                            s1_solar_w = s1_solar_raw * 1000 if self.settings.strategy_1_solar_sensor_unit == "kW" else s1_solar_raw
                            self.settings.strategy_1_solar_sensor_value_w = s1_solar_w
                            if self.settings.strategy_1_maximum_solar_radiation_value > 0:
                                self.settings.strategy_1_solar_radiation_value_percent = max(0.0, min(100.0, round(
                                    (s1_solar_w / self.settings.strategy_1_maximum_solar_radiation_value) * 100, 2)))
                            else:
                                self.settings.strategy_1_solar_radiation_value_percent = 0.0
                        else:
                            self._warn_once(self.settings.strategy_1_solar_sensor_entity, "Strategy 1 solar sensor %s is not available", self.settings.strategy_1_solar_sensor_entity)
                            self.settings.strategy_1_solar_sensor_entity_available = False
                            self.settings.strategy_1_solar_radiation_value_percent = 0.0
                            self.settings.strategy_1_solar_sensor_value_w = 0.0
                    else:
                        self.settings.strategy_1_solar_sensor_entity_available = False
                        self.settings.strategy_1_solar_radiation_value_percent = 0.0
                        self.settings.strategy_1_solar_sensor_value_w = 0.0

                    # Power grid
                    if self.settings.strategy_1_power_grid_entity:
                        val = self._get_sensor_value(self.settings.strategy_1_power_grid_entity)
                        if val is not None and isinstance(val, (int, float)):
                            self.settings.strategy_1_power_grid_entity_available = True
                            self._clear_warning(self.settings.strategy_1_power_grid_entity)
                            s1_grid_raw = float(val)
                            self.settings.strategy_1_power_grid_value_w = s1_grid_raw * 1000 if self.settings.strategy_1_power_grid_unit == "kW" else s1_grid_raw
                        else:
                            self._warn_once(self.settings.strategy_1_power_grid_entity, "Strategy 1 power grid sensor %s is not available", self.settings.strategy_1_power_grid_entity)
                            self.settings.strategy_1_power_grid_entity_available = False
                            self.settings.strategy_1_power_grid_value_w = 0.0
                    else:
                        self.settings.strategy_1_power_grid_entity_available = False
                        self.settings.strategy_1_power_grid_value_w = 0.0

                    # Battery charging enablement state (ON/OFF)
                    if self.settings.strategy_1_battery_charging_enablement_state:
                        val = self._get_sensor_value(self.settings.strategy_1_battery_charging_enablement_state)
                        if val is not None:
                            self.settings.strategy_1_battery_charging_enablement_state_available = True
                            self._clear_warning(self.settings.strategy_1_battery_charging_enablement_state)
                            self.settings.strategy_1_battery_charging_enablement_state_value = str(val) if not isinstance(val, str) else val
                        else:
                            self.settings.strategy_1_battery_charging_enablement_state_available = False
                            self.settings.strategy_1_battery_charging_enablement_state_value = None
                    else:
                        self.settings.strategy_1_battery_charging_enablement_state_available = False
                        self.settings.strategy_1_battery_charging_enablement_state_value = None

                    # Battery State of Charge (SOC) 0-100
                    if self.settings.strategy_1_battery_state_of_charge:
                        val = self._get_sensor_value(self.settings.strategy_1_battery_state_of_charge)
                        if val is not None and isinstance(val, (int, float)):
                            self.settings.strategy_1_battery_state_of_charge_available = True
                            self._clear_warning(self.settings.strategy_1_battery_state_of_charge)
                            self.settings.strategy_1_battery_state_of_charge_value = max(0.0, min(100.0, float(val)))
                        else:
                            self.settings.strategy_1_battery_state_of_charge_available = False
                            self.settings.strategy_1_battery_state_of_charge_value = 0.0
                    else:
                        self.settings.strategy_1_battery_state_of_charge_available = False
                        self.settings.strategy_1_battery_state_of_charge_value = 0.0

                    # Battery maximum charge current [A]
                    if self.settings.strategy_1_battery_max_charge_current_entity:
                        val = self._get_sensor_value(self.settings.strategy_1_battery_max_charge_current_entity)
                        if val is not None and isinstance(val, (int, float)):
                            self.settings.strategy_1_battery_max_charge_current_entity_available = True
                            self._clear_warning(self.settings.strategy_1_battery_max_charge_current_entity)
                            self.settings.strategy_1_battery_max_charge_current_value_a = float(val)
                        else:
                            self._warn_once(self.settings.strategy_1_battery_max_charge_current_entity, "Strategy 1 battery max charge current sensor %s is not available", self.settings.strategy_1_battery_max_charge_current_entity)
                            self.settings.strategy_1_battery_max_charge_current_entity_available = False
                            self.settings.strategy_1_battery_max_charge_current_value_a = 0.0
                    else:
                        self.settings.strategy_1_battery_max_charge_current_entity_available = False
                        self.settings.strategy_1_battery_max_charge_current_value_a = 0.0

                    # Dodatočný (nezávislý) obmedzovač nabíjacieho prúdu v meniči [A] – voliteľný.
                    # Ak nie je nastavený (prázdny reťazec), entity_available zostane False a pri
                    # výpočte battery_max_power_w sa to berie ako "žiadny ďalší limit" (nie ako
                    # nedostupnosť vstupu – pozri if/else nižšie).
                    if self.settings.strategy_1_battery_charge_current_limit_entity:
                        val = self._get_sensor_value(self.settings.strategy_1_battery_charge_current_limit_entity)
                        if val is not None and isinstance(val, (int, float)):
                            self.settings.strategy_1_battery_charge_current_limit_entity_available = True
                            self._clear_warning(self.settings.strategy_1_battery_charge_current_limit_entity)
                            self.settings.strategy_1_battery_charge_current_limit_value_a = float(val)
                        else:
                            self._warn_once(self.settings.strategy_1_battery_charge_current_limit_entity, "Strategy 1 battery charge current limit sensor %s is not available", self.settings.strategy_1_battery_charge_current_limit_entity)
                            self.settings.strategy_1_battery_charge_current_limit_entity_available = False
                            self.settings.strategy_1_battery_charge_current_limit_value_a = 0.0
                    else:
                        self.settings.strategy_1_battery_charge_current_limit_entity_available = False
                        self.settings.strategy_1_battery_charge_current_limit_value_a = 0.0

                    # Battery voltage [V]
                    if self.settings.strategy_1_battery_voltage_entity:
                        val = self._get_sensor_value(self.settings.strategy_1_battery_voltage_entity)
                        if val is not None and isinstance(val, (int, float)):
                            self.settings.strategy_1_battery_voltage_entity_available = True
                            self._clear_warning(self.settings.strategy_1_battery_voltage_entity)
                            self.settings.strategy_1_battery_voltage_value_v = float(val)
                        else:
                            self._warn_once(self.settings.strategy_1_battery_voltage_entity, "Strategy 1 battery voltage sensor %s is not available", self.settings.strategy_1_battery_voltage_entity)
                            self.settings.strategy_1_battery_voltage_entity_available = False
                            self.settings.strategy_1_battery_voltage_value_v = 0.0
                    else:
                        self.settings.strategy_1_battery_voltage_entity_available = False
                        self.settings.strategy_1_battery_voltage_value_v = 0.0

                    # battery_max_power [W] = min(Maximálny povolený nabíjací prúd batérie [A],
                    #                              Dodatočný obmedzovač nabíjacieho prúdu v meniči [A] - ak nastavený)
                    #                          * Napätie batérie [V]
                    # Dôvod: BMS môže hlásiť vysoký povolený prúd (napr. 20A), zatiaľ čo menič
                    # má vlastný, nezávislý (a BMS neviditeľný) limit nabíjacieho prúdu, ktorý
                    # reálne dosiahnuteľný nabíjací výkon obmedzuje na nižšiu hodnotu. Bez tohto
                    # by algoritmus počítal s nereálne vysokým stropom a trvalo by "kradol"
                    # výkon špirále v prospech batérie, hoci tá viac reálne nedokáže prijať.
                    if self.settings.strategy_1_battery_charge_current_limit_entity:
                        # Dodatočný limit je nakonfigurovaný -> musí byť dostupný, inak je
                        # celý výpočet (rovnako ako pri ostatných vstupoch) nedostupný.
                        current_inputs_available = (
                            self.settings.strategy_1_battery_max_charge_current_entity_available
                            and self.settings.strategy_1_battery_charge_current_limit_entity_available
                        )
                        effective_max_charge_current_a = min(
                            self.settings.strategy_1_battery_max_charge_current_value_a,
                            self.settings.strategy_1_battery_charge_current_limit_value_a,
                        )
                    else:
                        # Dodatočný limit nie je nastavený -> správanie ako doteraz.
                        current_inputs_available = self.settings.strategy_1_battery_max_charge_current_entity_available
                        effective_max_charge_current_a = self.settings.strategy_1_battery_max_charge_current_value_a

                    # OPRAVA (30.9.) - cachovanie poslednej platnej hodnoty: doteraz sa pri
                    # akejkoľvek (čo i len jednorazovej/prechodnej) nedostupnosti niektorého
                    # zo vstupov okamžite nastavilo battery_max_power_w = -1 (sentinel). To
                    # v heating_coil_power_automation.py spôsobí, že sa orezanie cieľa úplne
                    # preskočí a použije sa plná nakonfigurovaná hodnota (napr. 10000 W) -
                    # oproti reálnej (nízkej, BMS-obmedzenej) nabíjacej kapacite obrovský,
                    # nereálny cieľ. Algoritmus potom trvalo vyhodnocuje "batéria nenabíja
                    # zďaleka dosť" a kradne výkon špirále aj vtedy, keď batéria reálne
                    # nabíja presne na svojom (nízkom) strope (pozorované 30.9. - 51 minút
                    # nepretržitého poklesu výkonu špirály, hoci batéria bola BMS-kom
                    # pribitá na ustálenú hodnotu). Krátky/prechodný výpadok jedného zo
                    # vstupov (napr. Modbus/goodwe timing) preto už neresetuje hodnotu na
                    # -1, ale ponechá poslednú platnú (self.settings.strategy_1_battery_max_power_w
                    # nezmeníme). Sentinel -1 sa použije len vtedy, keď ešte VÔBEC nemáme
                    # žiadnu platnú hodnotu (typicky hneď po štarte/reloade) - vtedy je
                    # dataclass default -1.0 stále platný.
                    if current_inputs_available and self.settings.strategy_1_battery_voltage_entity_available:
                        self.settings.strategy_1_battery_max_power_w = (
                            effective_max_charge_current_a
                            * self.settings.strategy_1_battery_voltage_value_v
                        )
                    # else: vstup dočasne nedostupný -> ponechať poslednú platnú hodnotu
                    # (žiadna zmena self.settings.strategy_1_battery_max_power_w).

                    # Battery power
                    if self.settings.strategy_1_battery_power_entity:
                        val = self._get_sensor_value(self.settings.strategy_1_battery_power_entity)
                        if val is not None and isinstance(val, (int, float)):
                            self.settings.strategy_1_battery_power_entity_available = True
                            self._clear_warning(self.settings.strategy_1_battery_power_entity)
                            s1_batt_raw = float(val)
                            self.settings.strategy_1_battery_power_value_w = s1_batt_raw * 1000 if self.settings.strategy_1_battery_power_unit == "kW" else s1_batt_raw
                        else:
                            self._warn_once(self.settings.strategy_1_battery_power_entity, "Strategy 1 battery power sensor %s is not available", self.settings.strategy_1_battery_power_entity)
                            self.settings.strategy_1_battery_power_entity_available = False
                            self.settings.strategy_1_battery_power_value_w = 0.0
                    else:
                        self.settings.strategy_1_battery_power_entity_available = False
                        self.settings.strategy_1_battery_power_value_w = 0.0

                except Exception as e:
                    LOGGER.error("Error reading Strategy 1 sensors: %s", e)


        # **** Get Strategy 2 sensor entities (ak je aktívna Strategy 2) ****
            if effective_strategy == POWER_CONTROL_STRATEGY_2:
                try:
                    # Grid export status
                    if self.settings.strategy_2_grid_export_status_entity:
                        val = self._get_sensor_value(self.settings.strategy_2_grid_export_status_entity)
                        if val is not None:
                            self.settings.strategy_2_grid_export_status_entity_available = True
                            self._clear_warning(self.settings.strategy_2_grid_export_status_entity)
                            self.settings.strategy_2_grid_export_status_value = str(val) if not isinstance(val, str) else val
                        else:
                            self._warn_once(self.settings.strategy_2_grid_export_status_entity, "Strategy 2 grid export status entity %s is not available", self.settings.strategy_2_grid_export_status_entity)
                            self.settings.strategy_2_grid_export_status_entity_available = False
                            self.settings.strategy_2_grid_export_status_value = None
                    else:
                        self.settings.strategy_2_grid_export_status_entity_available = False
                        self.settings.strategy_2_grid_export_status_value = None

                    # Solar sensor
                    if self.settings.strategy_2_solar_sensor_entity:
                        val = self._get_sensor_value(self.settings.strategy_2_solar_sensor_entity)
                        if val is not None and isinstance(val, (int, float)):
                            self.settings.strategy_2_solar_sensor_entity_available = True
                            self._clear_warning(self.settings.strategy_2_solar_sensor_entity)
                            s2_solar_raw = float(val)
                            s2_solar_w = s2_solar_raw * 1000 if self.settings.strategy_2_solar_sensor_unit == "kW" else s2_solar_raw
                            self.settings.strategy_2_solar_sensor_value_w = s2_solar_w
                            if self.settings.strategy_2_maximum_solar_radiation_value > 0:
                                self.settings.strategy_2_solar_radiation_value_percent = max(0.0, min(100.0, round(
                                    (s2_solar_w / self.settings.strategy_2_maximum_solar_radiation_value) * 100, 2)))
                            else:
                                self.settings.strategy_2_solar_radiation_value_percent = 0.0
                        else:
                            self._warn_once(self.settings.strategy_2_solar_sensor_entity, "Strategy 2 solar sensor %s is not available", self.settings.strategy_2_solar_sensor_entity)
                            self.settings.strategy_2_solar_sensor_entity_available = False
                            self.settings.strategy_2_solar_radiation_value_percent = 0.0
                            self.settings.strategy_2_solar_sensor_value_w = 0.0
                    else:
                        self.settings.strategy_2_solar_sensor_entity_available = False
                        self.settings.strategy_2_solar_radiation_value_percent = 0.0
                        self.settings.strategy_2_solar_sensor_value_w = 0.0

                    # Power grid
                    if self.settings.strategy_2_power_grid_entity:
                        val = self._get_sensor_value(self.settings.strategy_2_power_grid_entity)
                        if val is not None and isinstance(val, (int, float)):
                            self.settings.strategy_2_power_grid_entity_available = True
                            self._clear_warning(self.settings.strategy_2_power_grid_entity)
                            s2_grid_raw = float(val)
                            self.settings.strategy_2_power_grid_value_w = s2_grid_raw * 1000 if self.settings.strategy_2_power_grid_unit == "kW" else s2_grid_raw
                        else:
                            self._warn_once(self.settings.strategy_2_power_grid_entity, "Strategy 2 power grid sensor %s is not available", self.settings.strategy_2_power_grid_entity)
                            self.settings.strategy_2_power_grid_entity_available = False
                            self.settings.strategy_2_power_grid_value_w = 0.0
                    else:
                        self.settings.strategy_2_power_grid_entity_available = False
                        self.settings.strategy_2_power_grid_value_w = 0.0

                except Exception as e:
                    LOGGER.error("Error reading Strategy 2 sensors: %s", e)
# ******************************************************************************************

            # Automatické riadenie výkonu (power automation)
            master_instance = self._get_master_instance()

            if master_instance is not None:
                # SLAVE: prebrať výkon od mastera namiesto vlastnej stratégie
                # (požiadavka mastera sa počíta z jeho AKTUÁLNEHO stavu, nie z hodnoty
                # uloženej pri jeho poslednom behu – tá môže byť zastaraná)
                master_request = master_instance._current_request_percent()
                effective_max_power = min(master_request, self.max_power)
                LOGGER.debug(
                    "SLAVE mode: master_requested=%.1f%%, own_max_power=%.1f%%, effective_max_power=%.1f%%",
                    master_request, self.max_power, effective_max_power,
                )
            else:
                # MASTER alebo nezávislá špirálka: vlastná automatizácia
                if _notify_others:
                    # Periodický beh – plné vyhodnotenie stratégie
                    # Dočasne aplikovať effective_strategy (môže byť MANUAL kvôli auto_power_control)
                    _original_strategy = self.settings.power_control_strategy
                    self.settings.power_control_strategy = effective_strategy
                    try:
                        automation_output = self._power_automation.power_automation(self.settings)
                    finally:
                        self.settings.power_control_strategy = _original_strategy
                    self._last_automation_output = float(automation_output)

                    # Aktualizovať binary_sensor stavu "zamrznuté nabíjanie batérie"
                    # (Strategy 1) – len pri zmene, rovnaký vzor ako thermal protection.
                    battery_stall_now = self._power_automation.battery_stall_active
                    if self.sensor_states.get(ENTITY_BATTERY_CHARGING_STALLED) != battery_stall_now:
                        self.sensor_states[ENTITY_BATTERY_CHARGING_STALLED] = battery_stall_now
                        if self.hass is not None and self._entry_id is not None:
                            async_dispatcher_send(self.hass, f"{DOMAIN}_feedback_update_{self._entry_id}")
                else:
                    # Notifikácia z iného coilu – len prepočet výstupu z aktuálneho stavu
                    # (stratégia sa nevyhodnocuje znova, aby sa zabránilo viacnásobným krokom).
                    # Použije sa výstup stratégie z posledného plného cyklu (POŽIADAVKA pred
                    # total power limitom) – NIE _current_output, ktorý je už orezaný limitom.
                    # Inak by sa orezaný výkon tváril ako nová požiadavka, ostatné špirály by
                    # si pridelili viac a súčtový limit by sa krátkodobo prekročil.
                    if self._last_automation_output is not None:
                        automation_output = self._last_automation_output
                    else:
                        automation_output = self._power_automation._current_output
                # Power automation riadi výkon priamo, Max Power slúži len ako horný strop
                effective_max_power = min(float(automation_output), self.max_power)
                LOGGER.debug(
                    "PowerAutomation: output=%d%%, max_power=%.1f%%, effective_max_power=%.1f%%, full_eval=%s",
                    automation_output, self.max_power, effective_max_power, _notify_others,
                )

            # Vypočítať výstupný výkon (rešpektuje enable switch)
            if self.enable:
                output_power = self.calculate_output_power(
                    max_power=effective_max_power,
                )
            else:
                output_power = 0.0

            # Noc (režim „len cez deň“) a tepelná poistka sa vyhodnotia PRED súčtovým
            # limitom – špirála vynútená na 0 % si v limite nerezervuje žiadny výkon
            # (inak by ostatné špirály zbytočne dostali menej)
            output_power = self._apply_forced_off(output_power)

            # Uložiť požadovaný výkon pred aplikáciou total power limitu
            self._requested_power_percent = output_power
            if self.enable:
                output_power = self.apply_total_power_limit(output_power)

            # Synchronizovať interný stav power_automation na skutočný výstupný výkon
            # (aby rampa pri ďalšom cykle krokovala od skutočného výkonu, nie od interného)
            self._power_automation.sync_output(output_power)

            # Naplánuj ďalší cyklus rampy (po sync, aby ramp_active reflektoval skutočný stav)
            self._schedule_ramp_callback()

            # Vypočítať výkon v kW
            if self.settings.virtual_heating_coil:
                # Virtuálna špirála: výkon = súčet nezaokrúhlených výkonov slave špirál
                output_power, output_power_kw, slave_count = self._get_slaves_actual_power()
                LOGGER.debug(
                    "Virtual coil: output_power_kw=%.1f kW (sum of %d slaves), output_power=%.2f%%",
                    output_power_kw, slave_count, output_power,
                )
            else:
                output_power_kw = round((output_power / 100.0) * self.settings.heating_coil_power, 1)

            prev_sensor_percent = self.sensor_states.get(ENTITY_OUTPUT_POWER_PERCENT) or 0.0
            prev_sensor_kw = self.sensor_states.get(ENTITY_OUTPUT_POWER_KW) or 0.0
            self.sensor_states[ENTITY_OUTPUT_POWER_PERCENT] = output_power
            self.sensor_states[ENTITY_OUTPUT_POWER_KW] = output_power_kw

            LOGGER.debug("output_power = %s %%, output_power_kw = %s kW",
                        output_power, output_power_kw)            

            # Vypočítať a odoslať DAC výstup
            dac_value = self.calculate_dac_output(
                power=output_power,
                enable=self.enable,
                minimum_power_point=self.settings.minimum_power_point,
                maximum_power_point=self.settings.maximum_power_point,
                gamma=self.settings.gamma,
            )
            LOGGER.debug(
                "Power curve: enable=%s, output_power=%.1f, min=%d, max=%d, gamma=%d → DAC=%.2f",
                self.enable, output_power,
                self.settings.minimum_power_point, self.settings.maximum_power_point,
                self.settings.gamma, dac_value,
            )
            # Hodnota pre DAC sa len zaradí – odošle ju top-level cyklus v _commit_dac_writes
            # (najprv zníženia, potom zvýšenia = ochrana proti prekročeniu súčtového limitu)
            self._pending_dac_value = None
            self._pending_sensor_values = None
            if not self.settings.virtual_heating_coil:
                self._pending_dac_value = dac_value
                # Senzory majú ukazovať to, čo je reálne v DAC – nový výkon sa zobrazí
                # až v okamihu skutočného zápisu (_send_dac_run / _commit_dac_writes)
                self._pending_sensor_values = (output_power, output_power_kw)
                self.sensor_states[ENTITY_OUTPUT_POWER_PERCENT] = prev_sensor_percent
                self.sensor_states[ENTITY_OUTPUT_POWER_KW] = prev_sensor_kw
                LOGGER.debug("DAC value %.2f queued for commit", dac_value)

            # Notifikovať ostatné coily aby prepočítali výkon (total power limit)
            # a odoslať všetky čakajúce zápisy do DAC naraz
            if _notify_others:
                await self._notify_other_coils()
                await self._commit_dac_writes()

            # Virtuálna špirála: po prepočte Slave špirál znovu prečítať ich aktuálne hodnoty
            if self.settings.virtual_heating_coil:
                output_power, output_power_kw, _ = self._get_slaves_actual_power()
                self.sensor_states[ENTITY_OUTPUT_POWER_PERCENT] = output_power
                self.sensor_states[ENTITY_OUTPUT_POWER_KW] = output_power_kw
                # Synchronizovať internú rampu na skutočný výkon Slave špirál
                # ALE len ak je pokles výrazný (napr. kvôli total power limitu).
                current_internal = self._power_automation._current_output
                if output_power < current_internal - 2.0:
                    self._power_automation.sync_output(output_power)
                    LOGGER.debug(
                        "Virtual coil sync DOWN (power limit): internal %.1f%% → actual %.1f%%",
                        current_internal, output_power,
                    )
                # POZOR: _requested_power_percent sa tu NEPREPISUJE skutočným výkonom
                # Slave špirál. Je to príkaz, z ktorého Slave špirály preberajú výkon –
                # spätná väzba (najmä zaokrúhlená) by spôsobila oscilovanie príkazu medzi
                # dvoma hodnotami a neustále zápisy do DAC.
                LOGGER.debug(
                    "Virtual coil (after slave recalc): output_power_kw=%.1f kW, output_power=%.1f%%",
                    output_power_kw, output_power,
                )

# ******************************************************************************************
# ********************** KONIEC LOGIKY CONTROLLERA *****************************************
# ******************************************************************************************

            LOGGER.debug("Control cycle completed with sucess")
            
        except Exception as e:
            LOGGER.exception("%s: unexpected error in control cycle: %s", self.settings.device_name, e)
            return

        finally:

            # Poistka: ak cyklus skončil predčasne (výnimka), odoslať čakajúce zápisy
            if _notify_others:
                try:
                    await self._commit_dac_writes()
                except Exception as e:  # noqa: BLE001 – finally nesmie vyhodiť výnimku
                    LOGGER.error("%s: error while committing DAC writes: %s", self.settings.device_name, e)

            # Aktualizácia sensorov tohto coilu cez dispatcher
            async_dispatcher_send(self.hass, f"{DOMAIN}_feedback_update_{self._entry_id}")

            # Aktualizácia celkového výkonu v General zariadení – len z top-level volania,
            # nie z vnútorného volania _notify_other_coils (zabráni medzistavom v total_power)
            if _notify_others:
                async_dispatcher_send(self.hass, f"{DOMAIN}_total_power_update")

            self._first_cycle_done = True
            # Ak vlastný top-level cyklus ešte čaká na lock (toto bol notifikačný beh),
            # _is_running musí zostať True
            self._is_running = self._waiting_for_lock

            # Uvoľniť domain-level lock
            if controller_lock is not None and controller_lock.locked():
                controller_lock.release()

            # Počas behu prišla požiadavka na okamžitú aktualizáciu (napr. zapnutie/vypnutie
            # špirály) – tento cyklus mohol pracovať so starým stavom, preto spustiť ďalší hneď
            self._run_pending_immediate_update()

    async def async_request_immediate_update(self) -> None:
        """Okamžite prepočíta výkon a odošle DAC hodnotu (bez čakania na interval).

        Ak cyklus práve beží (alebo čaká na controller_lock), mohol načítať starý stav
        entít – vtedy sa požiadavka zapamätá a nový cyklus sa spustí hneď po jeho skončení.
        """
        if self._shutdown:
            return
        if self._is_running:
            LOGGER.debug("Immediate update requested while cycle is running – will re-run after it")
            self._immediate_update_pending = True
            return
        await self.my_controller()

    def _run_pending_immediate_update(self) -> None:
        """Spustí odloženú okamžitú aktualizáciu (volá sa po skončení behu)."""
        if not self._immediate_update_pending or self._shutdown or self.hass is None:
            return
        self._immediate_update_pending = False
        self.hass.async_create_task(self.my_controller())

# ******************************************************************************************
# ************************ Pomocné metódy **************************************************
# ******************************************************************************************

    async def async_handle_solar_decrease(self):
        """Nezávislý handler poklesu solárneho senzora – beží okamžite pri zmene entity.

        Tento handler je nezávislý od periodického my_controller.
        Detekuje pokles solárneho výkonu a okamžite zníži výkon špirály
        bez čakania na tracked_entities_interval.
        """
        # Určiť aktívnu stratégiu (s ohľadom na auto_power_control override)
        _entry_data_h = get_entry_data(self.hass, self._entry_id)
        _sw_apc = _entry_data_h.get("switches", {}).get(ENTITY_AUTO_POWER_CONTROL)
        _apc_on = _sw_apc.is_on if _sw_apc is not None else True
        active_strategy = self.settings.power_control_strategy
        if not _apc_on:
            active_strategy = POWER_CONTROL_STRATEGY_MANUAL

        if active_strategy == POWER_CONTROL_STRATEGY_1:
            await self._solar_decrease_handler(
                solar_entity=self.settings.strategy_1_solar_sensor_entity,
                solar_unit=self.settings.strategy_1_solar_sensor_unit,
                prev_attr="_prev_solar_w",
                threshold=self.settings.strategy_1_solar_sensor_ramp_down_fast_threshold,
                fast_step=self.settings.strategy_1_ramp_down_fast_power_step,
                slow_step=self.settings.strategy_1_ramp_down_slow_power_step,
                attenuation=self.settings.strategy_1_solar_sensor_attenuation,
                strategy_label="Strategy 1",
            )
        elif active_strategy == POWER_CONTROL_STRATEGY_2:
            await self._solar_decrease_handler(
                solar_entity=self.settings.strategy_2_solar_sensor_entity,
                solar_unit=self.settings.strategy_2_solar_sensor_unit,
                prev_attr="_prev_solar_w_s2",
                threshold=self.settings.strategy_2_solar_sensor_ramp_down_fast_threshold,
                fast_step=self.settings.strategy_2_ramp_down_fast_power_step,
                slow_step=self.settings.strategy_2_ramp_down_slow_power_step,
                attenuation=self.settings.strategy_2_solar_sensor_attenuation,
                strategy_label="Strategy 2",
            )

    async def _solar_decrease_handler(
        self,
        solar_entity: str,
        solar_unit: str,
        prev_attr: str,
        threshold: float,
        fast_step: float,
        slow_step: float,
        attenuation: int,
        strategy_label: str,
    ):
        """Spoločná logika solar decrease handlera pre Strategy 1 aj Strategy 2."""
        if not solar_entity:
            return

        # Ak je špirála vypnutá, preskočiť
        enable_entity_id = self.SWITCH_ENTITY_ENABLE
        if enable_entity_id and self.hass.states.is_state(enable_entity_id, STATE_OFF):
            return

        # Ak práve beží my_controller, preskočiť – prevezme to my_controller
        if self._is_running:
            LOGGER.debug("Solar handler (%s): my_controller is running, skipping", strategy_label)
            return

        val = self._get_sensor_value(solar_entity)
        if val is None or not isinstance(val, (int, float)):
            return

        solar_raw = float(val)
        solar_w = solar_raw * 1000 if solar_unit == "kW" else solar_raw

        prev_w = getattr(self, prev_attr)
        setattr(self, prev_attr, solar_w)

        if prev_w is None or solar_w >= prev_w:
            return

        decrease_w = prev_w - solar_w

        if decrease_w > threshold:
            raw_step = float(fast_step)
        else:
            raw_step = float(slow_step)

        solar_step = raw_step * (attenuation / 100.0)
        if solar_step <= 0:
            return

        old_output = self._power_automation._current_output
        new_output = max(0.0, old_output - solar_step)
        self._power_automation._current_output = new_output

        LOGGER.debug(
            "Solar independent handler (%s): %.1f%% → %.1f%% (raw_step=%.0f%%, attenuation=%d%%, "
            "effective=%.1f%%, decrease=%.0fW, %s)",
            strategy_label, old_output, new_output, raw_step, attenuation, solar_step, decrease_w,
            "FAST" if decrease_w > threshold else "slow",
        )

        # Okamžitá aktualizácia výstupu – zjednodušený pipeline
        self._is_running = True
        try:
            _entry_data  = get_entry_data(self.hass, self._entry_id)
            _switches    = _entry_data.get("switches", {})
            _numbers     = _entry_data.get("numbers", {})
            _sw_enable   = _switches.get(ENTITY_ENABLE)
            _nb_max_power = _numbers.get(ENTITY_MAX_POWER)
            if _sw_enable is None or _nb_max_power is None or _nb_max_power.native_value is None:
                LOGGER.debug("Solar handler (%s): internal entities not ready, skipping", strategy_label)
                return
            self.enable = _sw_enable.is_on
            self.max_power = float(_nb_max_power.native_value)

            # Nová (nižšia) požiadavka stratégie – musí ju vidieť aj prepočet na podnet
            # inej špirály a Slave špirály, inak by zníženie vrátili späť
            self._last_automation_output = new_output

            effective_max_power = min(new_output, self.max_power)

            if self.enable:
                output_power = self.calculate_output_power(max_power=effective_max_power)
            else:
                output_power = 0.0
            output_power = self._apply_forced_off(output_power)
            self._requested_power_percent = output_power
            if self.enable:
                output_power = self.apply_total_power_limit(output_power)

            self._power_automation.sync_output(output_power)

            if not self.settings.virtual_heating_coil:
                output_power_kw = round((output_power / 100.0) * self.settings.heating_coil_power, 1)
                self.sensor_states[ENTITY_OUTPUT_POWER_PERCENT] = output_power
                self.sensor_states[ENTITY_OUTPUT_POWER_KW] = output_power_kw

                dac_value = self.calculate_dac_output(
                    power=output_power,
                    enable=self.enable,
                    minimum_power_point=self.settings.minimum_power_point,
                    maximum_power_point=self.settings.maximum_power_point,
                    gamma=self.settings.gamma,
                )
                await self._send_dac_value(dac_value)

                LOGGER.debug(
                    "Solar handler (%s) output: power=%.1f%%, kW=%.1f, DAC=%.2f",
                    strategy_label, output_power, output_power_kw, dac_value,
                )

            async_dispatcher_send(self.hass, f"{DOMAIN}_feedback_update_{self._entry_id}")

        except Exception as e:
            LOGGER.exception("%s: solar handler error (%s): %s", self.settings.device_name, strategy_label, e)
        finally:
            self._is_running = False
            self._run_pending_immediate_update()

    def _get_slaves_actual_power(self) -> tuple[float, float, int]:
        """Skutočný výkon virtuálnej špirály = súčet výkonov jej Slave špirál.

        Počíta sa z NEZAOKRÚHLENÝCH percent Slave špirál (percento × výkon špirály),
        na 0,1 kW sa zaokrúhľuje až výsledok pre zobrazenie.

        Returns:
            (output_power [%], output_power_kw [kW, zaokrúhlené na 0,1], počet slave špirál)
        """
        slave_instances = self._get_slave_instances()
        total_kw = 0.0
        for slave in slave_instances:
            slave_percent = slave.sensor_states.get(ENTITY_OUTPUT_POWER_PERCENT)
            try:
                if slave_percent is not None:
                    total_kw += (float(slave_percent) / 100.0) * float(slave.settings.heating_coil_power)
                else:
                    slave_kw = slave.sensor_states.get(ENTITY_OUTPUT_POWER_KW)
                    if slave_kw is not None:
                        total_kw += float(slave_kw)
            except (ValueError, TypeError):
                pass

        if self.settings.heating_coil_power > 0:
            output_power = round((total_kw / self.settings.heating_coil_power) * 100.0, 2)
            output_power = max(0.0, min(100.0, output_power))
        else:
            output_power = 0.0
        return output_power, round(total_kw, 1), len(slave_instances)

    def _get_sensor_value(self, entity_id: str) -> float | str | None:
        """Načíta aktuálnu hodnotu senzora z HA states.

        Args:
            entity_id: entity_id senzora

        Returns:
            float hodnota, str pre non-numerické, alebo None ak nedostupný
        """
        if not entity_id:
            return None
        state_obj = self.hass.states.get(entity_id)
        if state_obj is None:
            return None
        if state_obj.state in (STATE_UNAVAILABLE, STATE_UNKNOWN, STATE_NONE, None):
            return None
        try:
            return float(state_obj.state)
        except (ValueError, TypeError):
            return state_obj.state

    def _schedule_ramp_callback(self) -> None:
        """Naplánuj ďalší cyklus controllera ak je rampa aktívna."""
        # Zruš predchádzajúci naplánovaný callback ak existuje
        if self._ramp_cancel_callback is not None:
            self._ramp_cancel_callback()
            self._ramp_cancel_callback = None

        if self._power_automation.ramp_active:
            delay = self._power_automation.next_ramp_delay
            LOGGER.debug("Ramp active, scheduling next cycle in %.1fs", delay)

            @callback
            def _ramp_callback(_now=None):
                """Callback pre ďalší krok rampy."""
                self._ramp_cancel_callback = None
                if self._shutdown:
                    return
                self.hass.async_create_task(self.my_controller())

            self._ramp_cancel_callback = async_call_later(
                self.hass, delay, _ramp_callback
            )
        else:
            LOGGER.debug("Ramp not active, no next cycle scheduled")

    async def _send_dac_value(self, dac_value: float) -> None:
        """Odošle vypočítanú DAC hodnotu na Modbus.

        Preskočí zápis ak sa hodnota nezmenila oproti poslednej odoslanej.
        Preskočí zápis ak je virtuálna špirála (nemá Modbus komunikáciu).

        Args:
            dac_value: hodnota DAC výstupu (0-100 %) z calculate_dac_output
        """
        # Virtuálna špirála nekomunikuje s Modbus Node
        if self.settings.virtual_heating_coil:
            LOGGER.debug("Virtual heating coil – skipping Modbus DAC write (dac_value=%.2f)", dac_value)
            return

        try:
            target = self._dac_target(dac_value)
            if target is None:
                return
            modbus_node, address, count = target

            if self._dac_write_unneeded(count):
                LOGGER.debug("DAC value unchanged (%d), skipping Modbus write", count)
                return

            device_id = modbus_node.settings.modbus_device_id
            LOGGER.debug(
                "Sending DAC (0x06): device_id=%d, port_id=%d, address=%d, value=%d (dac_value=%.2f)",
                device_id, self.settings.dac_output_port_id, address, count, dac_value,
            )
            result = await modbus_node.modbus_communication(
                device_id=device_id,
                command=MODBUS_CMD_WRITE_SINGLE,
                address=address,
                count=count,
            )
            self._apply_dac_write_result(result, count, dac_value)

        except Exception as e:  # noqa: BLE001 – controller nesmie spadnúť kvôli zápisu
            self._last_dac_count = None
            self._report_dac_problem(f"Error sending DAC output: {e}")

    def _dac_target(self, dac_value: float):
        """Vypočíta cieľ zápisu do DAC: (modbus_node, adresa registra, digitálna hodnota).

        Returns:
            tuple alebo None, ak sa zapisovať nedá (chýba Modbus Node, neplatná hodnota).
        """
        entry_data = get_entry_data(self.hass, self._entry_id)
        modbus_node = get_modbus_node_instance(self.hass, entry_data.get(CONF_MODBUS_NODE_ENTRY_ID, ""))
        if modbus_node is None:
            self._last_dac_count = None
            self._report_dac_problem(
                "Cannot send DAC output: Modbus Node is not available (not loaded or removed)"
            )
            return None
        if not math.isfinite(dac_value):
            LOGGER.error("Cannot send DAC output: invalid value %s", dac_value)
            return None
        definition = modbus_node.dac_definition
        if definition is None:
            # Špirála je zablokovaná, kým sa definícia DAC úspešne nenačíta (Repairs)
            self._last_dac_count = None
            self._report_dac_problem(
                f"Heating coil blocked: DAC '{modbus_node.settings.dac_type}' is not defined "
                f"in dac.yaml or its definition is invalid (see Settings → Repairs)"
            )
            return None
        port_id = int(self.settings.dac_output_port_id)
        if not 1 <= port_id <= definition.channels:
            self._last_dac_count = None
            self._report_dac_problem(
                f"Heating coil blocked: DAC output {port_id} does not exist on "
                f"'{definition.friendly_name}' ({definition.channels} outputs)"
            )
            return None
        address = definition.address(port_id)
        count = definition.register_value(dac_value)
        return modbus_node, address, count

    def _dac_write_unneeded(self, count: int) -> bool:
        """True ak je hodnota v DAC už zapísaná (a ešte netreba periodický refresh –
        DAC mohol byť reštartovaný alebo stratiť hodnotu)."""
        return (
            count == self._last_dac_count
            and (time.monotonic() - self._last_dac_write_time) < DAC_REFRESH_INTERVAL
        )

    def _apply_dac_write_result(self, result: dict, count: int, dac_value: float) -> None:
        """Spracuje výsledok zápisu do DAC (spoločné pre 0x06 aj 0x10)."""
        if result['success']:
            self._last_dac_count = count
            self._last_dac_value = dac_value
            self._last_dac_write_time = time.monotonic()
            LOGGER.debug("%s: DAC write successful (value=%d)", self.settings.device_name, count)
            self._report_dac_ok()
        else:
            # Unknown DAC state after a failed write – force a re-send in the next cycle
            self._last_dac_count = None
            self._report_dac_problem(f"DAC write failed: {result['error']}")

    async def _commit_dac_writes(self) -> None:
        """Odošle všetky čakajúce zápisy do DAC (všetkých špirál) naraz.

        1. fáza – ZNÍŽENIA, 2. fáza – ZVÝŠENIA (ochrana proti prekročeniu súčtového limitu).
        V rámci fázy sa zápisy zoskupia podľa Modbus Node. Ak má Modbus Node povolený
        multiple_register, špirály s registrami bezprostredne za sebou (bez medzery) sa
        zapíšu jedným paketom 0x10 – menšia záťaž zbernice a zmena v rovnakom okamihu.
        Pri medzere (alebo multiple_register=False) sa zapisuje po jednom príkazom 0x06.
        """
        if self.hass is None:
            return

        coils = []
        for entry_data in list(get_all_entry_data(self.hass).values()):
            if not isinstance(entry_data, dict):
                continue
            if entry_data.get(CONF_DEVICE_TYPE) != DEVICE_TYPE_HEATING_COIL:
                continue
            inst = entry_data.get("instance")
            if inst is not None and inst._pending_dac_value is not None:
                coils.append(inst)
        if not coils:
            return

        decreases, increases = [], []
        for coil in coils:
            dac_value = coil._pending_dac_value
            sensors = coil._pending_sensor_values
            coil._pending_dac_value = None
            coil._pending_sensor_values = None
            try:
                target = coil._dac_target(dac_value)
            except Exception as e:  # noqa: BLE001
                coil._last_dac_count = None
                coil._report_dac_problem(f"Error preparing DAC output: {e}")
                target = None
            if target is None:
                coil._apply_pending_sensors(sensors)
                continue
            node, address, count = target
            if coil._dac_write_unneeded(count):
                coil._apply_pending_sensors(sensors)
                continue
            item = {"coil": coil, "node": node, "address": address, "count": count,
                    "dac_value": dac_value, "sensors": sensors}
            # Smer sa určuje podľa VÝKONU (%), nie podľa hodnoty registra – pri obrátenom DAC
            # (min_value > max_value) nižšia hodnota registra znamená vyšší výkon.
            # Neznámy stav DAC (po štarte / chybe) sa berie ako zvýšenie – okrem výkonu 0.
            last_value = coil._last_dac_value if coil._last_dac_count is not None else None
            if dac_value <= 0.0 or (last_value is not None and dac_value <= last_value):
                decreases.append(item)
            else:
                increases.append(item)

        for phase in (decreases, increases):
            for run in self._group_dac_writes(phase):
                await self._send_dac_run(run)

    @staticmethod
    def _group_dac_writes(items: list[dict]) -> list[list[dict]]:
        """Zoskupí zápisy jednej fázy do „behov“ – súvislých registrov na tom istom DAC.

        Ak DAC (dac.yaml) nepodporuje 0x10 (multiple_register) alebo register_step ≠ 1,
        je každý zápis samostatný beh (0x06).
        """
        by_node: dict[int, list[dict]] = {}
        for item in items:
            by_node.setdefault(id(item["node"]), []).append(item)

        runs: list[list[dict]] = []
        for node_items in by_node.values():
            node_items.sort(key=lambda i: i["address"])
            definition = node_items[0]["node"].dac_definition
            if definition is None or not definition.supports_multiple_write:
                runs.extend([i] for i in node_items)
                continue
            current: list[dict] = []
            for item in node_items:
                if current and item["address"] == current[-1]["address"] + 1:
                    current.append(item)
                else:
                    if current:
                        runs.append(current)
                    current = [item]
            if current:
                runs.append(current)
        return runs

    async def _send_dac_run(self, run: list[dict]) -> None:
        """Odošle jeden beh: 1 register = 0x06, viac súvislých registrov = jeden paket 0x10."""
        node = run[0]["node"]
        device_id = node.settings.modbus_device_id
        address = run[0]["address"]
        try:
            if len(run) == 1:
                LOGGER.debug(
                    "Sending DAC (0x06) for %s: device_id=%d, address=%d, value=%d",
                    run[0]["coil"].settings.device_name, device_id, address, run[0]["count"],
                )
                result = await node.modbus_communication(
                    device_id=device_id, command=MODBUS_CMD_WRITE_SINGLE,
                    address=address, count=run[0]["count"],
                )
            else:
                values = [i["count"] for i in run]
                LOGGER.debug(
                    "Sending DAC (0x10) for %s: device_id=%d, address=%d, values=%s",
                    ", ".join(i["coil"].settings.device_name for i in run), device_id, address, values,
                )
                result = await node.modbus_communication(
                    device_id=device_id, command=MODBUS_CMD_WRITE_MULTIPLE,
                    address=address, count=values,
                )
        except Exception as e:  # noqa: BLE001 – controller nesmie spadnúť kvôli zápisu
            result = {'success': False, 'data': None, 'error': str(e)}

        for item in run:
            coil = item["coil"]
            coil._apply_dac_write_result(result, item["count"], item["dac_value"])
            coil._apply_pending_sensors(item["sensors"])

    def _apply_pending_sensors(self, sensors: tuple[float, float] | None) -> None:
        """Zobrazí odložené (vyššie) hodnoty senzorov – až keď sú reálne zapísané v DAC."""
        if sensors is None:
            return
        self.sensor_states[ENTITY_OUTPUT_POWER_PERCENT] = sensors[0]
        self.sensor_states[ENTITY_OUTPUT_POWER_KW] = sensors[1]
        if self.hass is not None and self._entry_id is not None:
            async_dispatcher_send(self.hass, f"{DOMAIN}_feedback_update_{self._entry_id}")
            async_dispatcher_send(self.hass, f"{DOMAIN}_total_power_update")


    def _warn_once(self, key: str, message: str, *args) -> None:
        """Zaloguje problém so vstupom (napr. nedostupný senzor) len PRVÝKRÁT.

        Ďalšie výskyty idú len do debug logu, kým sa vstup neobnoví (_clear_warning).
        """
        if key in self._warned_keys:
            LOGGER.debug(message, *args)
            return
        self._warned_keys.add(key)
        LOGGER.warning(
            "%s: " + message + " (logged once until it is available again)",
            self.settings.device_name, *args,
        )

    def _clear_warning(self, key: str) -> None:
        """Vstup je znova v poriadku – zaloguje sa to jedným informačným záznamom."""
        if key in self._warned_keys:
            self._warned_keys.discard(key)
            LOGGER.info("%s: %s is available again", self.settings.device_name, key)

    def _report_dac_problem(self, message: str) -> None:
        """Problém so zápisom do DAC sa zaloguje len PRVÝKRÁT (ďalšie len v debug logu)."""
        if self._dac_problem is not None:
            LOGGER.debug("%s: %s", self.settings.device_name, message)
            self._dac_problem = message
            return
        self._dac_problem = message
        LOGGER.warning(
            "%s: %s (further errors are logged at debug level until the DAC output works again)",
            self.settings.device_name, message,
        )

    def _report_dac_ok(self) -> None:
        """Obnovenie zápisu do DAC sa zaloguje jedným informačným záznamom."""
        if self._dac_problem is not None:
            self._dac_problem = None
            LOGGER.info("%s: DAC output works again", self.settings.device_name)

    async def async_shutdown(self) -> None:
        """Stop the controller and put the DAC output into a safe state (0 %).

        Called on config entry unload and on Home Assistant stop.
        """
        self._shutdown = True
        if self._ramp_cancel_callback is not None:
            self._ramp_cancel_callback()
            self._ramp_cancel_callback = None
        # Force the write even if the last value was the same
        self._last_dac_count = None
        try:
            await self._send_dac_value(0.0)
        except Exception as err:  # noqa: BLE001 – shutdown must never raise
            LOGGER.error("Error while putting DAC into safe state: %s", err)

    def _is_night(self) -> bool:
        """Zistí, či je noc podľa HA entity sun.sun.

        Returns:
            True ak je noc (slnko pod horizontom), False ak je deň.
        """
        sun_state = self.hass.states.get("sun.sun")
        if sun_state is None:
            self._warn_once("sun.sun", "sun.sun entity not available, assuming daytime")
            return False
        self._clear_warning("sun.sun")
        return sun_state.state == "below_horizon"

    def _apply_forced_off(self, output_power: float) -> float:
        """Vynúti 0 % v noci (režim „len cez deň“) a pri aktívnej tepelnej poistke.

        Tepelná poistka sa kontroluje v každom cykle (hysteréza, fail-safe pri výpadku
        senzora) a má prednosť pred všetkým ostatným. Len pre fyzické špirály.
        """
        if self.settings.output_power_during_day_only and output_power > 0.0:
            if self._is_night():
                LOGGER.debug("Night detected, output_power forced to 0 (day-only mode)")
                output_power = 0.0

        if not self.settings.virtual_heating_coil:
            if self.check_thermal_protection():
                if output_power > 0.0:
                    LOGGER.debug(
                        "Thermal protection active – forcing output_power to 0 (was %.1f%%)",
                        output_power,
                    )
                output_power = 0.0
        return output_power

    def _is_forced_off(self) -> bool:
        """True ak je špirála práve vynútená na 0 % (noc v režime „len cez deň“ alebo
        aktívna tepelná poistka) – bez vedľajších účinkov na stav poistky."""
        if not self.settings.virtual_heating_coil and self._thermal_protection_active:
            return True
        if self.settings.output_power_during_day_only and self.hass is not None:
            sun_state = self.hass.states.get("sun.sun")
            if sun_state is not None and sun_state.state == "below_horizon":
                return True
        return False

    @staticmethod
    def calculate_output_power(
        max_power: float,
    ) -> float:
        """Vypočíta výstupný výkon na základe max_power.

        Táto funkcia je volaná pred calculate_dac_output a jej výstup
        sa použije ako vstup (parameter power) pre calculate_dac_output.

        Args:
            max_power: hodnota entity Max Power (0-100 %)

        Returns:
            Výstupný výkon (0-100 %)
        """
        return max(0.0, min(100.0, float(max_power)))

    @staticmethod
    def calculate_dac_output(
        power: float,
        enable: bool,
        minimum_power_point: int,
        maximum_power_point: int,
        gamma: int,
    ) -> float:
        """Vypočíta hodnotu DAC výstupu na základe power curve nastavení.

        Tok signálu:
        1. Výkon 0 % (alebo vypnutá špirála) → DAC = 0 VŽDY, bez ohľadu na
           Minimum power point (špirála je reálne vypnutá, nie na štartovacom výkone)
        2. Výkon 1 % … 100 % sa normalizuje na 0..1 (1 % → 0, 100 % → 1);
           výkon medzi 0 a 1 % (napr. po delení súčtového limitu) sa berie ako 1 %
        3. Gamma (jemné doladenie používateľom) a linearizácia podľa nameranej
           krivky SSR + špirály → pri Gamma = 0 je reálny výkon úmerný požadovanému
        4. Mapovanie na výstupný rozsah [minimum_power_point .. maximum_power_point]
           (1 % = Minimum power point = štartovací výkon, 100 % = Maximum power point)

        Args:
            power: výstupný výkon z calculate_output_power (0-100 %)
            enable: stav entity Enable (True/False)
            minimum_power_point: konfig. parameter – DAC hodnota pri 1 % výkonu
            maximum_power_point: konfig. parameter – DAC hodnota pri 100 % výkonu
            gamma: konfig. parameter -50..+50 – tvar krivky

        Returns:
            DAC výstupná hodnota (0-100 %)
        """
        # 1. Vypnutá špirála alebo nulový výkon → DAC 0
        effective_input = float(power) if enable else 0.0
        if not math.isfinite(effective_input) or effective_input <= 0.0:
            return 0.0

        # 2. Normalizácia 1..100 % na 0..1
        t = max(0.0, min(1.0, (effective_input - 1.0) / 99.0))

        # 3a. Gamma – doladenie požadovaného výkonu (0 = bez zmeny).
        #     Kladná gamma zvyšuje výkon v strede rozsahu: pri t = 0.5 je výsledok
        #     0.5 × (1 + gamma/100); záporná ho znižuje. Body 0 a 1 sa nemenia.
        if gamma != 0 and t > 0.0:
            target_mid = 0.50 * (1.0 + gamma / 100.0)
            target_mid = max(0.01, min(0.99, target_mid))
            gamma_exp = math.log(target_mid) / math.log(0.5)
            t = t ** gamma_exp

        # 3b. Linearizácia – inverzia nameranej krivky SSR + špirály
        curved_t = linearize_power_fraction(t)

        # 4. Mapovanie na výstupný rozsah
        output = minimum_power_point + curved_t * (maximum_power_point - minimum_power_point)
        return round(output, 2)

    def get_total_power_limit(self) -> float:
        """Vráti súčtový limit výkonu pre všetky špirály (z General zariadenia).

        Returns:
            Maximálny súčtový výkon v kW (0 = bez limitu)
        """
        shared = get_shared_data(self.hass)
        return float(shared.get(CONF_HEATING_COIL_TOTAL_POWER, DEFAULT_HEATING_COIL_TOTAL_POWER))

    def _read_coil_requested_power(self, coil_instance) -> float:
        """Načíta POŽADOVANÝ výkon iného coilu (po power_automation, pred total power limitom).

        Returns:
            Požadovaný výkon v percentách (0-100). 0 ak je coil vypnutý.
        """
        return coil_instance._current_request_percent()

    def _current_request_percent(self) -> float:
        """AKTUÁLNA požiadavka na výkon (pred total power limitom) z aktuálneho stavu.

        Na rozdiel od _requested_power_percent (uloženého pri poslednom behu cyklu)
        sa počíta naživo: zapnutie/vypnutie, Max Power a požiadavka mastera sa
        prejavia okamžite, aj keď cyklus tejto špirály ešte nebežal. Inak by iná
        špirála pri delení súčtového limitu počítala so zastaraným stavom a pridelila
        by si viac, než smie (krátkodobé prekročenie limitu).
        """
        if self.hass is None or self._entry_id is None:
            return self._requested_power_percent
        entry_data = get_entry_data(self.hass, self._entry_id)
        sw_enable = entry_data.get("switches", {}).get(ENTITY_ENABLE)
        nb_max_power = entry_data.get("numbers", {}).get(ENTITY_MAX_POWER)
        if sw_enable is None or nb_max_power is None or nb_max_power.native_value is None:
            return self._requested_power_percent
        if not sw_enable.is_on:
            return 0.0
        # V noci (režim „len cez deň“) alebo pri aktívnej tepelnej poistke je výkon 0 –
        # špirála si v súčtovom limite nerezervuje nič
        if self._is_forced_off():
            return 0.0
        try:
            max_power = float(nb_max_power.native_value)
        except (ValueError, TypeError):
            return self._requested_power_percent

        master_instance = self._get_master_instance()
        if master_instance is not None:
            request = min(master_instance._current_request_percent(), max_power)
        elif self._last_automation_output is not None:
            request = min(self._last_automation_output, max_power)
        else:
            return self._requested_power_percent
        return max(0.0, min(100.0, request))

    def apply_total_power_limit(self, output_power: float) -> float:
        """Obmedzí output_power tohto coilu tak, aby súčtový výkon všetkých
        Heating Coil zariadení nepresiahol nastavený limit.

        Algoritmus (progressive filling):
        1. Zozbiera požadované výkony všetkých coilov (po power_automation)
        2. Ak celkový výkon ≤ limit → žiadna zmena
        3. Ak je prekročený → coily s nižším požiadavkom dostanú čo chcú,
           zvyšná kapacita sa rozdelí medzi ostatné coily

        Args:
            output_power: požadovaný výstupný výkon tohto coilu (0-100 %)

        Returns:
            Obmedzený výstupný výkon (0-100 %)
        """
        total_power_limit = self.get_total_power_limit()

        # Ak limit je 0, ochrana je vypnutá
        if total_power_limit <= 0:
            return output_power

        domain_data = get_all_entry_data(self.hass)

        # Ochrana pri štarte – ak nie všetky coily dokončili prvý cyklus,
        # preskočiť limit (inak by coil videl _requested=0 od ešte neinicializovaných coilov)
        for entry_id, entry_data in list(domain_data.items()):
            if not isinstance(entry_data, dict):
                continue
            if entry_data.get(CONF_DEVICE_TYPE) != DEVICE_TYPE_HEATING_COIL:
                continue
            if entry_data.get(CONF_VIRTUAL_HEATING_COIL, False):
                continue
            coil_inst = entry_data.get("instance")
            if coil_inst is not None and not coil_inst._first_cycle_done:
                LOGGER.debug("Startup protection: not all coils completed first cycle, skipping total power limit")
                return output_power

        # Zozbierať POŽADOVANÉ výkony všetkých Heating Coil zariadení
        coils = []
        for entry_id, entry_data in list(domain_data.items()):
            if not isinstance(entry_data, dict):
                continue
            if entry_data.get(CONF_DEVICE_TYPE) != DEVICE_TYPE_HEATING_COIL:
                continue

            # Virtuálne špirály preskočiť – ich výkon je len odrazom Slave špirál
            if entry_data.get(CONF_VIRTUAL_HEATING_COIL, False):
                continue

            coil_instance = entry_data.get("instance")
            if coil_instance is None:
                continue

            coil_power_kw = coil_instance.settings.heating_coil_power
            is_this_coil = (entry_id == self._entry_id)

            if is_this_coil:
                requested_percent = output_power
            else:
                requested_percent = self._read_coil_requested_power(coil_instance)

            requested_kw = (requested_percent / 100.0) * coil_power_kw
            coils.append({
                "entry_id": entry_id,
                "requested_kw": requested_kw,
                "coil_power_kw": coil_power_kw,
                "requested_percent": requested_percent,
                "is_this": is_this_coil,
                "granted_kw": 0.0,
            })

        # Celkový požadovaný výkon
        total_requested_kw = sum(c["requested_kw"] for c in coils)

        if total_requested_kw <= total_power_limit:
            LOGGER.debug(
                "Total power check: requested=%.2f kW, limit=%.2f kW → OK",
                total_requested_kw, total_power_limit,
            )
            return output_power

        # Progressive filling: zoradiť podľa požadovaného výkonu vzostupne
        coils_sorted = sorted(coils, key=lambda c: c["requested_kw"])
        remaining_kw = total_power_limit
        remaining_count = len(coils_sorted)

        for coil in coils_sorted:
            if remaining_count <= 0:
                coil["granted_kw"] = 0.0
                continue
            fair_share = remaining_kw / remaining_count
            granted = min(coil["requested_kw"], fair_share)
            coil["granted_kw"] = granted
            remaining_kw -= granted
            remaining_count -= 1

        # Nájsť výsledok pre tento coil
        for coil in coils_sorted:
            if coil["is_this"]:
                if coil["coil_power_kw"] > 0:
                    limited_output_power = round(
                        (coil["granted_kw"] / coil["coil_power_kw"]) * 100.0, 2
                    )
                else:
                    limited_output_power = 0.0
                limited_output_power = max(0.0, min(100.0, limited_output_power))

                LOGGER.debug(
                    "Total power LIMIT: requested=%.2f kW > limit=%.2f kW, "
                    "this coil: %.1f%% → %.1f%% (%.2f kW → %.2f kW)",
                    total_requested_kw, total_power_limit,
                    output_power, limited_output_power,
                    coil["requested_kw"], coil["granted_kw"],
                )
                return limited_output_power

        return output_power

    def check_thermal_protection(self) -> bool:
        """Skontroluje stav bezpečnostnej poistky proti prehriatiu.

        Číta teplotný senzor a aktualizuje interný stav poistky s hysterézou:
          - Poistka sa AKTIVUJE keď teplota >= thermal_protection_max_temp
          - Poistka sa DEAKTIVUJE keď teplota <= (thermal_protection_max_temp - THERMAL_PROTECTION_HYSTERESIS)

        Returns:
            True  – poistka je aktívna (špirálu treba vypnúť)
            False – poistka nie je aktívna
        """
        sensor_entity = self.settings.thermal_protection_sensor_entity

        # Ak nie je nastavený senzor, poistka je neaktívna
        if (not sensor_entity) or (sensor_entity == THERMAL_PROTECTION_NO_SENSOR):
            if self._thermal_protection_active:
                self._thermal_protection_active = False
                self.sensor_states[ENTITY_THERMAL_PROTECTION_ACTIVE] = False
                if self.hass is not None and self._entry_id is not None:
                    async_dispatcher_send(self.hass, f"{DOMAIN}_feedback_update_{self._entry_id}")
            return False

        if self.hass is None:
            return self._thermal_protection_active

        state_obj = self.hass.states.get(sensor_entity)
        current_temp = None
        if state_obj is not None and state_obj.state not in (STATE_UNKNOWN, STATE_UNAVAILABLE, None, ""):
            try:
                current_temp = float(state_obj.state)
                if not math.isfinite(current_temp):
                    current_temp = None
            except (ValueError, TypeError):
                self._warn_once(
                    sensor_entity,
                    "Thermal protection: cannot convert sensor %s state '%s' to float",
                    sensor_entity, state_obj.state,
                )

        if current_temp is None:
            # Sensor unusable: keep the current state for a grace period, then fail safe (protection ON)
            now = time.monotonic()
            if self._thermal_sensor_unavailable_since is None:
                self._thermal_sensor_unavailable_since = now
            if (
                not self._thermal_protection_active
                and now - self._thermal_sensor_unavailable_since >= THERMAL_SENSOR_UNAVAILABLE_TIMEOUT
            ):
                self._thermal_protection_active = True
                LOGGER.warning(
                    "Thermal protection ACTIVATED: sensor %s unavailable for more than %d s (fail-safe)",
                    sensor_entity, THERMAL_SENSOR_UNAVAILABLE_TIMEOUT,
                )
                self.sensor_states[ENTITY_THERMAL_PROTECTION_ACTIVE] = True
                if self._entry_id is not None:
                    async_dispatcher_send(self.hass, f"{DOMAIN}_feedback_update_{self._entry_id}")
            else:
                LOGGER.debug("Thermal protection: sensor %s unavailable, keeping current state=%s", sensor_entity, self._thermal_protection_active)
            return self._thermal_protection_active

        self._thermal_sensor_unavailable_since = None
        self._clear_warning(sensor_entity)

        max_temp = float(self.settings.thermal_protection_max_temp)
        deactivate_temp = max_temp - THERMAL_PROTECTION_HYSTERESIS

        prev_active = self._thermal_protection_active

        if not self._thermal_protection_active:
            # Poistka nie je aktívna – aktivovať ak teplota dosiahla maximum
            if current_temp >= max_temp:
                self._thermal_protection_active = True
                LOGGER.warning(
                    "Thermal protection ACTIVATED: sensor=%s, temp=%.1f >= max_temp=%.1f",
                    sensor_entity, current_temp, max_temp,
                )
        else:
            # Poistka je aktívna – deaktivovať ak teplota klesla pod prah
            if current_temp <= deactivate_temp:
                self._thermal_protection_active = False
                LOGGER.info(
                    "Thermal protection DEACTIVATED: sensor=%s, temp=%.1f <= deactivate_temp=%.1f",
                    sensor_entity, current_temp, deactivate_temp,
                )

        # Ak sa stav zmenil, aktualizovať sensor a notifikovať HA
        if self._thermal_protection_active != prev_active:
            self.sensor_states[ENTITY_THERMAL_PROTECTION_ACTIVE] = self._thermal_protection_active
            if self.hass is not None and self._entry_id is not None:
                async_dispatcher_send(self.hass, f"{DOMAIN}_feedback_update_{self._entry_id}")

        return self._thermal_protection_active

    async def _notify_other_coils(self) -> None:
        """Notifikuje všetky ostatné Heating Coil zariadenia aby prepočítali
        svoj výkon a DAC výstup.

        Volané po zmene výkonu tohto coilu, aby sa správne prerozdelil
        súčtový limit výkonu medzi všetky coily.

        Používa _notify_others=False aby sa zabránilo nekonečnej slučke.

        Prepočet prebehne v dvoch prechodoch (druhý už z aktuálnych požiadaviek všetkých
        špirál = konečný výsledok). Do DAC sa tu nič neodosiela – zápisy sa len zaradia
        a odošle ich volajúci top-level cyklus v _commit_dac_writes.
        """
        domain_data = get_all_entry_data(self.hass)

        others = []
        for entry_id, entry_data in list(domain_data.items()):
            if entry_id == self._entry_id:
                continue
            if not isinstance(entry_data, dict):
                continue
            if entry_data.get(CONF_DEVICE_TYPE) != DEVICE_TYPE_HEATING_COIL:
                continue
            coil_instance = entry_data.get("instance")
            if coil_instance is not None:
                others.append((entry_id, coil_instance))

        for _pass in (1, 2):
            for entry_id, coil_instance in others:
                try:
                    await coil_instance.my_controller(_notify_others=False)
                except Exception as e:
                    LOGGER.error(
                        "Error notifying coil %s to recalculate: %s",
                        entry_id[:8], e,
                    )

