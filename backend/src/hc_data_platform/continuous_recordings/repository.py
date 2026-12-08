from __future__ import annotations

import json
from collections.abc import Callable
from threading import RLock
from typing import Any, Protocol
from uuid import NAMESPACE_URL, uuid5

from hc_data_platform.continuous_recordings.current_qc import CURRENT_EPISODE_QC
from hc_data_platform.core.errors import problem
from hc_data_platform.core.events import DomainEventEnvelope
from hc_data_platform.security.audit import canonical_hash
from hc_data_platform.workflow.models import continuous_episode_workflow_id

from .asset_models import EpisodeProcessing, EpisodeProcessingStatus, RetryEpisodeCommand
from .models import (
    ContinuousRecording,
    EpisodeSlice,
    RecordingQualityEvidence,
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
from .retry import prepare_retry, retry_event_id, retry_postgres


class ContinuousRecordingRepository(Protocol):
    def quality_evidence(
        self, recording: ContinuousRecording
    ) -> RecordingQualityEvidence | None: ...

    def discard_quality(self, scope, recording_id, report_sha256, actor) -> ContinuousRecording: ...

    def retry_quality(self, scope: RecordingScope, recording_id: str, request_id: str
                      ) -> ContinuousRecording: ...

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
    ) -> EpisodeProcessing: ...

    def create(
        self, recording: ContinuousRecording, *, actor_id: str, request_id: str
    ) -> ContinuousRecording: ...

    def get(self, scope: RecordingScope, recording_id: str) -> ContinuousRecording | None: ...

    def get_by_upload_session(
        self, scope: RecordingScope, upload_session_id: str
    ) -> ContinuousRecording | None: ...

    def list(self, scope: RecordingScope) -> tuple[ContinuousRecording, ...]: ...

    def present(
        self, items: tuple[ContinuousRecording, ...]
    ) -> tuple[ContinuousRecording, ...]: ...

    def list_presented(
        self,
        scope: RecordingScope,
        *,
        allowed_tasks: frozenset[str] | None = None,
        status: RecordingStatus | None = None,
        collection_task_id: str | None = None,
        q: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[tuple[ContinuousRecording, ...], int]: ...

    def get_revision(
        self, scope: RecordingScope, recording_id: str, revision: int
    ) -> RecordingSliceRevision | None: ...

    def reusable_slices(self, recording, storage): ...

    def reuse_slices(self, scope, recording_id, storage, if_match, *, actor_id, request_id): ...

    def save_revision(
        self,
        *,
        recording: ContinuousRecording,
        revision: RecordingSliceRevision,
        expected_version: int,
        actor_id: str,
        request_id: str,
    ) -> ContinuousRecording: ...

    def list_episode_qc(self, scope: RecordingScope, recording_id: str) -> tuple: ...

    def list_episode_processing(
        self, scope: RecordingScope, recording_id: str
    ) -> tuple[EpisodeProcessing, ...]: ...

    def get_episode_processing(
        self, scope: RecordingScope, recording_id: str, episode_id: str
    ) -> EpisodeProcessing | None: ...

    def save_episode_processing(
        self,
        episode: EpisodeProcessing,
        *,
        expected_status: EpisodeProcessingStatus,
    ) -> EpisodeProcessing: ...


class InMemoryContinuousRecordingRepository:
    def quality_evidence(self, recording):
        return None

    def discard_quality(self, scope, recording_id, report_sha256, actor):
        with self._lock:
            key = _recording_key(scope, recording_id)
            if key not in self._recordings:
                raise _not_found()
            result = discard_failed_recording(self._recordings[key], report_sha256, actor)
            self._recordings[key] = result
            return result

    def retry_quality(self, scope, recording_id, request_id):
        with self._lock:
            key = _recording_key(scope, recording_id)
            current = self._recordings.get(key)
            if current is None:
                raise _not_found()
            _, requested = quality_request(current, request_id)
            if requested.event_id in self.outbox_events:
                return current
            updated, event = prepare_quality_retry(current, request_id)
            self._recordings[key] = updated
            if event:
                self.outbox_events[event.event_id] = event
            return updated

    def present(self, items: tuple[ContinuousRecording, ...]) -> tuple[ContinuousRecording, ...]:
        return items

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
        del actor_id, request_id
        key = (*_recording_key(scope, recording_id), episode_id)
        event_id = retry_event_id(scope, recording_id, episode_id, command.request_id)
        with self._lock:
            previous = self._episode_processing.get(key)
            if previous is None:
                raise _not_found()
            replay = self._episode_decisions.get(event_id)
            if replay:
                if replay != (command, discard):
                    raise problem(
                        status=409,
                        code="EPISODE_RETRY_REQUEST_REUSED",
                        title="请求编号已使用",
                        detail="请刷新处理结果后重试。",
                    )
                return previous
            episode, event = prepare_retry(previous, command, discard=discard)
            self._episode_processing[key] = episode
            self._episode_decisions[event_id] = (command, discard)
            if not discard:
                self.outbox_events[event_id] = event
            return episode

    def __init__(self) -> None:
        self._recordings: dict[tuple[str, str, str, str], ContinuousRecording] = {}
        self._by_upload: dict[tuple[str, str, str, str], str] = {}
        self._revisions: dict[tuple[str, str, str, str, int], RecordingSliceRevision] = {}
        self._episode_processing: dict[tuple[str, str, str, str, str], EpisodeProcessing] = {}
        self.outbox_events: dict[str, DomainEventEnvelope] = {}
        self._episode_decisions: dict[str, tuple[RetryEpisodeCommand, bool]] = {}
        self._lock = RLock()

    def create(
        self, recording: ContinuousRecording, *, actor_id: str, request_id: str
    ) -> ContinuousRecording:
        del actor_id, request_id
        key = _recording_key(recording.scope, recording.recording_id)
        upload_key = _upload_key(
            recording.scope,
            str(recording.upload_session_id or recording.recording_upload_id),
        )
        with self._lock:
            existing = self._recordings.get(key)
            upload_owner = self._by_upload.get(upload_key)
            if existing is not None:
                if existing != recording:
                    raise _identity_conflict()
                return existing
            if upload_owner is not None and upload_owner != recording.recording_id:
                raise _identity_conflict()
            if recording.status is RecordingStatus.PENDING_QC:
                recording, event = quality_request(recording)
                self.outbox_events[event.event_id] = event
            self._recordings[key] = recording
            self._by_upload[upload_key] = recording.recording_id
            return recording

    def get(self, scope: RecordingScope, recording_id: str) -> ContinuousRecording | None:
        with self._lock:
            return self._recordings.get(_recording_key(scope, recording_id))

    def get_by_upload_session(
        self, scope: RecordingScope, upload_session_id: str
    ) -> ContinuousRecording | None:
        with self._lock:
            recording_id = self._by_upload.get(_upload_key(scope, upload_session_id))
            return (
                None
                if recording_id is None
                else self._recordings[_recording_key(scope, recording_id)]
            )

    def list(self, scope: RecordingScope) -> tuple[ContinuousRecording, ...]:
        with self._lock:
            values = [item for item in self._recordings.values() if item.scope == scope]
        return tuple(
            sorted(
                values,
                key=lambda item: (item.created_at, item.recording_id),
                reverse=True,
            )
        )

    def list_presented(
        self,
        scope: RecordingScope,
        *,
        allowed_tasks: frozenset[str] | None = None,
        status: RecordingStatus | None = None,
        collection_task_id: str | None = None,
        q: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[tuple[ContinuousRecording, ...], int]:
        if allowed_tasks is not None and not allowed_tasks:
            return (), 0
        items = self.list(scope)
        if allowed_tasks is not None:
            items = tuple(item for item in items if item.collection_task_id in allowed_tasks)
        if status is not None:
            items = tuple(item for item in items if item.status == status)
        if collection_task_id is not None:
            items = tuple(item for item in items if item.collection_task_id == collection_task_id)
        needle = q.strip().lower() if q else ""
        if needle:
            items = tuple(
                item
                for item in items
                if any(
                    needle in value.lower()
                    for value in (
                        item.recording_id,
                        item.rollout_id,
                        item.data_package_id,
                        item.collection_task_id,
                        item.robot_id,
                        item.file_name,
                        item.source_file_name,
                        item.robot_name,
                        item.task_code,
                    )
                    if value
                )
            )
        total = len(items)
        end = None if limit is None else offset + limit
        return self.present(items[offset:end]), total

    def get_revision(
        self, scope: RecordingScope, recording_id: str, revision: int
    ) -> RecordingSliceRevision | None:
        with self._lock:
            return self._revisions.get((*_recording_key(scope, recording_id), revision))

    def reusable_slices(self, recording, storage):
        # Raw processing generations are persisted by the MCAP worker.
        return None

    def reuse_slices(self, scope, recording_id, storage, if_match, *, actor_id, request_id):
        return None

    def save_revision(
        self,
        *,
        recording: ContinuousRecording,
        revision: RecordingSliceRevision,
        expected_version: int,
        actor_id: str,
        request_id: str,
    ) -> ContinuousRecording:
        del actor_id, request_id
        key = _recording_key(recording.scope, recording.recording_id)
        revision_key = (*key, revision.revision)
        with self._lock:
            current = self._recordings.get(key)
            if current is None:
                raise _not_found()
            if current.current_revision != expected_version:
                raise _version_conflict(current.etag)
            if revision_key in self._revisions:
                raise _version_conflict(current.etag)
            self._revisions[revision_key] = revision
            if revision.status is SliceRevisionStatus.FINALIZED:
                for episode in revision.slices:
                    event = _episode_dispatch_event(episode, revision.created_at)
                    processing = EpisodeProcessing(
                        scope=episode.scope,
                        recording_id=episode.recording_id,
                        episode_id=episode.episode_id,
                        finalized_revision=episode.revision,
                        start_offset_ns=episode.start_offset_ns,
                        end_offset_ns=episode.end_offset_ns,
                        workflow_id=str(event.payload["workflow_id"]),
                        event_id=event.event_id,
                        created_at=revision.created_at,
                        updated_at=revision.created_at,
                    )
                    self._episode_processing[(*key, episode.episode_id)] = processing
                    self.outbox_events[event.event_id] = event
            self._recordings[key] = recording
            return recording

    def list_episode_qc(self, scope: RecordingScope, recording_id: str) -> tuple:
        return ()

    def list_episode_processing(
        self, scope: RecordingScope, recording_id: str
    ) -> tuple[EpisodeProcessing, ...]:
        prefix = _recording_key(scope, recording_id)
        with self._lock:
            values = [item for key, item in self._episode_processing.items() if key[:4] == prefix]
        return tuple(sorted(values, key=lambda item: (item.start_offset_ns, item.episode_id)))

    def save_episode_processing(
        self,
        episode: EpisodeProcessing,
        *,
        expected_status: EpisodeProcessingStatus,
    ) -> EpisodeProcessing:
        key = (*_recording_key(episode.scope, episode.recording_id), episode.episode_id)
        episode = EpisodeProcessing.model_validate(episode.model_dump())
        with self._lock:
            current = self._episode_processing.get(key)
            if current is None:
                raise _not_found()
            if current.status is not expected_status or current.workflow_id != episode.workflow_id:
                raise _episode_status_conflict(current.status)
            self._episode_processing[key] = episode
            return episode

    def get_episode_processing(
        self, scope: RecordingScope, recording_id: str, episode_id: str
    ) -> EpisodeProcessing | None:
        with self._lock:
            return self._episode_processing.get((*_recording_key(scope, recording_id), episode_id))


class PostgresContinuousRecordingRepository:
    def quality_evidence(self, recording):
        with self._connection_factory() as db, db.cursor() as cursor:
            cursor.execute(
                """SELECT report_document FROM ingest.recording_quality_reports
                   WHERE (organization_id, project_id, region_code, recording_id, report_id)
                       = (%s, %s, %s, %s, %s)""",
                (
                    *_scope_values(recording.scope),
                    recording.recording_id,
                    recording.quality_summary.report_id,
                ),
            )
            row = cursor.fetchone()
        if row is None:
            return None
        document = row[0]
        return RecordingQualityEvidence(
            duplicate_of_recording_id=document.get("duplicate_of_recording_id"),
            original_mcap_sha256=document.get("original_mcap_sha256"),
            findings=[f for f in document["quality_report"]["findings"] if f["severity"] != "info"],
        )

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

    def present(self, items: tuple[ContinuousRecording, ...]) -> tuple[ContinuousRecording, ...]:
        from .presentation import present_recordings

        return present_recordings(self._connection_factory, items)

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

    def __init__(self, connection_factory: Callable[[], Any]) -> None:
        self._connection_factory = connection_factory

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

    def get(self, scope: RecordingScope, recording_id: str) -> ContinuousRecording | None:
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                return self._get_locked(cursor, scope, recording_id, for_update=False)
        finally:
            connection.close()

    def get_by_upload_session(
        self, scope: RecordingScope, upload_session_id: str
    ) -> ContinuousRecording | None:
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT recording_document FROM ingest.continuous_recordings
                    WHERE organization_id = %s AND project_id = %s AND region_code = %s
                      AND upload_session_id = %s AND superseded_by_processing_id IS NULL
                    """,
                    (*_scope_values(scope), upload_session_id),
                )
                row = cursor.fetchone()
                return None if row is None else ContinuousRecording.model_validate(row[0])
        finally:
            connection.close()

    def _query_recording_page(
        self,
        cursor: Any,
        scope: RecordingScope,
        *,
        allowed_tasks: frozenset[str] | None = None,
        status: RecordingStatus | None = None,
        collection_task_id: str | None = None,
        q: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[tuple[ContinuousRecording, ...], int]:
        if allowed_tasks is not None and not allowed_tasks:
            return (), 0
        clauses = [
            "r.organization_id = %s",
            "r.project_id = %s",
            "r.region_code = %s",
            "r.superseded_by_processing_id IS NULL",
        ]
        params: list[object] = [*_scope_values(scope)]
        if allowed_tasks is not None:
            clauses.append("r.collection_task_id = ANY(%s)")
            params.append(sorted(allowed_tasks))
        if status is not None:
            clauses.append("r.status = %s")
            params.append(status.value)
        if collection_task_id is not None:
            clauses.append("r.collection_task_id = %s")
            params.append(collection_task_id)
        needle = q.strip() if q else ""
        if needle:
            escaped = (
                needle.replace("!", "!!")
                .replace("%", "!%")
                .replace("_", "!_")
            )
            like = f"%{escaped}%"
            clauses.append(
                """(
                    r.recording_id ILIKE %s ESCAPE '!'
                    OR r.rollout_id ILIKE %s ESCAPE '!'
                    OR r.data_package_id ILIKE %s ESCAPE '!'
                    OR r.collection_task_id ILIKE %s ESCAPE '!'
                    OR r.robot_id ILIKE %s ESCAPE '!'
                    OR EXISTS (
                        SELECT 1 FROM collection_tasks.collection_tasks t
                        WHERE t.organization_id = r.organization_id
                          AND t.project_id = r.project_id
                          AND t.collection_task_id = r.collection_task_id
                          AND t.upload_region_code = r.region_code
                          AND (
                              t.task_code ILIKE %s ESCAPE '!'
                              OR t.name ILIKE %s ESCAPE '!'
                          )
                    )
                    OR EXISTS (
                        SELECT 1 FROM robotics.robot_assets robot
                        WHERE robot.organization_id = r.organization_id
                          AND robot.robot_id = r.robot_id
                          AND robot.display_name ILIKE %s ESCAPE '!'
                    )
                    OR EXISTS (
                        SELECT 1 FROM ingest.mcap_processing_files m
                        WHERE m.organization_id = r.organization_id
                          AND m.project_id = r.project_id
                          AND m.region_code = r.region_code
                          AND m.recording_id = r.recording_id
                          AND m.source_path ILIKE %s ESCAPE '!'
                    )
                    OR EXISTS (
                        SELECT 1 FROM ingest.recording_upload_assets a
                        WHERE a.organization_id = r.organization_id
                          AND a.project_id = r.project_id
                          AND a.region_code = r.region_code
                          AND a.upload_id = r.recording_upload_id
                          AND lower(a.asset_path) LIKE '%%.mcap'
                          AND a.asset_path ILIKE %s ESCAPE '!'
                    )
                )"""
            )
            params.extend([like] * 10)
        where_sql = " AND ".join(clauses)
        page_sql = f"""
            SELECT r.recording_document, COUNT(*) OVER() AS total_count
            FROM ingest.continuous_recordings r
            WHERE {where_sql}
            ORDER BY r.created_at DESC, r.recording_id DESC
        """
        page_params = list(params)
        if limit is not None:
            page_sql += "\n            LIMIT %s"
            page_params.append(limit)
        if offset > 0:
            page_sql += "\n            OFFSET %s"
            page_params.append(offset)
        cursor.execute(page_sql, tuple(page_params))
        rows = cursor.fetchall()
        page_items = tuple(ContinuousRecording.model_validate(row[0]) for row in rows)
        if rows:
            total = int(rows[0][1])
        elif offset == 0:
            total = 0
        else:
            cursor.execute(
                f"SELECT COUNT(*) FROM ingest.continuous_recordings r WHERE {where_sql}",
                tuple(params),
            )
            count_row = cursor.fetchone()
            total = int(count_row[0]) if count_row else 0
        return page_items, total

    def list(self, scope: RecordingScope) -> tuple[ContinuousRecording, ...]:
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                items, _ = self._query_recording_page(cursor, scope)
                return items
        finally:
            connection.close()

    def list_presented(
        self,
        scope: RecordingScope,
        *,
        allowed_tasks: frozenset[str] | None = None,
        status: RecordingStatus | None = None,
        collection_task_id: str | None = None,
        q: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[tuple[ContinuousRecording, ...], int]:
        from .presentation import present_recordings

        if allowed_tasks is not None and not allowed_tasks:
            return (), 0
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                page_items, total = self._query_recording_page(
                    cursor,
                    scope,
                    allowed_tasks=allowed_tasks,
                    status=status,
                    collection_task_id=collection_task_id,
                    q=q,
                    limit=limit,
                    offset=offset,
                )
                if not page_items:
                    return (), total
                return (
                    present_recordings(self._connection_factory, page_items, cursor=cursor),
                    total,
                )
        finally:
            connection.close()

    def get_revision(
        self, scope: RecordingScope, recording_id: str, revision: int
    ) -> RecordingSliceRevision | None:
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT revision_document FROM ingest.recording_slice_revisions
                    WHERE organization_id = %s AND project_id = %s AND region_code = %s
                      AND recording_id = %s AND revision = %s
                    """,
                    (*_scope_values(scope), recording_id, revision),
                )
                row = cursor.fetchone()
                return None if row is None else RecordingSliceRevision.model_validate(row[0])
        finally:
            connection.close()

    def reusable_slices(self, recording, storage):
        from .slice_reuse import previous_confirmed

        with self._connection_factory() as db, db.cursor() as cursor:
            return previous_confirmed(cursor, recording, storage)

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

    def list_episode_qc(self, scope: RecordingScope, recording_id: str) -> tuple:
        from .asset_models import RecordingEpisodeQc

        with self._connection_factory() as db, db.cursor() as cursor:
            cursor.execute(
                """SELECT q.report_id, q.report_document
                FROM ingest.recording_episode_processing p
                JOIN """ + CURRENT_EPISODE_QC + """ q ON TRUE
                WHERE p.organization_id=%s AND p.project_id=%s AND p.region_code=%s
                  AND p.recording_id=%s ORDER BY p.start_offset_ns,p.episode_id""",
                (*_scope_values(scope), recording_id),
            )
            return tuple(
                RecordingEpisodeQc(
                    episode_id=doc["episode_id"],
                    report_id=report_id,
                    status=doc["status"],
                    finding_codes=doc.get("finding_codes", ()),
                    quality_report=doc["quality_report"],
                    rules=doc.get("rule_evidence", {}).get("rules", ()),
                )
                for report_id, doc in cursor.fetchall()
            )

    def list_episode_processing(
        self, scope: RecordingScope, recording_id: str
    ) -> tuple[EpisodeProcessing, ...]:
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT p.episode_document, e.last_error_code
                    FROM ingest.recording_episode_processing p
                    LEFT JOIN core.outbox_events e
                      ON e.organization_id=p.organization_id AND e.project_id=p.project_id
                     AND e.region_code=p.region_code AND e.event_id=p.event_id
                     AND e.published_at IS NULL AND p.status='PENDING_QC'
                    WHERE p.organization_id = %s AND p.project_id = %s AND p.region_code = %s
                      AND p.recording_id = %s
                    ORDER BY p.start_offset_ns, p.episode_id
                    """,
                    (*_scope_values(scope), recording_id),
                )
                return tuple(
                    EpisodeProcessing.model_validate({**row[0], "dispatch_error_code": row[1]})
                    for row in cursor.fetchall()
                )
        finally:
            connection.close()

    def get_episode_processing(
        self, scope: RecordingScope, recording_id: str, episode_id: str
    ) -> EpisodeProcessing | None:
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT episode_document FROM ingest.recording_episode_processing
                    WHERE organization_id = %s AND project_id = %s AND region_code = %s
                      AND recording_id = %s AND episode_id = %s
                    """,
                    (*_scope_values(scope), recording_id, episode_id),
                )
                row = cursor.fetchone()
                return None if row is None else EpisodeProcessing.model_validate(row[0])
        finally:
            connection.close()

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


