"""State transition helpers, query lookups, and manifest utilities for RobotIngestService."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable, Sequence
from contextlib import suppress
from datetime import datetime
from uuid import NAMESPACE_URL, uuid4, uuid5

from hc_data_platform.core.context import select_request_scope
from hc_data_platform.core.errors import ProblemException, problem
from hc_data_platform.object_storage.checksums import crc64_ecma
from hc_data_platform.security.auth import AuthContext
from hc_data_platform.security.scope import ScopeGuard

from ..episode_delivery import project_episode
from ..models import (
    AssetState,
    AttemptOutcome,
    CameraVerification,
    QualityStatus,
    RobotIngestAsset,
    RobotIngestAttempt,
    RobotIngestAttemptList,
    RobotIngestAuthContext,
    RobotIngestEpisodeReadResult,
    RobotIngestEpisodeResult,
    RobotIngestEpisodeResultList,
    RobotIngestProcessingStatus,
    RobotIngestStatistics,
    RobotIngestUpload,
    RobotIngestUploadEnvelope,
    RobotIngestUploadManifest,
    UploadList,
    UploadState,
    UploadTarget,
)

Clock = Callable[[], datetime]
_TOKEN_PATTERN = re.compile(r"^hcri_([0-9a-f]{32})\.([A-Za-z0-9_-]{32,256})$")
_UPLOAD_NAMESPACE = uuid5(NAMESPACE_URL, "hc-data-platform/robot-ingest/upload")
_JOB_NAMESPACE = uuid5(NAMESPACE_URL, "hc-data-platform/robot-ingest/collection-job")
_RAW_NAMESPACE = uuid5(NAMESPACE_URL, "hc-data-platform/robot-ingest/raw-source")



class _RobotUploadHelpersMixin:
    def pause_upload(self, *, token: str, upload_id: str) -> RobotIngestUploadEnvelope:
        auth = self.authenticate(token)
        upload = self._owned_upload(auth, upload_id)
        if upload.state is UploadState.PAUSED:
            return RobotIngestUploadEnvelope(data=upload, resumed=True)
        if upload.state is not UploadState.UPLOADING:
            raise self._upload_state_problem(upload)
        updated = upload.model_copy(
            update={"state": UploadState.PAUSED, "updated_at": self._clock()}
        )
        return RobotIngestUploadEnvelope(data=self.repository.save_upload(updated))

    def resume_upload(self, *, token: str, upload_id: str) -> RobotIngestUploadEnvelope:
        auth = self.authenticate(token)
        upload = self._owned_upload(auth, upload_id)
        if upload.state is UploadState.UPLOADING:
            return RobotIngestUploadEnvelope(data=upload, resumed=True)
        if upload.state is not UploadState.PAUSED:
            raise self._upload_state_problem(upload)
        updated = upload.model_copy(
            update={"state": UploadState.UPLOADING, "updated_at": self._clock()}
        )
        return RobotIngestUploadEnvelope(data=self.repository.save_upload(updated))

    def cancel_upload(self, *, token: str, upload_id: str) -> RobotIngestUploadEnvelope:
        auth = self.authenticate(token)
        upload = self._owned_upload(auth, upload_id)
        return self._cancel_scoped_upload(
            (upload.target.organization_id, upload.target.project_id, upload.target.region_code),
            upload_id,
            f"robot:{auth.ingest_identity_id}",
        )

    def cancel_upload_as_operator(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        upload_id: str,
    ) -> RobotIngestUploadEnvelope:
        from hc_data_platform.security.http import authorize_scope

        authorize_scope(auth, project_id, "upload.manage", region_code, organization_id)
        # Human operators can close expired uploads without the original robot token.
        return self._cancel_scoped_upload(
            (organization_id, project_id, region_code),
            upload_id,
            auth.subject_id,
        )

    def _cancel_scoped_upload(
        self,
        scope: tuple[str, str, str],
        upload_id: str,
        actor_id: str,
    ) -> RobotIngestUploadEnvelope:
        resumed = False

        def cancel(current: RobotIngestUpload) -> RobotIngestUpload:
            nonlocal resumed
            if current.state is UploadState.CANCELLED:
                resumed = True
                return current
            if current.state is UploadState.COMMITTED or current.raw_source_id is not None:
                raise problem(
                    status=409,
                    code="ROBOT_UPLOAD_ALREADY_COMMITTED",
                    title="上传已接收",
                    detail="这条上传已经提交为原始数据，不能取消。请刷新记录。",
                )
            assets = []
            for asset in current.assets:
                if asset.state in {AssetState.UPLOADING, AssetState.FAILED}:
                    try:
                        self.storage.abort_multipart(asset.object_key, asset.multipart_upload_id)
                    except Exception as exc:
                        code = getattr(exc, "code", None)
                        response = getattr(exc, "response", None)
                        if isinstance(response, dict):
                            code = response.get("Error", {}).get("Code", code)
                        if code not in {"NoSuchUpload", "MULTIPART_UPLOAD_NOT_FOUND"}:
                            raise problem(
                                status=503,
                                code="ROBOT_UPLOAD_CANCEL_STORAGE_UNAVAILABLE",
                                title="取消上传暂未完成",
                                detail="暂时无法清理上传分片，请重试。",
                            ) from exc
                    assets.append(asset.model_copy(update={"state": AssetState.CANCELLED}))
                else:
                    assets.append(asset)
            now = self._clock()
            return current.model_copy(
                update={
                    "assets": tuple(assets),
                    "state": UploadState.CANCELLED,
                    "updated_at": now,
                    "cancelled_at": now,
                    "cancelled_by": actor_id,
                }
            )

        updated = self.repository.cancel_upload_locked(scope, upload_id, cancel)
        if updated is None:
            raise problem(
                status=404,
                code="ROBOT_INGEST_UPLOAD_NOT_FOUND",
                title="未找到上传记录",
                detail="当前项目和区域中没有这条机器人上传。",
            )
        return RobotIngestUploadEnvelope(data=updated, resumed=resumed)

    def list_robot_uploads(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        robot_id: str | None = None,
        collection_task_id: str | None = None,
        source_format: str | None = None,
        created_from: datetime | None = None,
        created_to: datetime | None = None,
    ) -> UploadList:
        self._authorize_project_admin(auth, organization_id, project_id, region_code, manage=False)
        _validate_time_filter(created_from, created_to)
        return UploadList(
            items=self.repository.list_uploads(
                organization_id=organization_id,
                project_id=project_id,
                region_code=region_code,
                robot_id=robot_id,
                collection_task_id=collection_task_id,
                source_format=source_format,
                created_from=created_from,
                created_to=created_to,
            )
        )

    def list_attempts(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        robot_id: str | None = None,
    ) -> RobotIngestAttemptList:
        self._authorize_project_admin(auth, organization_id, project_id, region_code, manage=False)
        return RobotIngestAttemptList(
            items=self.repository.list_attempts(
                organization_id=organization_id,
                project_id=project_id,
                region_code=region_code,
                robot_id=robot_id,
            )
        )

    def list_upload_episode_results(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        upload_id: str,
    ) -> RobotIngestEpisodeResultList:
        self._authorize_project_admin(auth, organization_id, project_id, region_code, manage=False)
        upload = next(
            (
                item
                for item in self.repository.list_uploads(
                    organization_id=organization_id,
                    project_id=project_id,
                    region_code=region_code,
                )
                if item.upload_id == upload_id
            ),
            None,
        )
        if upload is None or upload.raw_source_id is None:
            raise problem(
                status=404,
                code="ROBOT_INGEST_RAW_LINEAGE_NOT_FOUND",
                title="Robot Raw lineage not found",
                detail="The requested committed robot upload is not visible in this project.",
            )
        return RobotIngestEpisodeResultList(
            upload_id=upload.upload_id,
            raw_source_id=upload.raw_source_id,
            items=self._episode_delivery_results(upload),
        )

    def get_robot_episode_deliveries(
        self, *, token: str, upload_id: str
    ) -> tuple[RobotIngestEpisodeReadResult, ...]:
        """Current annotation delivery for an authenticated, robot-owned upload."""
        upload = self.get_upload(token=token, upload_id=upload_id).data
        if self.episode_deliveries is None:
            return ()
        return self._episode_delivery_results(upload)

    def _episode_delivery_results(
        self, upload: RobotIngestUpload
    ) -> tuple[RobotIngestEpisodeReadResult, ...]:
        target = upload.target
        items = self.repository.list_episode_results(
            organization_id=target.organization_id,
            project_id=target.project_id,
            region_code=target.region_code,
            upload_id=upload.upload_id,
        )
        return (
            self.episode_deliveries.project(upload, items)
            if self.episode_deliveries is not None
            else tuple(project_episode(item) for item in items)
        )

    def statistics(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        robot_id: str,
        collection_task_id: str | None = None,
        source_format: str | None = None,
        created_from: datetime | None = None,
        created_to: datetime | None = None,
    ) -> RobotIngestStatistics:
        self._authorize_project_admin(auth, organization_id, project_id, region_code, manage=False)
        _validate_time_filter(created_from, created_to)
        return self.repository.statistics(
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            robot_id=robot_id,
            collection_task_id=collection_task_id,
            source_format=source_format,
            created_from=created_from,
            created_to=created_to,
        )

    def apply_processing_result(
        self,
        *,
        organization_id: str,
        upload_id: str,
        ingest_identity_id: str,
        verified_episode_count: int | None = None,
        derived_episode_count: int | None = None,
        verified_frame_count: int | None = None,
        verified_sample_count: int | None = None,
        qc_pass_episode_count: int | None = None,
        qc_risk_episode_count: int | None = None,
        qc_reject_episode_count: int | None = None,
        camera_verification: tuple[CameraVerification, ...] | None = None,
        quality_status: QualityStatus | None = None,
        processing_status: RobotIngestProcessingStatus | None = None,
        episode_results: tuple[RobotIngestEpisodeResult, ...] | None = None,
    ) -> RobotIngestUpload:
        """Adapter/worker callback; declarations and verified metrics remain separate."""

        upload = self.repository.get_upload(organization_id, upload_id, ingest_identity_id)
        if upload is None:
            raise KeyError(upload_id)
        if upload.state is not UploadState.COMMITTED or upload.raw_source_id is None:
            raise ValueError("processing results require a committed immutable Raw source")
        select_request_scope(
            upload.target.project_id,
            upload.target.region_code,
            organization_id=upload.target.organization_id,
        )
        changes: dict[str, object] = {"updated_at": self._clock()}
        if verified_episode_count is not None:
            changes["verified_episode_count"] = verified_episode_count
        if derived_episode_count is not None:
            changes["derived_episode_count"] = derived_episode_count
        if verified_frame_count is not None:
            changes["verified_frame_count"] = verified_frame_count
        if verified_sample_count is not None:
            changes["verified_sample_count"] = verified_sample_count
        if qc_pass_episode_count is not None:
            changes["qc_pass_episode_count"] = qc_pass_episode_count
        if qc_risk_episode_count is not None:
            changes["qc_risk_episode_count"] = qc_risk_episode_count
        if qc_reject_episode_count is not None:
            changes["qc_reject_episode_count"] = qc_reject_episode_count
        if camera_verification is not None:
            declared_camera_ids = {item.camera_id for item in upload.cameras}
            verified_camera_ids = [item.camera_id for item in camera_verification]
            if (
                len(verified_camera_ids) != len(set(verified_camera_ids))
                or set(verified_camera_ids) != declared_camera_ids
            ):
                raise ValueError(
                    "camera verification must contain every declared camera exactly once"
                )
            changes["camera_verification"] = camera_verification
        if quality_status is not None:
            changes["quality_status"] = quality_status
        if processing_status is not None:
            changes["processing_status"] = processing_status
        if episode_results is not None:
            episode_ids = [item.episode_id for item in episode_results]
            source_indexes = [item.source_episode_index for item in episode_results]
            if len(episode_ids) != len(set(episode_ids)) or len(source_indexes) != len(
                set(source_indexes)
            ):
                raise ValueError("Episode result identities and source indexes must be unique")
            if upload.capture_mode.value == "CONTINUOUS":
                changes["derived_episode_count"] = len(episode_results)
            else:
                changes["verified_episode_count"] = len(episode_results)
            changes["verified_frame_count"] = sum(item.frame_count or 0 for item in episode_results)
            changes["verified_sample_count"] = sum(
                item.sample_count or 0 for item in episode_results
            )
            changes["qc_pass_episode_count"] = sum(
                item.quality_status is QualityStatus.PASS for item in episode_results
            )
            changes["qc_risk_episode_count"] = sum(
                item.quality_status is QualityStatus.RISK for item in episode_results
            )
            changes["qc_reject_episode_count"] = sum(
                item.quality_status is QualityStatus.REJECT for item in episode_results
            )
            if changes["qc_reject_episode_count"]:
                changes["quality_status"] = QualityStatus.REJECT
            elif changes["qc_risk_episode_count"]:
                changes["quality_status"] = QualityStatus.RISK
            elif changes["qc_pass_episode_count"] == len(episode_results) and episode_results:
                changes["quality_status"] = QualityStatus.PASS
            if episode_results:
                result_statuses = {item.status for item in episode_results}
                if result_statuses == {"READY"}:
                    derived_processing_status = RobotIngestProcessingStatus.READY
                elif result_statuses == {"FAILED"}:
                    derived_processing_status = RobotIngestProcessingStatus.FAILED
                elif "FAILED" in result_statuses:
                    derived_processing_status = RobotIngestProcessingStatus.PARTIALLY_FAILED
                elif "PROCESSING" in result_statuses or "READY" in result_statuses:
                    derived_processing_status = RobotIngestProcessingStatus.PROCESSING
                else:
                    derived_processing_status = RobotIngestProcessingStatus.PENDING
                if processing_status is not None and processing_status != derived_processing_status:
                    raise ValueError(
                        "processing status must agree with authoritative Episode results"
                    )
                changes["processing_status"] = derived_processing_status
        resulting_verified_count = changes.get(
            "verified_episode_count", upload.verified_episode_count
        )
        if (
            upload.capture_mode.value == "PRESEGMENTED"
            and upload.declared_episode_count is not None
            and resulting_verified_count is not None
            and resulting_verified_count != upload.declared_episode_count
            and changes.get("quality_status", upload.quality_status) is not QualityStatus.REJECT
        ):
            # A robot declaration can never override the count discovered from Raw.
            # Count drift is at least a quality risk even when all discovered Episodes
            # individually passed their QC checks.
            changes["quality_status"] = QualityStatus.RISK
        processed = RobotIngestUpload.model_validate({**upload.model_dump(), **changes})
        evaluated = (
            processed.verified_episode_count
            if processed.verified_episode_count is not None
            else processed.derived_episode_count
        )
        if (
            processed.qc_pass_episode_count
            + processed.qc_risk_episode_count
            + processed.qc_reject_episode_count
            > evaluated
        ):
            raise ValueError("QC Episode counts cannot exceed verified or derived Episodes")
        if episode_results is not None:
            existing_results = self.repository.list_episode_results(
                organization_id=upload.target.organization_id,
                project_id=upload.target.project_id,
                region_code=upload.target.region_code,
                upload_id=upload.upload_id,
            )
            existing_identity = {
                item.episode_id: item.source_episode_index for item in existing_results
            }
            incoming_identity = {
                item.episode_id: item.source_episode_index for item in episode_results
            }
            if existing_identity and existing_identity != incoming_identity:
                raise ValueError("the discovered Episode identity set is immutable")
        saved = self.repository.save_upload(processed)
        if episode_results is not None:
            self.repository.save_episode_results(upload=saved, items=episode_results)
        return saved

    def _owned_upload(self, auth: RobotIngestAuthContext, upload_id: str) -> RobotIngestUpload:
        upload = self.repository.get_upload(
            auth.organization_id,
            upload_id,
            auth.ingest_identity_id,
        )
        if upload is None:
            raise problem(
                status=404,
                code="ROBOT_INGEST_UPLOAD_NOT_FOUND",
                title="Robot upload not found",
                detail="The requested upload does not exist for this robot identity.",
            )
        select_request_scope(
            upload.target.project_id,
            upload.target.region_code,
            organization_id=upload.target.organization_id,
        )
        self._reject_expired_upload(auth, upload)
        return upload

    def _reject_expired_upload(
        self, auth: RobotIngestAuthContext, upload: RobotIngestUpload
    ) -> None:
        if (
            upload.state
            not in {
                UploadState.UPLOADING,
                UploadState.PAUSED,
                UploadState.READY_TO_COMMIT,
            }
            or self._clock() < upload.expires_at
        ):
            return
        assets: list[RobotIngestAsset] = []
        for asset in upload.assets:
            if asset.state is AssetState.UPLOADING:
                with suppress(Exception):
                    self.storage.abort_multipart(asset.object_key, asset.multipart_upload_id)
                assets.append(asset.model_copy(update={"state": AssetState.FAILED}))
            else:
                assets.append(asset)
        now = self._clock()
        failed = upload.model_copy(
            update={
                "assets": tuple(assets),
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
                failure_stage="SESSION_RETENTION",
                failure_code="UPLOAD_SESSION_EXPIRED",
                upload_id=upload.upload_id,
                occurred_at=now,
            )
        )
        raise problem(
            status=410,
            code="UPLOAD_SESSION_EXPIRED",
            title="Robot upload session expired",
            detail="The resumable upload exceeded its configured retention period.",
        )

    @staticmethod
    def _authorize_project_admin(
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        *,
        manage: bool,
    ) -> None:
        ScopeGuard.require(
            auth,
            project_id,
            region_code,
            organization_id=organization_id,
        )
        auth.require_capability(
            "ingest_source.manage" if manage else "ingest_source.read",
            project_id,
            organization_id,
        )
        select_request_scope(project_id, region_code, organization_id=organization_id)

    @staticmethod
    def _require_asset(upload: RobotIngestUpload, asset_id: str) -> RobotIngestAsset:
        asset = next((item for item in upload.assets if item.asset_id == asset_id), None)
        if asset is None:
            raise problem(
                status=404,
                code="ROBOT_INGEST_ASSET_NOT_FOUND",
                title="Robot upload asset not found",
                detail="The requested asset is not declared by this upload.",
            )
        return asset

    @staticmethod
    def _scope_mismatch_problem() -> ProblemException:
        return problem(
            status=403,
            code="UPLOAD_SCOPE_MISMATCH",
            title="Upload scope does not match the task",
            detail="Compatibility scope fields must match the authoritative collection task.",
        )

    @staticmethod
    def _upload_state_problem(upload: RobotIngestUpload) -> ProblemException:
        return problem(
            status=409,
            code="ROBOT_INGEST_UPLOAD_STATE_INVALID",
            title="Robot upload state is invalid",
            detail=(
                "The requested operation is not available while the upload is "
                f"{upload.state.value}."
            ),
        )

    @staticmethod
    def _validate_policy(auth: RobotIngestAuthContext, manifest: RobotIngestUploadManifest) -> None:
        policy = auth.upload_policy
        if len(manifest.assets) > policy.max_assets:
            raise problem(
                status=422,
                code="ROBOT_INGEST_ASSET_LIMIT_EXCEEDED",
                title="Upload asset limit exceeded",
                detail="The manifest declares more assets than this identity permits.",
            )
        if any(asset.size_bytes > policy.max_asset_size_bytes for asset in manifest.assets):
            raise problem(
                status=422,
                code="ROBOT_INGEST_ASSET_SIZE_EXCEEDED",
                title="Upload asset is too large",
                detail="At least one Raw asset exceeds this identity's upload policy.",
            )
        if sum(asset.size_bytes for asset in manifest.assets) > policy.max_batch_size_bytes:
            raise problem(
                status=422,
                code="ROBOT_INGEST_BATCH_SIZE_EXCEEDED",
                title="Upload batch is too large",
                detail="The Raw asset batch exceeds this identity's upload policy.",
            )

    def _object_checksums(self, object_key: str, storage_crc64: int | None) -> tuple[str, int]:
        sha256 = hashlib.sha256()
        crc64 = 0
        for chunk in self.storage.read_chunks(object_key):
            sha256.update(chunk)
            if storage_crc64 is None:
                crc64 = crc64_ecma(chunk, crc64)
        return sha256.hexdigest(), storage_crc64 if storage_crc64 is not None else crc64

    def _record_rejection(
        self,
        auth: RobotIngestAuthContext,
        manifest: RobotIngestUploadManifest,
        stage: str,
        code: str,
        *,
        target: UploadTarget | None = None,
        upload_id: str | None = None,
    ) -> None:
        self._safe_attempt(
            RobotIngestAttempt(
                attempt_id=f"ria-{uuid4().hex}",
                organization_id=auth.organization_id,
                project_id=None if target is None else target.project_id,
                region_code=None if target is None else target.region_code,
                authenticated_robot_id=auth.authenticated_robot_id,
                request_robot_id=manifest.robot_id,
                collection_task_id=manifest.collection_task_id,
                source_format=manifest.source_format,
                outcome=AttemptOutcome.REJECTED,
                failure_stage=stage,
                failure_code=code,
                upload_id=upload_id,
                occurred_at=self._clock(),
            )
        )

    def _safe_attempt(self, attempt: RobotIngestAttempt) -> None:
        # Audit persistence must not turn the safe authentication response into a 500.
        try:
            self.repository.append_attempt(attempt)
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "Failed to persist robot ingest auth attempt (%s)", type(exc).__name__
            )
            return


def _manifest_fingerprint(manifest: RobotIngestUploadManifest) -> str:

    payload = json.dumps(
        # These legacy scope hints are checked against the authoritative task target,
        # but are not immutable upload content. Adding or omitting a matching hint on
        # retry must still recover the same client upload session.
        manifest.model_dump(mode="json", exclude={"organization_id", "project_id"}),
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _storage_prefix(
    *,
    organization_id: str,
    project_id: str,
    collection_task_id: str,
    robot_id: str,
    upload_id: str,
) -> str:
    return f"raw/{organization_id}/{project_id}/{collection_task_id}/{robot_id}/{upload_id}"


def _validate_time_filter(created_from: datetime | None, created_to: datetime | None) -> None:
    if (created_from is not None and created_from.tzinfo is None) or (
        created_to is not None and created_to.tzinfo is None
    ):
        raise problem(
            status=422,
            code="ROBOT_INGEST_TIME_FILTER_INVALID",
            title="Robot upload time filter is invalid",
            detail="Time filters must include a timezone.",
        )
    if created_from is not None and created_to is not None and created_from >= created_to:
        raise problem(
            status=422,
            code="ROBOT_INGEST_TIME_FILTER_INVALID",
            title="Robot upload time filter is invalid",
            detail="created_from must be earlier than created_to.",
        )


def _replace_asset(
    assets: Sequence[RobotIngestAsset], replacement: RobotIngestAsset
) -> tuple[RobotIngestAsset, ...]:
    return tuple(
        replacement if asset.asset_id == replacement.asset_id else asset for asset in assets
    )
