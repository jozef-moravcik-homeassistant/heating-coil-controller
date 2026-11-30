"""The Heating Coil Controller
Author: Jozef Moravcik
email: jozef.moravcik@moravcik.eu

diagnostics.py

Diagnostics support for Heating Coil Controller.
"""
from __future__ import annotations

import dataclasses
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .const import *
from .helpers import HeatingCoilConfigEntry

# Sieťová adresa Modbus prevodníka sa do diagnostiky nedostane
TO_REDACT = {
    CONF_MODBUS_HOST,
    "tcp_" + CONF_MODBUS_HOST,
    "udp_" + CONF_MODBUS_HOST,
    "host",
}


def _settings_dict(settings: Any) -> dict[str, Any]:
    """Prevedie dataclass nastavení na dict (bez nepodporovaných typov)."""
    if dataclasses.is_dataclass(settings):
        return dataclasses.asdict(settings)
    return {}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: HeatingCoilConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    runtime = getattr(entry, "runtime_data", None) or {}
    device_type = entry.data.get(CONF_DEVICE_TYPE, DEVICE_TYPE_HEATING_COIL)

    diag: dict[str, Any] = {
        "entry": {
            "title": entry.title,
            "version": entry.version,
            "minor_version": entry.minor_version,
            "state": entry.state.value,
            "device_type": device_type,
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": async_redact_data(dict(entry.options), TO_REDACT),
        },
    }

    # Modbus Node – stav komunikácie
    node = runtime.get("modbus_node_instance")
    if node is not None:
        diag["modbus_node"] = {
            "settings": async_redact_data(_settings_dict(node.settings), TO_REDACT),
            "error_code": node.error_code,
            "communication_ok": node.communication_ok,
            "last_error": node.last_error,
            "client_connected": bool(
                node.modbus_client is not None and getattr(node.modbus_client, "connected", False)
            ),
        }

    # Heating Coil – stav controllera a posledný zápis do DAC
    instance = runtime.get("instance")
    if instance is not None:
        diag["heating_coil"] = {
            "settings": async_redact_data(_settings_dict(instance.settings), TO_REDACT),
            "sensor_states": dict(instance.sensor_states),
            "enable": getattr(instance, "enable", None),
            "max_power": getattr(instance, "max_power", None),
            "requested_power_percent": getattr(instance, "_requested_power_percent", None),
            "last_dac_count": getattr(instance, "_last_dac_count", None),
            "dac_problem": getattr(instance, "_dac_problem", None),
            "first_cycle_done": getattr(instance, "_first_cycle_done", None),
            "is_running": getattr(instance, "_is_running", None),
        }

    return diag
