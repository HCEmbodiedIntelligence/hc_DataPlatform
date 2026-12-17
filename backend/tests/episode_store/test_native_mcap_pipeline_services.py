"""Bare MCAP -> durable recording -> slice -> QC -> LeRobot primary -> exports.

The legacy catalog is a trap: any Lance access fails this test.
"""

import hashlib
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from hc_data_platform.capture_schemes.transactions import bind_raw_snapshot
from hc_data_platform.capture_schemes.web_uploads import PostgresWebUploadPlans
from hc_data_platform.continuous_recordings.mcap_native import McapProcessingConfig
from hc_data_platform.episode_store.collection_delivery_models import RequestCollectionDelivery
from hc_data_platform.ingest.raw_sources import PostgresRawSourceRepository
from hc_data_platform.lerobot_imports import mcap_processing
from hc_data_platform.lerobot_imports.models import (
    CommitLeRobotImportV1,
    CompleteLeRobotAssetV1,
    CreateLeRobotImportV1,
)
from hc_data_platform.lerobot_imports.processing import StartStoredProcessing
from hc_data_platform.lerobot_imports.service import LeRobotWebUploadService
from hc_data_platform.lerobot_imports.source_browser import OriginalSourceBrowser
from hc_data_platform.object_storage.checksums import crc64_ecma
from tests.continuous_recordings.test_mcap_native import synthetic_mcap
from tests.episode_store import test_recording_package_services as b
from tests.episode_store.test_complete_delivery_services import run_job
from tests.episode_store.test_detail_services import auth_for
from tests.robot_ingest.test_raw_derivation_services import uploaded_raw  # noqa


def register_timing_fixture(storage, scope, source_path, root, oracle):
    """Make a compact clock-only reference for this known, synthetic physical input."""
    from mcap.reader import make_reader
    from hc_data_platform.continuous_recordings.native_cli_timing import DEVICE_ORDER, TOPICS
    from hc_data_platform.lerobot_imports.native_timing import register_native_timing

    root.mkdir()
    kinds = {topic: kind for kind, topic in TOPICS.items()}
    indexes = dict.fromkeys(kinds, 0)
    count = 0
    with source_path.open("rb") as source, (root / "deliveries.jsonl").open("w") as output:
        for _, channel, msg in make_reader(source).iter_messages(topics=list(kinds)):
            event = dict(topic=channel.topic, kind=kinds[channel.topic], arrival_ns=msg.log_time,
                         mapped_ns=msg.log_time + 1, sequence=msg.sequence, topic_index=indexes[channel.topic])
            output.write(json.dumps(event) + "\n")
            indexes[channel.topic] += 1
            count += 1
    with (root / "rows.jsonl").open("w") as output:
        for i, row in enumerate(oracle):
            row["tick"] += 2
            for camera in row["cameras"].values():
                camera["ready"] += 1
            times = dict.fromkeys(DEVICE_ORDER, row["tick"])
            output.write(json.dumps(dict(frame_index=i, read_ns=times)) + "\n")
    sha = hashlib.sha256(source_path.read_bytes()).hexdigest()
    (root / "run.json").write_text(json.dumps(dict(schema="native-mcap-cli/v1", raw_sha256=sha, fps=30,
        frameset="paired", axes=["Joint1_R","Joint2_R"], upstream="b07adcc5e3ce42c26a248236dbb3571f84c28c43",
        rows=len(oracle), delivery_count=count, input_error=None)))
    register_native_timing(storage, scope, sha, root)


