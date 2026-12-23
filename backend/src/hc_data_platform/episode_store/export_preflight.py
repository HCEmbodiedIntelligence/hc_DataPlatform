"""Read-only pre-export self-check preview for P21 data export."""

from __future__ import annotations

from typing import Any, Literal

import numpy as np
import pyarrow.parquet as pq
from pydantic import Field

from hc_data_platform.continuous_recordings.frame_trimming import _column_to_2d_float64
from hc_data_platform.data_formats.lerobot_layout import DATA_PATH
from hc_data_platform.quality.model_qc import compute_batch_joint_stats

from .collection_delivery import (
    _resolve_approved_exclusions,
    _resolve_episode_skus,
    _resolve_robot_types,
    _resolve_task_metadata_for_versions,
)
from .collection_export import selected_info
from .export_formats import TRAINING_LEROBOT_ARCHIVES, from_archive, get_format
from .exports.lerobot_training import (
    plan_body_joint_selection,
    resolve_clean_robot_type,
)
from .exports.val_split import SplitMemberSpec, assign_stratified_val_split
from .models import DataVersionRef, FrozenModel

_MAX_SAMPLED_PACKAGES = 32
_STATIC_JOINT_STD_RAD = 1e-3


class RequestExportPreflightPreview(FrozenModel):
    members: tuple[DataVersionRef, ...] = Field(min_length=1, max_length=10000)
    output_format: str = Field(default="lerobot", min_length=1, max_length=64)
    modalities: Literal["auto", "rgb", "rgbd"] = "auto"
    merge_gripper_into_action: bool = True
    include_waist: bool = False
    val_split_ratio: float | None = Field(default=None, ge=0.0, le=0.3, allow_inf_nan=False)
    task_instruction_lang: Literal["en", "zh"] = "en"


class StaticJointWarning(FrozenModel):
    index: int
    name: str
    std_rad: float


class SkuSplitSummary(FrozenModel):
    sku: str
    total: int
    train: int
    val: int


class ExportSplitPreview(FrozenModel):
    val_split_ratio: float
    train_count: int
    val_count: int
    sku_groups: tuple[SkuSplitSummary, ...] = ()


class ExportPreflightPreview(FrozenModel):
    selected_episodes: int
    sampled_episodes: int
    robot_type: str = "unknown"
    fps: int | float | None = None
    state_dim: int | None = None
    state_names: tuple[str, ...] = ()
    action_dim: int | None = None
    action_names: tuple[str, ...] = ()
    stripped_waist_joints: tuple[str, ...] = ()
    approved_exclusions_episode_count: int = 0
    approved_exclusions_span_count: int = 0
    approved_exclusions_frame_count: int = 0
    pending_deletion_episode_count: int = 0
    latest_model_qc_reject_episode_count: int = 0
    static_joints: tuple[StaticJointWarning, ...] = ()
    scene_fingerprints: tuple[str, ...] = ()
    scene_fingerprint_mismatch: bool = False
    resolved_task_instructions: tuple[str, ...] = ()
    split_preview: ExportSplitPreview | None = None
    warnings: tuple[str, ...] = ()


def _count_pending_deletion_episodes(
    repository: Any,
    scope: tuple[str, str, str],
    data_refs: list[DataVersionRef],
) -> int:
    version_ids = [ref.data_version_id for ref in data_refs]
    if not version_ids or repository is None:
        return 0
    tx = getattr(repository, "transaction", None)
    if not callable(tx):
        return 0
    cm = tx()
    if not hasattr(cm, "__enter__") or not hasattr(cm, "__exit__"):
        return 0
    try:
        with cm as cursor:
            cursor.execute(
                """
                SELECT COUNT(DISTINCT t.data_ref->>'data_version_id')
                FROM annotation.annotation_tasks t
                JOIN annotation.annotation_submissions s
                  ON s.task_id = t.task_id
                 AND s.submission_id = t.current_submission_id
                WHERE t.organization_id = %s AND t.project_id = %s AND t.region_code = %s
                  AND t.data_ref->>'data_version_id' = ANY(%s)
                  AND t.status = 'SUBMITTED'
                  AND s.submission_kind = 'DELETE_DATA'
                """,
                (*scope, version_ids),
            )
            row = cursor.fetchone()
            return int(row[0] or 0) if row else 0
    except Exception:
        return 0


