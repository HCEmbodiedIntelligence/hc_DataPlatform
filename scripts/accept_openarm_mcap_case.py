"""Run a frozen MCAP ingest against local files, without publishing or updating the catalog.

    python accept_openarm_mcap_case.py CASE_DIR WORK_DIR [--candidate-src PATH]

CASE_DIR contains raw.mcap and input.json (or a self-contained frozen.json).
WORK_DIR must be a new scratch directory under /tmp or /var/tmp. The result
distinguishes QC rejection from a preparation or execution error.
"""

import argparse
import hashlib
import json
import os
import pwd
import shutil
import subprocess
import sys
import traceback
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS


def load(path):
    return json.loads(path.read_bytes())


def save(path, doc):
    temp = path.with_suffix(".writing")
    temp.write_text(
        json.dumps(doc, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    )
    temp.replace(path)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def descriptors(case):
    front = case / "input.json"
    other = case / "frozen.json"
    document = load(front if front.is_file() else other)
    historical = document.get("data") or {}
    evidence = document.get("evidence") or document
    alternate = load(other) if other.is_file() else {}
    frozen = (
        evidence.get("capture_snapshot")
        or alternate.get("capture_snapshot")
        or alternate
    )
    if "effective_adapter" in document and "output" in document:
        frozen = document
    require(
        frozen.get("output") and frozen.get("effective_adapter"),
        "missing frozen capture scheme",
    )
    if evidence.get("capture_snapshot") and "effective_adapter" in alternate:
        require(
            evidence["capture_snapshot"] == alternate,
            "capture snapshot copies disagree",
        )
    identity = document.get("identity") or historical.get("identity") or frozen
    scope = {
        key: identity[key] for key in ("organization_id", "project_id", "region_code")
    }
    dataset = (
        identity.get("dataset_id")
        or evidence.get("dataset_id")
        or frozen.get("dataset_id")
    )
    require(dataset, "missing original dataset identity")
    config = (
        evidence.get("config")
        or document.get("configuration")
        or frozen["effective_adapter"].get("configuration")
    )
    require(config, "missing frozen MCAP configuration")
    raw = case / "raw.mcap"
    require(raw.is_file(), "missing raw.mcap")
    with raw.open("rb") as stream:
        sha = hashlib.file_digest(stream, "sha256").hexdigest()
    receipt = dict(evidence.get("source_object") or document.get("source_object") or {})
    for expected in (document.get("original_sha"), receipt.get("sha256")):
        if expected is not None:
            require(
                expected == sha, "original MCAP digest differs from frozen evidence"
            )
    if receipt.get("size") is not None:
        require(
            receipt["size"] == raw.stat().st_size,
            "original MCAP size differs from frozen evidence",
        )
    receipt.update(sha256=sha, size=raw.stat().st_size)
    receipt.setdefault("path", "raw.mcap")
    receipt.setdefault("object_key", "isolation/raw/" + sha)
    return NS(
        document=document,
        historical=historical,
        evidence=evidence,
        snapshot=frozen,
        identity=identity,
        scope=scope,
        dataset=dataset,
        config=config,
        raw=raw,
        sha=sha,
        receipt=receipt,
    )


def run(case, work, src, result, native_cli_receipt=None, action_offset_reject_ms=None):
    from hc_data_platform.continuous_recordings import processing as processing
    from hc_data_platform.continuous_recordings.asset_models import (
        RecordingConfigurationV1,
    )
    from hc_data_platform.continuous_recordings.mcap_contracts import (
        McapProcessingConfig,
    )
    from hc_data_platform.continuous_recordings.mcap_native import inspect, prepare
    from hc_data_platform.continuous_recordings.package import (
        prepared_recording_assets,
        recording_steps,
    )
    from hc_data_platform.capture_schemes.models import OutputContract
    from hc_data_platform.capture_schemes.processing import validate_mcap_output
    from hc_data_platform.capture_schemes.quality import from_snapshot
    from hc_data_platform.capture_schemes.schema import (
        recording_modalities,
        semantic_schema,
    )
    from hc_data_platform.core.context import RequestContext, bind_request_context
    from hc_data_platform.data_formats.depth_evidence import file_hash
    from hc_data_platform.data_formats.feature_names import feature_names
    from hc_data_platform.alignment.engine import AlignmentEngine
    from hc_data_platform.alignment.arrow_writer import ArrowFragmentWriter
    from hc_data_platform.alignment.models import AlignmentProfileV1
    from hc_data_platform.episode_store.selected_cache import (
        SELECTED_PATH,
        freeze_selection,
    )
    from hc_data_platform.episode_store.validation import validate_package
    from hc_data_platform.episode_store.writer import write_episode
    from hc_data_platform.hc_lerobot.recording_time import LEROBOT_RECORD_REPLAY
    from hc_data_platform.lerobot_imports.mcap_original import ORIGINAL_PATH
    from hc_data_platform.quality.engine import QualityEngine
    from hc_data_platform.runtime import ArrowCatalogFragmentAdapter, _decoder
    from hc_data_platform.workflow.models import ContinuousEpisodeWorkflowInput

    require(
        src in Path(processing.__file__).resolve().parents,
        "unexpected candidate backend",
    )
    descriptor = descriptors(case)
    d = descriptor
    result.update(
        raw_sha256=d.sha,
        raw_size=d.receipt["size"],
        historical_data_version=d.historical.get("data_version_id"),
        frozen_config_sha256=processing.canonical_hash(d.config),
        capture_snapshot_sha256=processing.canonical_hash(d.snapshot),
    )
    bind_request_context(
        RequestContext(**d.scope, service_identity=True, platform_admin=True)
    )
    save(
        work / "frozen-source.json",
        {"scope": d.scope, "config": d.config, "capture_snapshot": d.snapshot},
    )
    result["stage"] = "prepare"
    prepared = work / "prepare"
    inv = inspect(d.raw, selected_topics=set())
    timing_options = {}
    if native_cli_receipt is not None:
        timing_options["native_cli_receipt"] = native_cli_receipt
        result["native_cli_receipt"] = str(native_cli_receipt)
    rec, prov = prepare(
        d.raw,
        prepared,
        d.config,
        capture_snapshot=d.snapshot,
        preserve_source=True,
        training_alignment=LEROBOT_RECORD_REPLAY,
        source_inventory=inv,
        source_sha256=d.sha,
        **timing_options,
    )
    if native_cli_receipt is not None:
        require(prov.get("native_cli_timing"), "candidate did not apply the requested CLI timing receipt")
        result["native_cli_timing"] = prov["native_cli_timing"]
    mode = prov.get("training_alignment")
    require(
        mode == LEROBOT_RECORD_REPLAY,
        "unsupported native ingress training contract for this source",
    )
    config = RecordingConfigurationV1.model_validate(rec)
    normalized = McapProcessingConfig.model_validate(prov["config"])
    validation = validate_mcap_output(
        OutputContract.model_validate(d.snapshot["output"]), normalized, prov
    )
    result.update(
        training_alignment=mode,
        prepared_frames=prov["frames"],
        fps=normalized.fps,
        camera_policy=prov.get("camera_quality_policy"),
    )
    for key in (
        "raw_source_id",
        "collection_task_id",
        "robot_id",
        "dataset_id",
        "bundle_members",
        "source_format",
    ):
        if key in d.evidence:
            prov[key] = d.evidence[key]
    require(
        not d.evidence.get("takeover_intervals_ns")
        and not d.receipt.get("takeover_file"),
        "takeover companion requires original registered sidecar replay",
    )
    prov.update(
        source_object=d.receipt,
        capture_snapshot=d.snapshot,
        capture_validation=validation,
        dataset_id=d.dataset,
    )
    if "selected_mcap" in prov:
        require(
            file_hash(prepared / SELECTED_PATH) == prov["selected_mcap"]["sha256"],
            "selected MCAP digest mismatch",
        )
        freeze_selection(prov, "isolation/selected")
    save(prepared / "mcap-provenance.json", prov)
    files = {
        p.relative_to(prepared).as_posix(): p
        for p in prepared.rglob("*")
        if p.is_file()
    }
    if "motion_capture" in prov:
        files[ORIGINAL_PATH] = d.raw
    files.pop(SELECTED_PATH, None)
    fps, duration = normalized.fps, prov["duration_ns"]
    origin = prov["source_origin_ns"]
    started = datetime.fromtimestamp(origin // 10**9, timezone.utc) + timedelta(
        microseconds=(origin % 10**9) // 1000
    )
    modalities = recording_modalities(config, d.snapshot, mode)
    names = set(feature_names(sorted(modalities)).values())
    schema = semantic_schema(
        d.scope["project_id"],
        d.dataset,
        d.snapshot["output"],
        {topic: "json" for topic in modalities},
        frequency_hz=fps,
        training_alignment=mode,
    )
    quality = from_snapshot(d.snapshot, modalities, fps)
    if action_offset_reject_ms is not None:
        # alignment_offsets reads the prepared sensor channel, independently of
        # the capture scheme's semantic command topic.
        topic = "/action"
        original = quality.modality_offset_for(topic)
        rule = type(original).model_validate({
            **original.model_dump(),
            "maximum_p95_offset_ns_reject": action_offset_reject_ms * 1_000_000,
        })
        profiles = {**quality.modality_offset_profiles, topic: rule}
        identity = processing.canonical_hash({"base": quality.profile_id, "topic": topic, "rule": rule.model_dump()})
        result["action_offset_experiment"] = {
            "base_profile": quality.profile_id, "topic": topic,
            "before": original.model_dump(), "after": rule.model_dump(),
        }
        quality = quality.model_copy(update={
            "profile_id": "comparison-" + identity[:32], "modality_offset_profiles": profiles,
        })
    align = AlignmentProfileV1(
        profile_id="continuous:" + schema.schema_snapshot_id,
        converter_version="continuous-episode-package/6",
        frequency_hz=fps,
        required_modalities=modalities,
        stream_strategies={
            key: processing._strategy_for(key, config) for key in modalities
        },
    )
    save(work / "frozen-quality-profile.json", quality.model_dump(mode="json"))
    cameras = {
        "videos/" + camera.camera_id + ".mp4": camera for camera in config.cameras
    }
    assets = []
    for rel, path in sorted(files.items()):
        camera = cameras.get(rel)
        role = (
            "RAW_VIDEO"
            if camera
            else {
                "sensors/robot.mcap": "SENSOR_DATA",
                "recording-config.json": "RECORDING_CONFIG",
            }.get(rel, "AUXILIARY")
        )
        assets.append(
            dict(
                asset_id=rel,
                relative_path=rel,
                role=role,
                camera_id=camera.camera_id if camera else None,
                modality_key=camera.modality_key if camera else None,
                object_key="isolation/assets/" + rel,
                media_type="video/mp4" if camera else "application/octet-stream",
                size_bytes=path.stat().st_size,
                content_sha256=file_hash(path),
            )
        )
    recording = (
        d.document.get("recording_id") or d.identity.get("recording_id") or d.sha[:24]
    )
    episode = "acceptance-whole-recording"
    capture_validation = {
        "training_alignment": mode,
        "presence": {key: key in names for key in d.snapshot["output"]["features"]},
    }

    def request_for(eid):
        source_digest = processing.canonical_hash(
            dict(
                pipeline="continuous-episode-package/3",
                recording_id=recording,
                episode_id=eid,
                training_alignment=mode,
                start_offset_ns=0,
                end_offset_ns=duration,
                config=config.model_dump(mode="json"),
                assets=[
                    {
                        "asset_id": a["asset_id"],
                        "role": a["role"],
                        "sha256": a["content_sha256"],
                    }
                    for a in assets
                ],
            )
        )
        return ContinuousEpisodeWorkflowInput(
            projection=dict(
                **d.scope,
                recording_id=recording,
                recording_upload_id="scratch-" + d.sha[:24],
                episode_id=eid,
                rollout_id=recording + ":" + eid,
                data_package_id="acceptance-" + d.sha[:24],
                collection_task_id=d.evidence.get("collection_task_id")
                or d.snapshot.get("collection_task_id")
                or "isolated-recording",
                robot_id=d.evidence.get("robot_id")
                or d.snapshot.get("robot_id")
                or "isolated-robot",
                source_sha256=source_digest,
                manifest_fingerprint=d.sha,
                source_size_bytes=sum(a["size_bytes"] for a in assets),
                started_at=started,
                ended_at=started + timedelta(microseconds=duration // 1000),
                camera_modality_keys=tuple(c.modality_key for c in config.cameras),
            ),
            dataset_id=d.dataset,
            schema_snapshot_id=schema.schema_snapshot_id,
            recording_config=config,
            capture_snapshot=d.snapshot,
            capture_validation=capture_validation,
            assets=assets,
            quality_profile=quality,
            alignment_profile=align,
            start_offset_ns=0,
            end_offset_ns=duration,
            storage_format="lerobot_v3",
        )

    class LocalProcessor(processing.ContinuousEpisodeProcessingService):
        @contextmanager
        def _localized_assets(self, request, **_):
            yield files

    processor = LocalProcessor.__new__(LocalProcessor)
    processor._decoder = _decoder(NS(mcap_decoder_factory=None))
    processor._quality = QualityEngine()
    processor._ffmpeg, processor._ffprobe, processor._timeout = "ffmpeg", "ffprobe", 300
    writer = lambda evaluation: save(
        work / "quality-evaluation.json", evaluation.model_dump(mode="json")
    )
    processor._episode_packages = NS(schemas=None, quality_evidence=NS(put=writer))
    for level in ("recording", "episode"):
        result["stage"] = level + "-qc"
        request = request_for("recording-quality" if level == "recording" else episode)
        qc = processor.inspect_quality(request, recording_quality=level == "recording")
        save(work / (level + "-qc.json"), qc)
        result[level + "_qc"] = {
            key: qc.get(key)
            for key in (
                "status",
                "finding_codes",
                "warning_codes",
                "sensor_message_count",
                "video_count",
            )
        }
        if qc["status"] != "PASS":
            result.update(status="REJECT")
            return
    result["stage"] = "align"

    class QualityCursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def execute(self, sql, params):
            require(
                sql.lstrip().startswith("SELECT q.report_document,q.report_sha256")
                and tuple(params)
                == (
                    d.scope["organization_id"],
                    d.scope["project_id"],
                    d.scope["region_code"],
                    recording,
                    episode,
                ),
                "unexpected quality lookup",
            )

        def fetchone(self):
            return qc, processing.canonical_hash(qc)

    def publish(_, path, *, sha256):
        require(file_hash(path) == sha256, "staging digest mismatch")
        os.link(path, work / "alignment.arrow")
        return path.stat().st_size

    processor._connection_factory = lambda: NS(cursor=QualityCursor, close=lambda: None)
    processor._alignment = AlignmentEngine()
    processor._fragment_writers = NS(
        create=lambda _: ArrowFragmentWriter(work / "arrow-attempt")
    )
    processor._staging = NS(publish_file=publish)
    processor._staging_ttl = timedelta(hours=1)
    processor._robot_scenes = NS(freeze_package=lambda plan: plan)
    aligned = processor._align(
        request, package_source=(NS(command=NS(capture_started_at=started)), files)
    )
    plan, manifest = aligned.package_plan, aligned.staged_manifest
    save(work / "frozen-plan.json", plan.model_dump(mode="json"))
    result.update(aligned_frames=manifest.row_count)
    result["stage"] = "write-package"
    local_manifest = manifest.model_copy(
        update={"staging_uri": (work / "alignment.arrow").as_uri()}
    )
    temporary = work / "package.incomplete"
    with prepared_recording_assets(
        request, plan, files, manifest.attempt_id
    ) as prepared_assets:
        steps = recording_steps(
            ArrowCatalogFragmentAdapter.read_steps(local_manifest),
            plan,
            prepared_assets,
        )
        written = write_episode(
            temporary,
            plan.input,
            steps,
            prepared_assets,
            fps=fps,
            metadata=plan.metadata,
        )
    checked = validate_package(temporary, plan.input)
    require(
        written == checked and checked.frame_count > 0,
        "package failed readback validation",
    )
    require(load(temporary / "hc/quality.json") == qc, "stored Episode quality differs")
    save(work / "manifest.json", checked.model_dump(mode="json"))
    temporary.rename(work / "package")
    result.update(
        stage="complete",
        status="PASS",
        written_frames=checked.frame_count,
        content_hash=checked.content_hash,
        candidate_data_version=plan.input.data_version_id,
        package_path=str(work / "package"),
    )


def record_native_reference(raw, work, cli):
    """Run the native CLI once; give the platform only input timing and device layout."""
    output = work / "native-reference"
    launcher = Path(__file__).with_name("record_native_mcap_cli.py")
    subprocess.run([sys.executable, str(launcher), str(raw), str(output), "--cli", cli], check=True)
    receipt = work / "device-timing"
    receipt.mkdir()
    for name in ("run.json", "deliveries.jsonl"):
        shutil.copyfile(output / name, receipt / name)
    with (output / "rows.jsonl").open() as rows, (receipt / "rows.jsonl").open("x") as clocks:
        for line in rows:
            row = json.loads(line)
            print(json.dumps({key: row[key] for key in ("frame_index", "read_ns")}), file=clocks)
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case_dir", type=Path)
    parser.add_argument("work_dir", type=Path)
    parser.add_argument("--candidate-src", type=Path)
    parser.add_argument("--action-offset-reject-ms", type=int,
                        help="Override only the action P95 reject limit in this isolated comparison profile")
    reference = parser.add_mutually_exclusive_group()
    reference.add_argument("--record-native", metavar="LEROBOT_RECORD",
                           help="Run the native executable against raw.mcap and use its actual device read times")
    reference.add_argument("--native-cli-receipt", type=Path,
                        help="Directory containing the actual device deliveries and reads from this source's native CLI run")
    args = parser.parse_args()
    case, work = args.case_dir.resolve(strict=True), args.work_dir.resolve()
    require(
        any(root in work.parents for root in (Path("/tmp"), Path("/var/tmp")))
        or any(path.parent == Path("/dev/shm") and path.name.startswith("hc-all-896897-") for path in work.parents),
        "work directory must be in scratch",
    )
    require(
        case != work and work not in case.parents,
        "work and case must be separate",
    )
    here = Path(__file__).resolve().parent
    src = (
        args.candidate_src
        or (
            here / "candidate/backend/src"
            if (here / "candidate/backend/src").is_dir()
            else here.parent / "backend/src"
        )
    ).resolve(strict=True)
    require(
        pwd.getpwuid(os.getuid()).pw_name in {"hc_op", "hcplatform"},
        "run as hcplatform on DSW or hc_op on development",
    )
    work.mkdir(parents=True, exist_ok=False)
    sys.path.insert(0, str(src))
    result = dict(
        status="ERROR",
        stage="input",
        case_dir=str(case),
        work_dir=str(work),
        production_writes=False,
    )
    try:
        receipt = args.native_cli_receipt.resolve(strict=True) if args.native_cli_receipt else None
        if args.record_native:
            result["stage"] = "native-record"
            receipt = record_native_reference(case / "raw.mcap", work, args.record_native)
        run(case, work, src, result, receipt, args.action_offset_reject_ms)
    except Exception as exc:
        result.update(error_type=type(exc).__name__, error=str(exc))
        (work / "error.log").write_text(traceback.format_exc())
    save(work / "result.json", result)
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return {"PASS": 0, "REJECT": 1, "ERROR": 2}[result["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
