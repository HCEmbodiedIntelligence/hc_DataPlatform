"""Durable standalone MCAP preparation; shares recording registration with robots."""

import json
import logging
import re
from pathlib import Path
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5

from hc_data_platform.continuous_recordings.mcap_native import (
    VERSION,
    McapProcessingConfig,
)
from hc_data_platform.core.errors import problem
from hc_data_platform.core.events import DomainEventEnvelope
from hc_data_platform.hc_lerobot.recording_time import (
    DEFAULT_TRAINING_ALIGNMENT,
)
from hc_data_platform.quality.processing_errors import recording_preparation_error
from hc_data_platform.quality.recording_diagnostics import preparation_problem
from hc_data_platform.security.audit import canonical_hash

from .configuration import connections, validate_target
from .internal.mcap_discard import _discard_file_impl
from .internal.mcap_worker import (
    INTERMEDIATE_VERSION as INTERMEDIATE_VERSION,
)
from .internal.mcap_worker import (
    _file_identity as _file_identity,
)
from .internal.mcap_worker import (
    _intermediate_objects as _intermediate_objects,
)
from .internal.mcap_worker import (
    _log_stage as _log_stage,
)
from .internal.mcap_worker import (
    _native_timing_compatible as _native_timing_compatible,
)
from .internal.mcap_worker import (
    _prepare_previews as _prepare_previews,
)
from .internal.mcap_worker import (
    _process_file_impl,
)
from .internal.mcap_worker import (
    _publish_derived as _publish_derived,
)
from .robot_eligibility import import_robots

_logger = logging.getLogger(__name__)


def profile(scope, robot_id, config=None):
    organization_id, project_id, region_code = scope
    with connections()() as db:
        exists = import_robots(db, organization_id, project_id, region_code, robot_id)
        if not exists:
            raise problem(
                status=404,
                code="MCAP_ROBOT_NOT_FOUND",
                title="机器人不存在",
                detail="请选择当前范围内已启用的机器人。",
            )
        if config is not None:
            raise problem(
                status=409,
                code="ROBOT_CONFIG_MOVED",
                title="配置入口已迁移",
                detail=f"请在机器人实例 {robot_id} 的采集与解析配置中保存草稿、验证并发布版本。",
            )
        row = db.execute(
            """SELECT configuration FROM ingest.mcap_robot_profiles
            WHERE organization_id=%s AND project_id=%s AND region_code=%s AND robot_id=%s""",
            (*scope, robot_id),
        ).fetchone()
    return McapProcessingConfig.model_validate(row[0] if row else {})



