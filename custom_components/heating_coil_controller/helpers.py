"""The Heating Coil Controller
Author: Jozef Moravcik
email: jozef.moravcik@moravcik.eu

helpers.py

Shared helper functions for Heating Coil Controller.
"""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo

from .const import (
    CONF_DEVICE_TYPE,
    CONF_MASTER_HEATING_COIL_ID,
    CONF_MODBUS_NODE_ENTRY_ID,
    CONF_OUTPUT_POWER_DURING_DAY_ONLY,
    CONF_VIRTUAL_HEATING_COIL,
    DEFAULT_MASTER_HEATING_COIL_ID,
    DEFAULT_OUTPUT_POWER_DURING_DAY_ONLY,
    DEVICE_TYPE_HEATING_COIL,
    DOCUMENTATION_URL,
    DOMAIN,
    MANUFACTURER,
    MODEL,
    VERSION,
)

LOGGER = logging.getLogger(__name__)

# Config entry integrácie – runtime_data je slovník s dátami zariadenia
# (General / Modbus Node / Heating Coil), pozri __init__.async_setup_entry.
type HeatingCoilConfigEntry = ConfigEntry[dict[str, Any]]

# HA 2026.8+ má v DeviceInfo pole via_device_id (via_device je zastarané);
# staršie verzie (TypedDict) poznajú len via_device.
_DEVICE_INFO_HAS_VIA_DEVICE_ID = "via_device_id" in getattr(DeviceInfo, "__annotations__", {})

# Kľúč zdieľaných dát naprieč všetkými config entries integrácie (controller_lock,
# súčtový limit výkonu z General zariadenia). Dáta jednotlivých zariadení sú
# v ConfigEntry.runtime_data.
SHARED_DATA_KEY = "shared"

# Stavy, v ktorých má config entry platné runtime_data (počas setupu ich už
# potrebujú platformy, po unloade ich HA odstráni).
_ACTIVE_STATES = (ConfigEntryState.LOADED, ConfigEntryState.SETUP_IN_PROGRESS)


# ---------------------------------------------------------------------------
# Prístup k runtime dátam
# ---------------------------------------------------------------------------

def get_shared_data(hass: HomeAssistant) -> dict[str, Any]:
    """Vráti zdieľané dáta integrácie (vytvorí ich, ak ešte neexistujú)."""
    return hass.data.setdefault(DOMAIN, {}).setdefault(SHARED_DATA_KEY, {})


def _entry_runtime_data(entry: ConfigEntry | None) -> dict[str, Any] | None:
    """Vráti runtime_data config entry, ak je entry aktívne."""
    if entry is None or entry.state not in _ACTIVE_STATES:
        return None
    data = getattr(entry, "runtime_data", None)
    return data if isinstance(data, dict) else None


def get_entry_data(hass: HomeAssistant, entry_id: str | None) -> dict[str, Any]:
    """Vráti runtime dáta zariadenia (config entry), alebo {} ak nie je načítané."""
    if not entry_id:
        return {}
    return _entry_runtime_data(hass.config_entries.async_get_entry(entry_id)) or {}


def get_all_entry_data(hass: HomeAssistant) -> dict[str, dict[str, Any]]:
    """Vráti runtime dáta všetkých načítaných zariadení integrácie {entry_id: data}.

    Vracia nový slovník – dá sa bezpečne prechádzať aj keď sa počas toho
    niektoré zariadenie načíta alebo odstráni.
    """
    result: dict[str, dict[str, Any]] = {}
    for entry in hass.config_entries.async_entries(DOMAIN):
        data = _entry_runtime_data(entry)
        if data is not None:
            result[entry.entry_id] = data
    return result


def get_modbus_node_instance(hass: HomeAssistant, modbus_node_entry_id: str):
    """Vráti ModbusNodeInstance pre dané entry_id, alebo None ak nie je načítaný.

    Heating Coil zariadenia volajú túto funkciu aby získali referenciu
    na zdieľanú Modbus komunikačnú inštanciu. Chybu nelogujú – to rieši volajúci
    (len raz, kým sa Modbus Node znova nesprístupní).
    """
    return get_entry_data(hass, modbus_node_entry_id).get("modbus_node_instance")


def heating_coil_device_info(hass: HomeAssistant | None, entry_id: str, device_name: str) -> DeviceInfo:
    """DeviceInfo zariadenia Heating Coil.

    Fyzická špirála je v registri zariadení prepojená (via_device) so svojím
    Modbus Node, cez ktorý komunikuje. Virtuálna špirála Modbus nepoužíva.
    """
    # Všetky polia sa odovzdajú naraz pri vytvorení DeviceInfo – DeviceInfo je v novších
    # HA dataclass a dodatočný zápis cez info["..."] je zastaraný (koniec v 2027.12).
    # Vytvorenie s kľúčovými argumentmi funguje pre dataclass aj pre starší TypedDict.
    kwargs: dict[str, Any] = {
        "identifiers": {(DOMAIN, entry_id)},
        "name": device_name,
        "manufacturer": MANUFACTURER,
        "model": MODEL,
        "sw_version": VERSION,
        "configuration_url": DOCUMENTATION_URL,
    }
    if hass is not None:
        data = get_entry_data(hass, entry_id)
        node_entry_id = data.get(CONF_MODBUS_NODE_ENTRY_ID)
        if node_entry_id and not data.get(CONF_VIRTUAL_HEATING_COIL, False):
            if _DEVICE_INFO_HAS_VIA_DEVICE_ID:
                # Novšie HA: odkaz cez ID zariadenia (via_device je zastarané, koniec v 2027.8).
                # Zariadenie Modbus Node zaregistroval jeho vlastný config entry.
                registry = dr.async_get(hass)
                if hasattr(registry, "async_get_device_by_identifier"):
                    node_device = registry.async_get_device_by_identifier((DOMAIN, node_entry_id), node_entry_id)
                else:
                    node_device = registry.async_get_device(identifiers={(DOMAIN, node_entry_id)})
                if node_device is not None:
                    kwargs["via_device_id"] = node_device.id
            elif hass.config_entries.async_get_entry(node_entry_id) is not None:
                # Staršie HA (DeviceInfo bez via_device_id): odkaz cez identifikátor
                kwargs["via_device"] = (DOMAIN, node_entry_id)
    return DeviceInfo(**kwargs)


