import io
import json

from mcap.reader import make_reader
from mcap.writer import Writer
import numpy as np
from PIL import Image
import pyarrow.parquet as pq
import pytest

from hc_data_platform.continuous_recordings.native_cli_timing import NativeCliTiming, TOPICS
from hc_data_platform.data_formats.depth_evidence import file_hash


def receipt(directory):
    raw = directory / "raw.mcap"
    deliveries = []
    # The second action's log time is 106, but its delivery to the device occurs
    # only at 120, between the state and action reads of this row.
    arrivals = (("state",100,105), ("rgb",101,106), ("depth",102,107), ("action",103,108), ("action",106,120))
    with raw.open("wb") as out:
        writer = Writer(out)
        writer.start()
        from tests.workflow.test_mcap_camera import SCHEMA, message

        joint = writer.register_schema("sensor_msgs/JointState", "jsonschema", b"{}")
        image = writer.register_schema(SCHEMA.name, SCHEMA.encoding, SCHEMA.data)
        channels = {k: writer.register_channel(t, "cdr", image) if k in ("rgb", "depth")
                    else writer.register_channel(t, "json", joint) for k, t in TOPICS.items()}
        indexes = dict.fromkeys(channels, 0)
        for kind, arrival, delivery in arrivals:
            sequence = indexes[kind]
            if kind in ("rgb", "depth"):
                packed = io.BytesIO()
                pixels = np.zeros((24, 32, 3), np.uint8) if kind == "rgb" else np.full((24, 32), 1000, np.uint16)
                Image.fromarray(pixels).save(packed, "JPEG" if kind == "rgb" else "PNG")
                payload = message(packed.getvalue(), "jpeg" if kind == "rgb" else "16UC1; png", 99, frame_id="eye").data
            else:
                payload = json.dumps({"name": ["x", "y"], "position": [sequence + 1.0, sequence + 2.0]}).encode()
            writer.add_message(channels[kind], arrival, payload, arrival, sequence)
            deliveries.append(dict(kind=kind, topic=TOPICS[kind], topic_index=sequence,
                                   arrival_ns=arrival, sequence=sequence, mapped_ns=delivery))
            indexes[kind] += 1
        writer.finish()
    (directory / "deliveries.jsonl").write_text("".join(json.dumps(x) + "\n" for x in deliveries))
    run = dict(raw_sha256=file_hash(raw), schema="native-mcap-cli/v1", fps=30, frameset="paired", axes=["x","y"],
               upstream="b07adcc5e3ce42c26a248236dbb3571f84c28c43", input_error=None, rows=1, delivery_count=5)
    (directory / "run.json").write_text(json.dumps(run))
    row = dict(frame_index=0, read_ns=dict(state=111, rgb=112, depth=113, action=121))
    (directory / "rows.jsonl").write_text(json.dumps(row))
    return raw


def test_device_read_cutoffs_use_deliveries_without_selected_messages(tmp_path):
    raw = receipt(tmp_path)
    timing = NativeCliTiming.load(tmp_path, raw, 30)
    row = timing.rows[0]
    assert row.cutoff(TOPICS["state"]) == row.cutoff(TOPICS["rgb"]) == 103
    assert row.cutoff(TOPICS["action"]) == 106
    assert timing.delivered_ns(106) == 120


@pytest.mark.parametrize(("file", "old", "new", "error"), [
    ("run.json", '"fps": 30', '"fps": 60', "different MCAP, fps"),
    ("deliveries.jsonl", '"topic_index": 1', '"topic_index": 2', "ordered raw MCAP"),
    ("rows.jsonl", '"depth": 113', '"depth": 105', "read order"),
    ("rows.jsonl", '"action": 121', '"action": 120', "tie requires"),
])
def test_reject_mismatched_or_ambiguous_evidence(tmp_path, file, old, new, error):
    raw = receipt(tmp_path)
    path = tmp_path / file
    path.write_text(path.read_text().replace(old, new))
    with pytest.raises(ValueError, match=error):
        NativeCliTiming.load(tmp_path, raw, 30)

def test_prepare_retains_native_vectors_and_separate_clocks(tmp_path):
    from hc_data_platform.continuous_recordings.capture_quality import alignment_offsets
    from hc_data_platform.continuous_recordings.mcap_native import prepare
    from hc_data_platform.episode_store.writer import capture_value
    from hc_data_platform.hc_lerobot.recording_time import LEROBOT_RECORD_REPLAY

    raw = receipt(tmp_path)
    destination = tmp_path / "prepared"
    cameras = [
        dict(topic=TOPICS[kind], camera_id=camera_id, kind=kind, message_type="sensor_msgs/msg/CompressedImage")
        for kind, camera_id in (("rgb", "head"), ("depth", "head_depth"))
    ]
    cfg = dict(state_topic=TOPICS["state"], action_topic=TOPICS["action"], cameras=cameras,
               primary_camera=TOPICS["rgb"], depth_scale_m_per_unit=0.001, joint_names=["x", "y"])
    _, evidence = prepare(raw, destination, cfg, training_alignment=LEROBOT_RECORD_REPLAY, native_cli_receipt=tmp_path)
    assert evidence["frames"] == 1 and evidence["duration_ns"] == 33_333_333
    sensors = destination / "sensors/robot.mcap"
    with sensors.open("rb") as stream:
        rows = {ch.topic: json.loads(msg.data) for _, ch, msg in make_reader(stream).iter_messages()}
    for topic, expected in (("/action", [2.0, 3.0]), ("/observation/state", [1.0, 2.0])):
        value, encoding = capture_value(rows[topic], True)
        assert encoding["encoding"] == "vector" and value == expected
    assert alignment_offsets([sensors], 0, evidence["duration_ns"])["/action"] == [
        rows["/action"]["source_timestamp_ns"] - 106
    ]
    assert rows["/action"]["alignment_reference_timestamp_ns"] == 106
    assert rows["/action"]["available_time_ns"] == 120
    assert rows["source.timestamp_ns"] == 111
    depth_row = pq.read_table(destination / "hc/depth/head/frames.parquet").to_pylist()[0]
    assert depth_row["target_timestamp_ns"] == 113
