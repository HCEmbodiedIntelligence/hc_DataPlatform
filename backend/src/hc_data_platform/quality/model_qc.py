"""Three-layer model quality inspection pipeline (L1 signal -> L2 trim -> L3 VLM) & batch report."""

from __future__ import annotations

import base64
import io
import json
import os
import re
import shutil
import tempfile
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

import av
import numpy as np
import pyarrow.parquet as pq
from PIL import Image, ImageDraw
from pydantic import BaseModel, ConfigDict, Field

from hc_data_platform.annotation.model_inference import completion
from hc_data_platform.continuous_recordings.frame_trimming import (
    _column_to_2d_float64,
    _extract_gripper_array,
    _frame_step_max_diff,
    detect_static_trim_bounds,
    select_dual_arm_joint_indices,
)
from hc_data_platform.data_formats.lerobot_layout import DATA_PATH, VIDEO_PATH

VisualAnomaly = Literal["none", "heavy_occlusion", "empty_scene", "severe_blur_glare"]
EpisodeQcTier = Literal["A-Standard", "A-Recovery", "Review", "Reject"]


class ModelQcConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dataset_ids: tuple[str, ...] = Field(min_length=1, max_length=200)
    data_version_ids: tuple[str, ...] | None = Field(default=None, min_length=1, max_length=5000)
    collection_task_id: str | None = Field(default=None, max_length=128)
    scheme_name: str | None = Field(default=None, max_length=128)
    model_name: str | None = Field(default=None, max_length=256)
    instructions: str = Field(default="", max_length=12000)
    enable_l1: bool = True
    enable_l2: bool = True
    enable_l3: bool = True
    task_prompt: str = Field(
        default="",
        min_length=0,
        max_length=2000,
    )
    # L1 deterministic signal thresholds
    max_frame_gap_factor: float = Field(default=2.5, gt=1.0, le=20.0)
    dead_frame_run: int = Field(default=10, ge=2, le=300)
    dead_frame_diff_threshold: float = Field(default=0.5, gt=0.0, le=50.0)
    min_brightness: float = Field(default=5.0, ge=0.0, le=100.0)
    max_brightness: float = Field(default=250.0, ge=150.0, le=255.0)
    joint_jump_rad: float = Field(default=0.3, gt=0.0, le=5.0)
    tracking_error_rad: float = Field(default=0.5, gt=0.0, le=5.0)
    tracking_error_seconds: float = Field(default=0.5, gt=0.0, le=10.0)
    start_pose_outlier_rad: float = Field(default=0.25, gt=0.0, le=5.0)
    static_joint_std_rad: float = Field(default=1e-3, gt=0.0, le=1.0)
    # L2 universal motion-mask trimming thresholds
    threshold_rad: float = Field(default=0.02, gt=0.0, le=1.0)
    velocity_threshold_rad_s: float = Field(default=0.08, gt=0.0, le=10.0)
    tracking_max_err_rad: float = Field(default=0.25, gt=0.0, le=5.0)
    head_buffer_frames: int = Field(default=5, ge=0, le=300)
    tail_buffer_frames: int = Field(default=10, ge=0, le=300)
    mid_stall_seconds: float = Field(default=3.0, gt=0.0, le=60.0)
    # L3 VLM & anti-false-reject thresholds
    sample_fps: float = Field(default=1.5, gt=0.2, le=5.0)
    min_sample_frames: int = Field(default=12, ge=2, le=24)
    max_sample_frames: int = Field(default=24, ge=4, le=48)
    review_confidence_low: float = Field(default=0.4, ge=0.0, le=1.0)
    review_confidence_high: float = Field(default=0.7, ge=0.0, le=1.0)
    progress_end_threshold: float = Field(default=0.85, ge=0.0, le=1.0)
    progress_recovery_drop: float = Field(default=0.2, ge=0.05, le=1.0)
    recovery_ratio_warn_threshold: float = Field(default=0.15, ge=0.0, le=1.0)


class L1EpisodeResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    passed: bool
    hard_reject_reasons: tuple[str, ...] = ()
    flags: tuple[str, ...] = ()
    nan_inf_count: int = 0
    video_frame_mismatches: dict[str, int] = Field(default_factory=dict)
    max_dt_sec: float | None = None
    dead_frame_cameras: tuple[str, ...] = ()
    brightness_issue_cameras: tuple[str, ...] = ()
    max_obs_jump_rad: float = 0.0
    max_act_jump_rad: float = 0.0
    max_tracking_runaway_sec: float = 0.0
    start_pose_max_dev_rad: float = 0.0


class L2EpisodeResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    repaired: bool
    total_frames: int
    keep_start: int
    keep_end: int
    head_trimmed: int
    tail_trimmed: int
    kept_frames: int
    exclusions: tuple[tuple[int, int], ...] = ()
    mid_stall: bool = False
    mid_stall_span: tuple[int, int] | None = None
    status: str


class L3ModelVerdict(BaseModel):
    model_config = ConfigDict(frozen=True)

    executed: bool
    skipped_reason: str | None = None
    task_success: bool | None = None
    confidence: float | None = None
    has_recovery: bool | None = None
    start_scene_valid: bool | None = None
    visual_anomaly: VisualAnomaly | None = None
    object_cluster: str | None = None
    progress_scores: tuple[float, ...] | None = None
    progress_recovery_triggered: bool = False
    sampled_frame_indices: tuple[int, ...] = ()
    reasoning: str | None = None


class ModelQcEpisodeItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    dataset_id: str
    episode_id: str
    data_version_id: str
    source_file_name: str | None = None
    task_id: str | None = None
    fps: float | None = None
    tier: EpisodeQcTier
    tier_reasons: tuple[str, ...] = ()
    l1: L1EpisodeResult
    l2: L2EpisodeResult | None = None
    l3: L3ModelVerdict | None = None
    error: str | None = None


class BatchHealthReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    total_episodes: int
    tier_counts: dict[str, int]
    tier_ratios: dict[str, float]
    l2_repaired_count: int
    top_reject_reasons: tuple[dict[str, Any], ...]
    static_joints: tuple[dict[str, Any], ...]
    recovery_ratio: float
    recovery_warning: str | None = None
    object_cluster_distribution: tuple[dict[str, Any], ...]
    long_tail_clusters: tuple[str, ...]
    task_context: dict[str, Any] | None = None
    markdown: str


def _longest_true_run(mask: np.ndarray) -> int:
    best = 0
    current = 0
    for val in mask:
        if bool(val):
            current += 1
            if current > best:
                best = current
        else:
            current = 0
    return best


def compute_batch_joint_stats(
    states_list: Sequence[np.ndarray],
    joint_names: Sequence[str] | None,
    *,
    static_joint_std_rad: float = 1e-3,
) -> tuple[list[dict[str, Any]], tuple[int, ...], np.ndarray | None]:
    """Compute batch per-dim std (static dead axes) and frame-0 median q_med."""
    valid_states = [s for s in states_list if s.ndim == 2 and s.shape[0] > 0 and s.shape[1] > 0]
    if not valid_states:
        return [], (), None
    width = min(s.shape[1] for s in valid_states)
    aligned = [s[:, :width] for s in valid_states]
    concat = np.concatenate(aligned, axis=0)
    stds = np.nanstd(concat, axis=0)
    static_indices: list[int] = []
    static_joints: list[dict[str, Any]] = []
    for idx in range(width):
        val = float(stds[idx]) if np.isfinite(stds[idx]) else 0.0
        if val < static_joint_std_rad:
            static_indices.append(idx)
            name = (
                joint_names[idx]
                if joint_names and idx < len(joint_names)
                else f"dim_{idx}"
            )
            static_joints.append({"index": idx, "name": name, "std_rad": round(val, 6)})

    first_frames = np.stack([s[0, :width] for s in aligned], axis=0)
    q_med = np.nanmedian(first_frames, axis=0)
    return static_joints, tuple(static_indices), q_med