def progress(scope, raw_id, manifest=None):
    with connections()() as db:
        rows = db.execute(
            (
                """SELECT
                processing_id,source_path,status,error,recording_id,attempts,updated_at,robot_id,configuration,config_reference
                - 'validation' ,channel_inventory,collection_task_id,discarded_at FROM
                ingest.mcap_processing_files WHERE organization_id=%s AND project_id=%s AND
                region_code=%s AND raw_source_id=%s ORDER BY source_path,created_at
                DESC,processing_id"""
            ),
            (*scope, raw_id),
        ).fetchall()
        receipt = db.execute(
            """SELECT upload_document FROM ingest.robot_ingest_uploads
            WHERE organization_id=%s AND project_id=%s AND region_code=%s AND raw_source_id=%s""",
            (*scope, raw_id),
        ).fetchone()
        source = db.execute(
            (
                """SELECT s.robot_id,s.collection_task_id,j.last_error_code,s.processing_status,j.status FROM
                ingest.raw_sources s JOIN ingest.raw_ingest_jobs j
                USING(organization_id,project_id,region_code,raw_source_id) WHERE
                s.organization_id=%s AND s.project_id=%s AND s.region_code=%s AND
                s.raw_source_id=%s"""
            ),
            (*scope, raw_id),
        ).fetchone()
        owner_row = db.execute(
            """SELECT robotics.robot_reference_owner(organization_id,'raw',project_id,
            region_code,raw_source_id,robot_id) FROM ingest.raw_sources
            WHERE organization_id=%s AND project_id=%s AND region_code=%s AND raw_source_id=%s""",
            (*scope, raw_id),
        ).fetchone()
        link = db.execute(
            """SELECT canonical_episode_id,evidence FROM ingest.recording_source_links
            WHERE organization_id=%s AND project_id=%s AND region_code=%s AND raw_source_id=%s""",
            (*scope, raw_id),
        ).fetchone()
    history = [
        dict(
            zip(
                (
                    "processing_id",
                    "path",
                    "status",
                    "error",
                    "recording_id",
                    "attempts",
                    "updated_at",
                    "robot_id",
                    "configuration",
                    "config_reference",
                    "channel_inventory",
                    "collection_task_id",
                    "discarded_at",
                ),
                row,
                strict=True,
            )
        )
        for row in rows
    ]
    for entry in history:
        entry["error"] = recording_preparation_error(entry["error"])
    files = list(
        {f["path"]: next(x for x in history if x["path"] == f["path"]) for f in history}.values()
    )
    if not files and source and source[0] and source[1] and manifest is not None:
        resolved_manifest = manifest() if callable(manifest) else manifest
        if resolved_manifest:
            frozen = (receipt[0].get("processing_config_snapshot") or {}) if receipt else {}
            discarded = source[3] == "DISCARDED" or source[4] == "DISCARDED"
            fallback_error = (
                None if discarded else (source[2] or frozen.get("error") or "ROBOT_PROCESSING_CONFIG_REQUIRED")
            )
            files = [
                {
                    "processing_id": "receipt:" + f["path"],
                    "path": f["path"],
                    "status": "DISCARDED" if discarded else "FAILED",
                    "error": fallback_error,
                    "robot_id": source[0],
                    "collection_task_id": source[1],
                    "recording_id": None,
                    "configuration": frozen.get("configuration", {}),
                    "config_reference": {k: v for k, v in frozen.items() if k != "validation"},
                    "channel_inventory": None,
                    "attempts": 0,
                }
                for f in resolved_manifest["files"]
                if f["path"].lower().endswith(".mcap")
            ]
    for file in files:
        if file["status"] == "FAILED":
            config = file["configuration"] or {}
            diagnostic = preparation_problem(
                file["error"], file["path"], config.get("state_topic"), config.get("action_topic"),
                file["channel_inventory"], (config.get("postprocessing_rules") or {}).get("rules"),
            )
            if diagnostic:
                file["diagnosis"] = {"label": diagnostic.label, "description": diagnostic.description}
    # Current actions follow the new association; historical attempts keep their
    # original robot identity and frozen configuration.
    if owner_row and owner_row[0]:
        files = [{**file, "robot_id": owner_row[0]} for file in files]
    return {
        "files": files,
        "history": history,
        "same_recording": {"episode_id": link[0], "evidence": link[1]} if link else None,
    }



def record_rejection(db, scope, raw, manifest, command, snapshot):
    """Persist rejected dispatch evidence without enqueuing work or changing Raw bytes."""
    lock_source(db, scope, raw.raw_source_id)
    for file in manifest["files"]:
        if not file["path"].lower().endswith(".mcap"):
            continue
        ident = canonical_hash([scope, raw.raw_source_id, file["path"], snapshot, "rejected"])
        db.execute(
            (
                """INSERT INTO ingest.mcap_processing_files
                (organization_id,project_id,region_code,raw_source_id,processing_id,source_path,source_document,
                configuration,collection_task_id,robot_id,dataset_id,status,error,config_reference)
                VALUES(%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s,%s,%s,'FAILED',%s,%s::jsonb)
                ON CONFLICT DO NOTHING"""
            ),
            (
                *scope,
                raw.raw_source_id,
                ident,
                file["path"],
                json.dumps(file),
                json.dumps(snapshot.get("configuration", {})),
                command.collection_task_id,
                command.robot_id,
                raw.dataset_id,
                snapshot["error"],
                json.dumps(snapshot),
            ),
        )
    sync_source(db, scope, raw.raw_source_id)



