"""PostgreSQL repository and contract re-exports for continuous recordings."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from hc_data_platform.security.audit import canonical_hash

from .asset_models import EpisodeProcessing, EpisodeProcessingStatus, RetryEpisodeCommand
from .internal.repository_contracts import (
    ContinuousRecordingRepository as ContinuousRecordingRepository,
)
from .internal.repository_contracts import (
    _episode_dispatch_event,
    _episode_status_conflict,
    _identity_conflict,
    _not_found,
    _scope_values,
    _version_conflict,
)
from .internal.repository_memory import (
    InMemoryContinuousRecordingRepository as InMemoryContinuousRecordingRepository,
)
from .internal.repository_postgres_reads import _PostgresContinuousRecordingReadMixin
from .models import (
    ContinuousRecording,
    EpisodeSlice,
    RecordingScope,
    RecordingSliceRevision,
    RecordingStatus,
    SliceRevisionStatus,
)
from .quality import (
    discard_failed_recording,
    enqueue_quality,
    prepare_quality_retry,
    quality_request,
    save_quality_state,
)
from .retry import retry_postgres


class PostgresContinuousRecordingRepository(_PostgresContinuousRecordingReadMixin):
    """Durable PostgreSQL adapter under request-selected row-level security."""

    def __init__(self, connection_factory: Callable[[], Any]) -> None:
        self._connection_factory = connection_factory


    def discard_quality(self, scope, recording_id, report_sha256, actor):
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                current = self._get_locked(cursor, scope, recording_id)
                if not current:
                    raise _not_found()
                updated = discard_failed_recording(current, report_sha256, actor)
                save_quality_state(cursor, updated)
            connection.commit()
            return updated
        finally:
            connection.close()


    def retry_quality(self, scope, recording_id, request_id):
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                current = self._get_locked(cursor, scope, recording_id)
                if current is None:
                    raise _not_found()
                _, requested = quality_request(current, request_id)
                cursor.execute(
                    """SELECT 1 FROM core.outbox_events WHERE event_id=%s
                    AND organization_id=%s AND project_id=%s AND region_code=%s""",
                    (requested.event_id, *_scope_values(scope)),
                )
                if cursor.fetchone():
                    return current
                updated, event = prepare_quality_retry(current, request_id)
                if event:
                    save_quality_state(cursor, updated)
                    enqueue_quality(cursor, event)
            connection.commit()
            return updated
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()


    def retry_episode(
        self,
        scope: RecordingScope,
        recording_id: str,
        episode_id: str,
        command: RetryEpisodeCommand,
        *,
        actor_id: str,
        request_id: str,
        discard: bool = False,
    ) -> EpisodeProcessing:
        return retry_postgres(
            self._connection_factory,
            scope,
            recording_id,
            episode_id,
            command,
            actor_id=actor_id,
            request_id=request_id,
            discard=discard,
        )


    def create(
        self, recording: ContinuousRecording, *, actor_id: str, request_id: str
    ) -> ContinuousRecording:
        connection = self._connection_factory()
        event = None
        if recording.status is RecordingStatus.PENDING_QC:
            recording, event = quality_request(recording)
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO ingest.continuous_recordings (
                        organization_id, project_id, region_code, recording_id,
                        upload_session_id, recording_upload_id, rollout_id, data_package_id,
                        collection_task_id, collection_job_id, robot_id, device_id,
                        capture_started_at, capture_ended_at, duration_ns, source_sha256,
                        manifest_fingerprint, video_asset_count, status, current_revision,
                        finalized_revision, resource_version, recording_document,
                        created_at, updated_at
                    ) VALUES (
                        %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s,
                        %s, %s, %s::jsonb, %s, %s
                    )
                    ON CONFLICT (organization_id, project_id, region_code, recording_id)
                    DO NOTHING
                    """,
                    _recording_values(recording),
                )
                existing = self._get_locked(cursor, recording.scope, recording.recording_id)
                if existing is None:
                    raise RuntimeError("PostgreSQL did not return the continuous recording")
                if existing != recording:
                    raise _identity_conflict()
                if event:
                    # Publish the committed upload and its QC request together;
                    # a fast dispatcher must never observe a half-committed input.
                    cursor.execute(
                        """UPDATE ingest.recording_uploads SET status='COMMITTED',
                        upload_document=upload_document || jsonb_build_object(
                            'status','COMMITTED','updated_at',%s::timestamptz), updated_at=%s
                        WHERE organization_id=%s AND project_id=%s AND region_code=%s
                        AND upload_id=%s AND status IN ('READY_TO_COMMIT','COMMITTED')""",
                        (recording.updated_at, recording.updated_at,
                         *_scope_values(recording.scope), recording.recording_upload_id),
                    )
                    if cursor.rowcount != 1:
                        raise _identity_conflict()
                    enqueue_quality(cursor, event)
                self._append_audit(
                    cursor,
                    recording=recording,
                    actor_id=actor_id,
                    request_id=request_id,
                    action="continuous_recording.registered",
                )
            connection.commit()
            return existing
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()


    def reuse_slices(self, scope, recording_id, storage, if_match, *, actor_id, request_id):
        from .slice_reuse import finalize_previous

        with self._connection_factory() as db, db.cursor() as cursor:
            current = self._get_locked(cursor, scope, recording_id)
            if current is None:
                raise _not_found()
            if current.status is RecordingStatus.SLICED:
                # A repeated click or a racing quality worker already finished this recording.
                cursor.execute(
                    """SELECT revision_document FROM ingest.recording_slice_revisions
                       WHERE (organization_id, project_id, region_code, recording_id, revision)
                           = (%s, %s, %s, %s, %s)""",
                    (*_scope_values(scope), recording_id, current.finalized_revision),
                )
                return current, RecordingSliceRevision.model_validate(cursor.fetchone()[0])
            if current.etag != if_match:
                raise _version_conflict(current.etag)
            return finalize_previous(
                cursor, current, storage=storage, actor_id=actor_id, request_id=request_id
            )


    def save_revision(
        self,
        *,
        recording: ContinuousRecording,
        revision: RecordingSliceRevision,
        expected_version: int,
        actor_id: str,
        request_id: str,
    ) -> ContinuousRecording:
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                current = self._get_locked(cursor, recording.scope, recording.recording_id)
                if current is None:
                    raise _not_found()
                if current.current_revision != expected_version:
                    raise _version_conflict(current.etag)
                self.write_revision(
                    cursor,
                    recording=recording,
                    revision=revision,
                    expected_version=expected_version,
                    actor_id=actor_id,
                    request_id=request_id,
                )
            connection.commit()
            return recording
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()


    @classmethod
    def write_revision(
        cls,
        cursor: Any,
        *,
        recording: ContinuousRecording,
        revision: RecordingSliceRevision,
                       expected_version: int, actor_id: str, request_id: str) -> None:
        cursor.execute(
            """
            INSERT INTO ingest.recording_slice_revisions (
                organization_id, project_id, region_code, recording_id,
                revision, status, revision_document, created_by, created_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s)
            """,
            (
                *_scope_values(recording.scope),
                recording.recording_id,
                revision.revision,
                revision.status.value,
                revision.model_dump_json(),
                revision.created_by,
                revision.created_at,
            ),
        )
        for episode in revision.slices:
            cls._insert_episode(cursor, episode)
            if revision.status is SliceRevisionStatus.FINALIZED:
                cls._insert_episode_processing(cursor, episode, revision.created_at)
        cursor.execute(
            """
            UPDATE ingest.continuous_recordings
            SET status = %s, current_revision = %s, finalized_revision = %s,
                resource_version = %s, recording_document = %s::jsonb,
                updated_at = %s
            WHERE organization_id = %s AND project_id = %s AND region_code = %s
              AND recording_id = %s AND current_revision = %s
            """,
            (
                recording.status.value,
                recording.current_revision,
                recording.finalized_revision,
                recording.current_revision + 1,
                recording.model_dump_json(),
                recording.updated_at,
                *_scope_values(recording.scope),
                recording.recording_id,
                expected_version,
            ),
        )
        if cursor.rowcount != 1:
            raise _version_conflict(recording.etag)
        cls._append_audit(
            cursor,
            recording=recording,
            actor_id=actor_id,
            request_id=request_id,
            action=(
                "continuous_recording.slices_finalized"
                if revision.status.value == "FINALIZED"
                else "continuous_recording.slice_draft_saved"
            ),
        )


    def save_episode_processing(
        self,
        episode: EpisodeProcessing,
        *,
        expected_status: EpisodeProcessingStatus,
    ) -> EpisodeProcessing:
        episode = EpisodeProcessing.model_validate(episode.model_dump())
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE ingest.recording_episode_processing
                    SET status = %s, qc_report_id = %s, alignment_attempt_id = %s,
                        dataset_id = %s, dataset_version = %s, lance_version = %s,
                        data_ref = %s::jsonb, collection_version_id = %s,
                        annotation_task_id = %s, aligned_media_camera_count = %s,
                        failure_code = %s, failure_stage = %s,
                        episode_document = %s::jsonb, updated_at = %s
                    WHERE organization_id = %s AND project_id = %s AND region_code = %s
                      AND recording_id = %s AND episode_id = %s AND status = %s
                      AND workflow_id IS NOT DISTINCT FROM %s
                    """,
                    (
                        episode.status.value,
                        episode.qc_report_id,
                        episode.alignment_attempt_id,
                        episode.dataset_id,
                        episode.dataset_version,
                        episode.lance_version,
                        None if episode.data_ref is None else episode.data_ref.model_dump_json(),
                        episode.collection_version_id,
                        episode.annotation_task_id,
                        episode.aligned_media_camera_count,
                        episode.failure_code,
                        episode.failure_stage,
                        episode.model_dump_json(),
                        episode.updated_at,
                        *_scope_values(episode.scope),
                        episode.recording_id,
                        episode.episode_id,
                        expected_status.value,
                        episode.workflow_id,
                    ),
                )
                if cursor.rowcount != 1:
                    cursor.execute(
                        """
                        SELECT status FROM ingest.recording_episode_processing
                        WHERE organization_id = %s AND project_id = %s AND region_code = %s
                          AND recording_id = %s AND episode_id = %s
                        """,
                        (
                            *_scope_values(episode.scope),
                            episode.recording_id,
                            episode.episode_id,
                        ),
                    )
                    row = cursor.fetchone()
                    if row is None:
                        raise _not_found()
                    raise _episode_status_conflict(EpisodeProcessingStatus(row[0]))
            connection.commit()
            return episode
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()


    @staticmethod
    def _insert_episode(cursor: Any, episode: EpisodeSlice) -> None:
        cursor.execute(
            """
            INSERT INTO ingest.recording_episode_slices (
                organization_id, project_id, region_code, recording_id, revision,
                episode_id, ordinal, start_offset_ns, end_offset_ns,
                started_at, ended_at, episode_document
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
            """,
            (
                *_scope_values(episode.scope),
                episode.recording_id,
                episode.revision,
                episode.episode_id,
                episode.ordinal,
                episode.start_offset_ns,
                episode.end_offset_ns,
                episode.started_at,
                episode.ended_at,
                episode.model_dump_json(),
            ),
        )


    @staticmethod
    def _insert_episode_processing(cursor: Any, episode: EpisodeSlice, created_at: object) -> None:
        event = _episode_dispatch_event(episode, created_at)
        processing = EpisodeProcessing(
            scope=episode.scope,
            recording_id=episode.recording_id,
            episode_id=episode.episode_id,
            finalized_revision=episode.revision,
            start_offset_ns=episode.start_offset_ns,
            end_offset_ns=episode.end_offset_ns,
            workflow_id=str(event.payload["workflow_id"]),
            event_id=event.event_id,
            created_at=created_at,
            updated_at=created_at,
        )
        cursor.execute(
            """
            INSERT INTO ingest.recording_episode_processing (
                organization_id, project_id, region_code, recording_id, episode_id,
                finalized_revision, start_offset_ns, end_offset_ns, status,
                workflow_id, event_id, episode_document, created_at, updated_at
            ) VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                %s::jsonb, %s, %s
            )
            """,
            (
                *_scope_values(episode.scope),
                episode.recording_id,
                episode.episode_id,
                episode.revision,
                episode.start_offset_ns,
                episode.end_offset_ns,
                processing.status.value,
                processing.workflow_id,
                processing.event_id,
                processing.model_dump_json(),
                processing.created_at,
                processing.updated_at,
            ),
        )
        cursor.execute(
            """
            INSERT INTO core.outbox_events (
                event_id, organization_id, project_id, region_code, event_type,
                envelope, occurred_at, published_at, publish_attempts, available_at
            ) VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, NULL, 0, %s)
            ON CONFLICT (event_id) DO NOTHING
            """,
            (
                event.event_id,
                episode.scope.organization_id,
                event.project_id,
                event.region_code,
                event.event_type,
                event.model_dump_json(exclude_none=True),
                event.occurred_at,
                event.occurred_at,
            ),
        )
        cursor.execute(
            """
            INSERT INTO ingest.recording_episode_asset_windows (
                organization_id, project_id, region_code, recording_id, episode_id,
                upload_id, asset_id, role, camera_id, media_type, source_sha256,
                start_offset_ns, end_offset_ns, created_at
            )
            SELECT
                a.organization_id, a.project_id, a.region_code, %s, %s,
                a.upload_id, a.asset_id, a.role, a.camera_id, a.media_type,
                a.expected_sha256, %s, %s, %s
            FROM ingest.continuous_recordings AS r
            JOIN ingest.recording_upload_assets AS a
              ON a.organization_id = r.organization_id
             AND a.project_id = r.project_id
             AND a.region_code = r.region_code
             AND a.upload_id = r.recording_upload_id
            WHERE r.organization_id = %s AND r.project_id = %s AND r.region_code = %s
              AND r.recording_id = %s AND a.status = 'COMMITTED'
            """,
            (
                episode.recording_id,
                episode.episode_id,
                episode.start_offset_ns,
                episode.end_offset_ns,
                processing.created_at,
                *_scope_values(episode.scope),
                episode.recording_id,
            ),
        )


    @staticmethod
    def _get_locked(
        cursor: Any,
        scope: RecordingScope,
        recording_id: str,
        *,
        for_update: bool = True,
    ) -> ContinuousRecording | None:
        cursor.execute(
            """
            SELECT recording_document FROM ingest.continuous_recordings
            WHERE organization_id = %s AND project_id = %s AND region_code = %s
              AND recording_id = %s AND superseded_by_processing_id IS NULL
            """
            + (" FOR UPDATE" if for_update else ""),
            (*_scope_values(scope), recording_id),
        )
        row = cursor.fetchone()
        return None if row is None else ContinuousRecording.model_validate(row[0])


    @staticmethod
    def _append_audit(
        cursor: Any,
        *,
        recording: ContinuousRecording,
        actor_id: str,
        request_id: str,
        action: str,
    ) -> None:
        audit_id = str(
            uuid5(
                NAMESPACE_URL,
                f"{recording.scope.organization_id}:{recording.recording_id}:"
                f"{recording.current_revision}:{action}",
            )
        )
        safe_after = {
            "recording_id": recording.recording_id,
            "status": recording.status.value,
            "current_revision": recording.current_revision,
        }
        cursor.execute(
            """
            INSERT INTO core.audit_events (
                audit_id, organization_id, project_id, region_code, actor_id, action,
                resource_type, resource_id, request_id, before_hash,
                after_hash, details, occurred_at
            ) VALUES (%s, %s, %s, %s, %s, %s, 'continuous_recording', %s, %s,
                      NULL, %s, %s::jsonb, %s)
            ON CONFLICT (audit_id) DO NOTHING
            """,
            (
                audit_id,
                recording.scope.organization_id,
                recording.scope.project_id,
                recording.scope.region_code,
                actor_id,
                action,
                recording.recording_id,
                request_id,
                canonical_hash(safe_after),
                json.dumps(safe_after),
                recording.updated_at,
            ),
        )



def _recording_values(recording: ContinuousRecording) -> tuple[object, ...]:
    return (
        *_scope_values(recording.scope),
        recording.recording_id,
        recording.upload_session_id,
        recording.recording_upload_id,
        recording.rollout_id,
        recording.data_package_id,
        recording.collection_task_id,
        recording.collection_job_id,
        recording.robot_id,
        recording.device_id,
        recording.capture_started_at,
        recording.capture_ended_at,
        recording.duration_ns,
        recording.source_sha256,
        recording.manifest_fingerprint,
        recording.video_asset_count,
        recording.status.value,
        recording.current_revision,
        recording.finalized_revision,
        1,
        recording.model_dump_json(),
        recording.created_at,
        recording.updated_at,
    )