def inspect_video_l1(
    video_path: Path,
    *,
    expected_frames: int,
    dead_frame_run: int = 10,
    dead_frame_diff_threshold: float = 0.5,
    min_brightness: float = 5.0,
    max_brightness: float = 250.0,
) -> dict[str, Any]:
    """Fast downscaled grayscale scan for frame count, frozen/dead runs, black/overexposed."""
    observed = 0
    prev_gray: np.ndarray | None = None
    dead_streak = 0
    max_dead_streak = 0
    brightness_issue = False
    with av.open(str(video_path)) as container:
        stream = container.streams.video[0]
        for frame in container.decode(stream):
            gray = frame.reformat(width=160, height=120, format="gray").to_ndarray().astype(
                np.float32
            )
            mean_val = float(gray.mean())
            if mean_val < min_brightness or mean_val > max_brightness:
                brightness_issue = True
            if prev_gray is not None:
                diff = float(np.abs(gray - prev_gray).mean())
                if diff < dead_frame_diff_threshold:
                    dead_streak += 1
                    if dead_streak > max_dead_streak:
                        max_dead_streak = dead_streak
                else:
                    dead_streak = 0
            prev_gray = gray
            observed += 1
    return {
        "observed_frames": observed,
        "mismatch": observed != expected_frames,
        "dead_frames": max_dead_streak >= dead_frame_run,
        "max_dead_streak": max_dead_streak,
        "brightness_issue": brightness_issue,
    }


def evaluate_episode_l1_signals(
    *,
    states: np.ndarray,
    actions: np.ndarray | None,
    timestamps: np.ndarray | None,
    fps: float,
    joint_names: Sequence[str] | None,
    video_stats: dict[str, dict[str, Any]],
    q_med: np.ndarray | None,
    static_joint_indices: Sequence[int] = (),
    config: ModelQcConfig,
) -> L1EpisodeResult:
    """Evaluate all deterministic L1 signal checks without any task-specific hardcoding."""
    reject_reasons: list[str] = []
    flags: list[str] = []
    n_frames = int(states.shape[0]) if states.ndim >= 1 else 0
    width = int(states.shape[1]) if states.ndim == 2 else 0
    effective_fps = float(fps) if fps and fps > 0 else 30.0

    nan_inf_count = int((~np.isfinite(states)).sum())
    if actions is not None:
        nan_inf_count += int((~np.isfinite(actions)).sum())
    if timestamps is not None:
        nan_inf_count += int((~np.isfinite(timestamps)).sum())
    if nan_inf_count > 0:
        reject_reasons.append("l1_nan_inf")

    max_dt_sec: float | None = None
    if timestamps is not None and timestamps.size >= 2:
        dts = np.diff(timestamps.astype(np.float64))
        finite_dts = dts[np.isfinite(dts)]
        if finite_dts.size > 0:
            max_dt_sec = float(finite_dts.max())
            if bool((finite_dts <= 0).any()):
                reject_reasons.append("l1_non_monotonic_timestamp")
            if max_dt_sec > config.max_frame_gap_factor / effective_fps:
                reject_reasons.append("l1_timestamp_gap")

    video_frame_mismatches: dict[str, int] = {}
    dead_frame_cameras: list[str] = []
    brightness_issue_cameras: list[str] = []
    for cam, stat in video_stats.items():
        observed = int(stat.get("observed_frames", 0))
        if observed != n_frames:
            video_frame_mismatches[cam] = observed
        if stat.get("dead_frames"):
            dead_frame_cameras.append(cam)
        if stat.get("brightness_issue"):
            brightness_issue_cameras.append(cam)

    if video_frame_mismatches:
        reject_reasons.append("l1_video_frame_mismatch")
    if dead_frame_cameras:
        reject_reasons.append("l1_dead_frames")
    if brightness_issue_cameras:
        reject_reasons.append("l1_black_or_overexposed")

    # Joint jumps and tracking runaway on dual-arm (excluding static dead axes when available).
    arm_indices = select_dual_arm_joint_indices(joint_names, width)
    static_set = {int(i) for i in static_joint_indices}
    active = tuple(i for i in arm_indices if i not in static_set) or arm_indices

    max_obs_jump = 0.0
    max_act_jump = 0.0
    max_tracking_runaway_sec = 0.0
    start_pose_max_dev = 0.0

    if n_frames >= 2 and active:
        obs_arm = states[:, active]
        obs_jumps = _frame_step_max_diff(obs_arm)
        max_obs_jump = float(obs_jumps.max())

        # Determine startup static zone boundary from observation displacement.
        q0 = obs_arm[0]
        obs_disp = np.where(
            np.isfinite(obs_arm) & np.isfinite(q0[None, :]),
            np.abs(obs_arm - q0[None, :]),
            0.0,
        ).max(axis=1)
        moving_idx = np.flatnonzero(obs_disp > config.threshold_rad)
        startup_end = int(moving_idx[0]) if moving_idx.size > 0 else n_frames

        if float(obs_jumps[startup_end:].max() if startup_end < n_frames else 0.0) > config.joint_jump_rad:
            reject_reasons.append("l1_mid_joint_jump")
        elif max_obs_jump > config.joint_jump_rad:
            flags.append("startup_obs_spike")

        if (
            actions is not None
            and actions.ndim == 2
            and actions.shape[0] == n_frames
            and actions.shape[1] >= max(active) + 1
        ):
            act_arm = actions[:, active]
            act_jumps = _frame_step_max_diff(act_arm)
            max_act_jump = float(act_jumps.max())
            startup_act_spike = (
                startup_end > 0 and float(act_jumps[:startup_end].max()) > config.joint_jump_rad
            )
            mid_act_spike = (
                startup_end < n_frames
                and float(act_jumps[startup_end:].max()) > config.joint_jump_rad
            )
            if startup_act_spike and not mid_act_spike:
                flags.append("startup_action_spike")
            elif mid_act_spike:
                flags.append("mid_action_jump")

            valid_pair = np.isfinite(act_arm) & np.isfinite(obs_arm)
            track_err = np.where(valid_pair, np.abs(act_arm - obs_arm), 0.0).max(axis=1)
            startup_runaway_frames = (
                _longest_true_run(track_err[:startup_end] > config.tracking_error_rad)
                if startup_end > 0
                else 0
            )
            mid_runaway_frames = (
                _longest_true_run(track_err[startup_end:] > config.tracking_error_rad)
                if startup_end < n_frames
                else 0
            )
            max_tracking_runaway_sec = mid_runaway_frames / effective_fps
            if max_tracking_runaway_sec > config.tracking_error_seconds:
                reject_reasons.append("l1_tracking_runaway")
            elif (startup_runaway_frames / effective_fps) > config.tracking_error_seconds:
                flags.append("startup_tracking_mismatch")

    if q_med is not None and n_frames > 0 and active:
        valid_med = [i for i in active if i < q_med.size]
        if valid_med:
            dev = np.where(
                np.isfinite(states[0, valid_med]) & np.isfinite(q_med[valid_med]),
                np.abs(states[0, valid_med] - q_med[valid_med]),
                0.0,
            )
            start_pose_max_dev = float(dev.max()) if dev.size > 0 else 0.0
            if start_pose_max_dev > config.start_pose_outlier_rad:
                flags.append("start_pose_outlier")

    dedup_reject = tuple(dict.fromkeys(reject_reasons))
    dedup_flags = tuple(dict.fromkeys(flags))
    return L1EpisodeResult(
        passed=not dedup_reject,
        hard_reject_reasons=dedup_reject,
        flags=dedup_flags,
        nan_inf_count=nan_inf_count,
        video_frame_mismatches=video_frame_mismatches,
        max_dt_sec=round(max_dt_sec, 6) if max_dt_sec is not None else None,
        dead_frame_cameras=tuple(dead_frame_cameras),
        brightness_issue_cameras=tuple(brightness_issue_cameras),
        max_obs_jump_rad=round(max_obs_jump, 4),
        max_act_jump_rad=round(max_act_jump, 4),
        max_tracking_runaway_sec=round(max_tracking_runaway_sec, 4),
        start_pose_max_dev_rad=round(start_pose_max_dev, 4),
    )


