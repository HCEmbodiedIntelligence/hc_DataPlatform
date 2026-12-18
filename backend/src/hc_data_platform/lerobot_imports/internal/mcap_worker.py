"""Worker-side MCAP transcoding, preview generation, and derived publication."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import threading
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from contextvars import copy_context
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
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
from hc_data_platform.core.structured_logging import log_event
from hc_data_platform.data_formats.depth_evidence import VerifiedDepthFrames
from hc_data_platform.hc_lerobot.recording_time import (
    LEROBOT_RECORD_REPLAY,
    PHYSICAL_REPLAY_VERSIONS,
    REPLAY_VERSIONS,
)
from hc_data_platform.ingest.models import utc_now
from hc_data_platform.quality.processing_errors import recording_preparation_error
from hc_data_platform.security.audit import canonical_hash

from ..mcap.workspace import mcap_workspace
from ..mcap_original import ORIGINAL_PATH, original_key, replay_asset
from ..mcap_reference import materialize, read_receipt
from ..mcap_source_cache import copy_registered_input

INTERMEDIATE_VERSION = "standard-lerobot-intermediate/1"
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



def _process_file_impl(
    handler,
    event,
    checkpoint,
    *,
    lock_source_fn,
    sync_source_fn,
    publish_derived_fn,
):
    scope = (event.organization_id, event.project_id, event.region_code)
    ident = event.payload["mcap_processing_id"]
    # Session advisory lock avoids duplicate expensive work; row updates remain visible.
    with handler.connections() as lock:
        lock.execute("SELECT pg_advisory_lock(hashtextextended(%s,0))", ("mcap:" + ident,))
        try:
            with handler.connections() as db:
                lock_source_fn(db, scope, event.aggregate_id)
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
                sync_source_fn(db, scope, event.aggregate_id)
                db.commit()
            original, cfg, task, robot, dataset = row[:5]
            parser = VERSION if cfg.get("normalization") else "native-mcap-recording/3"
            if row[8] and row[8].get("effective_adapter", {}).get("parser_version") != parser:
                raise ValueError("CAPTURE_PARSER_UPGRADE_REQUIRED: select a plan using " + parser)
            prefix = "/".join(("derived-mcap", *scope, ident))
            registered = original
            from ..topic_video_source import projected_source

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
                from ..mcap_admission import existing_recording, verified_original

                original = verified_original(handler.storage, original, checkpoint)
                if not projection:
                    registered = original
                duplicate = existing_recording(lock, scope, event.aggregate_id, original, checkpoint)
                if duplicate:
                    with handler.connections() as db:
                        lock_source_fn(db, scope, event.aggregate_id)
                        db.execute(
                            """UPDATE ingest.mcap_processing_files
                               SET status='FAILED',error=%s,duplicate_of=%s,source_document=%s::jsonb,updated_at=now()
                               WHERE (organization_id,project_id,region_code,processing_id)=(%s,%s,%s,%s)""",
                            (f"MCAP_DUPLICATE_RECORDING: {duplicate}", duplicate, json.dumps(registered), *scope, ident),
                        )
                        sync_source_fn(db, scope, event.aggregate_id)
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
                from ..service import read_bounded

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
                        from ..native_timing import load_native_timing_for_raw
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
                    for path, key, size, digest, etag in publish_derived_fn(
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
                lock_source_fn(cursor, scope, event.aggregate_id)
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
                sync_source_fn(cursor, scope, event.aggregate_id)
                db.commit()
        except Exception as exc:
            with handler.connections() as db:
                lock_source_fn(db, scope, event.aggregate_id)
                db.execute(
                    """UPDATE ingest.mcap_processing_files
                    SET status='FAILED',error=%s,updated_at=now()

                    WHERE organization_id=%s AND project_id=%s
                    AND region_code=%s
                    AND processing_id=%s AND status<>'READY'""",
                    (recording_preparation_error(str(exc))[:2000], *scope, ident),
                )
                sync_source_fn(db, scope, event.aggregate_id)
                db.commit()
            raise
        finally:
            lock.execute("SELECT pg_advisory_unlock(hashtextextended(%s,0))", ("mcap:" + ident,))

