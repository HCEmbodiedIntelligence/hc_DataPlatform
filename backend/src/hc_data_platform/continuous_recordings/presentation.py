"""Readable labels for recording responses; never change stored capture identities."""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import unquote

from .models import ContinuousRecording

_DISPLAY_TIMEZONE = timezone(timedelta(hours=8))
_MACHINE_ID = re.compile(r"[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
_GENERIC_NAMES = {"raw", "robot", "recording", "source", "data"}
_GENERIC_PARENT_DIRS = _GENERIC_NAMES | {"original", "capture_bundle", "uploads", "mcap"}


def decoded_filename(path: str | None) -> str | None:
    if not path:
        return None
    name = unquote(path).replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(
        c for c in unicodedata.normalize("NFC", name) if not unicodedata.category(c).startswith("C")
    )
    return name.strip()[:255] or None


def decoded_source_name(path: str | None) -> str | None:
    """Return a human-identifiable original uploaded file/bundle name."""
    if not path:
        return None
    normalized = unquote(path).replace("\\", "/")
    raw_parts = [
        "".join(
            c
            for c in unicodedata.normalize("NFC", part)
            if not unicodedata.category(c).startswith("C")
        ).strip()
        for part in normalized.split("/")
    ]
    if any(part == ".." for part in raw_parts):
        return decoded_filename(path)
    parts = [part for part in raw_parts if part and part != "."]
    if not parts:
        return None
    leaf = parts[-1]
    stem = PurePosixPath(leaf).stem.lower()
    if stem in _GENERIC_NAMES and len(parts) >= 2:
        parent = parts[-2]
        if (
            parent.lower() not in _GENERIC_PARENT_DIRS
            and not parent.isdecimal()
            and not _MACHINE_ID.search(parent)
        ):
            return f"{parent}/{leaf}"[:255]
    return leaf[:255] or None


def duration_seconds_from_ns(
    duration_ns: int | str | None,
    *,
    started_at: datetime | None = None,
    ended_at: datetime | None = None,
) -> float | None:
    """Convert nanosecond or timestamp duration to rounded seconds."""
    if duration_ns is not None:
        try:
            ns = int(duration_ns)
        except (TypeError, ValueError):
            ns = 0
        if ns > 0:
            return round(ns / 1_000_000_000, 2)
    if started_at is not None and ended_at is not None:
        seconds = (ended_at - started_at).total_seconds()
        if seconds > 0:
            return round(seconds, 2)
    return None


def readable_source_display_name(
    source_path: str | None,
    *,
    storage_prefix: str | None = None,
    capture_started_at: datetime | None = None,
) -> str | None:
    """Return a human-readable source name, avoiding bare 'raw.mcap'."""
    decoded = decoded_source_name(source_path)
    if decoded:
        if "/" in decoded:
            parent, leaf = decoded.rsplit("/", 1)
            if PurePosixPath(leaf).stem.lower() in _GENERIC_NAMES and parent:
                return parent[:255]
        if PurePosixPath(decoded).stem.lower() not in _GENERIC_NAMES:
            return decoded
    if storage_prefix:
        prefix_name = decoded_filename(storage_prefix)
        if prefix_name and prefix_name.lower().endswith(
            (".zip", ".tar", ".tar.gz", ".tgz", ".mcap")
        ):
            return prefix_name[:255]
    if capture_started_at is not None:
        stamp = capture_started_at.astimezone(_DISPLAY_TIMEZONE)
        return f"录制 {stamp:%Y-%m-%d %H:%M:%S}"
    return decoded


def recording_filename(
    recording: ContinuousRecording, task_code: str | None, source: str | None
) -> str:
    name = decoded_filename(source)
    stem = PurePosixPath(name).stem if name else ""
    if (
        name
        and stem.lower() not in _GENERIC_NAMES
        and not stem.isdecimal()
        and not _MACHINE_ID.search(stem)
    ):
        return name
    task = f"T{int(task_code)}" if task_code and task_code.isdecimal() else "recording"
    stamp = recording.capture_started_at.astimezone(_DISPLAY_TIMEZONE)
    suffix = PurePosixPath(name).suffix.lower() if name else ""
    return f"{task}_{stamp:%Y%m%d_%H%M%S}_{stamp.microsecond // 1000:03d}{suffix}"


def _fetch_presentation_labels(
    cursor: Any, scope: Any, items: tuple[ContinuousRecording, ...]
) -> dict[str, tuple[Any, ...]]:
    cursor.execute(
        """SELECT r.recording_id,t.task_code,robot.display_name,
                  COALESCE(m.source_path,source.asset_path),t.description,t.name,p.status,
                  t.model_instruction_en,t.model_instruction_zh
           FROM ingest.continuous_recordings r
           LEFT JOIN collection_tasks.collection_tasks t
             ON t.organization_id=r.organization_id AND t.project_id=r.project_id
            AND t.collection_task_id=r.collection_task_id
            AND t.upload_region_code=r.region_code
           LEFT JOIN robotics.robot_assets robot
             ON robot.organization_id=r.organization_id AND robot.robot_id=r.robot_id
           LEFT JOIN LATERAL (
               SELECT source_path FROM ingest.mcap_processing_files m
               WHERE m.organization_id=r.organization_id AND m.project_id=r.project_id
                 AND m.region_code=r.region_code AND m.recording_id=r.recording_id
               ORDER BY m.created_at DESC,m.processing_id DESC LIMIT 1
           ) m ON true
           LEFT JOIN LATERAL (
               SELECT asset_path FROM ingest.recording_upload_assets a
               WHERE a.organization_id=r.organization_id AND a.project_id=r.project_id
                 AND a.region_code=r.region_code AND a.upload_id=r.recording_upload_id
                 AND right(lower(a.asset_path), 5) = '.mcap'
               ORDER BY (left(a.asset_path, 16) = 'source/original/') DESC, a.asset_path
               LIMIT 1
           ) source ON true
           LEFT JOIN ingest.recording_episode_processing p
             ON (p.organization_id,p.project_id,p.region_code,p.recording_id)
              =(r.organization_id,r.project_id,r.region_code,r.recording_id)
            AND p.episode_id='episode_full_recording'
            AND p.finalized_revision=r.finalized_revision
            AND r.ingest_mode='WHOLE_RECORDING'
           WHERE r.organization_id=%s AND r.project_id=%s AND r.region_code=%s
             AND r.recording_id=ANY(%s)""",
        (
            scope.organization_id,
            scope.project_id,
            scope.region_code,
            [r.recording_id for r in items],
        ),
    )
    return {row[0]: row[1:] for row in cursor.fetchall()}


def present_recordings(
    connection_factory,
    items: tuple[ContinuousRecording, ...],
    *,
    cursor: Any | None = None,
):
    if not items:
        return items
    scope = items[0].scope
    if any(item.scope != scope for item in items):
        raise ValueError("recording labels must be read within one scope")
    if cursor is not None:
        labels = _fetch_presentation_labels(cursor, scope, items)
    else:
        connection = connection_factory()
        try:
            with connection.cursor() as owned_cursor:
                labels = _fetch_presentation_labels(owned_cursor, scope, items)
        finally:
            connection.close()
    return tuple(
        _present(item, *labels.get(item.recording_id, (None, None, None, None, None, None, None, None)))
        for item in items
    )


def _present(
    recording, task_code, robot_name, source, task_description=None,
    task_name=None, whole_episode_status=None,
    model_instruction_en=None, model_instruction_zh=None,
):
    from hc_data_platform.collection_tasks.models import resolve_tasks_parquet_instruction

    description = resolve_tasks_parquet_instruction(
        model_instruction_en=model_instruction_en or "",
        model_instruction_zh=model_instruction_zh or "",
        description=task_description or "",
        name=task_name or "",
    )
    return recording.model_copy(
        update={
            "whole_episode_status": whole_episode_status,
            "file_name": recording_filename(recording, task_code, source),
            "source_file_name": decoded_source_name(source),
            "robot_name": robot_name,
            "task_code": task_code,
            "default_task_labels": (description,) if description else (),
        }
    )
