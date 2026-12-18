"""PostgreSQL column sets and row-to-model mappers for aligned media."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from ..models import (
    AlignedMediaArtifactStatus,
    AlignedMediaArtifactV1,
    AlignedMediaGenerationRequestV1,
    AlignedMediaJobStatus,
    AlignedMediaJobV1,
    AlignedMediaObjectV1,
    AlignedMediaScopeV1,
    AlignedMediaTimelineV1,
)

_ARTIFACT_COLUMNS = """
    artifact_id, artifact_key, organization_id, project_id, region_code,
    dataset_id, rollout_id, dataset_version, camera_id, profile_id,
    profile_version, alignment_version, source_sha256, status,
    object_prefix, media_object_key, object_manifest, total_bytes, frame_count,
    duration_seconds, fps, media_width, media_height, content_sha256,
    publication_token, timeline_json, placeholder_count, created_at, ready_at,
    commit_lease_expires_at, commit_started_at, dataset_committed_at,
    retired_at, deleted_at, failure_code, version
"""

_JOB_COLUMNS = """
    job_id, artifact_id, artifact_key, organization_id, project_id, region_code,
    status, attempt, progress, error_code, request_json, created_at, started_at,
    completed_at, owner_id, lease_expires_at, attempt_token
"""


def _scope_values(scope: AlignedMediaScopeV1) -> tuple[str, str, str]:
    return scope.organization_id, scope.project_id, scope.region_code


def _artifact_ids(values: Sequence[str]) -> tuple[str, ...]:
    result = tuple(dict.fromkeys(values))
    if not result or len(result) != len(values):
        raise ValueError("aligned media artifact ids must be non-empty and unique")
    return result


def _artifact(row: Sequence[Any]) -> AlignedMediaArtifactV1:
    return AlignedMediaArtifactV1(
        artifact_id=str(row[0]),
        artifact_key=str(row[1]),
        scope=AlignedMediaScopeV1(
            organization_id=str(row[2]),
            project_id=str(row[3]),
            region_code=str(row[4]),
        ),
        dataset_id=str(row[5]),
        rollout_id=str(row[6]),
        dataset_version=int(row[7]),
        camera_id=str(row[8]),
        profile_id=str(row[9]),
        profile_version=str(row[10]),
        alignment_version=str(row[11]),
        source_sha256=str(row[12]),
        status=AlignedMediaArtifactStatus(str(row[13])),
        object_prefix=None if row[14] is None else str(row[14]),
        media_object_key=None if row[15] is None else str(row[15]),
        objects=tuple(AlignedMediaObjectV1.model_validate(item) for item in (row[16] or [])),
        total_bytes=int(row[17]),
        frame_count=int(row[18]),
        duration_seconds=float(row[19]),
        fps=int(row[20]),
        width=None if row[21] is None else int(row[21]),
        height=None if row[22] is None else int(row[22]),
        content_sha256=None if row[23] is None else str(row[23]),
        publication_token=None if row[24] is None else str(row[24]),
        timeline=None if row[25] is None else AlignedMediaTimelineV1.model_validate(row[25]),
        placeholder_count=int(row[26]),
        created_at=row[27],
        ready_at=row[28],
        commit_lease_expires_at=row[29],
        commit_started_at=row[30],
        dataset_committed_at=row[31],
        retired_at=row[32],
        deleted_at=row[33],
        failure_code=None if row[34] is None else str(row[34]),
        version=int(row[35]),
    )


def _job(row: Sequence[Any]) -> AlignedMediaJobV1:
    return AlignedMediaJobV1(
        job_id=str(row[0]),
        artifact_id=str(row[1]),
        artifact_key=str(row[2]),
        scope=AlignedMediaScopeV1(
            organization_id=str(row[3]),
            project_id=str(row[4]),
            region_code=str(row[5]),
        ),
        status=AlignedMediaJobStatus(str(row[6])),
        attempt=int(row[7]),
        progress=int(row[8]),
        error_code=None if row[9] is None else str(row[9]),
        request=AlignedMediaGenerationRequestV1.model_validate(row[10]),
        created_at=row[11],
        started_at=row[12],
        completed_at=row[13],
        owner_id=None if row[14] is None else str(row[14]),
        lease_expires_at=row[15],
        attempt_token=None if row[16] is None else str(row[16]),
    )


def _prefixed_columns(alias: str) -> str:
    return ", ".join(f"{alias}.{name.strip()}" for name in _ARTIFACT_COLUMNS.split(","))
