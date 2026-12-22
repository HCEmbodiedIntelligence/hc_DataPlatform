"""Helpers for official LeRobot v0.7.2 (v3.0) training-ready exports.

Provides:
- opaque ``robot_<32hex>`` detection and canonical ``robot_type`` resolution
- gripper action merging from ``action.hand.{left,right}`` into ``action``
- training column allowlist filtering (keeping only model inputs + bookkeeping)
- sequential packed Parquet shard writer (one row group per episode)
- header-only PyAV video frame-count & last-frame timestamp bounds validation
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from .lerobot_language import LANGUAGE_FEATURES

_OPAQUE_ROBOT_ID_RE = re.compile(r"^robot_[0-9a-f]{32}$")
_DATA_TEMPLATE = "data/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet"

BOOKKEEPING_FEATURES = frozenset(
    {"index", "frame_index", "episode_index", "task_index", "timestamp"}
)
HAND_ACTION_FEATURES = frozenset({"action.hand.left", "action.hand.right"})

_GRIPPER_AXIS_CANDIDATES: dict[str, tuple[tuple[str, str], ...]] = {
    "left": (
        ("L_ban", "L_ban"),
        ("gripper_bin", "left_grip"),
        ("gripper", "left_grip"),
        ("left_gripper", "left_grip"),
        ("left_grip", "left_grip"),
    ),
    "right": (
        ("R_ban", "R_ban"),
        ("gripper_bin", "right_grip"),
        ("gripper", "right_grip"),
        ("right_gripper", "right_grip"),
        ("right_grip", "right_grip"),
    ),
}


def is_unresolved_robot_type(value: object) -> bool:
    """Return True if robot_type is missing, unknown, or an opaque robot_<32hex> hash."""
    if not isinstance(value, str):
        return True
    stripped = value.strip()
    if stripped.lower() in {"", "unknown"}:
        return True
    return bool(_OPAQUE_ROBOT_ID_RE.fullmatch(stripped))


def _normalize_model_code(value: str) -> str:
    stripped = value.strip()
    if stripped.upper() in {"X1", "X1L"}:
        return stripped.lower()
    return stripped


def resolve_clean_robot_type(
    current: object,
    resolved: str | None = None,
    fallback_robot_id: str | None = None,
) -> str:
    """Resolve canonical robot_type without leaking opaque robot_<32hex> hashes."""
    if not is_unresolved_robot_type(current):
        return _normalize_model_code(str(current))
    if not is_unresolved_robot_type(resolved):
        return _normalize_model_code(str(resolved))
    if not is_unresolved_robot_type(fallback_robot_id):
        return _normalize_model_code(str(fallback_robot_id))
    return "unknown"


@dataclass(frozen=True)
class GripperMergeAxis:
    side: str
    source_feature: str
    source_index: int
    out_name: str
    out_unit: str


@dataclass(frozen=True)
class GripperMergePlan:
    axes: tuple[GripperMergeAxis, ...]
    consumed_features: frozenset[str]


def plan_gripper_merge(features: Mapping[str, Mapping[str, Any]]) -> GripperMergePlan | None:
    """Plan merging left/right gripper command axes from action.hand.* into action."""
    action_spec = features.get("action")
    if not isinstance(action_spec, Mapping):
        return None
    existing_names = set(action_spec.get("names") or ())
    axes: list[GripperMergeAxis] = []
    consumed: set[str] = set()

    for side, feature_key, default_name in (
        ("left", "action.hand.left", "left_grip"),
        ("right", "action.hand.right", "right_grip"),
    ):
        spec = features.get(feature_key)
        if not isinstance(spec, Mapping):
            continue
        shape = spec.get("shape") or [1]
        dim = int(shape[0]) if isinstance(shape, (list, tuple)) and shape else 1
        names = list(spec.get("names") or ())
        units = list(spec.get("units") or ())

        src_idx: int | None = None
        out_name = default_name
        if dim == 1:
            src_idx = 0
            if len(names) == 1 and names[0] in {"L_ban", "R_ban"}:
                out_name = str(names[0])
        else:
            for candidate_src, mapped_name in _GRIPPER_AXIS_CANDIDATES[side]:
                if candidate_src in names:
                    src_idx = names.index(candidate_src)
                    out_name = mapped_name
                    break

        if src_idx is None:
            continue
        if out_name in existing_names:
            consumed.add(feature_key)
            continue
        out_unit = str(units[src_idx]) if src_idx < len(units) else "command"
        axes.append(
            GripperMergeAxis(
                side=side,
                source_feature=feature_key,
                source_index=src_idx,
                out_name=out_name,
                out_unit=out_unit,
            )
        )
        consumed.add(feature_key)
        existing_names.add(out_name)

    if not axes:
        return None
    return GripperMergePlan(axes=tuple(axes), consumed_features=frozenset(consumed))


def apply_gripper_merge_to_info(
    features: dict[str, dict[str, Any]],
    plan: GripperMergePlan | None,
) -> None:
    """Mutate meta/info.json features dict in-place according to a GripperMergePlan."""
    if plan is None:
        return
    action_spec = features["action"]
    shape = action_spec.get("shape") or [0]
    base_dim = int(shape[0]) if isinstance(shape, (list, tuple)) and shape else 0
    action_spec["shape"] = [base_dim + len(plan.axes)]
    if isinstance(action_spec.get("names"), list):
        action_spec["names"] = [*action_spec["names"], *(a.out_name for a in plan.axes)]
    if isinstance(action_spec.get("units"), list):
        action_spec["units"] = [*action_spec["units"], *(a.out_unit for a in plan.axes)]
    for key in plan.consumed_features:
        features.pop(key, None)


def _column_to_2d(array: pa.Array | pa.ChunkedArray, np_dtype: np.dtype) -> np.ndarray:
    if isinstance(array, pa.ChunkedArray):
        array = array.combine_chunks()
    nrows = len(array)
    if nrows == 0:
        if pa.types.is_fixed_size_list(array.type):
            return np.empty((0, array.type.list_size), dtype=np_dtype)
        return np.empty((0, 1), dtype=np_dtype)
    if pa.types.is_fixed_size_list(array.type):
        width = array.type.list_size
        values = array.values.to_numpy(zero_copy_only=False).astype(np_dtype, copy=False)
        return values.reshape(nrows, width)
    if pa.types.is_list(array.type) or pa.types.is_large_list(array.type):
        rows = array.to_pylist()
        return np.asarray(rows, dtype=np_dtype)
    values = array.to_numpy(zero_copy_only=False).astype(np_dtype, copy=False)
    return values.reshape(nrows, 1)


def merge_gripper_action_array(
    raw_table: pa.Table,
    plan: GripperMergePlan,
    target_type: pa.DataType,
) -> pa.Array:
    """Concatenate base action column with planned gripper command axes."""
    if not pa.types.is_fixed_size_list(target_type):
        raise ValueError(f"merged action target type must be FixedSizeList, got {target_type}")
    value_type = target_type.value_type
    np_dtype = np.dtype(np.float32 if pa.types.is_float32(value_type) else np.float64)
    base = _column_to_2d(raw_table["action"], np_dtype)
    extras = [
        _column_to_2d(raw_table[axis.source_feature], np_dtype)[:, axis.source_index : axis.source_index + 1]
        for axis in plan.axes
    ]
    merged = np.concatenate([base, *extras], axis=1)
    if merged.shape[1] != target_type.list_size:
        raise ValueError(
            f"merged action width {merged.shape[1]} != schema width {target_type.list_size}"
        )
    flat = pa.array(np.ascontiguousarray(merged, dtype=np_dtype).reshape(-1), type=value_type)
    return pa.FixedSizeListArray.from_arrays(flat, merged.shape[1])


def is_kept_training_feature(name: str, *, include_hand_actions: bool) -> bool:
    """Return True if a feature belongs in a clean LeRobot training dataset."""
    if name in BOOKKEEPING_FEATURES or name in LANGUAGE_FEATURES:
        return True
    if name in {"observation.state", "action"}:
        return True
    if name.startswith("observation.images."):
        return True
    if include_hand_actions and name in HAND_ACTION_FEATURES:
        return True
    return False


class PackedDataWriter:
    """Pack multiple episodes sequentially into data/chunk-XXX/file-YYY.parquet shards.

    Each episode is written as one Parquet row group matching official LeRobot v3.0.
    Must be called sequentially (e.g. from the main assembly thread).
    """

    def __init__(
        self,
        root: Path,
        *,
        data_files_size_in_mb: int = 100,
        chunks_size: int = 1000,
    ) -> None:
        self.root = Path(root)
        self.max_bytes = max(1, int(data_files_size_in_mb)) * 1024 * 1024
        self.chunks_size = max(1, int(chunks_size))
        self._chunk_index = 0
        self._file_index = 0
        self._bytes_written = 0
        self._writer: pq.ParquetWriter | None = None
        self._schema: pa.Schema | None = None

    def _roll_file(self) -> None:
        self.close()
        self._file_index += 1
        if self._file_index >= self.chunks_size:
            self._chunk_index += 1
            self._file_index = 0
        self._bytes_written = 0

    def _current_relpath(self) -> str:
        return _DATA_TEMPLATE.format(chunk_index=self._chunk_index, file_index=self._file_index)

    def write_episode(self, table: pa.Table) -> tuple[int, int, str]:
        if table.num_rows <= 0:
            raise ValueError("cannot write empty episode table to packed shard")
        est_bytes = int(table.nbytes)
        if self._writer is not None and self._bytes_written > 0 and self._bytes_written + est_bytes > self.max_bytes:
            self._roll_file()
        rel = self._current_relpath()
        if self._writer is None:
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            self._schema = table.schema
            self._writer = pq.ParquetWriter(path, table.schema, compression="snappy", use_dictionary=True)
        elif self._schema is not None and not table.schema.equals(self._schema):
            raise ValueError("packed data shard episode schema mismatch")
        self._writer.write_table(table, row_group_size=table.num_rows)
        self._bytes_written += est_bytes
        return self._chunk_index, self._file_index, rel

    def close(self) -> None:
        if self._writer is not None:
            self._writer.close()
            self._writer = None
            self._schema = None


def verify_exported_video_frames(
    video_path: Path | str,
    *,
    expected_frames: int,
    fps: float | int,
) -> None:
    """Header-only PyAV check that video frames and last parquet timestamp stay in bounds."""
    import av

    if expected_frames <= 0:
        raise ValueError("LEROBOT_VIDEO_FRAME_COUNT_MISMATCH")
    with av.open(str(video_path)) as container:
        if not container.streams.video:
            raise ValueError("LEROBOT_VIDEO_STREAM_MISSING")
        stream = container.streams.video[0]
        nb_frames = int(stream.frames or 0)
        if nb_frames > 0 and nb_frames != expected_frames:
            raise ValueError(
                f"LEROBOT_VIDEO_FRAME_COUNT_MISMATCH: video={nb_frames} parquet={expected_frames}"
            )
        effective_frames = nb_frames if nb_frames > 0 else expected_frames
        avg_fps = float(stream.average_rate) if stream.average_rate else float(fps)
    max_ts = float(np.float32((expected_frames - 1) / float(fps)))
    max_index = round(max_ts * avg_fps)
    if not (0 <= max_index < effective_frames):
        raise ValueError(
            f"LEROBOT_VIDEO_TIMESTAMP_OUT_OF_RANGE: max_index={max_index} frames={effective_frames} avg_fps={avg_fps}"
        )