def keep_window_from_exclusions(
    total_frames: int,
    exclusions: Sequence[Any],
) -> tuple[int, int]:
    """Compute leading/trailing kept [keep_start, keep_end) window from exclusion spans."""
    if total_frames <= 0 or not exclusions:
        return (0, max(0, total_frames))

    raw_spans: list[tuple[int, int]] = []
    for item in exclusions:
        if hasattr(item, "start_step") and hasattr(item, "end_step"):
            s_val, e_val = int(item.start_step), int(item.end_step)
        elif isinstance(item, dict) and "start_step" in item and "end_step" in item:
            s_val, e_val = int(item["start_step"]), int(item["end_step"])
        elif isinstance(item, (tuple, list)) and len(item) == 2:
            s_val, e_val = int(item[0]), int(item[1])
        else:
            continue
        s_clamped = max(0, min(total_frames, s_val))
        e_clamped = max(0, min(total_frames, e_val))
        if e_clamped > s_clamped:
            raw_spans.append((s_clamped, e_clamped))

    if not raw_spans:
        return (0, total_frames)

    raw_spans.sort()
    merged: list[tuple[int, int]] = [raw_spans[0]]
    for s_val, e_val in raw_spans[1:]:
        prev_s, prev_e = merged[-1]
        if s_val <= prev_e:
            merged[-1] = (prev_s, max(prev_e, e_val))
        else:
            merged.append((s_val, e_val))

    keep_start = merged[0][1] if merged[0][0] == 0 else 0
    keep_end = merged[-1][0] if merged[-1][1] == total_frames else total_frames
    if keep_start >= keep_end:
        return (0, total_frames)
    return (keep_start, keep_end)


def select_l3_sample_steps(
    *,
    total_frames: int,
    keep_start: int,
    keep_end: int,
    fps: float,
    grippers: np.ndarray | None = None,
    sample_fps: float = 1.5,
    min_frames: int = 12,
    max_frames: int = 24,
) -> tuple[int, ...]:
    """Select event-driven (window start/end/gripper transitions) + uniform frames strictly within [keep_start, keep_end)."""
    if total_frames <= 0:
        return ()
    span_start = max(0, min(keep_start, total_frames - 1))
    span_end = max(span_start + 1, min(keep_end, total_frames))
    span_last = span_end - 1
    span_len = span_end - span_start
    if span_len <= min_frames:
        return tuple(range(span_start, span_end))

    effective_fps = float(fps) if fps and fps > 0 else 30.0
    anchors: set[int] = {span_start, span_last}

    if grippers is not None:
        g = np.asarray(grippers, dtype=np.float64)
        if g.ndim == 1:
            g = g.reshape(-1, 1)
        if g.ndim == 2 and g.shape[0] == total_frames and g.shape[1] > 0:
            diff = _frame_step_max_diff(g)
            for idx in np.flatnonzero(diff > 1e-3):
                t = int(idx)
                if span_start <= t < span_end:
                    anchors.add(max(span_start, t - 1))
                    anchors.add(min(span_last, t + 1))

    uniform: set[int] = set()
    stride = max(1, round(effective_fps / max(0.2, sample_fps)))
    for t in range(span_start, span_end, stride):
        uniform.add(t)

    combined = sorted(anchors | uniform)
    if len(combined) > max_frames:
        # Keep window start/end frames, and sample remaining evenly prioritizing anchors.
        must_keep = {span_start, span_last}
        remaining_anchors = sorted(anchors - must_keep)
        if len(remaining_anchors) + len(must_keep) <= max_frames:
            picked = set(must_keep) | set(remaining_anchors)
            budget = max_frames - len(picked)
            candidates = sorted(uniform - picked)
            if budget > 0 and candidates:
                for i in np.linspace(0, len(candidates) - 1, min(budget, len(candidates)), dtype=int):
                    picked.add(candidates[int(i)])
            combined = sorted(picked)
        else:
            idx = np.linspace(0, len(combined) - 1, max_frames, dtype=int)
            picked = set(must_keep) | {combined[int(i)] for i in idx}
            combined = sorted(picked)[:max_frames]
    elif len(combined) < min_frames:
        fill = [int(i) for i in np.linspace(span_start, span_last, min_frames, dtype=int)]
        combined = sorted(set(combined) | set(fill))
    return tuple(combined)


def _decode_selected_frames(video_path: Path, steps: set[int], tile_height: int = 240) -> dict[int, Image.Image]:
    captured: dict[int, Image.Image] = {}
    if not steps:
        return captured
    last_step = max(steps)
    with av.open(str(video_path)) as container:
        for index, frame in enumerate(container.decode(video=0)):
            if index in steps:
                img = frame.to_image().convert("RGB")
                scale = tile_height / max(1, img.height)
                img = img.resize((max(1, round(img.width * scale)), tile_height))
                captured[index] = img
            if index >= last_step:
                break
    return captured


def _stitch_composite_jpeg(
    step: int,
    fps: float,
    tiles: Sequence[tuple[str, Image.Image]],
) -> str:
    total_w = sum(img.width for _, img in tiles)
    height = max(img.height for _, img in tiles) + 22
    canvas = Image.new("RGB", (total_w, height), (24, 24, 28))
    draw = ImageDraw.Draw(canvas)
    draw.text((6, 4), f"step={step} ({step / max(1.0, fps):.2f}s)", fill=(255, 255, 255))
    x = 0
    for name, img in tiles:
        canvas.paste(img, (x, 22))
        short_name = name.split(".")[-1]
        draw.text((x + 4, 24), short_name, fill=(255, 230, 120))
        x += img.width
    buf = io.BytesIO()
    canvas.save(buf, format="JPEG", quality=78)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def apply_progress_curve_recovery_rule(
    *,
    task_success: bool | None,
    has_recovery: bool | None,
    progress_scores: Sequence[float] | None,
    end_threshold: float = 0.85,
    recovery_drop_threshold: float = 0.2,
) -> tuple[bool | None, bool | None, bool]:
    """Anti-false-reject rule: W-shaped curves (drop > 0.2 then score_end > 0.85) promote A-Recovery."""
    if not progress_scores:
        return task_success, has_recovery, False
    scores = [float(s) for s in progress_scores if np.isfinite(s)]
    if len(scores) < 2:
        return task_success, has_recovery, False
    running_max = scores[0]
    max_drop = 0.0
    for s in scores[1:]:
        if s > running_max:
            running_max = s
        drop = running_max - s
        if drop > max_drop:
            max_drop = drop
    score_end = scores[-1]
    if score_end > end_threshold and max_drop > recovery_drop_threshold:
        return (True if task_success is None else task_success), True, True
    return task_success, has_recovery, False


