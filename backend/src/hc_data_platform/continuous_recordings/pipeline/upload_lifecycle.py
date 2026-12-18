"""Upload initialization, multipart asset completion, and recording registration."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from datetime import timedelta
from pathlib import PurePosixPath
from typing import Any, NoReturn
from uuid import UUID, uuid4, uuid5

from hc_data_platform.core.context import select_request_scope
from hc_data_platform.core.errors import problem
from hc_data_platform.ingest.models import (
    PartAuthorization,
    utc_now,
)
from hc_data_platform.ingest.service import UploadSessionService
from hc_data_platform.object_storage.ports import ObjectStoragePort
from hc_data_platform.security.audit import canonical_hash
from hc_data_platform.security.auth import AuthContext
from hc_data_platform.security.scope import ScopeGuard

from ..asset_models import (
    AuthorizeRecordingAssetPartsCommand,
    CompleteRecordingAssetCommand,
    CreateRecordingUploadCommand,
    RecordingAsset,
    RecordingAssetPartGrant,
    RecordingAssetRole,
    RecordingAssetStatus,
    RecordingAssetSummary,
    RecordingAssetUploadGrant,
    RecordingUpload,
    RecordingUploadEnvelope,
    RecordingUploadGrant,
    RecordingUploadStatus,
)
from ..asset_repository import (
    RecordingAssetRepository,
)
from ..models import (
    ContinuousRecording,
    ContinuousRecordingEnvelope,
    RecordingScope,
    RecordingStatus,
    recording_duration_ns,
)
from ..repository import (
    ContinuousRecordingRepository,
)


class _RecordingUploadMixin:
    _repository: ContinuousRecordingRepository
    _assets: RecordingAssetRepository | None
    _storage: ObjectStoragePort
    _upload_sessions: UploadSessionService
    _upload_ttl: int
    _authorize: Any
    _not_found: Any
    _require_recording: Any
    _envelope: Any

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

