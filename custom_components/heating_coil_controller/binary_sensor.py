"""The Heating Coil Controller
Author: Jozef Moravcik
email: jozef.moravcik@moravcik.eu

binary_sensor.py

Binary Sensor platform for Heating Coil Controller.
"""
from __future__ import annotations

import logging

from homeassistant.components.binary_sensor import BinarySensorEntity, BinarySensorDeviceClass
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory

from .helpers import HeatingCoilConfigEntry, heating_coil_device_info
from .const import *

_LOGGER = logging.getLogger(__name__)

# Entity sa nedotazujú (should_poll = False) – bez obmedzenia paralelných aktualizácií
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HeatingCoilConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up binary sensor entities."""
    device_type = entry.data.get(CONF_DEVICE_TYPE, DEVICE_TYPE_HEATING_COIL)

    if device_type != DEVICE_TYPE_HEATING_COIL:
        return

    data = entry.runtime_data

    instance = data.get("instance")
    if instance is None:
        return

    is_virtual = data.get(CONF_VIRTUAL_HEATING_COIL, False)


    entities = []

    # Safety Fuse (termálna ochrana) sa pre virtuálnu špirálu nikdy nevyhodnocuje
    # (check_thermal_protection() sa pre virtual_heating_coil=True vôbec nespúšťa,
    # keďže virtuálna špirála nemá vlastný fyzický teplotný senzor) – táto entita
    # by tak zostala natrvalo zamrznutá na "off". Preto ju pre virtuálne zariadenia
    # nevytvárame.
    if not is_virtual:
        entities.append(
            BinarySensorEntityDefinition(
                instance=instance,
                entry_id=entry.entry_id,
                entity_id=ENTITY_THERMAL_PROTECTION_ACTIVE,
                default_value=False,
                enabled_by_default=True,
                device_class=BinarySensorDeviceClass.PROBLEM,
            )
        )

    # Battery Charging Stalled vychádza z power_automation() (Stratégia 1), ktorá
    # pre virtuálnu špirálu reálne beží – preto túto entitu vytvárame aj pre
    # virtual_heating_coil=True.
    entities.append(
        BinarySensorEntityDefinition(
            instance=instance,
            entry_id=entry.entry_id,
            entity_id=ENTITY_BATTERY_CHARGING_STALLED,
            default_value=False,
            enabled_by_default=True,
            device_class=BinarySensorDeviceClass.PROBLEM,
        )
    )

    async_add_entities(entities)


class BinarySensorEntityDefinition(BinarySensorEntity):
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
        default_value: bool = False,
        enabled_by_default: bool = True,
        device_class: BinarySensorDeviceClass | None = None,
        entity_category: EntityCategory | None = None,
        available: bool = True,
    ) -> None:
        """Initialize the binary sensor."""
        self._instance = instance
        self._entry_id = entry_id

        self._attr_unique_id = f"{entry_id}_{entity_id}"
        self._attr_translation_key = entity_id
        self.entity_id = build_entity_id("binary_sensor", instance.settings.device_name, entity_id)

        self._entity_id = entity_id
        self._attr_is_on = default_value
        self._attr_available = available
        self._attr_entity_registry_enabled_default = enabled_by_default
        self._attr_entity_registry_visible_default = enabled_by_default

        if device_class is not None:
            self._attr_device_class = device_class
        if entity_category is not None:
            self._attr_entity_category = entity_category

    async def async_added_to_hass(self) -> None:
        """Run when entity about to be added to hass."""
        await super().async_added_to_hass()

        # Synchronizovať počiatočný stav z instance
        current = self._instance.sensor_states.get(self._entity_id)
        if current is not None:
            self._attr_is_on = bool(current)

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
        new_value = self._instance.sensor_states.get(self._entity_id)
        if new_value is not None:
            self._attr_is_on = bool(new_value)
        self.async_write_ha_state()

    @property
    def is_on(self) -> bool:
        """Return the state of the binary sensor."""
        return self._attr_is_on