def _parse_l3_json(raw: str) -> dict[str, Any]:
    text = raw.strip()
    match = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if not match:
        raise ValueError("L3 VLM 未返回合法 JSON 对象")
    parsed = json.loads(match.group(0))
    if not isinstance(parsed, dict):
        raise ValueError("L3 VLM 响应不是 JSON 对象")
    return parsed


def _format_sku_quota_prompt(sku_quotas: Sequence[dict[str, Any]]) -> tuple[str, dict[str, str]]:
    lines: list[str] = []
    lookup: dict[str, str] = {}
    for item in sku_quotas:
        if not isinstance(item, dict):
            continue
        sku = str(item.get("sku") or "").strip()
        if not sku:
            continue
        key = sku.casefold()
        if key in lookup:
            continue
        lookup[key] = sku
        notes = str(item.get("notes") or "").strip()
        lines.append(f"- {sku}（{notes}）" if notes else f"- {sku}")
    if not lines:
        return "", {}
    block = (
        "标准 SKU 候选清单（object_cluster 必须优先从以下精确值中择一返回，严禁自行改写名称；"
        '若画面目标物不在清单中，返回 "other:<简短描述>"）：\n'
        + "\n".join(lines)
        + "\n"
    )
    return block, lookup


def run_l3_vlm_qc(
    *,
    model_config: Any,
    api_key: str,
    package: Any,
    info: dict[str, Any],
    sample_steps: Sequence[int],
    config: ModelQcConfig,
    sku_quotas: Sequence[dict[str, Any]] = (),
) -> L3ModelVerdict:
    """Extract stitched multi-camera keyframes and call configured VLM for 5-field semantic QC."""
    rgb_cameras = sorted(
        name
        for name, feat in (info.get("features") or {}).items()
        if isinstance(feat, dict)
        and feat.get("dtype") == "video"
        and not feat.get("info", {}).get("is_depth_map")
    )
    # Prefer head first, then left/right wrist (max 3 cameras stitched horizontally).
    ordered = sorted(
        rgb_cameras,
        key=lambda c: (0 if "head" in c else 1 if "left" in c else 2 if "right" in c else 3, c),
    )[:3]
    if not ordered:
        return L3ModelVerdict(executed=False, skipped_reason="无可用 RGB 相机")

    fps = float(info.get("fps") or 30.0)
    step_set = set(sample_steps)
    frames_by_cam: dict[str, dict[int, Image.Image]] = {}
    # Copy videos out of PackageCache so PackageCache lock is never held during VLM HTTP call.
    with tempfile.TemporaryDirectory(prefix="hc-model-qc-l3-") as workdir:
        for cam in ordered:
            rel = VIDEO_PATH.format(video_key=cam, chunk_index=0, file_index=0)
            local_mp4 = Path(workdir) / f"{cam.replace('.', '_')}.mp4"
            with package.file(rel) as src_path:
                try:
                    os.link(src_path, local_mp4)
                except OSError:
                    shutil.copy2(src_path, local_mp4)
            frames_by_cam[cam] = _decode_selected_frames(local_mp4, step_set)

    sku_prompt_block, sku_lookup = _format_sku_quota_prompt(sku_quotas)
    object_cluster_schema = (
        '- object_cluster (string|null): 优先从上方标准 SKU 候选清单中精确选择对应 SKU 名称；若确实不匹配任何候选，返回 "other:<简短描述>"\n'
        if sku_lookup
        else "- object_cluster (string|null): 目标物外观/品类简短标签，用于批次 SKU 分布统计\n"
    )
    content: list[dict[str, Any]] = [
        {
            "type": "text",
            "text": (
                f"任务描述：{config.task_prompt}\n"
                + (f"质检说明：{config.instructions}\n" if config.instructions.strip() else "")
                + sku_prompt_block
                + "请逐帧审查下方按时间排序的多视角拼接画面（主视角 + 腕部相机）。\n"
                "严格只返回 JSON 对象，包含字段：\n"
                "- task_success (bool): 从最终结果画面判定任务是否真正完成（不是手臂动完就算成功）\n"
                "- confidence (float, 0~1): 判定置信度\n"
                "- has_recovery (bool): 过程中是否发生抓空/打滑/掉落，但随后人工接管重新抓起并最终成功\n"
                "- start_scene_valid (bool): 首帧是否合法（若半途开录/双臂已异常伸入箱内/无目标物误录则为 false）\n"
                '- visual_anomaly (string): "none" | "heavy_occlusion" | "empty_scene" | "severe_blur_glare"\n'
                + object_cluster_schema
                + "- progress_scores (float[]|null): 每帧对应的 0~1 任务进度估计（允许先升后降再升，不要把恢复过程判失败）\n"
                "- reasoning (string): 简短中文说明\n"
                "重要：若出现抓偏/滑落但最终重抓成功，必须标记 task_success=true 且 has_recovery=true！"
            ),
        }
    ]
    used_steps: list[int] = []
    for step in sample_steps:
        tiles = [(cam, frames_by_cam[cam][step]) for cam in ordered if step in frames_by_cam[cam]]
        if not tiles:
            continue
        used_steps.append(int(step))
        b64 = _stitch_composite_jpeg(int(step), fps, tiles)
        content.append({"type": "text", "text": f"frame {step} ({step / fps:.2f}s)"})
        content.append(
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}
        )

    raw = completion(model_config, api_key, [{"role": "user", "content": content}])
    data = _parse_l3_json(raw)

    raw_scores = data.get("progress_scores")
    scores: tuple[float, ...] | None = None
    if isinstance(raw_scores, list) and raw_scores:
        parsed_scores = []
        for s in raw_scores:
            try:
                parsed_scores.append(max(0.0, min(1.0, float(s))))
            except (TypeError, ValueError):
                continue
        if parsed_scores:
            scores = tuple(parsed_scores)

    raw_success = data.get("task_success") if isinstance(data.get("task_success"), bool) else None
    raw_recovery = data.get("has_recovery") if isinstance(data.get("has_recovery"), bool) else False
    task_success, has_recovery, prog_triggered = apply_progress_curve_recovery_rule(
        task_success=raw_success,
        has_recovery=raw_recovery,
        progress_scores=scores,
        end_threshold=config.progress_end_threshold,
        recovery_drop_threshold=config.progress_recovery_drop,
    )

    anomaly_raw = str(data.get("visual_anomaly") or "none").strip()
    valid_anomalies = {"none", "heavy_occlusion", "empty_scene", "severe_blur_glare"}
    visual_anomaly: VisualAnomaly = anomaly_raw if anomaly_raw in valid_anomalies else "none"  # type: ignore[assignment]

    confidence: float | None = None
    if isinstance(data.get("confidence"), (int, float)) and np.isfinite(data["confidence"]):
        confidence = max(0.0, min(1.0, float(data["confidence"])))

    start_scene_valid = (
        data.get("start_scene_valid") if isinstance(data.get("start_scene_valid"), bool) else None
    )
    cluster_raw = data.get("object_cluster")
    object_cluster = (
        str(cluster_raw).strip()[:64] if isinstance(cluster_raw, str) and cluster_raw.strip() else None
    )
    if object_cluster and sku_lookup and object_cluster.casefold() in sku_lookup:
        object_cluster = sku_lookup[object_cluster.casefold()]
    reasoning_raw = data.get("reasoning")
    reasoning = str(reasoning_raw).strip()[:500] if isinstance(reasoning_raw, str) else None

    return L3ModelVerdict(
        executed=True,
        task_success=task_success,
        confidence=confidence,
        has_recovery=has_recovery,
        start_scene_valid=start_scene_valid,
        visual_anomaly=visual_anomaly,
        object_cluster=object_cluster,
        progress_scores=scores,
        progress_recovery_triggered=prog_triggered,
        sampled_frame_indices=tuple(used_steps),
        reasoning=reasoning,
    )


