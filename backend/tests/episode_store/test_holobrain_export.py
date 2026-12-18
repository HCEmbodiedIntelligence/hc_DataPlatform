"""Actual IPC/DuckDB readback, legacy-name merge and annotation-value equivalence."""

import io
import json

import numpy as np
import pyarrow as pa
import pytest
from mcap.writer import Writer
from PIL import Image

from hc_data_platform.capture_schemes.hc_tj import configuration
from hc_data_platform.continuous_recordings.joint_normalization import (
    HAND_BIN_FIELD,
    HAND_SOURCE_FIELD,
    HANDS,
    JOINTS,
)
from hc_data_platform.continuous_recordings.mcap_selection import ALIASES, select_mcap
from hc_data_platform.episode_store.holobrain.validation import validate
from hc_data_platform.episode_store.holobrain_export import write_dataset


def source(tmp_path, *, old=False, missing_actions=(), timestamps=None, cdr=False, rgb_arrival_offsets=None):
    cfg, _ = configuration(clock_evidence="synthetic shared ROS time")
    raw = tmp_path / "raw.mcap"
    rgb, depth = io.BytesIO(), io.BytesIO()
    Image.new("RGB", (640, 400), (50, 100, 150)).save(rgb, "JPEG")
    Image.fromarray(np.full((400, 640), 321, dtype=np.uint16)).save(depth, "PNG")
    camera_info = {
        "height": 400,
        "width": 640,
        "distortion_model": "plumb_bob",
        "d": [0.0] * 5,
        "k": [400.0, 0.0, 320.0, 0.0, 401.0, 200.0, 0.0, 0.0, 1.0],
        "r": [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0],
        "p": [400.0, 0.0, 320.0, 0.0, 0.0, 401.0, 200.0, 0.0, 0.0, 0.0, 1.0, 0.0],
        "binning_x": 0,
        "binning_y": 0,
        "roi": {"x_offset": 0, "y_offset": 0, "height": 0, "width": 0, "do_rectify": False},
    }
    extrinsics = {
        "child_frame_id": "camera_head",
        "transform": {
            "translation": {"x": 0.1, "y": 0.2, "z": 0.3},
            "rotation": {"x": 0.0, "y": 0.0, "z": 0.0, "w": 1.0},
        },
    }
    with raw.open("wb") as stream:
        w = Writer(stream)
        w.start(profile="ros2")
        channel_ids, encoders = {}, {}
        if cdr:
            from mcap_ros2._dynamic import serialize_dynamic

            from hc_data_platform.episode_store.committed_mcap import _ROS_DEFINITIONS
        for topic in (cfg.state_topic, cfg.action_topic, *HANDS, *(c.topic for c in cfg.cameras), *cfg.metadata_sources.values()):
            kind = (
                "sensor_msgs/msg/JointState"
                if topic in {cfg.state_topic, cfg.action_topic, *HANDS}
                else "sensor_msgs/msg/CompressedImage"
                if topic.endswith("compressed")
                else "sensor_msgs/msg/CameraInfo"
                if topic.endswith("camera_info")
                else "geometry_msgs/msg/TransformStamped"
            )
            alias = ALIASES[topic][0] if old else topic
            if cdr:
                definition = _ROS_DEFINITIONS[kind]
                schema = w.register_schema(kind, "ros2msg", definition.encode())
                channel_ids[topic] = w.register_channel(alias, "cdr", schema)
                encoders[topic] = serialize_dynamic(kind, definition)[kind]
            else:
                channel_ids[topic] = w.register_channel(alias, "json", w.register_schema(kind, "jsonschema", b"{}"))
        if timestamps is None:
            timestamps = [10**12 + i * 33_000_000 for i in range(5)]
        for i, stamp in enumerate(timestamps):
            header = {"stamp": {"sec": stamp // 10**9, "nanosec": stamp % 10**9}, "frame_id": "eye"}
            for topic, channel in channel_ids.items():
                if topic == cfg.action_topic and i in missing_actions:
                    continue
                if topic in {cfg.state_topic, cfg.action_topic}:
                    names = list(reversed(JOINTS)) if old or topic == cfg.state_topic else list(JOINTS[:14])
                    value = {"header": header, "name": names,
                             "position": [JOINTS.index(n) + i / 10 for n in names], "velocity": [], "effort": []}
                elif topic in HANDS:
                    value = {
                        "header": header,
                        "name": [HAND_SOURCE_FIELD, HAND_BIN_FIELD, "discarded_finger"],
                        "position": [float(i % 2), float(i % 2), 123.0],
                        "velocity": [],
                        "effort": [],
                    }
                elif topic.endswith("compressed"):
                    value = {"header": header, "format": "16UC1; png" if "depth" in topic else "jpeg",
                             "data": list(depth.getvalue() if "depth" in topic else rgb.getvalue())}
                elif topic.endswith("camera_info"):
                    value = {"header": header, **camera_info}
                else:
                    value = {
                        "header": {"stamp": header["stamp"], "frame_id": "base_link"},
                        **extrinsics,
                    }
                payload = encoders[topic](value) if cdr else json.dumps(value).encode()
                arrival = stamp
                if rgb_arrival_offsets and "color/compressed" in topic:
                    arrival += rgb_arrival_offsets.get(i, 0)
                w.add_message(channel, arrival, payload, stamp, i)
        w.finish()
    selected = tmp_path / "selected.mcap"
    evidence = select_mcap(raw, selected, cfg)
    return {"path": selected, "audit_path": selected.with_suffix(".audit.json"),
            "provenance": {"config": cfg.model_dump(mode="json"), "selected_mcap": evidence},
            "task": "合成旧样本" if old else "合成新样本"}


def rows(path):
    state = json.loads((path / "state.json").read_text())
    return [row for entry in state["_data_files"] for row in pa.ipc.open_stream(str(path / entry["filename"])).read_all().to_pylist()]


def test_arrow_schema_merge_and_annotation_common_values(tmp_path):
    import duckdb
    a, b = tmp_path / "old", tmp_path / "new"
    a.mkdir(); b.mkdir()
    old, new = source(a, old=True), source(b)
    write_dataset(tmp_path / "full", [old, new])
    original = rows(tmp_path / "full")
    assert len(original) == 10
    assert [r["episode_index"] for r in original] == [0] * 5 + [1] * 5
    for row in (original[0], original[5]):
        for key in ("joints", "actions"):
            assert row[key]["position"]["data"] == [*range(7), 0, *range(7, 14), 0]
    new["frames"] = {10**12 + i * 33_000_000: {"task": label, "segment": segment, "parent_frame_index": i}
                     for i, label, segment in ((1, "抓取", 0), (2, "抓取", 0), (4, "放下", 1))}
    write_dataset(tmp_path / "annotated", [new])
    annotated = rows(tmp_path / "annotated")
    assert [r["index"] for r in annotated] == [0, 1, 2]
    assert [r["episode_index"] for r in annotated] == [0, 0, 1]
    for row, index in zip(annotated, (6, 7, 9), strict=True):
        for key in ("joints", "actions", "head", "head_depth", "timestamp_min", "timestamp_max"):
            assert row[key] == original[index][key]
    db = duckdb.connect(str(tmp_path / "annotated/meta_db.duckdb"), read_only=True)
    assert db.execute('SELECT name FROM task ORDER BY "index"').fetchall() == [("抓取",), ("放下",)]
    assert db.execute('SELECT success FROM episode').fetchall() == [(None,), (None,)]
    db.close()
    assert not list((tmp_path / "annotated").rglob("*.mcap"))
    assert validate(tmp_path / "annotated")["frames"] == 3


def test_corrupt_target_tensor_is_rejected(tmp_path):
    raw = tmp_path / "raw"
    raw.mkdir()
    write_dataset(tmp_path / "out", [source(raw)])
    arrow = tmp_path / "out/data-00000-of-00001.arrow"
    table = pa.ipc.open_stream(str(arrow)).read_all()
    values = table.to_pylist()
    values[0]["actions"]["position"]["shape"] = [1, 19]
    with arrow.open("wb") as stream, pa.ipc.new_stream(stream, table.schema) as writer:
        writer.write_table(pa.Table.from_pylist(values, schema=table.schema))
    with pytest.raises(ValueError, match="TENSOR"):
        validate(tmp_path / "out")
