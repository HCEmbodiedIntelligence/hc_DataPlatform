"""Durable per-job export workspace, atomic episode checkpoints, and fast hashing."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .models import canonical

_HASH_CHUNK_BYTES = 16 * 1024 * 1024
_HEARTBEAT_INTERVAL_SECONDS = 15.0
_last_heartbeats: dict[str, float] = {}
_hb_lock = threading.Lock()


def job_workspace_directory(
    packages_directory: Path,
    job_id: str,
    generation: int,
    *,
    member_count: int = 1,
) -> Path:
    """Return a stable per-job/generation directory suitable for shard checkpoint resume."""
    from .delivery import delivery_work_directory

    safe_job = "".join(c if c.isalnum() or c in "-_" else "_" for c in str(job_id))
    return delivery_work_directory(packages_directory, member_count=member_count) / (
        f"job-{safe_job}-gen-{int(generation)}"
    )


def touch_workspace_heartbeat(work_dir: Path | None, *, force: bool = False) -> None:
    if work_dir is None:
        return
    key = str(work_dir)
    now = time.monotonic()
    with _hb_lock:
        if not force and now - _last_heartbeats.get(key, 0.0) < _HEARTBEAT_INTERVAL_SECONDS:
            return
        _last_heartbeats[key] = now
    try:
        hb = work_dir / ".heartbeat"
        work_dir.mkdir(parents=True, exist_ok=True)
        hb.touch()
    except OSError:
        pass


def write_episode_checkpoint(done_path: Path, payload: dict[str, Any]) -> None:
    """Atomically write an episode/shard completion marker."""
    done_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = done_path.with_name(f".{done_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_bytes(canonical(payload))
        os.replace(tmp, done_path)
    finally:
        tmp.unlink(missing_ok=True)


def read_episode_checkpoint(
    done_path: Path,
    base_dir: Path,
    *,
    file_entries_key: str = "files",
    cleanup_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Load and validate an atomic completion marker; purge partial state if corrupted."""
    if not done_path.is_file():
        return None
    try:
        payload = json.loads(done_path.read_bytes())
        if not isinstance(payload, dict):
            raise ValueError("checkpoint is not an object")
        entries = payload.get(file_entries_key)
        if entries is not None:
            if not isinstance(entries, list):
                raise ValueError("checkpoint files entry is not a list")
            for item in entries:
                rel = item.get("path") if isinstance(item, dict) else None
                expected_size = item.get("size") if isinstance(item, dict) else None
                if not isinstance(rel, str) or not rel or rel.startswith("/") or ".." in Path(rel).parts:
                    raise ValueError("invalid checkpoint relative path")
                target = base_dir / rel
                if not target.is_file():
                    raise FileNotFoundError(target)
                if isinstance(expected_size, int) and target.stat().st_size != expected_size:
                    raise ValueError("checkpoint file size mismatch")
        return payload
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        done_path.unlink(missing_ok=True)
        if cleanup_dir is not None and cleanup_dir.exists():
            shutil.rmtree(cleanup_dir, ignore_errors=True)
        return None


def cleanup_job_workspace(work_dir: Path | None) -> None:
    if work_dir is None:
        return
    with _hb_lock:
        _last_heartbeats.pop(str(work_dir), None)
    shutil.rmtree(work_dir, ignore_errors=True)


def sweep_stale_workspaces(work_root: Path, *, max_age_seconds: int = 43200) -> int:
    """Remove abandoned job-* or attempt-* workspaces older than max_age_seconds."""
    if not work_root.is_dir():
        return 0
    cutoff = time.time() - max(60, int(max_age_seconds))
    removed = 0
    try:
        entries = list(work_root.iterdir())
    except OSError:
        return 0
    for entry in entries:
        if not entry.is_dir() or not (entry.name.startswith("job-") or entry.name.startswith("attempt-")):
            continue
        try:
            hb = entry / ".heartbeat"
            mtime = hb.stat().st_mtime if hb.is_file() else entry.stat().st_mtime
            if mtime < cutoff:
                shutil.rmtree(entry, ignore_errors=True)
                removed += 1
        except OSError:
            continue
    return removed


def hash_file_with_checkpoint(
    path: Path,
    checkpoint: Callable[[], None] = lambda: None,
    *,
    chunk_size: int = _HASH_CHUNK_BYTES,
) -> str:
    """Compute SHA-256 with a reusable readinto buffer (zero per-chunk bytes alloc)."""
    digest = hashlib.sha256()
    buf = bytearray(max(1024 * 1024, int(chunk_size)))
    view = memoryview(buf)
    with Path(path).open("rb") as stream:
        while True:
            n = stream.readinto(buf)
            if not n:
                break
            checkpoint()
            digest.update(view[:n])
    return digest.hexdigest()