def classify_episode_tier(
    *,
    l1: L1EpisodeResult,
    l2: L2EpisodeResult | None,
    l3: L3ModelVerdict | None,
    config: ModelQcConfig,
) -> tuple[EpisodeQcTier, tuple[str, ...]]:
    """Classify episode into A-Standard / A-Recovery / Review / Reject with recovery protection."""
    reasons: list[str] = []
    if not l1.passed:
        return "Reject", l1.hard_reject_reasons

    l3_ran = bool(l3 and l3.executed)
    if l3_ran and l3 is not None:
        if l3.task_success is False:
            reasons.append("l3_task_failed")
        if l3.visual_anomaly in {"heavy_occlusion", "empty_scene"}:
            reasons.append(f"l3_{l3.visual_anomaly}")
        if l3.start_scene_valid is False and (l3.confidence is None or l3.confidence >= config.review_confidence_high):
            reasons.append("l3_invalid_start_scene")
        if reasons:
            return "Reject", tuple(reasons)

    # Check Review gray-zone flags.
    review_reasons: list[str] = []
    if "start_pose_outlier" in l1.flags:
        review_reasons.append("start_pose_outlier")
    if l2 is not None and l2.mid_stall:
        review_reasons.append("mid_stall")
    if l3_ran and l3 is not None:
        if l3.confidence is not None and l3.confidence < config.review_confidence_high:
            review_reasons.append(
                "l3_uncertain_confidence"
                if l3.confidence >= config.review_confidence_low
                else "l3_low_confidence"
            )
        if l3.visual_anomaly == "severe_blur_glare":
            review_reasons.append("l3_severe_blur_glare")
        if l3.start_scene_valid is False and l3.confidence is not None and l3.confidence < config.review_confidence_high:
            review_reasons.append("l3_suspected_invalid_start")

    if review_reasons:
        if l3_ran and l3 is not None and l3.has_recovery and l3.task_success is True:
            review_reasons.append("含恢复行为，复核后请优先保留")
        return "Review", tuple(dict.fromkeys(review_reasons))

    if l3_ran and l3 is not None and l3.has_recovery and l3.task_success is True:
        tag = ("l3_progress_curve_recovery",) if l3.progress_recovery_triggered else ("l3_has_recovery",)
        return "A-Recovery", tag

    return "A-Standard", ("l1_passed",) if not l3_ran else ("l1_l3_passed",)


DEFAULT_GENERIC_TASK_PROMPT = (
    "通用机器人操作任务：机械臂完成目标物体的抓取、操作与稳定放置，动作连贯且任务目标达成"
)


class TaskQcContext(BaseModel):
    model_config = ConfigDict(frozen=True)

    collection_task_id: str
    task_code: str | None = None
    task_name: str = ""
    task_prompt: str = ""
    qc_criteria: str = ""
    a_recovery_target_ratio: float | None = None
    scene_fingerprint: str | None = None
    sku_quotas: tuple[dict[str, Any], ...] = ()


def resolve_task_qc_context(
    repository: Any,
    *,
    organization_id: str,
    project_id: str,
    dataset_ids: Sequence[str],
    collection_task_id: str | None = None,
) -> TaskQcContext | None:
    """Resolve task prompt, QC criteria, A-Recovery ratio & fingerprint from collection_tasks."""
    if repository is None:
        return None
    tx = getattr(repository, "transaction", None)
    if not callable(tx):
        return None
    cm = tx()
    if not hasattr(cm, "__enter__") or not hasattr(cm, "__exit__"):
        return None
    ds_list = [d for d in dict.fromkeys(dataset_ids) if isinstance(d, str) and d.strip()]
    if not collection_task_id and not ds_list:
        return None
    from hc_data_platform.collection_tasks.models import format_bilingual_task_instruction

    try:
        with cm as cursor:
            if collection_task_id:
                cursor.execute(
                    """
                    SELECT collection_task_id, task_code, name, description,
                           model_instruction_zh, model_instruction_en, qc_criteria, target_json
                    FROM collection_tasks.collection_tasks
                    WHERE organization_id = %s AND project_id = %s
                      AND collection_task_id = %s
                    LIMIT 1
                    """,
                    (organization_id, project_id, collection_task_id),
                )
            else:
                cursor.execute(
                    """
                    SELECT collection_task_id, task_code, name, description,
                           model_instruction_zh, model_instruction_en, qc_criteria, target_json
                    FROM collection_tasks.collection_tasks
                    WHERE organization_id = %s AND project_id = %s
                      AND dataset_id = ANY(%s)
                    ORDER BY (status = 'ACTIVE') DESC, updated_at DESC
                    LIMIT 1
                    """,
                    (organization_id, project_id, ds_list),
                )
            row = cursor.fetchone()
    except Exception:
        return None
    if not row or not isinstance(row, (list, tuple)) or len(row) < 8:
        return None
    task_id, task_code, task_name, desc, instr_zh, instr_en, qc_criteria, target_raw = row
    target = json.loads(target_raw) if isinstance(target_raw, str) else (target_raw or {})
    if not isinstance(target, dict):
        target = {}
    ratio_raw = target.get("a_recovery_target_ratio")
    ratio = float(ratio_raw) if isinstance(ratio_raw, (int, float)) else None
    fp_raw = target.get("scene_fingerprint")
    fp = fp_raw.strip() if isinstance(fp_raw, str) and fp_raw.strip() else None
    quotas_raw = target.get("sku_quotas")
    quotas = (
        tuple(item for item in quotas_raw if isinstance(item, dict))
        if isinstance(quotas_raw, list)
        else ()
    )
    prompt = format_bilingual_task_instruction(
        model_instruction_en=str(instr_en or ""),
        model_instruction_zh=str(instr_zh or ""),
        description=str(desc or ""),
        name=str(task_name or ""),
    )
    return TaskQcContext(
        collection_task_id=str(task_id),
        task_code=str(task_code) if task_code else None,
        task_name=str(task_name or ""),
        task_prompt=prompt,
        qc_criteria=str(qc_criteria or "").strip(),
        a_recovery_target_ratio=ratio,
        scene_fingerprint=fp,
        sku_quotas=quotas,
    )


