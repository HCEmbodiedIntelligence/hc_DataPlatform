"""In-memory repository adapter for continuous recordings."""

from __future__ import annotations

from threading import RLock

from hc_data_platform.core.errors import problem
from hc_data_platform.core.events import DomainEventEnvelope

from ..asset_models import EpisodeProcessing, EpisodeProcessingStatus, RetryEpisodeCommand
from ..models import (
    ContinuousRecording,
    RecordingScope,
    RecordingSliceRevision,
    RecordingStatus,
    SliceRevisionStatus,
)
from ..quality import (
    discard_failed_recording,
    prepare_quality_retry,
    quality_request,
)
from ..retry import prepare_retry, retry_event_id
from .repository_contracts import (
    _episode_dispatch_event,
    _episode_status_conflict,
    _identity_conflict,
    _not_found,
    _recording_key,
    _upload_key,
    _version_conflict,
)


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

