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


def synthetic_mcap(path, missing=(), joint_only=False, rgb_only=False, *, offsets=None):
    image = io.BytesIO()
    Image.new("RGB", (32, 24), (80, 110, 160)).save(image, "JPEG")
    depth = io.BytesIO()
    Image.fromarray(np.full((24, 32), 1000, dtype=np.uint16)).save(depth, "PNG")
    with path.open("wb") as stream:
        writer = Writer(stream, enable_crcs=True, enable_data_crcs=True)
        writer.start(profile="ros2")
        image_schema = writer.register_schema(SCHEMA.name, SCHEMA.encoding, SCHEMA.data)
        channels = {
            k: writer.register_channel(k, "cdr", image_schema) for k in ("/color", "/depth")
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
                ("/color", message(image.getvalue(), "jpeg", i).data),
                ("/depth", message(depth.getvalue(), "16UC1; png", i).data),
            ):
                if i not in missing and not joint_only and not (rgb_only and topic == "/depth"):
                    writer.add_message(channels[topic], stamp, body, stamp, i)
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
