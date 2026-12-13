"""The Heating Coil Controller
Author: Jozef Moravcik
email: jozef.moravcik@moravcik.eu

__init__.py
"""
from __future__ import annotations

import asyncio
from datetime import timedelta
import logging

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant, ServiceCall
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_time_interval, async_track_state_change_event
from homeassistant.helpers.typing import ConfigType

from .const import *
from .dac_registry import async_load_dac_definitions
from .heating_coil_controller import HeatingCoilControllerInstance
from .helpers import HeatingCoilConfigEntry, get_all_entry_data, get_shared_data
from .modbus_node import ModbusNodeInstance

LOGGER = logging.getLogger(__name__)

# Integrácia sa nastavuje len cez UI (config entries) – žiadna YAML konfigurácia
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
PLATFORMS: list[Platform] = [Platform.SWITCH, Platform.SENSOR, Platform.NUMBER, Platform.BINARY_SENSOR]
GENERAL_PLATFORMS: list[Platform] = [Platform.BUTTON, Platform.SENSOR]
MODBUS_NODE_PLATFORMS: list[Platform] = [Platform.SENSOR]


def _parse_non_negative(value, default: float) -> float:
    """Konvertuje hodnotu na nezáporný float (neplatná hodnota → default)."""
    try:
        result = float(value)
    except (ValueError, TypeError):
        return float(default)
    return result if result >= 0 else float(default)


def _parse_modbus_timeout(value) -> float:
    """Konvertuje Modbus timeout na float (povolené desatinné hodnoty, napr. 0.3 s).

    Neplatná alebo nekladná hodnota → DEFAULT_MODBUS_TIMEOUT.
    """
    try:
        timeout = float(value)
    except (ValueError, TypeError):
        return float(DEFAULT_MODBUS_TIMEOUT)
    if timeout <= 0:
        return float(DEFAULT_MODBUS_TIMEOUT)
    return timeout


def _log_modbus_settings(entry_id: str, settings) -> None:
    """Vypíše aktuálne Modbus nastavenia do debug logu."""
    conn_type = settings.modbus_connection_type

    LOGGER.debug(
        "=== MODBUS NASTAVENIA [entry_id: %s] ===",
        entry_id,
    )
    LOGGER.debug("  Typ pripojenia : %s", conn_type)

    if conn_type == "existing_node":
        LOGGER.debug("  Modbus Node    : %s", settings.modbus_node_name)

    elif conn_type == "usb":
        LOGGER.debug("  Port (port)                       : %s", settings.port)
        LOGGER.debug("  Baudrate (baudrate)               : %s", settings.baudrate)
        LOGGER.debug("  Data Size (bytesize)              : %s", settings.bytesize)
        LOGGER.debug("  Stop Bits (stopbits)              : %s", settings.stopbits)
        LOGGER.debug("  Parity (parity)                   : %s", settings.parity)
        LOGGER.debug("  Delay (delay)                     : %s s", settings.delay)
        LOGGER.debug("  Msg Wait (message_wait_millisecond): %s ms", settings.message_wait_millisecond)
        LOGGER.debug("  Timeout (timeout)                 : %s s", settings.timeout)

    elif conn_type in ("tcp", "udp"):
        LOGGER.debug("  Host (host)                       : %s", settings.host)
        LOGGER.debug("  Port (port)                       : %s", settings.port)
        LOGGER.debug("  RTU Conversion (rtu_conversion)   : %s", getattr(settings, "rtu_conversion", False))
        LOGGER.debug("  Msg Wait (message_wait_millisecond): %s ms", settings.message_wait_millisecond)
        LOGGER.debug("  Timeout (timeout)                 : %s s", settings.timeout)

    LOGGER.debug("  Device ID (modbus_device_id)       : %s", settings.modbus_device_id)
    LOGGER.debug("  DAC type (dac.yaml)               : %s", getattr(settings, "dac_type", ""))
    LOGGER.debug("=== KONIEC MODBUS NASTAVENÍ ===")