@pytest.mark.integration
@pytest.mark.parametrize("ingress", ["browser", "robot"])
@pytest.mark.parametrize(
    "sample",
    [
        "rgbd",
        "rgb",
        "joints",
        "stale-depth",
        "depth-limit",
        "legacy-late-depth",
        "strict-v1",
        "soft-depth",
        "undated-depth",
        "undated-strict",
        "undated-v1",
        "official-paired",
        "official-split",
        "official-timing",
        "holobrain",
        "hc-live",
    ],
)
def test_bare_mcap_to_slice_package_and_all_exports(
    uploaded_raw,  # noqa: F811
    tmp_path,
    monkeypatch,
    ingress,
    sample,
):
    official = sample.startswith("official-")
    undated = sample.startswith("undated-")
    historical_replay = sample in {"strict-v1", "undated-v1"}
    floor_grid = historical_replay or sample == "legacy-late-depth"
    joint_only, rgb_only = sample == "joints", sample in {"rgb", "hc-live"}
    repository, storage, old_upload, _, old_command, _ = uploaded_raw
    remote_trial = sample == "rgbd" and ingress == "browser"
    worker_storage = storage
    if remote_trial:
        from tests.episode_store.oss_only_mcap_fixture import configured_oss
        durable_cache = tmp_path / "service-cache"
        worker_storage = configured_oss(storage, durable_cache, monkeypatch)
    target = old_upload.target
    episode_id = "episode_full_recording" if sample == "hc-live" else "episode_mcap_cut"
    identity = b.EpisodeIdentity(
        organization_id=target.organization_id,
        project_id=target.project_id,
        region_code=target.region_code,
        dataset_id="dataset_raw_pinning",
        episode_id=episode_id,
        rollout_id="placeholder",
    )
    source = SimpleNamespace(identity=identity, schema_snapshot_id="mcap-schema")
    scope = b.RecordingScope(
        organization_id=identity.organization_id,
        project_id=identity.project_id,
        region_code=identity.region_code,
    )
    auth = b.AuthContext(
        subject_id="mcap-test",
        organization_ids=frozenset({identity.organization_id}),
        project_ids=frozenset({identity.project_id}),
        region_codes=frozenset({identity.region_code}),
        organization_scope_triples=frozenset({identity.scope}),
        scope_pairs=frozenset({identity.scope[1:]}),
        capabilities=frozenset(
            {"upload.read", "upload.manage", "annotation.save", "annotation.submit"}
        ),
    )
    with b.scoped(source):
        service = LeRobotWebUploadService(
            worker_storage,
            capture_plans=PostgresWebUploadPlans(repository.connections),
            raw_sources=PostgresRawSourceRepository(
                repository.connections, capture_snapshot_writer=bind_raw_snapshot
            ),
        )
        raw_bytes = synthetic_mcap(
            tmp_path / "source.mcap",
            joint_only=joint_only,
            rgb_only=rgb_only,
            camera_source_clocks=True,
            offsets=None if floor_grid else [round(i*10**9/30) for i in range(12)],
            split_devices=undated or sample in {"stale-depth","depth-limit","strict-v1","soft-depth","legacy-late-depth"},
            last_depth_header_age_ns=(10**9 + (b.frame_time(11) if floor_grid else round(11*10**9/30))) if undated else {
                "stale-depth": 50_000_001,
                "strict-v1": 50_000_001,
                "soft-depth": 50_000_001,
                "depth-limit": 50_000_000,
                "legacy-late-depth": 50_000_001,
            }.get(sample),
        ).read_bytes()
        if floor_grid:
            current_document = mcap_processing.mcap_document

            def historical_receipt(*args):
                document = current_document(*args)
                if sample == "legacy-late-depth":
                    document.pop("training_alignment")
                else:
                    document["training_alignment"] = "lerobot-record-replay/1"
                return document

            monkeypatch.setattr(mcap_processing, "mcap_document", historical_receipt)
        configuration = dict(
            state_topic="/joint_states",
            action_topic="/joint_cmd",
            joint_names=["joint"],
            joint_units=["rad"],
            collection_mode="JOINT_ONLY" if joint_only else "RGB",
            time_source="STATE_LOG_TIME" if joint_only else "RGB_LOG_TIME",
            primary_camera=None if joint_only else "/color",
            depth_scale_m_per_unit=None if joint_only else 0.001,
            depth_unit_evidence=None if joint_only else "synthetic fixture 1000=1m",
            cameras=[]
            if joint_only
            else [
                dict(
                    camera_id="head",
                    topic="/color",
                    message_type="sensor_msgs/msg/CompressedImage",
                    kind="rgb",
                    required=True,
                ),
                dict(
                    camera_id="head_depth",
                    topic="/depth",
                    message_type="sensor_msgs/msg/CompressedImage",
                    kind="depth",
                    required=True,
                ),
            ],
        )
        if sample in {"stale-depth", "undated-strict"}:
            configuration["camera_quality_policy"] = "source-age-strict/1"
        if official:
            fixture_dir = Path(__file__).parents[1] / "fixtures/openarm-record-loop"
            raw_bytes = (fixture_dir/"synthetic.mcap").read_bytes()
            assert hashlib.sha256(raw_bytes).hexdigest() == "eba2825e783c2375f588e77ac5c0a5dcaac3c2b01bb81b5dc9d0aa661258a2b7"
            oracle_key = "official-paired" if sample == "official-timing" else sample
            oracle = json.loads((fixture_dir/"record-loop.json").read_bytes())["rows"][oracle_key]
            if sample == "official-timing":
                register_timing_fixture(storage, identity.scope, fixture_dir / "synthetic.mcap",
                                        tmp_path / "native-timing", oracle)
            axes = ["Joint1_R", "Joint2_R"]
            configuration.update(state_topic="/observation/joint_states", action_topic="/action/joint_states",
                                 joint_names=axes, joint_units=["rad","rad"],
                                 primary_camera="/observation/cameras/head/color/compressed")
            for index, channel in enumerate(("color","depth")):
                configuration["cameras"][index]["topic"] = f"/observation/cameras/head/{channel}/compressed"
            if sample == "official-split":
                configuration["cameras"][1]["camera_id"] = "other_depth"
            configuration["numeric_sources"] = {
                "observation.aux_"+side: dict(topic=f"/action/{side}_hand/joint_states",
                    message_type="sensor_msgs/msg/JointState", fields=["position."+axis for axis in axes])
                for side in ("left","right")}
        if rgb_only:
            configuration["cameras"] = configuration["cameras"][:1]
            configuration["depth_scale_m_per_unit"] = None
            configuration["depth_unit_evidence"] = None
        from hc_data_platform.capture_schemes import plans, schemes, tag_library
        from hc_data_platform.capture_schemes.models import (
            SchemeDraft,
            SetTaskPlan,
            VersionReference,
        )

        # Publish the task's source mapping before either ingress freezes its receipt.
        features = {
            name: dict(dtype="float64", shape=[1], names=["joint"], units=["rad"], role=role)
            for name, role in (("observation.state", "state"), ("action", "action"))
        }
        if official:
            for spec in features.values():
                spec.update(shape=[2], names=axes, units=["rad","rad"])
            for key in configuration["numeric_sources"]:
                features[key] = dict(dtype="float64", shape=[2], names=axes, units=["rad","rad"], role="numeric", required=True)
        for camera in configuration["cameras"]:
            kind = camera["kind"]
            features["observation.images." + camera["camera_id"]] = dict(
                dtype="video",
                shape=[24, 32, 1 if kind == "depth" else 3],
                names=["height", "width", "channels"],
                role=kind,
            )
        output = dict(
            algorithm="capture-structure/v2",
            time_source=configuration["time_source"],
            features=features,
        )
        configuration.update(semantic_output=output, maximum_time_error_ms=50, fps=30)
        parser = "native-mcap-recording/3"
        if sample == "holobrain":
            from hc_data_platform.capture_schemes.hc_tj import configuration as tj_configuration
            from tests.episode_store.test_holobrain_export import source as tj_source

            # Mildly early driver deliveries reveal whether this normalized input
            # retained the former state clock or uses the fixed replay tick.
            jitter_ns = (0, *([-3_000_000] * 10), 0)
            raw_times = [10**12 + b.frame_time(i) + d for i, d in enumerate(jitter_ns)]
            tj_source(tmp_path, cdr=True, timestamps=raw_times, rgb_arrival_offsets={2: 5_000_000})
            raw_bytes = (tmp_path / "raw.mcap").read_bytes()
            cfg, contract = tj_configuration(clock_evidence="synthetic shared ROS time")
            configuration = cfg.model_dump(mode="json")
            configuration["fps"] = 30
            output = contract.model_dump(mode="json")
            parser = "native-mcap-recording/4"
        if sample == "hc-live":
            from tests.episode_store import hc_recorder_sample

            raw_bytes, configuration, output = hc_recorder_sample.source(tmp_path)
            hc_recorder_sample.assert_preserved_control(tmp_path, configuration)
        definition = SchemeDraft(
            name="MCAP export fixture",
            expected_revision=0,
            # This oracle publishes joints at 28ms intervals. Preserve the reference cadence
            # without changing any platform defaults or camera-source freshness checks.
            **(
                {"quality_policy": {"synchronization": {"maximum_p95_offset_ns_risk": 28_000_000,
                                                        "maximum_p95_offset_ns_reject": 28_000_000}}}
                if official
                else {"quality_policy": {"completeness": {"minimum_ratio_reject": 0.95}}}
                if sample in {"stale-depth", "strict-v1", "undated-strict", "undated-v1"}
                else {}
            ),
            annotation_tags=["抓取"],
            output=output,
            adapters=[
                dict(source_format="MCAP", parser_version=parser, configuration=configuration)
            ],
        )
        with repository.connections() as db:
            tag_library.create(
                db, identity.organization_id, tag_library.LibraryTag(name="抓取"), "tester"
            )
            schemes.save(db, identity.organization_id, "mcap-export", definition, "tester")
            published = schemes.publish(db, identity.organization_id, "mcap-export", 1, "tester")
            reference = VersionReference(**{k: published[k] for k in VersionReference.model_fields})
            from hc_data_platform.capture_schemes import associations
            from hc_data_platform.capture_schemes.models import AssociateScheme

            associations.associate(
                db,
                identity.organization_id,
                old_command.robot_id,
                AssociateScheme(expected_revision=0, scheme=reference),
                "tester",
            )
            plans.save_plan(
                db,
                identity.scope,
                old_command.collection_task_id,
                SetTaskPlan(expected_revision=0, scheme=reference),
                "tester",
            )
        slice_end, expected_frames = (6, 5) if official else (10, 6 if sample == "hc-live" else 9)
        if sample in {"soft-depth","undated-depth"}:
            slice_end, expected_frames = 12, 11
        if ingress == "robot":
            robot_upload = upload_robot_mcap(
                repository, storage, old_upload, old_command, raw_bytes, configure=False
            )
            raw_id = robot_upload.raw_source_id
        else:
            manifest = CreateLeRobotImportV1(
                dataset_id=identity.dataset_id,
                collection_task_id=old_command.collection_task_id,
                robot_id=old_command.robot_id,
                source_format="MCAP",
                files=({"path": "source.mcap", "size": len(raw_bytes), "part_count": 1},),
            )
            grant = service.begin(auth=auth, **scope.model_dump(), manifest=manifest)
            asset = grant.assets[0]
            service.upload_part(
                auth=auth,
                **scope.model_dump(),
                import_id=grant.import_id,
                dataset_id=manifest.dataset_id,
                path=asset.path,
                multipart_upload_id=asset.multipart_upload_id,
                part_number=1,
                body=io.BytesIO(raw_bytes),
                size=len(raw_bytes),
            )
            service.complete_asset(
                auth=auth,
                **scope.model_dump(),
                import_id=grant.import_id,
                command=CompleteLeRobotAssetV1(
                    dataset_id=manifest.dataset_id,
                    path=asset.path,
                    multipart_upload_id=asset.multipart_upload_id,
                    size=len(raw_bytes),
                    part_count=1,
                ),
            )
            service.commit(
                auth=auth,
                **scope.model_dump(),
                import_id=grant.import_id,
                command=CommitLeRobotImportV1(manifest=manifest),
            )
            raw_id = grant.import_id
        browser = OriginalSourceBrowser(worker_storage, service.raw_sources)
        raw = browser.source(*identity.scope, raw_id)
        monkeypatch.setattr(mcap_processing, "connections", lambda: repository.connections)
        # Target setup/authorization is exercised by the normal target validator tests;
        # this fixture's robot is not registered as a browser data source.
        monkeypatch.setattr(mcap_processing, "validate_target", lambda *args: None)
        monkeypatch.setattr(
            mcap_processing,
            "profile",
            lambda *args: McapProcessingConfig(depth_scale_m_per_unit=0.001),
        )
        if ingress == "robot":
            # Robot commit must create the durable event itself; no manual process call.
            progress = mcap_processing.progress(identity.scope, raw_id)
        else:
            progress = mcap_processing.start(
                identity.scope,
                raw,
                browser.manifest(raw),
                StartStoredProcessing(
                    collection_task_id=old_command.collection_task_id, robot_id=old_command.robot_id
                ),
            )
        assert progress["files"][0]["status"] == "PENDING", progress["files"][0]
        processing_id = progress["files"][0]["processing_id"]
        with repository.transaction() as cursor:
            cursor.execute(
                "SELECT envelope FROM core.outbox_events "
                "WHERE envelope->'payload'->>'mcap_processing_id'=%s",
                (processing_id,),
            )
            event = b.DomainEventEnvelope.model_validate(cursor.fetchone()[0])
        handler = b.RecordingOutboxHandler(
            repository.connections, worker_storage, registrations=b.PostgresRecordingRegistration()
        )
        scratch_attempts = []
        if remote_trial:
            # Remove the generator's original. Both attempts must fetch the uploaded object.
            (tmp_path / "source.mcap").unlink()
            publish = mcap_processing._publish_derived

            def observe_publish(store, prefix, output, files, checkpoint, **kwargs):
                attempt = output.parent
                assert (attempt / "source.mcap").read_bytes() == raw_bytes
                assert list((output / "videos").glob("*.mp4"))
                assert not (output / "lerobot/meta/info.json").exists()
                scratch_attempts.append(attempt)
                if len(scratch_attempts) == 1:
                    raise InterruptedError("test interruption after encoding, before publication")
                return publish(store, prefix, output, files, checkpoint, **kwargs)

            monkeypatch.setattr(mcap_processing, "_publish_derived", observe_publish)
        with monkeypatch.context() as fault:

            def fail(*args, **kwargs):
                raise InterruptedError("test interruption before recording preparation")

            if not remote_trial:
                fault.setattr(mcap_processing, "prepare", fail)
            with pytest.raises(InterruptedError):
                handler.adopt(event)
        if remote_trial:
            assert len(scratch_attempts) == 1 and not scratch_attempts[0].exists()
            original_files = browser.manifest(raw)["files"]
            assert len(original_files) == 1
            original_key = original_files[0].get("object_key") or raw.storage_prefix + "/" + original_files[0]["path"]
            assert b"".join(storage.read_chunks(original_key)) == raw_bytes
        assert (
            mcap_processing.progress(identity.scope, raw.raw_source_id)["files"][0]["status"]
            == "FAILED"
        )
        if ingress == "robot":
            from hc_data_platform.lerobot_imports.recording_recovery import retry_recording_source

            assert retry_recording_source(*identity.scope, raw_id, factory=repository.connections)
            retried = mcap_processing.progress(identity.scope, raw_id)
        else:
            assert mcap_processing.retry_source(identity.scope, raw_id, repository.connections)
            retried = mcap_processing.progress(identity.scope, raw_id)
        assert retried["files"][0]["attempts"] == 1
        handler.adopt(event)  # Superseded attempts cannot restart or fail the retry.
        mcap_processing.mark_failed(repository.connections, event)
        assert (
            mcap_processing.progress(identity.scope, raw.raw_source_id)["files"][0]["status"]
            == "PENDING"
        )
        with repository.transaction() as cursor:
            cursor.execute(
                """SELECT envelope FROM core.outbox_events WHERE
                envelope->'payload'->>'mcap_processing_id'=%s AND
                envelope->'payload'->>'attempt'='1'""",
                (processing_id,),
            )
            event = b.DomainEventEnvelope.model_validate(cursor.fetchone()[0])
        handler.adopt(event)
        handler.adopt(event)  # Delivery redelivery must not duplicate or re-encode.
        result = mcap_processing.progress(identity.scope, raw.raw_source_id)["files"][0]
        assert result["status"] == "READY", result
        if remote_trial:
            assert len(set(scratch_attempts)) == 2 and not any(p.exists() for p in scratch_attempts)
            assert not list(durable_cache.rglob("payload"))
            assert not (durable_cache / "registered-mcap").exists()
        if ingress == "robot":
            from hc_data_platform.collection_tasks.captures import read_captures
            from hc_data_platform.robot_ingest.processing_dispatch import mcap_result

            assert mcap_result(repository.connections, robot_upload)["status"] == "PENDING_QC"
            with repository.transaction() as cursor:
                captures = read_captures(cursor, *identity.scope, old_command.collection_task_id)
            capture = next(c for c in captures if c.upload_id == robot_upload.upload_id)
            assert capture.recording_id == result["recording_id"]
            assert capture.stage == "PENDING_QC" and capture.qc_outcome is None
        records = b.PostgresContinuousRecordingRepository(repository.connections)
        record = records.get(scope, result["recording_id"])
        assets = b.PostgresRecordingAssetRepository(repository.connections)
        upload = assets.get_upload(scope, record.recording_upload_id)
        # Both RGB and physical depth are committed MP4 media, not loose source images.

        declarations = {a.path: a for a in upload.command.assets}
        stored = {a.manifest.path: a for a in assets.list_assets(scope, upload.upload_id)}

        def artifact(path):
            return b"".join(storage.read_chunks(stored[path].object_key))

        provenance = json.loads(artifact("mcap-provenance.json"))
        if floor_grid or sample != "official-timing":
            assert "lerobot_intermediate" not in provenance
        else:
            descriptor = provenance["lerobot_intermediate"]
            assert descriptor["root"] == "lerobot" and descriptor["format"] == "lerobot_v3"
            bundle = {path.removeprefix("lerobot/"): asset for path, asset in stored.items()
                      if path.startswith("lerobot/")}
            assert descriptor["object_prefix"].endswith("/lerobot-v3/" + descriptor["bundle_sha256"])
            assert descriptor["file_count"] == len(bundle)
            if remote_trial:
                # Reopen through MinIO alone, with a fresh download root and no worker-local paths.
                import pyarrow.parquet as pq
                cold = tmp_path / "cold-from-remote"
                for relative, member in bundle.items():
                    target_path = cold / relative
                    target_path.parent.mkdir(exist_ok=True, parents=True)
                    with target_path.open("xb") as stream:
                        for chunk in storage.read_chunks(member.object_key):
                            stream.write(chunk)
                    with target_path.open("rb") as stream:
                        assert hashlib.file_digest(stream, "sha256").hexdigest() == member.manifest.sha256
                table = pq.read_table(next((cold / "data").rglob("*.parquet")))
                assert table.num_rows == descriptor["frames"]
                assert {"observation.state", "action", "timestamp"} <= set(table.column_names)
                import av
                videos = list((cold / "videos").rglob("*.mp4"))
                assert len(videos) == 2
                for video in videos:
                    with av.open(str(video)) as container:
                        assert sum(1 for _ in container.decode(video=0)) == table.num_rows
            assert all(asset.object_key == f"{descriptor['object_prefix']}/{relative}"
                       for relative, asset in bundle.items())
            info = json.loads(artifact("lerobot/meta/info.json"))
            assert info["total_frames"] == descriptor["frames"] == provenance["frames"]
            assert info["total_episodes"] == 1
            assert any(key.startswith("lerobot/data/") and key.endswith(".parquet") for key in stored)
            assert provenance["sampling_evidence"] == (
                "native-cli-device-read-times/1" if sample == "official-timing" else "direct-mcap/1"
            )
            if sample == "official-timing":
                assert provenance["native_cli_timing"]["raw_sha256"] == hashlib.sha256(raw_bytes).hexdigest()
        if sample == "legacy-late-depth":
            assert "training_alignment" not in provenance
        else:
            assert provenance["training_alignment"] == ("lerobot-record-replay/1" if historical_replay else "lerobot-record-replay/3")
        if sample in {"holobrain", "depth-limit", "stale-depth", "strict-v1", "soft-depth"}:
            steps = [
                json.loads(line)["row"] for line in artifact("source/frames.jsonl").splitlines()
            ]
            if sample == "holobrain":
                assert [r["target_time_ns"] for r in steps] == [
                    10**12 + round(i*10**9/30) for i in range(12)
                ]
                assert [r["camera_timing"]["head"]["arrival_time_ns"] for r in steps[:4]] == [
                    raw_times[i] for i in (0, 1, 1, 3)
                ]
            else:
                last = steps[-1]["camera_timing"]["head_depth"]
                assert last["age_ns"] == (50_000_000 if sample == "depth-limit" else 50_000_001)
                assert last["cache_age_ns"] == 0
        if sample == "hc-live":
            from hc_data_platform.episode_store.selected_cache import (
                materialize_selected,
                selected_reference,
            )

            steps = [json.loads(line) for line in artifact("source/frames.jsonl").splitlines()]
            hc_recorder_sample.assert_trace(steps)
            frozen = selected_reference(provenance)
            rebuilt = tmp_path / "cold-selected.mcap"
            # A fresh job can rebuild the frozen selection even after cache eviction.
            materialize_selected(storage, frozen, provenance, rebuilt, rebuild=True)
            assert hashlib.sha256(rebuilt.read_bytes()).hexdigest() == frozen.object.sha256
        if joint_only:
            assert not upload.command.recording_config.cameras
            assert upload.command.schema_version == "continuous-recording-upload/v3"
            assert not any(a.role.value == "RAW_VIDEO" for a in declarations.values())
            # A caller cannot bypass the task's visual requirement through either
            # direct asset creation or the worker registration port.
            from uuid import uuid5

            from hc_data_platform.continuous_recordings.registration import VerifiedRecordingFacts
            from hc_data_platform.core.errors import ProblemException
            from hc_data_platform.security.audit import canonical_hash

            blocked_id = uuid4()
            blocked_command = upload.command.model_copy(
                update={"recording_id": "blocked-" + blocked_id.hex}
            )
            blocked_upload = upload.model_copy(
                update={
                    "upload_id": blocked_id,
                    "command": blocked_command,
                    "manifest_sha256": canonical_hash(blocked_command.model_dump(mode="json")),
                }
            )
            blocked_assets = tuple(
                a.model_copy(
                    update={
                        "upload_id": blocked_id,
                        "asset_id": uuid5(blocked_id, a.manifest.path),
                    }
                )
                for a in assets.list_assets(scope, upload.upload_id)
            )
            with repository.transaction() as cursor:
                cursor.execute(
                    "INSERT INTO ingest.robot_task_data_requirements "
                    "VALUES(%s,%s,%s,true,false,'test',now())",
                    (identity.organization_id, identity.project_id, old_command.collection_task_id),
                )
            with pytest.raises(ProblemException) as rejected:
                assets.create_upload(blocked_upload, blocked_assets)
            assert rejected.value.problem.code == "ROBOT_TASK_DATA_INCOMPATIBLE"
            with pytest.raises(ProblemException) as rejected, repository.transaction() as cursor:
                handler.registrations.register(
                    cursor, VerifiedRecordingFacts(blocked_upload, blocked_assets)
                )
            assert rejected.value.problem.code == "ROBOT_TASK_DATA_INCOMPATIBLE"
            assert assets.get_upload(scope, blocked_id) is None
            with repository.transaction() as cursor:
                cursor.execute(
                    "DELETE FROM ingest.robot_task_data_requirements "
                    "WHERE organization_id=%s AND project_id=%s AND collection_task_id=%s",
                    (identity.organization_id, identity.project_id, old_command.collection_task_id),
                )
        else:
            assert {c.codec for c in upload.command.recording_config.cameras} == (
                {"h264"} if rgb_only else {"h264", "hevc"}
            )
            assert len([a for a in declarations.values() if a.role.value == "RAW_VIDEO"]) == (
                1 if rgb_only else 2
            )
            assert any(p.endswith("_depth.mp4") for p in declarations) == (not rgb_only)
            assert any(p.endswith("validity/flags.parquet") for p in declarations) == (not rgb_only)
            assert any(p.endswith("report.json") for p in declarations) == (not rgb_only)
        with repository.transaction() as cursor:
            cursor.execute(
                "SELECT source_document FROM ingest.mcap_processing_files WHERE processing_id=%s",
                (processing_id,),
            )
            original = cursor.fetchone()[0]
            if sample != "legacy-late-depth":
                assert original["training_alignment"] == provenance["training_alignment"]
                assert original["training_fps"] == (100 if sample == "hc-live" else 30)
        assert b"".join(storage.read_chunks(original["object_key"])) == raw_bytes
        packages = b.EpisodePackageService(repository.connections, storage, tmp_path / "packages")
        staging = b.S3ProjectionArtifactStore(
            storage._client, storage._bucket, tmp_path / "staging"
        )
        from hc_data_platform.registry.snapshot_queries import published_model_inputs
        from hc_data_platform.robot_assets.binding_queries import locked_model_binding
        from hc_data_platform.robotics.scene_snapshots import RobotSceneSnapshots

        processor = b.ContinuousEpisodeProcessingService(
            connection_factory=repository.connections,
            repository=records,
            storage=storage,
            decoder=b.RegisteredDecoderProbe({("json", "jsonschema"): lambda _, m: json.loads(m)}),
            quality=b.QualityEngine(),
            alignment=b.AlignmentEngine(),
            fragment_writers=b.ArrowFragmentWriterFactory(tmp_path / "arrow"),
            staging=staging,
            staging_ttl=b.timedelta(hours=1),
            catalog_fragments=b.ArrowCatalogFragmentAdapter(b.ForbiddenLegacy()),
            catalog=b.ForbiddenLegacy(),
            media_repository=b.ForbiddenLegacy(),
            dataset_projection=b.PostgresDatasetIngestProjector(
                repository.connections, episode_packages=packages
            ),
            episode_packages=packages,
            robot_scenes=RobotSceneSnapshots(
                repository.connections,
                binding_query=locked_model_binding,
                model_query=published_model_inputs,
            ),
        )
        from tests.continuous_recordings.test_recording_quality import check_recording

        if sample in {"stale-depth", "strict-v1", "undated-strict", "undated-v1"}:
            from hc_data_platform.continuous_recordings.quality import RecordingQualityService

            resolver = b.PostgresContinuousEpisodeWorkflowInputResolver(
                repository.connections, b.ForbiddenLegacy(), package_schemas=packages.schemas
            )
            runner = RecordingQualityService(
                repository.connections, resolver, processor, storage=storage
            )
            outcome = runner.run(
                {
                    **scope.model_dump(),
                    "recording_id": record.recording_id,
                    "source_sha256": record.source_sha256,
                    "workflow_id": record.quality_workflow_id,
                }
            )
            assert (
                outcome["status"] == "REJECT"
                and "MCAP_CAMERA_FRAME_UNAVAILABLE" in outcome["finding_codes"]
            )
            assert records.get(scope, record.recording_id).status.value == "QC_FAILED"
            assert not records.list_episode_processing(scope, record.recording_id)
            with repository.transaction() as cursor:
                cursor.execute(
                    "SELECT report_document FROM ingest.recording_quality_reports "
                    "WHERE organization_id=%s AND report_id=%s",
                    (identity.organization_id, outcome["report_id"]),
                )
                diagnostic = cursor.fetchone()[0]["capture_quality"]["camera_failures"]["/depth"]
                assert diagnostic["count"] == 1
                assert diagnostic["first"]["age_ns"] == (None if undated else 50_000_001)
                if undated:
                    assert "image_source_missing" in diagnostic["first"]["reasons"]
                assert diagnostic["first"]["limit_ns"] == 50_000_000
                assert diagnostic["first"]["cache_age_ns"] == 0
                cursor.execute(
                    "SELECT count(*) FROM episode_store.versions "
                    "WHERE organization_id=%s AND status='COMMITTED'",
                    (identity.organization_id,),
                )
                assert cursor.fetchone()[0] == 0
                cursor.execute(
                    "SELECT count(*) FROM episode_store.delivery_jobs WHERE organization_id=%s",
                    (identity.organization_id,),
                )
                assert cursor.fetchone()[0] == 0
            assert b"".join(storage.read_chunks(original["object_key"])) == raw_bytes
            return
        check_recording(
            repository,
            processor,
            scope,
            record.recording_id,
            b.ForbiddenLegacy(),
            packages.schemas,
            ingest_first=sample == "hc-live",
        )
        record = records.get(scope, record.recording_id)
        recording_service = b.ContinuousRecordingService(
            records,
            None,
            assets,
            storage,
            decoder=b.RegisteredDecoderProbe({("json", "jsonschema"): lambda _, m: json.loads(m)}),
        )
        preview = recording_service.authorize_recording_videos(
            auth=auth, **scope.model_dump(), recording_id=record.recording_id
        )
        assert len(preview.sources) == (0 if joint_only else 1 if rgb_only else 2)
        window = recording_service.read_recording_sensor_window(
            auth=auth,
            **scope.model_dump(),
            recording_id=record.recording_id,
            topic=None,
            start_offset_ns=0,
            end_offset_ns=record.duration_ns,
            maximum_samples=100,
        )
        assert window.topic == "/observation/state" and len(window.samples) == (
            len(oracle) if official else 6 if sample == "hc-live" else 12
        )
        expected_joints = (
            configuration.get("state_joint_names") or configuration.get("joint_names") or ["joint"]
        )
        assert window.samples[0].value["names"] == list(expected_joints)
        if sample == "hc-live":
            revision = record.finalized_revision
            assert revision == 1 and record.ingest_mode == "WHOLE_RECORDING"
        else:
            args = dict(
                auth=auth,
                **scope.model_dump(),
                recording_id=record.recording_id,
                actor_id=auth.subject_id,
            )
            draft = recording_service.save_draft(
                **args,
                command=b.SaveSliceDraftCommand.model_validate(
                    {
                        "slices": [
                            {
                                "episode_id": episode_id,
                                "start_offset_ns": str(b.frame_time(1)),
                                "end_offset_ns": str(b.frame_time(slice_end)),
                                "title": "MCAP cut",
                            }
                        ]
                    }
                ),
                if_match=record.etag,
                request_id="mcap-draft",
            )
            finalized = recording_service.finalize(
                **args,
                expected_draft_revision=draft.revision.revision,
                if_match=draft.recording.etag,
                request_id="mcap-finalize",
            )
            revision = finalized.revision.revision
        annotation = b.AnnotationService(b.PostgresAnnotationRepository(repository.connections))
        b.publish_schema(source, annotation)
        config = upload.command.recording_config
        profile = b.QualityProfileV1(
            profile_id="mcap-quality-joints"
            if joint_only
            else "mcap-quality-rgb-only"
            if rgb_only
            else "mcap-quality-declared-cameras",
            required_topics=frozenset(
                [c.modality_key for c in config.cameras] + [s.topic for s in config.sensors]
            ),
        )
        with repository.transaction() as cursor:
            cursor.execute(
                """INSERT INTO
                quality_profiles(project_id,profile_id,profile_version,schema_version,profile_sha256,profile_json)
                VALUES (%s,%s,1,%s,%s,%s::jsonb) ON CONFLICT DO NOTHING""",
                (
                    identity.project_id,
                    profile.profile_id,
                    profile.schema_version,
                    profile.content_sha256(),
                    profile.content_bytes().decode(),
                ),
            )
        request = b.PostgresContinuousEpisodeWorkflowInputResolver(
            repository.connections, b.ForbiddenLegacy(), package_schemas=packages.schemas
        ).resolve(
            **scope.model_dump(),
            recording_id=record.recording_id,
            episode_id=episode_id,
            finalized_revision=revision,
        )
        assert request.storage_format == "lerobot_v3"

        def state(old, new, **fields):
            return processor.update_state(
                b.ContinuousEpisodeStateActivityInput(
                    **scope.model_dump(),
                    recording_id=record.recording_id,
                    episode_id=episode_id,
                    expected_status=old,
                    new_status=new,
                    **fields,
                )
            )

        state(b.Status.PENDING_QC, b.Status.QC_RUNNING)
        qc = processor.qc(request)
        assert qc.status == "PASS", qc
        if joint_only:
            assert qc.inspected_video_count == 0
            with repository.transaction() as cursor:
                cursor.execute(
                    (
                        """SELECT report_document FROM ingest.recording_episode_qc_reports WHERE
                        organization_id=%s AND project_id=%s AND region_code=%s AND
                        report_id=%s"""
                    ),
                    (*identity.scope, qc.report_id),
                )
                image_rules = [
                    r
                    for r in cursor.fetchone()[0]["rule_evidence"]["rules"]
                    if r["code"].startswith("QC_IMAGE_")
                ]
                assert image_rules and all(
                    r["status"] == "skip"
                    and r["reason"] == "NOT_APPLICABLE_NO_IMAGES"
                    and not r["participates_in_verdict"]
                    for r in image_rules
                )
        state(b.Status.QC_RUNNING, b.Status.PENDING_ALIGNMENT, qc_report_id=qc.report_id)
        state(
            b.Status.PENDING_ALIGNMENT,
            b.Status.ALIGNING,
            alignment_attempt_id="continuous-" + request.projection.source_sha256[:24],
        )
        aligned = processor.align(request)
        plan = aligned.package_plan
        committed = processor.commit_bundle(
            workflow_input=request,
            alignment=aligned.alignment,
            staged_manifest=aligned.staged_manifest,
            alignment_staging=aligned.alignment_staging,
            expected_dataset_version=None,
            expected_camera_ids=tuple(plan.feature_mapping),
            media_artifacts=(),
            package_plan=plan,
        )
        data = committed.derived_ready.data
        assert data.frame_count == expected_frames
        if official or sample in {"soft-depth","undated-depth"}:
            import pyarrow.parquet as pq
            from hc_data_platform.episode_store.writer import DATA_PATH

            package = packages.files.open(data.identity, data.data_version_id)
            with package.file(DATA_PATH) as committed_parquet:
                committed_rows = pq.read_table(committed_parquet).to_pylist()
            assert len(committed_rows) == expected_frames
            if official:
                trace = [json.loads(line)["row"] for line in artifact("source/frames.jsonl").splitlines()]
                assert len(trace) == len(oracle)
                for observed, row in zip(trace, oracle, strict=True):
                    assert observed["target_time_ns"] == row["tick"]
                    for index, kind in enumerate(("rgb","depth")):
                        cam = configuration["cameras"][index]["camera_id"]
                        src, expected = observed["camera_timing"][cam], row["cameras"][kind]
                        assert (src["source_sequence"],src["arrival_time_ns"],src["source_timestamp_ns"],
                                src["cache_ready_time_ns"],src["source_pixel_sha256"]) == (
                            expected["sequence"],expected["arrival"],expected["header"],expected["ready"],expected["sha256"])
                for i, (commit_row, row) in enumerate(zip(committed_rows,oracle[1:slice_end],strict=True)):
                    assert commit_row["timestamp"] == pytest.approx(i/30)
                    assert commit_row["hc.timestamp_ns"] == row["tick"]
                    for feature, field in (("observation.state","state"),("action","action"),
                                           ("observation.aux_left","aux_left"),("observation.aux_right","aux_right")):
                        assert commit_row[feature] == pytest.approx(row[field])
            else:
                flags = [json.loads(line) for line in artifact("source/frames.jsonl").splitlines()]
                assert all(row["valid"] for row in flags)
                assert committed_rows[-1]["hc.sample_valid"] is True
                if sample == "undated-depth":
                    source_time = committed_rows[-1]["hc.source_timestamps_ns.observation.images.head_depth"]
                    assert json.loads(source_time) == []
                    timing = flags[-1]["row"]["camera_timing"]["head_depth"]
                    assert timing["source_clock"] == "unavailable" and timing["cache_age_ns"] == 0
                    assert timing["source_pixel_sha256"]
                    with repository.transaction() as cursor:
                        cursor.execute(
                            "SELECT report_document FROM ingest.recording_quality_reports "
                            "WHERE organization_id=%s AND recording_id=%s",
                            (identity.organization_id, record.recording_id),
                        )
                        quality = cursor.fetchone()[0]["capture_quality"]
                    diagnostic = quality["camera_source_diagnostics"]["/depth"]
                    assert diagnostic["count"] == 1
                    assert diagnostic["first"]["reasons"] == ["image_source_missing"]
            return
        from dataclasses import replace

        export_auth = replace(
            auth_for(data),
            capabilities=auth_for(data).capabilities | {"export.create", "export.read"},
        )
        import zipfile

        from mcap.reader import make_reader

        from hc_data_platform.annotation.models import AnnotationTag
        from hc_data_platform.annotation.revision_files import (
            AnnotationRevisionFileService,
            PostgresRevisionFiles,
        )
        from hc_data_platform.annotation.selections import AnnotationSelections
        from tests.episode_store.test_annotation_bindings_services import actor

        task = b.AutomaticAnnotationTaskService(
            b.PostgresAutomaticAnnotationRepository(repository.connections)
        ).ensure_task(
            b.AutomaticAnnotationRequest(
                project_id=identity.project_id,
                region_code=identity.region_code,
                dataset_id=data.identity.dataset_id,
                rollout_id=data.identity.rollout_id,
                dataset_version=committed.version.version,
                lance_version=None,
                data_ref=data,
                dataset_schema_snapshot_id=request.schema_snapshot_id,
                base_step_count=data.frame_count,
                source_workflow_id=records.get_episode_processing(
                    scope, record.recording_id, episode_id
                ).workflow_id,
            )
        )
        state(
            b.Status.ALIGNING,
            b.Status.READY,
            alignment_attempt_id=aligned.staged_manifest.attempt_id,
            dataset_id=request.dataset_id,
            dataset_episode_id=plan.input.identity.episode_id,
            dataset_version=committed.version.version,
            data_ref=data,
            collection_version_id=committed.version.collection_version_id,
            annotation_task_id=task.task_id,
            aligned_media_camera_count=len(plan.feature_mapping),
        )
        if ingress == "robot":
            with repository.transaction() as cursor:
                captures = read_captures(cursor, *identity.scope, old_command.collection_task_id)
            capture = next(c for c in captures if c.upload_id == robot_upload.upload_id)
            assert capture.stage == "READY" and capture.qc_outcome == "PASS"
            assert capture.ready_episode_count == 1
        claimed = annotation.claim(task.task_id, actor(data.identity))
        annotation.save_draft(
            task.task_id,
            actor(data.identity),
            (),
            tags=(
                AnnotationTag(
                    annotation_id="pick",
                    tag_id="p",
                    path=("p",),
                    label="抓取",
                    start_step=0,
                    end_step=2,
                ),
            ),
            expected_revision=0,
            if_match=claimed.etag,
            client_mutation_id="save-current",
        )
        revision_files = AnnotationRevisionFileService(
            annotation, PostgresRevisionFiles(repository.connections), storage
        )
        annotation_auth = replace(
            export_auth,
            capabilities=export_auth.capabilities | {"annotation_task.read", "annotation.save"},
        )
        current = revision_files.status(task.task_id, 1, annotation_auth)
        revision_files.generate(
            task.task_id, 1, current.generation, current.revision_content_hash, annotation_auth
        )
        packages.deliveries.annotations = AnnotationSelections(revision_files, packages.files)
        selection = {
            "task_id": task.task_id,
            "revision": 1,
            "allow_unreviewed": True,
            "track": {"track_id": "task-segments", "label": "任务分段", "annotation_ids": ["pick"]},
        }
        formats = ["lerobot", "mcap", "original"]
        if sample == "holobrain":
            formats.append("holobrain")
        exports = [(f, a) for f in formats for a in (False, True)]
        if sample == "rgbd":
            exports.append(("lerobot_legacy", True))
        for mode, annotated in exports:
            format = "lerobot" if mode == "lerobot_legacy" else mode
            body = RequestCollectionDelivery(
                members=({"data": data, "annotation": selection if annotated else None},),
                modalities="auto" if mode == "lerobot" else "rgbd",
                output_format=format,
            )
            job = packages.deliveries.request_collection(
                body, "mcap-pipeline-" + mode + str(annotated), annotation_auth
            )
            run_job(packages.deliveries, job)
            if format == "lerobot":
                assert job.plan.archive_format == (
                    "lerobot_collection_zip/1"
                    if mode == "lerobot_legacy"
                    else "lerobot_collection_zip/3"
                )
            ready = packages.deliveries.status(job.job_id, annotation_auth)
            assert ready.status == "READY", (format, annotated, ready.error_code)
            row = packages.deliveries.repository.get_job(job.job_id)
            content = b"".join(storage.read_chunks(row["artifact_key"]))
            with zipfile.ZipFile(io.BytesIO(content)) as archive:
                if format == "mcap":
                    assert "delivery.json" not in archive.namelist()
                    assert "collection_records.json" not in archive.namelist()
                    assert not any(n.startswith("collection/hc/") for n in archive.namelist())
                    suffix = hashlib.md5(raw_bytes, usedforsecurity=False).hexdigest()
                    names = [n for n in archive.namelist() if n.endswith(".mcap")]
                    assert names and all(
                        n.rsplit("/", 1)[-1] == f"source_{suffix}.mcap" for n in names
                    )
                    mcap = io.BytesIO(archive.read(names[0]))
                    reader = make_reader(mcap, validate_crcs=True)
                    messages = list(reader.iter_messages())
                    if sample == "hc-live":
                        hc_recorder_sample.assert_selected_messages(messages, annotated=annotated)
                        continue
                    if sample == "holobrain":
                        import numpy as np
                        from PIL import Image

                        from hc_data_platform.continuous_recordings.mcap_native import decoded
                        from hc_data_platform.episode_store.committed_mcap import (
                            IMAGE_TOPICS,
                            JOINT_FEATURES,
                            PARAMETERS,
                        )
                        from hc_data_platform.verification.ports import McapRos2DecoderProbe

                        assert {c.topic for _, c, _ in messages} == set(JOINT_FEATURES) | set(
                            IMAGE_TOPICS.values()
                        ) | set(PARAMETERS)
                        decoder = McapRos2DecoderProbe()
                        joints = [
                            decoded(schema, channel, msg, decoder)
                            for schema, channel, msg in messages
                            if channel.topic == "/observation/joint_states"
                        ]
                        assert len(joints) == (2 if annotated else expected_frames)
                        for i, state in enumerate(joints, start=1):
                            assert list(state.position) == pytest.approx(
                                [j + i / 10 for j in range(17)]
                            )
                        depths = [
                            decoded(schema, ch, m, decoder)
                            for schema, ch, m in messages
                            if ch.topic == IMAGE_TOPICS["observation.images.head_depth"]
                        ]
                        assert len(depths) == len(joints)
                        with Image.open(io.BytesIO(bytes(depths[0].data))) as pic:
                            mm = np.asarray(pic)
                            assert mm.shape == (400, 640) and abs(int(mm[0, 0]) - 321) <= 1
                        continue
                    # The active adapter normalizes JointState fields and schema names.
                    # Compare joint values and original compressed image payloads at each time.
                    limit = 3 if annotated else slice_end
                    expected = list(
                        make_reader(io.BytesIO(raw_bytes)).iter_messages(
                            start_time=1_000_000_000 + b.frame_time(1),
                            end_time=1_000_000_000 + b.frame_time(limit),
                        )
                    )

                    def evidence(rows):
                        result = []
                        for _, channel, message in rows:
                            body = message.data
                            if channel.message_encoding == "json":
                                joint = json.loads(body)
                                body = (joint["name"], joint["position"])
                            result.append(
                                (
                                    channel.topic,
                                    channel.message_encoding,
                                    message.log_time,
                                    message.publish_time,
                                    message.sequence,
                                    body,
                                )
                            )
                        return result

                    assert evidence(messages) == evidence(expected)
                    assert {c.topic for _, c, _ in messages} == (
                        {"/joint_states", "/joint_cmd"}
                        if joint_only
                        else {"/color", "/joint_states", "/joint_cmd"}
                        if rgb_only
                        else {"/color", "/depth", "/joint_states", "/joint_cmd"}
                    )
                    assert len(messages) == (2 if annotated else expected_frames) * (
                        2 if joint_only else 3 if rgb_only else 4
                    )
                    selection_record = next(
                        m for m in reader.iter_metadata() if m.name == "hc.capture.selection"
                    )
                    document = json.loads(selection_record.metadata["document"])
                    assert document["annotation_revision"] == (1 if annotated else None)
                    assert document["span"]["task"] == ("抓取" if annotated else "Synthetic Raw")
                if format == "lerobot":
                    import pyarrow.parquet as pq

                    assert archive.testzip() is None
                    info_path = next(n for n in archive.namelist() if n.endswith("meta/info.json"))
                    info = json.loads(archive.read(info_path))
                    if sample == "hc-live":
                        hc_recorder_sample.assert_roundtrip(archive, annotated=annotated)
                    assert info["codebase_version"] == "v3.0"
                    assert info["total_frames"] == (2 if annotated else expected_frames)
                    assert ("observation.images.head_depth" in info["features"]) == (
                        mode == "lerobot_legacy" and not joint_only and not rgb_only
                    )
                    (data_name,) = [
                        n
                        for n in archive.namelist()
                        if "/data/chunk-" in "/" + n and n.endswith(".parquet")
                    ]
                    rows = pq.read_table(io.BytesIO(archive.read(data_name))).to_pylist()
                    if sample == "holobrain":
                        expected_source = tuple(range(1, 10))
                        for r, i in zip(rows, expected_source[: len(rows)], strict=True):
                            assert r["observation.state"] == pytest.approx(
                                [j + i / 10 for j in range(17)]
                            )
                    if not annotated:
                        package = packages.files.open(data.identity, data.data_version_id)
                        payloads = [
                            n for n in archive.namelist() if n.endswith(".mp4")
                        ]
                        for name in payloads:
                            with package.file(name) as committed_path:
                                assert archive.read(name) == committed_path.read_bytes()
                        if mode == "lerobot_legacy":
                            with package.file(data_name) as committed_path:
                                assert archive.read(data_name) == committed_path.read_bytes()
                    assert [r["frame_index"] for r in rows] == list(range(info["total_frames"]))
                if format == "holobrain":
                    import duckdb
                    import pyarrow as pa

                    assert archive.testzip() is None
                    state = json.loads(archive.read("state.json"))
                    (arrow_file,) = state["_data_files"]
                    rows = (
                        pa.ipc.open_stream(archive.read(arrow_file["filename"]))
                        .read_all()
                        .to_pylist()
                    )
                    expected_count = 2 if annotated else expected_frames
                    assert len(rows) == expected_count
                    assert [r["frame_index"] for r in rows] == list(range(expected_count))
                    # HoloBrain follows its RGB acquisition clock. Two training ticks
                    # selected the same physical RGB, which keeps its own numeric sources.
                    expected_rgb = (1, 1, 3, 4, 5, 6, 7, 8, 9)
                    for row, i in zip(rows, expected_rgb[:expected_count], strict=True):
                        assert row["head"]["timestamps"] == [raw_times[i]]
                        assert row["joints"]["position"]["data"] == pytest.approx(
                            [
                                *(j + i / 10 for j in range(7)),
                                i % 2,
                                *(j + i / 10 for j in range(7, 14)),
                                i % 2,
                            ]
                        )
                        assert len(row["actions"]["position"]["data"]) == 16
                        assert row["head"] and row["head_depth"]
                    db_path = tmp_path / f"result-{annotated}.duckdb"
                    db_path.write_bytes(archive.read("meta_db.duckdb"))
                    with duckdb.connect(str(db_path), read_only=True) as db:
                        lengths = db.execute("SELECT frame_num FROM episode").fetchall()
                        assert lengths == [(expected_count,)]
                if format == "original":
                    originals = [n for n in archive.namelist() if n.endswith("source.mcap")]
                    assert len(originals) == 1 and archive.read(originals[0]) == raw_bytes
                    document = json.loads(archive.read("collection/selections/000000.json"))
                    assert bool(document["annotations"]) == annotated