def start(scope, raw, manifest, command, *, actor=None):
    validate_target(
        *scope,
        SimpleNamespace(
            processing_mode="PROCESS",
            source_format="MCAP",
            dataset_id=raw.dataset_id,
            collection_task_id=command.collection_task_id,
            robot_id=command.robot_id,
        ),
    )
    from hc_data_platform.capture_schemes.common import reject
    from hc_data_platform.capture_schemes.processing import resolve_raw_snapshot

    with connections()() as db:
        lock_source(db, scope, raw.raw_source_id)
        bound = db.execute(
            (
                """SELECT robotics.robot_reference_owner(organization_id,'raw',project_id,
                region_code,raw_source_id,robot_id),collection_task_id FROM ingest.raw_sources WHERE
                organization_id=%s AND project_id=%s AND region_code=%s AND raw_source_id=%s
                FOR UPDATE"""
            ),
            (*scope, raw.raw_source_id),
        ).fetchone()
        if bound and any(
            old and old != new
            for old, new in zip(bound, (command.robot_id, command.collection_task_id), strict=True)
        ):
            reject("RAW_PROCESSING_ALREADY_BOUND", "不能改变已经接收的数据所属机器人或采集任务")
        db.execute(
            (
                """UPDATE ingest.raw_sources SET
                robot_id=COALESCE(robot_id,%s),collection_task_id=%s,processing_status=CASE WHEN
                processing_status='NOT_REQUESTED' THEN 'PENDING' ELSE processing_status END
                WHERE organization_id=%s AND project_id=%s AND region_code=%s AND
                raw_source_id=%s"""
            ),
            (command.robot_id, command.collection_task_id, *scope, raw.raw_source_id),
        )
        frozen = resolve_raw_snapshot(db, scope, raw.raw_source_id)
        if (
            actor
            and frozen.get("error") == "CAPTURE_PLAN_REQUIRED"
            and manifest.get("processing_mode") == "STORE_ONLY"
            and not manifest.get("collection_task_id")
            and not manifest.get("robot_id")
        ):
            from hc_data_platform.capture_schemes.ports import unresolved_receipt
            from hc_data_platform.capture_schemes.recovery import recover_for_retry
            from hc_data_platform.core.errors import ProblemException

            try:
                with db.transaction():
                    frozen = recover_for_retry(
                        db, scope, raw.raw_source_id, actor, bind_archived_mcap=True
                    )
            except ProblemException as exc:
                frozen = unresolved_receipt(exc.problem.code, exc.problem.detail)

        dispatch_snapshot(db, scope, raw, manifest, command, frozen)
        db.commit()
    return progress(scope, raw.raw_source_id)



def dispatch_bound_source(db, raw, files):
    from hc_data_platform.capture_schemes.processing import resolve_raw_snapshot

    scope = (raw.organization_id, raw.project_id, raw.region_code)
    frozen = resolve_raw_snapshot(db, scope, raw.raw_source_id)
    dispatch_snapshot(db, scope, raw, {"files": files}, raw, frozen)



def dispatch_snapshot(db, scope, raw, manifest, command, frozen):
    if frozen.get("error"):
        db.execute(
            """UPDATE ingest.raw_ingest_jobs SET job_type='CONTINUOUS_RECORDING_DISCOVERY',
            adapter_name='mcap' WHERE organization_id=%s AND project_id=%s AND region_code=%s
            AND raw_source_id=%s AND job_type='RAW_STORAGE'""",
            (*scope, raw.raw_source_id),
        )
        record_rejection(db, scope, raw, manifest, command, frozen)
    else:
        cfg = McapProcessingConfig.model_validate(frozen["effective_adapter"]["configuration"])
        enqueue_files(db, scope, raw, manifest, command, cfg, reference=frozen)



def source_receipt(file, raw):
    return {
        "path": file["path"],
        "size": file["size"],
        "sha256": None if file.get("verification_key") else file["sha256"],
        **({"source_etag": file["source_etag"], "verification_key": file["verification_key"]}
           if file.get("verification_key") else {}),
        "object_key": file.get("object_key") or raw.storage_prefix + "/" + file["path"],
    }



def mcap_document(file, members, raw):
    from .topic_video_source import bundle_members

    document = {**source_receipt(file, raw), "processor_version": VERSION,
                "training_alignment": DEFAULT_TRAINING_ALIGNMENT}
    companions = bundle_members(file["path"], members)
    if companions:
        document["bundle_members"] = {
            relative: source_receipt(members[path], raw) for relative, path in companions.items()
        }
    companion = members.get(str(Path(file["path"]).with_suffix(".takeovers.json")))
    if companion is not None:
        document["takeover_file"] = source_receipt(companion, raw)
    return document



def _registered_identity(entry):
    result = dict(entry)
    result.pop("projection", None)
    result.pop("training_fps", None)
    if result.get("verification_key"):
        result["sha256"] = None
    if result.get("takeover_file"):
        result["takeover_file"] = _registered_identity(result["takeover_file"])
    return result



