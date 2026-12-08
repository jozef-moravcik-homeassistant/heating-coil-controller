"""The Heating Coil Controller
Author: Jozef Moravcik
email: jozef.moravcik@moravcik.eu

switch.py

Switch platform for Heating Coil Controller.
"""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchDeviceClass
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory

from .const import *
from .helpers import HeatingCoilConfigEntry, get_all_entry_data, get_entry_data, get_master_entry_id, get_slave_entry_ids, heating_coil_device_info

LOGGER = logging.getLogger(__name__)

# Entity sa nedotazujú (should_poll = False) – bez obmedzenia paralelných aktualizácií
PARALLEL_UPDATES = 0

async def async_setup_entry(
    hass: HomeAssistant,
    entry: HeatingCoilConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up switch entities."""
    instance = entry.runtime_data["instance"]
    

    entities = [
        SwitchEntityDefinition(
            instance,
            entry_id = entry.entry_id,
            entity_id = ENTITY_ENABLE,
            initial_state = True,
            enabled_by_default = True,
            restore_state = True,
            device_class = SwitchDeviceClass.SWITCH,      # SwitchDeviceClass.OUTLET - Zásuvka/Outlet, SwitchDeviceClass.SWITCH - Základný prepínač, None (default) - Bez klasifikácie
            # entity_category = EntityCategory.CONFIG,      # EntityCategory.CONFIG - Konfiguračné entity, EntityCategory.DIAGNOSTIC - Diagnostické entity, None (default) - Normálne entity
        ),
        SwitchEntityDefinition(
            instance,
            entry_id = entry.entry_id,
            entity_id = ENTITY_AUTO_POWER_CONTROL,
            initial_state = True,
            enabled_by_default = True,
            restore_state = True,
            device_class = SwitchDeviceClass.SWITCH,
        ),
        SwitchEntityDefinition(
            instance,
            entry_id = entry.entry_id,
            entity_id = ENTITY_ONLY_USE_POWER_ABOVE_EXPORT_LIMIT,
            initial_state = False,
            enabled_by_default = True,
            restore_state = True,
            device_class = SwitchDeviceClass.SWITCH,
        ),
    ]

    switches_dict = {entity._entity_id: entity for entity in entities}
    entry.runtime_data["switches"] = switches_dict
    async_add_entities(entities)

class SwitchEntityDefinition(SwitchEntity, RestoreEntity):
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
        initial_state: bool = False,
        enabled_by_default: bool = True,
        restore_state: bool = True,
        device_class: SwitchDeviceClass | None = None,
        entity_category: EntityCategory | None = None,
    ) -> None:
        """Initialize the switch."""
        self._instance = instance
        self._entry_id = entry_id
        
        self._attr_unique_id = f"{entry_id}_{entity_id}"
        self._attr_translation_key = entity_id
        self.entity_id = build_entity_id("switch", instance.settings.device_name, entity_id)
        self._entity_id = entity_id
        self._initial_state = initial_state
        self._attr_is_on = initial_state
        self._restore_state = restore_state
        self._attr_entity_registry_enabled_default = enabled_by_default
        self._attr_entity_registry_visible_default = enabled_by_default
        
        if device_class is not None:
            self._attr_device_class = device_class
        if entity_category is not None:
            self._attr_entity_category = entity_category
        
        self._group_syncing = False  # Ochrana proti nekonečnej slučke pri synchronizácii skupiny
    

    async def async_added_to_hass(self) -> None:
        """Run when entity about to be added to hass."""
        await super().async_added_to_hass()
        
        # Obnovenie stavu po reštarte (len ak je restore_state povolené)
        if self._restore_state:
            last_state = await self.async_get_last_state()
            if last_state is not None:
                self._attr_is_on = last_state.state == "on"
                LOGGER.debug("Restored state for %s: %s", self.entity_id, self._attr_is_on)
            else:
                # Ak nemáme uložený stav, použijeme initial_state
                self._attr_is_on = self._initial_state
                LOGGER.debug("No saved state for %s, using initial: %s", self.entity_id, self._attr_is_on)
        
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

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the switch on."""
        self._attr_is_on = True
        self.async_write_ha_state()
        LOGGER.debug("Switch %s turned ON", self.entity_id)
        # Synchronizácia ON/OFF stavu v rámci master skupiny
        if self._entity_id == ENTITY_ENABLE:
            # Slave zapínaný z mastera (_group_syncing) nespúšťa vlastný prepočet –
            # spustí ho master po zapnutí celej skupiny naraz (jeden koordinovaný
            # prepočet, inak by sa súčtový limit delil z polovičného stavu skupiny)
            is_group_peer = self._group_syncing
            await self._sync_group_enable(True)
            # Zapnutie špirály preniesť na DAC okamžite bez čakania na interval
            if not is_group_peer:
                await self._trigger_immediate_update("enable ON")
        if self._entity_id == ENTITY_AUTO_POWER_CONTROL:
            is_group_peer = self._group_syncing
            await self._sync_group_auto_power_control(True)
            # Návrat k automatickému riadeniu: stratégia sa rozbehne od 0 % hneď,
            # manuálny výkon nezostane do ďalšieho periodického cyklu
            # (slave nastavovaný z mastera – prepočet spustí master pre celú skupinu)
            if not is_group_peer:
                await self._trigger_immediate_update("auto_power_control ON")

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the switch off."""
        self._attr_is_on = False
        self.async_write_ha_state()
        LOGGER.debug("Switch %s turned OFF", self.entity_id)
        # Synchronizácia ON/OFF stavu v rámci master skupiny
        if self._entity_id == ENTITY_ENABLE:
            is_group_peer = self._group_syncing
            await self._sync_group_enable(False)
            # Vypnutie špirály preniesť na DAC okamžite (DAC = 0) bez čakania na interval
            # (slave vypínaný z mastera – prepočet spustí master pre celú skupinu naraz)
            if not is_group_peer:
                await self._trigger_immediate_update("enable OFF")
        if self._entity_id == ENTITY_AUTO_POWER_CONTROL:
            is_group_peer = self._group_syncing
            await self._sync_group_auto_power_control(False)
            # Okamžite aplikovať výkon podľa max_power bez čakania na interval
            # (slave nastavovaný z mastera – prepočet spustí master pre celú skupinu)
            if not is_group_peer:
                await self._trigger_manual_mode_update()

    async def _trigger_immediate_update(self, reason: str) -> None:
        """Okamžite prepočíta výkon tejto špirály a odošle DAC hodnotu.

        Ak práve beží cyklus controllera, nový cyklus sa spustí hneď po jeho skončení
        (aby sa nepoužil starý stav enable switchu).
        """
        try:
            entry_data = get_entry_data(self.hass, self._entry_id)
            instance = entry_data.get("instance")
            if instance is None:
                return
            LOGGER.debug("%s: %s – triggering immediate controller update", self.entity_id, reason)
            await instance.async_request_immediate_update()
        except Exception as e:
            LOGGER.error("Error in _trigger_immediate_update: %s", e)

    async def _trigger_manual_mode_update(self) -> None:
        """Okamžite spustí my_controller po vypnutí auto_power_control.

        Zabezpečí, že výstupný výkon sa okamžite nastaví podľa hodnoty
        max_power bez čakania na tracked_entities_interval.
        """
        try:
            entry_data = get_entry_data(self.hass, self._entry_id)
            instance = entry_data.get("instance")
            if instance is None:
                return
            LOGGER.debug(
                "auto_power_control OFF: triggering immediate my_controller (max_power will be applied)"
            )
            await instance.async_request_immediate_update()
        except Exception as e:
            LOGGER.error("Error in _trigger_manual_mode_update: %s", e)

    async def _sync_group_enable(self, turn_on: bool) -> None:
        """Synchronizuje ON/OFF stav z Master na Slave špirálky (jednosmerná synchronizácia).

        Volá sa po zmene enable switchu. Synchronizácia prebieha len
        z Master na Slave. Ak je tento switch Slave, synchronizácia sa nekoná.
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
                peer_switches = peer_data.get("switches", {})
                peer_switch = peer_switches.get(ENTITY_ENABLE)
                if peer_switch is None:
                    continue
                # Nastaviť flag aby peer nespúšťal ďalšiu synchronizáciu
                peer_switch._group_syncing = True
                try:
                    if turn_on:
                        await peer_switch.async_turn_on()
                    else:
                        await peer_switch.async_turn_off()
                    LOGGER.debug("Group sync (Master→Slave): %s → %s", self.entity_id, peer_switch.entity_id)
                finally:
                    peer_switch._group_syncing = False
        finally:
            self._group_syncing = False

    async def _sync_group_auto_power_control(self, turn_on: bool) -> None:
        """Synchronizuje auto_power_control stav z Master na Slave špirálky.

        Volá sa po zmene auto_power_control switchu. Synchronizácia prebieha len
        z Master na Slave. Ak je tento switch Slave, synchronizácia sa nekoná.
        Chráni sa proti nekonečnej slučke cez _group_syncing flag.
        """
        if self._group_syncing:
            return
        self._group_syncing = True
        try:
            my_master = get_master_entry_id(self.hass, self._entry_id)
            if my_master is not None:
                return

            slaves = get_slave_entry_ids(self.hass, self._entry_id)
            if not slaves:
                return

            domain_data = get_all_entry_data(self.hass)

            for peer_eid in slaves:
                peer_data = domain_data.get(peer_eid, {})
                if not isinstance(peer_data, dict):
                    continue
                peer_switches = peer_data.get("switches", {})
                peer_switch = peer_switches.get(ENTITY_AUTO_POWER_CONTROL)
                if peer_switch is None:
                    continue
                peer_switch._group_syncing = True
                try:
                    if turn_on:
                        await peer_switch.async_turn_on()
                    else:
                        await peer_switch.async_turn_off()
                    LOGGER.debug("Group sync auto_power_control (Master→Slave): %s → %s", self.entity_id, peer_switch.entity_id)
                finally:
                    peer_switch._group_syncing = False
        finally:
            self._group_syncing = False