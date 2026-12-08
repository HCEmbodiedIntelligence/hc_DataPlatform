from __future__ import annotations

import hashlib
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath
from typing import NoReturn
from uuid import UUID, uuid4, uuid5

from hc_data_platform.core.context import select_request_scope
from hc_data_platform.core.errors import problem
from hc_data_platform.ingest.models import (
    ContinuousCaptureSourceV1,
    IngestProcessingMode,
    PartAuthorization,
    UploadStatus,
    utc_now,
)
from hc_data_platform.ingest.service import UploadSessionService
from hc_data_platform.object_storage.ports import ObjectStoragePort
from hc_data_platform.security.audit import canonical_hash
from hc_data_platform.security.auth import AuthContext
from hc_data_platform.security.scope import ScopeGuard
from hc_data_platform.verification.ports import DecoderProbe

from .asset_models import (
    AuthorizeRecordingAssetPartsCommand,
    CompleteRecordingAssetCommand,
    CreateRecordingUploadCommand,
    EpisodeProcessing,
    EpisodeProcessingPage,
    EpisodeVideoSource,
    EpisodeVideoSourceEnvelope,
    RecordingAsset,
    RecordingAssetPartGrant,
    RecordingAssetRole,
    RecordingAssetStatus,
    RecordingAssetSummary,
    RecordingAssetUploadGrant,
    RecordingSensorSample,
    RecordingSensorWindow,
    RecordingUpload,
    RecordingUploadEnvelope,
    RecordingUploadGrant,
    RecordingUploadStatus,
    RecordingVideoSource,
    RecordingVideoSourceEnvelope,
    RetryEpisodeCommand,
    SensorTimestampMode,
)
from .asset_repository import (
    InMemoryRecordingAssetRepository,
    RecordingAssetRepository,
)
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
from .previews import is_depth, read_preview
from .raw_sensor import (
    DecodedSensorSample,
    RangeReadableObjectStorage,
    RawSensorReadError,
    read_sensor_asset_window,
)
from .repository import (
    ContinuousRecordingRepository,
    InMemoryContinuousRecordingRepository,
)


@dataclass(frozen=True, slots=True)
class MutationResult:
    envelope: ContinuousRecordingEnvelope | SliceRevisionEnvelope
    replayed: bool = False


