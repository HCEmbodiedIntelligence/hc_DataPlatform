"""Helpers for official LeRobot v0.7.2 (v3.0) training-ready exports.

Provides:
- opaque ``robot_<32hex>`` detection and canonical ``robot_type`` resolution
- canonical dual-arm body joint selection (default 14-dim arms; optional ``include_waist``)
- stationary / default-spike waist action sanitization when ``include_waist=True``
- strict binary gripper action merging from ``action.hand.{left,right}`` into ``action``
- training column allowlist filtering (keeping only model inputs + bookkeeping)
- sequential packed Parquet shard writer (one row group per episode)
- strict PyAV video frame-count, duration & last-frame timestamp bounds validation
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

CANONICAL_X1_ARM_JOINTS = tuple(f"Joint{i}_{side}" for side in ("R", "L") for i in range(1, 8))
_WAIST_EXACT_NAMES = frozenset(
    {"JGJ_Joint", "QGJ_Joint", "YGJ_Joint", "QG_Joint", "leg_1", "leg_2", "zhi"}
)
_WAIST_AXIS_TOKENS = frozenset(
    {"waist", "torso", "spine", "trunk", "jgj", "qgj", "ygj", "qg", "leg", "zhi"}
)
_X1L_WAIST_NAMES = ("JGJ_Joint", "QGJ_Joint", "YGJ_Joint", "QG_Joint")
_X1L_WAIST_DEFAULT_SPIKE = np.array([-0.45, 0.90, -0.45, 0.0], dtype=np.float64)

BOOKKEEPING_FEATURES = frozenset(
    {"index", "frame_index", "episode_index", "task_index", "timestamp"}
)
HAND_ACTION_FEATURES = frozenset({"action.hand.left", "action.hand.right"})

_GRIPPER_AXIS_CANDIDATES: dict[str, tuple[tuple[str, str, str], ...]] = {
    "left": (
        ("L_ban", "L_ban", "copy"),
        ("gripper_bin", "left_grip", "binary"),
        ("gripper", "left_grip", "binary"),
        ("left_gripper", "left_grip", "binary"),
        ("left_grip", "left_grip", "binary"),
        ("L_thumb_mcp_joint", "left_grip", "abs_threshold"),
    ),
    "right": (
        ("R_ban", "R_ban", "copy"),
        ("gripper_bin", "right_grip", "binary"),
        ("gripper", "right_grip", "binary"),
        ("right_gripper", "right_grip", "binary"),
        ("right_grip", "right_grip", "binary"),
        ("R_thumb_mcp_joint", "right_grip", "abs_threshold"),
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


def _tokenize_axis_name(name: str) -> list[str]:
    normalized = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name)
    return [tok.lower() for tok in re.split(r"[_\-./]+", normalized) if tok]


def is_waist_joint_name(name: str) -> bool:
    """Return True if a joint name corresponds to a waist/torso/leg axis."""
    if name in _WAIST_EXACT_NAMES:
        return True
    return any(tok in _WAIST_AXIS_TOKENS for tok in _tokenize_axis_name(name))


@dataclass(frozen=True)
class BodyJointPlan:
    indices: tuple[int, ...]
    names: tuple[str, ...]
    units: tuple[str, ...]
    waist_output_indices: tuple[int, ...]
    waist_names: tuple[str, ...]
    is_identity: bool


def plan_body_joint_selection(
    spec: Mapping[str, Any] | None,
    *,
    include_waist: bool,
) -> BodyJointPlan | None:
    """Plan canonical body joint ordering and optional waist exclusion."""
    if not isinstance(spec, Mapping):
        return None
    raw_names = spec.get("names")
    if not isinstance(raw_names, (list, tuple)) or not raw_names:
        return None
    names = [str(n) for n in raw_names]
    raw_units = spec.get("units")
    units_list = [str(u) for u in raw_units] if isinstance(raw_units, (list, tuple)) else []

    if all(n in names for n in CANONICAL_X1_ARM_JOINTS):
        arm_indices = [names.index(n) for n in CANONICAL_X1_ARM_JOINTS]
        arm_set = set(arm_indices)
        other_non_waist = [
            i for i, n in enumerate(names) if i not in arm_set and not is_waist_joint_name(n)
        ]
        waist_indices = [
            i for i, n in enumerate(names) if i not in arm_set and is_waist_joint_name(n)
        ]
        if include_waist:
            selected = arm_indices + other_non_waist + waist_indices
            waist_start = len(arm_indices) + len(other_non_waist)
            waist_out = tuple(range(waist_start, len(selected)))
        else:
            selected = arm_indices + other_non_waist
            waist_out = ()
    else:
        waist_indices = [i for i, n in enumerate(names) if is_waist_joint_name(n)]
        if include_waist:
            selected = list(range(len(names)))
            waist_out = tuple(waist_indices)
        else:
            waist_set = set(waist_indices)
            selected = [i for i in range(len(names)) if i not in waist_set]
            if not selected:
                return None
            waist_out = ()

    out_names = tuple(names[i] for i in selected)
    out_units = tuple(units_list[i] for i in selected if i < len(units_list)) if len(units_list) == len(names) else ()
    out_waist_names = tuple(out_names[i] for i in waist_out)
    is_identity = selected == list(range(len(names)))
    return BodyJointPlan(
        indices=tuple(selected),
        names=out_names,
        units=out_units,
        waist_output_indices=waist_out,
        waist_names=out_waist_names,
        is_identity=is_identity,
    )


def apply_body_joint_selection_to_info(
    features: dict[str, dict[str, Any]],
    feature_key: str,
    plan: BodyJointPlan | None,
) -> None:
    """Mutate meta/info.json features[feature_key] in-place according to a BodyJointPlan."""
    if plan is None or feature_key not in features:
        return
    spec = features[feature_key]
    spec["shape"] = [len(plan.indices)]
    spec["names"] = list(plan.names)
    if plan.units and isinstance(spec.get("units"), list):
        spec["units"] = list(plan.units)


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


def extract_body_joint_2d(
    raw_table: pa.Table,
    feature_key: str,
    plan: BodyJointPlan | None,
    np_dtype: np.dtype,
) -> np.ndarray:
    """Extract a 2D array for a body joint feature, applying selection/reordering if planned."""
    arr = _column_to_2d(raw_table[feature_key], np_dtype)
    if plan is not None and not plan.is_identity:
        arr = arr[:, list(plan.indices)]
    return arr


def sanitize_waist_action_values(
    action_2d: np.ndarray,
    state_2d: np.ndarray | None,
    action_plan: BodyJointPlan | None,
    state_plan: BodyJointPlan | None,
    *,
    state_waist_stationary: bool = False,
) -> np.ndarray:
    """Sanitize default/phantom waist command spikes when exporting with include_waist=True."""
    if (
        action_plan is None
        or state_plan is None
        or state_2d is None
        or not action_plan.waist_output_indices
        or action_plan.waist_names != state_plan.waist_names
        or len(action_2d) == 0
    ):
        return action_2d

    out = action_2d.copy()
    ac_idx = list(action_plan.waist_output_indices)
    st_idx = list(state_plan.waist_output_indices)
    w_ac = out[:, ac_idx].astype(np.float64, copy=True)
    w_st = state_2d[:, st_idx].astype(np.float64, copy=False)

    # 1. Replace any non-finite waist action entry with finite measured waist state.
    bad = ~np.isfinite(w_ac) & np.isfinite(w_st)
    if np.any(bad):
        w_ac[bad] = w_st[bad]

    finite_st_rows = np.all(np.isfinite(w_st), axis=1)
    # 2. Remove X1L default spike [-0.45, 0.90, -0.45, 0.0] when diverging from measured state.
    if action_plan.waist_names == _X1L_WAIST_NAMES:
        spike_mask = (
            np.all(np.abs(w_ac - _X1L_WAIST_DEFAULT_SPIKE) < 1e-3, axis=1)
            & (np.max(np.abs(w_ac - w_st), axis=1) > 0.05)
            & finite_st_rows
        )
        if np.any(spike_mask):
            w_ac[spike_mask] = w_st[spike_mask]

    # 3. Remove phantom command spikes when measured waist is stationary throughout the episode.
    if state_waist_stationary:
        stat_mask = (np.max(np.abs(w_ac - w_st), axis=1) > 0.05) & finite_st_rows
        if np.any(stat_mask):
            w_ac[stat_mask] = w_st[stat_mask]

    out[:, ac_idx] = w_ac.astype(out.dtype, copy=False)
    return out


def array_2d_to_fixed_size_list(
    arr: np.ndarray,
    target_type: pa.DataType,
    *,
    feature_name: str,
) -> pa.Array:
    """Convert a finite 2D numpy array to a PyArrow FixedSizeListArray."""
    if not pa.types.is_fixed_size_list(target_type):
        raise ValueError(f"{feature_name} target type must be FixedSizeList, got {target_type}")
    if arr.shape[1] != target_type.list_size:
        raise ValueError(
            f"{feature_name} width {arr.shape[1]} != schema width {target_type.list_size}"
        )
    if not np.isfinite(arr).all():
        raise ValueError(f"LEROBOT_NON_FINITE_VALUES: {feature_name}")
    value_type = target_type.value_type
    np_dtype = np.dtype(np.float32 if pa.types.is_float32(value_type) else np.float64)
    flat = pa.array(np.ascontiguousarray(arr, dtype=np_dtype).reshape(-1), type=value_type)
    return pa.FixedSizeListArray.from_arrays(flat, arr.shape[1])


@dataclass(frozen=True)
class GripperMergeAxis:
    side: str
    source_feature: str
    source_index: int
    out_name: str
    out_unit: str
    mode: str = "copy"
    threshold: float = 0.45
    fallback_thumb_index: int | None = None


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
        names = [str(n) for n in (spec.get("names") or ())]
        units = list(spec.get("units") or ())

        thumb_name = "L_thumb_mcp_joint" if side == "left" else "R_thumb_mcp_joint"
        fallback_thumb_idx = names.index(thumb_name) if thumb_name in names else None

        src_idx: int | None = None
        out_name = default_name
        mode = "copy"
        if dim == 1:
            src_idx = 0
            if len(names) == 1 and names[0] in {"L_ban", "R_ban"}:
                out_name = names[0]
                mode = "copy"
            elif out_name in {"left_grip", "right_grip"}:
                mode = "binary"
        else:
            for candidate_src, mapped_name, candidate_mode in _GRIPPER_AXIS_CANDIDATES[side]:
                if candidate_src in names:
                    src_idx = names.index(candidate_src)
                    out_name = mapped_name
                    mode = candidate_mode
                    break

        if src_idx is None:
            continue
        if out_name in existing_names:
            consumed.add(feature_key)
            continue
        out_unit = (
            "binary"
            if mode in {"binary", "abs_threshold"}
            else (str(units[src_idx]) if src_idx < len(units) else "command")
        )
        axes.append(
            GripperMergeAxis(
                side=side,
                source_feature=feature_key,
                source_index=src_idx,
                out_name=out_name,
                out_unit=out_unit,
                mode=mode,
                threshold=0.45,
                fallback_thumb_index=fallback_thumb_idx,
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


def merge_gripper_action_array(
    raw_table: pa.Table,
    plan: GripperMergePlan,
    target_type: pa.DataType,
    *,
    base_action_2d: np.ndarray | None = None,
) -> pa.Array:
    """Concatenate base action column with planned (strictly binary when applicable) gripper axes."""
    if not pa.types.is_fixed_size_list(target_type):
        raise ValueError(f"merged action target type must be FixedSizeList, got {target_type}")
    value_type = target_type.value_type
    np_dtype = np.dtype(np.float32 if pa.types.is_float32(value_type) else np.float64)
    base = (
        base_action_2d.astype(np_dtype, copy=False)
        if base_action_2d is not None
        else _column_to_2d(raw_table["action"], np_dtype)
    )
    extras: list[np.ndarray] = []
    for axis in plan.axes:
        hand_2d = _column_to_2d(raw_table[axis.source_feature], np.dtype(np.float64))
        col = hand_2d[:, axis.source_index].copy()
        if axis.mode == "binary":
            bad = ~np.isfinite(col)
            if np.any(bad) and axis.fallback_thumb_index is not None:
                thumb = hand_2d[:, axis.fallback_thumb_index]
                fillable = bad & np.isfinite(thumb)
                col[fillable] = np.where(np.abs(thumb[fillable]) > axis.threshold, 1.0, 0.0)
            if not np.isfinite(col).all():
                raise ValueError(f"LEROBOT_GRIPPER_NON_FINITE: {axis.out_name}")
            col = np.where(col > 0.5, 1.0, 0.0)
        elif axis.mode == "abs_threshold":
            if not np.isfinite(col).all():
                raise ValueError(f"LEROBOT_GRIPPER_NON_FINITE: {axis.out_name}")
            col = np.where(np.abs(col) > axis.threshold, 1.0, 0.0)
        else:
            if not np.isfinite(col).all():
                raise ValueError(f"LEROBOT_GRIPPER_NON_FINITE: {axis.out_name}")
        extras.append(col.astype(np_dtype, copy=False).reshape(-1, 1))
    merged = np.concatenate([base, *extras], axis=1)
    return array_2d_to_fixed_size_list(merged, target_type, feature_name="action")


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
    """Strict PyAV check that video frame count, duration and last timestamp stay aligned."""
    import av

    if expected_frames <= 0:
        raise ValueError("LEROBOT_VIDEO_FRAME_COUNT_MISMATCH")
    fps_f = float(fps)
    with av.open(str(video_path)) as container:
        if not container.streams.video:
            raise ValueError("LEROBOT_VIDEO_STREAM_MISSING")
        stream = container.streams.video[0]
        nb_frames = int(stream.frames or 0)
        avg_fps = float(stream.average_rate) if stream.average_rate else fps_f
        duration_sec = (
            float(stream.duration * stream.time_base)
            if stream.duration is not None and stream.time_base is not None
            else None
        )
        if nb_frames <= 0:
            nb_frames = sum(1 for pkt in container.demux(stream) if pkt.dts is not None)
    if nb_frames != expected_frames:
        raise ValueError(
            f"LEROBOT_VIDEO_FRAME_COUNT_MISMATCH: video={nb_frames} parquet={expected_frames}"
        )
    if duration_sec is not None:
        expected_duration = expected_frames / fps_f
        if abs(duration_sec - expected_duration) > (1.0 / fps_f) + 1e-3:
            raise ValueError(
                f"LEROBOT_VIDEO_DURATION_MISMATCH: video={duration_sec:.6f}s expected={expected_duration:.6f}s"
            )
    max_ts = float(np.float32((expected_frames - 1) / fps_f))
    max_index = round(max_ts * avg_fps)
    if not (0 <= max_index < nb_frames):
        raise ValueError(
            f"LEROBOT_VIDEO_TIMESTAMP_OUT_OF_RANGE: max_index={max_index} frames={nb_frames} avg_fps={avg_fps}"
        )