"""The Heating Coil Controller
Author: Jozef Moravcik
email: jozef.moravcik@moravcik.eu

button.py

Button platform for Heating Coil Controller.
"""
from __future__ import annotations

import logging

from homeassistant.components.button import ButtonEntity, ButtonDeviceClass
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory

from . import handle_turn_off_all, handle_turn_on_all
from .helpers import HeatingCoilConfigEntry
from .const import *

LOGGER = logging.getLogger(__name__)

# Entity sa nedotazujú (should_poll = False) – bez obmedzenia paralelných aktualizácií
PARALLEL_UPDATES = 0

async def async_setup_entry(
    hass: HomeAssistant,
    entry: HeatingCoilConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up button entities."""
    data = entry.runtime_data
    device_type = data.get(CONF_DEVICE_TYPE, DEVICE_TYPE_HEATING_COIL)


    # -----------------------------------------------------------------------
    # General – entity pre General zariadenie
    # -----------------------------------------------------------------------
    if device_type == DEVICE_TYPE_GENERAL:
        device_name = data.get(CONF_DEVICE_NAME, "General")

        entities = [
            GeneralButtonEntity(
                hass=hass,
                entry_id=entry.entry_id,
                device_name=device_name,
                entity_id_suffix=ENTITY_GENERAL_BUTTON_OFF_ALL,
            ),
            GeneralButtonEntity(
                hass=hass,
                entry_id=entry.entry_id,
                device_name=device_name,
                entity_id_suffix=ENTITY_GENERAL_BUTTON_ON_ALL,
            ),
        ]
        async_add_entities(entities)
        return

    # -----------------------------------------------------------------------
    # Modbus Node – žiadne button entity
    # -----------------------------------------------------------------------
    if device_type == DEVICE_TYPE_MODBUS_NODE:
        return

    # -----------------------------------------------------------------------
    # Heating Coil – žiadne button entity
    # -----------------------------------------------------------------------
    return

class ButtonEntityDefinition(ButtonEntity):
    _attr_should_poll = False
    _attr_has_entity_name = True

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._entry_id)},
            name=self._instance.settings.device_name,
            manufacturer=MANUFACTURER,
            model=MODEL,
            sw_version=VERSION,
            configuration_url=DOCUMENTATION_URL,
        )

    def __init__(
        self,
        instance,
        entry_id: str,
        entity_id: str,
        enabled_by_default: bool = True,
        device_class: ButtonDeviceClass | None = None,
        entity_category: EntityCategory | None = None,
    ) -> None:
        """Initialize the button."""
        self._instance = instance
        self._entry_id = entry_id
        
        self._attr_unique_id = f"{entry_id}_{entity_id}"
        self._attr_translation_key = entity_id
        self.entity_id = build_entity_id("button", instance.settings.device_name, entity_id)
        self._entity_id = entity_id
        self._attr_entity_registry_enabled_default = enabled_by_default
        self._attr_entity_registry_visible_default = enabled_by_default

        if device_class is not None:
            self._attr_device_class = device_class
        if entity_category is not None:
            self._attr_entity_category = entity_category

    async def async_press(self) -> None:
        """Handle the button press."""
        LOGGER.info("Button %s pressed", self._entity_id)
        # Tu možeš pridať logiku ktorá sa má vykonať pri stlačení tlačidla
        # Napríklad volanie metódy v instance
        # await self._instance.handle_button_press(self._entity_id)


# ===========================================================================
# General Button Entity
# ===========================================================================

class GeneralButtonEntity(ButtonEntity):
    _attr_should_poll = False
    _attr_has_entity_name = True

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._entry_id)},
            name=self._device_name,
            manufacturer=MANUFACTURER,
            model=MODEL,
            sw_version=VERSION,
            configuration_url=DOCUMENTATION_URL,
        )

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        device_name: str,
        entity_id_suffix: str,
    ) -> None:
        """Initialize the General button."""
        self._hass = hass
        self._entry_id = entry_id
        self._device_name = device_name
        self._entity_id_suffix = entity_id_suffix

        self._attr_unique_id = f"{entry_id}_{entity_id_suffix}"
        self._attr_translation_key = entity_id_suffix
        self.entity_id = build_entity_id("button", device_name, entity_id_suffix)
        self._attr_entity_registry_enabled_default = True
        self._attr_entity_registry_visible_default = True

    async def async_press(self) -> None:
        """Handle the button press."""
        if self._entity_id_suffix == ENTITY_GENERAL_BUTTON_OFF_ALL:
            await handle_turn_off_all(self._hass)
        elif self._entity_id_suffix == ENTITY_GENERAL_BUTTON_ON_ALL:
            await handle_turn_on_all(self._hass)
