"""The Heating Coil Controller
Author: Jozef Moravcik
email: jozef.moravcik@moravcik.eu

dac_registry.py

Definície DAC prevodníkov zo súboru dac.yaml (v priečinku integrácie).

- Súbor sa načíta pri štarte integrácie a pri otvorení nastavení Modbus Node.
- Každá položka sa kontroluje samostatne; platné položky sa použijú, chyby sa
  zobrazia v HA Repairs (Nastavenia → Opravy) a raz v logu.
- Špirála, ktorej Modbus Node používa DAC bez platnej definície, je zablokovaná
  (do DAC sa nezapisuje), kým sa definícia úspešne nenačíta.
- Ak opakované načítanie (z nastavení Modbus Node) zlyhá na chybe súboru, bežiace
  špirály si ponechajú poslednú platnú definíciu.
- Vlastné DAC používateľa sa priebežne zálohujú do .storage a po aktualizácii
  integrácie (zmena verzie) sa automaticky dopíšu späť na koniec dac.yaml.
"""
from __future__ import annotations

import dataclasses
import logging
import math
from pathlib import Path
import re
from typing import Any

import yaml

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.loader import async_get_integration

from .const import CONF_DAC_TYPE, CONF_DEVICE_NAME, CONF_DEVICE_TYPE, DEFAULT_DAC_TYPE, DEVICE_TYPE_MODBUS_NODE, DOMAIN
from .helpers import get_shared_data

LOGGER = logging.getLogger(__name__)

DAC_FILE_NAME = "dac.yaml"
DAC_FILE_PATH = Path(__file__).parent / DAC_FILE_NAME

ISSUE_ID_DAC_YAML = "dac_yaml_invalid"

_STORAGE_KEY = f"{DOMAIN}.dac_user"
_STORAGE_VERSION = 1

_SHARED_DEFINITIONS = "dac_definitions"   # {name: DacDefinition} – posledné platné definície
_SHARED_ERRORS = "dac_errors"             # list[str] – chyby posledného načítania
_SHARED_LOADED = "dac_loaded"             # True po prvom načítaní (aj neúspešnom)

_NAME_RE = re.compile(r"^[a-z0-9_]+$")
_MAX_CHANNELS = 32
_MAX_REGISTER = 0xFFFF

_RESTORE_HEADER = "# ---- Your own DAC definitions restored after integration update ({version}) ----"


@dataclasses.dataclass(frozen=True)
class DacDefinition:
    """Jedna definícia DAC prevodníka."""

    name: str
    friendly_name: str
    channels: int
    register: int
    min_value: int
    max_value: int
    register_step: int = 1
    multiple_register: bool = False
    output_type: str = ""

    def address(self, port_id: int) -> int:
        """Adresa registra výstupu č. port_id (1 … channels)."""
        return self.register + (int(port_id) - 1) * self.register_step

    def register_value(self, dac_percent: float) -> int:
        """Hodnota registra pre výstup v percentách (0–100 %).

        value = min_value + percent / 100 * (max_value - min_value),
        orezané na rozsah medzi min_value a max_value (funguje aj pri min > max).
        """
        value = self.min_value + int(float(dac_percent) / 100.0 * (self.max_value - self.min_value))
        low, high = sorted((self.min_value, self.max_value))
        return max(low, min(value, high))

    @property
    def supports_multiple_write(self) -> bool:
        """0x10 sa dá použiť len ak ho DAC podporuje a výstupy idú v registroch za sebou."""
        return self.multiple_register and self.register_step == 1


# ---------------------------------------------------------------------------
# Parsovanie a kontrola
# ---------------------------------------------------------------------------