def apply_task_qc_defaults(
    config: ModelQcConfig,
    task_ctx: TaskQcContext | None,
) -> tuple[ModelQcConfig, dict[str, Any]]:
    """Fill blank task_prompt / instructions / A-Recovery threshold from the owning task."""
    explicit_prompt = config.task_prompt.strip()
    if explicit_prompt:
        effective_prompt = explicit_prompt
    elif task_ctx is not None and task_ctx.task_prompt.strip():
        effective_prompt = task_ctx.task_prompt.strip()
    else:
        effective_prompt = DEFAULT_GENERIC_TASK_PROMPT

    explicit_instr = config.instructions.strip()
    task_criteria = task_ctx.qc_criteria.strip() if task_ctx is not None else ""
    if task_criteria and explicit_instr:
        if task_criteria in explicit_instr:
            effective_instructions = explicit_instr
        else:
            effective_instructions = (
                f"【所属采集任务质检判据】\n{task_criteria}\n\n"
                f"【方案/本次附加说明】\n{explicit_instr}"
            )
    else:
        effective_instructions = task_criteria or explicit_instr

    effective_recovery_warn = config.recovery_ratio_warn_threshold
    if (
        task_ctx is not None
        and task_ctx.a_recovery_target_ratio is not None
        and abs(config.recovery_ratio_warn_threshold - 0.15) < 1e-9
    ):
        effective_recovery_warn = task_ctx.a_recovery_target_ratio

    resolved = config.model_copy(
        update={
            "task_prompt": effective_prompt,
            "instructions": effective_instructions,
            "recovery_ratio_warn_threshold": effective_recovery_warn,
        }
    )
    meta = {
        "source_task_id": task_ctx.collection_task_id if task_ctx else None,
        "source_task_code": task_ctx.task_code if task_ctx else None,
        "source_task_name": task_ctx.task_name if task_ctx else None,
        "resolved_task_prompt": effective_prompt,
        "resolved_qc_criteria": task_criteria or None,
        "a_recovery_target_ratio": (
            task_ctx.a_recovery_target_ratio if task_ctx else None
        ),
        "scene_fingerprint": task_ctx.scene_fingerprint if task_ctx else None,
        "sku_quotas": list(task_ctx.sku_quotas) if task_ctx and task_ctx.sku_quotas else [],
    }
    return resolved, meta


_REASON_ZH_LABELS: dict[str, str] = {
    "l3_task_failed": "任务未完成",
    "l3_heavy_occlusion": "画面严重遮挡",
    "l3_empty_scene": "画面为空场景",
    "l3_severe_blur_glare": "画面严重模糊或反光",
    "l3_invalid_start_scene": "起始画面异常",
    "l3_suspected_invalid_start": "疑似起始画面异常",
    "l3_uncertain_confidence": "模型判定置信度偏低",
    "l3_low_confidence": "模型置信度不足",
    "l3_has_recovery": "含失败重抓纠错过程",
    "l3_progress_curve_recovery": "进度回落后恢复完成（自动保护）",
    "l1_l3_passed": "语义质检通过",
    "l1_passed": "信号质检通过",
    "l1_nan_inf": "关节或状态数值异常（NaN/Inf）",
    "l1_non_monotonic_timestamp": "时间戳非单调递增",
    "l1_timestamp_gap": "时间戳存在断帧间隔",
    "l1_video_frame_mismatch": "视频帧数与状态步数不一致",
    "l1_dead_frames": "存在连续死帧/画面卡住",
    "l1_black_or_overexposed": "画面黑屏或严重过曝",
    "l1_mid_joint_jump": "中段关节数值突变",
    "l1_tracking_runaway": "机械臂跟踪偏差过大",
    "l1_load_error": "数据包读取或解析失败",
    "start_pose_outlier": "起始姿态偏离常规区间",
    "startup_obs_spike": "起步静止区观测瞬跳",
    "startup_action_spike": "起步静止区动作瞬跳",
    "mid_action_jump": "中段动作指令跳变",
    "startup_tracking_mismatch": "起步阶段跟踪偏差",
    "l2_mid_stall": "动作中段长时间停顿",
    "l2_no_motion": "整段无明显运动",
    "l2_too_short": "有效帧数过短",
}


def localize_qc_reason(reason: str) -> str:
    """Return Chinese display text for a model QC reason code."""
    text = str(reason or "").strip()
    if not text:
        return "未说明原因"
    if text in _REASON_ZH_LABELS:
        return _REASON_ZH_LABELS[text]
    if any("\u4e00" <= ch <= "\u9fff" for ch in text):
        return text
    return f"未通过项（{text}）"


def build_batch_health_report(
    *,
    items: Sequence[ModelQcEpisodeItem],
    static_joints: Sequence[dict[str, Any]],
    recovery_ratio_warn_threshold: float = 0.15,
    task_context: dict[str, Any] | None = None,
) -> BatchHealthReport:
    """Aggregate batch tier distribution, warnings, top reject reasons, and Markdown report."""
    total = len(items)
    tiers = ("A-Standard", "A-Recovery", "Review", "Reject")
    counts = {t: 0 for t in tiers}
    reject_counter: Counter[str] = Counter()
    cluster_counter: Counter[str] = Counter()
    l2_repaired = 0
    l3_executed_count = 0

    for item in items:
        counts[item.tier] = counts.get(item.tier, 0) + 1
        if item.l2 is not None and item.l2.repaired:
            l2_repaired += 1
        if item.tier == "Reject":
            for reason in item.tier_reasons:
                reject_counter[reason] += 1
        if item.l3 is not None and item.l3.executed:
            l3_executed_count += 1
            if item.l3.object_cluster:
                cluster_counter[item.l3.object_cluster] += 1

    ratios = {t: (round(counts[t] / total, 4) if total > 0 else 0.0) for t in tiers}
    recovery_ratio = ratios["A-Recovery"]
    recovery_warning: str | None = None
    if l3_executed_count > 0 and recovery_ratio < recovery_ratio_warn_threshold:
        recovery_warning = (
            f"含纠错恢复样本（A-Recovery）占比仅 {recovery_ratio * 100:.1f}%"
            f"（低于 {recovery_ratio_warn_threshold * 100:.0f}% 阈值），"
            "建议补充 20%~30% 的失败重抓恢复回合，避免策略学不会纠错。"
        )

    top_reject = tuple(
        {"reason": reason, "count": count}
        for reason, count in reject_counter.most_common(10)
    )
    cluster_dist = tuple(
        {
            "cluster": name,
            "count": count,
            "ratio": round(count / l3_executed_count, 4) if l3_executed_count > 0 else 0.0,
            "is_long_tail": count <= 2,
        }
        for name, count in cluster_counter.most_common()
    )
    long_tail = tuple(row["cluster"] for row in cluster_dist if row["is_long_tail"])

    lines = [
        "# 批次模型质检体检报表",
        "",
    ]
    if task_context and task_context.get("source_task_id"):
        label = (
            f"{task_context.get('source_task_code') or ''} "
            f"{task_context.get('source_task_name') or task_context['source_task_id']}"
        ).strip()
        lines.append(f"- **关联采集任务**：{label}")
        if task_context.get("a_recovery_target_ratio") is not None:
            lines.append(
                f"- **任务目标含纠错恢复占比（A-Recovery）**：{float(task_context['a_recovery_target_ratio']) * 100:.1f}%"
            )
        if task_context.get("scene_fingerprint"):
            lines.append(f"- **场景/标定指纹**：`{task_context['scene_fingerprint']}`")
    lines.extend([
        f"- **总回合数**：{total}",
        f"- **合格（标准 / A-Standard）**：{counts['A-Standard']} ({ratios['A-Standard'] * 100:.1f}%)",
        f"- **合格（含纠错 / A-Recovery）**：{counts['A-Recovery']} ({ratios['A-Recovery'] * 100:.1f}%)",
        f"- **待复核（Review）**：{counts['Review']} ({ratios['Review'] * 100:.1f}%)",
        f"- **不合格（Reject）**：{counts['Reject']} ({ratios['Reject'] * 100:.1f}%)",
        f"- **L2 裁剪救活数**：{l2_repaired}",
        "",
    ])
    if recovery_warning:
        lines.append(f"> ⚠️ **恢复样本预警**：{recovery_warning}")
        lines.append("")
    if static_joints:
        joint_names = ", ".join(f"{j['name']} (std={j['std_rad']})" for j in static_joints)
        lines.append(f"> ⚠️ **零方差死轴（std < 1e-3 rad，建议导出/训练侧剥离）**：{joint_names}")
        lines.append("")
    if top_reject:
        lines.append("## 不合格原因分布")
        for row in top_reject:
            zh_reason = localize_qc_reason(row["reason"])
            suffix = f"（`{row['reason']}`）" if zh_reason != row["reason"] else ""
            lines.append(f"- {zh_reason}{suffix}：{row['count']} 条")
        lines.append("")
    if cluster_dist:
        lines.append("## 目标物外观 / SKU 分布")
        for row in cluster_dist:
            tail_flag = "（极长尾）" if row["is_long_tail"] else ""
            lines.append(f"- {row['cluster']}：{row['count']} 条 ({row['ratio'] * 100:.1f}%){tail_flag}")
        lines.append("")

    return BatchHealthReport(
        total_episodes=total,
        tier_counts=counts,
        tier_ratios=ratios,
        l2_repaired_count=l2_repaired,
        top_reject_reasons=top_reject,
        static_joints=tuple(static_joints),
        recovery_ratio=recovery_ratio,
        recovery_warning=recovery_warning,
        object_cluster_distribution=cluster_dist,
        long_tail_clusters=long_tail,
        task_context=task_context,
        markdown="\n".join(lines),
    )


