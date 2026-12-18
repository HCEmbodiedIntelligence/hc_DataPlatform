"""Lifecycle abandonment, retirement, and reference checks for aligned media."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from ..models import (
    AlignedMediaObjectV1,
    AlignedMediaScopeV1,
)
from .row_mapping import (
    _artifact_ids,
    _scope_values,
)


class _AlignedMediaLifecycleMixin:
    _db: Any

    def begin_abandon_uncommitted(
        self,
        *,
        scope: AlignedMediaScopeV1,
        artifact_ids: Sequence[str],
        error_code: str,
        now: datetime,
    ) -> tuple[AlignedMediaObjectV1, ...]:
        ids = _artifact_ids(artifact_ids)
        with self._db(write=True) as cursor:
            cursor.execute(
                """
                UPDATE aligned_media.artifacts
                   SET status = 'ABANDONING', failure_code = %s,
                       commit_lease_expires_at = NULL, commit_started_at = NULL,
                       version = version + 1
                 WHERE organization_id = %s AND project_id = %s AND region_code = %s
                   AND artifact_id = ANY(%s::uuid[])
                   AND dataset_committed_at IS NULL AND status = 'READY'
                   AND (
                       commit_started_at IS NULL OR commit_lease_expires_at IS NULL
                       OR commit_lease_expires_at <= %s
                   )
                """,
                (error_code, *_scope_values(scope), list(ids), now),
            )
            cursor.execute(
                """
                SELECT object_manifest
                  FROM aligned_media.artifacts
                 WHERE organization_id = %s AND project_id = %s AND region_code = %s
                   AND artifact_id = ANY(%s::uuid[])
                   AND dataset_committed_at IS NULL AND status = 'ABANDONING'
                 FOR UPDATE
                """,
                (*_scope_values(scope), list(ids)),
            )
            objects: list[AlignedMediaObjectV1] = []
            for row in cursor.fetchall():
                manifest = row[0]
                if isinstance(manifest, str):
                    manifest = json.loads(manifest)
                objects.extend(AlignedMediaObjectV1.model_validate(item) for item in manifest)
            return tuple(objects)

    def complete_abandon_uncommitted(
        self,
        *,
        scope: AlignedMediaScopeV1,
        artifact_ids: Sequence[str],
        now: datetime,
    ) -> None:
        del now
        ids = _artifact_ids(artifact_ids)
        with self._db(write=True) as cursor:
            cursor.execute(
                """
                UPDATE aligned_media.artifacts
                   SET status = 'FAILED', object_prefix = NULL, media_object_key = NULL,
                       object_manifest = '[]'::jsonb, total_bytes = 0, frame_count = 0,
                       duration_seconds = 0, media_width = NULL, media_height = NULL,
                       content_sha256 = NULL, publication_token = NULL,
                       publication_receipt_at = NULL, timeline_json = NULL,
                       placeholder_count = 0, ready_at = NULL,
                       commit_lease_expires_at = NULL, commit_started_at = NULL,
                       version = version + 1
                 WHERE organization_id = %s AND project_id = %s AND region_code = %s
                   AND artifact_id = ANY(%s::uuid[])
                   AND dataset_committed_at IS NULL AND status = 'ABANDONING'
                """,
                (*_scope_values(scope), list(ids)),
            )

    def begin_retire_dataset_version(
        self,
        *,
        scope: AlignedMediaScopeV1,
        dataset_id: str,
        dataset_version: int,
        now: datetime,
    ) -> tuple[AlignedMediaObjectV1, ...]:
        with self._db(write=True) as cursor:
            cursor.execute(
                """
                UPDATE aligned_media.artifacts
                   SET retired_at = COALESCE(retired_at, %s),
                       commit_lease_expires_at = NULL, commit_started_at = NULL,
                       version = CASE WHEN retired_at IS NULL THEN version + 1 ELSE version END
                 WHERE organization_id = %s AND project_id = %s AND region_code = %s
                   AND dataset_id = %s AND dataset_version = %s
                   AND dataset_committed_at IS NOT NULL AND deleted_at IS NULL
                """,
                (now, *_scope_values(scope), dataset_id, dataset_version),
            )
            cursor.execute(
                """
                SELECT object_manifest
                  FROM aligned_media.artifacts
                 WHERE organization_id = %s AND project_id = %s AND region_code = %s
                   AND dataset_id = %s AND dataset_version = %s
                   AND retired_at IS NOT NULL AND deleted_at IS NULL
                 FOR UPDATE
                """,
                (*_scope_values(scope), dataset_id, dataset_version),
            )
            objects: list[AlignedMediaObjectV1] = []
            for row in cursor.fetchall():
                manifest = row[0]
                if isinstance(manifest, str):
                    manifest = json.loads(manifest)
                objects.extend(AlignedMediaObjectV1.model_validate(item) for item in manifest)
            return tuple(objects)

    def complete_retire_dataset_version(
        self,
        *,
        scope: AlignedMediaScopeV1,
        dataset_id: str,
        dataset_version: int,
        now: datetime,
    ) -> None:
        with self._db(write=True) as cursor:
            cursor.execute(
                """
                UPDATE aligned_media.artifacts
                   SET deleted_at = COALESCE(deleted_at, %s),
                       version = CASE WHEN deleted_at IS NULL THEN version + 1 ELSE version END
                 WHERE organization_id = %s AND project_id = %s AND region_code = %s
                   AND dataset_id = %s AND dataset_version = %s
                   AND retired_at IS NOT NULL
                """,
                (now, *_scope_values(scope), dataset_id, dataset_version),
            )

    def release_job_for_retry(
        self,
        *,
        scope: AlignedMediaScopeV1,
        job_id: str,
        owner_id: str,
        attempt_token: str,
        error_code: str,
        now: datetime,
    ) -> bool:
        with self._db(write=True) as cursor:
            cursor.execute(
                """
                UPDATE aligned_media.jobs
                   SET status = 'QUEUED', owner_id = NULL, attempt_token = NULL,
                       lease_expires_at = NULL, heartbeat_at = %s, error_code = %s
                 WHERE organization_id = %s AND project_id = %s AND region_code = %s
                   AND job_id = %s AND status = 'RUNNING' AND owner_id = %s
                   AND attempt_token = %s::uuid
                """,
                (
                    now,
                    error_code,
                    *_scope_values(scope),
                    job_id,
                    owner_id,
                    attempt_token,
                ),
            )
            result = bool(cursor.rowcount == 1)
            return result

    def mark_failed(
        self,
        *,
        scope: AlignedMediaScopeV1,
        job_id: str,
        artifact_key: str,
        owner_id: str,
        attempt_token: str,
        error_code: str,
        now: datetime,
    ) -> None:
        with self._db(write=True) as cursor:
            cursor.execute(
                """
                UPDATE aligned_media.artifacts
                   SET status = 'FAILED', failure_code = %s, version = version + 1
                 WHERE organization_id = %s AND project_id = %s AND region_code = %s
                   AND artifact_key = %s AND status <> 'READY' AND publication_token IS NULL
                """,
                (error_code, *_scope_values(scope), artifact_key),
            )
            cursor.execute(
                """
                UPDATE aligned_media.jobs
                   SET status = 'FAILED', error_code = %s, completed_at = %s,
                       owner_id = NULL, attempt_token = NULL, lease_expires_at = NULL
                 WHERE organization_id = %s AND project_id = %s AND region_code = %s
                   AND job_id = %s AND status = 'RUNNING' AND owner_id = %s
                   AND attempt_token = %s::uuid
                """,
                (
                    error_code,
                    now,
                    *_scope_values(scope),
                    job_id,
                    owner_id,
                    attempt_token,
                ),
            )

    def publication_is_referenced(
        self,
        scope: AlignedMediaScopeV1,
        artifact_key: str,
        publication_token: str,
        *,
        now: datetime,
    ) -> bool:
        with self._db() as cursor:
            cursor.execute(
                """
                SELECT EXISTS (
                    SELECT 1 FROM aligned_media.artifacts artifact
                     WHERE artifact.organization_id = %s
                       AND artifact.project_id = %s AND artifact.region_code = %s
                       AND artifact.artifact_key = %s
                       AND artifact.publication_token = %s::uuid
                       AND artifact.retired_at IS NULL
                       AND (
                           artifact.dataset_committed_at IS NOT NULL
                           OR artifact.commit_lease_expires_at > %s
                           OR EXISTS (
                               SELECT 1 FROM aligned_media.jobs job
                                WHERE job.organization_id = artifact.organization_id
                                  AND job.project_id = artifact.project_id
                                  AND job.region_code = artifact.region_code
                                  AND job.artifact_id = artifact.artifact_id
                                  AND job.status = 'RUNNING'
                                  AND job.lease_expires_at > %s
                           )
                       )
                )
                """,
                (*_scope_values(scope), artifact_key, publication_token, now, now),
            )
            row = cursor.fetchone()
            return bool(row and row[0])
