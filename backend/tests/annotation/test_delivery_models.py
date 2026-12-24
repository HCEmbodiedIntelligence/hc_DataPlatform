"""Regression tests for AnnotationDeliveryPlan historical plan hashing."""

from datetime import datetime, timezone

from hc_data_platform.annotation.delivery_models import (
    AnnotationDeliveryJob,
    AnnotationDeliveryPlan,
)
from hc_data_platform.annotation.models import (
    ReviewCheckKind,
    ReviewCheckStatus,
    ReviewDecision,
    SubmissionKind,
)
from hc_data_platform.episode_store.collection_delivery_models import (
    CollectionDeliveryPlan,
)
from hc_data_platform.episode_store.delivery_models import EpisodeDeliveryJob
from hc_data_platform.episode_store.delivery_repository import public_job
from hc_data_platform.episode_store.models import digest

_SHA_A = "a" * 64
_SHA_B = "b" * 64
_SHA_C = "c" * 64
_SHA_D = "d" * 64
_SHA_E = "e" * 64
_NOW = "2026-12-21T08:00:00Z"


def _data_ref() -> dict:
    return {
        "identity": {
            "organization_id": "org-1",
            "project_id": "proj-1",
            "region_code": "global",
            "dataset_id": "ds-1",
            "episode_id": "ep-1",
            "rollout_id": "ro-1",
        },
        "data_version_id": "dv-1",
        "version": 1,
        "content_hash": _SHA_A,
        "storage_format": "lerobot_v3",
        "schema_snapshot_id": "ss-1",
        "package_prefix": "episodes/dv-1",
        "frame_count": 100,
    }


def _checks() -> list[dict]:
    return [
        {
            "kind": kind.value,
            "status": ReviewCheckStatus.PASS.value,
            "evidence": f"checked {kind.value}",
        }
        for kind in ReviewCheckKind
    ]


def _annotation_plan_payload(
    *,
    include_submission_fields: bool = False,
    submission_kind: str = SubmissionKind.ANNOTATION.value,
    submission_reason: str = "",
) -> dict:
    data = _data_ref()
    submission = {
        "base_lance_version": None,
        "data_ref": data,
        "submission_id": "sub-1",
        "task_id": "task-1",
        "episode_version": 1,
        "revision": 2,
        "submitted_by": "annotator-1",
        "tag_schema_id": "schema-1",
        "tag_schema_version": 1,
        "tag_schema_hash": _SHA_B,
        "revision_content_hash": _SHA_C,
        "checks": _checks(),
        "created_at": _NOW,
    }
    if include_submission_fields:
        submission["submission_kind"] = submission_kind
        submission["submission_reason"] = submission_reason
    return {
        "format": "hc-annotation-delivery-plan/1",
        "binding": {
            "data": data,
            "task_id": "task-1",
            "revision": 2,
            "revision_content_hash": _SHA_C,
            "annotation_file_sha256": _SHA_D,
            "track": {
                "format": "hc-subtask-track/1",
                "track_id": "track-1",
                "label": "Main",
                "annotation_ids": [],
            },
        },
        "annotation_size": 128,
        "review": {
            "status": "APPROVED",
            "review_id": "rev-1",
            "submission_id": "sub-1",
        },
        "approval": {
            "schema_version": "1",
            "data_ref": data,
            "review_id": "rev-1",
            "submission_id": "sub-1",
            "task_id": "task-1",
            "revision": 2,
            "reviewer_id": "reviewer-1",
            "decision": ReviewDecision.APPROVE.value,
            "checked_kinds": [kind.value for kind in ReviewCheckKind],
            "comment": "",
            "created_at": _NOW,
        },
        "submission": submission,
        "parent_manifest_sha256": _SHA_E,
        "processor_version": "hc-annotated-delivery-queue/2",
        "reader_version": "lerobot/0.6.1",
        "archive_format": "independent_episode_zip/1",
        "includes_collected_depth": True,
    }


