"""Upload, part authorization, commit, and result methods for RobotIngestService."""

from __future__ import annotations

import hashlib
import json
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from uuid import uuid4, uuid5

from hc_data_platform.core.context import select_organization_scope, select_request_scope
from hc_data_platform.core.errors import ProblemException, problem
from hc_data_platform.object_storage.checksums import normalize_etag
from hc_data_platform.object_storage.models import CompletedPart as StorageCompletedPart

from ..models import (
    AssetState,
    AttemptOutcome,
    AuthorizePartsCommand,
    CompleteAssetCommand,
    PartAuthorizationGrant,
    QualityStatus,
    RobotIngestAsset,
    RobotIngestAttempt,
    RobotIngestUpload,
    RobotIngestUploadEnvelope,
    RobotIngestUploadManifest,
    RobotPartAuthorization,
    UploadedPart,
    UploadState,
    UploadTarget,
)
from .adapters import AdapterVerification
from .repository_contracts import (
    RobotIngestConflict,
)
from .upload_helpers import (
    _JOB_NAMESPACE,
    _RAW_NAMESPACE,
    _UPLOAD_NAMESPACE,
    _RobotUploadHelpersMixin,
)
from .upload_helpers import (
    _manifest_fingerprint as _manifest_fingerprint,
)
from .upload_helpers import (
    _replace_asset as _replace_asset,
)
from .upload_helpers import (
    _storage_prefix as _storage_prefix,
)
from .upload_helpers import (
    _validate_time_filter as _validate_time_filter,
)


