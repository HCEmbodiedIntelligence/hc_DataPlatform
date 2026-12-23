"""Frame-level static head/tail trimming detection (L2) and annotation draft batch service."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal
from uuid import uuid4

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from pydantic import BaseModel, ConfigDict, Field

from hc_data_platform.annotation.models import (
    AnnotationOperation,
    AnnotationStatus,
    AnnotationTask,
    OperationKind,
    ReviewDecision,
)
from hc_data_platform.data_formats.lerobot_layout import DATA_PATH
from hc_data_platform.episode_store.holobrain.schema import _classify_dual_arm_axes

CANONICAL_DUAL_ARM_JOINTS: tuple[str, ...] = tuple(
    f"Joint{i}_{side}" for side in ("R", "L") for i in range(1, 8)
)
_CANONICAL_DUAL_ARM_SET: frozenset[str] = frozenset(CANONICAL_DUAL_ARM_JOINTS)

DetectionStatus = Literal["WILL_TRIM", "NO_TRIM_NEEDED", "NO_MOTION", "TOO_SHORT"]
EpisodeTrimStatus = Literal[
    "WILL_TRIM",
    "TRIMMED",
    "NO_TRIM_NEEDED",
    "ALREADY_MATCHED",
    "NO_MOTION",
    "TOO_SHORT",
    "SKIPPED_SUBMITTED",
    "SKIPPED_APPROVED",
    "FAILED",
]


@dataclass(frozen=True)
class FrameTrimDetection:
    total_frames: int
    arm_joint_count: int
    t_move: int | None
    t_stop: int | None
    keep_start: int
    keep_end: int
    head_trimmed: int
    tail_trimmed: int
    kept_frames: int
    exclusions: tuple[tuple[int, int], ...]
    status: DetectionStatus
    mid_stall: bool = False
    mid_stall_span: tuple[int, int] | None = None


class FrameTrimRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dataset_ids: tuple[str, ...] = Field(min_length=1, max_length=200)
    data_version_ids: tuple[str, ...] | None = Field(default=None, min_length=1, max_length=5000)
    threshold_rad: float = Field(default=0.02, gt=0.0, le=1.0)
    head_buffer_frames: int = Field(default=5, ge=0, le=300)
    tail_buffer_frames: int = Field(default=10, ge=0, le=300)
    reopen_approved: bool = True
    velocity_threshold_rad_s: float = Field(default=0.08, gt=0.0, le=10.0)
    tracking_max_err_rad: float = Field(default=0.25, gt=0.0, le=5.0)
    mid_stall_seconds: float = Field(default=3.0, gt=0.0, le=60.0)
    auto_approve: bool = False


class FrameTrimEpisodeItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    dataset_id: str
    episode_id: str
    data_version_id: str
    source_file_name: str | None = None
    task_id: str | None = None
    annotation_status: str | None = None
    fps: float | None = None
    total_frames: int
    arm_joint_count: int
    t_move: int | None = None
    t_stop: int | None = None
    keep_start: int
    keep_end: int
    head_trimmed: int
    tail_trimmed: int
    kept_frames: int
    existing_excluded_frames: int = 0
    mid_stall: bool = False
    mid_stall_span: tuple[int, int] | None = None
    status: EpisodeTrimStatus
    message: str | None = None


class FrameTrimBatchResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    threshold_rad: float
    head_buffer_frames: int
    tail_buffer_frames: int
    total_episodes: int
    affected_episodes: int
    approved_episodes: int = 0
    skipped_episodes: int
    failed_episodes: int
    total_frames_before: int
    total_frames_after: int
    total_head_trimmed: int
    total_tail_trimmed: int
    items: tuple[FrameTrimEpisodeItem, ...]


def select_dual_arm_joint_indices(
    joint_names: Sequence[str] | None, width: int
) -> tuple[int, ...]:
    """Select the 14 dual-arm joint indices, excluding legs, waist, grippers, and fingers."""
    if width <= 0:
        return ()
    if joint_names and len(joint_names) == width:
        canonical = tuple(
            i for i, name in enumerate(joint_names) if name in _CANONICAL_DUAL_ARM_SET
        )
        if canonical:
            return canonical
        try:
            right_arm, left_arm, _, _, _ = _classify_dual_arm_axes(list(joint_names))
            classified_set = set(right_arm) | set(left_arm)
            classified = tuple(
                i for i, name in enumerate(joint_names) if name in classified_set
            )
            if classified:
                return classified
        except ValueError:
            pass
    return tuple(range(min(14, width)))


def _max_abs_diff_to_reference(arm: np.ndarray, reference: np.ndarray) -> np.ndarray:
    ref_finite = np.isfinite(reference)
    valid_mask = np.isfinite(arm) & ref_finite[None, :]
    diffs = np.where(valid_mask, np.abs(arm - reference[None, :]), 0.0)
    return diffs.max(axis=1)


def _frame_step_max_diff(values: np.ndarray) -> np.ndarray:
    """Return length-N array where index t is max_j |values[t, j] - values[t-1, j]|."""
    n = values.shape[0]
    out = np.zeros(n, dtype=np.float64)
    if n <= 1 or values.shape[1] == 0:
        return out
    valid = np.isfinite(values[1:]) & np.isfinite(values[:-1])
    diffs = np.where(valid, np.abs(values[1:] - values[:-1]), 0.0)
    out[1:] = diffs.max(axis=1)
    return out


def _longest_inactive_run(active: np.ndarray, start: int, end: int) -> tuple[int, int] | None:
    best_len = 0
    best_span: tuple[int, int] | None = None
    run_start: int | None = None
    for idx in range(start, end):
        if not active[idx]:
            if run_start is None:
                run_start = idx
        elif run_start is not None:
            length = idx - run_start
            if length > best_len:
                best_len = length
                best_span = (run_start, idx)
            run_start = None
    if run_start is not None:
        length = end - run_start
        if length > best_len:
            best_span = (run_start, end)
    return best_span


def _resolve_active_indices(
    joint_names: Sequence[str] | None,
    width: int,
    static_joint_indices: Sequence[int] | None,
) -> tuple[int, ...]:
    arm_indices = select_dual_arm_joint_indices(joint_names, width)
    if not static_joint_indices:
        return arm_indices
    static_set = {int(i) for i in static_joint_indices if 0 <= int(i) < width}
    filtered = tuple(i for i in arm_indices if i not in static_set)
    if filtered:
        return filtered
    non_static = tuple(i for i in range(width) if i not in static_set)
    return non_static if non_static else arm_indices


def detect_static_trim_bounds(
    states: np.ndarray,
    *,
    joint_names: Sequence[str] | None = None,
    threshold_rad: float = 0.02,
    head_buffer_frames: int = 5,
    tail_buffer_frames: int = 10,
    actions: np.ndarray | None = None,
    grippers: np.ndarray | None = None,
    fps: float = 30.0,
    static_joint_indices: Sequence[int] | None = None,
    velocity_threshold_rad_s: float = 0.08,
    tracking_max_err_rad: float = 0.25,
    mid_stall_seconds: float = 3.0,
) -> FrameTrimDetection:
    """Detect head/tail static segments using universal non-static joint & gripper motion mask."""
    if threshold_rad <= 0:
        raise ValueError("threshold_rad must be positive")
    if head_buffer_frames < 0 or tail_buffer_frames < 0:
        raise ValueError("buffer frame counts must be non-negative")
    effective_fps = float(fps) if fps and fps > 0 else 30.0

    arr = np.asarray(states, dtype=np.float64)
    if arr.ndim != 2 or arr.shape[0] <= 1 or arr.shape[1] == 0:
        n = int(arr.shape[0]) if arr.ndim >= 1 else 0
        return FrameTrimDetection(
            total_frames=n,
            arm_joint_count=0,
            t_move=None,
            t_stop=None,
            keep_start=0,
            keep_end=n,
            head_trimmed=0,
            tail_trimmed=0,
            kept_frames=n,
            exclusions=(),
            status="TOO_SHORT",
        )

    total_frames, width = int(arr.shape[0]), int(arr.shape[1])
    active_indices = _resolve_active_indices(joint_names, width, static_joint_indices)
    arm = arr[:, active_indices]
    finite_rows = np.flatnonzero(np.isfinite(arm).any(axis=1))
    if finite_rows.size <= 1:
        return FrameTrimDetection(
            total_frames=total_frames,
            arm_joint_count=len(active_indices),
            t_move=None,
            t_stop=None,
            keep_start=0,
            keep_end=total_frames,
            head_trimmed=0,
            tail_trimmed=0,
            kept_frames=total_frames,
            exclusions=(),
            status="TOO_SHORT",
        )

    q0 = arm[int(finite_rows[0])]
    head_delta = _max_abs_diff_to_reference(arm, q0)
    obs_speed = _frame_step_max_diff(arm) * effective_fps

    # 5-frame rolling max speed catches gentle ramp-ups without firing on single-frame jitter.
    rolling_speed = np.zeros(total_frames, dtype=np.float64)
    win = min(5, total_frames)
    for t in range(total_frames):
        lo = max(0, t - win + 1)
        rolling_speed[t] = obs_speed[lo : t + 1].max()

    motion_head_mask = (head_delta > threshold_rad) | (rolling_speed > velocity_threshold_rad_s)

    # Apply tracking-error guard when actions are provided to avoid startup teleop spikes.
    tracking_ok = np.ones(total_frames, dtype=bool)
    if actions is not None:
        act_arr = np.asarray(actions, dtype=np.float64)
        if act_arr.ndim == 2 and act_arr.shape[0] == total_frames and act_arr.shape[1] >= max(active_indices) + 1:
            act_arm = act_arr[:, active_indices]
            valid_pair = np.isfinite(act_arm) & np.isfinite(arm)
            err = np.where(valid_pair, np.abs(act_arm - arm), 0.0).max(axis=1)
            tracking_ok = err < tracking_max_err_rad

    guarded_head_mask = motion_head_mask & tracking_ok
    moving_head = np.flatnonzero(guarded_head_mask)
    if moving_head.size == 0:
        moving_head = np.flatnonzero(motion_head_mask)
    if moving_head.size == 0:
        return FrameTrimDetection(
            total_frames=total_frames,
            arm_joint_count=len(active_indices),
            t_move=None,
            t_stop=None,
            keep_start=0,
            keep_end=total_frames,
            head_trimmed=0,
            tail_trimmed=0,
            kept_frames=total_frames,
            exclusions=(),
            status="NO_MOTION",
        )

    t_move = int(moving_head[0])
    bad_before = np.flatnonzero(~tracking_ok[:t_move])
    min_safe_start = int(bad_before[-1]) + 1 if bad_before.size > 0 else 0
    keep_start = max(0, t_move - head_buffer_frames, min_safe_start)

    gripper_changed = np.zeros(total_frames, dtype=bool)
    if grippers is not None:
        grip_arr = np.asarray(grippers, dtype=np.float64)
        if grip_arr.ndim == 1:
            grip_arr = grip_arr.reshape(-1, 1)
        if grip_arr.ndim == 2 and grip_arr.shape[0] == total_frames and grip_arr.shape[1] > 0:
            gripper_changed = _frame_step_max_diff(grip_arr) > 1e-3

    q_end = arm[int(finite_rows[-1])]
    tail_delta = _max_abs_diff_to_reference(arm, q_end)
    motion_tail_mask = (
        (tail_delta > threshold_rad)
        | (obs_speed > velocity_threshold_rad_s)
        | gripper_changed
    )
    moving_tail = np.flatnonzero(motion_tail_mask)
    t_stop = int(moving_tail[-1]) if moving_tail.size > 0 else total_frames - 1
    keep_end = min(total_frames, t_stop + 1 + tail_buffer_frames)

    if keep_end <= keep_start:
        return FrameTrimDetection(
            total_frames=total_frames,
            arm_joint_count=len(active_indices),
            t_move=t_move,
            t_stop=t_stop,
            keep_start=0,
            keep_end=total_frames,
            head_trimmed=0,
            tail_trimmed=0,
            kept_frames=total_frames,
            exclusions=(),
            status="NO_MOTION",
        )

    active_mask = (obs_speed > velocity_threshold_rad_s) | gripper_changed
    mid_stall_span = _longest_inactive_run(active_mask, keep_start, keep_end)
    stall_frames_threshold = mid_stall_seconds * effective_fps
    has_mid_stall = (
        mid_stall_span is not None
        and (mid_stall_span[1] - mid_stall_span[0]) > stall_frames_threshold
    )
    if not has_mid_stall:
        mid_stall_span = None

    spans: list[tuple[int, int]] = []
    if keep_start > 0:
        spans.append((0, keep_start))
    if keep_end < total_frames:
        spans.append((keep_end, total_frames))
    exclusions = tuple(spans)
    head_trimmed = keep_start
    tail_trimmed = total_frames - keep_end
    return FrameTrimDetection(
        total_frames=total_frames,
        arm_joint_count=len(active_indices),
        t_move=t_move,
        t_stop=t_stop,
        keep_start=keep_start,
        keep_end=keep_end,
        head_trimmed=head_trimmed,
        tail_trimmed=tail_trimmed,
        kept_frames=keep_end - keep_start,
        exclusions=exclusions,
        status="WILL_TRIM" if exclusions else "NO_TRIM_NEEDED",
        mid_stall=has_mid_stall,
        mid_stall_span=mid_stall_span,
    )


def _column_to_2d_float64(column: pa.ChunkedArray) -> np.ndarray:
    if column.length == 0:
        return np.empty((0, 0), dtype=np.float64)
    col_type = column.type
    if pa.types.is_fixed_size_list(col_type):
        width = int(col_type.list_size)
        rows = column.to_pylist()
        data = np.full((len(rows), width), np.nan, dtype=np.float64)
        for i, row in enumerate(rows):
            if row is not None:
                data[i, : len(row)] = [
                    np.nan if v is None else float(v) for v in row[:width]
                ]
        return data
    if pa.types.is_list(col_type) or pa.types.is_large_list(col_type):
        rows = column.to_pylist()
        width = max((len(r) for r in rows if r is not None), default=0)
        data = np.full((len(rows), width), np.nan, dtype=np.float64)
        for i, row in enumerate(rows):
            if row is not None:
                data[i, : len(row)] = [
                    np.nan if v is None else float(v) for v in row
                ]
        return data
    values = [np.nan if v is None else float(v) for v in column.to_pylist()]
    return np.asarray(values, dtype=np.float64).reshape(-1, 1)


def _extract_gripper_array(
    table: pa.Table,
    features: dict[str, Any],
) -> np.ndarray | None:
    parts: list[np.ndarray] = []
    for key in ("action.hand.left", "action.hand.right"):
        if key in table.column_names:
            arr = _column_to_2d_float64(table[key])
            if arr.size > 0:
                parts.append(arr)
    if parts:
        return np.concatenate(parts, axis=1)
    # Fallback: check inline gripper columns inside action when merged.
    if "action" in table.column_names:
        meta = features.get("action") if isinstance(features.get("action"), dict) else {}
        names = meta.get("names")
        if isinstance(names, (list, tuple)):
            grip_idx = [
                i
                for i, name in enumerate(names)
                if any(
                    tok in str(name).lower()
                    for tok in ("grip", "l_ban", "r_ban", "hand")
                )
            ]
            if grip_idx:
                act = _column_to_2d_float64(table["action"])
                valid = [i for i in grip_idx if i < act.shape[1]]
                if valid:
                    return act[:, valid]
    return None


def detect_package_static_trim(
    package: Any,
    *,
    threshold_rad: float = 0.02,
    head_buffer_frames: int = 5,
    tail_buffer_frames: int = 10,
    static_joint_indices: Sequence[int] | None = None,
    velocity_threshold_rad_s: float = 0.08,
    tracking_max_err_rad: float = 0.25,
    mid_stall_seconds: float = 3.0,
) -> tuple[FrameTrimDetection, float | None]:
    """Read only joint/gripper columns from a committed package and run L2 trim detection."""
    info = package.document("meta/info.json")
    fps_raw = info.get("fps")
    fps = float(fps_raw) if isinstance(fps_raw, (int, float)) and fps_raw > 0 else None
    features = info.get("features") if isinstance(info.get("features"), dict) else {}

    with package.file(DATA_PATH) as path:
        parquet = pq.ParquetFile(path)
        schema_names = set(parquet.schema_arrow.names)
        if "observation.state" in schema_names:
            column_name = "observation.state"
        elif "action" in schema_names:
            column_name = "action"
        else:
            raise ValueError("PACKAGE_MISSING_JOINT_STATE")
        read_cols = [column_name]
        for extra in ("action", "action.hand.left", "action.hand.right"):
            if extra in schema_names and extra not in read_cols:
                read_cols.append(extra)
        table = parquet.read(columns=read_cols)

    feature_meta = features.get(column_name) if isinstance(features.get(column_name), dict) else {}
    raw_names = feature_meta.get("names")
    joint_names = (
        tuple(str(n) for n in raw_names)
        if isinstance(raw_names, (list, tuple)) and raw_names
        else None
    )
    states = _column_to_2d_float64(table[column_name])
    actions = (
        _column_to_2d_float64(table["action"])
        if column_name != "action" and "action" in table.column_names
        else None
    )
    grippers = _extract_gripper_array(table, features)
    detection = detect_static_trim_bounds(
        states,
        joint_names=joint_names,
        threshold_rad=threshold_rad,
        head_buffer_frames=head_buffer_frames,
        tail_buffer_frames=tail_buffer_frames,
        actions=actions,
        grippers=grippers,
        fps=fps or 30.0,
        static_joint_indices=static_joint_indices,
        velocity_threshold_rad_s=velocity_threshold_rad_s,
        tracking_max_err_rad=tracking_max_err_rad,
        mid_stall_seconds=mid_stall_seconds,
    )
    return detection, fps


def build_trim_operations(
    current_exclusions: Sequence[tuple[int, int]],
    target_exclusions: Sequence[tuple[int, int]],
    *,
    run_id: str,
) -> tuple[AnnotationOperation, ...]:
    """Build append-only RESTORE/EXCLUDE operations transforming current exclusions to target."""
    current = tuple(sorted((int(s), int(e)) for s, e in current_exclusions if s < e))
    target = tuple(sorted((int(s), int(e)) for s, e in target_exclusions if s < e))
    if current == target:
        return ()

    operations: list[AnnotationOperation] = []
    for idx, (start, end) in enumerate(current):
        operations.append(
            AnnotationOperation(
                operation_id=f"trim-{run_id}-restore-{idx}",
                kind=OperationKind.RESTORE,
                start_step=start,
                end_step=end,
                reason="帧级裁剪：重置旧排除区间",
            )
        )
    for idx, (start, end) in enumerate(target):
        operations.append(
            AnnotationOperation(
                operation_id=f"trim-{run_id}-exclude-{idx}",
                kind=OperationKind.EXCLUDE,
                start_step=start,
                end_step=end,
                reason="帧级裁剪：裁掉开头/结尾静止段",
            )
        )
    return tuple(operations)


def _lookup_existing_tasks(
    packages: Any,
    annotation_service: Any,
    *,
    organization_id: str,
    project_id: str,
    region_code: str,
    dataset_id: str,
    refs: Sequence[Any],
) -> dict[str, AnnotationTask]:
    if not refs:
        return {}
    version_ids = [ref.data_version_id for ref in refs]
    repo = getattr(packages, "repository", None)
    tx = getattr(repo, "transaction", None)
    found: dict[str, AnnotationTask] = {}
    if callable(tx):
        cm = tx()
        if hasattr(cm, "__enter__") and hasattr(cm, "__exit__"):
            with cm as cursor:
                cursor.execute(
                    """
                    SELECT task_id, data_ref->>'data_version_id'
                    FROM annotation.annotation_tasks
                    WHERE organization_id = %s AND project_id = %s AND region_code = %s
                      AND dataset_id = %s AND task_kind = 'TAGGING'
                      AND data_ref->>'data_version_id' = ANY(%s)
                    ORDER BY updated_at DESC, task_id
                    """,
                    (organization_id, project_id, region_code, dataset_id, version_ids),
                )
                rows = cursor.fetchall()
            if isinstance(rows, (list, tuple)):
                for row in rows:
                    task_id, version_id = str(row[0]), str(row[1])
                    if version_id in found:
                        continue
                    try:
                        found[version_id] = annotation_service._required_task(task_id)
                    except Exception:
                        continue
            return found

    for ref in refs:
        fallback_task_id = f"trim_{ref.data_version_id[:24]}"
        try:
            found[ref.data_version_id] = annotation_service._required_task(fallback_task_id)
            continue
        except Exception:
            pass
        task_repo = getattr(annotation_service, "_repository", None)
        aggregates = getattr(task_repo, "_aggregates", None)
        if isinstance(aggregates, dict):
            candidates = [
                agg.task
                for agg in aggregates.values()
                if agg.task.project_id == project_id
                and agg.task.dataset_id == dataset_id
                and agg.task.data_ref == ref
            ]
            if candidates:
                candidates.sort(key=lambda t: (t.updated_at, t.task_id), reverse=True)
                found[ref.data_version_id] = candidates[0]
    return found


def _resolve_source_file_names(packages: Any, version_ids: Sequence[str]) -> dict[str, str]:
    if not version_ids:
        return {}
    deliveries = getattr(packages, "deliveries", None)
    delivery_repo = getattr(deliveries, "repository", None)
    fn = getattr(delivery_repo, "source_file_names", None)
    if callable(fn):
        try:
            result = fn(list(version_ids))
            if isinstance(result, dict):
                return result
        except Exception:
            return {}
    return {}


def _run_dataset_frame_trim(
    *,
    packages: Any,
    annotation_service: Any,
    auth: Any,
    organization_id: str,
    project_id: str,
    region_code: str,
    request: FrameTrimRequest,
    apply_changes: bool,
    only_version_ids: set[str] | None = None,
) -> FrameTrimBatchResponse:
    effective_version_ids = (
        only_version_ids
        if only_version_ids is not None
        else (set(request.data_version_ids) if request.data_version_ids is not None else None)
    )
    items: list[FrameTrimEpisodeItem] = []
    seen_datasets: set[str] = set()
    affected = 0
    approved = 0
    skipped = 0
    failed = 0
    total_frames_before = 0
    total_frames_after = 0
    total_head_trimmed = 0
    total_tail_trimmed = 0

    for dataset_id in request.dataset_ids:
        if dataset_id in seen_datasets:
            continue
        seen_datasets.add(dataset_id)
        snapshot = packages.collections.current(dataset_id, project_id=project_id)
        if snapshot is None:
            continue
        refs = [
            ref
            for ref in snapshot.episodes
            if ref.storage_format == "lerobot_v3"
            and (effective_version_ids is None or ref.data_version_id in effective_version_ids)
        ]
        if not refs:
            continue
        file_names = _resolve_source_file_names(
            packages, [ref.data_version_id for ref in refs]
        )
        tasks_by_version = _lookup_existing_tasks(
            packages,
            annotation_service,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            dataset_id=dataset_id,
            refs=refs,
        )

        for ref in refs:
            existing_task = tasks_by_version.get(ref.data_version_id)
            source_name = file_names.get(ref.data_version_id)
            try:
                package = packages.files.open(ref.identity, ref.data_version_id)
                detection, fps = detect_package_static_trim(
                    package,
                    threshold_rad=request.threshold_rad,
                    head_buffer_frames=request.head_buffer_frames,
                    tail_buffer_frames=request.tail_buffer_frames,
                    velocity_threshold_rad_s=request.velocity_threshold_rad_s,
                    tracking_max_err_rad=request.tracking_max_err_rad,
                    mid_stall_seconds=request.mid_stall_seconds,
                )
                current_exclusions: tuple[tuple[int, int], ...] = ()
                if existing_task is not None:
                    current_ranges = annotation_service.effective_exclusions(
                        existing_task.task_id, actor=auth
                    )
                    current_exclusions = tuple(
                        (r.start_step, r.end_step) for r in current_ranges
                    )
                existing_excluded_frames = sum(e - s for s, e in current_exclusions)

                total_frames_before += detection.total_frames
                total_frames_after += detection.kept_frames
                total_head_trimmed += detection.head_trimmed
                total_tail_trimmed += detection.tail_trimmed

                if not apply_changes:
                    item_status: EpisodeTrimStatus = detection.status
                    message: str | None = None
                    if detection.status == "WILL_TRIM":
                        affected += 1
                    elif detection.status == "NO_TRIM_NEEDED" and current_exclusions:
                        affected += 1
                        message = f"当前已有 {existing_excluded_frames} 帧排除区间，应用时将按新参数重置"
                    elif detection.status in {"NO_MOTION", "TOO_SHORT"}:
                        skipped += 1
                        message = (
                            "整段无明显双臂运动，未生成裁剪区间"
                            if detection.status == "NO_MOTION"
                            else "帧数过少，跳过裁剪"
                        )
                    if detection.mid_stall:
                        stall_note = "检测到中段长时间卡死（>3s），建议交由 L3 模型复核"
                        message = f"{message}；{stall_note}" if message else stall_note
                    items.append(
                        FrameTrimEpisodeItem(
                            dataset_id=dataset_id,
                            episode_id=ref.identity.episode_id,
                            data_version_id=ref.data_version_id,
                            source_file_name=source_name,
                            task_id=existing_task.task_id if existing_task else None,
                            annotation_status=existing_task.status.value if existing_task else None,
                            fps=fps,
                            total_frames=detection.total_frames,
                            arm_joint_count=detection.arm_joint_count,
                            t_move=detection.t_move,
                            t_stop=detection.t_stop,
                            keep_start=detection.keep_start,
                            keep_end=detection.keep_end,
                            head_trimmed=detection.head_trimmed,
                            tail_trimmed=detection.tail_trimmed,
                            kept_frames=detection.kept_frames,
                            existing_excluded_frames=existing_excluded_frames,
                            mid_stall=detection.mid_stall,
                            mid_stall_span=detection.mid_stall_span,
                            status=item_status,
                            message=message,
                        )
                    )
                    continue

                if detection.status in {"NO_MOTION", "TOO_SHORT"}:
                    skipped += 1
                    items.append(
                        FrameTrimEpisodeItem(
                            dataset_id=dataset_id,
                            episode_id=ref.identity.episode_id,
                            data_version_id=ref.data_version_id,
                            source_file_name=source_name,
                            task_id=existing_task.task_id if existing_task else None,
                            annotation_status=existing_task.status.value if existing_task else None,
                            fps=fps,
                            total_frames=detection.total_frames,
                            arm_joint_count=detection.arm_joint_count,
                            t_move=detection.t_move,
                            t_stop=detection.t_stop,
                            keep_start=detection.keep_start,
                            keep_end=detection.keep_end,
                            head_trimmed=detection.head_trimmed,
                            tail_trimmed=detection.tail_trimmed,
                            kept_frames=detection.kept_frames,
                            existing_excluded_frames=existing_excluded_frames,
                            mid_stall=detection.mid_stall,
                            mid_stall_span=detection.mid_stall_span,
                            status=detection.status,
                            message=(
                                "整段无明显双臂运动，未写入裁剪"
                                if detection.status == "NO_MOTION"
                                else "帧数过少，跳过裁剪"
                            ),
                        )
                    )
                    continue

                if existing_task is not None and existing_task.status is AnnotationStatus.SUBMITTED:
                    skipped += 1
                    items.append(
                        FrameTrimEpisodeItem(
                            dataset_id=dataset_id,
                            episode_id=ref.identity.episode_id,
                            data_version_id=ref.data_version_id,
                            source_file_name=source_name,
                            task_id=existing_task.task_id,
                            annotation_status=existing_task.status.value,
                            fps=fps,
                            total_frames=detection.total_frames,
                            arm_joint_count=detection.arm_joint_count,
                            t_move=detection.t_move,
                            t_stop=detection.t_stop,
                            keep_start=detection.keep_start,
                            keep_end=detection.keep_end,
                            head_trimmed=detection.head_trimmed,
                            tail_trimmed=detection.tail_trimmed,
                            kept_frames=detection.kept_frames,
                            existing_excluded_frames=existing_excluded_frames,
                            mid_stall=detection.mid_stall,
                            mid_stall_span=detection.mid_stall_span,
                            status="SKIPPED_SUBMITTED",
                            message="任务待审核中，请先完成当前审核",
                        )
                    )
                    continue

                if (
                    existing_task is not None
                    and existing_task.status is AnnotationStatus.APPROVED
                    and not request.reopen_approved
                ):
                    skipped += 1
                    items.append(
                        FrameTrimEpisodeItem(
                            dataset_id=dataset_id,
                            episode_id=ref.identity.episode_id,
                            data_version_id=ref.data_version_id,
                            source_file_name=source_name,
                            task_id=existing_task.task_id,
                            annotation_status=existing_task.status.value,
                            fps=fps,
                            total_frames=detection.total_frames,
                            arm_joint_count=detection.arm_joint_count,
                            t_move=detection.t_move,
                            t_stop=detection.t_stop,
                            keep_start=detection.keep_start,
                            keep_end=detection.keep_end,
                            head_trimmed=detection.head_trimmed,
                            tail_trimmed=detection.tail_trimmed,
                            kept_frames=detection.kept_frames,
                            existing_excluded_frames=existing_excluded_frames,
                            mid_stall=detection.mid_stall,
                            mid_stall_span=detection.mid_stall_span,
                            status="SKIPPED_APPROVED",
                            message="任务已审核通过，未启用重新打开",
                        )
                    )
                    continue

                ops = build_trim_operations(
                    current_exclusions,
                    detection.exclusions,
                    run_id=uuid4().hex[:12],
                )
                if not ops:
                    if (
                        request.auto_approve
                        and detection.exclusions
                        and existing_task is not None
                        and existing_task.status is AnnotationStatus.DRAFT
                    ):
                        t_sub = annotation_service.read_task(existing_task.task_id, auth)
                        annotation_service.submit_for_review(
                            t_sub.task_id,
                            auth,
                            expected_revision=t_sub.current_revision,
                            if_match=t_sub.etag,
                            idempotency_key=f"trim-auto-sub-{t_sub.task_id}-{t_sub.current_revision}",
                        )
                        t_rev = annotation_service.read_task(existing_task.task_id, auth)
                        annotation_service.review(
                            t_rev.task_id,
                            auth,
                            ReviewDecision.APPROVE,
                            revision=t_rev.submitted_revision,
                            if_match=t_rev.etag,
                            submission_id=t_rev.current_submission_id,
                            comment="L2 帧级裁剪自动审核通过",
                        )
                        approved_task = annotation_service.read_task(existing_task.task_id, auth)
                        approved += 1
                        items.append(
                            FrameTrimEpisodeItem(
                                dataset_id=dataset_id,
                                episode_id=ref.identity.episode_id,
                                data_version_id=ref.data_version_id,
                                source_file_name=source_name,
                                task_id=approved_task.task_id,
                                annotation_status=approved_task.status.value,
                                fps=fps,
                                total_frames=detection.total_frames,
                                arm_joint_count=detection.arm_joint_count,
                                t_move=detection.t_move,
                                t_stop=detection.t_stop,
                                keep_start=detection.keep_start,
                                keep_end=detection.keep_end,
                                head_trimmed=detection.head_trimmed,
                                tail_trimmed=detection.tail_trimmed,
                                kept_frames=detection.kept_frames,
                                existing_excluded_frames=existing_excluded_frames,
                                mid_stall=detection.mid_stall,
                                mid_stall_span=detection.mid_stall_span,
                                status="TRIMMED",
                                message="已自动审核通过，导出时将自动移除被裁剪的静止帧",
                            )
                        )
                        continue
                    status_label: EpisodeTrimStatus = (
                        "ALREADY_MATCHED" if detection.exclusions else "NO_TRIM_NEEDED"
                    )
                    items.append(
                        FrameTrimEpisodeItem(
                            dataset_id=dataset_id,
                            episode_id=ref.identity.episode_id,
                            data_version_id=ref.data_version_id,
                            source_file_name=source_name,
                            task_id=existing_task.task_id if existing_task else None,
                            annotation_status=existing_task.status.value if existing_task else None,
                            fps=fps,
                            total_frames=detection.total_frames,
                            arm_joint_count=detection.arm_joint_count,
                            t_move=detection.t_move,
                            t_stop=detection.t_stop,
                            keep_start=detection.keep_start,
                            keep_end=detection.keep_end,
                            head_trimmed=detection.head_trimmed,
                            tail_trimmed=detection.tail_trimmed,
                            kept_frames=detection.kept_frames,
                            existing_excluded_frames=existing_excluded_frames,
                            mid_stall=detection.mid_stall,
                            mid_stall_span=detection.mid_stall_span,
                            status=status_label,
                            message=(
                                "当前裁剪区间已一致，无需重复写入"
                                if detection.exclusions
                                else "首尾无多余静止段"
                            ),
                        )
                    )
                    continue

                task = existing_task
                if task is None:
                    task = annotation_service.create_task(
                        task_id=f"trim_{ref.data_version_id[:24]}",
                        project_id=project_id,
                        region_code=region_code,
                        dataset_id=dataset_id,
                        dataset_version=snapshot.version,
                        rollout_id=ref.identity.rollout_id,
                        base_lance_version=None,
                        data_ref=ref,
                        base_step_count=detection.total_frames,
                        tag_schema_id="default-flat",
                        tag_schema_version=1,
                    )
                if task.assignee_id is None and not (
                    hasattr(auth, "has_capability")
                    and auth.has_capability("annotation_task.assign", project_id, organization_id)
                ):
                    task = annotation_service.claim(task.task_id, auth)
                latest_revision = annotation_service.get_revision(
                    task.task_id, task.current_revision, auth
                )
                annotation_service.save_draft(
                    task.task_id,
                    auth,
                    ops,
                    tags=latest_revision.tags,
                    episode_outcome=latest_revision.episode_outcome,
                    expected_revision=task.current_revision,
                    if_match=task.etag,
                    client_mutation_id=f"frame-trim-{uuid4().hex}",
                )
                updated_task = annotation_service.read_task(task.task_id, auth)
                trim_message = "已写入标注草稿，请前往数据标注核对并提交审核"
                if request.auto_approve:
                    annotation_service.submit_for_review(
                        updated_task.task_id,
                        auth,
                        expected_revision=updated_task.current_revision,
                        if_match=updated_task.etag,
                        idempotency_key=f"trim-auto-sub-{updated_task.task_id}-{updated_task.current_revision}",
                    )
                    submitted_task = annotation_service.read_task(task.task_id, auth)
                    annotation_service.review(
                        submitted_task.task_id,
                        auth,
                        ReviewDecision.APPROVE,
                        revision=submitted_task.submitted_revision,
                        if_match=submitted_task.etag,
                        submission_id=submitted_task.current_submission_id,
                        comment="L2 帧级裁剪自动审核通过",
                    )
                    updated_task = annotation_service.read_task(task.task_id, auth)
                    approved += 1
                    trim_message = "已写入并自动审核通过，导出时将自动移除被裁剪的静止帧"
                affected += 1
                items.append(
                    FrameTrimEpisodeItem(
                        dataset_id=dataset_id,
                        episode_id=ref.identity.episode_id,
                        data_version_id=ref.data_version_id,
                        source_file_name=source_name,
                        task_id=updated_task.task_id,
                        annotation_status=updated_task.status.value,
                        fps=fps,
                        total_frames=detection.total_frames,
                        arm_joint_count=detection.arm_joint_count,
                        t_move=detection.t_move,
                        t_stop=detection.t_stop,
                        keep_start=detection.keep_start,
                        keep_end=detection.keep_end,
                        head_trimmed=detection.head_trimmed,
                        tail_trimmed=detection.tail_trimmed,
                        kept_frames=detection.kept_frames,
                        existing_excluded_frames=existing_excluded_frames,
                        mid_stall=detection.mid_stall,
                        mid_stall_span=detection.mid_stall_span,
                        status="TRIMMED",
                        message=trim_message,
                    )
                )
            except Exception as exc:
                failed += 1
                items.append(
                    FrameTrimEpisodeItem(
                        dataset_id=dataset_id,
                        episode_id=ref.identity.episode_id,
                        data_version_id=ref.data_version_id,
                        source_file_name=source_name,
                        task_id=existing_task.task_id if existing_task else None,
                        annotation_status=existing_task.status.value if existing_task else None,
                        fps=None,
                        total_frames=ref.frame_count,
                        arm_joint_count=0,
                        t_move=None,
                        t_stop=None,
                        keep_start=0,
                        keep_end=ref.frame_count,
                        head_trimmed=0,
                        tail_trimmed=0,
                        kept_frames=ref.frame_count,
                        existing_excluded_frames=0,
                        status="FAILED",
                        message=str(exc),
                    )
                )

    return FrameTrimBatchResponse(
        threshold_rad=request.threshold_rad,
        head_buffer_frames=request.head_buffer_frames,
        tail_buffer_frames=request.tail_buffer_frames,
        total_episodes=len(items),
        affected_episodes=affected,
        approved_episodes=approved,
        skipped_episodes=skipped,
        failed_episodes=failed,
        total_frames_before=total_frames_before,
        total_frames_after=total_frames_after,
        total_head_trimmed=total_head_trimmed,
        total_tail_trimmed=total_tail_trimmed,
        items=tuple(items),
    )


def preview_dataset_frame_trim(
    *,
    packages: Any,
    annotation_service: Any,
    auth: Any,
    organization_id: str,
    project_id: str,
    region_code: str,
    request: FrameTrimRequest,
) -> FrameTrimBatchResponse:
    return _run_dataset_frame_trim(
        packages=packages,
        annotation_service=annotation_service,
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        request=request,
        apply_changes=False,
    )


def apply_dataset_frame_trim(
    *,
    packages: Any,
    annotation_service: Any,
    auth: Any,
    organization_id: str,
    project_id: str,
    region_code: str,
    request: FrameTrimRequest,
    only_version_ids: set[str] | None = None,
) -> FrameTrimBatchResponse:
    return _run_dataset_frame_trim(
        packages=packages,
        annotation_service=annotation_service,
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        request=request,
        apply_changes=True,
        only_version_ids=only_version_ids,
    )
