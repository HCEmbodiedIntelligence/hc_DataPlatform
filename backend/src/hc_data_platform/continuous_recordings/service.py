"""Continuous recording, slicing revision, and workflow orchestration service."""

from __future__ import annotations

from dataclasses import dataclass
from typing import NoReturn

from hc_data_platform.core.context import select_request_scope
from hc_data_platform.core.errors import problem
from hc_data_platform.ingest.models import (
    ContinuousCaptureSourceV1,
    IngestProcessingMode,
    UploadStatus,
    utc_now,
)
from hc_data_platform.ingest.service import UploadSessionService
from hc_data_platform.object_storage.ports import ObjectStoragePort
from hc_data_platform.security.auth import AuthContext
from hc_data_platform.security.scope import ScopeGuard
from hc_data_platform.verification.ports import DecoderProbe

from .asset_models import (
    EpisodeProcessing,
    EpisodeProcessingPage,
    RetryEpisodeCommand,
)
from .asset_repository import (
    InMemoryRecordingAssetRepository,
    RecordingAssetRepository,
)
from .media.access import _RecordingMediaMixin
from .models import (
    ContinuousRecording,
    ContinuousRecordingEnvelope,
    ContinuousRecordingPage,
    EpisodeSlice,
    ModelSliceProposalMetadata,
    ProposeModelSlicesCommand,
    RecordingScope,
    RecordingSliceRevision,
    RecordingStatus,
    SaveSliceDraftCommand,
    SliceAuthoringMode,
    SliceRevisionEnvelope,
    SliceRevisionStatus,
    absolute_recording_time,
    recording_duration_ns,
    resolve_task_labels,
)
from .pipeline.upload_lifecycle import _RecordingUploadMixin
from .repository import (
    ContinuousRecordingRepository,
    InMemoryContinuousRecordingRepository,
)


@dataclass(frozen=True, slots=True)
class MutationResult:
    envelope: ContinuousRecordingEnvelope | SliceRevisionEnvelope
    replayed: bool = False