def upload_robot_mcap(
    repository,
    storage,
    old_upload,
    command,
    content,
    *,
    configure=True,
    asset_path="source.mcap",
    queued=True,
    reference=None,
    after_create=None,
):
    from hc_data_platform.robot_ingest.models import (
        CompleteAssetCommand,
        CompletedPart,
        IssueCredentialCommand,
        RobotIngestAssetManifest,
        RobotIngestUploadManifest,
        UpdateRobotIngestIdentity,
    )
    from hc_data_platform.robot_ingest.repository import PostgresRobotIngestRepository
    from hc_data_platform.robot_ingest.service import RobotIngestService

    target = old_upload.target
    scope = (target.organization_id, target.project_id, target.region_code)
    auth = b.AuthContext(
        subject_id="mcap-robot-test",
        organization_ids=frozenset({scope[0]}),
        project_ids=frozenset({scope[1]}),
        region_codes=frozenset({scope[2]}),
        organization_scope_triples=frozenset({scope}),
        scope_pairs=frozenset({scope[1:]}),
        organization_scoped_capabilities=frozenset({(scope[0], scope[1], "ingest_source.manage")}),
    )
    service = RobotIngestService(
        PostgresRobotIngestRepository.from_dsn(
            os.environ["HC_G1_TEST_POSTGRES_DSN"], repository.connections
        ),
        storage,
        credential_hmac_key="mcap-robot-integration-key",
    )
    identity_args = dict(
        auth=auth,
        organization_id=scope[0],
        project_id=scope[1],
        ingest_identity_id=old_upload.ingest_identity_id,
    )
    existing = service.repository.get_identity(scope[0], old_upload.ingest_identity_id)
    service.update_identity(
        **identity_args,
        command=UpdateRobotIngestIdentity(
            allowed_formats=("MCAP",),
            allowed_transports=existing.allowed_transports,
            upload_policy=existing.upload_policy,
        ),
    )
    token = service.issue_credential(
        **identity_args, command=IssueCredentialCommand()
    ).credential.token
    if configure:
        with repository.transaction() as cursor:
            cursor.execute(
                "INSERT INTO ingest.mcap_robot_profiles VALUES (%s,%s,%s,%s,%s::jsonb,now())",
                (
                    *scope,
                    command.robot_id,
                    json.dumps(
                        dict(
                            state_topic="/joint_states",
                            action_topic="/joint_cmd",
                            primary_camera="/color",
                            depth_scale_m_per_unit=0.001,
                        )
                    ),
                ),
            )
    upload = service.create_upload(
        token=token,
        manifest=RobotIngestUploadManifest(
            processing_config=reference,
            client_upload_id=str(uuid4()),
            collection_task_id=command.collection_task_id,
            robot_id=command.robot_id,
            source_format="MCAP",
            source_format_version="0",
            capture_mode="CONTINUOUS",
            capture_started_at=command.capture_started_at,
            capture_ended_at=command.capture_ended_at,
            assets=(
                RobotIngestAssetManifest(
                    asset_id="mcap",
                    path=asset_path,
                    size_bytes=len(content),
                    sha256=hashlib.sha256(content).hexdigest(),
                    crc64=crc64_ecma(content),
                    media_type="application/mcap",
                ),
            ),
        ),
    ).data
    if after_create:
        after_create()
    asset = upload.assets[0]
    part = storage.upload_part_stream(
        asset.object_key, asset.multipart_upload_id, 1, io.BytesIO(content), len(content)
    )
    service.complete_asset(
        token=token,
        upload_id=upload.upload_id,
        asset_id=asset.asset_id,
        command=CompleteAssetCommand(parts=(CompletedPart(part_number=1, etag=part.etag),)),
    )
    committed = service.commit_upload(token=token, upload_id=upload.upload_id).data
    assert (
        service.commit_upload(token=token, upload_id=upload.upload_id).data.raw_source_id
        == committed.raw_source_id
    )
    with repository.transaction() as cursor:
        cursor.execute(
            """SELECT count(*) FROM core.outbox_events WHERE organization_id=%s AND project_id=%s
            AND region_code=%s AND envelope->>'aggregate_id'=%s""",
            (*scope, committed.raw_source_id),
        )
        assert cursor.fetchone()[0] == int(queued)
    return committed