class ContinuousRecordingService:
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

    def _authorize_upload(self, auth, org, project, region, upload_id):
        ScopeGuard.require(auth, project, region, org)
        select_request_scope(project, region, organization_id=org)
        scope = RecordingScope(organization_id=org, project_id=project, region_code=region)
        upload = self._require_asset_repository().get_upload(scope, upload_id)
        if upload is None:
            self._upload_not_found()
        action = auth.resource_action(
            "upload.manage", (upload.command.collection_task_id,), project, org
        )
        auth.require_capability(action, project, org)
        return scope

    def begin_upload(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        command: CreateRecordingUploadCommand,
        actor_id: str,
    ) -> RecordingUploadGrant:
        scope = self._authorize(
            auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            capabilities=("upload.manage", f"upload.manage/{command.collection_task_id}"),
        )
        repository = self._require_asset_repository()
        manifest_sha256 = canonical_hash(command.model_dump(mode="json"))
        existing = repository.get_upload_by_recording(scope, command.recording_id)
        if existing is not None:
            if existing.manifest_sha256 != manifest_sha256:
                raise problem(
                    status=409,
                    code="RECORDING_UPLOAD_MANIFEST_CHANGED",
                    title="Recording upload manifest changed",
                    detail="A recording id cannot be reused for different immutable assets.",
                )
            return self._upload_grant(existing, repository.list_assets(scope, existing.upload_id))

        upload_id = uuid4()
        now = utc_now()
        upload = RecordingUpload(
            scope=scope,
            upload_id=upload_id,
            command=command,
            manifest_sha256=manifest_sha256,
            created_by=actor_id,
            created_at=now,
            updated_at=now,
        )
        assets: list[RecordingAsset] = []
        try:
            for manifest in command.assets:
                asset_id = uuid5(upload_id, manifest.path)
                object_key = _recording_asset_key(
                    scope, command.recording_id, asset_id, manifest.path
                )
                if self._storage.head(object_key) is not None:
                    raise problem(
                        status=409,
                        code="RECORDING_ASSET_ALREADY_EXISTS",
                        title="Recording asset already exists",
                        detail="The immutable Raw object key is already occupied.",
                    )
                multipart_upload_id = self._storage.create_multipart(object_key)
                assets.append(
                    RecordingAsset(
                        scope=scope,
                        upload_id=upload_id,
                        asset_id=asset_id,
                        manifest=manifest,
                        object_key=object_key,
                        multipart_upload_id=multipart_upload_id,
                    )
                )
            persisted = repository.create_upload(upload, tuple(assets))
        except Exception:
            for asset in assets:
                self._storage.abort_multipart(asset.object_key, asset.multipart_upload_id)
            raise
        return self._upload_grant(persisted, tuple(assets))

    def get_upload(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        upload_id: UUID,
    ) -> RecordingUploadEnvelope:
        scope = self._authorize(
            auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            capabilities=("upload.read", "role.collector"),
        )
        repository = self._require_asset_repository()
        upload = repository.get_upload(scope, upload_id)
        if upload is None:
            self._upload_not_found()
        auth.require_upload_read(upload.command.collection_task_id, project_id, organization_id)
        return RecordingUploadEnvelope(
            upload=upload,
            assets=tuple(
                _asset_summary(asset) for asset in repository.list_assets(scope, upload_id)
            ),
        )

    def authorize_asset_parts(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        upload_id: UUID,
        asset_id: UUID,
        command: AuthorizeRecordingAssetPartsCommand,
    ) -> RecordingAssetPartGrant:
        scope = self._authorize_upload(auth, organization_id, project_id, region_code, upload_id)
        asset = self._require_asset(scope, upload_id, asset_id)
        if asset.status is not RecordingAssetStatus.UPLOADING:
            raise problem(
                status=409,
                code="RECORDING_ASSET_NOT_UPLOADING",
                title="Recording asset is not uploading",
                detail="Part authorizations are issued only for active uploads.",
            )
        if max(command.part_numbers) > asset.manifest.part_count:
            raise problem(
                status=422,
                code="RECORDING_ASSET_PART_OUT_OF_RANGE",
                title="Recording asset part is out of range",
                detail="A requested part exceeds the declared part_count.",
            )
        return RecordingAssetPartGrant(
            asset_id=asset.asset_id,
            parts=self._part_authorizations(asset, command.part_numbers),
        )

    def complete_asset(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        upload_id: UUID,
        asset_id: UUID,
        command: CompleteRecordingAssetCommand,
    ) -> RecordingUploadEnvelope:
        scope = self._authorize_upload(auth, organization_id, project_id, region_code, upload_id)
        repository = self._require_asset_repository()
        upload = repository.get_upload(scope, upload_id)
        if upload is None:
            self._upload_not_found()
        asset = self._require_asset(scope, upload_id, asset_id)
        if asset.status is RecordingAssetStatus.COMMITTED:
            return self.get_upload(
                auth=auth,
                organization_id=organization_id,
                project_id=project_id,
                region_code=region_code,
                upload_id=upload_id,
            )
        expected_numbers = tuple(range(1, asset.manifest.part_count + 1))
        supplied_numbers = tuple(part.part_number for part in command.parts)
        if supplied_numbers != expected_numbers:
            raise problem(
                status=409,
                code="RECORDING_ASSET_PART_SET_INCOMPLETE",
                title="Recording asset part set is incomplete",
                detail="Complete the asset with every declared part in ascending order.",
            )
        metadata = self._storage.complete_multipart(
            asset.object_key,
            asset.multipart_upload_id,
            command.parts,
        )
        digest = hashlib.sha256()
        for chunk in self._storage.read_chunks(asset.object_key):
            digest.update(chunk)
        failure_code: str | None = None
        if metadata.size != asset.manifest.size:
            failure_code = "SIZE_MISMATCH"
        elif (
            asset.manifest.crc64 is not None
            and metadata.crc64 is not None
            and metadata.crc64 != asset.manifest.crc64
        ):
            failure_code = "CRC64_MISMATCH"
        elif digest.hexdigest() != asset.manifest.sha256:
            failure_code = "SHA256_MISMATCH"
        now = utc_now()
        if failure_code is not None:
            repository.save_asset(
                asset.model_copy(
                    update={
                        "status": RecordingAssetStatus.FAILED,
                        "object_etag": metadata.etag,
                        "failure_code": failure_code,
                    }
                )
            )
            repository.save_upload(
                upload.model_copy(
                    update={"status": RecordingUploadStatus.FAILED, "updated_at": now}
                )
            )
            raise problem(
                status=422,
                code=f"RECORDING_ASSET_{failure_code}",
                title="Recording asset integrity verification failed",
                detail="The completed OSS object does not match its immutable manifest.",
            )
        repository.save_asset(
            asset.model_copy(
                update={
                    "status": RecordingAssetStatus.COMMITTED,
                    "object_etag": metadata.etag,
                    "committed_at": now,
                }
            )
        )
        assets = repository.list_assets(scope, upload_id)
        if all(item.status is RecordingAssetStatus.COMMITTED for item in assets):
            upload = repository.save_upload(
                upload.model_copy(
                    update={"status": RecordingUploadStatus.READY_TO_COMMIT, "updated_at": now}
                )
            )
        return RecordingUploadEnvelope(
            upload=upload,
            assets=tuple(_asset_summary(item) for item in assets),
        )

    def commit_upload(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        upload_id: UUID,
        actor_id: str,
        request_id: str,
    ) -> ContinuousRecordingEnvelope:
        scope = self._authorize_upload(auth, organization_id, project_id, region_code, upload_id)
        asset_repository = self._require_asset_repository()
        upload = asset_repository.get_upload(scope, upload_id)
        if upload is None:
            self._upload_not_found()
        existing = self._repository.get(scope, upload.command.recording_id)
        if existing is not None:
            if existing.recording_upload_id != upload_id:
                raise problem(
                    status=409,
                    code="CONTINUOUS_RECORDING_IDENTITY_CONFLICT",
                    title="Continuous recording identity conflict",
                    detail="The recording id is already bound to another source upload.",
                )
            if upload.status is not RecordingUploadStatus.COMMITTED:
                asset_repository.save_upload(
                    upload.model_copy(
                        update={
                            "status": RecordingUploadStatus.COMMITTED,
                            "updated_at": utc_now(),
                        }
                    )
                )
            return self._envelope(existing)
        assets = asset_repository.list_assets(scope, upload_id)
        if upload.status is not RecordingUploadStatus.READY_TO_COMMIT or not all(
            asset.status is RecordingAssetStatus.COMMITTED for asset in assets
        ):
            raise problem(
                status=409,
                code="RECORDING_UPLOAD_ASSETS_NOT_COMMITTED",
                title="Recording upload is incomplete",
                detail="Every video, sensor, and configuration asset must pass verification.",
            )
        command = upload.command
        now = utc_now()
        recording = ContinuousRecording(
            schema_version="continuous-recording/v2",
            status=RecordingStatus.PENDING_QC,
            ingest_mode="WHOLE_RECORDING",
            scope=scope,
            recording_id=command.recording_id,
            recording_upload_id=upload_id,
            rollout_id=command.rollout_id,
            data_package_id=command.data_package_id,
            collection_task_id=command.collection_task_id,
            collection_job_id=command.collection_job_id,
            robot_id=command.robot_id,
            device_id=command.device_id,
            capture_started_at=command.capture_started_at,
            capture_ended_at=command.capture_ended_at,
            duration_ns=recording_duration_ns(command.capture_started_at, command.capture_ended_at),
            source_sha256=canonical_hash(
                [
                    {"asset_id": str(asset.asset_id), "sha256": asset.manifest.sha256}
                    for asset in assets
                ]
            ),
            manifest_fingerprint=upload.manifest_sha256,
            video_asset_count=sum(
                asset.manifest.role is RecordingAssetRole.RAW_VIDEO for asset in assets
            ),
            etag='"v1"',
            created_at=now,
            updated_at=now,
        )
        persisted = self._repository.create(
            recording,
            actor_id=actor_id,
            request_id=request_id,
        )
        asset_repository.save_upload(
            upload.model_copy(update={"status": RecordingUploadStatus.COMMITTED, "updated_at": now})
        )
        return self._envelope(persisted)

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

    def authorize_episode_videos(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        recording_id: str,
        episode_id: str,
    ) -> EpisodeVideoSourceEnvelope:
        scope = self._authorize(
            auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            capabilities=("upload.read", "role.collector"),
        )
        recording = self._require_recording(scope, recording_id)
        auth.require_upload_read(recording.collection_task_id, project_id, organization_id)
        if recording.recording_upload_id is None or recording.finalized_revision is None:
            raise problem(
                status=409,
                code="ORIGINAL_VIDEO_PREVIEW_UNAVAILABLE",
                title="Original video preview is unavailable",
                detail=(
                    "Direct time-window preview requires a finalized v2 multi-object recording."
                ),
            )
        revision = self._repository.get_revision(scope, recording_id, recording.finalized_revision)
        episode = (
            None
            if revision is None
            else next((item for item in revision.slices if item.episode_id == episode_id), None)
        )
        if episode is None:
            raise problem(
                status=404,
                code="RECORDING_EPISODE_NOT_FOUND",
                title="Recording Episode not found",
                detail="The finalized recording does not contain this Episode.",
            )
        asset_repository = self._require_asset_repository()
        upload = asset_repository.get_upload(scope, recording.recording_upload_id)
        if upload is None:
            self._upload_not_found()
        cameras = {camera.camera_id: camera for camera in upload.command.recording_config.cameras}
        expires_at = utc_now() + timedelta(seconds=self._preview_ttl)
        assets = asset_repository.list_assets(scope, recording.recording_upload_id)
        sources = tuple(
            EpisodeVideoSource(
                recording_id=recording_id,
                episode_id=episode.episode_id,
                asset_id=asset.asset_id,
                camera_id=asset.manifest.camera_id or "missing-camera",
                **self._video_media(
                    upload, asset, assets, cameras[asset.manifest.camera_id or ""], episode=True
                ),
                start_offset_ns=episode.start_offset_ns,
                end_offset_ns=episode.end_offset_ns,
                fps=cameras[asset.manifest.camera_id or ""].fps,
                expires_at=expires_at,
            )
            for asset in assets
            if asset.manifest.role is RecordingAssetRole.RAW_VIDEO
            and asset.status is RecordingAssetStatus.COMMITTED
        )
        if not sources and upload.command.recording_config.collection_mode != "JOINT_ONLY":
            raise problem(
                status=409,
                code="RECORDING_VIDEO_ASSETS_MISSING",
                title="Recording video assets are missing",
                detail="No committed original video can be authorized for this Episode.",
            )
        return EpisodeVideoSourceEnvelope(sources=sources)

    def authorize_recording_videos(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        recording_id: str,
        original_rgb: bool = False,
    ) -> RecordingVideoSourceEnvelope:
        """Authorize original videos before Episodes exist; never materializes a preview."""
        scope = self._authorize(
            auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            capabilities=("upload.read", "role.collector"),
        )
        recording = self._require_recording(scope, recording_id)
        auth.require_upload_read(recording.collection_task_id, project_id, organization_id)
        if recording.recording_upload_id is None:
            raise problem(
                status=409,
                code="ORIGINAL_VIDEO_PREVIEW_UNAVAILABLE",
                title="Original video preview is unavailable",
                detail="The slice editor requires a v2 multi-object recording.",
            )
        asset_repository = self._require_asset_repository()
        upload = asset_repository.get_upload(scope, recording.recording_upload_id)
        if upload is None:
            self._upload_not_found()
        cameras = {camera.camera_id: camera for camera in upload.command.recording_config.cameras}
        expires_at = utc_now() + timedelta(seconds=self._preview_ttl)
        assets = asset_repository.list_assets(scope, recording.recording_upload_id)
        sources = tuple(
            RecordingVideoSource(
                recording_id=recording_id,
                asset_id=asset.asset_id,
                camera_id=asset.manifest.camera_id or "missing-camera",
                **self._video_media(
                    upload,
                    asset,
                    assets,
                    cameras[asset.manifest.camera_id or ""],
                    original_rgb=original_rgb,
                ),
                duration_ns=recording.duration_ns,
                fps=cameras[asset.manifest.camera_id or ""].fps,
                expires_at=expires_at,
            )
            for asset in assets
            if asset.manifest.role is RecordingAssetRole.RAW_VIDEO
            and asset.status is RecordingAssetStatus.COMMITTED
            and (not original_rgb or not is_depth(cameras[asset.manifest.camera_id or ""]))
        )
        if (
            not original_rgb
            and not sources
            and upload.command.recording_config.collection_mode != "JOINT_ONLY"
        ):
            raise problem(
                status=409,
                code="RECORDING_VIDEO_ASSETS_MISSING",
                title="Recording video assets are missing",
                detail="No committed original video can be authorized for this recording.",
            )
        return RecordingVideoSourceEnvelope(sources=sources)

    def _committed_episode_video_fallback(self, upload, camera) -> str | None:
        connections = getattr(self._assets, "_connection_factory", None)
        if connections is None:
            return None
        from hc_data_platform.data_formats.feature_names import feature_names
        from hc_data_platform.data_formats.lerobot_layout import VIDEO_PATH

        all_cams = sorted(c.modality_key for c in upload.command.recording_config.cameras)
        feature = feature_names(all_cams or [camera.modality_key]).get(camera.modality_key)
        if not feature:
            return None
        with connections() as db:
            rows = db.execute(
                """SELECT e.status, e.data_ref
                   FROM ingest.recording_episode_processing e
                   WHERE e.organization_id=%s AND e.project_id=%s AND e.region_code=%s
                     AND e.recording_id=%s""",
                (
                    upload.scope.organization_id,
                    upload.scope.project_id,
                    upload.scope.region_code,
                    upload.command.recording_id,
                ),
            ).fetchall()
        if len(rows) != 1 or rows[0][0] != "READY" or not rows[0][1]:
            return None
        prefix = rows[0][1].get("package_prefix")
        if not prefix:
            return None
        candidate = f"{prefix}/{VIDEO_PATH.format(video_key=feature, chunk_index=0, file_index=0)}"
        return candidate if self._storage.head(candidate) is not None else None

    def _video_media(self, upload, asset, assets, camera, *, episode=False, original_rgb=False):
        depth = is_depth(camera)
        selected_preview = not original_rgb and any(
            a.manifest.path == "source/frames.jsonl" for a in assets
        )
        preview = (
            read_preview(self._storage, upload, asset, assets)
            if depth or selected_preview
            else None
        )
        if (depth or selected_preview) and preview is None:
            from .preview_cache import restore_preview
            restore_preview(self._storage, upload, asset, assets,
                getattr(self._assets, "_connection_factory", None))
            preview = read_preview(self._storage, upload, asset, assets)
        selected_preview = selected_preview and preview is not None
        if depth and preview is None:
            # Historical recording views stay available until a versioned
            # selected preview is published. They retain their original label.
            preview = read_preview(self._storage, upload, asset, assets, selected=False)
        playback = preview
        if playback is None and not depth:
            from .preview_cache import cache_original_video
            playback = cache_original_video(
                self._storage,
                upload,
                asset,
                assets,
                getattr(self._assets, "_connection_factory", None),
            )
            if playback is None and self._storage.head(asset.object_key) is None:
                playback = self._committed_episode_video_fallback(upload, camera)
        return {
            "modality": "depth" if depth else "rgb",
            "preview_status": "UNAVAILABLE" if depth and not preview else "READY",
            "media_type": "video/mp4" if (preview or playback) else asset.manifest.media_type,
            "source_url": self._storage.presign_read(
                playback or asset.object_key, self._preview_ttl
            ),
            "codec": "h264" if preview else camera.codec,
            "materialization": (
                ("PROCESSED_PREVIEW_TIME_WINDOW" if episode else "PROCESSED_PREVIEW")
                if selected_preview
                else ("DEPTH_PREVIEW_TIME_WINDOW" if episode else "DEPTH_PREVIEW")
            )
            if preview
            else ("ORIGINAL_VIDEO_TIME_WINDOW" if episode else "ORIGINAL_RECORDING"),
        }

    def read_recording_sensor_window(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        recording_id: str,
        topic: str | None,
        start_offset_ns: int,
        end_offset_ns: int,
        maximum_samples: int,
    ) -> RecordingSensorWindow:
        """Read original SENSOR_DATA on the recording clock before Episodes exist."""

        scope = self._authorize(
            auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            capabilities=("upload.read", "role.collector"),
        )
        recording = self._require_recording(scope, recording_id)
        auth.require_upload_read(recording.collection_task_id, project_id, organization_id)
        if recording.recording_upload_id is None:
            raise problem(
                status=409,
                code="RAW_SENSOR_WINDOW_UNAVAILABLE",
                title="Raw sensor window is unavailable",
                detail="Raw sensor playback requires a v2 multi-object recording.",
            )
        if (
            start_offset_ns < 0
            or end_offset_ns <= start_offset_ns
            or end_offset_ns > recording.duration_ns
        ):
            raise problem(
                status=422,
                code="RAW_SENSOR_WINDOW_INVALID",
                title="Raw sensor window is invalid",
                detail="The requested half-open window must stay inside the recording.",
            )
        if end_offset_ns - start_offset_ns > 30_000_000_000:
            raise problem(
                status=422,
                code="RAW_SENSOR_WINDOW_TOO_LARGE",
                title="Raw sensor window is too large",
                detail="One raw sensor request may cover at most 30 seconds.",
            )
        if not 1 <= maximum_samples <= 10_000:
            raise problem(
                status=422,
                code="RAW_SENSOR_SAMPLE_LIMIT_INVALID",
                title="Raw sensor sample limit is invalid",
                detail="maximum_samples must be between 1 and 10000.",
            )
        asset_repository = self._require_asset_repository()
        upload = asset_repository.get_upload(scope, recording.recording_upload_id)
        if upload is None:
            self._upload_not_found()
        resolved_topic, timestamp_mode = self._resolve_sensor_topic(upload, topic)
        if self._decoder is None or not isinstance(self._storage, RangeReadableObjectStorage):
            raise problem(
                status=503,
                code="RAW_SENSOR_READER_NOT_CONFIGURED",
                title="Raw sensor reader is not configured",
                detail="The API runtime has no indexed MCAP reader or decoder.",
            )
        assets = tuple(
            asset
            for asset in asset_repository.list_assets(scope, recording.recording_upload_id)
            if asset.manifest.role is RecordingAssetRole.SENSOR_DATA
            and asset.status is RecordingAssetStatus.COMMITTED
            and (
                "mcap" in asset.manifest.media_type.casefold()
                or asset.manifest.path.casefold().endswith(".mcap")
            )
        )
        if not assets:
            raise problem(
                status=409,
                code="RAW_SENSOR_ASSETS_MISSING",
                title="Raw sensor assets are missing",
                detail="No committed MCAP SENSOR_DATA asset is available for this recording.",
            )

        capture_start_ns = _datetime_ns(recording.capture_started_at)
        timestamps_are_offsets = timestamp_mode.value == "RECORDING_OFFSET_NS"
        source_start_ns = (
            start_offset_ns if timestamps_are_offsets else capture_start_ns + start_offset_ns
        )
        source_end_ns = (
            end_offset_ns if timestamps_are_offsets else capture_start_ns + end_offset_ns
        )
        decoded_samples: list[DecodedSensorSample] = []
        topic_found = False
        read_errors: list[str] = []
        for asset in assets:
            try:
                window = read_sensor_asset_window(
                    storage=self._storage,
                    object_key=asset.object_key,
                    object_size=asset.manifest.size,
                    topic=resolved_topic,
                    source_start_ns=source_start_ns,
                    source_end_ns=source_end_ns,
                    capture_start_ns=capture_start_ns,
                    timestamps_are_offsets=timestamps_are_offsets,
                    decoder=self._decoder,
                    maximum_samples=maximum_samples,
                )
            except RawSensorReadError as exc:
                read_errors.append(str(exc))
                continue
            topic_found = topic_found or window.topic_found
            decoded_samples.extend(window.samples)
        if not topic_found:
            detail = (
                read_errors[0]
                if read_errors
                else f"Configured topic {resolved_topic!r} was not found in committed MCAP assets."
            )
            raise problem(
                status=409,
                code="RAW_SENSOR_TOPIC_UNAVAILABLE",
                title="Raw sensor topic is unavailable",
                detail=detail,
            )
        decoded_samples.sort(key=lambda sample: sample.offset_ns)
        truncated = len(decoded_samples) > maximum_samples
        selected = decoded_samples[:maximum_samples]
        return RecordingSensorWindow(
            recording_id=recording_id,
            topic=resolved_topic,
            start_offset_ns=start_offset_ns,
            end_offset_ns=end_offset_ns,
            samples=tuple(
                RecordingSensorSample(
                    offset_ns=sample.offset_ns,
                    source_timestamp_ns=sample.source_timestamp_ns,
                    value=sample.value,
                )
                for sample in selected
            ),
            truncated=truncated,
        )

    @staticmethod
    def _resolve_sensor_topic(
        upload: RecordingUpload, requested: str | None
    ) -> tuple[str, SensorTimestampMode]:
        sensors = upload.command.recording_config.sensors
        if requested is not None:
            sensor = next((item for item in sensors if item.topic == requested), None)
            if sensor is None:
                raise problem(
                    status=422,
                    code="RAW_SENSOR_TOPIC_NOT_CONFIGURED",
                    title="Raw sensor topic is not configured",
                    detail="The requested topic is not declared by this recording.",
                )
            return sensor.topic, sensor.timestamp_mode
        if upload.command.recording_config.recorder_version in {
            "openarm-session/v2",
            "native-mcap-recording/1",
            "native-mcap-recording/2",
            "native-mcap-recording/3",
            "native-mcap-recording/4",
        }:
            state = next(
                (sensor for sensor in sensors if sensor.topic == "/observation/state"), None
            )
            if state is not None:
                return state.topic, state.timestamp_mode
        joint_sensors = tuple(sensor for sensor in sensors if "joint" in sensor.topic.casefold())
        if not joint_sensors:
            raise problem(
                status=409,
                code="RAW_JOINT_TOPIC_MISSING",
                title="Raw joint topic is missing",
                detail="The recording config declares no joint-state sensor topic.",
            )
        preferred = next(
            (
                sensor
                for name in ("/robot/joint_states", "/joint_states", "joint_state")
                for sensor in joint_sensors
                if sensor.topic == name
            ),
            None,
        )
        if preferred is not None:
            return preferred.topic, preferred.timestamp_mode
        if len(joint_sensors) > 1:
            raise problem(
                status=422,
                code="RAW_JOINT_TOPIC_AMBIGUOUS",
                title="Raw joint topic is ambiguous",
                detail="Pass an explicit topic because multiple joint-state topics are configured.",
            )
        return joint_sensors[0].topic, joint_sensors[0].timestamp_mode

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

    def _require_asset(
        self, scope: RecordingScope, upload_id: UUID, asset_id: UUID
    ) -> RecordingAsset:
        asset = self._require_asset_repository().get_asset(scope, upload_id, asset_id)
        if asset is None:
            self._upload_not_found()
        return asset

    def _require_asset_repository(self) -> RecordingAssetRepository:
        if self._assets is None:
            raise problem(
                status=503,
                code="RECORDING_VIDEO_UPLOAD_NOT_CONFIGURED",
                title="Recording video upload is not configured",
                detail="The multi-object recording repository is unavailable.",
            )
        return self._assets

    def _upload_grant(
        self, upload: RecordingUpload, assets: tuple[RecordingAsset, ...]
    ) -> RecordingUploadGrant:
        grants = tuple(
            RecordingAssetUploadGrant(
                asset=_asset_summary(asset),
                multipart_upload_id=asset.multipart_upload_id,
                parts=(
                    self._part_authorizations(
                        asset,
                        range(1, min(asset.manifest.part_count, 256) + 1),
                    )
                    if asset.status is RecordingAssetStatus.UPLOADING
                    else ()
                ),
            )
            for asset in assets
        )
        return RecordingUploadGrant(upload=upload, assets=grants)

    def _part_authorizations(
        self, asset: RecordingAsset, part_numbers: Iterable[int]
    ) -> tuple[PartAuthorization, ...]:
        expires_at = utc_now() + timedelta(seconds=self._upload_ttl)
        return tuple(
            PartAuthorization(
                part_number=number,
                url=self._storage.presign_part(
                    asset.object_key,
                    asset.multipart_upload_id,
                    number,
                    self._upload_ttl,
                ),
                expires_at=expires_at,
            )
            for number in part_numbers
        )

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

    @staticmethod
    def _upload_not_found() -> NoReturn:
        raise problem(
            status=404,
            code="RECORDING_UPLOAD_NOT_FOUND",
            title="Recording upload not found",
            detail="The recording upload or asset does not exist in this scope.",
        )


def _asset_summary(asset: RecordingAsset) -> RecordingAssetSummary:
    return RecordingAssetSummary(
        asset_id=asset.asset_id,
        path=asset.manifest.path,
        role=asset.manifest.role,
        camera_id=asset.manifest.camera_id,
        media_type=asset.manifest.media_type,
        size=asset.manifest.size,
        sha256=asset.manifest.sha256,
        status=asset.status,
    )


def _recording_asset_key(
    scope: RecordingScope,
    recording_id: str,
    asset_id: UUID,
    path: str,
) -> str:
    suffix = "".join(PurePosixPath(path).suffixes)[-32:]
    return (
        f"raw/v2/org={scope.organization_id}/project={scope.project_id}/"
        f"region={scope.region_code}/recording={recording_id}/"
        f"asset={asset_id}{suffix}"
    )


def _datetime_ns(value: datetime) -> int:
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    delta = value.astimezone(timezone.utc) - epoch
    return (delta.days * 86_400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1000