class ContinuousRecordingService(_RecordingUploadMixin, _RecordingMediaMixin):
    def retry_episode(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        recording_id: str,
        episode_id: str,
        command: RetryEpisodeCommand,
        actor_id: str,
        request_id: str,
        discard: bool = False,
    ) -> EpisodeProcessing:
        scope = self._authorize(
            auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            capabilities=("upload.manage",),
        )
        self._require_recording(scope, recording_id)
        return self._repository.retry_episode(
            scope,
            recording_id,
            episode_id,
            command,
            actor_id=actor_id,
            request_id=request_id,
            discard=discard,
        )

    def __init__(
        self,
        repository: ContinuousRecordingRepository,
        ingest: UploadSessionService,
        asset_repository: RecordingAssetRepository | None = None,
        storage: ObjectStoragePort | None = None,
        decoder: DecoderProbe | None = None,
        *,
        upload_authorization_ttl_seconds: int = 900,
        preview_authorization_ttl_seconds: int = 900,
    ) -> None:
        if not 1 <= upload_authorization_ttl_seconds <= 3600:
            raise ValueError("upload authorization TTL must be between 1 and 3600 seconds")
        if not 1 <= preview_authorization_ttl_seconds <= 3600:
            raise ValueError("preview authorization TTL must be between 1 and 3600 seconds")
        self._repository = repository
        self._ingest = ingest
        self._assets = asset_repository
        self._storage = storage or ingest.storage
        self._decoder = decoder
        self._upload_ttl = upload_authorization_ttl_seconds
        self._preview_ttl = preview_authorization_ttl_seconds

    @classmethod
    def in_memory(cls, ingest: UploadSessionService) -> ContinuousRecordingService:
        return cls(
            InMemoryContinuousRecordingRepository(),
            ingest,
            InMemoryRecordingAssetRepository(),
            ingest.storage,
        )


    def discard_quality(
        self, *, auth, organization_id, project_id, region_code, recording_id, report_sha256
    ):
        scope = self._authorize(auth, organization_id=organization_id, project_id=project_id,
                                region_code=region_code, capabilities=("quality.discard",))
        return self._envelope(
            self._repository.discard_quality(scope, recording_id, report_sha256, auth.subject_id)
        )

    def retry_quality(self, *, auth, organization_id, project_id, region_code,
                      recording_id, request_id):
        scope = self._authorize(
            auth, organization_id=organization_id, project_id=project_id,
            region_code=region_code, capabilities=("quality.manage",),
        )
        return self._envelope(self._repository.retry_quality(scope, recording_id, request_id))

    def register(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        upload_session_id: str,
        actor_id: str,
        request_id: str,
    ) -> ContinuousRecordingEnvelope:
        scope = self._authorize(
            auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            capabilities=("upload.manage", "role.collector"),
        )
        existing = self._repository.get_by_upload_session(scope, upload_session_id)
        if existing is not None:
            action = auth.resource_action(
                "upload.manage", (existing.collection_task_id,), project_id, organization_id
            )
            auth.require_capability(action, project_id, organization_id)
            return self._envelope(existing)
        session = self._ingest.get_session(upload_session_id)
        if session.project_id != project_id or session.region_code != region_code:
            self._not_found()
        if session.status is not UploadStatus.RAW_COMMITTED:
            raise problem(
                status=409,
                code="CONTINUOUS_RECORDING_UPLOAD_NOT_COMMITTED",
                title="Capture bundle is not committed",
                detail="Complete and commit the whole capture bundle before registering it.",
            )
        preflight = self._ingest.get_manifest_preflight(upload_session_id)
        manifest = preflight.manifest
        action = auth.resource_action(
            "upload.manage", (manifest.task_id,), project_id, organization_id
        )
        auth.require_capability(action, project_id, organization_id)
        source = manifest.source_recording
        if (
            manifest.processing_mode is not IngestProcessingMode.CONTINUOUS_RECORDING
            or not isinstance(source, ContinuousCaptureSourceV1)
        ):
            raise problem(
                status=409,
                code="UPLOAD_IS_NOT_CONTINUOUS_RECORDING",
                title="Upload is not a continuous recording",
                detail=(
                    "The committed Manifest must use CONTINUOUS_RECORDING mode and a "
                    "CONTINUOUS_CAPTURE source."
                ),
            )
        now = utc_now()
        recording = ContinuousRecording(
            scope=scope,
            recording_id=source.recording_id,
            upload_session_id=session.session_id,
            rollout_id=manifest.rollout_id,
            data_package_id=manifest.data_package_id,
            collection_task_id=manifest.task_id,
            collection_job_id=manifest.collection_job_id,
            robot_id=manifest.robot_id,
            device_id=source.device_id,
            capture_started_at=manifest.start_time,
            capture_ended_at=manifest.end_time,
            duration_ns=recording_duration_ns(manifest.start_time, manifest.end_time),
            source_sha256=manifest.sha256,
            manifest_fingerprint=preflight.manifest_fingerprint,
            etag='"v1"',
            created_at=now,
            updated_at=now,
        )
        persisted = self._repository.create(
            recording,
            actor_id=actor_id,
            request_id=request_id,
        )
        return self._envelope(persisted)

    def list(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        status: RecordingStatus | None = None,
        collection_task_id: str | None = None,
        q: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> ContinuousRecordingPage:
        scope = self._authorize(
            auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            capabilities=("upload.read", "role.collector"),
        )
        tasks = auth.readable_upload_tasks(project_id, organization_id)
        if hasattr(self._repository, "list_presented"):
            items, total = self._repository.list_presented(
                scope,
                allowed_tasks=tasks,
                status=status,
                collection_task_id=collection_task_id,
                q=q,
                limit=limit,
                offset=offset,
            )
            return ContinuousRecordingPage(items=items, total=total)
        items = self._repository.list(scope)
        if tasks is not None:
            items = tuple(item for item in items if item.collection_task_id in tasks)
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
                    )
                    if value
                )
            )
        total = len(items)
        end = None if limit is None else offset + limit
        return ContinuousRecordingPage(
            items=self._repository.present(items[offset:end]),
            total=total,
        )

    def get(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        recording_id: str,
    ) -> ContinuousRecordingEnvelope:
        scope = self._authorize(
            auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            capabilities=("upload.read", "role.collector"),
        )
        recording = self._require_recording(scope, recording_id)
        auth.require_upload_read(recording.collection_task_id, project_id, organization_id)
        return self._envelope(recording)

    def save_draft(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        recording_id: str,
        command: SaveSliceDraftCommand,
        if_match: str,
        actor_id: str,
        request_id: str,
    ) -> SliceRevisionEnvelope:
        scope = self._authorize(
            auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            capabilities=("annotation.save",),
        )
        recording = self._require_recording(scope, recording_id)
        if recording.status is RecordingStatus.SLICED:
            raise problem(
                status=409,
                code="CONTINUOUS_RECORDING_ALREADY_SLICED",
                title="Recording slices are finalized",
                detail="Finalized episode slices are immutable.",
            )
        self._require_quality(recording)
        self._require_etag(recording, if_match)
        revision_number = recording.current_revision + 1
        revision = self._build_revision(
            recording,
            revision_number=revision_number,
            status=SliceRevisionStatus.DRAFT,
            inputs=command,
            actor_id=actor_id,
        )
        updated = recording.model_copy(
            update={
                "current_revision": revision_number,
                "etag": f'"v{revision_number + 1}"',
                "updated_at": revision.created_at,
            }
        )
        persisted = self._repository.save_revision(
            recording=updated,
            revision=revision,
            expected_version=recording.current_revision,
            actor_id=actor_id,
            request_id=request_id,
        )
        return SliceRevisionEnvelope(
            recording=self._repository.present((persisted,))[0], revision=revision
        )

    def propose_model_slices(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        recording_id: str,
        command: ProposeModelSlicesCommand,
        if_match: str,
        actor_id: str,
        request_id: str,
    ) -> SliceRevisionEnvelope:
        scope = self._authorize(
            auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            capabilities=("annotation.edit",),
        )
        recording = self._require_recording(scope, recording_id)
        if recording.status is RecordingStatus.SLICED:
            raise problem(
                status=409,
                code="CONTINUOUS_RECORDING_ALREADY_SLICED",
                title="Recording slices are finalized",
                detail="A model cannot replace finalized Episode windows.",
            )
        self._require_quality(recording)
        self._require_etag(recording, if_match)
        revision_number = recording.current_revision + 1
        revision = self._build_revision(
            recording,
            revision_number=revision_number,
            status=SliceRevisionStatus.DRAFT,
            inputs=SaveSliceDraftCommand(slices=command.slices),
            actor_id=actor_id,
            authoring_mode=SliceAuthoringMode.MODEL,
            model=command.model,
        )
        updated = recording.model_copy(
            update={
                "current_revision": revision_number,
                "etag": f'"v{revision_number + 1}"',
                "updated_at": revision.created_at,
            }
        )
        persisted = self._repository.save_revision(
            recording=updated,
            revision=revision,
            expected_version=recording.current_revision,
            actor_id=actor_id,
            request_id=request_id,
        )
        return SliceRevisionEnvelope(
            recording=self._repository.present((persisted,))[0], revision=revision
        )

    def finalize(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        recording_id: str,
        expected_draft_revision: int,
        if_match: str,
        actor_id: str,
        request_id: str,
    ) -> SliceRevisionEnvelope:
        scope = self._authorize(
            auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            capabilities=("annotation.submit",),
        )
        recording = self._require_recording(scope, recording_id)
        if recording.status is RecordingStatus.SLICED:
            finalized = self._repository.get_revision(
                scope, recording.recording_id, recording.finalized_revision or 0
            )
            if finalized is None:
                raise RuntimeError("finalized recording revision is missing")
            return SliceRevisionEnvelope(
                recording=self._repository.present((recording,))[0], revision=finalized
            )
        self._require_quality(recording)
        self._require_etag(recording, if_match)
        if expected_draft_revision == 0:
            reused = self._repository.reuse_slices(
                scope,
                recording_id,
                self._storage,
                if_match,
                actor_id=actor_id,
                request_id=request_id,
            )
            if reused is None:
                raise problem(status=409, code="RECORDING_CONFIRMED_SLICES_UNAVAILABLE",
                              title="没有可沿用的已确认切片",
                              detail="当前录制已有草稿，或没有同一原件和时间轴的已确认切片。")
            updated, revision = reused
            return SliceRevisionEnvelope(
                recording=self._repository.present((updated,))[0], revision=revision
            )
        if expected_draft_revision != recording.current_revision:
            raise problem(
                status=409,
                code="SLICE_DRAFT_REVISION_MISMATCH",
                title="Slice draft revision mismatch",
                detail="Finalize the currently selected draft revision.",
            )
        draft = self._repository.get_revision(scope, recording_id, expected_draft_revision)
        if draft is None or draft.status is not SliceRevisionStatus.DRAFT:
            raise problem(
                status=409,
                code="SLICE_DRAFT_NOT_FOUND",
                title="Slice draft not found",
                detail="Save a slice draft before finalizing episodes.",
            )
        if not draft.slices:
            raise problem(
                status=422,
                code="SLICE_DRAFT_EMPTY",
                title="Slice draft is empty",
                detail="At least one episode interval is required before finalization.",
            )
        revision_number = recording.current_revision + 1
        defaults = self._repository.present((recording,))[0].default_task_labels
        finalized_slices = []
        for item in draft.slices:
            # Old drafts can predate description tags. Freeze their defaults at
            # finalization, preserving edits and intentional clears from slicing.
            labels = resolve_task_labels(item.task_labels, item.task_label, defaults)
            finalized_slices.append(
                item.model_copy(update={
                    "revision": revision_number,
                    "task_labels": labels,
                    "task_label": next(iter(labels), None),
                })
            )
        now = utc_now()
        revision = RecordingSliceRevision(
            scope=scope,
            recording_id=recording_id,
            revision=revision_number,
            status=SliceRevisionStatus.FINALIZED,
            slices=tuple(finalized_slices),
            authoring_mode=draft.authoring_mode,
            model=draft.model,
            created_by=actor_id,
            created_at=now,
        )
        updated = recording.model_copy(
            update={
                "status": RecordingStatus.SLICED,
                "current_revision": revision_number,
                "finalized_revision": revision_number,
                "etag": f'"v{revision_number + 1}"',
                "updated_at": now,
            }
        )
        persisted = self._repository.save_revision(
            recording=updated,
            revision=revision,
            expected_version=recording.current_revision,
            actor_id=actor_id,
            request_id=request_id,
        )
        return SliceRevisionEnvelope(
            recording=self._repository.present((persisted,))[0], revision=revision
        )

    def list_episode_processing(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        recording_id: str,
    ) -> EpisodeProcessingPage:
        scope = self._authorize(
            auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            capabilities=("upload.read", "role.collector"),
        )
        recording = self._require_recording(scope, recording_id)
        auth.require_upload_read(recording.collection_task_id, project_id, organization_id)
        items = self._repository.list_episode_processing(scope, recording_id)
        return EpisodeProcessingPage(
            items=items,
            total=len(items),
            qc_reports=self._repository.list_episode_qc(scope, recording_id),
        )


    def _build_revision(
        self,
        recording: ContinuousRecording,
        *,
        revision_number: int,
        status: SliceRevisionStatus,
        inputs: SaveSliceDraftCommand,
        actor_id: str,
        authoring_mode: SliceAuthoringMode = SliceAuthoringMode.HUMAN,
        model: ModelSliceProposalMetadata | None = None,
    ) -> RecordingSliceRevision:
        if recording.recording_upload_id is not None:
            upload = self._require_asset_repository().get_upload(
                recording.scope, recording.recording_upload_id
            )
            if upload and upload.command.recording_config.recorder_version == "openarm-session/v2":
                from .openarm_grid import frame_at, frame_time

                # Return the snapped boundaries in the saved draft for operator review.
                items = []
                for item in inputs.slices:
                    value = item.model_dump()
                    for key in ("start_offset_ns", "end_offset_ns"):
                        value[key] = min(recording.duration_ns, frame_time(frame_at(value[key])))
                    items.append(value)
                try:
                    inputs = SaveSliceDraftCommand.model_validate({"slices": items})
                except ValueError as error:
                    raise problem(
                        status=422,
                        code="OPENARM_SLICE_FRAME_BOUNDARIES_INVALID",
                        title="Slices must contain distinct complete frames",
                        detail=(
                            "Adjust the boundaries and save again; "
                            "OpenArm slices snap to 30 Hz frames."
                        ),
                    ) from error
        ordered = sorted(
            inputs.slices,
            key=lambda item: (item.start_offset_ns, item.end_offset_ns, item.episode_id),
        )
        if ordered and ordered[-1].end_offset_ns > recording.duration_ns:
            raise problem(
                status=422,
                code="EPISODE_SLICE_OUT_OF_RANGE",
                title="Episode slice is outside the recording",
                detail="Every episode interval must be contained in the uploaded capture range.",
            )
        defaults = self._repository.present((recording,))[0].default_task_labels
        labels_by_episode = {
            item.episode_id: resolve_task_labels(item.task_labels, item.task_label, defaults)
            for item in ordered
        }
        slices = tuple(
            EpisodeSlice(
                scope=recording.scope,
                recording_id=recording.recording_id,
                revision=revision_number,
                ordinal=ordinal,
                episode_id=item.episode_id,
                start_offset_ns=item.start_offset_ns,
                end_offset_ns=item.end_offset_ns,
                started_at=absolute_recording_time(
                    recording.capture_started_at, item.start_offset_ns
                ),
                ended_at=absolute_recording_time(recording.capture_started_at, item.end_offset_ns),
                title=item.title,
                task_label=next(iter(labels_by_episode[item.episode_id]), None),
                task_labels=labels_by_episode[item.episode_id],
                notes=item.notes,
                source_sha256=recording.source_sha256,
                source_upload_session_id=recording.upload_session_id,
                source_recording_upload_id=recording.recording_upload_id,
            )
            for ordinal, item in enumerate(ordered)
        )
        return RecordingSliceRevision(
            scope=recording.scope,
            recording_id=recording.recording_id,
            revision=revision_number,
            status=status,
            slices=slices,
            authoring_mode=authoring_mode,
            model=model,
            created_by=actor_id,
        )

    def _envelope(self, recording: ContinuousRecording) -> ContinuousRecordingEnvelope:
        revision = (
            None
            if recording.current_revision == 0
            else self._repository.get_revision(
                recording.scope, recording.recording_id, recording.current_revision
            )
        )
        from .slice_reuse import eligible

        return ContinuousRecordingEnvelope(
            data=self._repository.present((recording,))[0],
            quality_evidence=self._repository.quality_evidence(recording)
            if recording.quality_summary and recording.quality_summary.status == "REJECT" else None,
            current_slice_revision=revision,
            reusable_slices=self._repository.reusable_slices(recording, self._storage)
            if eligible(recording) else None,
        )

    def _require_recording(self, scope: RecordingScope, recording_id: str) -> ContinuousRecording:
        recording = self._repository.get(scope, recording_id)
        if recording is None:
            self._not_found()
        return recording


    @staticmethod
    def _require_quality(recording: ContinuousRecording) -> None:
        if recording.ingest_mode == "WHOLE_RECORDING":
            raise problem(
                status=409, code="RECORDING_INGEST_FIRST",
                title="整段录制自动入库",
                detail="请等待整段入库完成，再进入切片与标注工作台划分区间。",
            )
        if recording.status is not RecordingStatus.READY_FOR_SLICING:
            raise problem(
                status=409,
                code="RECORDING_QUALITY_NOT_PASSED",
                title="录制尚未通过质检",
                detail="上传完成后会自动检查整段录制，通过后才能创建和提交切片。",
            )

    @staticmethod
    def _require_etag(recording: ContinuousRecording, if_match: str) -> None:
        if if_match != recording.etag:
            raise problem(
                status=412,
                code="CONTINUOUS_RECORDING_VERSION_MISMATCH",
                title="Continuous recording changed",
                detail="Reload the recording before editing its slice draft.",
                details={"expected": recording.etag},
            )

    @staticmethod
    def _authorize(
        auth: AuthContext,
        *,
        organization_id: str,
        project_id: str,
        region_code: str,
        capabilities: tuple[str, ...],
    ) -> RecordingScope:
        ScopeGuard.require(auth, project_id, region_code, organization_id)
        select_request_scope(project_id, region_code, organization_id=organization_id)
        granted = auth.effective_capabilities(project_id, organization_id)
        if not auth.is_platform_admin and not granted.intersection(capabilities):
            raise problem(
                status=403,
                code="CAPABILITY_REQUIRED",
                title="Insufficient capability",
                detail=(
                    "The current project scope requires one of: " + ", ".join(capabilities) + "."
                ),
            )
        return RecordingScope(
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )

    @staticmethod
    def _not_found() -> NoReturn:
        raise problem(
            status=404,
            code="CONTINUOUS_RECORDING_NOT_FOUND",
            title="Continuous recording not found",
            detail="The continuous recording does not exist in this scope.",
        )