def _parse_int(value: Any) -> int | None:
    """Číslo DEC alebo HEX (s predponou 0x). YAML 0x… číta ako int, text "0x…" sa prevedie."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) and value.is_integer() else None
    if isinstance(value, str):
        text = value.strip().lower()
        try:
            if text.startswith("0x"):
                return int(text, 16)
            return int(text, 10)
        except ValueError:
            return None
    return None


def _parse_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ("true", "yes", "on", "1"):
        return True
    if isinstance(value, str) and value.strip().lower() in ("false", "no", "off", "0"):
        return False
    return None


def _validate_entry(index: int, raw: Any) -> tuple[DacDefinition | None, list[str]]:
    """Skontroluje jednu položku dac.yaml. Vráti (definícia alebo None, chyby)."""
    errors: list[str] = []
    where = f"item {index}"
    if not isinstance(raw, dict):
        return None, [f"{where}: must be a mapping (name: …, friendly_name: …, …)"]

    name = raw.get("name")
    if isinstance(name, str) and name:
        where = f"item {index} ({name})"
    if not isinstance(name, str) or not _NAME_RE.match(name or ""):
        errors.append(f"{where}: 'name' is required (lower-case letters, digits and '_')")

    friendly_name = raw.get("friendly_name")
    if not isinstance(friendly_name, str) or not friendly_name.strip():
        errors.append(f"{where}: 'friendly_name' is required")

    def _int_field(key: str, required: bool, default: int, low: int, high: int) -> int:
        if key not in raw or raw.get(key) is None:
            if required:
                errors.append(f"{where}: '{key}' is required")
            return default
        value = _parse_int(raw.get(key))
        if value is None:
            errors.append(f"{where}: '{key}' must be a decimal or 0x… hexadecimal number")
            return default
        if not low <= value <= high:
            errors.append(f"{where}: '{key}' = {value} is out of range {low}–{high}")
            return default
        return value

    channels = _int_field("channels", True, 1, 1, _MAX_CHANNELS)
    register = _int_field("register", True, 0, 0, _MAX_REGISTER)
    register_step = _int_field("register_step", False, 1, 1, _MAX_REGISTER)
    min_value = _int_field("min_value", True, 0, 0, _MAX_REGISTER)
    max_value = _int_field("max_value", True, 0, 0, _MAX_REGISTER)
    if "min_value" in raw and "max_value" in raw and min_value == max_value and not any(
        "min_value" in e or "max_value" in e for e in errors
    ):
        errors.append(f"{where}: 'min_value' and 'max_value' must differ")

    last_register = register + (channels - 1) * register_step
    if last_register > _MAX_REGISTER:
        errors.append(f"{where}: register of the last output ({last_register}) exceeds {_MAX_REGISTER}")

    multiple_register = False
    if raw.get("multiple_register") is not None:
        parsed = _parse_bool(raw.get("multiple_register"))
        if parsed is None:
            errors.append(f"{where}: 'multiple_register' must be true or false")
        else:
            multiple_register = parsed

    output_type = raw.get("output_type", "")
    if output_type is None:
        output_type = ""

    if errors:
        return None, errors
    return DacDefinition(
        name=name,
        friendly_name=friendly_name.strip(),
        channels=channels,
        register=register,
        min_value=min_value,
        max_value=max_value,
        register_step=register_step,
        multiple_register=multiple_register,
        output_type=str(output_type),
    ), []


def _parse_file_text(text: str) -> tuple[list[Any] | None, str | None]:
    """YAML → zoznam položiek. Vráti (položky, chyba súboru)."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as err:
        return None, f"{DAC_FILE_NAME} is not valid YAML: {err}"
    if data is None:
        return [], None
    if not isinstance(data, list):
        return None, f"{DAC_FILE_NAME} must contain a list of DAC definitions ('- name: …')"
    return data, None


def _entry_name(raw: Any) -> str | None:
    if isinstance(raw, dict) and isinstance(raw.get("name"), str):
        return raw["name"]
    return None


# ---------------------------------------------------------------------------
# Súborové operácie (bežia v executore)
# ---------------------------------------------------------------------------

def _read_file() -> str:
    return DAC_FILE_PATH.read_text(encoding="utf-8")


def _append_entries(entries: list[dict], version: str) -> None:
    """Dopíše obnovené vlastné DAC na koniec dac.yaml."""
    block = yaml.safe_dump(entries, allow_unicode=True, sort_keys=False, default_flow_style=False)
    text = _read_file()
    if not text.endswith("\n"):
        text += "\n"
    text += "\n" + _RESTORE_HEADER.format(version=version) + "\n\n" + block
    DAC_FILE_PATH.write_text(text, encoding="utf-8")


# ---------------------------------------------------------------------------
# Verejné API
# ---------------------------------------------------------------------------

def get_dac_definitions(hass: HomeAssistant) -> dict[str, DacDefinition]:
    """Posledné platné definície DAC {name: DacDefinition}."""
    return get_shared_data(hass).get(_SHARED_DEFINITIONS, {})


def get_dac_definition(hass: HomeAssistant, dac_type: str | None) -> DacDefinition | None:
    """Definícia DAC podľa name, alebo None (chýba / neplatná → špirála je zablokovaná)."""
    if not dac_type:
        return None
    return get_dac_definitions(hass).get(dac_type)


def get_dac_errors(hass: HomeAssistant) -> list[str]:
    """Chyby posledného načítania dac.yaml."""
    return list(get_shared_data(hass).get(_SHARED_ERRORS, []))


def format_dac_errors(errors: list[str]) -> str:
    """Chyby ako odrážkový zoznam (Repairs / formulár nastavení)."""
    return "\n".join(f"- {e}" for e in errors)