def load_episode_signals(package: Any) -> dict[str, Any]:
    """Read only numeric signal columns needed for L1/L2/L3 from a committed package."""
    info = package.document("meta/info.json")
    fps_raw = info.get("fps")
    fps = float(fps_raw) if isinstance(fps_raw, (int, float)) and fps_raw > 0 else 30.0
    features = info.get("features") if isinstance(info.get("features"), dict) else {}

    with package.file(DATA_PATH) as path:
        parquet = pq.ParquetFile(path)
        schema_names = set(parquet.schema_arrow.names)
        col_name = "observation.state" if "observation.state" in schema_names else "action"
        if col_name not in schema_names:
            raise ValueError("PACKAGE_MISSING_JOINT_STATE")
        read_cols = [col_name]
        for extra in ("action", "timestamp", "action.hand.left", "action.hand.right"):
            if extra in schema_names and extra not in read_cols:
                read_cols.append(extra)
        table = parquet.read(columns=read_cols)

    meta = features.get(col_name) if isinstance(features.get(col_name), dict) else {}
    raw_names = meta.get("names")
    joint_names = (
        tuple(str(n) for n in raw_names)
        if isinstance(raw_names, (list, tuple)) and raw_names
        else None
    )
    states = _column_to_2d_float64(table[col_name])
    actions = (
        _column_to_2d_float64(table["action"])
        if col_name != "action" and "action" in table.column_names
        else None
    )
    timestamps = (
        np.asarray(
            [np.nan if v is None else float(v) for v in table["timestamp"].to_pylist()],
            dtype=np.float64,
        )
        if "timestamp" in table.column_names
        else None
    )
    grippers = _extract_gripper_array(table, features)
    rgb_cameras = sorted(
        name
        for name, feat in features.items()
        if isinstance(feat, dict)
        and feat.get("dtype") == "video"
        and not feat.get("info", {}).get("is_depth_map")
    )
    return {
        "info": info,
        "fps": fps,
        "joint_names": joint_names,
        "states": states,
        "actions": actions,
        "timestamps": timestamps,
        "grippers": grippers,
        "rgb_cameras": rgb_cameras,
    }


