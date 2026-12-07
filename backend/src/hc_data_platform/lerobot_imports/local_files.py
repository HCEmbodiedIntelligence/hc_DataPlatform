"""Validated local paths shared by LeRobot readers and capture receipt checks."""

import json
from pathlib import Path, PurePosixPath
from typing import Any


def safe_relative(value: str) -> str:
    if (
        not value
        or PurePosixPath(value).is_absolute()
        or "\\" in value
        or ":" in value
        or any(p in {"", ".", ".."} for p in value.split("/"))
    ):
        raise ValueError(f"LEROBOT_UNSAFE_PATH: {value}")
    return value


def local_file(root: Path, relative: str) -> Path:
    path = root / safe_relative(relative)
    if any(p.is_symlink() for p in (path, *path.parents) if p != root.parent):
        raise ValueError(f"LEROBOT_SYMLINK: {relative}")
    if not path.is_file():
        raise ValueError(f"LEROBOT_ASSET_MISSING: {relative}")
    return path


def format_path(template: str, **values: Any) -> str:
    try:
        return safe_relative(template.format(**values))
    except (KeyError, ValueError, TypeError) as exc:
        raise ValueError("LEROBOT_PATH_TEMPLATE: unsupported v3 path template") from exc


def episode_evidence_prefix(root: Path, index: int) -> str:
    """HC collection exports carry independent source and depth evidence per member."""
    if not (root / "hc/collection.json").is_file():
        return ""
    collection = json.loads(local_file(root, "hc/collection.json").read_bytes())
    prefix = f"hc/episodes/{index:06d}"
    members = collection.get("members") if isinstance(collection, dict) else None
    if not isinstance(members, list):
        raise ValueError("LEROBOT_EPISODE_MAPPING: invalid collection members")
    members = [m for m in members if isinstance(m, dict) and m.get("episode_index") == index]
    if len(members) != 1 or members[0].get("attachments_root") != prefix:
        raise ValueError("LEROBOT_EPISODE_MAPPING: invalid collection evidence directory")
    return prefix + "/"


def episode_evidence_file(relative: str, indexes: set[int]) -> bool:
    if relative == "hc/collection.json":
        return True
    if relative.startswith("hc/episodes/"):
        parts = relative.split("/", 3)
        if len(parts) != 4 or len(parts[2]) != 6 or not parts[2].isascii() or not parts[2].isdecimal():
            return False
        if int(parts[2]) not in indexes:
            return False
        relative = parts[3]
    return relative in {"hc/source.json", "hc/calibration.json", "hc/modalities.json"} or relative.startswith("hc/depth/")