async def async_load_dac_definitions(hass: HomeAssistant) -> list[str]:
    """Načíta dac.yaml, skontroluje ho a aktualizuje definície, Repairs a zálohu.

    Returns:
        Zoznam chýb (prázdny = súbor je v poriadku).
    """
    shared = get_shared_data(hass)
    first_load = not shared.get(_SHARED_LOADED, False)
    errors: list[str] = []

    integration = await async_get_integration(hass, DOMAIN)
    version = str(integration.version) if integration.version else "unknown"
    store: Store = Store(hass, _STORAGE_VERSION, _STORAGE_KEY)
    stored = await store.async_load() or {}

    try:
        text = await hass.async_add_executor_job(_read_file)
    except OSError as err:
        text, file_error = None, f"{DAC_FILE_NAME} cannot be read: {err}"
    else:
        entries, file_error = _parse_file_text(text)

    if file_error is None:
        names_in_file = {n for n in (_entry_name(e) for e in entries) if n}

        # --- Záloha / obnova vlastných DAC (bez ohľadu na ich platnosť) ---
        if stored.get("version") != version:
            # Prvé spustenie alebo aktualizácia integrácie: súbor obsahuje (len) vstavané DAC
            restore = [
                e for e in stored.get("user_entries", [])
                if _entry_name(e) and _entry_name(e) not in names_in_file
            ]
            if restore:
                try:
                    await hass.async_add_executor_job(_append_entries, restore, version)
                    LOGGER.info(
                        "%s: restored %d user DAC definition(s) after integration update: %s",
                        DAC_FILE_NAME, len(restore), ", ".join(_entry_name(e) for e in restore),
                    )
                    text = await hass.async_add_executor_job(_read_file)
                    entries, file_error = _parse_file_text(text)
                except OSError as err:
                    file_error = f"{DAC_FILE_NAME}: user DAC definitions could not be restored: {err}"
            if file_error is None:
                await store.async_save({
                    "version": version,
                    "builtin_names": sorted(names_in_file),
                    "user_entries": [e for e in entries if _entry_name(e) not in names_in_file],
                })
        else:
            builtin = set(stored.get("builtin_names", []))
            user_entries = [e for e in entries if _entry_name(e) not in builtin]
            if user_entries != stored.get("user_entries", []):
                await store.async_save({**stored, "user_entries": user_entries})

    definitions: dict[str, DacDefinition] = {}
    if file_error is not None:
        errors.append(file_error)
    else:
        for index, raw in enumerate(entries, start=1):
            definition, entry_errors = _validate_entry(index, raw)
            errors.extend(entry_errors)
            if definition is None:
                continue
            if definition.name in definitions:
                errors.append(f"item {index} ({definition.name}): duplicate 'name' – the first definition is used")
                continue
            definitions[definition.name] = definition

    if file_error is not None and not first_load:
        # Chybný súbor pri opakovanom načítaní: bežiace špirály si ponechajú posledné platné definície
        LOGGER.warning("%s could not be loaded, keeping the last valid DAC definitions: %s", DAC_FILE_NAME, file_error)
    else:
        shared[_SHARED_DEFINITIONS] = definitions
    shared[_SHARED_LOADED] = True

    # Modbus Node s DAC bez platnej definície → jeho špirály sú zablokované
    active = get_dac_definitions(hass)
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.data.get(CONF_DEVICE_TYPE) != DEVICE_TYPE_MODBUS_NODE:
            continue
        dac_type = entry.options.get(CONF_DAC_TYPE, entry.data.get(CONF_DAC_TYPE, DEFAULT_DAC_TYPE))
        if dac_type not in active:
            errors.append(
                f"{entry.data.get(CONF_DEVICE_NAME, entry.title)}: DAC '{dac_type}' is not defined in "
                f"{DAC_FILE_NAME} – its heating coils are blocked"
            )

    shared[_SHARED_ERRORS] = errors
    _update_repair_issue(hass, errors)
    if errors:
        LOGGER.error("%s contains errors:\n%s", DAC_FILE_NAME, format_dac_errors(errors))
    else:
        LOGGER.debug("%s loaded: %s", DAC_FILE_NAME, ", ".join(active))
    return errors


def _update_repair_issue(hass: HomeAssistant, errors: list[str]) -> None:
    """Zobrazí / zruší opravu v HA Repairs."""
    if errors:
        ir.async_create_issue(
            hass,
            DOMAIN,
            ISSUE_ID_DAC_YAML,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key=ISSUE_ID_DAC_YAML,
            translation_placeholders={"errors": format_dac_errors(errors), "file": DAC_FILE_NAME},
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, ISSUE_ID_DAC_YAML)
