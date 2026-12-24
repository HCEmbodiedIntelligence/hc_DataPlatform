"""Real CDR decoding, physical-depth media and explicit missing-frame evidence."""

import io
import json

import av
import numpy as np
import pytest
from mcap.reader import make_reader
from mcap.writer import Writer
from PIL import Image

from hc_data_platform.continuous_recordings.asset_models import RecordingConfigurationV1
from hc_data_platform.continuous_recordings.mcap_native import inspect, prepare, resolve
from tests.workflow.test_mcap_camera import SCHEMA, message


def synthetic_mcap(path, missing=(), joint_only=False, rgb_only=False, *, offsets=None, depth_profile=None, last_depth_age_ns=None, camera_source_clocks=False, last_depth_header_age_ns=None, split_devices=False):
    image = io.BytesIO()
    Image.new("RGB", (32, 24), (80, 110, 160)).save(image, "JPEG")
    depth = io.BytesIO()
    Image.fromarray(np.full((24, 32), 1000, dtype=np.uint16)).save(depth, "PNG")
    with path.open("wb") as stream:
        writer = Writer(stream, enable_crcs=True, enable_data_crcs=True)
        writer.start(profile="ros2")
        image_schema = writer.register_schema(SCHEMA.name, SCHEMA.encoding, SCHEMA.data)
        depth_metadata = {"hc.depth_source": json.dumps(depth_profile)} if depth_profile else {}
        channels = {
            "/color": writer.register_channel("/color", "cdr", image_schema),
            "/depth": writer.register_channel("/depth", "cdr", image_schema, depth_metadata),
        }
        joint_schema = writer.register_schema("sensor_msgs/JointState", "jsonschema", b"{}")
        channels.update(
            {
                k: writer.register_channel(k, "json", joint_schema)
                for k in ("/joint_states", "/joint_cmd")
            }
        )
        if offsets is None:
            offsets = [i * 10**9 // 30 for i in range(12)]
        for i, offset in enumerate(offsets):
            stamp = 1_000_000_000 + offset
            for topic, body in (
                ("/color", image.getvalue()),
                ("/depth", depth.getvalue()),
            ):
                if i not in missing and not joint_only and not (rgb_only and topic == "/depth"):
                    image_time = stamp
                    if topic == "/depth" and last_depth_age_ns is not None:
                        if i >= len(offsets) - 2:
                            continue
                        if i == len(offsets) - 3:
                            image_time = 1_000_000_000 + offsets[-1] - last_depth_age_ns
                    header = image_time if camera_source_clocks else i
                    if topic == "/depth" and last_depth_header_age_ns is not None:
                        if i == len(offsets) - 2:
                            continue
                        if i == len(offsets) - 1:
                            header = image_time - last_depth_header_age_ns
                    encoded = message(body, "jpeg" if topic == "/color" else "16UC1; png", header,
                                      frame_id=topic if split_devices else "camera").data
                    writer.add_message(channels[topic], image_time, encoded, image_time, i)
            for topic, value in (("/joint_states", i * 0.01), ("/joint_cmd", i * 0.01 + 0.02)):
                if joint_only and i in missing:
                    continue
                writer.add_message(
                    channels[topic],
                    stamp,
                    json.dumps({"name": ["joint"], "position": [value]}).encode(),
                    stamp,
                    i,
                )
        writer.finish()
    return path


def test_prepare_cdr_mcap_retains_absolute_values_and_exposes_gaps(tmp_path):
    source = synthetic_mcap(tmp_path / "raw.mcap", missing=(4, 5, 6))
    with pytest.raises(ValueError, match="DEPTH_UNITS_REQUIRED"):
        resolve(
            {
                "state_topic": "/joint_states",
                "action_topic": "/joint_cmd",
                "primary_camera": "/color",
            },
            inspect(source),
        )
    config, provenance = prepare(
        source,
        tmp_path / "recording",
        {
            "state_topic": "/joint_states",
            "action_topic": "/joint_cmd",
            "primary_camera": "/color",
            "depth_scale_m_per_unit": 0.001,
        },
    )
    RecordingConfigurationV1.model_validate(config)
    assert len(config["cameras"]) == 2
    assert provenance["invalid_frames"] >= 2
    assert provenance["duration_ns"] >= 400_000_000
    for camera in config["cameras"]:
        with av.open(str(tmp_path / "recording/videos" / (camera["camera_id"] + ".mp4"))) as video:
            assert len(list(video.decode(video=0))) == provenance["frames"]
    with (tmp_path / "recording/sensors/robot.mcap").open("rb") as stream:
        rows = [
            (c.topic, m.log_time, json.loads(m.data))
            for _, c, m in make_reader(stream, validate_crcs=True).iter_messages()
        ]
    actions = [value["values"][0] for topic, _, value in rows if topic == "/action"]
    assert actions[:3] == pytest.approx(
        [0.02, 0.03, 0.04]
    )  # Absolute positions, never delta angles.
    assert all(value["units"] == ["unknown"] for topic, _, value in rows if topic == "/action")
    assert any(
        not value["valid"] for topic, _, value in rows if topic == "/openarm/capture_validity"
    )


def test_explicit_robot_mapping_can_select_nonstandard_topic_names():
    inventory = {
        "/feedback": {"kind": "joints", "joint_names": ["j"]},
        "/goal": {"kind": "joints", "joint_names": ["j"]},
        "/cam": {"kind": "rgb"},
    }
    config = resolve(
        {"state_topic": "/feedback", "action_topic": "/goal", "primary_camera": "/cam"}, inventory
    )
    assert config.state_topic == "/feedback" and config.action_topic == "/goal"


def test_frame_alignment_uses_memory_then_spills_and_keeps_first_duplicate(tmp_path):
    import numpy as np

    from hc_data_platform.continuous_recordings.mcap_native import AlignedCameraFrames

    pixels = np.full((32, 32), 37, dtype=np.uint16)
    path = tmp_path / "frames.sqlite"
    cache = AlignedCameraFrames(path, max_bytes=pixels.nbytes + 258)
    try:
        cache.add("/d", 10, 1, pixels)
        pixels[:] = 24
        cache.add("/d", 10, 2, pixels)
        assert not path.exists()
        cache.add("/d", 20, 3, pixels)
        pixels[:] = 18
        cache.add("/d", 20, 4, pixels)
        cache.finish_writes()
        assert path.is_file()
        for stamp, seq, expected in ((10, 1, 37), (20, 3, 24)):
            observed, values = cache.get("/d", stamp)
            assert observed == seq and np.all(values == expected)
            assert not values.flags.writeable
        assert cache.get("/d", 30) is None
    finally:
        cache.close()

@pytest.mark.parametrize("last_offset", [3_000_000_000, 3_033_333_332, 3_040_000_000])
def test_preserved_slice_contains_last_exposure_after_datetime_truncation(tmp_path, last_offset):
    from types import SimpleNamespace

    from hc_data_platform.continuous_recordings.package import preserved_frames

    count = 91
    offsets = [411 + i * last_offset // (count - 1) for i in range(count)]
    source = synthetic_mcap(tmp_path / "raw.mcap", rgb_only=True, offsets=offsets)
    cfg = {"primary_camera": "/color", "state_topic": "/joint_states", "action_topic": "/joint_cmd"}
    target = tmp_path / "recording"
    recording, evidence = prepare(source, target, cfg, preserve_source=True)
    duration_us = evidence["duration_ns"] // 1000
    start_us = evidence["source_origin_ns"] // 1000
    assert start_us * 1000 + duration_us * 1000 > 1_000_000_000 + offsets[-1]
    if last_offset == 3_000_000_000:
        assert evidence["duration_ns"] == round(count * 1e9 / 30)
    request = SimpleNamespace(
        recording_config=RecordingConfigurationV1.model_validate(recording),
        start_offset_ns=0,
        end_offset_ns=duration_us * 1000,
    )
    trace = {"source/frames.jsonl": target / "source/frames.jsonl"}
    rows = preserved_frames(request, trace)
    assert rows == [(index, off - offsets[0]) for index, off in enumerate(offsets)]
    camera = recording["cameras"][0]
    with av.open(str(target / "videos" / (camera["camera_id"] + ".mp4"))) as video:
        assert sum(1 for _ in video.decode(video=0)) == len(rows)

def test_replay_starts_at_first_complete_observation_and_does_not_borrow_future_actions(tmp_path):
    from mcap_ros2.writer import Writer as RosWriter

    from hc_data_platform.hc_lerobot.recording_time import LEROBOT_RECORD_REPLAY

    raw = tmp_path / "source.mcap"
    start = 1_700_000_000_000_000_000
    with raw.open("wb") as stream:
        writer = RosWriter(stream)
        schema = writer.register_msgdef("sensor_msgs/msg/JointState", "string[] name\nfloat64[] position")
        for dt, topic, value in [(0, "/observation/joint_states", 1), (5, "/action/joint_states", 2),
                                 (107, "/action/joint_states", 3), (242, "/observation/joint_states", 4)]:
            stamp = start + dt * 1_000_000
            writer.write_message(topic, schema, {"name": ["a"], "position": [value]},
                                 log_time=stamp, publish_time=stamp)
        writer.finish()
    cfg = dict(collection_mode="JOINT_ONLY", time_source="STATE_LOG_TIME", fps=10,
               state_topic="/observation/joint_states", action_topic="/action/joint_states")
    root = tmp_path / "ingest"
    _, evidence = prepare(raw, root, cfg, training_alignment=LEROBOT_RECORD_REPLAY)
    assert evidence["training_alignment"] == LEROBOT_RECORD_REPLAY
    assert evidence["frames"] == 3
    with (root / "sensors/robot.mcap").open("rb") as stream:
        rows = [(channel.topic, json.loads(msg.data)) for _, channel, msg in make_reader(stream).iter_messages()]
    assert [v for topic, v in rows if topic == "source.timestamp_ns"] == [
        start + ns * 10**6 for ns in (5, 105, 205)
    ]
    commands = [v for topic, v in rows if topic == "/action"]
    assert [v["values"] for v in commands] == [[2], [2], [3]]
    assert [v["arrival_time_ns"] for v in commands] == [start + x * 10**6 for x in (5, 5, 107)]
    assert all(v["available_time_ns"] <= v["alignment_reference_timestamp_ns"] for v in commands)


@pytest.mark.parametrize("has_depth", [True, False])
def test_replay_discovers_physical_depth_and_audits_camera_gaps(tmp_path, has_depth):
    import pyarrow.parquet as pq

    from hc_data_platform.continuous_recordings.mcap_native import depth_contract
    from hc_data_platform.hc_lerobot.recording_time import LEROBOT_RECORD_REPLAY

    profile = depth_contract("16UC1", 0.001)
    # The capture mapping only names RGB. The depth contract comes from the wire.
    source = synthetic_mcap(tmp_path / "source.mcap", rgb_only=not has_depth,
                            offsets=[0, 50_000_000, 100_000_000], missing=(1, 2),
                            camera_source_clocks=True, depth_profile=profile)
    cfg = dict(state_topic="/joint_states", action_topic="/joint_cmd", time_source="STATE_LOG_TIME",
               camera_quality_policy="source-age-strict/1", fps=20, cameras=[dict(topic="/color", camera_id="front", message_type=SCHEMA.name)])
    target = tmp_path / "prepared"
    recorded, evidence = prepare(source, target, cfg, preserve_source=True, training_alignment=LEROBOT_RECORD_REPLAY)
    assert len(recorded["cameras"]) == (2 if has_depth else 1)
    with (target / "sensors/robot.mcap").open("rb") as stream:
        validity = [json.loads(m.data) for _, _, m in make_reader(stream).iter_messages(topics=["/openarm/capture_validity"])]
    assert validity[1]["valid"] and "camera_failures" not in validity[1]
    assert not validity[2]["valid"]
    failures = validity[2]["camera_failures"]
    assert set(failures) == ({"/color", "/depth"} if has_depth else {"/color"})
    assert failures["/color"]["age_ns"] == 100_000_000
    assert failures["/color"]["limit_ns"] == 50_000_000
    assert failures["/color"]["source_timestamp_ns"] == 1_000_000_000
    assert evidence["training_timeline"] == "configured_fps_latest_arrival"
    assert evidence["output_features"]["observation.source_valid"]["shape"] == [2 + len(recorded["cameras"])]
    depth_frames = list((target / "hc/depth").glob("*/frames.parquet"))
    assert len(depth_frames) == int(has_depth)
    if has_depth:
        frames = pq.read_table(depth_frames[0]).to_pylist()
        assert [f["depth_scale_m_per_unit"] for f in frames] == [0.001] * 3
        assert [f["time_threshold_exceeded"] for f in frames] == [False, False, True]

def test_openarm_replay_keeps_physical_depth_and_exact_cold_selection(tmp_path):
    from types import SimpleNamespace

    import pyarrow.parquet as pq

    from hc_data_platform.continuous_recordings.mcap_native import depth_contract
    from hc_data_platform.data_formats.depth_evidence import file_hash
    from hc_data_platform.episode_store.selected_cache import (
        freeze_selection,
        materialize_selected,
        selected_reference,
    )
    from hc_data_platform.hc_lerobot.recording_time import LEROBOT_RECORD_REPLAY
    from tests.episode_store.hc_recorder_sample import ORIGIN, archive

    rgb = tmp_path / "rgb.mcap"
    archive(rgb, with_camera=True)
    raw = tmp_path / "source.mcap"
    info = depth_contract("16UC1", 0.001)
    # Use a depth topic whose name does not imply depth, with true uint16 pixels and explicit units.
    depth = io.BytesIO()
    Image.fromarray(np.full((24, 32), 321, np.uint16)).save(depth, "PNG")
    with rgb.open("rb") as original, raw.open("wb") as out:
        src = make_reader(original)
        writer = Writer(out)
        writer.start(profile="ros2")
        schemas, channels = {}, {}
        for meta in src.iter_metadata():
            writer.add_metadata(meta.name, meta.metadata)
        for schema, ch, msg in src.iter_messages():
            if schema.id not in schemas:
                schemas[schema.id] = writer.register_schema(schema.name, schema.encoding, schema.data)
            if ch.id not in channels:
                channels[ch.id] = writer.register_channel(ch.topic, ch.message_encoding, schemas[schema.id], ch.metadata)
            writer.add_message(channels[ch.id], msg.log_time, msg.data, msg.publish_time, msg.sequence)
        depth_schema = writer.register_schema(SCHEMA.name, SCHEMA.encoding, SCHEMA.data)
        depth_channel = writer.register_channel("/range", "cdr", depth_schema, {"hc.depth_source": json.dumps(info)})
        stamp = ORIGIN + 27_000_000
        writer.add_message(depth_channel, stamp, message(depth.getvalue(), "16UC1; png", stamp).data, stamp, 7)
        writer.finish()

    target = tmp_path / "recording"
    cfg = dict(state_topic="/observation/joint_states", action_topic="/action/joint_states",
               primary_camera="/camera/front/compressed", fps=100)
    recorded, evidence = prepare(raw, target, cfg, training_alignment=LEROBOT_RECORD_REPLAY)
    assert evidence["training_timeline"] == "x1-lerobot-record-replay/v2"
    assert evidence["frames"] == 3
    assert evidence["hc_reference"]["joint_names"] == ["joint1", "custom_switch", "left_grip", "right_grip"]
    assert len(recorded["cameras"]) == 2
    registered = tmp_path / "registered"
    _, preload = prepare(raw, registered, cfg, training_alignment=LEROBOT_RECORD_REPLAY,
                         source_inventory=inspect(raw, selected_topics=set()), source_sha256=file_hash(raw))
    assert evidence == preload
    assert (target / "source/frames.jsonl").read_bytes() == (registered / "source/frames.jsonl").read_bytes()
    assert (target / "source/selected.mcap").read_bytes() == (registered / "source/selected.mcap").read_bytes()
    frames = pq.read_table(next((target / "hc/depth").glob("*/frames.parquet"))).to_pylist()
    assert [row["source_timestamp_ns"] for row in frames] == [None, stamp, stamp]
    assert [row["source_seq"] for row in frames] == [None, 7, 7]
    evidence["source_object"] = dict(object_key="test/original.mcap", sha256=file_hash(raw), size=raw.stat().st_size)
    freeze_selection(evidence, "derived/test")
    file = selected_reference(evidence)
    destination = tmp_path / "cold.mcap"
    storage = SimpleNamespace(read_chunks=lambda _: iter([raw.read_bytes()]))
    materialize_selected(storage, file, evidence, destination, rebuild=True)
    assert destination.read_bytes() == (target / "source/selected.mcap").read_bytes()
    with destination.open("rb") as stream:
        assert "/hc/training_grid" not in {ch.topic for _, ch, _ in make_reader(stream).iter_messages()}

def test_replay_preserves_untrusted_camera_header_and_selects_last_arrival_tie(tmp_path):
    from hc_data_platform.hc_lerobot.recording_time import LEROBOT_RECORD_REPLAY

    source = tmp_path / "raw.mcap"
    origin = 7_000_000_000
    frame = io.BytesIO()
    Image.new("RGB", (32, 24), (10, 45, 50)).save(frame, "JPEG")
    with source.open("wb") as stream:
        writer = Writer(stream)
        writer.start(profile="ros2")
        schema = writer.register_schema(SCHEMA.name, SCHEMA.encoding, SCHEMA.data)
        rgb = writer.register_channel("/rgb", "cdr", schema)
        schema = writer.register_schema("sensor_msgs/JointState", "jsonschema", b"{}")
        joints = [writer.register_channel(topic, "json", schema) for topic in ("/state", "/cmd")]
        for i in range(4):
            for joint in joints:
                t = origin + i * 10_000_000
                writer.add_message(joint, t, json.dumps({"name": ["j"], "position": [i]}).encode(), t, i)
        # Offset 30ms was written first. An arrival tie at 10ms chooses the last recorded payload.
        samples = ((30_000_000, origin + 30_000_000), (0, origin),
                   (10_000_000, origin), (10_000_000, origin + 10_000_000 - 2_000_000_001),
                   (20_000_000, 0))
        for sequence, (offset, header) in enumerate(samples):
            t = origin + offset
            writer.add_message(rgb, t, message(frame.getvalue(), "jpeg", header).data, t, sequence)
        writer.finish()
    out = tmp_path / "out"
    cfg = dict(state_topic="/state", action_topic="/cmd", primary_camera="/rgb", fps=100,
               camera_quality_policy="source-age-strict/1")
    _, provenance = prepare(source, out, cfg, training_alignment=LEROBOT_RECORD_REPLAY)
    records = [json.loads(x) for x in (out/"source/frames.jsonl").read_text().splitlines()]
    rows = [next(iter(x["row"]["camera_timing"].values())) for x in records]
    assert [x["target_time_ns"] for x in rows] == [origin + i*10_000_000 for i in range(4)]
    assert all(x["cache_age_ns"] == 0 for x in rows)
    assert rows[1]["source_timestamp_ns"] == samples[3][1]
    assert rows[1]["age_ns"] == 2_000_000_001
    assert rows[1]["source_clock"] == "ros_header_clock_mismatch"
    assert rows[2]["source_timestamp_ns"] is None and rows[2]["source_clock"] == "unavailable"
    assert [x["valid"] for x in records] == [True, False, False, True]
    assert provenance["invalid_frames"] == 2

@pytest.mark.parametrize("physical", [False, True])
def test_replay_normalized_window_ignores_late_unselected_topic_and_preloaded_inventory(tmp_path, physical):
    from hc_data_platform.continuous_recordings.joint_normalization import JOINTS
    from hc_data_platform.data_formats.depth_evidence import file_hash
    from hc_data_platform.hc_lerobot.recording_time import (
        LEROBOT_RECORD_REPLAY,
        LEROBOT_RECORD_REPLAY_V1,
    )
    from tests.capture_schemes.test_mcap_v4 import config, fixture

    alignment = LEROBOT_RECORD_REPLAY if physical else LEROBOT_RECORD_REPLAY_V1
    original = fixture(tmp_path / "fixture.mcap", [(100, list(JOINTS)), (195, list(JOINTS if physical else JOINTS[:14]))])
    raw = tmp_path / "user.mcap"
    with original.open("rb") as src, raw.open("wb") as out:
        reader, writer = make_reader(src), Writer(out)
        writer.start(profile="ros2")
        schemas, channels = {}, {}
        for schema, ch, msg in reader.iter_messages():
            if schema.id not in schemas:
                schemas[schema.id] = writer.register_schema(schema.name, schema.encoding, schema.data)
            if ch.id not in channels:
                channels[ch.id] = writer.register_channel(ch.topic, ch.message_encoding, schemas[schema.id], ch.metadata)
            arrival = 10**12 + 10**10 if ch.topic == "/unselected/broken" else msg.log_time
            writer.add_message(channels[ch.id], arrival, msg.data, msg.publish_time, msg.sequence)
        camera_info = writer.register_channel("/head/camera_info", "json", writer.register_schema("std_msgs/msg/String","jsonschema",b"{}"))
        writer.add_message(camera_info,10**12+20*10**9,b'{"data":"camera_info"}',10**12,0)
        writer.add_metadata("unselected", {"last_log_time_ns": str(10**12+20*10**9)})
        writer.finish()
    cfg = config().model_copy(update={"fps": 100, "metadata_sources": {"head.camera_info": "/head/camera_info"} if physical else {}})
    outputs, evidence = [], []
    for name, options in (("direct", {}), ("registered", dict(
        source_inventory=inspect(raw, selected_topics=set()), source_sha256=file_hash(raw)))):
        dest = tmp_path / name
        _, actual = prepare(raw, dest, cfg, training_alignment=alignment, **options)
        evidence.append(actual)
        outputs.append({path.relative_to(dest).as_posix(): file_hash(path) for path in dest.rglob("*") if path.is_file()})
    assert evidence[0] == evidence[1] and outputs[0] == outputs[1]
    assert evidence[0]["selected_mcap"]["normalization"]["dropped_action_messages"] == int(not physical)
    assert evidence[0]["source_origin_ns"] == 10**12 + 105_000_000
    assert evidence[0]["last_relevant_arrival_ns"] == 10**12 + 200_000_000
    assert evidence[0]["frames"] == 10



@pytest.mark.parametrize("backend", ["motion", "v23"])
def test_replay_motion_registered_and_cold_paths_match(tmp_path, backend):
    from hc_data_platform.continuous_recordings.mcap_selection import select_mcap
    from hc_data_platform.continuous_recordings.motion_task_input import motion_task_input
    from hc_data_platform.data_formats.depth_evidence import file_hash
    from hc_data_platform.hc_lerobot.recording_time import LEROBOT_RECORD_REPLAY
    from tests.continuous_recordings.test_motion_task_input import specimen

    raw = tmp_path / "motion.mcap"
    cfg, snapshot, _ = specimen(raw, backend=backend)
    results = []
    for name, options in (("normal", {}), ("registered", dict(
        source_inventory=inspect(raw, selected_topics=set()), source_sha256=file_hash(raw)))):
        _, evidence = prepare(raw, tmp_path / name, cfg, capture_snapshot=snapshot,
                              training_alignment=LEROBOT_RECORD_REPLAY, **options)
        results.append(evidence)
    assert results[0] == results[1]
    assert results[0]["frames"] == 2
    assert results[0]["source_origin_ns"] == 3_003_700_000
    assert results[0]["last_relevant_arrival_ns"] == 3_053_700_000
    with motion_task_input(raw, cfg, snapshot, record_replay=True) as view:
        cold = tmp_path / "cold.mcap"
        select_mcap(view, cold, cfg, record_replay=True, preserve_depth_profiles=True)
        assert file_hash(cold) == results[0]["selected_mcap"]["sha256"]

@pytest.mark.parametrize("paired", [True, False])
def test_official_cache_and_strict_source_age_select_identical_camera_inputs(tmp_path, paired):
    import hashlib

    from hc_data_platform.hc_lerobot.recording_time import LEROBOT_RECORD_REPLAY

    start = 5_000_000_000
    raw = tmp_path / "paired.mcap"
    depth_id = "eye_depth" if paired else "other_depth"
    expected = {}
    with raw.open("wb") as output:
        writer = Writer(output)
        writer.start(profile="ros2")
        schema = writer.register_schema(SCHEMA.name, SCHEMA.encoding, SCHEMA.data)
        cams = {topic: writer.register_channel(topic, "cdr", schema) for topic in ("/color", "/depth")}
        schema = writer.register_schema("sensor_msgs/JointState", "jsonschema", b"{}")
        motors = [writer.register_channel(topic, "json", schema) for topic in ("/state","/cmd")]
        for topic in cams:
            depth = topic == "/depth"
            for seq, (received, header) in enumerate([(0, 0), (35 if depth else 20, 16), (60, 51)]):
                pixels = (np.full((24,32), 1500 + seq, dtype=np.uint16) if depth
                          else np.full((24,32,3), 30 + seq, dtype=np.uint8))
                expected[topic,seq] = hashlib.sha256(pixels).hexdigest()
                img = io.BytesIO()
                Image.fromarray(pixels).save(img, "PNG")
                data = message(img.getvalue(), "16UC1; png" if depth else "png", start+header*10**6).data
                stamp = start+received*10**6
                writer.add_message(cams[topic], stamp, data, stamp, seq)
        for ms in (0,565):
            for ch in motors:
                stamp=start+ms*10**6
                writer.add_message(ch,stamp,json.dumps(dict(name=["j"], position=[ms])).encode(),stamp,ms)
        writer.finish()
    cfg=dict(fps=200, state_topic="/state",action_topic="/cmd",primary_camera="/color", depth_scale_m_per_unit=0.001,
             cameras=[dict(camera_id="eye",topic="/color",message_type=SCHEMA.name),
                      dict(camera_id=depth_id,kind="depth",topic="/depth",message_type=SCHEMA.name)])
    traces=[]
    for policy in ("lerobot-cache/1","source-age-strict/1"):
        out=tmp_path/policy.split("/")[0]
        _, info=prepare(raw,out,{**cfg,"camera_quality_policy":policy},training_alignment=LEROBOT_RECORD_REPLAY)
        assert info["frames"] == 114
        assert info["camera_cache_models"]["/color"]["mode"] == ("realsense_frameset_replay" if paired else "independent_ros_topic")
        rows=[json.loads(line)["row"]["camera_timing"] for line in (out/"source/frames.jsonl").read_text().splitlines()]
        traces.append(rows)
        for row in rows:
            for topic,cam in (("/color","eye"),("/depth",depth_id)):
                assert row[cam]["source_pixel_sha256"] == expected[topic,row[cam]["source_sequence"]]
        assert rows[6]["eye"]["source_sequence"] == (0 if paired else 1)
        assert rows[6][depth_id]["source_sequence"] == 0
        assert rows[7]["eye"]["source_sequence"] == rows[7][depth_id]["source_sequence"] == 1
        assert rows[7]["eye"]["arrival_time_ns"] == start+20_000_000
        assert rows[7]["eye"]["cache_ready_time_ns"] == start+(35 if paired else 20)*10**6
        with (out/"sensors/robot.mcap").open("rb") as file:
            flags=[json.loads(m.data) for _,_,m in make_reader(file).iter_messages(topics=["/openarm/capture_validity"])]
        assert flags[21]["valid"] == (policy == "lerobot-cache/1")
        assert set(flags[21]["camera_source_diagnostics"]) == {"/color", "/depth"}
        assert flags[112]["valid"] == (policy == "lerobot-cache/1")  # exactly 500ms in cache
        assert not flags[113]["valid"] and "camera_cache_expired" in flags[113]["camera_failures"]["/color"]["reasons"]
    assert traces[0] == traces[1]


def test_replay_v1_and_v2_rounding_and_slice_boundaries_are_frozen():
    from hc_data_platform.hc_lerobot.recording_time import (
        LEROBOT_RECORD_REPLAY,
        LEROBOT_RECORD_REPLAY_V1,
        replay_grid,
    )

    assert list(replay_grid([0],66_666_666,30,LEROBOT_RECORD_REPLAY_V1)) == [0,33_333_333,66_666_666]
    assert list(replay_grid([0],66_666_666,30,LEROBOT_RECORD_REPLAY)) == [0,33_333_333]
    assert list(replay_grid([0],66_666_667,30,LEROBOT_RECORD_REPLAY)) == [0,33_333_333,66_666_667]


def test_replay_v3_aligns_on_source_timestamps_deterministically(tmp_path):
    import hashlib

    from hc_data_platform.hc_lerobot.recording_time import LEROBOT_RECORD_REPLAY_V3

    start = 1_700_000_000_000_000_000
    raw = tmp_path / "source.mcap"
    expected_rgb = {}
    with raw.open("wb") as output:
        writer = Writer(output)
        writer.start(profile="ros2")
        schema = writer.register_schema(SCHEMA.name, SCHEMA.encoding, SCHEMA.data)
        cams = {topic: writer.register_channel(topic, "cdr", schema) for topic in ("/color", "/depth")}
        jschema = writer.register_schema("sensor_msgs/JointState", "jsonschema", b"{}")
        state_ch = writer.register_channel("/state", "json", jschema)
        action_ch = writer.register_channel("/cmd", "json", jschema)

        # 100 Hz state with header == arrival (no lag)
        for i in range(45):
            ts = start + i * 10_000_000
            writer.add_message(state_ch, ts, json.dumps(dict(name=["j"], position=[float(i)], header={"stamp": {"sec": ts // 10**9, "nanosec": ts % 10**9}})).encode(), ts, i)

        # 30 Hz action with slight jitter
        for k in range(14):
            ts = start + round(k * 10**9 / 30) + 5_000_000
            writer.add_message(action_ch, ts, json.dumps(dict(name=["j"], position=[float(k)], header={"stamp": {"sec": ts // 10**9, "nanosec": ts % 10**9}})).encode(), ts, k)

        # 30 Hz paired RGB+Depth with 28 ms transport lag (arrival = header + 28 ms)
        for k in range(14):
            hdr = start + round(k * 10**9 / 30)
            arr_rgb = hdr + 28_000_000
            arr_dep = hdr + 30_000_000
            rgb_px = np.full((24, 32, 3), 20 + k, dtype=np.uint8)
            dep_px = np.full((24, 32), 1000 + k, dtype=np.uint16)
            expected_rgb[k] = hashlib.sha256(rgb_px).hexdigest()
            for topic, arr, px, fmt in (("/color", arr_rgb, rgb_px, "png"), ("/depth", arr_dep, dep_px, "16UC1; png")):
                buf = io.BytesIO()
                Image.fromarray(px).save(buf, "PNG")
                msg = message(buf.getvalue(), fmt, hdr).data
                writer.add_message(cams[topic], arr, msg, arr, k)
        writer.finish()

    cfg = dict(
        fps=30,
        state_topic="/state",
        action_topic="/cmd",
        primary_camera="/color",
        depth_scale_m_per_unit=0.001,
        cameras=[
            dict(camera_id="eye", topic="/color", message_type=SCHEMA.name),
            dict(camera_id="eye_depth", kind="depth", topic="/depth", message_type=SCHEMA.name),
        ],
    )
    out1, out2 = tmp_path / "run1", tmp_path / "run2"
    _, prov1 = prepare(raw, out1, cfg, training_alignment=LEROBOT_RECORD_REPLAY_V3)
    _, prov2 = prepare(raw, out2, cfg, training_alignment=LEROBOT_RECORD_REPLAY_V3)

    assert prov1["training_alignment"] == LEROBOT_RECORD_REPLAY_V3
    assert prov1["training_timeline"] == "configured_fps_source_nearest"
    assert prov1["camera_quality_policy"] == "source-time-nearest/1"
    assert prov1["invalid_frames"] == 0
    assert (out1 / "sensors/robot.mcap").read_bytes() == (out2 / "sensors/robot.mcap").read_bytes()

    rows = [json.loads(line)["row"] for line in (out1 / "source/frames.jsonl").read_text().splitlines()]
    assert [r["camera_timing"]["eye"]["source_sequence"] for r in rows] == list(range(1, len(rows) + 1))
    for r in rows:
        assert r["camera_timing"]["eye"]["source_pixel_sha256"] == expected_rgb[r["camera_timing"]["eye"]["source_sequence"]]
        assert abs(r["camera_timing"]["eye"]["age_ns"]) <= 5_000_000

    with (out1 / "sensors/robot.mcap").open("rb") as f:
        pairs = {}
        for _, ch, m in make_reader(f).iter_messages(topics=["/observation/state", "/action"]):
            pairs.setdefault(m.sequence, {})[ch.topic] = json.loads(m.data)["source_timestamp_ns"]
    for seq, stamps in pairs.items():
        assert abs(stamps["/observation/state"] - rows[seq]["camera_timing"]["eye"]["source_timestamp_ns"]) <= 5_000_000
        assert abs(stamps["/observation/state"] - stamps["/action"]) <= 10_000_000

    with pytest.raises(ValueError, match="physical replay v2"):
        prepare(raw, tmp_path / "cli_err", cfg, training_alignment=LEROBOT_RECORD_REPLAY_V3, native_cli_receipt=tmp_path)


def test_x1_replay_v3_prepare_and_rebuild(tmp_path):
    from types import SimpleNamespace

    from hc_data_platform.continuous_recordings.mcap_native import depth_contract
    from hc_data_platform.data_formats.depth_evidence import file_hash
    from hc_data_platform.episode_store.selected_cache import (
        freeze_selection,
        materialize_selected,
        selected_reference,
    )
    from hc_data_platform.hc_lerobot.recording_time import LEROBOT_RECORD_REPLAY_V3
    from tests.episode_store.hc_recorder_sample import ORIGIN, archive

    rgb = tmp_path / "rgb.mcap"
    archive(rgb, with_camera=True)
    raw = tmp_path / "source.mcap"
    info = depth_contract("16UC1", 0.001)
    depth = io.BytesIO()
    Image.fromarray(np.full((24, 32), 321, np.uint16)).save(depth, "PNG")
    with rgb.open("rb") as original, raw.open("wb") as out:
        src = make_reader(original)
        writer = Writer(out)
        writer.start(profile="ros2")
        schemas, channels = {}, {}
        for meta in src.iter_metadata():
            writer.add_metadata(meta.name, meta.metadata)
        for schema, ch, msg in src.iter_messages():
            if schema.id not in schemas:
                schemas[schema.id] = writer.register_schema(schema.name, schema.encoding, schema.data)
            if ch.id not in channels:
                channels[ch.id] = writer.register_channel(ch.topic, ch.message_encoding, schemas[schema.id], ch.metadata)
            writer.add_message(channels[ch.id], msg.log_time, msg.data, msg.publish_time, msg.sequence)
        depth_schema = writer.register_schema(SCHEMA.name, SCHEMA.encoding, SCHEMA.data)
        depth_channel = writer.register_channel("/range", "cdr", depth_schema, {"hc.depth_source": json.dumps(info)})
        stamp = ORIGIN + 27_000_000
        writer.add_message(depth_channel, stamp, message(depth.getvalue(), "16UC1; png", stamp).data, stamp, 7)
        writer.finish()

    target = tmp_path / "recording"
    cfg = dict(state_topic="/observation/joint_states", action_topic="/action/joint_states",
               primary_camera="/camera/front/compressed", fps=100)
    recorded, evidence = prepare(raw, target, cfg, training_alignment=LEROBOT_RECORD_REPLAY_V3)
    assert evidence["training_alignment"] == LEROBOT_RECORD_REPLAY_V3
    assert evidence["training_timeline"] == "x1-lerobot-record-replay/v3"
    assert evidence["frames"] >= 1
    assert len(recorded["cameras"]) == 2
    evidence["source_object"] = dict(object_key="test/original.mcap", sha256=file_hash(raw), size=raw.stat().st_size)
    freeze_selection(evidence, "derived/test")
    file = selected_reference(evidence)
    destination = tmp_path / "cold.mcap"
    storage = SimpleNamespace(read_chunks=lambda _: iter([raw.read_bytes()]))
    materialize_selected(storage, file, evidence, destination, rebuild=True)
    assert destination.read_bytes() == (target / "source/selected.mcap").read_bytes()


def test_replay_timing_values_handles_missing_source_without_crash():
    from hc_data_platform.continuous_recordings.mcap_native import replay_timing_values

    values = replay_timing_values(
        1_000_000_000,
        500_000_000,
        {"observation.state": 995_000_000, "action": None},
        {},
        {},
        {},
        source_aligned=True,
    )
    assert values["observation.source_available"]["values"] == [1.0, 0.0]
    assert values["observation.source_valid"]["values"] == [1.0, 0.0]
    assert values["observation.source_time"]["values"] == [0.495, -1.0]
    assert values["observation.source_age"]["values"] == [0.005, -1.0]


def test_x1_replay_v3_handles_action_gap_exceeding_joint_max_age(tmp_path):
    from hc_data_platform.hc_lerobot.recording_time import LEROBOT_RECORD_REPLAY_V3

    raw = tmp_path / "gap.mcap"
    img_buf = io.BytesIO()
    Image.new("RGB", (32, 24), (80, 110, 160)).save(img_buf, "JPEG")
    origin = 1_700_000_000_000_000_000
    with raw.open("wb") as out:
        writer = Writer(out)
        writer.start(profile="ros2")
        img_s = writer.register_schema(SCHEMA.name, SCHEMA.encoding, SCHEMA.data)
        js_s = writer.register_schema("sensor_msgs/JointState", "jsonschema", b"{}")
        c_state = writer.register_channel("/observation/joint_states", "json", js_s)
        c_act = writer.register_channel("/action/joint_states", "json", js_s)
        c_cam = writer.register_channel("/camera/front/compressed", "cdr", img_s)

        for i in range(20):
            t = origin + i * 33_333_333
            stamp = {"sec": t // 1_000_000_000, "nanosec": t % 1_000_000_000}
            writer.add_message(c_cam, t, message(img_buf.getvalue(), "jpeg", t).data, t, i)
            writer.add_message(
                c_state,
                t,
                json.dumps({"header": {"stamp": stamp}, "name": ["j1"], "position": [0.1 * i]}).encode(),
                t,
                i,
            )
            # Create a >200ms gap in /action/joint_states in the middle
            if i in (0, 1, 18, 19):
                writer.add_message(
                    c_act,
                    t,
                    json.dumps({"header": {"stamp": stamp}, "name": ["j1"], "position": [0.2 * i]}).encode(),
                    t,
                    i,
                )
        writer.finish()

    target = tmp_path / "recording"
    cfg = dict(
        state_topic="/observation/joint_states",
        action_topic="/action/joint_states",
        state_joint_names=["j1"],
        state_joint_units=["rad"],
        action_joint_names=["j1"],
        action_joint_units=["rad"],
        primary_camera="/camera/front/compressed",
        cameras=[
            {
                "camera_id": "head",
                "topic": "/camera/front/compressed",
                "message_type": "sensor_msgs/msg/CompressedImage",
                "kind": "rgb",
                "required": True,
            }
        ],
    )
    _, evidence = prepare(raw, target, cfg, preserve_source=True, training_alignment=LEROBOT_RECORD_REPLAY_V3)
    assert evidence["training_alignment"] == LEROBOT_RECORD_REPLAY_V3
    assert evidence["invalid_frames"] > 0



def test_depth_evidence_ignores_constant_ros2_zero_sequence(tmp_path):
    """ROS 2 MCAP messages typically have sequence=0; distinct frames must not be counted as repeated."""
    from hc_data_platform.continuous_recordings.mcap_native import depth_contract
    from hc_data_platform.hc_lerobot.recording_time import LEROBOT_RECORD_REPLAY_V3

    raw = tmp_path / "ros2_seq_zero.mcap"
    origin = 1_700_000_000_000_000_000
    depth_info = depth_contract("16UC1", 0.001)
    with raw.open("wb") as out:
        writer = Writer(out)
        writer.start(profile="ros2")
        img_s = writer.register_schema(SCHEMA.name, SCHEMA.encoding, SCHEMA.data)
        js_s = writer.register_schema("sensor_msgs/JointState", "jsonschema", b"{}")
        c_state = writer.register_channel("/observation/joint_states", "json", js_s)
        c_act = writer.register_channel("/action/joint_states", "json", js_s)
        c_rgb = writer.register_channel("/camera/head/color/compressed", "cdr", img_s)
        c_depth = writer.register_channel("/camera/head/depth/compressed", "cdr", img_s, {"hc.depth_source": json.dumps(depth_info)})

        for i, dt_ms in enumerate((0, 20, 90, 125)):
            t = origin + dt_ms * 1_000_000
            stamp = {"sec": t // 1_000_000_000, "nanosec": t % 1_000_000_000}
            rgb_buf = io.BytesIO()
            Image.new("RGB", (32, 24), (10 + i * 20, 40, 80)).save(rgb_buf, "JPEG")
            writer.add_message(c_rgb, t, message(rgb_buf.getvalue(), "jpeg", t).data, t, 0)
            # No depth message at 20ms -> causal replay holds 0ms depth (1 repeated); 90ms and 125ms are distinct (seq=0).
            if i != 1:
                depth_buf = io.BytesIO()
                Image.fromarray(np.full((24, 32), 500 + i * 100, dtype=np.uint16), mode="I;16").save(depth_buf, "PNG")
                writer.add_message(c_depth, t, message(depth_buf.getvalue(), "16UC1; png", t).data, t, 0)
            writer.add_message(
                c_state,
                t,
                json.dumps({"header": {"stamp": stamp}, "name": ["j1"], "position": [0.1 * i]}).encode(),
                t,
                0,
            )
            writer.add_message(
                c_act,
                t,
                json.dumps({"header": {"stamp": stamp}, "name": ["j1"], "position": [0.2 * i]}).encode(),
                t,
                0,
            )
        writer.finish()

    target = tmp_path / "recording"
    cfg = dict(
        state_topic="/observation/joint_states",
        action_topic="/action/joint_states",
        state_joint_names=["j1"],
        state_joint_units=["rad"],
        action_joint_names=["j1"],
        action_joint_units=["rad"],
        primary_camera="/camera/head/color/compressed",
        depth_scale_m_per_unit=0.001,
        cameras=[
            {
                "camera_id": "head",
                "topic": "/camera/head/color/compressed",
                "message_type": "sensor_msgs/msg/CompressedImage",
                "kind": "rgb",
                "required": True,
            },
            {
                "camera_id": "head_depth",
                "topic": "/camera/head/depth/compressed",
                "message_type": "sensor_msgs/msg/CompressedImage",
                "kind": "depth",
                "required": False,
            },
        ],
    )
    _, evidence = prepare(raw, target, cfg, preserve_source=True, training_alignment=LEROBOT_RECORD_REPLAY_V3)
    import pyarrow.parquet as pq

    from hc_data_platform.episode_store.validation import validate_depth

    ev_dir = next((target / "hc/depth").glob("*"))
    report = json.loads((ev_dir / "report.json").read_bytes())
    # 30Hz replay grid (0, 33, 67, 100ms): 0ms is unique, 33ms & 67ms hold 0ms (2 repeated), 100ms uses 90ms (unique; seq=0 not miscounted)
    assert report["frames"] == 4
    assert report["totals"]["repeated_frames"] == 2
    ev_rows = pq.read_table(ev_dir / "frames.parquet").to_pylist()
    assert [r["source_seq"] for r in ev_rows] == [0, 0, 1, 1]

    prof = json.loads((ev_dir / "profile.json").read_bytes())
    dep_vid = target / "videos/head_depth.mp4"
    dep_feat = {"dtype": "video", "shape": [24, 32, 1], "info": prof["feature_info"]}
    ep_rows = [{"hc.timestamp_ns": int(r["target_timestamp_ns"])} for r in ev_rows]
    validated = validate_depth(
        target,
        f"hc/depth/{ev_dir.name}",
        dep_vid,
        dep_feat,
        4,
        30,
        target_rows=iter(ep_rows),
        feature_key="observation.images.head_depth",
    )
    assert validated["repeated_frames"] == 2

    # Transitional pre-fix upload compatibility: source_seq=0 for all frames with distinct timestamps and repeated=False
    orig_tbl = pq.read_table(ev_dir / "frames.parquet")
    rows_z = orig_tbl.to_pylist()
    for rz in rows_z:
        rz["source_seq"] = 0
    pq.write_table(orig_tbl.schema.empty_table().from_pylist(rows_z, schema=orig_tbl.schema), ev_dir / "frames.parquet")
    validated_transitional = validate_depth(
        target,
        f"hc/depth/{ev_dir.name}",
        dep_vid,
        dep_feat,
        4,
        30,
        target_rows=iter(ep_rows),
        feature_key="observation.images.head_depth",
    )
    assert validated_transitional["repeated_frames"] == 2


def test_x1_ordinary_session_bypasses_when_semantic_output_configured(tmp_path):
    from hc_data_platform.continuous_recordings.mcap_contracts import McapProcessingConfig
    from hc_data_platform.continuous_recordings.x1_replay import ordinary_session
    from tests.episode_store.hc_recorder_sample import archive

    raw = tmp_path / "raw_x1.mcap"
    archive(raw, with_camera=True)

    base = McapProcessingConfig(
        state_topic="/observation/joint_states",
        action_topic="/action/joint_states",
        primary_camera="/camera/front/compressed",
        fps=100,
    )
    meta = ordinary_session(raw, base)
    assert meta is not None

    semantic_cfg = base.model_copy(
        update={
            "semantic_output": {
                "algorithm": "capture-structure/v2",
                "time_source": "RGB_LOG_TIME",
                "frequency_policy": "PRESERVE",
                "validity_max_age_ms": 50.0,
                "features": {
                    "observation.state": {
                        "dtype": "float64",
                        "shape": [1],
                        "names": ["j0"],
                        "units": ["rad"],
                        "role": "state",
                    },
                },
            }
        }
    )
    assert ordinary_session(raw, semantic_cfg) is None
