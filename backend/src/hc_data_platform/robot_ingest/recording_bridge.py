"""Adopt verified robot Raw objects into the existing platform slicing workbench.

No bytes are re-uploaded and no Episode is fabricated before human slicing.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import contextmanager, suppress
from uuid import NAMESPACE_URL, uuid5

from temporalio import activity
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError

from hc_data_platform.continuous_recordings.asset_models import RecordingAsset, RecordingUpload
from hc_data_platform.continuous_recordings.models import (
    RecordingScope,
)
from hc_data_platform.continuous_recordings.registration import (
    PostgresRecordingRegistration,
    RecordingRegistrationConflict,
    RecordingRegistrationPort,
    VerifiedRecordingFacts,
)
from hc_data_platform.core.context import (
    RequestContext,
    bind_request_context,
    reset_request_context,
)
from hc_data_platform.core.events import DomainEventEnvelope
from hc_data_platform.core.execution import ExecutionScope
from hc_data_platform.security.audit import canonical_hash

from .internal.recording_heartbeat import recording_heartbeat
from .models import RobotIngestUpload
from .recording_contract import OpenArmRawRecordingUpload, OpenArmRecordingComplete

EVENT_TYPE = "robot.recording.register.requested.v1"


class RecordingBridgeError(RuntimeError):
    code = "ROBOT_RECORDING_REGISTRATION_FAILED"


ELIGIBLE_UPLOAD_STATE = "COMMITTED"
ELIGIBLE_SOURCE_FORMAT = "CAPTURE_BUNDLE"
ELIGIBLE_SOURCE_FORMAT_VERSION = "2"
ELIGIBLE_CAPTURE_MODE = "CONTINUOUS"
ELIGIBLE_OPENARM_RECORDING_VERSIONS = frozenset({1, 2})


def diagnose_bridge_eligibility(upload) -> tuple[bool, tuple[str, ...]]:
    """Evaluate robot recording bridge admission criteria and return rejection reasons."""
    reasons: list[str] = []
    state = getattr(upload.state, "value", upload.state)
    if state != ELIGIBLE_UPLOAD_STATE:
        reasons.append(f"upload state must be {ELIGIBLE_UPLOAD_STATE}, got {state!r}")
    if upload.source_format != ELIGIBLE_SOURCE_FORMAT:
        reasons.append(
            f"source_format must be {ELIGIBLE_SOURCE_FORMAT}, got {upload.source_format!r}"
        )
    if upload.source_format_version != ELIGIBLE_SOURCE_FORMAT_VERSION:
        reasons.append(
            f"source_format_version must be {ELIGIBLE_SOURCE_FORMAT_VERSION}, "
            f"got {upload.source_format_version!r}"
        )
    capture_mode = getattr(upload.capture_mode, "value", upload.capture_mode)
    if capture_mode != ELIGIBLE_CAPTURE_MODE:
        reasons.append(
            f"capture_mode must be {ELIGIBLE_CAPTURE_MODE}, got {capture_mode!r}"
        )
    format_metadata = getattr(getattr(upload, "manifest", None), "format_metadata", None)
    openarm_recording = (
        format_metadata.get("openarm_recording") if isinstance(format_metadata, dict) else None
    )
    version = (
        openarm_recording.get("version") if isinstance(openarm_recording, dict) else None
    )
    if version not in ELIGIBLE_OPENARM_RECORDING_VERSIONS:
        reasons.append(
            "manifest.format_metadata.openarm_recording.version must be in "
            f"{sorted(ELIGIBLE_OPENARM_RECORDING_VERSIONS)}, got {version!r}"
        )
    return not reasons, tuple(reasons)


def eligible(upload) -> bool:
    return diagnose_bridge_eligibility(upload)[0]


def enqueue(cursor, upload):
    event = DomainEventEnvelope(
        event_id=str(uuid5(NAMESPACE_URL, "recording-register:" + upload.upload_id)),
        event_type=EVENT_TYPE,
        aggregate_type="raw_source",
        aggregate_id=upload.raw_source_id,
        organization_id=upload.target.organization_id,
        project_id=upload.target.project_id,
        region_code=upload.target.region_code,
        payload={"upload_id": upload.upload_id},
    )
    cursor.execute(
        """INSERT INTO core.outbox_events
        (event_id,organization_id,project_id,region_code,event_type,envelope,occurred_at,available_at)
        VALUES (%s,%s,%s,%s,%s,%s::jsonb,%s,%s) ON CONFLICT (event_id) DO NOTHING""",
        (
            event.event_id,
            event.organization_id,
            event.project_id,
            event.region_code,
            event.event_type,
            event.model_dump_json(),
            event.occurred_at,
            event.occurred_at,
        ),
    )


@contextmanager
def scope_context(organization_id, project_id, region_code):
    token = bind_request_context(
        RequestContext(
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            subject_id="robot-recording-bridge",
            service_identity=True,
        )
    )
    try:
        yield
    finally:
        reset_request_context(token)


def recording_upload_id(upload_id):
    return uuid5(NAMESPACE_URL, "robot-recording:" + upload_id)


class RecordingOutboxHandler:
    EVENT_TYPE = EVENT_TYPE

    def __init__(
        self,
        connections,
        storage,
        client=None,
        task_queue=None,
        *,
        registrations: RecordingRegistrationPort,
        execution_scope: ExecutionScope | None = None,
    ):
        self.connections, self.storage = connections, storage
        self.registrations = registrations
        self.execution_scope = execution_scope
        self.client, self.task_queue = client, task_queue

    async def __call__(self, event):
        if self.client is None:
            await asyncio.to_thread(self.adopt, event)
            return
        with suppress(WorkflowAlreadyStartedError):
            await self.client.start_workflow(
                "RobotRecordingWorkflow",
                event.model_dump(mode="json"),
                id="robot-recording-" + event.event_id,
                task_queue=self.task_queue,
                id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY,
            )

    @activity.defn(name="robot.recording.prepare")
    def prepare(self, value):
        if self.execution_scope is None:
            raise RuntimeError("recording activity execution scope is not configured")

        event = DomainEventEnvelope.model_validate(value)
        with (
            self.execution_scope(
                event.project_id,
                event.region_code,
                event.aggregate_id,
                organization_id=event.organization_id,
            ),
            recording_heartbeat() as checkpoint,
        ):
            activity.logger.info(
                "Recording preparation started (attempt %s)", activity.info().attempt
            )
            self.adopt(event, progress=checkpoint)

    @activity.defn(name="robot.recording.failed")
    def failed(self, value):
        if self.execution_scope is None:
            raise RuntimeError("recording activity execution scope is not configured")

        event = DomainEventEnvelope.model_validate(value)
        if "mcap_processing_id" in event.payload:
            from hc_data_platform.lerobot_imports.mcap_processing import mark_failed
            with self.execution_scope(event.project_id, event.region_code, event.aggregate_id,
                                      organization_id=event.organization_id):
                mark_failed(self.connections, event)
            return
        with (
            self.execution_scope(
                event.project_id,
                event.region_code,
                event.aggregate_id,
                organization_id=event.organization_id,
            ),
            self.connections() as db,
        ):
            db.execute(
                """UPDATE ingest.raw_ingest_jobs SET status='FAILED',
                last_error_code='RAW_RECORDING_PREPARATION_FAILED',updated_at=clock_timestamp()
                WHERE organization_id=%s AND project_id=%s AND region_code=%s AND raw_source_id=%s
                AND status<>'SUCCEEDED'""",
                (event.organization_id, event.project_id, event.region_code, event.aggregate_id),
            )
            db.commit()

    def _json_asset(self, asset):
        if asset.expected_size_bytes > 16 * 1024 * 1024:
            raise RecordingBridgeError("recording metadata exceeds limit")
        value = bytearray()
        for chunk in self.storage.read_chunks(asset.object_key):
            if len(value) + len(chunk) > asset.expected_size_bytes:
                raise RecordingBridgeError("recording metadata exceeds declared size")
            value.extend(chunk)
        if (
            len(value) != asset.expected_size_bytes
            or hashlib.sha256(value).hexdigest() != asset.expected_sha256
        ):
            raise RecordingBridgeError("recording metadata differs from verified receipt")
        return json.loads(value)

    def adopt(self, event, progress=lambda: None):
        if event.event_type != EVENT_TYPE:
            raise RecordingBridgeError("unexpected event")
        scope = (event.organization_id, event.project_id, event.region_code)
        if "mcap_processing_id" in event.payload:
            from hc_data_platform.lerobot_imports.mcap_processing import process_file
            with scope_context(*scope):
                return process_file(self, event, progress)
        with scope_context(*scope), self.connections() as connection, connection.cursor() as cursor:
            cursor.execute(
                """SELECT upload_document FROM ingest.robot_ingest_uploads
                WHERE organization_id=%s
                AND project_id=%s
                AND region_code=%s
                AND upload_id=%s FOR UPDATE""",
                (*scope, event.payload["upload_id"]),
            )
            row = cursor.fetchone()
            if row is None:
                raise RecordingBridgeError("upload not found in event scope")
            upload = RobotIngestUpload.model_validate(row[0])
            if not eligible(upload) or upload.raw_source_id != event.aggregate_id:
                raise RecordingBridgeError("source is not a supported completed recording")
            marker_path = upload.manifest.format_metadata["openarm_recording"]["marker_path"]
            assets = {a.path: a for a in upload.assets}
            if marker_path not in assets or any(
                a.state.value != "COMPLETED" for a in assets.values()
            ):
                raise RecordingBridgeError("assets not verified")
            marker = self._json_asset(assets[marker_path])
            command = OpenArmRecordingComplete.model_validate(marker).recording_upload
            if (
                command.robot_id != upload.authenticated_robot_id
                or command.robot_id != upload.request_robot_id
                or command.collection_task_id != upload.target.collection_task_id
                or marker["robot_id"] != command.robot_id
                or marker["collection_task_id"] != command.collection_task_id
                or marker["local_robot_id"] != command.device_id
                or command.capture_started_at != upload.manifest.capture_started_at
                or command.capture_ended_at != upload.manifest.capture_ended_at
                or command.recording_id != upload.manifest.format_metadata["recording_id"]
            ):
                raise RecordingBridgeError("recording attribution mismatch")
            if {a.path for a in command.assets} != (set(assets) - {marker_path}):
                raise RecordingBridgeError("recording inventory mismatch")
            if marker["content_sha256"] != canonical_hash(marker["recording_upload"]["assets"]):
                raise RecordingBridgeError("recording seal mismatch")
            raw = isinstance(command, OpenArmRawRecordingUpload)
            config = None if raw else command.recording_config
            if not raw and (
                config.recorder_version != "openarm-session/v2"
                or not {
                    "/observation/state",
                    "/action",
                    "/openarm/capture_validity",
                }
                <= {s.topic for s in config.sensors if s.required}
            ):
                raise RecordingBridgeError("recording validity sources are required")
            declarations = {a.path: a for a in upload.manifest.assets}
            for declared in command.assets:
                actual = assets[declared.path]
                if (
                    declared.size,
                    declared.sha256,
                    str(declared.crc64),
                    declared.role.value,
                    declared.camera_id,
                ) != (
                    actual.expected_size_bytes,
                    actual.expected_sha256,
                    str(actual.expected_crc64),
                    actual.role,
                    declarations[declared.path].camera_id,
                ):
                    raise RecordingBridgeError("recording asset receipt mismatch")
                if declared.role.value == "RECORDING_CONFIG" and self._json_asset(
                    actual
                ) != command.recording_config.model_dump(mode="json"):
                    # JSON nanoseconds may be supplied as int or string. Compare typed documents.
                    from hc_data_platform.continuous_recordings.asset_models import (
                        RecordingConfigurationV1,
                    )

                    if (
                        RecordingConfigurationV1.model_validate(self._json_asset(actual))
                        != command.recording_config
                    ):
                        raise RecordingBridgeError("recording configuration mismatch")
            if raw:
                from .raw_recording import materialize

                if (
                    (upload.processing_config_snapshot or {}).get("error")
                    == "CAPTURE_FORMAT_UNSUPPORTED"
                ):
                    from hc_data_platform.capture_schemes.processing import (
                        require_snapshot,
                        resolve_raw_snapshot,
                    )

                    # Use the separately recorded recovery for this processing
                    # attempt; the original upload document stays unchanged.
                    upload = upload.model_copy(
                        update={
                            "processing_config_snapshot": require_snapshot(
                                resolve_raw_snapshot(cursor, scope, upload.raw_source_id)
                            )
                        }
                    )

                # Replaying an already registered recording must preserve its
                # committed derivation even when the running encoder has changed.
                pinned = self.registrations.find_upload(
                    cursor,
                    RecordingScope(
                        organization_id=scope[0], project_id=scope[1], region_code=scope[2]
                    ),
                    recording_upload_id(upload.upload_id),
                )
                if pinned and (
                    pinned.status.value != "COMMITTED"
                    or (
                        pinned.scope.organization_id,
                        pinned.scope.project_id,
                        pinned.scope.region_code,
                    )
                    != scope
                    or pinned.upload_id != recording_upload_id(upload.upload_id)
                ):
                    raise RecordingBridgeError("existing recording receipt differs from its scope")
                pinned_objects = None
                if pinned:
                    pinned_objects = self.registrations.object_keys(
                        cursor, pinned.scope, pinned.upload_id
                    )
                command, assets = materialize(
                    self.storage,
                    upload,
                    marker,
                    command,
                    assets,
                    progress,
                    expected_command=pinned.command if pinned else None,
                    expected_objects=pinned_objects,
                )
            # The authenticated ingest service owns the collection job. Keep the
            # original client marker immutable and project the authoritative job.
            progress()
            command = command.model_copy(update={"collection_job_id": upload.collection_job_id})
            target = RecordingScope(
                organization_id=scope[0], project_id=scope[1], region_code=scope[2]
            )
            uid = recording_upload_id(upload.upload_id)
            now = upload.committed_at
            recorded = RecordingUpload(
                scope=target,
                upload_id=uid,
                command=command,
                manifest_sha256=canonical_hash(command.model_dump(mode="json")),
                status="COMMITTED",
                created_by=upload.authenticated_robot_id,
                created_at=now,
                updated_at=now,
            )
            projected = []
            for declared in command.assets:
                actual = assets[declared.path]
                asset = RecordingAsset(
                    scope=target,
                    upload_id=uid,
                    asset_id=uuid5(uid, declared.path),
                    manifest=declared,
                    object_key=actual.object_key,
                    multipart_upload_id=actual.multipart_upload_id,
                    status="COMMITTED",
                    object_etag=actual.etag,
                    committed_at=now,
                )
                projected.append(asset)
            from hc_data_platform.continuous_recordings.previews import prepare_recording_previews

            prepare_recording_previews(self.storage, recorded, tuple(projected), progress)
            try:
                self.registrations.register(
                    cursor, VerifiedRecordingFacts(recorded, tuple(projected))
                )
            except RecordingRegistrationConflict as exc:
                raise RecordingBridgeError(str(exc)) from exc
            cursor.execute(
                """UPDATE ingest.raw_ingest_jobs
                SET status='SUCCEEDED',last_error_code=NULL,updated_at=clock_timestamp()
                WHERE organization_id=%s
                AND project_id=%s
                AND region_code=%s
                AND raw_source_id=%s""",
                (*scope, upload.raw_source_id),
            )
            connection.commit()


def result(connections, upload):
    with (
        scope_context(
            upload.target.organization_id, upload.target.project_id, upload.target.region_code
        ),
        connections() as connection,
        connection.cursor() as cursor,
    ):
        row = PostgresRecordingRegistration.state_for_upload(
            cursor,
            RecordingScope(
                organization_id=upload.target.organization_id,
                project_id=upload.target.project_id,
                region_code=upload.target.region_code,
            ),
            recording_upload_id(upload.upload_id),
        )
        cursor.execute(
            """SELECT last_error_code,publish_attempts FROM core.outbox_events
            WHERE organization_id=%s AND project_id=%s AND region_code=%s AND event_id=%s""",
            (
                upload.target.organization_id,
                upload.target.project_id,
                upload.target.region_code,
                str(uuid5(NAMESPACE_URL, "recording-register:" + upload.upload_id)),
            ),
        )
        delivery = cursor.fetchone()
        cursor.execute(
            """SELECT status,last_error_code FROM ingest.raw_ingest_jobs
            WHERE organization_id=%s AND project_id=%s AND region_code=%s AND raw_source_id=%s""",
            (
                upload.target.organization_id,
                upload.target.project_id,
                upload.target.region_code,
                upload.raw_source_id,
            ),
        )
        job = cursor.fetchone()
    failed = not row and job and job[0] == "FAILED"
    return {
        "upload_id": upload.upload_id,
        "raw_source_id": upload.raw_source_id,
        "recording_id": row[0] if row else None,
        "status": ("AWAITING_SLICE" if row[1] == "READY_FOR_SLICING" else row[1])
        if row
        else "FAILED"
        if failed
        else "REGISTERING",
        "page_path": "/recordings/" + row[0] + "/slice" if row else None,
        "terminal": bool(row or failed),
        "poll_after_seconds": 0 if row or failed else 5,
        "error_code": job[1] if failed else delivery[0] if delivery and not row else None,
        "registration_attempts": int(delivery[1]) if delivery else 0,
    }


def retry(connections, upload, request_id):
    """One retry event per request ID; retain the Raw and derivation receipt."""
    from hc_data_platform.capture_schemes.recovery import recover_for_retry
    from hc_data_platform.core.context import current_request_context

    actor = current_request_context().subject_id or "processing-retry"
    scope = (upload.target.organization_id, upload.target.project_id, upload.target.region_code)
    with scope_context(*scope), connections() as db:
        job = db.execute(
            """SELECT status FROM ingest.raw_ingest_jobs WHERE organization_id=%s AND project_id=%s
            AND region_code=%s AND raw_source_id=%s FOR UPDATE""",
            (*scope, upload.raw_source_id),
        ).fetchone()
        event = DomainEventEnvelope(
            event_id=str(
                uuid5(NAMESPACE_URL, "recording-retry:" + upload.upload_id + ":" + request_id)
            ),
            event_type=EVENT_TYPE,
            aggregate_type="raw_source",
            aggregate_id=upload.raw_source_id,
            organization_id=scope[0],
            project_id=scope[1],
            region_code=scope[2],
            payload={"upload_id": upload.upload_id},
        )
        if job and job[0] == "FAILED":
            if upload.processing_config_snapshot is not None:
                recover_for_retry(db, scope, upload.raw_source_id, actor)
            inserted = db.execute(
                """INSERT INTO core.outbox_events
                (event_id,organization_id,project_id,region_code,event_type,envelope,occurred_at,available_at)
                VALUES (%s,%s,%s,%s,%s,%s::jsonb,%s,%s)
                ON CONFLICT DO NOTHING RETURNING event_id""",
                (
                    event.event_id,
                    *scope,
                    event.event_type,
                    event.model_dump_json(),
                    event.occurred_at,
                    event.occurred_at,
                ),
            ).fetchone()
            if inserted:
                db.execute(
                    """UPDATE ingest.raw_ingest_jobs SET status='PENDING',last_error_code=NULL,
                    updated_at=clock_timestamp()
                    WHERE organization_id=%s AND project_id=%s AND region_code=%s
                    AND raw_source_id=%s""",
                    (*scope, upload.raw_source_id),
                )
        db.commit()