@pytest.mark.integration
def test_robot_mcap_missing_mapping_settles_and_retries_original(
    uploaded_raw,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    from hc_data_platform.lerobot_imports.recording_recovery import retry_recording_source
    from hc_data_platform.robot_ingest.processing_dispatch import mcap_result

    repository, storage, old, _, command, _ = uploaded_raw
    scope = (old.target.organization_id, old.target.project_id, old.target.region_code)
    monkeypatch.setattr(mcap_processing, "connections", lambda: repository.connections)
    content = synthetic_mcap(tmp_path / "source.mcap").read_bytes()
    upload = upload_robot_mcap(
        repository, storage, old, command, content, configure=False, queued=False
    )
    original = mcap_processing.progress(scope, upload.raw_source_id)["files"][0]
    assert original["error"] == "ROBOT_PROCESSING_CONFIG_REQUIRED"
    assert mcap_result(repository.connections, upload)["status"] == "FAILED"
    assert retry_recording_source(*scope, upload.raw_source_id, factory=repository.connections)
    assert mcap_processing.progress(scope, upload.raw_source_id)["files"][0] == original
    from hc_data_platform.continuous_recordings.mcap_native import inspect
    from hc_data_platform.robot_processing import service as configs
    from hc_data_platform.robot_processing.models import Draft, Publish

    configuration = dict(
        state_topic="/joint_states",
        action_topic="/joint_cmd",
        primary_camera="/color",
        joint_names=["joint"],
        joint_units=["rad"],
        depth_scale_m_per_unit=0.001,
        depth_unit_evidence="fixture 1000=1m",
        cameras=[
            dict(
                camera_id="head",
                topic="/color",
                message_type="sensor_msgs/msg/CompressedImage",
                kind="rgb",
                required=True,
            )
        ],
    )
    with repository.connections() as db:
        configs.save(
            db,
            scope[0],
            command.robot_id,
            "fixed",
            Draft(
                expected_revision=0, name="Fixed", software="fixture", configuration=configuration
            ),
            "test",
        )
        configs.validate(
            db,
            scope[0],
            command.robot_id,
            "fixed",
            1,
            inspect(tmp_path / "source.mcap"),
            {"fixture": True},
            "test",
        )
        version = configs.publish(
            db, scope[0], command.robot_id, "fixed", Publish(expected_revision=1), "test"
        )["versions"][0]
        db.commit()
    # Publishing a default cannot change an existing rejected snapshot.
    assert retry_recording_source(*scope, upload.raw_source_id, factory=repository.connections)
    assert mcap_processing.progress(scope, upload.raw_source_id)["files"][0] == original
    browser = OriginalSourceBrowser(storage, PostgresRawSourceRepository(repository.connections))
    raw = browser.source(*scope, upload.raw_source_id)
    monkeypatch.setattr(mcap_processing, "validate_target", lambda *args: None)
    result = mcap_processing.start(
        scope,
        raw,
        browser.manifest(raw),
        StartStoredProcessing(
            robot_id=command.robot_id,
            collection_task_id=command.collection_task_id,
            processing_config={k: version[k] for k in ("scheme_id", "version", "content_sha256")},
        ),
    )
    assert (
        len(result["history"]) == 2
        and result["files"][0]["processing_id"] != original["processing_id"]
    )
    with repository.transaction() as cursor:
        cursor.execute(
            (
                "SELECT envelope FROM core.outbox_events WHERE "
                "envelope->'payload'->>'mcap_processing_id'=%s"
            ),
            (result["files"][0]["processing_id"],),
        )
        current = b.DomainEventEnvelope.model_validate(cursor.fetchone()[0])
    handler = b.RecordingOutboxHandler(
        repository.connections, storage, registrations=b.PostgresRecordingRegistration()
    )
    handler.adopt(current)
    assert mcap_result(repository.connections, upload)["status"] == "AWAITING_SLICE"
    assert b"".join(storage.read_chunks(upload.assets[0].object_key)) == content


@pytest.mark.integration
def test_unsupported_mcap_layout_retains_receipt_and_reports_failure(
    uploaded_raw,  # noqa: F811
    tmp_path,
):
    from hc_data_platform.collection_tasks.captures import read_captures

    repository, storage, old, _, command, _ = uploaded_raw
    scope = (old.target.organization_id, old.target.project_id, old.target.region_code)
    content = synthetic_mcap(tmp_path / "source.mcap").read_bytes()
    upload = upload_robot_mcap(
        repository,
        storage,
        old,
        command,
        content,
        configure=False,
        asset_path="unsupported.bin",
        queued=False,
    )
    assert upload.state.value == "COMMITTED"
    assert upload.processing_status.value == "FAILED"
    with repository.transaction() as cursor:
        item = next(c for c in read_captures(cursor, *scope) if c.upload_id == upload.upload_id)
    assert item.stage == "FAILED" and item.error_code == "ROBOT_PROCESSOR_UNAVAILABLE"
    assert item.received and item.qc_outcome is None
    assert b"".join(storage.read_chunks(upload.assets[0].object_key)) == content


@pytest.mark.integration
def test_recording_snapshot_fixed_before_commit_and_unknown_version_retains_raw(
    uploaded_raw,  # noqa: F811
    tmp_path,
):
    from hc_data_platform.continuous_recordings.mcap_native import inspect
    from hc_data_platform.robot_ingest.models import RobotIngestUploadEnvelope
    from hc_data_platform.robot_processing import service as configs
    from hc_data_platform.robot_processing.models import Draft, Publish

    repo, storage, old, _, command, _ = uploaded_raw
    scope = (old.target.organization_id, old.target.project_id, old.target.region_code)
    source = synthetic_mcap(tmp_path / "source.mcap", joint_only=True)
    cfg = dict(
        collection_mode="JOINT_ONLY",
        time_source="STATE_LOG_TIME",
        state_topic="/joint_states",
        action_topic="/joint_cmd",
        joint_names=["joint"],
        joint_units=["rad"],
    )

    def version(revision):
        with repo.connections() as db:
            configs.save(
                db,
                scope[0],
                command.robot_id,
                "fixed",
                Draft(
                    expected_revision=revision - 1,
                    name="Fixed",
                    software="fixture",
                    configuration={**cfg, "maximum_time_error_ms": 50 - revision},
                ),
                "test",
            )
            configs.validate(
                db,
                scope[0],
                command.robot_id,
                "fixed",
                revision,
                inspect(source),
                {"fixture": True},
                "test",
            )
            v = configs.publish(
                db, scope[0], command.robot_id, "fixed", Publish(expected_revision=revision), "test"
            )["versions"][0]
            db.commit()
            return v

    first = version(1)
    uploaded = upload_robot_mcap(
        repo,
        storage,
        old,
        command,
        source.read_bytes(),
        configure=False,
        after_create=lambda: version(2),
    )
    assert uploaded.processing_config_snapshot["version"] == 1
    with repo.connections() as db:
        assert (
            db.execute(
                (
                    """SELECT config_reference FROM ingest.mcap_processing_files WHERE
                    organization_id=%s AND raw_source_id=%s"""
                ),
                (scope[0], uploaded.raw_source_id),
            ).fetchone()[0]["version"]
            == 1
        )
    assert (
        "processing_config_snapshot"
        not in RobotIngestUploadEnvelope(data=uploaded).model_dump(mode="json")["data"]
    )
    assert "processing_config_snapshot" in uploaded.model_dump(
        mode="json"
    )  # persistence retains it
    next_upload = upload_robot_mcap(
        repo, storage, old, command, source.read_bytes(), configure=False
    )
    assert next_upload.processing_config_snapshot["version"] == 2
    old_reference = {k: first[k] for k in ("scheme_id", "version", "content_sha256")}
    fixed = upload_robot_mcap(
        repo, storage, old, command, source.read_bytes(), configure=False, reference=old_reference
    )
    assert fixed.processing_config_snapshot["version"] == 1
    unknown = upload_robot_mcap(
        repo,
        storage,
        old,
        command,
        source.read_bytes(),
        configure=False,
        reference={**old_reference, "version": 999},
        queued=False,
    )
    assert unknown.state.value == "COMMITTED"
    assert unknown.processing_config_snapshot["error"] == "ROBOT_PROCESSING_CONFIG_VERSION_UNKNOWN"
    assert b"".join(storage.read_chunks(unknown.assets[0].object_key)) == source.read_bytes()