def enqueue_files(db, scope, raw, manifest, command, cfg, reference=None, *, source_paths=None):
    """Queue preparation in the caller's Raw commit transaction for every ingress."""
    files = [f for f in manifest["files"] if f["path"].lower().endswith(".mcap")
             and (source_paths is None or f["path"] in source_paths)]
    if not files:
        raise ValueError("MCAP source has no MCAP members")
    lock_source(db, scope, raw.raw_source_id)
    linked = db.execute(
        """SELECT canonical_episode_id FROM ingest.recording_source_links
        WHERE organization_id=%s AND project_id=%s AND region_code=%s AND raw_source_id=%s""",
        (*scope, raw.raw_source_id),
    ).fetchone()
    ready = db.execute(
        (
            """SELECT recording_id FROM ingest.mcap_processing_files WHERE organization_id=%s AND
            project_id=%s AND region_code=%s AND raw_source_id=%s AND status='READY'"""
        ),
        (*scope, raw.raw_source_id),
    ).fetchone()
    reprocessing = bool(reference and reference.get("reprocessing"))
    if linked and not reprocessing:
        set_source_status(db, scope, raw.raw_source_id, "FAILED", "RECORDING_ALREADY_PROCESSED")
        return
    if ready and not reprocessing:
        return  # Replays and new defaults never produce a second recording.
    db.execute(
        """UPDATE ingest.raw_ingest_jobs SET job_type='CONTINUOUS_RECORDING_DISCOVERY',
        adapter_name='mcap' WHERE organization_id=%s AND project_id=%s AND region_code=%s
        AND raw_source_id=%s""",
        (*scope, raw.raw_source_id),
    )
    members = {entry["path"]: entry for entry in manifest["files"]}
    for file in files:
        document = mcap_document(file, members, raw)
        identity = {
            "scope": scope,
            "raw": raw.raw_source_id,
            "file": document,
            "robot": command.robot_id,
            "task": command.collection_task_id,
            "config": cfg.model_dump(mode="json"),
            "config_reference": reference,
            "version": VERSION,
        }
        previous = db.execute(
            """SELECT processing_id,source_document,configuration,
            collection_task_id,robot_id,dataset_id,config_reference
            FROM ingest.mcap_processing_files WHERE organization_id=%s AND project_id=%s
              AND region_code=%s AND raw_source_id=%s AND source_path=%s
            ORDER BY created_at DESC,processing_id LIMIT 1""",
            (*scope, raw.raw_source_id, file["path"]),
        ).fetchone()
        # A delivery retry must keep the processing policy already frozen for this input.
        comparable_document = dict(document)
        if previous:
            for policy in ("training_alignment", "intermediate_version"):
                if policy in previous[1]:
                    comparable_document[policy] = previous[1][policy]
                else:
                    comparable_document.pop(policy, None)
        if previous and (_registered_identity(previous[1]), *previous[2:]) == (
            comparable_document,
            cfg.model_dump(mode="json"),
            command.collection_task_id,
            command.robot_id,
            raw.dataset_id,
            reference,
        ):
            ident = previous[0]
        else:
            # A configuration change is a new generation, including a return to an
            # earlier profile. Old workflow deliveries must never select it instead.
            if previous:
                identity["previous_processing_id"] = previous[0]
            ident = canonical_hash(identity)
        db.execute(
            """INSERT INTO ingest.mcap_processing_files
            (organization_id,project_id,region_code,raw_source_id,processing_id,source_path,
            source_document,
             configuration,collection_task_id,robot_id,dataset_id,status,config_reference)
            VALUES(%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s,%s,%s,'PENDING',%s::jsonb)
            ON CONFLICT DO NOTHING""",
            (
                *scope,
                raw.raw_source_id,
                ident,
                file["path"],
                json.dumps(document),
                cfg.model_dump_json(),
                command.collection_task_id,
                command.robot_id,
                raw.dataset_id,
                json.dumps(reference) if reference else None,
            ),
        )
        enqueue_attempt(db, scope, raw.raw_source_id, ident)
    sync_source(db, scope, raw.raw_source_id)