class _RobotUploadServiceMixin(_RobotUploadHelpersMixin):
    def create_upload(
        self, *, token: str, manifest: RobotIngestUploadManifest
    ) -> RobotIngestUploadEnvelope:
        now = self._clock()
        try:
            auth = self.authenticate(token)
        except ProblemException as exc:
            self._safe_attempt(
                RobotIngestAttempt(
                    attempt_id=f"ria-{uuid4().hex}",
                    request_robot_id=manifest.robot_id,
                    collection_task_id=manifest.collection_task_id,
                    source_format=manifest.source_format,
                    outcome=AttemptOutcome.REJECTED,
                    failure_stage="AUTHENTICATION",
                    failure_code=exc.problem.code,
                    occurred_at=now,
                )
            )
            raise
        if manifest.robot_id != auth.authenticated_robot_id:
            # The authorization decision remains identity-first. A best-effort target
            # lookup is used only to scope the audit fact so another Project in the same
            # Organization does not inherit this failure in its statistics.
            attempt_target: UploadTarget | None = None
            with suppress(Exception):
                candidate = self.repository.resolve_upload_target(manifest.collection_task_id)
                if candidate is not None and candidate.organization_id == auth.organization_id:
                    attempt_target = candidate
            self._record_rejection(
                auth,
                manifest,
                "IDENTITY",
                "ROBOT_IDENTITY_MISMATCH",
                target=attempt_target,
            )
            raise problem(
                status=403,
                code="ROBOT_IDENTITY_MISMATCH",
                title="Robot identity mismatch",
                detail="The authenticated robot does not match the upload manifest.",
            )
        # Reconcile an existing immutable session before checking new-task eligibility.
        # In particular, a lost POST response remains recoverable after task closure.
        from ..connections import reject

        select_organization_scope(auth.organization_id)
        replay = self.repository.find_upload(
            organization_id=auth.organization_id,
            ingest_identity_id=auth.ingest_identity_id,
            collection_task_id=manifest.collection_task_id,
            client_upload_id=manifest.client_upload_id,
        )
        if replay is not None:
            if replay.manifest_fingerprint != _manifest_fingerprint(manifest):
                reject("CLIENT_UPLOAD_ID_CONFLICT", "重复请求的录制内容或归属不一致")
            if (
                manifest.organization_id
                and manifest.organization_id != replay.target.organization_id
            ) or (manifest.project_id and manifest.project_id != replay.target.project_id):
                raise self._scope_mismatch_problem()
            self._reject_expired_upload(auth, replay)
            return RobotIngestUploadEnvelope(data=replay, resumed=True)
        target = self.repository.resolve_upload_target(manifest.collection_task_id)
        if target is None:
            self._record_rejection(auth, manifest, "TASK_RESOLUTION", "UPLOAD_TARGET_NOT_FOUND")
            raise problem(
                status=404,
                code="UPLOAD_TARGET_NOT_FOUND",
                title="Upload target not found",
                detail="The collection task cannot be used as an upload target.",
            )
        if target.organization_id != auth.organization_id:
            self._record_rejection(auth, manifest, "TASK_RESOLUTION", "UPLOAD_TARGET_NOT_FOUND")
            raise problem(
                status=404,
                code="UPLOAD_TARGET_NOT_FOUND",
                title="Upload target not found",
                detail="The collection task cannot be used as an upload target.",
            )
        select_request_scope(
            target.project_id,
            target.region_code,
            organization_id=target.organization_id,
        )
        if (
            manifest.organization_id is not None
            and manifest.organization_id != target.organization_id
        ):
            self._record_rejection(
                auth,
                manifest,
                "TASK_RESOLUTION",
                "UPLOAD_SCOPE_MISMATCH",
                target=target,
            )
            raise self._scope_mismatch_problem()
        if manifest.project_id is not None and manifest.project_id != target.project_id:
            self._record_rejection(
                auth,
                manifest,
                "TASK_RESOLUTION",
                "UPLOAD_SCOPE_MISMATCH",
                target=target,
            )
            raise self._scope_mismatch_problem()
        snapshot = manifest.format_metadata.get("ownership_snapshot")
        if snapshot is not None:
            from ..connections import ownership, reject

            if snapshot != ownership(target):
                reject("TASK_OWNERSHIP_CHANGED", "任务归属已变化；数据已保留，请联系平台管理员")
            self.connections.task(auth, manifest.collection_task_id, manifest.source_format)
        if target.task_status != "ACTIVE":
            self._record_rejection(
                auth,
                manifest,
                "TASK_AUTHORIZATION",
                "COLLECTION_TASK_INACTIVE",
                target=target,
            )
            raise problem(
                status=409,
                code="COLLECTION_TASK_INACTIVE",
                title="Collection task is not accepting data",
                detail="Only ACTIVE collection tasks can receive a new robot upload.",
            )
        allowed_formats = {value.upper() for value in auth.allowed_formats}
        if "HTTPS" not in {value.upper() for value in auth.allowed_transports}:
            self._record_rejection(
                auth,
                manifest,
                "TRANSPORT_AUTHORIZATION",
                "SOURCE_TRANSPORT_NOT_ALLOWED",
                target=target,
            )
            raise problem(
                status=403,
                code="SOURCE_TRANSPORT_NOT_ALLOWED",
                title="Upload transport is not allowed",
                detail="This robot identity is not approved for HTTPS Raw uploads.",
            )
        if manifest.source_format.upper() not in allowed_formats:
            self._record_rejection(
                auth,
                manifest,
                "FORMAT_AUTHORIZATION",
                "SOURCE_FORMAT_NOT_ALLOWED",
                target=target,
            )
            raise problem(
                status=403,
                code="SOURCE_FORMAT_NOT_ALLOWED",
                title="Source format is not allowed",
                detail="This robot identity is not approved for the requested source format.",
            )
        try:
            self._validate_policy(auth, manifest)
        except ProblemException as exc:
            self._record_rejection(
                auth,
                manifest,
                "UPLOAD_POLICY",
                exc.problem.code,
                target=target,
            )
            raise
        try:
            adapter = self.adapters.resolve(manifest)
            adapter.preflight_manifest(manifest)
        except ProblemException as exc:
            self._record_rejection(
                auth,
                manifest,
                "FORMAT_PREFLIGHT",
                exc.problem.code,
                target=target,
            )
            raise
        except Exception as exc:
            failure_code = "ROBOT_INGEST_ADAPTER_PREFLIGHT_FAILED"
            self._record_rejection(
                auth,
                manifest,
                "FORMAT_PREFLIGHT",
                failure_code,
                target=target,
            )
            raise problem(
                status=500,
                code=failure_code,
                title="Source format preflight failed",
                detail="The approved source format Adapter could not preflight this upload.",
            ) from exc
        fingerprint = _manifest_fingerprint(manifest)
        existing = self.repository.find_upload(
            organization_id=auth.organization_id,
            ingest_identity_id=auth.ingest_identity_id,
            collection_task_id=target.collection_task_id,
            client_upload_id=manifest.client_upload_id,
        )
        if existing is not None:
            if existing.manifest_fingerprint != fingerprint:
                self._record_rejection(
                    auth,
                    manifest,
                    "IDEMPOTENCY",
                    "CLIENT_UPLOAD_ID_CONFLICT",
                    target=target,
                )
                raise problem(
                    status=409,
                    code="CLIENT_UPLOAD_ID_CONFLICT",
                    title="Client upload identity conflict",
                    detail="This client_upload_id is already bound to different immutable content.",
                )
            self._reject_expired_upload(auth, existing)
            return RobotIngestUploadEnvelope(data=existing, resumed=True)
        job_seed = "\0".join(
            (
                target.organization_id,
                target.project_id,
                target.collection_task_id,
                auth.authenticated_robot_id,
            )
        )
        generated_job_id = f"robot-job-{uuid5(_JOB_NAMESPACE, job_seed).hex}"
        try:
            collection_job_id = self.repository.resolve_collection_job(
                target=target,
                robot_id=auth.authenticated_robot_id,
                collection_job_id=manifest.collection_job_id,
                generated_collection_job_id=generated_job_id,
                now=now,
            )
        except RobotIngestConflict as exc:
            self._record_rejection(
                auth,
                manifest,
                "COLLECTION_JOB",
                "COLLECTION_JOB_MISMATCH",
                target=target,
            )
            raise problem(
                status=409,
                code="COLLECTION_JOB_MISMATCH",
                title="Collection job does not match",
                detail="The collection job is not assigned to this task and robot.",
            ) from exc
        upload_seed = "\0".join(
            (
                auth.ingest_identity_id,
                target.collection_task_id,
                manifest.client_upload_id,
            )
        )
        upload_id = f"riu-{uuid5(_UPLOAD_NAMESPACE, upload_seed).hex}"
        storage_prefix = _storage_prefix(
            organization_id=target.organization_id,
            project_id=target.project_id,
            collection_task_id=target.collection_task_id,
            robot_id=auth.authenticated_robot_id,
            upload_id=upload_id,
        )
        created_multiparts: list[tuple[str, str]] = []
        assets: list[RobotIngestAsset] = []
        try:
            for declared in manifest.assets:
                object_key = f"{storage_prefix}/{declared.path}"
                multipart_upload_id = self.storage.create_multipart(object_key)
                created_multiparts.append((object_key, multipart_upload_id))
                assets.append(
                    RobotIngestAsset(
                        asset_id=declared.asset_id,
                        path=declared.path,
                        role=declared.role,
                        media_type=declared.media_type,
                        object_key=object_key,
                        multipart_upload_id=multipart_upload_id,
                        expected_size_bytes=declared.size_bytes,
                        expected_sha256=declared.sha256,
                        expected_crc64=declared.crc64,
                    )
                )
            upload = RobotIngestUpload(
                upload_id=upload_id,
                client_upload_id=manifest.client_upload_id,
                ingest_identity_id=auth.ingest_identity_id,
                authenticated_robot_id=auth.authenticated_robot_id,
                request_robot_id=manifest.robot_id,
                credential_id=auth.credential_id,
                credential_version=auth.credential_version,
                target=target,
                collection_job_id=collection_job_id,
                capture_mode=manifest.capture_mode,
                source_format=manifest.source_format,
                source_format_version=manifest.source_format_version,
                capture_started_at=manifest.capture_started_at,
                capture_ended_at=manifest.capture_ended_at,
                declared_episode_count=manifest.declared_episode_count,
                total_bytes=sum(item.size_bytes for item in manifest.assets),
                state=UploadState.UPLOADING,
                processing_config_snapshot=None,
                manifest_fingerprint=fingerprint,
                manifest=manifest,
                assets=tuple(assets),
                cameras=manifest.cameras,
                created_at=now,
                expires_at=now + timedelta(hours=auth.upload_policy.session_retention_hours),
                updated_at=now,
            )
            saved = self.repository.create_upload(upload)
        except RobotIngestConflict:
            for object_key, multipart_upload_id in created_multiparts:
                with suppress(Exception):
                    self.storage.abort_multipart(object_key, multipart_upload_id)
            existing = self.repository.find_upload(
                organization_id=auth.organization_id,
                ingest_identity_id=auth.ingest_identity_id,
                collection_task_id=target.collection_task_id,
                client_upload_id=manifest.client_upload_id,
            )
            if existing is not None and existing.manifest_fingerprint == fingerprint:
                self._reject_expired_upload(auth, existing)
                return RobotIngestUploadEnvelope(data=existing, resumed=True)
            raise problem(
                status=409,
                code="CLIENT_UPLOAD_ID_CONFLICT",
                title="Client upload identity conflict",
                detail="This client_upload_id is already bound to different immutable content.",
            ) from None
        except Exception:
            for object_key, multipart_upload_id in created_multiparts:
                with suppress(Exception):
                    self.storage.abort_multipart(object_key, multipart_upload_id)
            raise
        self._safe_attempt(
            RobotIngestAttempt(
                attempt_id=f"ria-{uuid4().hex}",
                organization_id=target.organization_id,
                project_id=target.project_id,
                region_code=target.region_code,
                authenticated_robot_id=auth.authenticated_robot_id,
                request_robot_id=manifest.robot_id,
                collection_task_id=target.collection_task_id,
                source_format=manifest.source_format,
                outcome=AttemptOutcome.ACCEPTED,
                failure_stage="CREATE_UPLOAD",
                upload_id=saved.upload_id,
                occurred_at=now,
            )
        )
        return RobotIngestUploadEnvelope(data=saved)

    def get_upload(self, *, token: str, upload_id: str) -> RobotIngestUploadEnvelope:
        auth = self.authenticate(token)
        upload = self._owned_upload(auth, upload_id)
        return RobotIngestUploadEnvelope(data=upload)

    def authorize_parts(
        self,
        *,
        token: str,
        upload_id: str,
        asset_id: str,
        command: AuthorizePartsCommand,
    ) -> PartAuthorizationGrant:
        auth = self.authenticate(token)
        upload = self._owned_upload(auth, upload_id)
        if upload.state is not UploadState.UPLOADING:
            raise self._upload_state_problem(upload)
        asset = self._require_asset(upload, asset_id)
        if asset.state is not AssetState.UPLOADING:
            raise problem(
                status=409,
                code="ROBOT_INGEST_ASSET_ALREADY_COMPLETED",
                title="Upload asset is already complete",
                detail="Completed immutable assets do not need new part authorizations.",
            )
        uploaded = self.storage.list_parts(asset.object_key, asset.multipart_upload_id)
        uploaded_numbers = {part.part_number for part in uploaded}
        expires_at = self._clock().timestamp() + auth.upload_policy.part_authorization_ttl_seconds
        expiration = datetime.fromtimestamp(expires_at, tz=timezone.utc)
        grants = tuple(
            RobotPartAuthorization(
                part_number=number,
                url=self.storage.presign_part(
                    asset.object_key,
                    asset.multipart_upload_id,
                    number,
                    auth.upload_policy.part_authorization_ttl_seconds,
                ),
                expires_at=expiration,
            )
            for number in command.part_numbers
            if number not in uploaded_numbers
        )
        return PartAuthorizationGrant(
            upload_id=upload.upload_id,
            asset_id=asset.asset_id,
            uploaded_parts=tuple(
                UploadedPart(
                    part_number=part.part_number,
                    etag=normalize_etag(part.etag),
                    size_bytes=part.size,
                    crc64=part.crc64,
                )
                for part in uploaded
            ),
            authorizations=grants,
        )

    def complete_asset(
        self,
        *,
        token: str,
        upload_id: str,
        asset_id: str,
        command: CompleteAssetCommand,
    ) -> RobotIngestUploadEnvelope:
        auth = self.authenticate(token)
        upload = self._owned_upload(auth, upload_id)
        asset = self._require_asset(upload, asset_id)
        if asset.state is AssetState.COMPLETED:
            return RobotIngestUploadEnvelope(data=upload, resumed=True)
        if upload.state not in {UploadState.UPLOADING, UploadState.PAUSED}:
            raise self._upload_state_problem(upload)
        metadata = self.storage.head(asset.object_key)
        if metadata is None:
            metadata = self.storage.complete_multipart(
                asset.object_key,
                asset.multipart_upload_id,
                tuple(
                    StorageCompletedPart(part_number=part.part_number, etag=part.etag)
                    for part in command.parts
                ),
            )
        actual_sha256, actual_crc64 = self._object_checksums(asset.object_key, metadata.crc64)
        failure_code = None
        if metadata.size != asset.expected_size_bytes:
            failure_code = "ASSET_SIZE_MISMATCH"
        elif auth.upload_policy.require_sha256 and actual_sha256 != asset.expected_sha256:
            failure_code = "ASSET_SHA256_MISMATCH"
        elif auth.upload_policy.require_crc64 and actual_crc64 != asset.expected_crc64:
            failure_code = "ASSET_CRC64_MISMATCH"
        now = self._clock()
        if failure_code is not None:
            failed_asset = asset.model_copy(
                update={
                    "state": AssetState.FAILED,
                    "actual_size_bytes": metadata.size,
                    "actual_sha256": actual_sha256,
                    "actual_crc64": actual_crc64,
                    "etag": metadata.etag,
                }
            )
            failed = upload.model_copy(
                update={
                    "assets": _replace_asset(upload.assets, failed_asset),
                    "state": UploadState.FAILED,
                    "updated_at": now,
                }
            )
            self.repository.save_upload(failed)
            self._safe_attempt(
                RobotIngestAttempt(
                    attempt_id=f"ria-{uuid4().hex}",
                    organization_id=upload.target.organization_id,
                    project_id=upload.target.project_id,
                    region_code=upload.target.region_code,
                    authenticated_robot_id=auth.authenticated_robot_id,
                    request_robot_id=upload.request_robot_id,
                    collection_task_id=upload.target.collection_task_id,
                    source_format=upload.source_format,
                    outcome=AttemptOutcome.FAILED,
                    failure_stage="INTEGRITY_VERIFICATION",
                    failure_code=failure_code,
                    upload_id=upload.upload_id,
                    occurred_at=now,
                )
            )
            raise problem(
                status=422,
                code=failure_code,
                title="Raw asset integrity verification failed",
                detail="The uploaded object does not match its immutable manifest.",
            )
        completed_asset = asset.model_copy(
            update={
                "state": AssetState.COMPLETED,
                "actual_size_bytes": metadata.size,
                "actual_sha256": actual_sha256,
                "actual_crc64": actual_crc64,
                "etag": metadata.etag,
                "completed_at": now,
            }
        )
        assets = _replace_asset(upload.assets, completed_asset)
        updated = upload.model_copy(
            update={
                "assets": assets,
                "state": (
                    UploadState.READY_TO_COMMIT
                    if all(item.state is AssetState.COMPLETED for item in assets)
                    else UploadState.UPLOADING
                ),
                "updated_at": now,
            }
        )
        return RobotIngestUploadEnvelope(data=self.repository.save_upload(updated))

    def commit_upload(self, *, token: str, upload_id: str) -> RobotIngestUploadEnvelope:
        auth = self.authenticate(token)
        upload = self._owned_upload(auth, upload_id)
        if upload.state is UploadState.COMMITTED:
            return RobotIngestUploadEnvelope(data=upload, resumed=True)
        if upload.state is not UploadState.READY_TO_COMMIT:
            raise self._upload_state_problem(upload)
        try:
            adapter = self.adapters.resolve(upload.manifest)
            verification = AdapterVerification.model_validate(
                adapter.verify_assets(upload.manifest, upload.assets)
            )
            quality_status = QualityStatus(verification.quality_status)
        except ProblemException as exc:
            self._record_rejection(
                auth,
                upload.manifest,
                "ADAPTER_VERIFICATION",
                exc.problem.code,
                target=upload.target,
                upload_id=upload.upload_id,
            )
            raise
        except Exception as exc:
            failure_code = "ROBOT_INGEST_ADAPTER_VERIFICATION_FAILED"
            self._record_rejection(
                auth,
                upload.manifest,
                "ADAPTER_VERIFICATION",
                failure_code,
                target=upload.target,
                upload_id=upload.upload_id,
            )
            raise problem(
                status=500,
                code=failure_code,
                title="Source format verification failed",
                detail="The approved source format Adapter could not verify this upload.",
            ) from exc
        verified = upload.model_copy(
            update={
                "verified_episode_count": verification.verified_episode_count,
                "verified_sample_count": verification.verified_sample_count,
                "camera_verification": verification.camera_verification,
                "quality_status": quality_status,
                "processing_status": verification.processing_status,
                "updated_at": self._clock(),
            }
        )
        storage_prefix = _storage_prefix(
            organization_id=upload.target.organization_id,
            project_id=upload.target.project_id,
            collection_task_id=upload.target.collection_task_id,
            robot_id=upload.authenticated_robot_id,
            upload_id=upload.upload_id,
        )
        manifest_key = f"{storage_prefix}/robot-ingest-manifest.json"
        try:
            normalized_raw = adapter.normalize_raw_source(upload.manifest)
        except ProblemException as exc:
            self._record_rejection(
                auth,
                upload.manifest,
                "RAW_NORMALIZATION",
                exc.problem.code,
                target=upload.target,
                upload_id=upload.upload_id,
            )
            raise
        except Exception as exc:
            failure_code = "ROBOT_INGEST_ADAPTER_NORMALIZATION_FAILED"
            self._record_rejection(
                auth,
                upload.manifest,
                "RAW_NORMALIZATION",
                failure_code,
                target=upload.target,
                upload_id=upload.upload_id,
            )
            raise problem(
                status=500,
                code=failure_code,
                title="Raw source normalization failed",
                detail="The approved source format Adapter could not normalize this upload.",
            ) from exc
        if self.storage.head(manifest_key) is None:
            try:
                self.storage.put_json(
                    manifest_key,
                    {
                        "schema_version": "robot-ingest-committed/v1",
                        "upload": verified.model_dump(mode="json"),
                        "adapter": normalized_raw,
                    },
                    if_none_match=True,
                )
            except ProblemException as exc:
                if exc.problem.code != "OBJECT_ALREADY_EXISTS":
                    raise
                # Another commit won the conditional write. Validate its immutable
                # lineage below; per-request verification timestamps may differ.
        stored_manifest = json.loads(b"".join(self.storage.read_chunks(manifest_key)))
        stored_upload = RobotIngestUpload.model_validate(stored_manifest.get("upload"))
        lineage_fields = (
            "upload_id",
            "ingest_identity_id",
            "authenticated_robot_id",
            "target",
            "manifest_fingerprint",
            "manifest",
            "assets",
        )
        if (
            stored_manifest.get("schema_version") != "robot-ingest-committed/v1"
            or stored_manifest.get("adapter") != normalized_raw
            or any(
                getattr(stored_upload, field) != getattr(verified, field)
                for field in lineage_fields
            )
        ):
            raise problem(
                status=409,
                code="ROBOT_COMMIT_MANIFEST_CONFLICT",
                title="Committed manifest conflicts with upload",
                detail="The stored commit manifest does not match immutable upload lineage.",
            )
        content_hash = hashlib.sha256(
            "\n".join(
                f"{asset.asset_id}\0{asset.expected_sha256}\0{asset.expected_size_bytes}"
                for asset in verified.assets
            ).encode("utf-8")
        ).hexdigest()
        raw_source_id = f"raw-{uuid5(_RAW_NAMESPACE, upload.upload_id).hex}"
        now = self._clock()
        committed = self.repository.commit_raw_source(
            upload=verified,
            raw_source_id=raw_source_id,
            manifest_key=manifest_key,
            storage_prefix=storage_prefix,
            content_hash=content_hash,
            adapter_name=adapter.name,
            processing_status=verification.processing_status,
            now=now,
        )
        self._safe_attempt(
            RobotIngestAttempt(
                attempt_id=f"ria-{uuid4().hex}",
                organization_id=committed.target.organization_id,
                project_id=committed.target.project_id,
                region_code=committed.target.region_code,
                authenticated_robot_id=auth.authenticated_robot_id,
                request_robot_id=committed.request_robot_id,
                collection_task_id=committed.target.collection_task_id,
                source_format=committed.source_format,
                outcome=AttemptOutcome.COMMITTED,
                failure_stage="COMMIT",
                upload_id=committed.upload_id,
                raw_source_id=committed.raw_source_id,
                occurred_at=now,
            )
        )
        return RobotIngestUploadEnvelope(data=committed)

