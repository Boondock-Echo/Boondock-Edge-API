#!/usr/bin/env python3
"""Install-time setup for the Boondock Edge API.

This is intentionally the single entry point for persistent application
initialization.  ``install.sh`` writes the requested configuration to
``setup.json`` and invokes this program; normal server startup must not change
installation settings.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from config import Config, CODE_ROOT, DATA_ROOT
from release_metadata import (
    manifest_lock, parse_version, read_build_info, read_json_object, update_component,
)

CODE_ROOT = Path(__file__).resolve().parent

LOGGER = logging.getLogger("boondock.setup")

DEVICE_SETTINGS = {
    "boondock_edge": "edge_recorders_enabled",
    "uniden_scanner": "uniden_scanners_enabled",
}
INBOX_VIEWS = {"continuous", "pagination"}
MESSAGE_SORTING = {"newest", "oldest"}


class SetupError(ValueError):
    """Raised when setup.json is missing or contains an invalid option."""


def import_hallucination_defaults(settings_manager: Any) -> int:
    """Add bundled phrases as whole-transcript rules without replacing custom rules."""
    path = CODE_ROOT / "app" / "services" / "hallucinations.txt"
    phrases = path.read_text(encoding="utf-8").splitlines()
    existing = {
        item["pattern"].casefold()
        for item in settings_manager.get_all_hallucinations()
        if item["match_type"] == "regex" and not item["case_sensitive"]
    }
    imported = 0
    for line in phrases:
        phrase = line.strip()
        if not phrase:
            continue
        # Escape punctuation and URLs; short phrases must not match inside
        # otherwise valid radio traffic. Whitespace around a result is harmless.
        pattern = r"\A\s*" + re.escape(phrase) + r"\s*\Z"
        if pattern.casefold() in existing:
            continue
        if settings_manager.save_hallucination({
            "pattern": pattern,
            "match_type": "regex",
            "case_sensitive": False,
        }) < 0:
            raise RuntimeError("Unable to import bundled hallucination patterns")
        existing.add(pattern.casefold())
        imported += 1
    LOGGER.info("Imported %s bundled hallucination patterns", imported)
    return imported


def load_setup(path: Path) -> dict[str, Any]:
    """Read and validate an installer-generated setup document."""
    try:
        with path.open("r", encoding="utf-8") as setup_file:
            setup = json.load(setup_file)
    except FileNotFoundError as exc:
        raise SetupError(f"Setup file does not exist: {path}") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise SetupError(f"Unable to read setup file {path}: {exc}") from exc

    if not isinstance(setup, dict):
        raise SetupError("The setup document must be a JSON object")

    admin = setup.get("admin")
    if not isinstance(admin, dict):
        raise SetupError("admin must be an object")
    email = admin.get("email")
    password = admin.get("password")
    if not isinstance(email, str) or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email.strip()):
        raise SetupError("admin.email must be a valid email address")
    if not isinstance(password, str) or len(password) < 8:
        raise SetupError("admin.password must contain at least 8 characters")
    admin["email"] = email.strip().lower()

    selected_devices = setup.get("selected_devices", [])
    if not isinstance(selected_devices, list) or not all(isinstance(item, str) for item in selected_devices):
        raise SetupError("selected_devices must be an array of device names")
    unknown_devices = sorted(set(selected_devices) - DEVICE_SETTINGS.keys())
    if unknown_devices:
        raise SetupError(f"Unsupported selected_devices: {', '.join(unknown_devices)}")

    wifi = setup.get("wifi")
    if (
        wifi is None
        or not isinstance(wifi, dict)
        or not wifi.get("ssid")
        or "password" not in wifi
    ):
        setup['wifi'] = {
            "ssid": "boondockedge",
            "password": "edge@123",
            "ip_address": "10.42.0.1",
            "external_wifi": False,
        }
    else:
        setup['wifi']['external_wifi'] = True

    preferences = setup.get("preferences")
    if not isinstance(preferences, dict):
        raise SetupError("preferences must be an object")
    if preferences.get("inbox_view") not in INBOX_VIEWS:
        raise SetupError(f"preferences.inbox_view must be one of: {', '.join(sorted(INBOX_VIEWS))}")
    if preferences.get("message_sorting") not in MESSAGE_SORTING:
        raise SetupError(f"preferences.message_sorting must be one of: {', '.join(sorted(MESSAGE_SORTING))}")
    return setup


def auto_configure_connected_edge_devices(settings_manager: Any) -> dict[str, Any]:
    """Apply the saved network settings to every connected Edge USB device."""
    from serial.tools import list_ports

    from app.services.recorder_monitor import (
        _matches_esp32_bridge,
        run_autoconfig_sequence,
    )

    settings = settings_manager.get_all_settings() or {}
    host_ssid = settings.get("ssid")
    host_password = settings.get("host_password")
    host_ip = settings.get("host_ip")
    host_port = settings.get("host_port", "4000")
    if not all((host_ssid, host_password, host_ip, host_port)):
        LOGGER.warning("Skipping USB device autoconfiguration: host settings are incomplete")
        LOGGER.warning("%s, %s, %s, %s",host_ssid, host_password, host_ip, host_port)
        return {}

    results = {}
    try:
        connected_ports = list_ports.comports()
    except Exception as exc:  # USB discovery should not prevent application setup.
        LOGGER.warning("Unable to enumerate USB devices for autoconfiguration: %s", exc)
        return results

    for port_info in connected_ports:
        if not _matches_esp32_bridge(port_info):
            continue
        port = port_info.device
        LOGGER.info("Autoconfiguring connected Boondock Edge device on %s", port)
        results[port] = run_autoconfig_sequence(
            port,
            host_ssid,
            host_password,
            host_ip,
            host_port,
        )

    if not results:
        LOGGER.info("No connected Boondock Edge USB devices found during setup")
    return results


def initialize(setup: dict[str, Any]) -> None:
    """Create installation data once; leave an existing installation unchanged."""
    from app.services.db_initializer import initialize_settings_database
    from app.services.recordings_db_initializer import initialize_db
    from app.services.settings_manager import get_settings_manager
    from app.utils.password_utils import hash_password

    default_group_id = initialize_settings_database()
    if default_group_id is None:
        LOGGER.info("Settings database already initialized; skipping installation setup")
        return
    settings_manager = get_settings_manager()
    import_hallucination_defaults(settings_manager)
    admin = setup["admin"]
    preferences = setup["preferences"]
    admin_user = {
        "name": "Administrator",
        "password": hash_password(admin["password"]),
        "role": "admin",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "groups": [default_group_id],
        "preferences": {
            "display": {"time_format": "24h"},
            "inbox": {
                "records_per_page": 0 if preferences["inbox_view"] == "continuous" else 20,
                "sort_direction": (
                    "oldest_first" if preferences["message_sorting"] == "oldest"
                    else "newest_first"
                ),
                "show_full_timestamps": False,
                "show_time": True,
                "show_car": False,
                "show_channel": True,
                "show_person": False,
                "show_duplicate_recordings": False,
                "show_hallucinations": True,
            },
            "reports": {"density": "comfortable"},
        },
    }
    if not settings_manager.save_user(admin["email"], admin_user):
        raise RuntimeError("Unable to save the administrator account")

    selected = set(setup["selected_devices"])
    settings = {
        **{setting: device in selected for device, setting in DEVICE_SETTINGS.items()},
        "ssid": setup['wifi']['ssid'],
        "host_password": setup['wifi']['password'],
        "host_ip": setup['wifi']['ip_address'],
    }
    if not settings_manager.set_all_settings(settings):
        raise RuntimeError("Unable to save installation settings")
    initialize_db()
    if "boondock_edge" in selected:
        auto_configure_connected_edge_devices(settings_manager)

    LOGGER.info("API databases initialized in %s", DATA_ROOT)

def upgrade() -> None:
    """Apply every migration after the installed version."""
    from migrations.authorization import upgrade_authorization_schema
    from migrations.dashboard_cutover import upgrade_dashboard_schema
    from migrations.channel_settings_sync import upgrade_channel_settings_schema
    from migrations.cloud_device_events import upgrade_cloud_device_events_schema
    from migrations.keyword_actions import upgrade_keyword_actions_schema

    with manifest_lock(CODE_ROOT.parent):
        path = CODE_ROOT.parent / "manifest.json"
        manifest = read_json_object(path, missing_ok=True)
        installed = manifest.get("api") or {}
        if not isinstance(installed, dict):
            raise ValueError("manifest.api must be an object")
        version = installed.get("version")
        current = parse_version(version) if version else None

        # Both existing migrations predate the manifest.
        if current is None:
            upgrade_authorization_schema(Config.get_settings_db_path())
            upgrade_dashboard_schema(
                Config.get_settings_db_path(), Config.get_recordings_db_path(),
            )

        # Schema-based and safe to retry, including for versioned installations.
        # No release version has yet been assigned to channel delivery tracking.
        upgrade_channel_settings_schema(Config.get_settings_db_path())
        upgrade_keyword_actions_schema(Config.get_settings_db_path(), Config.get_recordings_db_path())
        upgrade_cloud_device_events_schema(Config.get_recordings_db_path().parent)

        # Add future migrations here with independent version checks, in order.

    LOGGER.info("Database migrations completed in %s", DATA_ROOT)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Manage Boondock Edge")
    commands = parser.add_subparsers(dest="command", required=True)

    setup_parser = commands.add_parser(
        "setup",
        help="initialize the application from an installer setup file",
    )
    setup_parser.add_argument(
        "--config",
        type=Path,
        required=True,
        help="path to setup.json",
    )

    commands.add_parser(
        "upgrade",
        help="apply upgrade-safe database and application initialization",
    )

    return parser

def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(levelname)s: %(message)s",
    )

    try:
        from migrations.firmware import FirmwareSourceError, sync_latest_firmware

        if args.command == "setup":
            initialize(load_setup(args.config))
        elif args.command == "upgrade":
            upgrade()

        LOGGER.info("Checking GitHub for firmware releases...")
        try:
            sync_latest_firmware(Config.get_settings_db_path(), DATA_ROOT)
        except FirmwareSourceError as exc:
            LOGGER.warning("Firmware refresh deferred: %s", exc)

        update_component(CODE_ROOT.parent, "api", read_build_info(CODE_ROOT))
        LOGGER.info("API %s completed successfully in %s", args.command, DATA_ROOT)
    except (ValueError, OSError, RuntimeError) as exc:
        LOGGER.error("%s failed: %s", args.command, exc)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