def _scope_values(scope: RecordingScope) -> tuple[str, str, str]:
    return scope.organization_id, scope.project_id, scope.region_code


def _recording_key(scope: RecordingScope, recording_id: str) -> tuple[str, str, str, str]:
    return (*_scope_values(scope), recording_id)


def _upload_key(scope: RecordingScope, upload_session_id: str) -> tuple[str, str, str, str]:
    return (*_scope_values(scope), upload_session_id)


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


def _episode_dispatch_event(
    episode: EpisodeSlice,
    occurred_at: object,
) -> DomainEventEnvelope:
    resource_id = f"{episode.recording_id}/{episode.episode_id}"
    stable_workflow_id = continuous_episode_workflow_id(
        episode.scope.organization_id,
        episode.scope.project_id,
        episode.scope.region_code,
        episode.recording_id,
        episode.episode_id,
    )
    event_id = uuid5(
        NAMESPACE_URL,
        ":".join(
            (
                "continuous-recording-episode-workflow/v1",
                episode.scope.organization_id,
                episode.scope.project_id,
                episode.scope.region_code,
                episode.recording_id,
                episode.episode_id,
                str(episode.revision),
            )
        ),
    )
    return DomainEventEnvelope(
        event_id=str(event_id),
        event_type="continuous-recording.episode.workflow.requested.v1",
        aggregate_type="continuous_recording_episode",
        aggregate_id=resource_id,
        organization_id=episode.scope.organization_id,
        project_id=episode.scope.project_id,
        region_code=episode.scope.region_code,
        occurred_at=occurred_at,
        payload={
            "workflow_id": stable_workflow_id,
            "recording_id": episode.recording_id,
            "episode_id": episode.episode_id,
            "finalized_revision": episode.revision,
        },
    )


def _identity_conflict() -> Exception:
    return problem(
        status=409,
        code="CONTINUOUS_RECORDING_IDENTITY_CONFLICT",
        title="Continuous recording identity conflict",
        detail="The upload or recording id already identifies different immutable facts.",
    )


def _not_found() -> Exception:
    return problem(
        status=404,
        code="CONTINUOUS_RECORDING_NOT_FOUND",
        title="Continuous recording not found",
        detail="The continuous recording does not exist in this scope.",
    )


def _version_conflict(etag: str) -> Exception:
    return problem(
        status=412,
        code="CONTINUOUS_RECORDING_VERSION_MISMATCH",
        title="Continuous recording changed",
        detail="Reload the recording before saving another slice revision.",
        details={"expected": etag},
    )


def _episode_status_conflict(status: EpisodeProcessingStatus) -> Exception:
    return problem(
        status=409,
        code="EPISODE_PROCESSING_STATUS_CONFLICT",
        title="Episode processing status changed",
        detail="Reload the Episode before advancing its QC/alignment state.",
        details={"current_status": status.value},
    )