def _count_latest_model_qc_reject_episodes(
    repository: Any,
    scope: tuple[str, str, str],
    data_refs: list[DataVersionRef],
) -> int:
    version_ids = [ref.data_version_id for ref in data_refs]
    if not version_ids or repository is None:
        return 0
    tx = getattr(repository, "transaction", None)
    if not callable(tx):
        return 0
    cm = tx()
    if not hasattr(cm, "__enter__") or not hasattr(cm, "__exit__"):
        return 0
    try:
        with cm as cursor:
            cursor.execute(
                """
                SELECT DISTINCT ON (item->>'data_version_id')
                       item->>'data_version_id' AS data_version_id,
                       item->>'tier' AS tier
                FROM quality.model_qc_jobs j,
                     LATERAL jsonb_array_elements(COALESCE(j.items_json, '[]'::jsonb)) AS item
                WHERE j.organization_id = %s
                  AND j.project_id = %s
                  AND j.region_code = %s
                  AND j.status = 'done'
                  AND item->>'data_version_id' = ANY(%s)
                ORDER BY item->>'data_version_id', j.created_at DESC
                """,
                (*scope, version_ids),
            )
            rows = cursor.fetchall() or ()
            return sum(
                1
                for row in rows
                if isinstance(row, (list, tuple)) and len(row) >= 2 and str(row[1]) == "Reject"
            )
    except Exception:
        return 0


def _pick_sample_indices(total: int, max_samples: int = _MAX_SAMPLED_PACKAGES) -> list[int]:
    if total <= max_samples:
        return list(range(total))
    return [int(i) for i in np.linspace(0, total - 1, max_samples, dtype=int)]


