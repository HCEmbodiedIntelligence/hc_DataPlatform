"""Owned transaction operations for task and upload persistence adapters.

The caller supplies its existing transaction. These operations neither commit nor
open another connection, so a rejected task/upload cannot leave a partial plan.
Callers do not depend on scheme table names, lock ordering or snapshot selection.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from hc_data_platform.core.errors import ProblemException

from . import plans
from .common import Document, lock, reject
from .models import PrepareRecording
from .references import Scope, SetTaskPlan

if TYPE_CHECKING:
    from hc_data_platform.robot_ingest.models import RobotIngestUpload


def bind_task_plan(
    transaction: Any, scope: Scope, task_id: str, command: SetTaskPlan, actor: str
) -> None:
    plans.save_plan(transaction, scope, task_id, command, actor)


def require_unbound_task(
    transaction: Any, organization_id: str, project_id: str, task_id: str
) -> None:
    """The task owner must hold its task row lock before changing the dataset."""
    row = transaction.execute(
        """SELECT 1 FROM collection_tasks.capture_plan_heads
        WHERE organization_id=%s AND project_id=%s AND collection_task_id=%s""",
        (organization_id, project_id, task_id),
    ).fetchone()
    if row:
        reject(
            "CAPTURE_PLAN_TARGET_MISMATCH",
            "任务的数据集已保存在采集计划中，请新建目标任务。",
        )


def bind_upload(transaction: Any, upload: RobotIngestUpload) -> Document | None:
    if upload.source_format not in {"MCAP", "LEROBOT_V3", "CAPTURE_BUNDLE"}:
        return None
    # Start the caller's transaction before creating the snapshot savepoint.
    lock(
        transaction,
        "upload",
        upload.target.organization_id,
        upload.ingest_identity_id,
        upload.target.collection_task_id,
        upload.client_upload_id,
    )
    return snapshot_or_problem(transaction, upload)


def bind_raw_snapshot(
    transaction: Any, scope: Scope, raw_source_id: str, snapshot: Document
) -> None:
    """Persist the browser's frozen receipt in the caller's Raw graph transaction."""
    from .processing import save_raw_snapshot

    save_raw_snapshot(transaction, scope, raw_source_id, snapshot)


def freeze_upload(db: Any, upload: RobotIngestUpload) -> Document:
    target = upload.target
    scope = (target.organization_id, target.project_id, target.region_code)
    reference = upload.manifest.capture_plan
    if reference:
        row = db.execute(
            """SELECT document FROM ingest.capture_recording_snapshots
            WHERE organization_id=%s AND robot_id=%s AND recording_id=%s
            AND project_id=%s AND region_code=%s""",
            (scope[0], upload.authenticated_robot_id, reference.recording_id, scope[1], scope[2]),
        ).fetchone()
        if row is None:
            reject("CAPTURE_VERSION_MISMATCH", "录制快照不存在或不属于当前机器人")
        snapshot = row[0]
        expected = {
            "collection_task_id": target.collection_task_id,
            "dataset_id": target.dataset_id,
            "source_format": upload.source_format,
            **reference.model_dump(mode="json"),
        }
        if any(snapshot.get(key) != value for key, value in expected.items()):
            reject("CAPTURE_VERSION_MISMATCH", "上传引用与服务端录制快照不一致")
        return dict(snapshot)
    plan = plans.get_plan(db, scope, target.collection_task_id)
    if plan is None:
        reject("CAPTURE_PLAN_REQUIRED", "任务采集方案待配置", compatibility="LEGACY_UNRESOLVED")
    if (
        upload.manifest.processing_config is not None
        and upload.manifest.processing_config != plan["scheme"]
    ):
        reject("CAPTURE_VERSION_MISMATCH", "旧客户端配置引用与任务方案不一致")
    snapshot = plans.prepare_recording(
        db,
        scope,
        target.collection_task_id,
        upload.authenticated_robot_id,
        PrepareRecording(
            expected_plan_revision=plan["revision"],
            recording_id=upload.upload_id,
            source_format=upload.source_format,
        ),
        "robot:" + upload.ingest_identity_id,
    )
    # Compatibility is recorded separately from the immutable snapshot's hash.
    return {**snapshot, "reference_origin": "SERVER_TASK_PLAN_COMPATIBILITY"}


def snapshot_or_problem(db: Any, upload: RobotIngestUpload) -> Document:
    try:
        # A configuration problem preserves Raw upload permission, but must not
        # leave half a plan mutation behind or become an automatic technical retry.
        with db.transaction():
            return freeze_upload(db, upload)
    except ProblemException as exc:
        return {
            "error": exc.problem.code,
            "details": exc.problem.details,
            "detail": exc.problem.detail,
            "source": "TASK_PLAN_UNRESOLVED",
            "retryable": False,
        }