# ---------------------------------------------------------------------------
# Master / Slave skupiny
# ---------------------------------------------------------------------------

def get_master_entry_id(hass: HomeAssistant, entry_id: str) -> str | None:
    """Vráti entry_id mastera pre danú špirálku, alebo None ak nemá mastera.

    Args:
        hass: HomeAssistant inštancia
        entry_id: entry_id špirálky, pre ktorú hľadáme mastera

    Returns:
        entry_id mastera alebo None
    """
    entry_data = get_entry_data(hass, entry_id)
    if entry_data.get(CONF_DEVICE_TYPE) != DEVICE_TYPE_HEATING_COIL:
        return None

    master_id = entry_data.get(CONF_MASTER_HEATING_COIL_ID, DEFAULT_MASTER_HEATING_COIL_ID)
    if master_id == DEFAULT_MASTER_HEATING_COIL_ID:
        return None

    # Overiť, že master existuje
    if get_entry_data(hass, master_id).get(CONF_DEVICE_TYPE) == DEVICE_TYPE_HEATING_COIL:
        return master_id

    return None


def get_slave_entry_ids(hass: HomeAssistant, master_entry_id: str) -> list[str]:
    """Vráti zoznam entry_id slave špirálok pre daného mastera.

    Args:
        hass: HomeAssistant inštancia
        master_entry_id: entry_id mastera

    Returns:
        list entry_id slave špirálok
    """
    slaves = []
    for eid, edata in get_all_entry_data(hass).items():
        if eid == master_entry_id:
            continue
        if edata.get(CONF_DEVICE_TYPE) != DEVICE_TYPE_HEATING_COIL:
            continue
        mid = edata.get(CONF_MASTER_HEATING_COIL_ID, DEFAULT_MASTER_HEATING_COIL_ID)
        if mid == master_entry_id:
            slaves.append(eid)

    return slaves


def get_group_peer_entry_ids(hass: HomeAssistant, entry_id: str) -> list[str]:
    """Vráti zoznam entry_id všetkých ostatných členov skupiny (master + slaves, okrem seba).

    Ak je entry_id master → vráti všetky jeho slave.
    Ak je entry_id slave → vráti mastera + všetky ostatné slave toho istého mastera.
    Ak nie je v žiadnej skupine → vráti prázdny zoznam.

    Args:
        hass: HomeAssistant inštancia
        entry_id: entry_id špirálky

    Returns:
        list entry_id ostatných členov skupiny
    """
    peers = []

    # Zistiť či som slave (mám mastera)
    master_id = get_master_entry_id(hass, entry_id)

    if master_id is not None:
        # Som slave → master + ostatné slave rovnakého mastera
        peers.append(master_id)
        for sid in get_slave_entry_ids(hass, master_id):
            if sid != entry_id:
                peers.append(sid)
    else:
        # Možno som master → vrátiť mojich slave
        slaves = get_slave_entry_ids(hass, entry_id)
        peers.extend(slaves)

    return peers


def async_sync_slave_day_only(hass: HomeAssistant, master_entry, new_options: dict) -> None:
    """Sync output_power_during_day_only from a Master coil to all its Slave config entries.

    Called from the options flow of the Master before its new options are saved.
    Changed Slave entries are updated and scheduled for reload.
    """
    slave_entry_ids = get_slave_entry_ids(hass, master_entry.entry_id)
    if not slave_entry_ids:
        return

    master_day_only = new_options.get(
        CONF_OUTPUT_POWER_DURING_DAY_ONLY,
        master_entry.options.get(
            CONF_OUTPUT_POWER_DURING_DAY_ONLY,
            master_entry.data.get(CONF_OUTPUT_POWER_DURING_DAY_ONLY, DEFAULT_OUTPUT_POWER_DURING_DAY_ONLY),
        ),
    )
    for slave_eid in slave_entry_ids:
        slave_entry = hass.config_entries.async_get_entry(slave_eid)
        if slave_entry is None:
            continue
        slave_day_only = slave_entry.options.get(
            CONF_OUTPUT_POWER_DURING_DAY_ONLY,
            slave_entry.data.get(CONF_OUTPUT_POWER_DURING_DAY_ONLY, DEFAULT_OUTPUT_POWER_DURING_DAY_ONLY),
        )
        if slave_day_only != master_day_only:
            slave_options = dict(slave_entry.options)
            slave_options[CONF_OUTPUT_POWER_DURING_DAY_ONLY] = master_day_only
            hass.config_entries.async_update_entry(slave_entry, options=slave_options)
            hass.config_entries.async_schedule_reload(slave_eid)
            LOGGER.debug(
                "Master→Slave sync config_entry: output_power_during_day_only=%s → slave %s",
                master_day_only, slave_eid[:8],
            )
