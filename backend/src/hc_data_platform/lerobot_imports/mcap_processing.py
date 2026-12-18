"""Durable standalone MCAP preparation; shares recording registration with robots."""

import hashlib
import io
import json
import logging
import re
import threading
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from contextvars import copy_context
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5

from hc_data_platform.continuous_recordings.asset_models import (
    CreateRecordingUploadCommand,
    RecordingAsset,
    RecordingUpload,
)
from hc_data_platform.continuous_recordings.mcap_native import (
    VERSION,
    McapProcessingConfig,
    prepare,
)
from hc_data_platform.continuous_recordings.models import RecordingScope
from hc_data_platform.continuous_recordings.registration import (
    VerifiedRecordingFacts,
)
from hc_data_platform.core.errors import problem
from hc_data_platform.core.events import DomainEventEnvelope
from hc_data_platform.core.structured_logging import log_event
from hc_data_platform.data_formats.depth_evidence import VerifiedDepthFrames
from hc_data_platform.hc_lerobot.recording_time import (
    DEFAULT_TRAINING_ALIGNMENT,
    LEROBOT_RECORD_REPLAY,
    PHYSICAL_REPLAY_VERSIONS,
    REPLAY_VERSIONS,
)
from hc_data_platform.ingest.models import utc_now
from hc_data_platform.quality.processing_errors import recording_preparation_error
from hc_data_platform.quality.recording_diagnostics import preparation_problem
from hc_data_platform.security.audit import canonical_hash

from .configuration import connections, validate_target
from .mcap.workspace import mcap_workspace
from .mcap_original import ORIGINAL_PATH, original_key, replay_asset
from .mcap_reference import materialize, read_receipt
from .mcap_source_cache import copy_registered_input
from .robot_eligibility import import_robots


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


INTERMEDIATE_VERSION = "standard-lerobot-intermediate/1"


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


_logger = logging.getLogger(__name__)


def _native_timing_compatible(cfg, channels):
    from hc_data_platform.continuous_recordings.native_cli_timing import TOPICS

    if (cfg.fps != 30 or cfg.collection_mode != "RGB" or cfg.state_topic != TOPICS["state"]
            or cfg.action_topic != TOPICS["action"] or cfg.derive_action_from_next_state):
        return False
    cameras = {camera.topic: camera for camera in cfg.cameras}
    if (set(cameras) != {TOPICS["rgb"], TOPICS["depth"]} or cfg.primary_camera != TOPICS["rgb"]
            or cameras[TOPICS["rgb"]].kind != "rgb" or cameras[TOPICS["depth"]].kind != "depth"
            or cameras[TOPICS["depth"]].camera_id != cameras[TOPICS["rgb"]].camera_id + "_depth"):
        return False
    if {src.topic for src in cfg.numeric_sources.values()} - {TOPICS["left_hand"], TOPICS["right_hand"]}:
        return False
    expected = {kind: "JointState" for kind in ("state", "action")}
    expected.update(rgb="CompressedImage", depth="CompressedImage")
    return all(channels.get(TOPICS[kind], {}).get("schema", "").split("/")[-1] == schema
               for kind, schema in expected.items())


def _log_stage(ident, code, start):
    end = perf_counter()
    log_event(_logger, logging.INFO, code, operation_id=ident, duration_ms=(end - start) * 1000)
    return end


def _prepare_previews(storage, ident, recorded, assets, checkpoint, verified_paths=None, preview_frames=None):
    from hc_data_platform.continuous_recordings.previews import prepare_recording_previews

    started = perf_counter()
    prepare_recording_previews(
        storage, recorded, assets, checkpoint, verified_paths=verified_paths, preview_frames=preview_frames
    )
    _log_stage(ident, "MCAP_PREVIEWS", started)


def _file_identity(path, checkpoint):
    sha = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(8 * 1024**2), b""):
            checkpoint()
            sha.update(block)
    return sha.hexdigest(), path.stat().st_size


def _intermediate_objects(dataset, prefix, checkpoint):
    """Name one immutable directory for the complete LeRobot file layout."""
    members = {path: _file_identity(path, checkpoint) for path in sorted(dataset.rglob("*")) if path.is_file()}
    if dataset / "meta/info.json" not in members:
        raise ValueError("LeRobot intermediate has no meta/info.json")
    content = canonical_hash([
        [path.relative_to(dataset).as_posix(), digest, size] for path, (digest, size) in members.items()
    ])
    base = f"{prefix}/lerobot-v3/{content}"
    objects = {path: (f"{base}/{path.relative_to(dataset).as_posix()}", digest, size)
               for path, (digest, size) in members.items()}
    return {"object_prefix": base, "bundle_sha256": content, "file_count": len(members)}, objects


