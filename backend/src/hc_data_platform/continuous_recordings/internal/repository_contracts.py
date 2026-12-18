"""Repository protocol and domain-conflict helpers for continuous recordings."""

from __future__ import annotations

from typing import Protocol
from uuid import NAMESPACE_URL, uuid5

from hc_data_platform.core.errors import problem
from hc_data_platform.core.events import DomainEventEnvelope
from hc_data_platform.workflow.models import continuous_episode_workflow_id

from ..asset_models import EpisodeProcessing, EpisodeProcessingStatus, RetryEpisodeCommand
from ..models import (
    ContinuousRecording,
    EpisodeSlice,
    RecordingQualityEvidence,
    RecordingScope,
    RecordingSliceRevision,
    RecordingStatus,
)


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



def _scope_values(scope: RecordingScope) -> tuple[str, str, str]:
    return scope.organization_id, scope.project_id, scope.region_code



def _recording_key(scope: RecordingScope, recording_id: str) -> tuple[str, str, str, str]:
    return (*_scope_values(scope), recording_id)



def _upload_key(scope: RecordingScope, upload_session_id: str) -> tuple[str, str, str, str]:
    return (*_scope_values(scope), upload_session_id)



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

