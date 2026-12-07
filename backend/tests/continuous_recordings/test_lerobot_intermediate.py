import json

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from mcap.writer import Writer

from hc_data_platform.continuous_recordings.lerobot_intermediate import (
    _write_data,
    materialize_lerobot_intermediate,
)
from hc_data_platform.data_formats.feature_names import native_feature_topic
from hc_data_platform.data_formats.lerobot_layout import DATA_PATH


def joint_input(root, names=("wrist",)):
    sensors = root / "sensors"
    sources = root / "source"
    sensors.mkdir()
    sources.mkdir()
    extra = "recorded.action.position"
    topics = ["/observation/state", "/action", native_feature_topic(extra)]
    axes = dict(dtype="float64", shape=[len(names)], names=list(names), units=["rad"] * len(names))
    prov = dict(
        frames=2,
        source_origin_ns=1_800_000_000_000_000_000,
        config={"fps": 30},
        output_features={
            "observation.state": axes,
            "action": axes,
            extra: dict(dtype="float64", shape=[1], names=["head"]),
        },
    )
    config = {"cameras": [], "sensors": [{"topic": t} for t in topics]}
    values = [
        [1.1234567890123 + j for j in range(len(names))],
        [0.0 - j for j in range(len(names))],
    ]
    with (sensors / "robot.mcap").open("wb") as f, (sources / "frames.jsonl").open("w") as frames:
        w = Writer(f)
        w.start()
        schema = w.register_schema("hc-recording-value/1", "jsonschema", b"{}")
        ids = [w.register_channel(t, "json", schema) for t in topics]
        for i, x in enumerate(values):
            t = round(i * 1e9 / 30)
            for channel, payload in zip(
                ids,
                (
                    {"values": x, "validity": [True] * len(names)},
                    {"values": x, "validity": [True] * len(names)},
                    [None if i == 0 else 0.0],
                ),
                strict=True,
            ):
                w.add_message(channel, t, json.dumps(payload).encode(), t, sequence=i)
            print(json.dumps(dict(source_frame=i, offset_ns=t, valid=True, row={})), file=frames)
        w.finish()
    return config, prov, [v[0] for v in values] if len(names) == 1 else values


def test_single_axis_joint_only_keeps_source_precision_and_valid_zero(tmp_path):
    config, provenance, values = joint_input(tmp_path)
    descriptor = materialize_lerobot_intermediate(
        tmp_path, config, provenance, task="Close hand", robot_type="hc"
    )
    assert descriptor["root"] == "lerobot" and "joint_features" not in descriptor
    root = tmp_path / "lerobot"
    info = json.loads((root / "meta/info.json").read_text())
    assert info["features"]["action"]["names"] == ["wrist"]
    assert info["video_path"] is None
    data = pq.read_table(root / DATA_PATH)
    assert data["action"].type.equals(pa.float64())
    assert data["action"].to_pylist() == values
    assert data["hc.timestamp_ns"].to_pylist() == [
        provenance["source_origin_ns"],
        provenance["source_origin_ns"] + 33_333_333,
    ]
    assert (
        np.isnan(data["recorded.action.position"][0].as_py())
        and data["recorded.action.position"][1].as_py() == 0
    )
    assert data["hc.axis_validity.recorded.action.position"].to_pylist() == ["[false]", "[true]"]
    provenance["lerobot_intermediate"] = {**descriptor, "bucket": "integration"}
    assert (
        materialize_lerobot_intermediate(
            tmp_path, config, provenance, task="Close hand", robot_type="hc"
        )
        == descriptor
    )


@pytest.mark.parametrize("alignment", ["lerobot-record-replay/2", "lerobot-record-replay/3"])
@pytest.mark.parametrize("names", [("wrist",), ("elbow_right", "elbow_left")])
def test_openarm_native_positions_and_lossless_evidence(tmp_path, names, alignment):
    config, provenance, values = joint_input(tmp_path, names)
    rgb, depth = (
        "/observation/cameras/head/" + name + "/compressed" for name in ("color", "depth")
    )
    provenance.update(
        training_alignment=alignment,
        training_joint_values="recorded_positions_by_name/v1",
    )
    provenance["config"].update(
        state_topic="/observation/joint_states",
        action_topic="/action/joint_states",
        primary_camera=rgb,
        cameras=[dict(topic=rgb), dict(topic=depth)],
    )
    provenance["output_features"].update(
        {
            "observation.images.head": dict(dtype="video", shape=[1, 1, 3]),
            "observation.images.head_depth": dict(dtype="video", shape=[1, 1, 1]),
        }
    )
    stage = tmp_path / "columns"
    stage.mkdir()
    features, _ = _write_data(tmp_path, stage, config, provenance, lambda: None)
    real = pq.read_table(stage / DATA_PATH)
    original = pq.read_table(stage / "hc/source_joint_values.parquet")
    for axis in ("action", "observation.state"):
        assert features[axis] == dict(
            dtype="float32", shape=[len(names)], names=[f"{k}.pos" for k in names]
        )
        assert real[axis].type.equals(
            pa.float32() if len(names) == 1 else pa.list_(pa.float32(), len(names))
        )
        assert real[axis].to_pylist() == np.asarray(values, dtype=np.float32).tolist()
        assert (
            original[axis].type.equals(
                pa.float64() if len(names) == 1 else pa.list_(pa.float64(), len(names))
            )
            and original[axis].to_pylist() == values
        )