def _publish_derived(storage, prefix, root, files, checkpoint, workers=4, *,
                     intermediate_objects=None, intermediate_root=None):
    """Content-addressed upload of every derived file, several at a time.

    The writer checks each file's SHA-256 while streaming and accepts the stored
    object by its provider CRC-64, so the object is not downloaded again.
    """
    from hc_data_platform.object_storage.immutable import MultipartImmutableWriter

    stopped = threading.Event()

    def check():
        if stopped.is_set():
            raise RuntimeError("derived publication cancelled")

    def put(path):
        if intermediate_objects and path in intermediate_objects:
            key, digest, size = intermediate_objects[path]
        else:
            digest, size = _file_identity(path, check)
            key = prefix + "/" + digest + "/" + path.relative_to(root).as_posix()
        with path.open("rb") as stream:
            MultipartImmutableWriter(storage).write_immutable(
                key, stream, size=size, sha256=digest, checkpoint=check
            )
        head = storage.head(key)
        if head is None:
            raise ValueError("derived object is missing after publication")
        return path, key, size, digest, head.etag

    # A reader can discover the v3 dataset as soon as info.json is visible.
    # Publish it after the shards and videos have been verified.
    info = (intermediate_root or root / "lerobot") / "meta/info.json" if intermediate_objects else None
    if intermediate_objects and (info not in intermediate_objects or not intermediate_objects.keys() <= set(files)):
        raise ValueError("Intermediate publication must include the complete dataset")
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(copy_context().run, put, path) for path in files if path != info]
        try:
            pending = set(futures)
            while pending:
                # Heartbeat and cancellation stay on the activity thread.
                checkpoint()
                done, pending = wait(pending, timeout=1, return_when=FIRST_EXCEPTION)
                for future in done:
                    future.result()
        except BaseException:
            stopped.set()
            for future in futures:
                future.cancel()
            raise
    results = {item[0]: item for item in (future.result() for future in futures)}
    if info is not None:
        checkpoint()
        results[info] = put(info)
    return [results[path] for path in files]


