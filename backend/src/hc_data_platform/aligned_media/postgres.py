"""PostgreSQL repository for aligned media artifacts and generation jobs."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from .internal.lifecycle_repository import _AlignedMediaLifecycleMixin
from .internal.row_mapping import (
    _ARTIFACT_COLUMNS,
    _JOB_COLUMNS,
    _artifact,
    _artifact_ids,
    _job,
    _prefixed_columns,
    _scope_values,
)
from .models import (
    AlignedMediaArtifactStatus,
    AlignedMediaArtifactV1,
    AlignedMediaGenerationRequestV1,
    AlignedMediaJobV1,
    AlignedMediaScopeV1,
    AlignedMediaSelectorV1,
    AlignedMediaTimelineV1,
    EncodedAlignedMediaV1,
    PublishedAlignedMediaV1,
)


class PostgresAlignedMediaRepository(_AlignedMediaLifecycleMixin):
    """Attempt-fenced canonical media state for generated aligned-media artifacts."""

    def __init__(self, connection_factory: Callable[[], Any]) -> None:
        self._connection_factory = connection_factory

    @contextmanager
    def _db(self, *, write: bool = False) -> Iterator[Any]:
        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
            yield cursor
            if write:
                connection.commit()
        except BaseException:
            if write:
                connection.rollback()
            raise
        finally:
            cursor.close()
            connection.close()

    def find_by_selector(
        self,
        scope: AlignedMediaScopeV1,
        selector: AlignedMediaSelectorV1,
        *,
        profile_id: str,
    ) -> AlignedMediaArtifactV1 | None:
        with self._db() as cursor:
            cursor.execute(
                f"""
                SELECT {_ARTIFACT_COLUMNS}
                  FROM aligned_media.artifacts
                 WHERE organization_id = %s AND project_id = %s AND region_code = %s
                   AND dataset_id = %s AND rollout_id = %s AND dataset_version = %s
                   AND camera_id = %s AND profile_id = %s
                """,
                (
                    *_scope_values(scope),
                    selector.dataset_id,
                    selector.rollout_id,
                    selector.dataset_version,
                    selector.camera_id,
                    profile_id,
                ),
            )
            row = cursor.fetchone()
            return None if row is None else _artifact(row)

    def ensure_generation(
        self,
        *,
        scope: AlignedMediaScopeV1,
        artifact_key: str,
        request: AlignedMediaGenerationRequestV1,
        profile_version: str,
        now: datetime,
    ) -> tuple[AlignedMediaArtifactV1, AlignedMediaJobV1 | None]:
        with self._db(write=True) as cursor:
            artifact_id = str(uuid4())
            cursor.execute(
                """
                INSERT INTO aligned_media.artifacts (
                    organization_id, project_id, region_code, artifact_id, artifact_key,
                    dataset_id, rollout_id, dataset_version, camera_id,
                    profile_id, profile_version, pipeline_revision, alignment_version,
                    source_sha256, status, created_at, fps
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, 'aligned-mp4-image2pipe-v1', %s, %s,
                    'GENERATING', %s, 30
                )
                ON CONFLICT (organization_id, project_id, region_code, artifact_key)
                DO NOTHING
                """,
                (
                    *_scope_values(scope),
                    artifact_id,
                    artifact_key,
                    request.dataset_id,
                    request.rollout_id,
                    request.expected_dataset_version,
                    request.camera_id,
                    request.profile_id,
                    profile_version,
                    request.alignment.alignment_version,
                    request.source_sha256,
                    now,
                ),
            )
            cursor.execute(
                f"""
                SELECT {_ARTIFACT_COLUMNS}
                  FROM aligned_media.artifacts
                 WHERE organization_id = %s AND project_id = %s AND region_code = %s
                   AND artifact_key = %s
                 FOR UPDATE
                """,
                (*_scope_values(scope), artifact_key),
            )
            row = cursor.fetchone()
            if row is None:
                raise RuntimeError("aligned media artifact upsert was not visible")
            artifact = _artifact(row)
            if artifact.status is AlignedMediaArtifactStatus.READY:
                return artifact, None
            if artifact.status is AlignedMediaArtifactStatus.ABANDONING:
                raise RuntimeError("aligned media artifact cleanup is still in progress")
            if artifact.status is AlignedMediaArtifactStatus.FAILED:
                cursor.execute(
                    """
                    UPDATE aligned_media.artifacts
                       SET status = 'GENERATING', failure_code = NULL, version = version + 1
                     WHERE organization_id = %s AND project_id = %s AND region_code = %s
                       AND artifact_id = %s
                    """,
                    (*_scope_values(scope), artifact.artifact_id),
                )
            cursor.execute(
                f"""
                SELECT {_JOB_COLUMNS}
                  FROM aligned_media.jobs
                 WHERE organization_id = %s AND project_id = %s AND region_code = %s
                   AND artifact_key = %s AND status IN ('QUEUED', 'RUNNING')
                 ORDER BY created_at DESC LIMIT 1
                """,
                (*_scope_values(scope), artifact_key),
            )
            job_row = cursor.fetchone()
            if job_row is None:
                cursor.execute(
                    f"""
                    INSERT INTO aligned_media.jobs (
                        organization_id, project_id, region_code, job_id, artifact_id,
                        artifact_key, status, request_json, created_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, 'QUEUED', %s::jsonb, %s)
                    RETURNING {_JOB_COLUMNS}
                    """,
                    (
                        *_scope_values(scope),
                        str(uuid4()),
                        artifact.artifact_id,
                        artifact_key,
                        request.model_dump_json(),
                        now,
                    ),
                )
                job_row = cursor.fetchone()
            if job_row is None:
                raise RuntimeError("aligned media job insert returned no row")
            cursor.execute(
                f"""
                SELECT {_ARTIFACT_COLUMNS}
                  FROM aligned_media.artifacts
                 WHERE organization_id = %s AND project_id = %s AND region_code = %s
                   AND artifact_key = %s
                """,
                (*_scope_values(scope), artifact_key),
            )
            refreshed = cursor.fetchone()
            if refreshed is None:
                raise RuntimeError("aligned media artifact disappeared during job creation")
            return _artifact(refreshed), _job(job_row)

    def claim_job(
        self,
        scope: AlignedMediaScopeV1,
        job_id: str,
        *,
        owner_id: str,
        attempt_token: str,
        lease_expires_at: datetime,
        now: datetime,
    ) -> AlignedMediaJobV1 | None:
        with self._db(write=True) as cursor:
            cursor.execute(
                f"""
                UPDATE aligned_media.jobs
                   SET status = 'RUNNING', attempt = attempt + 1,
                       progress = GREATEST(progress, 1),
                       started_at = COALESCE(started_at, %s), completed_at = NULL,
                       error_code = NULL, owner_id = %s, attempt_token = %s::uuid,
                       lease_expires_at = %s, heartbeat_at = %s
                 WHERE organization_id = %s AND project_id = %s AND region_code = %s
                   AND job_id = %s
                   AND (status = 'QUEUED' OR (
                       status = 'RUNNING' AND (lease_expires_at IS NULL OR lease_expires_at <= %s)
                   ))
                RETURNING {_JOB_COLUMNS}
                """,
                (
                    now,
                    owner_id,
                    attempt_token,
                    lease_expires_at,
                    now,
                    *_scope_values(scope),
                    job_id,
                    now,
                ),
            )
            row = cursor.fetchone()
            return None if row is None else _job(row)

    def renew_job_lease(
        self,
        scope: AlignedMediaScopeV1,
        job_id: str,
        *,
        owner_id: str,
        attempt_token: str,
        lease_expires_at: datetime,
        now: datetime,
        progress: int | None = None,
    ) -> bool:
        with self._db(write=True) as cursor:
            cursor.execute(
                """
                UPDATE aligned_media.jobs
                   SET progress = GREATEST(progress, COALESCE(%s, progress)),
                       lease_expires_at = %s, heartbeat_at = %s
                 WHERE organization_id = %s AND project_id = %s AND region_code = %s
                   AND job_id = %s AND status = 'RUNNING' AND owner_id = %s
                   AND attempt_token = %s::uuid AND lease_expires_at > %s
                """,
                (
                    progress,
                    lease_expires_at,
                    now,
                    *_scope_values(scope),
                    job_id,
                    owner_id,
                    attempt_token,
                    now,
                ),
            )
            result = bool(cursor.rowcount == 1)
            return result

    def record_publication(
        self,
        *,
        scope: AlignedMediaScopeV1,
        job_id: str,
        artifact_key: str,
        owner_id: str,
        attempt_token: str,
        publication: PublishedAlignedMediaV1,
        encoded: EncodedAlignedMediaV1,
        now: datetime,
    ) -> None:
        timeline = AlignedMediaTimelineV1(
            frame_count=encoded.frame_count,
            start_timestamp_ns=encoded.first_timestamp_ns,
            original_source=encoded.original_source,
            video_info=encoded.video_info,
        )
        with self._db(write=True) as cursor:
            cursor.execute(
                """
                UPDATE aligned_media.artifacts artifact
                   SET object_prefix = %s, media_object_key = %s,
                       object_manifest = %s::jsonb, total_bytes = %s,
                       frame_count = %s, duration_seconds = %s, fps = 30,
                       media_width = %s, media_height = %s, content_sha256 = %s,
                       publication_token = %s::uuid, publication_receipt_at = %s,
                       timeline_json = %s::jsonb, placeholder_count = %s
                  FROM aligned_media.jobs job
                 WHERE artifact.organization_id = %s AND artifact.project_id = %s
                   AND artifact.region_code = %s AND artifact.artifact_key = %s
                   AND artifact.status = 'GENERATING' AND artifact.artifact_id = job.artifact_id
                   AND job.organization_id = artifact.organization_id
                   AND job.project_id = artifact.project_id
                   AND job.region_code = artifact.region_code
                   AND job.job_id = %s::uuid AND job.status = 'RUNNING'
                   AND job.owner_id = %s AND job.attempt_token = %s::uuid
                   AND job.lease_expires_at > %s
                """,
                (
                    publication.object_prefix,
                    publication.media_object_key,
                    json.dumps([item.model_dump(mode="json") for item in publication.objects]),
                    publication.total_bytes,
                    encoded.frame_count,
                    encoded.duration_seconds,
                    encoded.width,
                    encoded.height,
                    publication.content_sha256,
                    publication.publication_token,
                    now,
                    timeline.model_dump_json(),
                    encoded.placeholder_count,
                    *_scope_values(scope),
                    artifact_key,
                    job_id,
                    owner_id,
                    attempt_token,
                    now,
                ),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("aligned media artifact rejected its publication receipt")

    def mark_ready(
        self,
        *,
        scope: AlignedMediaScopeV1,
        job_id: str,
        artifact_key: str,
        owner_id: str,
        attempt_token: str,
        publication: PublishedAlignedMediaV1,
        encoded: EncodedAlignedMediaV1,
        now: datetime,
    ) -> AlignedMediaArtifactV1:
        del encoded
        with self._db(write=True) as cursor:
            cursor.execute(
                f"""
                UPDATE aligned_media.artifacts artifact
                   SET status = 'READY', ready_at = %s, failure_code = NULL,
                       commit_lease_expires_at = %s, version = version + 1
                  FROM aligned_media.jobs job
                 WHERE artifact.organization_id = %s AND artifact.project_id = %s
                   AND artifact.region_code = %s AND artifact.artifact_key = %s
                   AND artifact.status = 'GENERATING'
                   AND artifact.publication_token = %s::uuid
                   AND artifact.artifact_id = job.artifact_id
                   AND job.organization_id = artifact.organization_id
                   AND job.project_id = artifact.project_id
                   AND job.region_code = artifact.region_code
                   AND job.job_id = %s::uuid AND job.status = 'RUNNING'
                   AND job.owner_id = %s AND job.attempt_token = %s::uuid
                   AND job.lease_expires_at > %s
                RETURNING {_prefixed_columns("artifact")}
                """,
                (
                    now,
                    now + timedelta(hours=24),
                    *_scope_values(scope),
                    artifact_key,
                    publication.publication_token,
                    job_id,
                    owner_id,
                    attempt_token,
                    now,
                ),
            )
            row = cursor.fetchone()
            if row is None:
                raise RuntimeError("aligned media READY transition was fenced")
            cursor.execute(
                """
                UPDATE aligned_media.jobs
                   SET status = 'SUCCEEDED', progress = 100, completed_at = %s,
                       error_code = NULL, owner_id = NULL, attempt_token = NULL,
                       lease_expires_at = NULL
                 WHERE organization_id = %s AND project_id = %s AND region_code = %s
                   AND job_id = %s AND status = 'RUNNING' AND owner_id = %s
                   AND attempt_token = %s::uuid
                """,
                (now, *_scope_values(scope), job_id, owner_id, attempt_token),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("aligned media job READY transition was fenced")
            return _artifact(row)

    def discard_publication_receipt(
        self,
        *,
        scope: AlignedMediaScopeV1,
        job_id: str,
        artifact_key: str,
        owner_id: str,
        attempt_token: str,
        publication_token: str,
        now: datetime,
    ) -> None:
        with self._db(write=True) as cursor:
            cursor.execute(
                """
                UPDATE aligned_media.artifacts artifact
                   SET object_prefix = NULL, media_object_key = NULL,
                       object_manifest = '[]'::jsonb, total_bytes = 0, frame_count = 0,
                       duration_seconds = 0, media_width = NULL, media_height = NULL,
                       content_sha256 = NULL, publication_token = NULL,
                       publication_receipt_at = NULL, timeline_json = NULL,
                       placeholder_count = 0, ready_at = NULL,
                       commit_lease_expires_at = NULL, version = version + 1
                  FROM aligned_media.jobs job
                 WHERE artifact.organization_id = %s AND artifact.project_id = %s
                   AND artifact.region_code = %s AND artifact.artifact_key = %s
                   AND artifact.status = 'GENERATING'
                   AND artifact.publication_token = %s::uuid
                   AND artifact.artifact_id = job.artifact_id
                   AND job.organization_id = artifact.organization_id
                   AND job.project_id = artifact.project_id
                   AND job.region_code = artifact.region_code
                   AND job.job_id = %s::uuid AND job.status = 'RUNNING'
                   AND job.owner_id = %s AND job.attempt_token = %s::uuid
                   AND job.lease_expires_at > %s
                """,
                (
                    *_scope_values(scope),
                    artifact_key,
                    publication_token,
                    job_id,
                    owner_id,
                    attempt_token,
                    now,
                ),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("aligned media receipt discard lost its job fence")

    def begin_dataset_commit(
        self,
        *,
        scope: AlignedMediaScopeV1,
        artifact_ids: Sequence[str],
        lease_expires_at: datetime,
        now: datetime,
    ) -> None:
        ids = _artifact_ids(artifact_ids)
        with self._db(write=True) as cursor:
            self._lock_commit_bundle(cursor, scope, ids)
            cursor.execute(
                """
                UPDATE aligned_media.artifacts
                   SET commit_lease_expires_at = CASE
                           WHEN dataset_committed_at IS NULL THEN %s
                           ELSE NULL
                       END,
                       commit_started_at = CASE
                           WHEN dataset_committed_at IS NULL THEN %s
                           ELSE NULL
                       END
                 WHERE organization_id = %s AND project_id = %s AND region_code = %s
                   AND artifact_id = ANY(%s::uuid[]) AND status = 'READY'
                """,
                (lease_expires_at, now, *_scope_values(scope), list(ids)),
            )
            if cursor.rowcount != len(ids):
                raise RuntimeError("aligned media commit lease rejected an incomplete bundle")

    def mark_dataset_committed(
        self,
        *,
        scope: AlignedMediaScopeV1,
        artifact_ids: Sequence[str],
        now: datetime,
    ) -> None:
        ids = _artifact_ids(artifact_ids)
        with self._db(write=True) as cursor:
            self._lock_commit_bundle(cursor, scope, ids)
            cursor.execute(
                """
                UPDATE aligned_media.artifacts
                   SET dataset_committed_at = COALESCE(dataset_committed_at, %s),
                       commit_lease_expires_at = NULL,
                       commit_started_at = NULL,
                       version = CASE
                           WHEN dataset_committed_at IS NULL THEN version + 1
                           ELSE version
                       END
                 WHERE organization_id = %s AND project_id = %s AND region_code = %s
                   AND artifact_id = ANY(%s::uuid[]) AND status = 'READY'
                """,
                (now, *_scope_values(scope), list(ids)),
            )
            if cursor.rowcount != len(ids):
                raise RuntimeError("aligned media commit marker rejected an incomplete bundle")

    @staticmethod
    def _lock_commit_bundle(cursor, scope, ids):
        # UPDATE ... ANY(array) does not promise row-lock order. Concurrent
        # begin/mark calls can otherwise deadlock across two camera artifacts,
        # including already-committed retries. Lock the same UUID order first.
        cursor.execute(
            """SELECT artifact_id FROM aligned_media.artifacts
               WHERE organization_id=%s AND project_id=%s AND region_code=%s
                 AND artifact_id=ANY(%s::uuid[]) AND status='READY'
               ORDER BY artifact_id FOR UPDATE""",
            (*_scope_values(scope), list(ids)),
        )
        if len(cursor.fetchall()) != len(ids):
            raise RuntimeError("aligned media commit lock rejected an incomplete bundle")