def _collection_plan_payload(annotation_plan: dict) -> dict:
    return {
        "format": "hc-collection-delivery-plan/1",
        "members": [
            {
                "data": _data_ref(),
                "manifest_sha256": _SHA_E,
                "annotation": annotation_plan,
                "selected_depth_profiles": {},
                "excluded_depth_features": [],
            }
        ],
        "modalities": "rgb",
        "archive_format": "lerobot_collection_zip/3",
        "annotation_selection": "per_episode_fixed_selection",
        "contract_sha256": _SHA_A,
        "processor_version": "hc-export/1",
        "archive_version": "hc-collection-archive/1",
        "reader_version": "lerobot/0.6.1",
    }


def test_historical_annotation_plan_omits_default_submission_fields():
    raw = _annotation_plan_payload(include_submission_fields=False)
    expected_job_id = "ad_" + digest(raw)

    plan = AnnotationDeliveryPlan.model_validate(raw)
    assert plan.submission is not None
    assert plan.submission.submission_kind is SubmissionKind.ANNOTATION
    assert plan.submission.submission_reason == ""

    dumped = plan.model_dump(mode="json")
    assert "submission_kind" not in dumped["submission"]
    assert "submission_reason" not in dumped["submission"]
    assert plan.job_id == expected_job_id


def test_collection_plan_with_historical_annotation_passes_public_job():
    ann_raw = _annotation_plan_payload(include_submission_fields=False)
    col_raw = _collection_plan_payload(ann_raw)
    expected_job_id = "ed_" + digest(col_raw)

    plan = CollectionDeliveryPlan.model_validate(col_raw)
    assert plan.job_id == expected_job_id

    restored = CollectionDeliveryPlan.model_validate_json(plan.model_dump_json())
    assert restored.job_id == expected_job_id

    now = datetime(2026, 12, 21, 8, 0, 0, tzinfo=timezone.utc)
    row = {
        "job_id": expected_job_id,
        "plan": col_raw,
        "status": "READY",
        "phase": "completed",
        "generation": 1,
        "attempts": 1,
        "processed_files": 1,
        "processed_bytes": 100,
        "total_files": 1,
        "total_bytes": 100,
        "uploaded_bytes": 200,
        "artifact_sha256": _SHA_A,
        "size_bytes": 200,
        "error_code": None,
        "created_at": now,
        "updated_at": now,
    }
    job = public_job(row)
    assert job.job_id == expected_job_id
    assert job.plan.job_id == expected_job_id


def test_non_default_submission_fields_are_preserved():
    raw = _annotation_plan_payload(
        include_submission_fields=True,
        submission_kind=SubmissionKind.DELETE_DATA.value,
        submission_reason="occluded camera",
    )
    expected_job_id = "ad_" + digest(raw)

    plan = AnnotationDeliveryPlan.model_validate(raw)
    dumped = plan.model_dump(mode="json")
    assert dumped["submission"]["submission_kind"] == SubmissionKind.DELETE_DATA.value
    assert dumped["submission"]["submission_reason"] == "occluded camera"
    assert plan.job_id == expected_job_id

    restored = AnnotationDeliveryPlan.model_validate_json(plan.model_dump_json())
    assert restored.submission is not None
    assert restored.submission.submission_kind is SubmissionKind.DELETE_DATA
    assert restored.submission.submission_reason == "occluded camera"
    assert restored.job_id == expected_job_id


def test_unreviewed_annotation_plan_round_trips():
    raw = _annotation_plan_payload(include_submission_fields=False)
    raw["review"] = {
        "status": "UNREVIEWED",
        "review_id": None,
        "submission_id": None,
    }
    raw["approval"] = None
    raw["submission"] = None

    plan = AnnotationDeliveryPlan.model_validate(raw)
    restored = AnnotationDeliveryPlan.model_validate_json(plan.model_dump_json())
    assert restored.submission is None
    assert restored.job_id == plan.job_id


def test_delivery_job_json_schemas_build():
    assert EpisodeDeliveryJob.model_json_schema()
    assert AnnotationDeliveryJob.model_json_schema()