def run_model_qc_batch(
    *,
    packages: Any,
    annotation_service: Any,
    auth: Any,
    organization_id: str,
    project_id: str,
    region_code: str,
    config: ModelQcConfig,
    model_config: Any = None,
    api_key: str | None = None,
    cancel_event: Any = None,
    on_progress: Any = None,
) -> tuple[tuple[ModelQcEpisodeItem, ...], BatchHealthReport]:
    """Run L1 -> L2 -> L3 pipeline over selected datasets and produce BatchHealthReport."""
    from hc_data_platform.continuous_recordings.frame_trimming import (
        _lookup_existing_tasks,
        _resolve_source_file_names,
    )

    task_ctx = resolve_task_qc_context(
        getattr(packages, "repository", None),
        organization_id=organization_id,
        project_id=project_id,
        dataset_ids=config.dataset_ids,
        collection_task_id=config.collection_task_id,
    )
    config, task_meta = apply_task_qc_defaults(config, task_ctx)

    only_version_ids = (
        set(config.data_version_ids) if config.data_version_ids is not None else None
    )
    entries: list[dict[str, Any]] = []
    seen_datasets: set[str] = set()
    for dataset_id in config.dataset_ids:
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
            and (only_version_ids is None or ref.data_version_id in only_version_ids)
        ]
        if not refs:
            continue
        file_names = _resolve_source_file_names(packages, [r.data_version_id for r in refs])
        tasks_by_ver = _lookup_existing_tasks(
            packages,
            annotation_service,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            dataset_id=dataset_id,
            refs=refs,
        )
        for ref in refs:
            entries.append(
                {
                    "dataset_id": dataset_id,
                    "ref": ref,
                    "source_file_name": file_names.get(ref.data_version_id),
                    "task_id": tasks_by_ver[ref.data_version_id].task_id
                    if ref.data_version_id in tasks_by_ver
                    else None,
                }
            )

    # When L2 is disabled but L3 is enabled, reuse approved exclusions so L3 samples valid frames.
    approved_exclusions_by_version: dict[str, tuple[Any, ...]] = {}
    if not config.enable_l2 and config.enable_l3 and entries:
        try:
            from hc_data_platform.episode_store.collection_delivery import (
                _resolve_approved_exclusions,
            )

            approved_exclusions_by_version = _resolve_approved_exclusions(
                getattr(packages, "repository", None),
                (organization_id, project_id, region_code),
                [entry["ref"] for entry in entries],
            )
        except Exception:
            approved_exclusions_by_version = {}

    # Pass 1: Load signals & compute batch joint stats (static dead axes + frame-0 median).
    loaded: list[dict[str, Any]] = []
    for entry in entries:
        if cancel_event is not None and cancel_event.is_set():
            break
        ref = entry["ref"]
        try:
            package = packages.files.open(ref.identity, ref.data_version_id)
            signals = load_episode_signals(package)
            loaded.append({**entry, "package": package, "signals": signals, "load_error": None})
        except Exception as exc:
            loaded.append({**entry, "package": None, "signals": None, "load_error": str(exc)})

    all_states = [item["signals"]["states"] for item in loaded if item["signals"] is not None]
    first_names = next(
        (item["signals"]["joint_names"] for item in loaded if item["signals"] is not None),
        None,
    )
    static_joints, static_indices, q_med = compute_batch_joint_stats(
        all_states,
        first_names,
        static_joint_std_rad=config.static_joint_std_rad,
    )

    # Pass 2: Per-episode L1 -> L2 -> L3 evaluation.
    results: list[ModelQcEpisodeItem] = []
    total = len(loaded)
    for idx, entry in enumerate(loaded):
        if cancel_event is not None and cancel_event.is_set():
            break
        ref = entry["ref"]
        if entry["load_error"] is not None or entry["package"] is None:
            l1_err = L1EpisodeResult(
                passed=False,
                hard_reject_reasons=("l1_load_error",),
            )
            results.append(
                ModelQcEpisodeItem(
                    dataset_id=entry["dataset_id"],
                    episode_id=ref.identity.episode_id,
                    data_version_id=ref.data_version_id,
                    source_file_name=entry["source_file_name"],
                    task_id=entry["task_id"],
                    tier="Reject",
                    tier_reasons=("l1_load_error",),
                    l1=l1_err,
                    error=entry["load_error"],
                )
            )
            if on_progress:
                on_progress(idx + 1, total)
            continue

        package = entry["package"]
        sig = entry["signals"]
        fps = sig["fps"]
        states = sig["states"]
        n_frames = int(states.shape[0])

        # L1
        if config.enable_l1:
            video_stats: dict[str, dict[str, Any]] = {}
            for cam in sig["rgb_cameras"]:
                rel = VIDEO_PATH.format(video_key=cam, chunk_index=0, file_index=0)
                try:
                    with package.file(rel) as vpath:
                        video_stats[cam] = inspect_video_l1(
                            vpath,
                            expected_frames=n_frames,
                            dead_frame_run=config.dead_frame_run,
                            dead_frame_diff_threshold=config.dead_frame_diff_threshold,
                            min_brightness=config.min_brightness,
                            max_brightness=config.max_brightness,
                        )
                except Exception:
                    video_stats[cam] = {
                        "observed_frames": -1,
                        "dead_frames": False,
                        "brightness_issue": False,
                    }
            l1_result = evaluate_episode_l1_signals(
                states=states,
                actions=sig["actions"],
                timestamps=sig["timestamps"],
                fps=fps,
                joint_names=sig["joint_names"],
                video_stats=video_stats,
                q_med=q_med,
                static_joint_indices=static_indices,
                config=config,
            )
        else:
            l1_result = L1EpisodeResult(passed=True)

        # L2
        l2_result: L2EpisodeResult | None = None
        keep_start, keep_end = 0, n_frames
        if config.enable_l2 and l1_result.passed:
            det = detect_static_trim_bounds(
                states,
                joint_names=sig["joint_names"],
                threshold_rad=config.threshold_rad,
                head_buffer_frames=config.head_buffer_frames,
                tail_buffer_frames=config.tail_buffer_frames,
                actions=sig["actions"],
                grippers=sig["grippers"],
                fps=fps,
                static_joint_indices=static_indices,
                velocity_threshold_rad_s=config.velocity_threshold_rad_s,
                tracking_max_err_rad=config.tracking_max_err_rad,
                mid_stall_seconds=config.mid_stall_seconds,
            )
            keep_start, keep_end = det.keep_start, det.keep_end
            l2_result = L2EpisodeResult(
                repaired=bool(det.exclusions),
                total_frames=det.total_frames,
                keep_start=det.keep_start,
                keep_end=det.keep_end,
                head_trimmed=det.head_trimmed,
                tail_trimmed=det.tail_trimmed,
                kept_frames=det.kept_frames,
                exclusions=det.exclusions,
                mid_stall=det.mid_stall,
                mid_stall_span=det.mid_stall_span,
                status=det.status,
            )
        elif not config.enable_l2 and l1_result.passed:
            approved_spans = approved_exclusions_by_version.get(ref.data_version_id)
            if approved_spans:
                keep_start, keep_end = keep_window_from_exclusions(n_frames, approved_spans)

        # L3 (only runs if manually enabled, L1 passed, and model credentials configured)
        l3_result: L3ModelVerdict | None = None
        item_error: str | None = None
        if config.enable_l3:
            if not l1_result.passed:
                l3_result = L3ModelVerdict(executed=False, skipped_reason="L1 硬伤拒收，跳过模型质检")
            elif model_config is None or not api_key:
                l3_result = L3ModelVerdict(executed=False, skipped_reason="项目尚未配置 VLM 模型连接")
            else:
                steps = select_l3_sample_steps(
                    total_frames=n_frames,
                    keep_start=keep_start,
                    keep_end=keep_end,
                    fps=fps,
                    grippers=sig["grippers"],
                    sample_fps=config.sample_fps,
                    min_frames=config.min_sample_frames,
                    max_frames=config.max_sample_frames,
                )
                try:
                    l3_result = run_l3_vlm_qc(
                        model_config=model_config,
                        api_key=api_key,
                        package=package,
                        info=sig["info"],
                        sample_steps=steps,
                        config=config,
                        sku_quotas=(task_ctx.sku_quotas if task_ctx else ()),
                    )
                except Exception as exc:
                    item_error = str(exc)
                    l3_result = L3ModelVerdict(executed=False, skipped_reason=f"模型调用失败：{exc}")

        tier, tier_reasons = classify_episode_tier(
            l1=l1_result,
            l2=l2_result,
            l3=l3_result,
            config=config,
        )
        results.append(
            ModelQcEpisodeItem(
                dataset_id=entry["dataset_id"],
                episode_id=ref.identity.episode_id,
                data_version_id=ref.data_version_id,
                source_file_name=entry["source_file_name"],
                task_id=entry["task_id"],
                fps=fps,
                tier=tier,
                tier_reasons=tier_reasons,
                l1=l1_result,
                l2=l2_result,
                l3=l3_result,
                error=item_error,
            )
        )
        if on_progress:
            on_progress(idx + 1, total)

    report = build_batch_health_report(
        items=results,
        static_joints=static_joints,
        recovery_ratio_warn_threshold=config.recovery_ratio_warn_threshold,
        task_context=task_meta if task_ctx is not None else None,
    )
    return tuple(results), report


class ModelQcScheme(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=128)
    revision: int = Field(default=0, ge=0)
    model_name: str | None = Field(default=None, max_length=256)
    instructions: str = Field(default="", max_length=12000)
    prompt: str = Field(default="", max_length=12000)
    enable_l1: bool = True
    enable_l2: bool = True
    enable_l3: bool = True
    thresholds: dict[str, float | int] = Field(default_factory=dict)
    is_default: bool = False


DEFAULT_MODEL_QC_SCHEME = ModelQcScheme(
    name="通用模型语义质检方案（自动继承任务指令）",
    revision=1,
    model_name=None,
    instructions=(
        "留空将自动读取数据集所属采集任务的「模型指令（ZH/EN）」、「采集/质检判据」与「A-Recovery 目标占比」，"
        "执行模型语义质检（保护 A-Recovery 失败恢复回合）。"
    ),
    prompt="",
    enable_l1=False,
    enable_l2=False,
    enable_l3=True,
    thresholds={
        "sample_fps": 1.5,
        "min_sample_frames": 12,
        "max_sample_frames": 24,
        "review_confidence_low": 0.4,
        "review_confidence_high": 0.7,
        "progress_end_threshold": 0.85,
        "progress_recovery_drop": 0.2,
        "recovery_ratio_warn_threshold": 0.15,
    },
    is_default=True,
)


class ModelQcSyncRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    apply_l2_trim: bool = True
    tag_recovery: bool = True
    tag_sku: bool = True
    submit_reject_deletion: bool = False
    reopen_approved: bool = True
    auto_approve: bool | None = None
    auto_approve_l2_trim: bool = False

    @property
    def effective_auto_approve(self) -> bool:
        return bool(self.auto_approve) if self.auto_approve is not None else bool(self.auto_approve_l2_trim)


class ModelQcSyncItemResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    episode_id: str
    data_version_id: str
    tier: EpisodeQcTier
    task_id: str | None = None
    action: str
    message: str | None = None


class ModelQcSyncResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    trimmed_count: int
    recovery_tagged_count: int
    sku_tagged_count: int = 0
    deletion_submitted_count: int
    skipped_count: int
    failed_count: int
    auto_approved_count: int = 0
    items: tuple[ModelQcSyncItemResult, ...]
