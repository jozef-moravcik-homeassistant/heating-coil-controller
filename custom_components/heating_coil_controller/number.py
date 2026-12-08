"""The Heating Coil Controller
Author: Jozef Moravcik
email: jozef.moravcik@moravcik.eu

number.py

Number platform for Heating Coil Controller.
"""
from __future__ import annotations

import logging

from homeassistant.components.number import NumberEntity, NumberMode, NumberDeviceClass
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory

from .const import (
    build_entity_id,
    DOMAIN,
    CONF_DEVICE_TYPE,
    DEVICE_TYPE_HEATING_COIL,
    ENTITY_MAX_POWER,
    DEFAULT_MAX_POWER,
    MIN_MAX_POWER,
    MAX_MAX_POWER,
    POWER_CONTROL_STRATEGY_MANUAL,
    ENTITY_AUTO_POWER_CONTROL,
)
from .helpers import (
    HeatingCoilConfigEntry,
    get_all_entry_data,
    get_entry_data,
    get_master_entry_id,
    get_slave_entry_ids,
    heating_coil_device_info,
)

LOGGER = logging.getLogger(__name__)

# Entity sa nedotazujú (should_poll = False) – bez obmedzenia paralelných aktualizácií
PARALLEL_UPDATES = 0


def _coerce_value(value: float, step: float) -> int | float:
    """Ak je krok celé číslo, vráť int aby HA nezobrazoval desatinné miesto."""
    if value is None:
        return value
    if step == int(step):
        return int(value)
    return value


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HeatingCoilConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up number entities."""
    data = entry.runtime_data
    device_type = data.get(CONF_DEVICE_TYPE, DEVICE_TYPE_HEATING_COIL)

    # General a Modbus Node nemajú number entity
    if device_type != DEVICE_TYPE_HEATING_COIL:
        return

    instance = data["instance"]
    

    entities = [
        NumberEntityDefinition(
            instance,
            entry_id = entry.entry_id,
            entity_id = ENTITY_MAX_POWER,
            min_value = MIN_MAX_POWER,
            max_value = MAX_MAX_POWER,
            step = 1,
            default_value = DEFAULT_MAX_POWER,
            enabled_by_default = True,
            mode = NumberMode.BOX,
            native_unit_of_measurement = "%",
            # device_class = NumberDeviceClass.TEMPERATURE,
            # entity_category = EntityCategory.CONFIG,      # EntityCategory.CONFIG - Konfiguračné entity, EntityCategory.DIAGNOSTIC - Diagnostické entity, None (default) - Normálne entity
        ),
    ]

    numbers_dict = {entity._entity_id: entity for entity in entities}
    entry.runtime_data["numbers"] = numbers_dict
    async_add_entities(entities)

class NumberEntityDefinition(NumberEntity, RestoreEntity):
    _attr_should_poll = False
    _attr_has_entity_name = True

    @property
    def device_info(self) -> DeviceInfo:
        return heating_coil_device_info(
            self._instance.hass, self._entry_id, self._instance.settings.device_name
        )

    def __init__(
        self,
        instance,
        entry_id: str,
        entity_id: str,
        min_value: float = 0,
        max_value: float = 1,
        step: float = 1,
        default_value: float = None,
        enabled_by_default: bool = True,
        mode: NumberMode = NumberMode.SLIDER,
        native_unit_of_measurement: str | None = None,
        device_class: NumberDeviceClass | None = None,
        entity_category: EntityCategory | None = None,
    ) -> None:
        """Initialize the number entity."""
        self._instance = instance
        self._entry_id = entry_id
        
        self._attr_unique_id = f"{entry_id}_{entity_id}"
        self._attr_translation_key = entity_id
        self.entity_id = build_entity_id("number", instance.settings.device_name, entity_id)
        self._entity_id = entity_id
        self._attr_native_min_value = min_value
        self._attr_native_max_value = max_value
        self._attr_native_step = step
        self._attr_mode = mode
        self._default_value = default_value
        # Uložiť ako int ak je krok celé číslo → HA nezobrazí desatinné miesto
        self._attr_native_value = _coerce_value(default_value, step)
        self._attr_entity_registry_enabled_default = enabled_by_default
        self._attr_entity_registry_visible_default = enabled_by_default
        
        if native_unit_of_measurement is not None:
            self._attr_native_unit_of_measurement = native_unit_of_measurement
        if device_class is not None:
            self._attr_device_class = device_class
        if entity_category is not None:
            self._attr_entity_category = entity_category
        
        self._group_syncing = False  # Ochrana proti nekonečnej slučke pri synchronizácii skupiny

    async def async_added_to_hass(self) -> None:
        """Run when entity about to be added to hass."""
        await super().async_added_to_hass()

        # Obnovenie stavu po reštarte
        last_state = await self.async_get_last_state()
        if last_state is not None and last_state.state not in (None, "unknown", "unavailable"):
            try:
                restored = float(last_state.state)
                self._attr_native_value = _coerce_value(restored, self._attr_native_step)
                LOGGER.debug("Restored state for %s: %s", self.entity_id, self._attr_native_value)
            except (ValueError, TypeError):
                self._attr_native_value = _coerce_value(self._default_value, self._attr_native_step)
                LOGGER.debug("Failed to restore state for %s, using default: %s", self.entity_id, self._default_value)
        else:
            self._attr_native_value = _coerce_value(self._default_value, self._attr_native_step)
            LOGGER.debug("No saved state for %s, using default: %s", self.entity_id, self._default_value)

        # Subscribe to updates
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"{DOMAIN}_feedback_update_{self._entry_id}",
                self._handle_feedback_update,
            )
        )


    @callback
    def _handle_feedback_update(self) -> None:
        """Handle feedback update."""
        self.async_write_ha_state()

    async def async_set_native_value(self, value: float) -> None:
        """Set the value of the number entity."""
        self._attr_native_value = _coerce_value(value, self._attr_native_step)
        self.async_write_ha_state()
        LOGGER.debug("Number %s set to %s", self.entity_id, self._attr_native_value)
        # Synchronizácia max_power v rámci master skupiny
        if self._entity_id == ENTITY_MAX_POWER:
            # Slave nastavovaný z mastera (_group_syncing) nespúšťa vlastný prepočet –
            # spustí ho master po nastavení celej skupiny (jeden koordinovaný prepočet)
            is_group_peer = self._group_syncing
            await self._sync_group_max_power(value)
            # V manuálnom móde aplikovať zmenu okamžite bez čakania na interval
            if not is_group_peer:
                await self._trigger_manual_mode_update()

    async def _sync_group_max_power(self, value: float) -> None:
        """Synchronizuje max_power z Master na Slave špirálky (jednosmerná synchronizácia).

        Volá sa po zmene max_power slidera. Synchronizácia prebieha len
        z Master na Slave. Ak je tento number Slave, synchronizácia sa nekoná.
        Chráni sa proti nekonečnej slučke cez _group_syncing flag.
        """
        if self._group_syncing:
            return
        self._group_syncing = True
        try:
            # Zistiť či som Master (nemám vlastného mastera)
            my_master = get_master_entry_id(self.hass, self._entry_id)
            if my_master is not None:
                # Som Slave – nesynchronizujem nikoho
                return

            # Som Master – synchronizovať len na mojich Slave
            slaves = get_slave_entry_ids(self.hass, self._entry_id)
            if not slaves:
                return

            domain_data = get_all_entry_data(self.hass)

            for peer_eid in slaves:
                peer_data = domain_data.get(peer_eid, {})
                if not isinstance(peer_data, dict):
                    continue
                peer_numbers = peer_data.get("numbers", {})
                peer_number = peer_numbers.get(ENTITY_MAX_POWER)
                if peer_number is None:
                    continue
                # Nastaviť flag aby peer nespúšťal ďalšiu synchronizáciu
                peer_number._group_syncing = True
                try:
                    await peer_number.async_set_native_value(value)
                    LOGGER.debug("Group sync max_power (Master→Slave): %s → %s (%.1f)", self.entity_id, peer_number.entity_id, value)
                finally:
                    peer_number._group_syncing = False
        finally:
            self._group_syncing = False

    async def _trigger_manual_mode_update(self) -> None:
        """Okamžite spustí my_controller ak je aktívne manuálne riadenie.

        Volá sa po zmene max_power slidera. Manuálne riadenie nastáva ak:
        - stratégia je nastavená na MANUAL, alebo
        - switch auto_power_control je vypnutý (override na MANUAL)

        Ostatné stratégie (s aktívnym auto_power_control) si riadia vlastný
        rytmus a táto metóda ich neovplyvní.
        """
        try:
            entry_data = get_entry_data(self.hass, self._entry_id)
            instance = entry_data.get("instance")
            if instance is None:
                return

            strategy = instance.settings.power_control_strategy

            # Skontrolovať aj stav auto_power_control switchu
            switches = entry_data.get("switches", {})
            switch_auto_power_control = switches.get(ENTITY_AUTO_POWER_CONTROL)
            auto_power_control_on = (
                switch_auto_power_control.is_on
                if switch_auto_power_control is not None
                else True
            )

            # Manuálne riadenie: stratégia MANUAL alebo auto_power_control vypnutý
            is_manual_mode = (strategy == POWER_CONTROL_STRATEGY_MANUAL) or (not auto_power_control_on)
            if not is_manual_mode:
                return

            LOGGER.debug(
                "Manual mode: triggering immediate my_controller after max_power change (%.1f%%) "
                "[strategy=%s, auto_power_control=%s]",
                self._attr_native_value, strategy, auto_power_control_on,
            )
            await instance.async_request_immediate_update()
        except Exception as e:
            LOGGER.error("Error in _trigger_manual_mode_update: %s", e)