def enqueue_attempt(db, scope, raw_id, ident):
    """Retry the existing immutable inputs and issue one event per attempt."""
    from hc_data_platform.robot_ingest.recording_bridge import EVENT_TYPE

    state = db.execute(
        """SELECT status,attempts FROM ingest.mcap_processing_files

        WHERE organization_id=%s AND project_id=%s
        AND region_code=%s
        AND processing_id=%s FOR UPDATE""",
        (*scope, ident),
    ).fetchone()
    if state[0] in {"READY", "RUNNING"}:
        return
    attempt = state[1] + (state[0] == "FAILED")
    db.execute(
        """UPDATE ingest.mcap_processing_files
        SET status='PENDING',error=NULL,attempts=%s,updated_at=now()

        WHERE organization_id=%s AND project_id=%s
        AND region_code=%s
        AND processing_id=%s""",
        (attempt, *scope, ident),
    )
    event = DomainEventEnvelope(
        event_id=str(uuid5(NAMESPACE_URL, f"mcap:{ident}:{attempt}")),
        event_type=EVENT_TYPE,
        aggregate_type="raw_source",
        aggregate_id=raw_id,
        organization_id=scope[0],
        project_id=scope[1],
        region_code=scope[2],
        payload={"mcap_processing_id": ident, "attempt": attempt},
    )
    db.execute(
        (
            """INSERT INTO core.outbox_events
            (event_id,organization_id,project_id,region_code,event_type,envelope,occurred_at,available_at)
            VALUES(%s,%s,%s,%s,%s,%s::jsonb,%s,now()) ON CONFLICT DO NOTHING"""
        ),
        (
            event.event_id,
            *scope,
            event.event_type,
            event.model_dump_json(),
            event.occurred_at,
        ),
    )



def mark_failed(connection_factory, event):
    """Settle terminal workflow failures without altering immutable Raw storage status."""
    with connection_factory() as db:
        lock_source(
            db, (event.organization_id, event.project_id, event.region_code), event.aggregate_id
        )
        changed = db.execute(
            """UPDATE ingest.mcap_processing_files
            SET status='FAILED',error=COALESCE(error,'MCAP_PREPARATION_FAILED'),updated_at=now()
            WHERE organization_id=%s AND project_id=%s AND region_code=%s
              AND raw_source_id=%s AND processing_id=%s AND status<>'READY'
              AND (%s::int IS NULL OR attempts=%s)""",
            (
                event.organization_id,
                event.project_id,
                event.region_code,
                event.aggregate_id,
                event.payload["mcap_processing_id"],
                event.payload.get("attempt"),
                event.payload.get("attempt"),
            ),
        )
        if changed.rowcount:
            sync_source(
                db,
                (event.organization_id, event.project_id, event.region_code),
                event.aggregate_id,
            )
        db.commit()



def retry_source(scope, raw_id, factory):
    """Resume an already configured browser source through the same preparation queue."""
    with factory() as db:
        lock_source(db, scope, raw_id)
        rows = db.execute(
            (
                """SELECT DISTINCT ON (source_path) source_document,collection_task_id,
                robot_id,dataset_id,status,config_reference,processing_id,duplicate_of FROM
                ingest.mcap_processing_files WHERE organization_id=%s AND project_id=%s AND
                region_code=%s AND raw_source_id=%s ORDER BY source_path,created_at
                DESC,processing_id"""
            ),
            (*scope, raw_id),
        ).fetchall()
        if not rows:
            return False
        if not any(row[4] == "FAILED" for row in rows):
            return True
        for document, task, robot, dataset, status, reference, ident, duplicate_of in rows:
            if status != "FAILED" or duplicate_of:
                continue
            if not (reference and reference.get("error")):
                # The file row pins the exact plan, original and any takeover companion.
                enqueue_attempt(db, scope, raw_id, ident)
                continue
            from hc_data_platform.capture_schemes.recovery import recover_for_retry
            from hc_data_platform.core.context import current_request_context

            reference = recover_for_retry(
                db, scope, raw_id, current_request_context().subject_id or "processing-retry"
            )
            cfg = McapProcessingConfig.model_validate(reference["effective_adapter"]["configuration"])
            members = [document]
            if document.get("takeover_file"):
                members.append(document["takeover_file"])
            enqueue_files(
                db,
                scope,
                SimpleNamespace(raw_source_id=raw_id, dataset_id=dataset),
                {"files": members},
                SimpleNamespace(collection_task_id=task, robot_id=robot),
                cfg,
                reference=reference,
            )
        sync_source(db, scope, raw_id)
        db.commit()
    return True