async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register integration-level services (once, independent of config entries)."""
    hass.services.async_register(DOMAIN, SERVICE_TURN_OFF_ALL, turn_off_all_service)
    hass.services.async_register(DOMAIN, SERVICE_TURN_ON_ALL, turn_on_all_service)
    # Definície DAC prevodníkov (dac.yaml) – pred nastavením zariadení
    try:
        await async_load_dac_definitions(hass)
    except Exception:  # noqa: BLE001 – chyba dac.yaml nesmie zablokovať štart integrácie
        LOGGER.exception("Unexpected error while loading %s", "dac.yaml")
    return True


# Premenované konfiguračné kľúče: starý názov → nový názov
_RENAMED_CONFIG_KEYS = {
    CONF_LEGACY_ZERO_POWER_POINT: CONF_MINIMUM_POWER_POINT,   # "Zero power point" → "Minimum power point"
}

# Odstránené kľúče – hodnota sa nepreberá (iný význam), použije sa predvolená hodnota nového parametra
_REMOVED_CONFIG_KEYS = (
    CONF_LEGACY_GAMMA,   # "Gamma" nahradená parametrom "SSR correction"
)


def _async_migrate_renamed_keys(hass: HomeAssistant, entry: HeatingCoilConfigEntry) -> None:
    """Prepíše premenované kľúče v data aj options config entry (hodnota sa zachová)."""
    data = dict(entry.data)
    options = dict(entry.options)
    changed = False
    for old_key, new_key in _RENAMED_CONFIG_KEYS.items():
        for store in (data, options):
            if old_key in store:
                value = store.pop(old_key)
                store.setdefault(new_key, value)
                changed = True
    for old_key in _REMOVED_CONFIG_KEYS:
        for store in (data, options):
            if old_key in store:
                store.pop(old_key)
                changed = True
    if changed:
        LOGGER.info("%s: renamed configuration keys migrated (%s)", entry.title, ", ".join(_RENAMED_CONFIG_KEYS))
        hass.config_entries.async_update_entry(entry, data=data, options=options)


async def async_setup_entry(hass: HomeAssistant, entry: HeatingCoilConfigEntry) -> bool:
    """Set up Heating Coil Controller from a config entry."""
    _async_migrate_renamed_keys(hass, entry)
    
    # -----------------------------------------------------------------------
    # Zistenie typu zariadenia
    # -----------------------------------------------------------------------
    def _get(key, default):
        """Pomocná funkcia: číta z options, fallback na data, potom default."""
        return entry.options.get(key, entry.data.get(key, default))

    device_type = _get(CONF_DEVICE_TYPE, DEVICE_TYPE_HEATING_COIL)

    # -----------------------------------------------------------------------
    # General – runtime dáta so základnými nastaveniami
    # -----------------------------------------------------------------------
    if device_type == DEVICE_TYPE_GENERAL:
        heating_coil_total_power = float(_get(CONF_HEATING_COIL_TOTAL_POWER, DEFAULT_HEATING_COIL_TOTAL_POWER))

        shared = get_shared_data(hass)
        shared[CONF_HEATING_COIL_TOTAL_POWER] = heating_coil_total_power
        # Domain-level lock pre serializáciu my_controller() naprieč inštanciami
        shared.setdefault("controller_lock", asyncio.Lock())
        entry.runtime_data = {
            CONF_DEVICE_TYPE: device_type,
            CONF_DEVICE_NAME: _get(CONF_DEVICE_NAME, "General"),
            CONF_HEATING_COIL_TOTAL_POWER: heating_coil_total_power,
        }

        await hass.config_entries.async_forward_entry_setups(entry, GENERAL_PLATFORMS)

        return True

    # -----------------------------------------------------------------------
    # Modbus Node – runtime dáta s Modbus nastaveniami
    # -----------------------------------------------------------------------
    if device_type == DEVICE_TYPE_MODBUS_NODE:
        modbus_device_id = int(_get(CONF_MODBUS_DEVICE_ID, DEFAULT_MODBUS_DEVICE_ID))
        modbus_node_number = int(_get(CONF_MODBUS_NODE_NUMBER, 1))
        dac_type = _get(CONF_DAC_TYPE, DEFAULT_DAC_TYPE)
        modbus_connection_type = _get(CONF_MODBUS_CONNECTION_TYPE, DEFAULT_MODBUS_CONNECTION_TYPE)
        modbus_node_name = _get(CONF_MODBUS_NODE_NAME, "")
        modbus_port = _get(CONF_MODBUS_PORT, "")
        modbus_baudrate = int(_get(CONF_MODBUS_BAUDRATE, DEFAULT_MODBUS_BAUDRATE))
        modbus_bytesize = int(_get(CONF_MODBUS_BYTESIZE, DEFAULT_MODBUS_BYTESIZE))
        modbus_stopbits = int(_get(CONF_MODBUS_STOPBITS, DEFAULT_MODBUS_STOPBITS))
        modbus_parity = _get(CONF_MODBUS_PARITY, DEFAULT_MODBUS_PARITY)
        # Delay (čakanie po otvorení spojenia) – parameter existuje len pre USB
        modbus_delay = 0.0
        if modbus_connection_type == MODBUS_CONNECTION_USB:
            modbus_delay = _parse_non_negative(
                _get("usb_" + CONF_MODBUS_DELAY, _get(CONF_MODBUS_DELAY, DEFAULT_MODBUS_DELAY)),
                DEFAULT_MODBUS_DELAY,
            )
        modbus_message_wait = int(_get(CONF_MODBUS_MESSAGE_WAIT, DEFAULT_MODBUS_MESSAGE_WAIT))
        modbus_timeout = _parse_modbus_timeout(_get(CONF_MODBUS_TIMEOUT, DEFAULT_MODBUS_TIMEOUT))
        modbus_host = _get(CONF_MODBUS_HOST, "")
        # RTU Conversion – len pre TCP/UDP; hodnota sa číta z prefixu aktuálneho typu pripojenia
        modbus_rtu_conversion = False
        if modbus_connection_type in (MODBUS_CONNECTION_TCP, MODBUS_CONNECTION_UDP):
            modbus_rtu_conversion = bool(_get(
                f"{modbus_connection_type}_{CONF_MODBUS_RTU_CONVERSION}",
                _get(CONF_MODBUS_RTU_CONVERSION, DEFAULT_MODBUS_RTU_CONVERSION),
            ))

        # Vytvorenie ModbusNodeInstance (parametre DAC – adresa, rozsah, 0x10 – sú v dac.yaml)
        modbus_node_instance = ModbusNodeInstance(hass, entry.entry_id)
        modbus_node_instance.settings.modbus_connection_type = modbus_connection_type
        modbus_node_instance.settings.modbus_node_name = modbus_node_name
        modbus_node_instance.settings.port = str(modbus_port)
        modbus_node_instance.settings.baudrate = modbus_baudrate
        modbus_node_instance.settings.bytesize = modbus_bytesize
        modbus_node_instance.settings.stopbits = modbus_stopbits
        modbus_node_instance.settings.parity = modbus_parity
        modbus_node_instance.settings.delay = modbus_delay
        modbus_node_instance.settings.message_wait_millisecond = modbus_message_wait
        modbus_node_instance.settings.timeout = modbus_timeout
        modbus_node_instance.settings.host = modbus_host
        modbus_node_instance.settings.rtu_conversion = modbus_rtu_conversion
        modbus_node_instance.settings.modbus_device_id = modbus_device_id
        modbus_node_instance.settings.dac_type = dac_type

        entry.runtime_data = {
            CONF_DEVICE_TYPE: device_type,
            CONF_DEVICE_NAME: _get(CONF_DEVICE_NAME, "Modbus Node"),
            CONF_MODBUS_NODE_NUMBER: modbus_node_number,
            CONF_MODBUS_DEVICE_ID: modbus_device_id,
            CONF_DAC_TYPE: dac_type,
            "modbus_node_instance": modbus_node_instance,
            CONF_MODBUS_CONNECTION_TYPE: modbus_connection_type,
            CONF_MODBUS_NODE_NAME: modbus_node_name,
            CONF_MODBUS_PORT: modbus_port,
            CONF_MODBUS_BAUDRATE: modbus_baudrate,
            CONF_MODBUS_BYTESIZE: modbus_bytesize,
            CONF_MODBUS_STOPBITS: modbus_stopbits,
            CONF_MODBUS_PARITY: modbus_parity,
            CONF_MODBUS_DELAY: modbus_delay,
            CONF_MODBUS_MESSAGE_WAIT: modbus_message_wait,
            CONF_MODBUS_TIMEOUT: modbus_timeout,
            CONF_MODBUS_HOST: modbus_host,
            CONF_MODBUS_RTU_CONVERSION: modbus_rtu_conversion,
        }

        await hass.config_entries.async_forward_entry_setups(entry, MODBUS_NODE_PLATFORMS)
        return True

    # -----------------------------------------------------------------------
    # Heating Coil – plná inicializácia
    # -----------------------------------------------------------------------

    # -----------------------------------------------------------------------
    # Načítanie základných konfiguračných parametrov
    # -----------------------------------------------------------------------
    device_name                  = _get(CONF_DEVICE_NAME, DEFAULT_DEVICE_NAME)
    heating_coil_power           = float(_get(CONF_HEATING_COIL_POWER, DEFAULT_HEATING_COIL_POWER))
    heating_coil_total_power     = float(_get(CONF_HEATING_COIL_TOTAL_POWER, DEFAULT_HEATING_COIL_TOTAL_POWER))
    virtual_heating_coil         = bool(_get(CONF_VIRTUAL_HEATING_COIL, DEFAULT_VIRTUAL_HEATING_COIL))

    # -----------------------------------------------------------------------
    # Načítanie rozšírených konfiguračných parametrov
    # -----------------------------------------------------------------------
    grid_export_status_entity = _get(CONF_GRID_EXPORT_STATUS_ENTITY, DEFAULT_CONF_GRID_EXPORT_STATUS_ENTITY)
    output_power_during_day_only = bool(_get(CONF_OUTPUT_POWER_DURING_DAY_ONLY, DEFAULT_OUTPUT_POWER_DURING_DAY_ONLY))

    # -----------------------------------------------------------------------
    # Načítanie Modbus konfiguračných parametrov
    # SelectSelector ukladá hodnoty vždy ako str -> int konverzia kde treba
    # NumberSelector ukladá hodnoty ako float -> int konverzia kde treba
    # -----------------------------------------------------------------------
    modbus_node_entry_id        = _get(CONF_MODBUS_NODE_ENTRY_ID, DEFAULT_MODBUS_NODE_ENTRY_ID)
    modbus_connection_type      = _get(CONF_MODBUS_CONNECTION_TYPE, DEFAULT_MODBUS_CONNECTION_TYPE)
    modbus_node_name            = _get(CONF_MODBUS_NODE_NAME, "")
    modbus_port                 = _get(CONF_MODBUS_PORT, "")
    modbus_baudrate             = int(_get(CONF_MODBUS_BAUDRATE, DEFAULT_MODBUS_BAUDRATE))
    modbus_bytesize             = int(_get(CONF_MODBUS_BYTESIZE, DEFAULT_MODBUS_BYTESIZE))
    modbus_stopbits             = int(_get(CONF_MODBUS_STOPBITS, DEFAULT_MODBUS_STOPBITS))
    modbus_parity               = _get(CONF_MODBUS_PARITY, DEFAULT_MODBUS_PARITY)
    modbus_delay                = int(_get(CONF_MODBUS_DELAY, DEFAULT_MODBUS_DELAY))
    modbus_message_wait         = int(_get(CONF_MODBUS_MESSAGE_WAIT, DEFAULT_MODBUS_MESSAGE_WAIT))
    modbus_timeout              = _parse_modbus_timeout(_get(CONF_MODBUS_TIMEOUT, DEFAULT_MODBUS_TIMEOUT))
    modbus_host                 = _get(CONF_MODBUS_HOST, "")
    modbus_device_id            = int(_get(CONF_MODBUS_DEVICE_ID, DEFAULT_MODBUS_DEVICE_ID))
    dac_output_port_id          = int(_get(CONF_DAC_OUTPUT_PORT_ID, DEFAULT_DAC_OUTPUT_PORT_ID))
    dac_output_type             = _get(CONF_DAC_OUTPUT_TYPE, DEFAULT_DAC_OUTPUT_TYPE)
    minimum_power_point            = int(_get(CONF_MINIMUM_POWER_POINT, DEFAULT_MINIMUM_POWER_POINT))
    maximum_power_point         = int(_get(CONF_MAXIMUM_POWER_POINT, DEFAULT_MAXIMUM_POWER_POINT))
    ssr_correction                        = int(_get(CONF_SSR_CORRECTION, DEFAULT_SSR_CORRECTION))
    # Power control strategy
    power_control_strategy       = _get(CONF_POWER_CONTROL_STRATEGY, DEFAULT_POWER_CONTROL_STRATEGY)
    # Master heating coil
    master_heating_coil_id       = _get(CONF_MASTER_HEATING_COIL_ID, DEFAULT_MASTER_HEATING_COIL_ID)
    # Solar sensor
    solar_sensor_entity              = _get(CONF_SOLAR_SENSOR_ENTITY, DEFAULT_SOLAR_SENSOR_ENTITY)
    solar_sensor_unit                = _get(CONF_SOLAR_SENSOR_UNIT, DEFAULT_SOLAR_SENSOR_UNIT)
    maximum_solar_radiation_value_raw = float(_get(CONF_MAXIMUM_SOLAR_RADIATION_VALUE, DEFAULT_MAXIMUM_SOLAR_RADIATION_VALUE))
    # Prepočet na W – ak je jednotka kW, vynásobíme 1000
    if solar_sensor_unit == "kW":
        maximum_solar_radiation_value = maximum_solar_radiation_value_raw * 1000
    else:
        maximum_solar_radiation_value = maximum_solar_radiation_value_raw
    solar_sensor_attenuation         = int(_get(CONF_SOLAR_SENSOR_ATTENUATION, DEFAULT_SOLAR_SENSOR_ATTENUATION))
    solar_sensor_ramp_up_power_step  = int(_get(CONF_SOLAR_SENSOR_RAMP_UP_POWER_STEP, DEFAULT_SOLAR_SENSOR_RAMP_UP_POWER_STEP))
    solar_sensor_ramp_up_power_cycle = int(_get(CONF_SOLAR_SENSOR_RAMP_UP_POWER_CYCLE, DEFAULT_SOLAR_SENSOR_RAMP_UP_POWER_CYCLE))
    solar_sensor_ramp_down_power_step  = int(_get(CONF_SOLAR_SENSOR_RAMP_DOWN_POWER_STEP, DEFAULT_SOLAR_SENSOR_RAMP_DOWN_POWER_STEP))
    solar_sensor_ramp_down_power_cycle = int(_get(CONF_SOLAR_SENSOR_RAMP_DOWN_POWER_CYCLE, DEFAULT_SOLAR_SENSOR_RAMP_DOWN_POWER_CYCLE))
    # PV power
    pv_power_entity              = _get(CONF_PV_POWER_ENTITY, DEFAULT_PV_POWER_ENTITY)
    pv_power_unit                = _get(CONF_PV_POWER_UNIT, DEFAULT_PV_POWER_UNIT)
    pv_power_max_power_raw       = float(_get(CONF_PV_POWER_MAX_POWER, DEFAULT_PV_POWER_MAX_POWER))
    # Prepočet na W – ak je jednotka kW, vynásobíme 1000
    if pv_power_unit == "kW":
        pv_power_max_power = pv_power_max_power_raw * 1000
    else:
        pv_power_max_power = pv_power_max_power_raw
    pv_power_ratio         = int(_get(CONF_PV_POWER_RATIO, DEFAULT_PV_POWER_RATIO))
    pv_power_ramp_up_power_step  = int(_get(CONF_PV_POWER_RAMP_UP_POWER_STEP, DEFAULT_PV_POWER_RAMP_UP_POWER_STEP))
    pv_power_ramp_up_power_cycle = int(_get(CONF_PV_POWER_RAMP_UP_POWER_CYCLE, DEFAULT_PV_POWER_RAMP_UP_POWER_CYCLE))
    pv_power_ramp_down_power_step  = int(_get(CONF_PV_POWER_RAMP_DOWN_POWER_STEP, DEFAULT_PV_POWER_RAMP_DOWN_POWER_STEP))
    pv_power_ramp_down_power_cycle = int(_get(CONF_PV_POWER_RAMP_DOWN_POWER_CYCLE, DEFAULT_PV_POWER_RAMP_DOWN_POWER_CYCLE))
    # Power grid
    power_grid_entity              = _get(CONF_POWER_GRID_ENTITY, DEFAULT_POWER_GRID_ENTITY)
    power_grid_unit                = _get(CONF_POWER_GRID_UNIT, DEFAULT_POWER_GRID_UNIT)
    power_grid_dead_zone_w         = int(_get(CONF_POWER_GRID_DEAD_ZONE_W, DEFAULT_POWER_GRID_DEAD_ZONE_W))
    power_grid_offset_w            = int(_get(CONF_POWER_GRID_OFFSET_W, DEFAULT_POWER_GRID_OFFSET_W))
    power_grid_offset_export_limit_w = int(_get(CONF_POWER_GRID_OFFSET_EXPORT_LIMIT_W, DEFAULT_POWER_GRID_OFFSET_EXPORT_LIMIT_W))
    power_grid_ramp_up_power_step  = int(_get(CONF_POWER_GRID_RAMP_UP_POWER_STEP, DEFAULT_POWER_GRID_RAMP_UP_POWER_STEP))
    power_grid_ramp_up_power_cycle = int(_get(CONF_POWER_GRID_RAMP_UP_POWER_CYCLE, DEFAULT_POWER_GRID_RAMP_UP_POWER_CYCLE))
    power_grid_ramp_down_power_step  = int(_get(CONF_POWER_GRID_RAMP_DOWN_POWER_STEP, DEFAULT_POWER_GRID_RAMP_DOWN_POWER_STEP))
    power_grid_ramp_down_power_cycle = int(_get(CONF_POWER_GRID_RAMP_DOWN_POWER_CYCLE, DEFAULT_POWER_GRID_RAMP_DOWN_POWER_CYCLE))
    # Battery power
    battery_power_entity              = _get(CONF_BATTERY_POWER_ENTITY, DEFAULT_BATTERY_POWER_ENTITY)
    battery_power_unit                = _get(CONF_BATTERY_POWER_UNIT, DEFAULT_BATTERY_POWER_UNIT)
    battery_power_dead_zone_w         = int(_get(CONF_BATTERY_POWER_DEAD_ZONE_W, DEFAULT_BATTERY_POWER_DEAD_ZONE_W))
    battery_power_offset_w            = int(_get(CONF_BATTERY_POWER_OFFSET_W, DEFAULT_BATTERY_POWER_OFFSET_W))
    battery_power_ramp_up_power_step  = int(_get(CONF_BATTERY_POWER_RAMP_UP_POWER_STEP, DEFAULT_BATTERY_POWER_RAMP_UP_POWER_STEP))
    battery_power_ramp_up_power_cycle = int(_get(CONF_BATTERY_POWER_RAMP_UP_POWER_CYCLE, DEFAULT_BATTERY_POWER_RAMP_UP_POWER_CYCLE))
    battery_power_ramp_down_power_step  = int(_get(CONF_BATTERY_POWER_RAMP_DOWN_POWER_STEP, DEFAULT_BATTERY_POWER_RAMP_DOWN_POWER_STEP))
    battery_power_ramp_down_power_cycle = int(_get(CONF_BATTERY_POWER_RAMP_DOWN_POWER_CYCLE, DEFAULT_BATTERY_POWER_RAMP_DOWN_POWER_CYCLE))

    # Strategy 1 – ramp parameters (iba steps, cycles neexistujú)
    strategy_1_ramp_up_fast_power_step     = int(_get(CONF_STRATEGY_1_RAMP_UP_FAST_POWER_STEP, DEFAULT_STRATEGY_1_RAMP_UP_FAST_POWER_STEP))
    strategy_1_ramp_up_slow_power_step     = int(_get(CONF_STRATEGY_1_RAMP_UP_SLOW_POWER_STEP, DEFAULT_STRATEGY_1_RAMP_UP_SLOW_POWER_STEP))
    strategy_1_ramp_down_fast_power_step   = int(_get(CONF_STRATEGY_1_RAMP_DOWN_FAST_POWER_STEP, DEFAULT_STRATEGY_1_RAMP_DOWN_FAST_POWER_STEP))
    strategy_1_ramp_down_slow_power_step   = int(_get(CONF_STRATEGY_1_RAMP_DOWN_SLOW_POWER_STEP, DEFAULT_STRATEGY_1_RAMP_DOWN_SLOW_POWER_STEP))
    strategy_1_power_grid_ramp_up_fast_threshold      = int(_get(CONF_STRATEGY_1_POWER_GRID_RAMP_UP_FAST_THRESHOLD, DEFAULT_STRATEGY_1_POWER_GRID_RAMP_UP_FAST_THRESHOLD))
    strategy_1_battery_ramp_up_fast_threshold         = int(_get(CONF_STRATEGY_1_BATTERY_RAMP_UP_FAST_THRESHOLD, DEFAULT_STRATEGY_1_BATTERY_RAMP_UP_FAST_THRESHOLD))
    strategy_1_solar_sensor_ramp_down_fast_threshold  = int(_get(CONF_STRATEGY_1_SOLAR_SENSOR_RAMP_DOWN_FAST_THRESHOLD, DEFAULT_STRATEGY_1_SOLAR_SENSOR_RAMP_DOWN_FAST_THRESHOLD))
    strategy_1_power_grid_ramp_down_fast_threshold    = int(_get(CONF_STRATEGY_1_POWER_GRID_RAMP_DOWN_FAST_THRESHOLD, DEFAULT_STRATEGY_1_POWER_GRID_RAMP_DOWN_FAST_THRESHOLD))
    strategy_1_battery_ramp_down_fast_threshold       = int(_get(CONF_STRATEGY_1_BATTERY_RAMP_DOWN_FAST_THRESHOLD, DEFAULT_STRATEGY_1_BATTERY_RAMP_DOWN_FAST_THRESHOLD))

    strategy_1_grid_export_status_entity = _get(CONF_STRATEGY_1_GRID_EXPORT_STATUS_ENTITY, DEFAULT_STRATEGY_1_GRID_EXPORT_STATUS_ENTITY)
    strategy_1_power_grid_entity         = _get(CONF_STRATEGY_1_POWER_GRID_ENTITY, DEFAULT_STRATEGY_1_POWER_GRID_ENTITY)
    strategy_1_power_grid_unit           = _get(CONF_STRATEGY_1_POWER_GRID_UNIT, DEFAULT_STRATEGY_1_POWER_GRID_UNIT)
    strategy_1_power_grid_dead_zone_w    = int(_get(CONF_STRATEGY_1_POWER_GRID_DEAD_ZONE_W, DEFAULT_STRATEGY_1_POWER_GRID_DEAD_ZONE_W))
    strategy_1_power_grid_offset_w       = int(_get(CONF_STRATEGY_1_POWER_GRID_OFFSET_W, DEFAULT_STRATEGY_1_POWER_GRID_OFFSET_W))
    strategy_1_power_grid_offset_export_limit_w = int(_get(CONF_STRATEGY_1_POWER_GRID_OFFSET_EXPORT_LIMIT_W, DEFAULT_STRATEGY_1_POWER_GRID_OFFSET_EXPORT_LIMIT_W))
    strategy_1_battery_charging_enablement_state = _get(CONF_STRATEGY_1_BATTERY_CHARGING_ENABLEMENT_STATE, DEFAULT_STRATEGY_1_BATTERY_CHARGING_ENABLEMENT_STATE)
    strategy_1_battery_state_of_charge           = _get(CONF_STRATEGY_1_BATTERY_STATE_OF_CHARGE, DEFAULT_STRATEGY_1_BATTERY_STATE_OF_CHARGE)
    strategy_1_battery_max_charge_current_entity = _get(CONF_STRATEGY_1_BATTERY_MAX_CHARGE_CURRENT_ENTITY, DEFAULT_STRATEGY_1_BATTERY_MAX_CHARGE_CURRENT_ENTITY)
    strategy_1_battery_charge_current_limit_entity = _get(CONF_STRATEGY_1_BATTERY_CHARGE_CURRENT_LIMIT_ENTITY, DEFAULT_STRATEGY_1_BATTERY_CHARGE_CURRENT_LIMIT_ENTITY)
    strategy_1_battery_voltage_entity    = _get(CONF_STRATEGY_1_BATTERY_VOLTAGE_ENTITY, DEFAULT_STRATEGY_1_BATTERY_VOLTAGE_ENTITY)
    strategy_1_battery_power_entity      = _get(CONF_STRATEGY_1_BATTERY_POWER_ENTITY, DEFAULT_STRATEGY_1_BATTERY_POWER_ENTITY)
    strategy_1_battery_power_unit        = _get(CONF_STRATEGY_1_BATTERY_POWER_UNIT, DEFAULT_STRATEGY_1_BATTERY_POWER_UNIT)
    strategy_1_battery_power_dead_zone_w = int(_get(CONF_STRATEGY_1_BATTERY_POWER_DEAD_ZONE_W, DEFAULT_STRATEGY_1_BATTERY_POWER_DEAD_ZONE_W))
    strategy_1_battery_power_dead_zone_idle_w = int(_get(CONF_STRATEGY_1_BATTERY_POWER_DEAD_ZONE_IDLE_W, DEFAULT_STRATEGY_1_BATTERY_POWER_DEAD_ZONE_IDLE_W))
    strategy_1_battery_power_offset_w    = int(_get(CONF_STRATEGY_1_BATTERY_POWER_OFFSET_W, DEFAULT_STRATEGY_1_BATTERY_POWER_OFFSET_W))
    strategy_1_battery_stall_threshold_w = int(_get(CONF_STRATEGY_1_BATTERY_STALL_THRESHOLD_W, DEFAULT_STRATEGY_1_BATTERY_STALL_THRESHOLD_W))
    strategy_1_battery_stall_duration_s  = int(_get(CONF_STRATEGY_1_BATTERY_STALL_DURATION_S, DEFAULT_STRATEGY_1_BATTERY_STALL_DURATION_S))
    strategy_1_solar_sensor_entity       = _get(CONF_STRATEGY_1_SOLAR_SENSOR_ENTITY, DEFAULT_STRATEGY_1_SOLAR_SENSOR_ENTITY)
    strategy_1_solar_sensor_unit         = _get(CONF_STRATEGY_1_SOLAR_SENSOR_UNIT, DEFAULT_STRATEGY_1_SOLAR_SENSOR_UNIT)
    strategy_1_maximum_solar_radiation_value_raw = float(_get(CONF_STRATEGY_1_MAXIMUM_SOLAR_RADIATION_VALUE, DEFAULT_STRATEGY_1_MAXIMUM_SOLAR_RADIATION_VALUE))
    if strategy_1_solar_sensor_unit == "kW":
        strategy_1_maximum_solar_radiation_value = strategy_1_maximum_solar_radiation_value_raw * 1000
    else:
        strategy_1_maximum_solar_radiation_value = strategy_1_maximum_solar_radiation_value_raw
    strategy_1_solar_sensor_attenuation  = int(_get(CONF_STRATEGY_1_SOLAR_SENSOR_ATTENUATION, DEFAULT_STRATEGY_1_SOLAR_SENSOR_ATTENUATION))

    # Strategy 2 – Grid + Solar (bez batérie)
    strategy_2_grid_export_status_entity           = _get(CONF_STRATEGY_2_GRID_EXPORT_STATUS_ENTITY, DEFAULT_STRATEGY_2_GRID_EXPORT_STATUS_ENTITY)
    strategy_2_power_grid_entity                   = _get(CONF_STRATEGY_2_POWER_GRID_ENTITY, DEFAULT_STRATEGY_2_POWER_GRID_ENTITY)
    strategy_2_power_grid_unit                     = _get(CONF_STRATEGY_2_POWER_GRID_UNIT, DEFAULT_STRATEGY_2_POWER_GRID_UNIT)
    strategy_2_power_grid_dead_zone_w              = int(_get(CONF_STRATEGY_2_POWER_GRID_DEAD_ZONE_W, DEFAULT_STRATEGY_2_POWER_GRID_DEAD_ZONE_W))
    strategy_2_power_grid_offset_w                 = int(_get(CONF_STRATEGY_2_POWER_GRID_OFFSET_W, DEFAULT_STRATEGY_2_POWER_GRID_OFFSET_W))
    strategy_2_power_grid_offset_export_limit_w    = int(_get(CONF_STRATEGY_2_POWER_GRID_OFFSET_EXPORT_LIMIT_W, DEFAULT_STRATEGY_2_POWER_GRID_OFFSET_EXPORT_LIMIT_W))
    strategy_2_solar_sensor_entity                 = _get(CONF_STRATEGY_2_SOLAR_SENSOR_ENTITY, DEFAULT_STRATEGY_2_SOLAR_SENSOR_ENTITY)
    strategy_2_solar_sensor_unit                   = _get(CONF_STRATEGY_2_SOLAR_SENSOR_UNIT, DEFAULT_STRATEGY_2_SOLAR_SENSOR_UNIT)
    strategy_2_maximum_solar_radiation_value       = float(_get(CONF_STRATEGY_2_MAXIMUM_SOLAR_RADIATION_VALUE, DEFAULT_STRATEGY_2_MAXIMUM_SOLAR_RADIATION_VALUE))
    strategy_2_solar_sensor_attenuation            = int(_get(CONF_STRATEGY_2_SOLAR_SENSOR_ATTENUATION, DEFAULT_STRATEGY_2_SOLAR_SENSOR_ATTENUATION))
    strategy_2_ramp_up_fast_power_step             = int(_get(CONF_STRATEGY_2_RAMP_UP_FAST_POWER_STEP, DEFAULT_STRATEGY_2_RAMP_UP_FAST_POWER_STEP))
    strategy_2_ramp_up_slow_power_step             = int(_get(CONF_STRATEGY_2_RAMP_UP_SLOW_POWER_STEP, DEFAULT_STRATEGY_2_RAMP_UP_SLOW_POWER_STEP))
    strategy_2_ramp_down_fast_power_step           = int(_get(CONF_STRATEGY_2_RAMP_DOWN_FAST_POWER_STEP, DEFAULT_STRATEGY_2_RAMP_DOWN_FAST_POWER_STEP))
    strategy_2_ramp_down_slow_power_step           = int(_get(CONF_STRATEGY_2_RAMP_DOWN_SLOW_POWER_STEP, DEFAULT_STRATEGY_2_RAMP_DOWN_SLOW_POWER_STEP))
    strategy_2_power_grid_ramp_up_fast_threshold   = int(_get(CONF_STRATEGY_2_POWER_GRID_RAMP_UP_FAST_THRESHOLD, DEFAULT_STRATEGY_2_POWER_GRID_RAMP_UP_FAST_THRESHOLD))
    strategy_2_power_grid_ramp_down_fast_threshold = int(_get(CONF_STRATEGY_2_POWER_GRID_RAMP_DOWN_FAST_THRESHOLD, DEFAULT_STRATEGY_2_POWER_GRID_RAMP_DOWN_FAST_THRESHOLD))
    strategy_2_solar_sensor_ramp_down_fast_threshold = int(_get(CONF_STRATEGY_2_SOLAR_SENSOR_RAMP_DOWN_FAST_THRESHOLD, DEFAULT_STRATEGY_2_SOLAR_SENSOR_RAMP_DOWN_FAST_THRESHOLD))

    # Thermal protection (safety fuse) – len pre fyzické špirály
    thermal_protection_sensor_entity = _get(CONF_THERMAL_PROTECTION_SENSOR_ENTITY, DEFAULT_THERMAL_PROTECTION_SENSOR_ENTITY)
    thermal_protection_max_temp      = int(_get(CONF_THERMAL_PROTECTION_MAX_TEMP, DEFAULT_THERMAL_PROTECTION_MAX_TEMP))

    tracked_entities_interval                          = int(_get(CONF_TRACKED_ENTITIES_INTERVAL, DEFAULT_TRACKED_ENTITIES_INTERVAL))

# ******************************************************************************************
# **** Uloženie všetkých nastavení do inštancie a do "core.config_entries"******************
# ******************************************************************************************    
    instance = HeatingCoilControllerInstance()
    # Nastavenie hass objektu a entry_id do inštancie
    instance.hass = hass
    instance._entry_id = entry.entry_id
    
    # Nastavenia základných parametrov
    instance.settings.device_name = device_name
    instance.settings.heating_coil_power = heating_coil_power
    instance.settings.heating_coil_total_power = heating_coil_total_power
    instance.settings.virtual_heating_coil = virtual_heating_coil
    # Nastavenia rozšírených parametrov
    instance.settings.grid_export_status_entity = grid_export_status_entity
    instance.settings.output_power_during_day_only = output_power_during_day_only
    # Nastavenia Modbus parametrov
    instance.settings.modbus_connection_type       = modbus_connection_type
    instance.settings.modbus_node_name             = modbus_node_name
    instance.settings.port                         = str(modbus_port)
    instance.settings.baudrate                     = modbus_baudrate
    instance.settings.bytesize                     = modbus_bytesize
    instance.settings.stopbits                     = modbus_stopbits
    instance.settings.parity                       = modbus_parity
    instance.settings.delay                        = modbus_delay
    instance.settings.message_wait_millisecond     = modbus_message_wait
    instance.settings.timeout                      = modbus_timeout
    instance.settings.host                         = modbus_host
    instance.settings.modbus_device_id             = modbus_device_id
    instance.settings.dac_output_port_id           = dac_output_port_id
    instance.settings.dac_output_type              = dac_output_type
    instance.settings.minimum_power_point             = minimum_power_point
    instance.settings.maximum_power_point          = maximum_power_point
    instance.settings.ssr_correction                         = ssr_correction
    # Power control strategy
    instance.settings.power_control_strategy        = power_control_strategy
    # Master heating coil
    instance.settings.master_heating_coil_id        = master_heating_coil_id
    # Solar sensor
    instance.settings.solar_sensor_entity              = solar_sensor_entity
    instance.settings.solar_sensor_unit                = solar_sensor_unit
    instance.settings.maximum_solar_radiation_value    = maximum_solar_radiation_value
    instance.settings.solar_sensor_attenuation         = solar_sensor_attenuation
    instance.settings.solar_sensor_ramp_up_power_step  = solar_sensor_ramp_up_power_step
    instance.settings.solar_sensor_ramp_up_power_cycle = solar_sensor_ramp_up_power_cycle
    instance.settings.solar_sensor_ramp_down_power_step  = solar_sensor_ramp_down_power_step
    instance.settings.solar_sensor_ramp_down_power_cycle = solar_sensor_ramp_down_power_cycle
    # PV power
    instance.settings.pv_power_entity                = pv_power_entity
    instance.settings.pv_power_unit                  = pv_power_unit
    instance.settings.pv_power_max_power             = pv_power_max_power
    instance.settings.pv_power_ratio                 = pv_power_ratio
    instance.settings.pv_power_ramp_up_power_step    = pv_power_ramp_up_power_step
    instance.settings.pv_power_ramp_up_power_cycle   = pv_power_ramp_up_power_cycle
    instance.settings.pv_power_ramp_down_power_step  = pv_power_ramp_down_power_step
    instance.settings.pv_power_ramp_down_power_cycle = pv_power_ramp_down_power_cycle
    # Power grid
    instance.settings.power_grid_entity              = power_grid_entity
    instance.settings.power_grid_unit                = power_grid_unit
    instance.settings.power_grid_dead_zone_w         = power_grid_dead_zone_w
    instance.settings.power_grid_offset_w            = power_grid_offset_w
    instance.settings.power_grid_offset_export_limit_w = power_grid_offset_export_limit_w
    instance.settings.power_grid_ramp_up_power_step  = power_grid_ramp_up_power_step
    instance.settings.power_grid_ramp_up_power_cycle = power_grid_ramp_up_power_cycle
    instance.settings.power_grid_ramp_down_power_step  = power_grid_ramp_down_power_step
    instance.settings.power_grid_ramp_down_power_cycle = power_grid_ramp_down_power_cycle
    # Battery power
    instance.settings.battery_power_entity              = battery_power_entity
    instance.settings.battery_power_unit                = battery_power_unit
    instance.settings.battery_power_dead_zone_w         = battery_power_dead_zone_w
    instance.settings.battery_power_offset_w            = battery_power_offset_w
    instance.settings.battery_power_ramp_up_power_step  = battery_power_ramp_up_power_step
    instance.settings.battery_power_ramp_up_power_cycle = battery_power_ramp_up_power_cycle
    instance.settings.battery_power_ramp_down_power_step  = battery_power_ramp_down_power_step
    instance.settings.battery_power_ramp_down_power_cycle = battery_power_ramp_down_power_cycle
    instance.settings.strategy_1_ramp_up_fast_power_step = strategy_1_ramp_up_fast_power_step
    instance.settings.strategy_1_ramp_up_slow_power_step = strategy_1_ramp_up_slow_power_step
    instance.settings.strategy_1_ramp_down_fast_power_step = strategy_1_ramp_down_fast_power_step
    instance.settings.strategy_1_ramp_down_slow_power_step = strategy_1_ramp_down_slow_power_step
    instance.settings.strategy_1_power_grid_ramp_up_fast_threshold = strategy_1_power_grid_ramp_up_fast_threshold
    instance.settings.strategy_1_battery_ramp_up_fast_threshold = strategy_1_battery_ramp_up_fast_threshold
    instance.settings.strategy_1_solar_sensor_ramp_down_fast_threshold = strategy_1_solar_sensor_ramp_down_fast_threshold
    instance.settings.strategy_1_power_grid_ramp_down_fast_threshold = strategy_1_power_grid_ramp_down_fast_threshold
    instance.settings.strategy_1_battery_ramp_down_fast_threshold = strategy_1_battery_ramp_down_fast_threshold

    instance.settings.strategy_1_grid_export_status_entity = strategy_1_grid_export_status_entity
    instance.settings.strategy_1_power_grid_entity = strategy_1_power_grid_entity
    instance.settings.strategy_1_power_grid_unit = strategy_1_power_grid_unit
    instance.settings.strategy_1_power_grid_dead_zone_w = strategy_1_power_grid_dead_zone_w
    instance.settings.strategy_1_power_grid_offset_w = strategy_1_power_grid_offset_w
    instance.settings.strategy_1_power_grid_offset_export_limit_w = strategy_1_power_grid_offset_export_limit_w
    instance.settings.strategy_1_battery_charging_enablement_state = strategy_1_battery_charging_enablement_state
    instance.settings.strategy_1_battery_state_of_charge = strategy_1_battery_state_of_charge
    instance.settings.strategy_1_battery_max_charge_current_entity = strategy_1_battery_max_charge_current_entity
    instance.settings.strategy_1_battery_charge_current_limit_entity = strategy_1_battery_charge_current_limit_entity
    instance.settings.strategy_1_battery_voltage_entity = strategy_1_battery_voltage_entity
    instance.settings.strategy_1_battery_power_entity = strategy_1_battery_power_entity
    instance.settings.strategy_1_battery_power_unit = strategy_1_battery_power_unit
    instance.settings.strategy_1_battery_power_dead_zone_w = strategy_1_battery_power_dead_zone_w
    instance.settings.strategy_1_battery_power_dead_zone_idle_w = strategy_1_battery_power_dead_zone_idle_w
    instance.settings.strategy_1_battery_power_offset_w = strategy_1_battery_power_offset_w
    instance.settings.strategy_1_battery_stall_threshold_w = strategy_1_battery_stall_threshold_w
    instance.settings.strategy_1_battery_stall_duration_s = strategy_1_battery_stall_duration_s
    instance.settings.strategy_1_solar_sensor_entity = strategy_1_solar_sensor_entity
    instance.settings.strategy_1_solar_sensor_unit = strategy_1_solar_sensor_unit
    instance.settings.strategy_1_maximum_solar_radiation_value = strategy_1_maximum_solar_radiation_value
    instance.settings.strategy_1_solar_sensor_attenuation = strategy_1_solar_sensor_attenuation

    # Strategy 2
    instance.settings.strategy_2_grid_export_status_entity           = strategy_2_grid_export_status_entity
    instance.settings.strategy_2_power_grid_entity                   = strategy_2_power_grid_entity
    instance.settings.strategy_2_power_grid_unit                     = strategy_2_power_grid_unit
    instance.settings.strategy_2_power_grid_dead_zone_w              = strategy_2_power_grid_dead_zone_w
    instance.settings.strategy_2_power_grid_offset_w                 = strategy_2_power_grid_offset_w
    instance.settings.strategy_2_power_grid_offset_export_limit_w    = strategy_2_power_grid_offset_export_limit_w
    instance.settings.strategy_2_solar_sensor_entity                 = strategy_2_solar_sensor_entity
    instance.settings.strategy_2_solar_sensor_unit                   = strategy_2_solar_sensor_unit
    instance.settings.strategy_2_maximum_solar_radiation_value       = strategy_2_maximum_solar_radiation_value
    instance.settings.strategy_2_solar_sensor_attenuation            = strategy_2_solar_sensor_attenuation
    instance.settings.strategy_2_ramp_up_fast_power_step             = strategy_2_ramp_up_fast_power_step
    instance.settings.strategy_2_ramp_up_slow_power_step             = strategy_2_ramp_up_slow_power_step
    instance.settings.strategy_2_ramp_down_fast_power_step           = strategy_2_ramp_down_fast_power_step
    instance.settings.strategy_2_ramp_down_slow_power_step           = strategy_2_ramp_down_slow_power_step
    instance.settings.strategy_2_power_grid_ramp_up_fast_threshold   = strategy_2_power_grid_ramp_up_fast_threshold
    instance.settings.strategy_2_power_grid_ramp_down_fast_threshold = strategy_2_power_grid_ramp_down_fast_threshold
    instance.settings.strategy_2_solar_sensor_ramp_down_fast_threshold = strategy_2_solar_sensor_ramp_down_fast_threshold

    instance.settings.tracked_entities_interval = tracked_entities_interval

    # Thermal protection (safety fuse)
    instance.settings.thermal_protection_sensor_entity = thermal_protection_sensor_entity
    instance.settings.thermal_protection_max_temp      = thermal_protection_max_temp

    # Nastavenie entity IDs po nastavení device_name

    # Debug výpis Modbus nastavení
    _log_modbus_settings(entry.entry_id, instance.settings)

    # Heating Coil potrebuje načítaný Modbus Node (okrem virtuálnej špirály)
    if not virtual_heating_coil:
        _async_ensure_modbus_node_loaded(hass, modbus_node_entry_id)

    # Domain-level lock pre serializáciu my_controller() naprieč inštanciami
    get_shared_data(hass).setdefault("controller_lock", asyncio.Lock())
    entry.runtime_data = {
        "instance": instance,
        CONF_DEVICE_TYPE: DEVICE_TYPE_HEATING_COIL,
        CONF_DEVICE_NAME: device_name,
        CONF_VIRTUAL_HEATING_COIL: virtual_heating_coil,
        CONF_HEATING_COIL_TOTAL_POWER: heating_coil_total_power,
        CONF_GRID_EXPORT_STATUS_ENTITY: grid_export_status_entity,
        CONF_OUTPUT_POWER_DURING_DAY_ONLY: output_power_during_day_only,
        # Modbus parametre
        CONF_MODBUS_CONNECTION_TYPE:    modbus_connection_type,
        CONF_MODBUS_NODE_NAME:          modbus_node_name,
        CONF_MODBUS_PORT:               modbus_port,
        CONF_MODBUS_BAUDRATE:           modbus_baudrate,
        CONF_MODBUS_BYTESIZE:           modbus_bytesize,
        CONF_MODBUS_STOPBITS:           modbus_stopbits,
        CONF_MODBUS_PARITY:             modbus_parity,
        CONF_MODBUS_DELAY:              modbus_delay,
        CONF_MODBUS_MESSAGE_WAIT:       modbus_message_wait,
        CONF_MODBUS_TIMEOUT:            modbus_timeout,
        CONF_MODBUS_HOST:               modbus_host,
        CONF_MODBUS_DEVICE_ID:          modbus_device_id,
        CONF_DAC_OUTPUT_PORT_ID:        dac_output_port_id,
        CONF_MODBUS_NODE_ENTRY_ID:      modbus_node_entry_id,
        CONF_DAC_OUTPUT_TYPE:           dac_output_type,
        CONF_MINIMUM_POWER_POINT:          minimum_power_point,
        CONF_MAXIMUM_POWER_POINT:       maximum_power_point,
        CONF_SSR_CORRECTION:                     ssr_correction,
        # Power control strategy
        CONF_POWER_CONTROL_STRATEGY:    power_control_strategy,
        # Master heating coil
        CONF_MASTER_HEATING_COIL_ID:    master_heating_coil_id,
        # Solar sensor
        CONF_SOLAR_SENSOR_ENTITY:                solar_sensor_entity,
        CONF_SOLAR_SENSOR_UNIT:                  solar_sensor_unit,
        CONF_MAXIMUM_SOLAR_RADIATION_VALUE:      maximum_solar_radiation_value,
        CONF_SOLAR_SENSOR_ATTENUATION:           solar_sensor_attenuation,
        CONF_SOLAR_SENSOR_RAMP_UP_POWER_STEP:    solar_sensor_ramp_up_power_step,
        CONF_SOLAR_SENSOR_RAMP_UP_POWER_CYCLE:   solar_sensor_ramp_up_power_cycle,
        CONF_SOLAR_SENSOR_RAMP_DOWN_POWER_STEP:  solar_sensor_ramp_down_power_step,
        CONF_SOLAR_SENSOR_RAMP_DOWN_POWER_CYCLE: solar_sensor_ramp_down_power_cycle,
        # PV power
        CONF_PV_POWER_ENTITY:                pv_power_entity,
        CONF_PV_POWER_UNIT:                  pv_power_unit,
        CONF_PV_POWER_MAX_POWER:             pv_power_max_power,
        CONF_PV_POWER_RATIO:                 pv_power_ratio,
        CONF_PV_POWER_RAMP_UP_POWER_STEP:    pv_power_ramp_up_power_step,
        CONF_PV_POWER_RAMP_UP_POWER_CYCLE:   pv_power_ramp_up_power_cycle,
        CONF_PV_POWER_RAMP_DOWN_POWER_STEP:  pv_power_ramp_down_power_step,
        CONF_PV_POWER_RAMP_DOWN_POWER_CYCLE: pv_power_ramp_down_power_cycle,
        # Power grid
        CONF_POWER_GRID_ENTITY:                power_grid_entity,
        CONF_POWER_GRID_UNIT:                  power_grid_unit,
        CONF_POWER_GRID_DEAD_ZONE_W:           power_grid_dead_zone_w,
        CONF_POWER_GRID_OFFSET_W:              power_grid_offset_w,
        CONF_POWER_GRID_OFFSET_EXPORT_LIMIT_W: power_grid_offset_export_limit_w,
        CONF_POWER_GRID_RAMP_UP_POWER_STEP:    power_grid_ramp_up_power_step,
        CONF_POWER_GRID_RAMP_UP_POWER_CYCLE:   power_grid_ramp_up_power_cycle,
        CONF_POWER_GRID_RAMP_DOWN_POWER_STEP:  power_grid_ramp_down_power_step,
        CONF_POWER_GRID_RAMP_DOWN_POWER_CYCLE: power_grid_ramp_down_power_cycle,
        # Battery power
        CONF_BATTERY_POWER_ENTITY:                battery_power_entity,
        CONF_BATTERY_POWER_UNIT:                  battery_power_unit,
        CONF_BATTERY_POWER_DEAD_ZONE_W:           battery_power_dead_zone_w,
        CONF_BATTERY_POWER_OFFSET_W:              battery_power_offset_w,
        CONF_BATTERY_POWER_RAMP_UP_POWER_STEP:    battery_power_ramp_up_power_step,
        CONF_BATTERY_POWER_RAMP_UP_POWER_CYCLE:   battery_power_ramp_up_power_cycle,
        CONF_BATTERY_POWER_RAMP_DOWN_POWER_STEP:  battery_power_ramp_down_power_step,
        CONF_BATTERY_POWER_RAMP_DOWN_POWER_CYCLE: battery_power_ramp_down_power_cycle,
        CONF_HEATING_COIL_POWER:                  heating_coil_power,            
        # Strategy 1
        CONF_STRATEGY_1_RAMP_UP_FAST_POWER_STEP:    strategy_1_ramp_up_fast_power_step,
        CONF_STRATEGY_1_RAMP_UP_SLOW_POWER_STEP:    strategy_1_ramp_up_slow_power_step,
        CONF_STRATEGY_1_RAMP_DOWN_FAST_POWER_STEP:  strategy_1_ramp_down_fast_power_step,
        CONF_STRATEGY_1_RAMP_DOWN_SLOW_POWER_STEP:  strategy_1_ramp_down_slow_power_step,
        CONF_STRATEGY_1_POWER_GRID_RAMP_UP_FAST_THRESHOLD:    strategy_1_power_grid_ramp_up_fast_threshold,
        CONF_STRATEGY_1_BATTERY_RAMP_UP_FAST_THRESHOLD:        strategy_1_battery_ramp_up_fast_threshold,
        CONF_STRATEGY_1_SOLAR_SENSOR_RAMP_DOWN_FAST_THRESHOLD: strategy_1_solar_sensor_ramp_down_fast_threshold,
        CONF_STRATEGY_1_POWER_GRID_RAMP_DOWN_FAST_THRESHOLD:    strategy_1_power_grid_ramp_down_fast_threshold,
        CONF_STRATEGY_1_BATTERY_RAMP_DOWN_FAST_THRESHOLD:       strategy_1_battery_ramp_down_fast_threshold,
        CONF_STRATEGY_1_GRID_EXPORT_STATUS_ENTITY:    strategy_1_grid_export_status_entity,
        CONF_STRATEGY_1_POWER_GRID_ENTITY:            strategy_1_power_grid_entity,
        CONF_STRATEGY_1_POWER_GRID_UNIT:              strategy_1_power_grid_unit,
        CONF_STRATEGY_1_POWER_GRID_DEAD_ZONE_W:       strategy_1_power_grid_dead_zone_w,
        CONF_STRATEGY_1_POWER_GRID_OFFSET_W:          strategy_1_power_grid_offset_w,
        CONF_STRATEGY_1_POWER_GRID_OFFSET_EXPORT_LIMIT_W: strategy_1_power_grid_offset_export_limit_w,
        CONF_STRATEGY_1_BATTERY_CHARGING_ENABLEMENT_STATE: strategy_1_battery_charging_enablement_state,
        CONF_STRATEGY_1_BATTERY_STATE_OF_CHARGE:           strategy_1_battery_state_of_charge,
        CONF_STRATEGY_1_BATTERY_MAX_CHARGE_CURRENT_ENTITY: strategy_1_battery_max_charge_current_entity,
        CONF_STRATEGY_1_BATTERY_CHARGE_CURRENT_LIMIT_ENTITY: strategy_1_battery_charge_current_limit_entity,
        CONF_STRATEGY_1_BATTERY_VOLTAGE_ENTITY:       strategy_1_battery_voltage_entity,
        CONF_STRATEGY_1_BATTERY_POWER_ENTITY:         strategy_1_battery_power_entity,
        CONF_STRATEGY_1_BATTERY_POWER_UNIT:           strategy_1_battery_power_unit,
        CONF_STRATEGY_1_BATTERY_POWER_DEAD_ZONE_W:    strategy_1_battery_power_dead_zone_w,
        CONF_STRATEGY_1_BATTERY_POWER_DEAD_ZONE_IDLE_W: strategy_1_battery_power_dead_zone_idle_w,
        CONF_STRATEGY_1_BATTERY_POWER_OFFSET_W:       strategy_1_battery_power_offset_w,
        CONF_STRATEGY_1_BATTERY_STALL_THRESHOLD_W:    strategy_1_battery_stall_threshold_w,
        CONF_STRATEGY_1_BATTERY_STALL_DURATION_S:     strategy_1_battery_stall_duration_s,
        CONF_STRATEGY_1_SOLAR_SENSOR_ENTITY:          strategy_1_solar_sensor_entity,
        CONF_STRATEGY_1_SOLAR_SENSOR_UNIT:            strategy_1_solar_sensor_unit,
        CONF_STRATEGY_1_MAXIMUM_SOLAR_RADIATION_VALUE: strategy_1_maximum_solar_radiation_value,
        CONF_STRATEGY_1_SOLAR_SENSOR_ATTENUATION:     strategy_1_solar_sensor_attenuation,
        CONF_TRACKED_ENTITIES_INTERVAL:                         tracked_entities_interval,
        # Thermal protection
        CONF_THERMAL_PROTECTION_SENSOR_ENTITY: thermal_protection_sensor_entity,
        CONF_THERMAL_PROTECTION_MAX_TEMP:      thermal_protection_max_temp,
    }

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    


    async def async_update_settings_sensors(_now=None):
        """Asynchrónna aktualizácia settings senzorov."""
        async_dispatcher_send(hass, f"{DOMAIN}_settings_update_{entry.entry_id}")
    
    async def async_run_my_controller(_now=None):
        """Periodické spúšťanie my_controller."""
        await instance.my_controller()


    # On Home Assistant stop: stop the controller and put the DAC into a safe state
    async def async_handle_ha_stop(_event: Event) -> None:
        await instance.async_shutdown()

    entry.async_on_unload(
        hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, async_handle_ha_stop)
    )

    # Plán jednorazových volaní
    entry.async_on_unload(async_call_later(hass, 2, async_update_settings_sensors))

    # Periodické spúšťanie my_controller každé UPDATE_INTERVAL sekúnd
    entry.async_on_unload(async_call_later(hass, 3, async_run_my_controller))


    # Okamžitá reakcia na zmenu solárneho senzora (mrak/zatmenie)
    # Nezávislý handler – nevolá my_controller, ale len upraví výkon podľa poklesu
    async def async_solar_state_changed(event):
        """Okamžitá reakcia na zmenu stavu solárneho senzora."""
        old_state = event.data.get("old_state")
        new_state = event.data.get("new_state")
        if old_state and new_state and old_state.state == new_state.state:
            return
        LOGGER.debug("Solar sensor state changed, triggering independent solar handler")
        await instance.async_handle_solar_decrease()

    solar_tracked = []
    if solar_sensor_entity:
        solar_tracked.append(solar_sensor_entity)
    if strategy_1_solar_sensor_entity:
        solar_tracked.append(strategy_1_solar_sensor_entity)
    if strategy_2_solar_sensor_entity:
        solar_tracked.append(strategy_2_solar_sensor_entity)
    solar_tracked = list(set(filter(None, solar_tracked)))

    if solar_tracked:
        LOGGER.debug("Solar sensor immediate tracking enabled for: %s", solar_tracked)
        entry.async_on_unload(
            async_track_state_change_event(
                hass,
                solar_tracked,
                async_solar_state_changed,
            )
        )

    # Periodické spúšťanie async_run_my_controller podľa tracked_entities_interval
    LOGGER.debug("Tracked entities interval enabled: every %s seconds", tracked_entities_interval)
    entry.async_on_unload(
        async_track_time_interval(
            hass,
            async_run_my_controller,
            timedelta(seconds=tracked_entities_interval)
        )
    )

    
    LOGGER.debug("Heating Coil %s set up", device_name)


    return True


def _async_ensure_modbus_node_loaded(hass: HomeAssistant, modbus_node_entry_id: str) -> None:
    """Overí, že Modbus Node, ktorý Heating Coil používa, je už načítaný.

    Pri štarte HA sa config entries načítavajú súbežne – ak Heating Coil príde na rad
    skôr ako jeho Modbus Node, setup sa odloží (ConfigEntryNotReady) a HA ho zopakuje.
    Ak Modbus Node vôbec neexistuje (zmazaný), setup pokračuje – chýbajúci node
    sa zaloguje raz pri prvom pokuse o zápis do DAC.
    """
    if not modbus_node_entry_id:
        return
    node_entry = hass.config_entries.async_get_entry(modbus_node_entry_id)
    if node_entry is None:
        return
    if node_entry.state is not ConfigEntryState.LOADED:
        raise ConfigEntryNotReady(
            f"Modbus Node '{node_entry.title}' is not loaded yet (state: {node_entry.state.value})"
        )


async def _async_set_all_coils(hass: HomeAssistant, turn_on: bool) -> None:
    """Zapne/vypne všetky Heating Coil zariadenia cez ich enable switch."""
    service = "turn_on" if turn_on else "turn_off"
    for entry_data in get_all_entry_data(hass).values():
        if entry_data.get(CONF_DEVICE_TYPE) != DEVICE_TYPE_HEATING_COIL:
            continue

        coil_instance = entry_data.get("instance")
        if coil_instance is None:
            continue

        enable_entity_id = coil_instance.SWITCH_ENTITY_ENABLE
        if enable_entity_id:
            await hass.services.async_call(
                "switch", service,
                {"entity_id": enable_entity_id},
            )
            LOGGER.debug("Turned %s: %s", "ON" if turn_on else "OFF", enable_entity_id)


async def handle_turn_off_all(hass: HomeAssistant) -> None:
    """Spoločná logika pre vypnutie všetkých špirál – volaná z buttonu aj zo služby."""
    LOGGER.debug("All heating coils OFF")
    await _async_set_all_coils(hass, False)


async def handle_turn_on_all(hass: HomeAssistant) -> None:
    """Spoločná logika pre zapnutie všetkých špirál – volaná z buttonu aj zo služby."""
    LOGGER.debug("All heating coils ON")
    await _async_set_all_coils(hass, True)


async def turn_off_all_service(call: ServiceCall) -> None:
    """Handle turn_off_all service call."""
    await handle_turn_off_all(call.hass)


async def turn_on_all_service(call: ServiceCall) -> None:
    """Handle turn_on_all service call."""
    await handle_turn_on_all(call.hass)


async def async_unload_entry(hass: HomeAssistant, entry: HeatingCoilConfigEntry) -> bool:
    """Unload a config entry.

    runtime_data odstráni Home Assistant sám po úspešnom unloade.
    """
    device_type = entry.data.get(CONF_DEVICE_TYPE, DEVICE_TYPE_HEATING_COIL)
    entry_data = getattr(entry, "runtime_data", None) or {}

    # General
    if device_type == DEVICE_TYPE_GENERAL:
        return await hass.config_entries.async_unload_platforms(entry, GENERAL_PLATFORMS)

    # Modbus Node – close the client (under the node lock)
    if device_type == DEVICE_TYPE_MODBUS_NODE:
        node_instance = entry_data.get("modbus_node_instance")
        if node_instance is not None:
            await node_instance.async_release_connection()
        return await hass.config_entries.async_unload_platforms(entry, MODBUS_NODE_PLATFORMS)

    # Heating Coil – stop the controller and put the DAC into a safe state (0 %)
    # while the Modbus node is still available. The shared node client is closed
    # by the Modbus Node entry itself.
    instance = entry_data.get("instance")
    if instance is not None:
        await instance.async_shutdown()

    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