def compute_export_preflight_preview(
    service: Any,
    body: RequestExportPreflightPreview,
    scope: tuple[str, str, str],
) -> ExportPreflightPreview:
    """Inspect selected episodes read-only and summarize dims, trims, dead axes & val split."""
    for ref in body.members:
        if ref.identity.scope != scope:
            raise PermissionError("preflight selection differs from authorized scope")

    adapter = (
        from_archive("lerobot_collection_zip/1")
        if body.output_format == "lerobot" and body.modalities != "auto"
        else get_format(body.output_format)
    )
    if body.modalities == "auto":
        modalities = (
            "rgb"
            if adapter.archive in {"lerobot_collection_zip/3", "lerobot_collection_zip/4", "lerobot_collection_zip/5"}
            else "rgbd"
        )
    else:
        modalities = body.modalities
    is_training = adapter.archive in TRAINING_LEROBOT_ARCHIVES

    repo = getattr(service, "repository", None)
    refs = list(body.members)

    exclusions_map = _resolve_approved_exclusions(repo, scope, refs)
    excl_ep_count = sum(1 for spans in exclusions_map.values() if spans)
    excl_span_count = sum(len(spans) for spans in exclusions_map.values())
    excl_frame_count = sum(
        span.end_step - span.start_step
        for spans in exclusions_map.values()
        for span in spans
    )

    pending_deletion_count = _count_pending_deletion_episodes(repo, scope, refs)
    latest_qc_reject_count = _count_latest_model_qc_reject_episodes(repo, scope, refs)
    task_meta = _resolve_task_metadata_for_versions(
        repo,
        scope,
        refs,
        preferred_lang=body.task_instruction_lang,
    )
    fingerprints = tuple(
        sorted({m["scene_fingerprint"] for m in task_meta.values() if m.get("scene_fingerprint")})
    )
    fp_mismatch = len(fingerprints) > 1
    instructions = tuple(
        sorted({m["task_instruction"] for m in task_meta.values() if m.get("task_instruction")})
    )

    split_preview: ExportSplitPreview | None = None
    warnings: list[str] = []
    if body.val_split_ratio is not None and body.val_split_ratio > 0.0:
        if len(refs) < 2:
            warnings.append("至少需要 2 条 Episode 才能切分验证集（val）。")
        sku_map = _resolve_episode_skus(repo, scope, refs, task_meta)
        specs = [
            SplitMemberSpec(
                index=idx,
                data_version_id=ref.data_version_id,
                episode_id=ref.identity.episode_id,
                sku=sku_map.get(ref.data_version_id, ref.identity.dataset_id),
            )
            for idx, ref in enumerate(refs)
        ]
        assignment = assign_stratified_val_split(specs, val_split_ratio=float(body.val_split_ratio))
        split_preview = ExportSplitPreview(
            val_split_ratio=float(body.val_split_ratio),
            train_count=len(assignment.train_indices),
            val_count=len(assignment.val_indices),
            sku_groups=tuple(SkuSplitSummary(**row) for row in assignment.per_sku),
        )

    sample_indices = _pick_sample_indices(len(refs))
    state_dim: int | None = None
    action_dim: int | None = None
    state_names: tuple[str, ...] = ()
    action_names: tuple[str, ...] = ()
    stripped_waist: tuple[str, ...] = ()
    fps: int | float | None = None
    robot_type = "unknown"
    sampled_states: list[np.ndarray] = []
    sampled_ok = 0

    for idx in sample_indices:
        ref = refs[idx]
        if ref.storage_format != "lerobot_v3":
            continue
        try:
            package = service.packages.files.open(ref.identity, ref.data_version_id)
            raw_info = package.document("meta/info.json")
            if state_dim is None:
                resolved_map = _resolve_robot_types(
                    repo, scope[0], {package.manifest.input.robot_id}
                )
                raw_robot_type = resolved_map.get(package.manifest.input.robot_id)
                robot_type = resolve_clean_robot_type(
                    raw_info.get("robot_type"),
                    raw_robot_type,
                    package.manifest.input.robot_id,
                )
                effective_info, _, _ = selected_info(
                    package,
                    modalities,
                    preserve_committed=is_training,
                    strip_hc_columns=is_training,
                    strip_diagnostic_columns=is_training,
                    cast_float64_to_float32=is_training,
                    clean_dataset=is_training,
                    strip_non_training_columns=is_training,
                    merge_gripper_into_action=body.merge_gripper_into_action if is_training else False,
                    include_waist=body.include_waist if is_training else True,
                    robot_type=raw_robot_type,
                )
                fps_raw = effective_info.get("fps")
                if isinstance(fps_raw, float) and fps_raw.is_integer():
                    fps = int(fps_raw)
                elif isinstance(fps_raw, (int, float)):
                    fps = fps_raw
                features = effective_info.get("features") or {}
                s_feat = features.get("observation.state") or {}
                a_feat = features.get("action") or {}
                if isinstance(s_feat.get("shape"), list) and s_feat["shape"]:
                    state_dim = int(s_feat["shape"][0])
                if isinstance(a_feat.get("shape"), list) and a_feat["shape"]:
                    action_dim = int(a_feat["shape"][0])
                if isinstance(s_feat.get("names"), (list, tuple)):
                    state_names = tuple(str(n) for n in s_feat["names"])
                if isinstance(a_feat.get("names"), (list, tuple)):
                    action_names = tuple(str(n) for n in a_feat["names"])
                if is_training and not body.include_waist:
                    orig_s_feat = (raw_info.get("features") or {}).get("observation.state")
                    raw_names = (
                        tuple(str(n) for n in orig_s_feat.get("names", ()))
                        if isinstance(orig_s_feat, dict)
                        else ()
                    )
                    plan = plan_body_joint_selection(orig_s_feat, include_waist=False)
                    if plan is not None and raw_names:
                        kept_set = set(plan.names)
                        stripped_waist = tuple(n for n in raw_names if n not in kept_set)

            orig_s_feat = (raw_info.get("features") or {}).get("observation.state")
            proj_plan = (
                plan_body_joint_selection(orig_s_feat, include_waist=body.include_waist)
                if is_training
                else None
            )
            with package.file(DATA_PATH) as ppath:
                pf = pq.ParquetFile(ppath)
                if "observation.state" in pf.schema_arrow.names:
                    tbl = pf.read(columns=["observation.state"])
                    arr = _column_to_2d_float64(tbl["observation.state"])
                    if proj_plan is not None and not proj_plan.is_identity:
                        arr = arr[:, list(proj_plan.indices)]
                    sampled_states.append(arr)
            sampled_ok += 1
        except Exception:
            continue

    static_warnings: tuple[StaticJointWarning, ...] = ()
    if sampled_states:
        s_joints, _, _ = compute_batch_joint_stats(
            sampled_states,
            state_names or None,
            static_joint_std_rad=_STATIC_JOINT_STD_RAD,
        )
        static_warnings = tuple(
            StaticJointWarning(
                index=int(item["index"]),
                name=str(item["name"]),
                std_rad=float(item["std_rad"]),
            )
            for item in s_joints
        )

    if static_warnings:
        joined = ", ".join(j.name for j in static_warnings[:6])
        warnings.append(
            f"命中 {len(static_warnings)} 个死轴预警（std < 1e-3 rad）：{joined}。"
        )
    if fp_mismatch:
        warnings.append(
            f"所选数据包含 {len(fingerprints)} 个不同的 scene_fingerprint，可能存在跨标定混库风险。"
        )
    if pending_deletion_count > 0:
        warnings.append(
            f"所选集合包含 {pending_deletion_count} 条待删除审核（SUBMITTED / DELETE_DATA）的 Episode，建议先处理删除审核或取消勾选。"
        )
    if latest_qc_reject_count > 0:
        warnings.append(
            f"所选集合包含 {latest_qc_reject_count} 条最近一次模型质检判为 Reject 的 Episode，建议先剔除或取消勾选。"
        )

    return ExportPreflightPreview(
        selected_episodes=len(refs),
        sampled_episodes=sampled_ok,
        robot_type=robot_type,
        fps=fps,
        state_dim=state_dim,
        state_names=state_names,
        action_dim=action_dim,
        action_names=action_names,
        stripped_waist_joints=stripped_waist,
        approved_exclusions_episode_count=excl_ep_count,
        approved_exclusions_span_count=excl_span_count,
        approved_exclusions_frame_count=excl_frame_count,
        pending_deletion_episode_count=pending_deletion_count,
        latest_model_qc_reject_episode_count=latest_qc_reject_count,
        static_joints=static_warnings,
        scene_fingerprints=fingerprints,
        scene_fingerprint_mismatch=fp_mismatch,
        resolved_task_instructions=instructions,
        split_preview=split_preview,
        warnings=tuple(warnings),
    )