def process_file(handler, event, checkpoint):
    scope = (event.organization_id, event.project_id, event.region_code)
    ident = event.payload["mcap_processing_id"]
    # Session advisory lock avoids duplicate expensive work; row updates remain visible.
    with handler.connections() as lock:
        lock.execute("SELECT pg_advisory_lock(hashtextextended(%s,0))", ("mcap:" + ident,))
        try:
            with handler.connections() as db:
                lock_source(db, scope, event.aggregate_id)
                if db.execute(
                    (
                        """SELECT 1 FROM ingest.recording_source_links WHERE organization_id=%s
                        AND project_id=%s AND region_code=%s AND raw_source_id=%s"""
                    ),
                    (*scope, event.aggregate_id),
                ).fetchone():
                    raise ValueError(
                        "RECORDING_ALREADY_PROCESSED: same recording has a preserved "
                        "successful Episode"
                    )
                row = db.execute(
                    """SELECT source_document,configuration,collection_task_id,
                    robot_id,dataset_id,status,attempts,source_path,config_reference,duplicate_of
                    FROM ingest.mcap_processing_files
                    WHERE organization_id=%s AND project_id=%s
                    AND region_code=%s
                    AND processing_id=%s AND raw_source_id=%s""",
                    (*scope, ident, event.aggregate_id),
                ).fetchone()
                if row is None:
                    raise ValueError("MCAP processing event has no scoped source")
                if row[5] == "READY" or row[9]:
                    return
                if event.payload.get("attempt", row[6]) != row[6]:
                    return
                latest = db.execute(
                    """SELECT processing_id FROM ingest.mcap_processing_files
                    WHERE organization_id=%s AND project_id=%s AND region_code=%s
                      AND raw_source_id=%s AND source_path=%s
                    ORDER BY created_at DESC,processing_id LIMIT 1""",
                    (*scope, event.aggregate_id, row[7]),
                ).fetchone()
                if latest[0] != ident:
                    return
                db.execute(
                    """UPDATE ingest.mcap_processing_files SET status='RUNNING',updated_at=now()

                    WHERE organization_id=%s AND project_id=%s
                    AND region_code=%s
                    AND processing_id=%s""",
                    (*scope, ident),
                )
                sync_source(db, scope, event.aggregate_id)
                db.commit()
            original, cfg, task, robot, dataset = row[:5]
            parser = VERSION if cfg.get("normalization") else "native-mcap-recording/3"
            if row[8] and row[8].get("effective_adapter", {}).get("parser_version") != parser:
                raise ValueError("CAPTURE_PARSER_UPGRADE_REQUIRED: select a plan using " + parser)
            prefix = "/".join(("derived-mcap", *scope, ident))
            registered = original
            from .topic_video_source import projected_source

            projection = projected_source(
                handler.storage, registered, prefix, row[8], McapProcessingConfig.model_validate(cfg), checkpoint
            )
            if projection:
                registered = {**registered, "projection": projection}
                original = projection
            reprocessing = bool(row[8] and row[8].get("reprocessing"))
            if reprocessing:
                from hc_data_platform.capture_schemes.reprocess import execution_snapshot
                with handler.connections() as db:
                    execution_snapshot(db, scope, event.aggregate_id, row[8])
            else:
                from .mcap_admission import existing_recording, verified_original

                original = verified_original(handler.storage, original, checkpoint)
                if not projection:
                    registered = original
                duplicate = existing_recording(lock, scope, event.aggregate_id, original, checkpoint)
                if duplicate:
                    with handler.connections() as db:
                        lock_source(db, scope, event.aggregate_id)
                        db.execute(
                            """UPDATE ingest.mcap_processing_files
                               SET status='FAILED',error=%s,duplicate_of=%s,source_document=%s::jsonb,updated_at=now()
                               WHERE (organization_id,project_id,region_code,processing_id)=(%s,%s,%s,%s)""",
                            (f"MCAP_DUPLICATE_RECORDING: {duplicate}", duplicate, json.dumps(registered), *scope, ident),
                        )
                        sync_source(db, scope, event.aggregate_id)
                        db.commit()
                    return
                if registered != row[0]:
                    with handler.connections() as db:
                        db.execute(
                            """UPDATE ingest.mcap_processing_files SET source_document=%s::jsonb
                               WHERE (organization_id,project_id,region_code,processing_id)=(%s,%s,%s,%s)""",
                            (json.dumps(registered), *scope, ident),
                        )
            receipt_key = prefix + "/receipt.json"
            uid = uuid5(NAMESPACE_URL, "native-mcap:" + ident)
            if handler.storage.head(receipt_key):
                from .service import read_bounded

                if original.get("verification_key"):
                    original = {**original, "sha256": read_receipt(handler.storage, original)}
                    if companion := original.get("takeover_file"):
                        original["takeover_file"] = {**companion, "sha256": read_receipt(handler.storage, companion)} if companion.get("verification_key") else companion
                receipt = json.loads(read_bounded(handler.storage, receipt_key, 16 * 1024**2))
                if "training_fps" in receipt:
                    registered = {**registered, "training_fps": receipt["training_fps"]}
                recorded = RecordingUpload.model_validate(receipt["upload"])
                assets = tuple(RecordingAsset.model_validate(a) for a in receipt["assets"])
                if (
                    recorded.scope
                    != RecordingScope(
                        organization_id=scope[0], project_id=scope[1], region_code=scope[2]
                    )
                    or recorded.upload_id != uid
                ):
                    raise ValueError("MCAP derivation receipt scope mismatch")
                assets = tuple(
                    replay_asset(handler.storage, asset, original, prefix, reprocessing, checkpoint)
                    for asset in assets
                )
                with mcap_workspace(original["size"], checkpoint, needs_source=False):
                    _prepare_previews(handler.storage, ident, recorded, assets, checkpoint)
            else:
                with (
                    mcap_workspace(original["size"], checkpoint, needs_source=True),
                    TemporaryDirectory(prefix="native-mcap-") as temporary,
                ):
                    started_read = perf_counter()
                    root = Path(temporary)
                    takeover_times = original.get("bundle_takeovers")
                    companion = original.get("takeover_file")
                    if companion:
                        from hc_data_platform.continuous_recordings.takeovers import parse_takeovers

                        if companion["size"] > 1024**2:
                            raise ValueError("MCAP_TAKEOVERS_INVALID: companion exceeds 1 MiB")
                        buffer = io.BytesIO()
                        companion = materialize(handler.storage, companion, buffer, checkpoint)
                        original = {**original, "takeover_file": companion}
                        takeover_times = parse_takeovers(
                            buffer.getvalue(), Path(original["path"]).name,
                            rules=McapProcessingConfig.model_validate(cfg).postprocessing_rules,
                        )
                    source = root / "source.mcap"
                    cached = bool(original.get("sha256")) and copy_registered_input(handler.storage, scope, original, source)
                    if not cached:
                        with source.open("wb") as output:
                            original = materialize(handler.storage, original, output, checkpoint)
                    started_inspect = _log_stage(
                        ident, "MCAP_SOURCE_CACHE_HIT" if cached else "MCAP_SOURCE_READ", started_read
                    )
                    output = root / "derived"
                    from hc_data_platform.continuous_recordings.mcap_native import inspect

                    channels = inspect(source, checkpoint, selected_topics=set())
                    with handler.connections() as evidence_db:
                        evidence_db.execute(
                            (
                                """UPDATE ingest.mcap_processing_files SET
                                channel_inventory=%s::jsonb WHERE organization_id=%s AND
                                project_id=%s AND region_code=%s AND processing_id=%s"""
                            ),
                            (json.dumps(channels), *scope, ident),
                        )
                        evidence_db.commit()
                    started_convert = _log_stage(ident, "MCAP_CHANNEL_INVENTORY", started_inspect)
                    preview_frames = VerifiedDepthFrames()
                    intermediate = (registered.get("intermediate_version") == INTERMEDIATE_VERSION
                                    and registered.get("training_alignment") in PHYSICAL_REPLAY_VERSIONS)
                    native_timing = None
                    if intermediate and registered.get("training_alignment") == LEROBOT_RECORD_REPLAY and not projection and _native_timing_compatible(
                        McapProcessingConfig.model_validate(cfg), channels
                    ):
                        from .native_timing import load_native_timing_for_raw
                        native_timing = load_native_timing_for_raw(
                            handler.storage, scope, original["sha256"], root / "native-timing", processing_id=ident
                        )
                    config, provenance = prepare(
                        source,
                        output,
                        cfg,
                        checkpoint,
                        capture_snapshot=row[8] if row[8] and row[8].get("schema_version") == "capture-recording-snapshot/v1" else None,
                        training_alignment=registered.get("training_alignment"),
                        **({"native_cli_receipt": native_timing} if native_timing is not None else {}),
                        source_inventory=channels, source_sha256=original["sha256"], preview_frames=preview_frames,
                        preserve_source=bool(
                            row[8]
                            and row[8].get("schema_version") == "capture-recording-snapshot/v1"
                        ),
                    )
                    if registered.get("training_alignment") in REPLAY_VERSIONS:
                        registered = {**registered, "training_fps": provenance["config"]["fps"]}
                    started_publish = _log_stage(ident, "MCAP_CONVERSION", started_convert)
                    if row[8] and row[8].get("schema_version") == "capture-recording-snapshot/v1":
                        from hc_data_platform.capture_schemes.models import OutputContract
                        from hc_data_platform.capture_schemes.processing import validate_mcap_output

                        evidence = validate_mcap_output(
                            OutputContract.model_validate(row[8]["output"]),
                            McapProcessingConfig.model_validate(provenance["config"]),
                            provenance,
                        )
                        provenance["capture_snapshot"] = row[8]
                        provenance["capture_validation"] = evidence
                    if takeover_times is not None:
                        if provenance["clock"] not in {"ros_header_stamp", "mcap_log_time"}:
                            raise ValueError(
                                "MCAP_TAKEOVERS_INVALID: recording has no ROS timeline"
                            )
                        provenance["takeover_intervals_ns"] = takeover_times
                    # These locators are platform-owned immutable receipts, not user input.
                    provenance.update(
                        source_object=original,
                        raw_source_id=event.aggregate_id,
                        collection_task_id=task,
                        robot_id=robot,
                        dataset_id=dataset,
                    )
                    if projection:
                        provenance.update(
                            source_format="hc-topic-video/v1",
                            bundle_members=registered.get("bundle_members") or projection["recovered_bundle_members"],
                        )
                    from hc_data_platform.episode_store.selected_cache import freeze_selection
                    freeze_selection(provenance, prefix)
                    intermediate_objects = None
                    if intermediate:
                        from hc_data_platform.continuous_recordings.lerobot_intermediate import (
                            materialize_lerobot_intermediate,
                        )

                        provenance["sampling_evidence"] = (
                            "native-cli-device-read-times/1" if native_timing is not None else "direct-mcap/1"
                        )
                        instruction = (row[8] or {}).get("task_instruction") or task
                        provenance["lerobot_intermediate"] = materialize_lerobot_intermediate(
                            output, config, provenance, task=instruction, robot_type=robot, checkpoint=checkpoint
                        )
                        location, intermediate_objects = _intermediate_objects(output / "lerobot", prefix, checkpoint)
                        provenance["lerobot_intermediate"].update(location)
                    (output / "mcap-provenance.json").write_text(json.dumps(provenance))
                    verified_paths = {}
                    declarations, locations = [], {}
                    camera_files = {
                        "videos/" + c["camera_id"] + ".mp4": c["camera_id"]
                        for c in config["cameras"]
                    }
                    from hc_data_platform.episode_store.selected_cache import (
                        RETENTION,
                        SELECTED_PATH,
                    )

                    rebuildable = ((provenance.get("selected_mcap") or {}).get("retention") == RETENTION
                                   and provenance.get("training_timeline") not in {"x1-lerobot-record-replay/v1", "x1-lerobot-record-replay/v2"})
                    # A raw channel selection is a near-complete copy of Raw. Keep the expensive
                    # HC training projection as a verified artifact; it can also be reconstructed.
                    # Its hash/size are frozen in provenance; exports rebuild it
                    # from Raw, so it is not stored a second time.
                    files = [
                        path for path in sorted(output.rglob("*"))
                        if path.is_file()
                        and not (rebuildable and path.relative_to(output).as_posix() == SELECTED_PATH)
                    ]
                    for path, key, size, digest, etag in _publish_derived(
                        handler.storage, prefix, output, files, checkpoint,
                        intermediate_objects=intermediate_objects,
                    ):
                        relative = path.relative_to(output).as_posix()
                        verified_paths[key] = path
                        role = (
                            "RAW_VIDEO"
                            if relative in camera_files
                            else "SENSOR_DATA"
                            if relative == "sensors/robot.mcap"
                            else "RECORDING_CONFIG"
                            if relative == "recording-config.json"
                            else "AUXILIARY"
                        )
                        declarations.append(
                            dict(
                                path=relative,
                                role=role,
                                camera_id=camera_files.get(relative),
                                media_type="video/mp4"
                                if role == "RAW_VIDEO"
                                else "application/mcap"
                                if path.suffix == ".mcap"
                                else "application/octet-stream",
                                size=size,
                                sha256=digest,
                            )
                        )
                        locations[relative] = (key, etag)
                    declarations.append(
                        dict(
                            path=ORIGINAL_PATH,
                            role="AUXILIARY",
                            media_type="application/mcap",
                            size=original["size"],
                            sha256=original["sha256"],
                        )
                    )
                    source_key = original_key(original, prefix, reprocessing)
                    source_head = handler.storage.head(source_key)
                    if source_head is None:
                        raise ValueError("MCAP original source is missing")
                    locations[ORIGINAL_PATH] = (source_key, source_head.etag)
                    started = datetime.fromtimestamp(
                        provenance["source_origin_ns"] // 10**9, timezone.utc
                    ) + timedelta(microseconds=(provenance["source_origin_ns"] % 10**9) // 1000)
                    command = CreateRecordingUploadCommand(
                        schema_version="continuous-recording-upload/v3"
                        if config.get("collection_mode") == "JOINT_ONLY"
                        else "continuous-recording-upload/v2",
                        recording_id="mcap-" + ident[:40],
                        rollout_id="mcap-capture-" + ident[:40],
                        data_package_id="mcap-package-" + ident[:40],
                        collection_task_id=task,
                        collection_job_id="mcap-job-" + ident[:40],
                        robot_id=robot,
                        device_id=robot,
                        capture_started_at=started,
                        capture_ended_at=started
                        + timedelta(microseconds=provenance["duration_ns"] // 1000),
                        recording_config=config,
                        assets=declarations,
                    )
                    now = utc_now()
                    recorded = RecordingUpload(
                        scope=RecordingScope(
                            organization_id=scope[0], project_id=scope[1], region_code=scope[2]
                        ),
                        upload_id=uid,
                        command=command,
                        manifest_sha256=canonical_hash(command.model_dump(mode="json")),
                        status="COMMITTED",
                        created_by="mcap-worker",
                        created_at=now,
                        updated_at=now,
                    )
                    assets = tuple(
                        RecordingAsset(
                            scope=recorded.scope,
                            upload_id=uid,
                            asset_id=uuid5(uid, a.path),
                            manifest=a,
                            object_key=locations[a.path][0],
                            multipart_upload_id="platform-derived",
                            status="COMMITTED",
                            object_etag=locations[a.path][1],
                            committed_at=now,
                        )
                        for a in command.assets
                    )
                    handler.storage.put_json(
                        receipt_key,
                        {
                            **({"training_fps": registered["training_fps"]} if "training_fps" in registered else {}),
                            "upload": recorded.model_dump(mode="json"),
                            "assets": [a.model_dump(mode="json") for a in assets],
                        },
                        if_none_match=True,
                    )
                    _log_stage(ident, "MCAP_DERIVED_PUBLISH", started_publish)
                    _prepare_previews(handler.storage, ident, recorded, assets, checkpoint, verified_paths, preview_frames)
            with handler.connections() as db, db.cursor() as cursor:
                lock_source(cursor, scope, event.aggregate_id)
                handler.registrations.register(cursor, VerifiedRecordingFacts(recorded, assets))
                cursor.execute(
                    """UPDATE ingest.mcap_processing_files
                    SET status='READY',recording_id=%s,source_document=%s::jsonb,error=NULL,updated_at=now()

                    WHERE organization_id=%s AND project_id=%s
                    AND region_code=%s
                    AND processing_id=%s""",
                    (recorded.command.recording_id, json.dumps(registered if projection else {**original, **{
                        k: registered[k] for k in ("training_fps", "training_alignment") if k in registered
                    }}), *scope, ident),
                )
                sync_source(cursor, scope, event.aggregate_id)
                db.commit()
        except Exception as exc:
            with handler.connections() as db:
                lock_source(db, scope, event.aggregate_id)
                db.execute(
                    """UPDATE ingest.mcap_processing_files
                    SET status='FAILED',error=%s,updated_at=now()

                    WHERE organization_id=%s AND project_id=%s
                    AND region_code=%s
                    AND processing_id=%s AND status<>'READY'""",
                    (recording_preparation_error(str(exc))[:2000], *scope, ident),
                )
                sync_source(db, scope, event.aggregate_id)
                db.commit()
            raise
        finally:
            lock.execute("SELECT pg_advisory_unlock(hashtextextended(%s,0))", ("mcap:" + ident,))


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
    discarded_ids: list[str] = []
    with connections()() as db:
        lock_source(db, scope, raw_id)
        source = db.execute(
            """SELECT upload_id FROM ingest.raw_sources
            WHERE organization_id=%s AND project_id=%s AND region_code=%s
              AND raw_source_id=%s AND source_format='MCAP' AND raw_status='COMMITTED'
            FOR UPDATE""",
            (*scope, raw_id),
        ).fetchone()
        if source is None:
            raise problem(
                status=404,
                code="RAW_SOURCE_NOT_FOUND",
                title="原始数据不存在",
                detail="没有找到可删除的 MCAP 原始数据。",
            )
        upload_id = source[0]
        rows = db.execute(
            """SELECT DISTINCT ON (source_path) processing_id, source_path, status, recording_id
            FROM ingest.mcap_processing_files
            WHERE organization_id=%s AND project_id=%s AND region_code=%s AND raw_source_id=%s
            ORDER BY source_path, created_at DESC, processing_id""",
            (*scope, raw_id),
        ).fetchall()
        if rows:
            if (
                processing_id
                and not processing_id.startswith("receipt:")
                and processing_id != upload_id
            ):
                matched = next((r for r in rows if r[0] == processing_id), None)
                if matched is None:
                    exists = db.execute(
                        """SELECT 1 FROM ingest.mcap_processing_files
                        WHERE organization_id=%s AND project_id=%s AND region_code=%s
                          AND raw_source_id=%s AND processing_id=%s LIMIT 1""",
                        (*scope, raw_id, processing_id),
                    ).fetchone()
                    if exists is not None:
                        raise problem(
                            status=409,
                            code="MCAP_PROCESSING_CHANGED",
                            title="处理记录已更新",
                            detail="该处理记录已有更新状态，请刷新后重试。",
                        )
                    raise problem(
                        status=404,
                        code="MCAP_PROCESSING_NOT_FOUND",
                        title="处理记录不存在",
                        detail="未找到对应的 MCAP 处理记录。",
                    )
                if matched[2] == "DISCARDED":
                    pass
                elif matched[2] != "FAILED" or matched[3] is not None:
                    raise problem(
                        status=409,
                        code="MCAP_DISCARD_NOT_ALLOWED",
                        title="当前记录不可删除",
                        detail="仅未生成录制的处理失败记录可直接删除。",
                    )
                else:
                    db.execute(
                        """UPDATE ingest.mcap_processing_files
                        SET status='DISCARDED', discarded_at=clock_timestamp(),
                            discarded_by=%s, updated_at=clock_timestamp()
                        WHERE organization_id=%s AND project_id=%s AND region_code=%s
                          AND processing_id=%s AND status='FAILED' AND recording_id IS NULL""",
                        (actor, *scope, processing_id),
                    )
                    discarded_ids.append(processing_id)
            else:
                if any(r[2] in ("PENDING", "RUNNING") for r in rows):
                    raise problem(
                        status=409,
                        code="MCAP_DISCARD_BUSY",
                        title="当前正在处理中",
                        detail="当前文件正在处理，请等待结束后再操作。",
                    )
                targets = [r[0] for r in rows if r[2] == "FAILED" and r[3] is None]
                if not targets:
                    if not all(r[2] == "DISCARDED" for r in rows):
                        raise problem(
                            status=409,
                            code="MCAP_DISCARD_NOT_ALLOWED",
                            title="当前记录不可删除",
                            detail="仅未生成录制的处理失败记录可直接删除。",
                        )
                else:
                    db.execute(
                        """UPDATE ingest.mcap_processing_files
                        SET status='DISCARDED', discarded_at=clock_timestamp(),
                            discarded_by=%s, updated_at=clock_timestamp()
                        WHERE organization_id=%s AND project_id=%s AND region_code=%s
                          AND processing_id=ANY(%s) AND status='FAILED' AND recording_id IS NULL""",
                        (actor, *scope, targets),
                    )
                    discarded_ids.extend(targets)
            if discarded_ids:
                sync_source(db, scope, raw_id)
        else:
            job = db.execute(
                """SELECT status FROM ingest.raw_ingest_jobs
                WHERE organization_id=%s AND project_id=%s AND region_code=%s
                  AND raw_source_id=%s FOR UPDATE""",
                (*scope, raw_id),
            ).fetchone()
            if job is None:
                raise problem(
                    status=404,
                    code="RAW_SOURCE_NOT_FOUND",
                    title="原始数据不存在",
                    detail="没有找到对应的处理任务。",
                )
            if job[0] == "DISCARDED":
                pass
            elif job[0] not in ("FAILED", "PARTIALLY_FAILED", "CANCELLED"):
                raise problem(
                    status=409,
                    code="MCAP_DISCARD_NOT_ALLOWED",
                    title="当前记录不可删除",
                    detail="仅处理失败的记录可直接删除。",
                )
            else:
                set_source_status(db, scope, raw_id, "DISCARDED", None)
        db.commit()

    if storage is not None and discarded_ids:
        from hc_data_platform.lerobot_imports.mcap_retention import purge_failed

        handler = SimpleNamespace(connections=connections(), storage=storage)
        for ident in discarded_ids:
            try:
                with connections()() as lock:
                    if not lock.execute(
                        "SELECT pg_try_advisory_lock(hashtextextended(%s,0))",
                        ("mcap:" + ident,),
                    ).fetchone()[0]:
                        continue
                    try:
                        purge_failed(handler, scope, ident)
                    finally:
                        lock.execute(
                            "SELECT pg_advisory_unlock(hashtextextended(%s,0))",
                            ("mcap:" + ident,),
                        )
            except Exception:
                logging.getLogger(__name__).warning(
                    "best-effort cleanup for discarded MCAP %s failed", ident, exc_info=True
                )
    return progress(scope, raw_id, manifest)
