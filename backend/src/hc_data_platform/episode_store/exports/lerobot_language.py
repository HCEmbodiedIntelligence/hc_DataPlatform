"""Official HuggingFace LeRobot v0.7.1 (v3.0) language annotation & video metadata helpers.

Matches upstream ``huggingface/lerobot``:
- ``src/lerobot/datasets/language.py`` (``language_persistent``, ``language_events``)
- ``src/lerobot/annotations/steerable_pipeline/writer.py`` (broadcast persistent slice,
  empty event slice, sort order, drop legacy ``subtask_index``)
- ``src/lerobot/configs/video.py`` (canonical RGB & 12-bit HEVC depth metadata)
"""

from __future__ import annotations

import hashlib
import json
from bisect import bisect_left
from collections.abc import Sequence
from typing import Any

import numpy as np
import pyarrow as pa

from hc_data_platform.annotation.subtasks import SubtaskProjection, verify_snapshot

LANGUAGE_PERSISTENT = "language_persistent"
LANGUAGE_EVENTS = "language_events"
LANGUAGE_COLUMNS = (LANGUAGE_PERSISTENT, LANGUAGE_EVENTS)

LANGUAGE_FEATURES: dict[str, dict[str, Any]] = {
    LANGUAGE_PERSISTENT: {"dtype": "language", "shape": [1], "names": None},
    LANGUAGE_EVENTS: {"dtype": "language", "shape": [1], "names": None},
}

# Explicit Arrow schemas matching upstream PERSISTENT_ROW_FIELDS / EVENT_ROW_FIELDS.
# Uses ``pa.list_(pa.string())`` instead of ``pa.json_()`` for ``tool_calls`` because
# PyArrow 25.0.1 raises ArrowNotImplementedError when materializing ``pa.json_()``
# from Python lists; HuggingFace ``datasets`` casts ``list<string>`` cleanly into
# ``datasets.List(datasets.Json())``.
LANGUAGE_PERSISTENT_ARROW_TYPE = pa.list_(
    pa.struct(
        [
            pa.field("role", pa.string(), nullable=False),
            pa.field("content", pa.string(), nullable=True),
            pa.field("style", pa.string(), nullable=True),
            pa.field("timestamp", pa.float32(), nullable=False),
            pa.field("camera", pa.string(), nullable=True),
            pa.field("tool_calls", pa.list_(pa.string()), nullable=True),
        ]
    )
)

LANGUAGE_EVENTS_ARROW_TYPE = pa.list_(
    pa.struct(
        [
            pa.field("role", pa.string(), nullable=False),
            pa.field("content", pa.string(), nullable=True),
            pa.field("style", pa.string(), nullable=True),
            pa.field("camera", pa.string(), nullable=True),
            pa.field("tool_calls", pa.list_(pa.string()), nullable=True),
        ]
    )
)


def build_persistent_subtasks(
    selection: Any,
    parent_frame_indices: Sequence[int],
    output_timestamps: Sequence[float],
) -> list[dict[str, Any]]:
    """Build official ``language_persistent`` subtask rows aligned to retained frames."""
    if selection.annotation_file is None or not parent_frame_indices:
        return []
    if len(parent_frame_indices) != len(output_timestamps):
        raise ValueError("parent_frame_indices and output_timestamps must have equal length")

    annotation_file = selection.annotation_file
    expected_sha = annotation_file.file.content_sha256
    if hashlib.sha256(annotation_file.content).hexdigest() != expected_sha:
        raise ValueError("EXPORT_ANNOTATION_HASH_MISMATCH")

    document = json.loads(annotation_file.content)
    data = selection.package.receipt.data

    if selection.track is not None and selection.track.annotation_ids:
        tags = list(SubtaskProjection.freeze(document, data, expected_sha, selection.track).segments)
    else:
        saved = verify_snapshot(document, data)
        all_tags = list(saved.tags)
        parent_ids = {
            tag.parent_annotation_id
            for tag in all_tags
            if tag.parent_annotation_id is not None
        }
        if parent_ids:
            leaf_tags = [tag for tag in all_tags if tag.annotation_id not in parent_ids]
            tags = leaf_tags if leaf_tags else all_tags
        else:
            tags = all_tags
        tags.sort(key=lambda tag: (tag.start_step, tag.end_step, tag.annotation_id))

    rows: list[dict[str, Any]] = []
    used_positions: set[int] = set()
    n_frames = len(parent_frame_indices)

    for tag in tags:
        text = (tag.label or tag.tag_id).strip()
        if not text:
            continue
        pos = bisect_left(parent_frame_indices, tag.start_step)
        while pos < n_frames and parent_frame_indices[pos] < tag.end_step and pos in used_positions:
            pos += 1
        if pos < n_frames and parent_frame_indices[pos] < tag.end_step:
            used_positions.add(pos)
            rows.append(
                {
                    "role": "assistant",
                    "content": text,
                    "style": "subtask",
                    "timestamp": float(np.float32(output_timestamps[pos])),
                    "camera": None,
                    "tool_calls": None,
                }
            )

    rows.sort(key=lambda row: (row["timestamp"], row["style"] or "", row["role"]))
    return rows


def normalize_clean_video_feature_info(feature: dict[str, Any], fps: float | int) -> None:
    """Normalize RGB and 12-bit HEVC depth video metadata to official LeRobot v3.0 keys."""
    info = feature.setdefault("info", {})
    for key in [k for k in info if k.startswith("hc.")]:
        info.pop(key, None)

    shape = feature.get("shape")
    if isinstance(shape, (list, tuple)) and len(shape) == 3:
        height, width, channels = shape
        info.setdefault("video.height", int(height))
        info.setdefault("video.width", int(width))
        info.setdefault("video.channels", int(channels))

    info.setdefault("video.fps", fps)
    info.setdefault("has_audio", False)
    info.setdefault("is_depth_map", False)

    if info.get("is_depth_map"):
        info.setdefault("depth_unit", "mm")
        info.setdefault("video.channels", 1)
        info.setdefault("video.video_backend", "pyav")
