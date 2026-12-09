"""Device-facing firmware check and file resolution (OTA from Edge server)."""
import re
from pathlib import Path
from config import DATA_ROOT
from typing import Any, Dict, Optional, Tuple

from .firmware_catalog import FIRMWARE_FILES, read_entries

_REPO_FIRMWARE_DIR = DATA_ROOT / "firmware"


def _version_tuple(v: str) -> Tuple[int, ...]:
    if not v:
        return (0,)
    parts = re.findall(r"\d+", str(v))
    if not parts:
        return (0,)
    out = []
    for p in parts[:8]:
        try:
            out.append(int(p))
        except ValueError:
            out.append(0)
    return tuple(out)


def _version_from_entry(firmware_id: str, info: Dict[str, Any]) -> Optional[str]:
    v = info.get("version")
    if v and str(v).strip():
        return str(v).strip()
    name = info.get("name") or ""
    m = re.search(r"(\d+\.\d+\.\d+)", str(name))
    if m:
        return m.group(1)
    return None


def _firmware_dir_for_id(firmware_id: str, metadata: Dict[str, Any]) -> str:
    info = metadata.get(firmware_id) or {}
    folder = info.get("folder", firmware_id)
    return _REPO_FIRMWARE_DIR / folder


def _firmware_bin_exists(firmware_id: str, metadata: Dict[str, Any]) -> bool:
    d = _firmware_dir_for_id(firmware_id, metadata)
    return (d / "firmware.bin").is_file()


def find_upgrade_for_device(current_version: str, device_type: str = "") -> Optional[Tuple[str, str, str]]:
    """
    Return (firmware_id, target_version, description) if a newer build exists on disk.
    """
    metadata = read_entries()
    if not metadata:
        return None

    cur = _version_tuple(current_version)
    device_type = device_type.strip().casefold()
    best: Optional[Tuple[Tuple[int, ...], str, str, str]] = None

    for firmware_id, info in metadata.items():
        if not isinstance(info, dict):
            continue
        if str(info.get("device_type") or "").strip().casefold() != device_type:
            continue
        ver = _version_from_entry(firmware_id, info)
        if not ver:
            continue
        if not _firmware_bin_exists(firmware_id, metadata):
            continue
        vt = _version_tuple(ver)
        if vt <= cur:
            continue
        desc = (info.get("description") or info.get("name") or "").strip()
        if best is None or vt > best[0]:
            best = (vt, firmware_id, ver, desc)

    if not best:
        return None
    _, fid, ver, desc = best
    return (fid, ver, desc or "Firmware update")


def get_firmware_file_path(firmware_id: str, filename: str) -> Optional[Path]:
    metadata = read_entries()
    if firmware_id not in metadata:
        return None
    if filename not in FIRMWARE_FILES:
        return None
    d = _firmware_dir_for_id(firmware_id, metadata)
    path = (d / filename).resolve()
    if not path.is_file():
        return None
    if not path.is_relative_to(_REPO_FIRMWARE_DIR):
        return None
    return path
