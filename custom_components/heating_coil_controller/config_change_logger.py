"""The Heating Coil Controller
Author: Jozef Moravcik
email: jozef.moravcik@moravcik.eu

config_change_logger.py

Logger of configuration changes of heating_coil_controller.

On every configuration change (options flow save) a full snapshot of all
parameters with a timestamp is appended to a CSV file. Comparing two
consecutive snapshots shows what changed and when.

Log file: <config dir>/logs/heating_coil_controller/_config_changes_log.csv
"""

import csv
import os

from homeassistant.util import dt as dt_util

CONFIG_CHANGE_LOG_DIR = os.path.join("logs", "heating_coil_controller")
CONFIG_CHANGE_LOG_FILENAME = "_config_changes_log.csv"
CONFIG_CHANGE_LOG_MAX_BYTES = 5 * 1024 * 1024  # rotate the file above this size


def log_config_snapshot(config_dir: str, entry_id: str, title: str, config: dict) -> None:
    """Append a snapshot of the configuration parameters to the CSV file.

    One row = one parameter with a timestamp. Rows can be filtered by entry_id and timestamp.
    Blocking I/O – run it in an executor.

    Args:
        config_dir: Home Assistant configuration directory (hass.config.config_dir)
        entry_id: config entry ID
        title: device name
        config: current configuration (data + options)
    """
    log_dir = os.path.join(config_dir, CONFIG_CHANGE_LOG_DIR)
    log_path = os.path.join(log_dir, CONFIG_CHANGE_LOG_FILENAME)
    os.makedirs(log_dir, exist_ok=True)

    # Simple rotation so the file does not grow without limit
    if os.path.exists(log_path) and os.path.getsize(log_path) > CONFIG_CHANGE_LOG_MAX_BYTES:
        os.replace(log_path, log_path + ".old")

    file_exists = os.path.exists(log_path)
    now_str = dt_util.now().strftime("%Y-%m-%d %H:%M:%S")

    with open(log_path, "a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f, delimiter=";")
        if not file_exists:
            writer.writerow(["timestamp", "entry_id", "title", "parameter", "value"])

        for key in sorted(config.keys()):
            writer.writerow([now_str, entry_id[:8], title, key, config[key]])
