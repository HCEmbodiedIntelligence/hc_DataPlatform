"""Manifest commit, raw-source registration, media authorization, and session listing."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta
from threading import RLock
from uuid import NAMESPACE_URL, uuid5

from hc_data_platform.core.errors import ProblemException, problem
from hc_data_platform.object_storage.checksums import crc64_ecma
from hc_data_platform.object_storage.ports import ObjectStoragePort
from hc_data_platform.security.idempotency import IdempotencyStore
from hc_data_platform.workflow.models import WorkflowKind, ingest_rollout_workflow_id, workflow_id

from ..manifest import preflight_manifest
from ..models import (
    IngestProcessingMode,
    IngestTriggerStatus,
    IngestWorkflowLocator,
    ManifestDiscoveryV1,
    RawMediaAccessAuditEvent,
    RawMediaSourceV1,
    RawObjectCommittedV1,
    RolloutManifestV1,
    UploadSession,
    UploadSessionListV1,
    UploadStatus,
    manifest_object_key,
    raw_object_key,
    utc_now,
)
from ..persistence import (
    IngestPersistencePort,
)
from ..raw_sources import (
    CommittedRawSourceGraph,
    RawIngestJob,
    RawIngestJobType,
    RawSource,
    RawSourceEpisode,
    RawSourceFormat,
    RawSourceRepositoryPort,
)

_SESSION_CURSOR_VERSION = 1

from typing import Any


class _UploadCommitMediaMixin:
    storage: ObjectStoragePort
    persistence: IngestPersistencePort
    idempotency: IdempotencyStore
    raw_sources: RawSourceRepositoryPort
    discovery_ttl_seconds: int
    raw_media_ttl_seconds: int
    alternate_discovery: Any
    _rollout_locks_guard: RLock
    _rollout_locks: dict[tuple[str, str], RLock]
    _rollout_lock: Any
    _get_upload_object: Any
    _assert_source_recording_available: Any
    _write_or_reconcile_manifest: Any
    _fail: Any
    get_session: Any
    get_manifest_preflight: Any

    def commit_manifest(
        self,
        *,
        organization_id: str,
        session_id: str,
        manifest: RolloutManifestV1,
        actor_id: str = "system",
        request_id: str = "ingest-service",
    ) -> RawObjectCommittedV1:
        if not organization_id:
            raise ValueError("organization_id must not be empty")
        session = self.get_session(session_id)
        if (
            session.project_id != manifest.project_id
            or session.rollout_id != manifest.rollout_id
            or session.data_package_id != manifest.data_package_id
        ):
            raise problem(
                status=409,
                code="MANIFEST_SESSION_MISMATCH",
                title="Manifest does not match upload session",
                detail="Project and rollout identities are immutable after session creation.",
            )
        existing = self.persistence.get_committed(manifest.project_id, manifest.rollout_id)
        if existing is not None:
            if (
                existing.sha256 != manifest.sha256
                or existing.data_package_id != manifest.data_package_id
                or existing.object_key != session.object_key
            ):
                raise _rollout_content_conflict()
            if manifest.processing_mode is IngestProcessingMode.CONTINUOUS_RECORDING:
                source = manifest.source_recording
                recording_id = getattr(source, "recording_id", None)
                event = existing.model_copy(
                    update={
                        "processing_mode": manifest.processing_mode,
                        "continuous_recording_id": recording_id,
                        "workflow": None,
                    }
                )
                self.persistence.commit_raw_without_workflow(
                    session=session,
                    event=event,
                    actor_id=actor_id,
                    request_id=request_id,
                )
                self._register_raw_source(
                    organization_id=organization_id,
                    session=session,
                    manifest=manifest,
                    event=event,
                )
                return event
            workflow = self._stage_workflow_trigger(
                organization_id=organization_id,
                session=session,
                event=existing,
                actor_id=actor_id,
                request_id=request_id,
            )
            event = existing.model_copy(update={"workflow": workflow})
            self._register_raw_source(
                organization_id=organization_id,
                session=session,
                manifest=manifest,
                event=event,
            )
            return event
        if session.expected_sha256 != manifest.sha256:
            raise _rollout_content_conflict()
        if session.manifest_fingerprint != _manifest_fingerprint(manifest):
            raise _manifest_changed()
        if session.object_key != raw_object_key(manifest):
            raise _manifest_changed()
        if session.status not in {
            UploadStatus.MULTIPART_COMPLETED,
            UploadStatus.RAW_COMMITTED,
        }:
            raise problem(
                status=409,
                code="RAW_OBJECT_INCOMPLETE",
                title="Raw object is incomplete",
                detail="Complete the multipart object before committing its manifest.",
            )

        metadata = self.storage.head(session.object_key)
        if metadata is None:
            raise problem(
                status=409,
                code="RAW_OBJECT_INCOMPLETE",
                title="Raw object is incomplete",
                detail="Complete the multipart object before committing its manifest.",
            )
        if metadata.size != manifest.file_size:
            self._fail(session, "OBJECT_SIZE_MISMATCH")
            raise _integrity_problem(
                "OBJECT_SIZE_MISMATCH",
                "Object size mismatch",
                "The object size differs from the manifest.",
            )
        if metadata.crc64 is not None and metadata.crc64 != manifest.crc64:
            self._fail(session, "CRC64_MISMATCH")
            raise _integrity_problem(
                "CRC64_MISMATCH",
                "CRC64 mismatch",
                "The storage service CRC64 differs from the manifest.",
            )

        digest = hashlib.sha256()
        streamed_crc64 = 0 if metadata.crc64 is None else None
        streamed_size = 0
        for chunk in self.storage.read_chunks(session.object_key):
            streamed_size += len(chunk)
            digest.update(chunk)
            if streamed_crc64 is not None:
                streamed_crc64 = crc64_ecma(chunk, streamed_crc64)
        if streamed_size != manifest.file_size:
            self._fail(session, "OBJECT_SIZE_MISMATCH")
            raise _integrity_problem(
                "OBJECT_SIZE_MISMATCH",
                "Object size mismatch",
                "The streamed object size differs from the manifest.",
            )
        if streamed_crc64 is not None and streamed_crc64 != manifest.crc64:
            self._fail(session, "CRC64_MISMATCH")
            raise _integrity_problem(
                "CRC64_MISMATCH",
                "CRC64 mismatch",
                "The server-streamed CRC64 differs from the manifest.",
            )
        actual_sha256 = digest.hexdigest()
        if actual_sha256 != manifest.sha256:
            self._fail(session, "SHA256_MISMATCH")
            raise _integrity_problem(
                "SHA256_MISMATCH",
                "SHA-256 mismatch",
                "The server-computed content digest differs from the manifest.",
            )

        event = RawObjectCommittedV1(
            project_id=manifest.project_id,
            region_code=session.region_code,
            rollout_id=manifest.rollout_id,
            data_package_id=manifest.data_package_id,
            object_key=session.object_key,
            manifest_key=manifest_object_key(session.object_key),
            sha256=manifest.sha256,
            file_size=manifest.file_size,
            processing_mode=manifest.processing_mode,
            continuous_recording_id=getattr(manifest.source_recording, "recording_id", None),
        )
        self._write_or_reconcile_manifest(event.manifest_key, manifest)
        if manifest.processing_mode is IngestProcessingMode.CONTINUOUS_RECORDING:
            self.persistence.commit_raw_without_workflow(
                session=session,
                event=event,
                actor_id=actor_id,
                request_id=request_id,
            )
            self._register_raw_source(
                organization_id=organization_id,
                session=session,
                manifest=manifest,
                event=event,
            )
            return event
        workflow = self._stage_workflow_trigger(
            organization_id=organization_id,
            session=session,
            event=event,
            actor_id=actor_id,
            request_id=request_id,
        )
        event = event.model_copy(update={"workflow": workflow})
        self._register_raw_source(
            organization_id=organization_id,
            session=session,
            manifest=manifest,
            event=event,
        )
        return event

    def _register_raw_source(
        self,
        *,
        organization_id: str,
        session: UploadSession,
        manifest: RolloutManifestV1,
        event: RawObjectCommittedV1,
    ) -> None:
        """Register MCAP/capture Raw using the same graph as native LeRobot."""

        raw_source_id = f"upload-{session.session_id.replace('-', '')}"
        is_continuous = manifest.processing_mode is IngestProcessingMode.CONTINUOUS_RECORDING
        source_format = RawSourceFormat.CAPTURE_BUNDLE if is_continuous else RawSourceFormat.MCAP
        job_type = (
            RawIngestJobType.CONTINUOUS_RECORDING_DISCOVERY
            if is_continuous
            else RawIngestJobType.DIRECT_EPISODE_INGEST
        )
        adapter_name = "capture_bundle" if is_continuous else "mcap"
        now = event.committed_at
        episodes = (
            ()
            if is_continuous
            else (
                RawSourceEpisode(
                    organization_id=organization_id,
                    project_id=session.project_id,
                    region_code=session.region_code,
                    raw_source_id=raw_source_id,
                    episode_id=session.rollout_id,
                    source_episode_index=0,
                    created_at=now,
                    updated_at=now,
                ),
            )
        )
        self.raw_sources.register_committed(
            CommittedRawSourceGraph(
                source=RawSource(
                    raw_source_id=raw_source_id,
                    organization_id=organization_id,
                    project_id=session.project_id,
                    region_code=session.region_code,
                    upload_id=session.session_id,
                    collection_task_id=manifest.task_id,
                    robot_id=manifest.robot_id,
                    source_format=source_format,
                    source_format_version="v1" if is_continuous else "1.0",
                    manifest_key=event.manifest_key,
                    storage_prefix=(
                        event.object_key.rsplit("/", 1)[0]
                        if "/" in event.object_key
                        else event.object_key
                    ),
                    content_hash=event.sha256,
                    file_count=1,
                    total_bytes=event.file_size,
                    created_at=session.created_at,
                    committed_at=now,
                    updated_at=now,
                ),
                episodes=episodes,
                job=RawIngestJob(
                    organization_id=organization_id,
                    project_id=session.project_id,
                    region_code=session.region_code,
                    job_id=f"raw-job-{session.session_id.replace('-', '')}",
                    raw_source_id=raw_source_id,
                    workflow_id=(None if event.workflow is None else event.workflow.workflow_id),
                    job_type=job_type,
                    adapter_name=adapter_name,
                    created_at=session.created_at,
                    updated_at=now,
                ),
            )
        )

    def _stage_workflow_trigger(
        self,
        *,
        organization_id: str,
        session: UploadSession,
        event: RawObjectCommittedV1,
        actor_id: str,
        request_id: str,
    ) -> IngestWorkflowLocator:
        locator = ingest_rollout_workflow_id(
            organization_id,
            session.project_id,
            session.region_code,
            session.rollout_id,
        )
        trigger = IngestWorkflowLocator(
            event_id=str(uuid5(NAMESPACE_URL, f"hc-data-platform:{locator}")),
            workflow_id=locator,
            status=IngestTriggerStatus.PENDING,
        )
        existing = self.persistence.get_workflow_trigger(session.session_id)
        if existing is not None:
            legacy = workflow_id(
                WorkflowKind.INGEST_ROLLOUT,
                session.project_id,
                f"{session.region_code}/{session.rollout_id}",
            )
            if existing.workflow_id not in {locator, legacy}:
                raise _rollout_content_conflict()
            # A upload acknowledgement may be retried across a deployment. Keep
            # its persisted identity so an old trigger is not replaced by v2.
            trigger = existing
        return self.persistence.commit_raw_and_stage_workflow(
            session=session,
            event=event,
            workflow=trigger,
            actor_id=actor_id,
            request_id=request_id,
        )

    def get_manifest_discovery_for_rollout(
        self,
        *,
        project_id: str,
        region_code: str,
        rollout_id: str,
    ) -> ManifestDiscoveryV1:
        """Expose persisted Manifest discovery without disclosing upload-session details."""

        session = self.persistence.find_session(project_id, rollout_id)
        if session is None:
            alternate = self._alternate_manifest_discovery
            discovery = (
                None
                if alternate is None
                else alternate.find(
                    project_id=project_id,
                    region_code=region_code,
                    rollout_id=rollout_id,
                )
            )
            if discovery is not None:
                return discovery
            raise problem(
                status=404,
                code="UPLOAD_SESSION_NOT_FOUND",
                title="Upload session not found",
                detail="No upload session exists for this rollout in the selected Region.",
            )
        if session.region_code != region_code:
            raise problem(
                status=404,
                code="UPLOAD_SESSION_NOT_FOUND",
                title="Upload session not found",
                detail="No upload session exists for this rollout in the selected Region.",
            )
        preflight = self.get_manifest_preflight(session.session_id)
        return preflight.discovery.model_copy(update={"robot_id": preflight.identifiers.robot_id})

    def authorize_raw_media(
        self,
        *,
        session_id: str,
        actor_id: str,
        request_id: str,
    ) -> RawMediaSourceV1:
        """Issue an audited, short-lived read handle only for a committed Raw capture."""

        session = self.get_session(session_id)
        committed = self.persistence.get_committed(session.project_id, session.rollout_id)
        if (
            session.status is not UploadStatus.RAW_COMMITTED
            or committed is None
            or committed.region_code != session.region_code
            or committed.object_key != session.object_key
            or committed.sha256 != session.expected_sha256
        ):
            raise problem(
                status=409,
                code="RAW_MEDIA_NOT_COMMITTED",
                title="Raw media is not committed",
                detail="The Raw capture must be committed before it can be inspected.",
            )
        metadata = self.storage.head(session.object_key)
        if metadata is None or metadata.size != committed.file_size:
            raise problem(
                status=409,
                code="RAW_MEDIA_NOT_AVAILABLE",
                title="Raw media is unavailable",
                detail="The committed Raw capture is not available from object storage.",
            )
        expires_at = utc_now() + timedelta(seconds=self.raw_media_authorization_ttl_seconds)
        download_url = self.storage.presign_read(
            session.object_key,
            self.raw_media_authorization_ttl_seconds,
        )
        self.persistence.record_raw_media_access(
            RawMediaAccessAuditEvent(
                project_id=session.project_id,
                region_code=session.region_code,
                actor_id=actor_id,
                request_id=request_id,
                session_id=session.session_id,
                rollout_id=session.rollout_id,
                byte_length=committed.file_size,
                occurred_at=utc_now(),
            )
        )
        preflight = self.get_manifest_preflight(session_id)
        continuous = preflight.manifest.processing_mode is IngestProcessingMode.CONTINUOUS_RECORDING
        primary_role = "CAPTURE_BUNDLE" if continuous else "RAW_MCAP"
        primary = next(item for item in preflight.files if item.role == primary_role)
        return RawMediaSourceV1(
            format="CAPTURE_BUNDLE" if continuous else "MCAP",
            media_type=primary.media_type if continuous else "application/x-mcap",
            download_url=download_url,
            expires_at=expires_at,
            byte_length=committed.file_size,
            sha256=committed.sha256,
        )

    def list_sessions(
        self,
        project_id: str,
        region_code: str,
        *,
        status: UploadStatus | None = None,
        data_package_id: str | None = None,
        task_ids: tuple[str, ...] | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> UploadSessionListV1:
        after = self._decode_session_cursor(
            cursor,
            project_id=project_id,
            region_code=region_code,
            status=status,
            data_package_id=data_package_id,
        )
        rows = self.persistence.list_sessions(
            project_id,
            region_code,
            status=None if status is None else status.value,
            data_package_id=data_package_id,
            after=after,
            **({"task_ids": task_ids} if task_ids is not None else {}),
            limit=limit + 1,
        )
        has_more = len(rows) > limit
        page = rows[:limit]
        next_cursor = None
        if has_more and page:
            last = page[-1]
            next_cursor = self._cursor.encode(
                {
                    "v": _SESSION_CURSOR_VERSION,
                    "project_id": project_id,
                    "region_code": region_code,
                    "status": None if status is None else status.value,
                    "data_package_id": data_package_id,
                    "updated_at": last.updated_at.isoformat(),
                    "session_id": last.session_id,
                }
            )
        return UploadSessionListV1(items=tuple(page), total=len(page), next_cursor=next_cursor)

    def _decode_session_cursor(
        self,
        cursor: str | None,
        *,
        project_id: str,
        region_code: str,
        status: UploadStatus | None,
        data_package_id: str | None,
    ) -> tuple[datetime, str] | None:
        if cursor is None:
            return None
        payload = self._cursor.decode(cursor)
        if (
            payload.get("v") != _SESSION_CURSOR_VERSION
            or payload.get("project_id") != project_id
            or payload.get("region_code") != region_code
            or payload.get("status") != (None if status is None else status.value)
            or payload.get("data_package_id") != data_package_id
        ):
            raise problem(
                status=400,
                code="INVALID_CURSOR",
                title="Invalid pagination cursor",
                detail="The cursor does not match this upload-session query.",
            )
        updated_at = payload.get("updated_at")
        session_id = payload.get("session_id")
        if not isinstance(updated_at, str) or not isinstance(session_id, str):
            raise problem(
                status=400,
                code="INVALID_CURSOR",
                title="Invalid pagination cursor",
                detail="The cursor does not contain an upload-session position.",
            )
        try:
            parsed_updated_at = datetime.fromisoformat(updated_at)
        except ValueError as exc:
            raise problem(
                status=400,
                code="INVALID_CURSOR",
                title="Invalid pagination cursor",
                detail="The cursor does not contain a valid upload-session timestamp.",
            ) from exc
        if parsed_updated_at.tzinfo is None or not session_id:
            raise problem(
                status=400,
                code="INVALID_CURSOR",
                title="Invalid pagination cursor",
                detail="The cursor does not contain a valid upload-session position.",
            )
        return parsed_updated_at, session_id



def _manifest_fingerprint(manifest: RolloutManifestV1) -> str:
    return preflight_manifest(manifest).manifest_fingerprint


def _manifest_changed() -> ProblemException:
    return problem(
        status=409,
        code="MANIFEST_CHANGED",
        title="Manifest changed after upload registration",
        detail="The complete manifest must match the value used to create the upload session.",
    )


def _rollout_content_conflict() -> ProblemException:
    return problem(
        status=409,
        code="ROLLOUT_CONTENT_CONFLICT",
        title="Rollout content conflict",
        detail="This rollout id was already registered with different content.",
    )


def _invalid_state(session: UploadSession, operation: str) -> ProblemException:
    return problem(
        status=409,
        code="UPLOAD_SESSION_STATE_CONFLICT",
        title="Upload session state conflict",
        detail=f"Cannot {operation} while the session is {session.status.value}.",
        details={"status": session.status.value},
    )


def _integrity_problem(code: str, title: str, detail: str) -> ProblemException:
    return problem(status=422, code=code, title=title, detail=detail)