def set_source_status(db, scope, raw_id, status, error=None, *, event_id=None, attempts=None):
    """Project preparation state without changing Raw receipt or asserting Episode QC."""
    db.execute(
        """UPDATE ingest.raw_ingest_jobs
        SET status=%s,last_error_code=%s,updated_at=clock_timestamp(),
            workflow_id=COALESCE(%s,workflow_id),attempts=COALESCE(%s,attempts)
        WHERE organization_id=%s AND project_id=%s AND region_code=%s AND raw_source_id=%s""",
        (
            status,
            error,
            "robot-recording-" + event_id if event_id else None,
            attempts,
            *scope,
            raw_id,
        ),
    )
    processing = {"SUCCEEDED": "READY", "RUNNING": "PROCESSING"}.get(status, status)
    db.execute(
        """UPDATE ingest.raw_sources SET processing_status=%s,updated_at=clock_timestamp()
        WHERE organization_id=%s AND project_id=%s AND region_code=%s AND raw_source_id=%s""",
        (processing, *scope, raw_id),
    )
    db.execute(
        """UPDATE ingest.robot_ingest_uploads
        SET upload_document=jsonb_set(upload_document,'{processing_status}',to_jsonb(%s::text)),
            updated_at=clock_timestamp()
        WHERE organization_id=%s AND project_id=%s AND region_code=%s AND raw_source_id=%s""",
        (processing, *scope, raw_id),
    )



def sync_source(db, scope, raw_id):
    # Serialize aggregate snapshots after each file transition. A changed configuration
    # supersedes a previous attempt for the same source path, not other source files.
    db.execute(
        """SELECT 1 FROM ingest.raw_ingest_jobs
        WHERE organization_id=%s AND project_id=%s AND region_code=%s AND raw_source_id=%s
        FOR UPDATE""",
        (*scope, raw_id),
    )
    rows = db.execute(
        """SELECT DISTINCT ON (source_path) status,error,attempts,processing_id
        FROM ingest.mcap_processing_files
        WHERE organization_id=%s AND project_id=%s AND region_code=%s AND raw_source_id=%s
        ORDER BY source_path,created_at DESC,processing_id""",
        (*scope, raw_id),
    ).fetchall()
    if not rows:
        return
    statuses = {r[0] for r in rows}
    status = (
        "RUNNING"
        if "RUNNING" in statuses
        else "PENDING"
        if "PENDING" in statuses
        else "FAILED"
        if "FAILED" in statuses
        else "DISCARDED"
        if statuses == {"DISCARDED"}
        else "SUCCEEDED"
    )
    error = next((r[1] for r in rows if r[0] == "FAILED" and r[1]), None)
    code = error.split(":", 1)[0] if error else None
    if code and not re.fullmatch(r"(?:MCAP|ROBOT|CAPTURE)_[A-Z0-9_]+", code):
        code = "MCAP_PREPARATION_FAILED"
    target = "READY" if status == "SUCCEEDED" else status
    representative = next(r for r in rows if r[0] == target)
    event_id = str(uuid5(NAMESPACE_URL, f"mcap:{representative[3]}:{representative[2]}"))
    if status == "FAILED" and not code:
        code = "MCAP_PREPARATION_FAILED"
    set_source_status(
        db,
        scope,
        raw_id,
        status,
        code if status == "FAILED" else None,
        event_id=event_id,
        attempts=max(r[2] for r in rows),
    )



def lock_source(db, scope, raw_id):
    db.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
        ("mcap-source:" + json.dumps([*scope, raw_id]),),
    )



def process_file(handler, event, checkpoint):
    return _process_file_impl(
        handler,
        event,
        checkpoint,
        lock_source_fn=lock_source,
        sync_source_fn=sync_source,
        publish_derived_fn=_publish_derived,
    )


def discard_file(
    scope,
    raw_id,
    *,
    processing_id: str | None = None,
    actor: str,
    storage=None,
    manifest=None,
):
    """Discard failed MCAP preparation(s) without mutating immutable Raw receipts."""
    return _discard_file_impl(
        scope,
        raw_id,
        processing_id=processing_id,
        actor=actor,
        storage=storage,
        manifest=manifest,
        connections_fn=connections,
        lock_source_fn=lock_source,
        progress_fn=progress,
        set_source_status_fn=set_source_status,
        sync_source_fn=sync_source,
    )
