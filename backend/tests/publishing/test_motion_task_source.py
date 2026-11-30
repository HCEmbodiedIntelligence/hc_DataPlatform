"""Project the original MCAP behind a frozen task into a real LeRobot dataset."""
import json

import pyarrow.parquet as pq
import pytest
from mcap_ros2.writer import Writer

from hc_data_platform.hc_lerobot.capture_plan import digest
from hc_data_platform.hc_lerobot.dataset import prepared, write_dataset
from hc_data_platform.hc_lerobot.motion_capture_projection import (
    COMMAND, GRIPS, MOTION_CAPTURE_KEY, MOTION_CAPTURE_VERSION, REQUEST, STATE,
)
from .test_hc_logical_grip_projection import SCHEMA

BASE = 3_000_000_000
NAMES = ["left_joint", "hand", "r"]
STATE_NAMES = ["hand", "l", "right_joint"]


def frozen(fmt, record_id, output):
    adapter = {"source_format": fmt}
    if fmt == "MCAP":
        adapter["configuration"] = {"state_topic": STATE, "action_topic": REQUEST, "time_source": "STATE_LOG_TIME"}
    else:
        adapter["feature_sources"] = {}
    data = dict(schema_version="capture-recording-snapshot/v1", robot_id="robot", recording_id=record_id,
                organization_id="org", project_id="project", region_code="region", collection_task_id="task",
                dataset_id="dataset", source="TASK_PLAN", prepared_at="2026-11-30T00:00:00+00:00",
                plan_revision=1, plan_sha256=digest("plan"), scheme={"scheme_id": "scheme", "version": 1,
                "content_sha256": digest("scheme")}, mapping_version=1, mapping_sha256=digest("mapping"),
                source_format=fmt, effective_adapter=adapter, output=output, output_contract_sha256=digest(output))
    return {**data, "snapshot_sha256": digest(data)}


def archive(path, *, paired, omit=None, backend="motion"):
    output = {"frequency_policy": "PRESERVE", "features": {
        key: {"role": role, "dtype": "float32", "names": names, "shape": [len(names)], "required": True}
        for key, role, names in [("observation.state", "state", STATE_NAMES), ("action", "action", NAMES)]}}
    primary = frozen("MCAP", "run", output)
    secondary = frozen("LEROBOT_V3", "run-lerobot", output)
    info = {"schema": "hc-robot-api/v1", "profile_id": "robot", "revision": "abc123",
            "groups": {"left_hand": {"joint_names": ["hand"]}},
            "joints": [dict(public_name="l", model_name="left_joint", unit="rad", scale=2., offset=1.),
                       dict(public_name="r", model_name="right_joint", unit="rad", scale=1., offset=0.),
                       dict(public_name="hand", model_name=None, unit="1")],
            "endpoints": {"joint_states": STATE, "commanded_joint_states": COMMAND, "grip_targets": GRIPS},
            "recording": {"state": {"name_domain": "public_name"}, "hands": ["left_hand"], "body": {
                "joint_names": ["l","r"], "model_names": ["left_joint", "right_joint"]}}}
    metadata = {MOTION_CAPTURE_KEY: MOTION_CAPTURE_VERSION, "recording_id": "run", "robot_api_schema": info["schema"],
                "robot_api_revision": info["revision"], "robot_api_info": json.dumps(info), "profile_id": "robot",
                "capture_snapshot": json.dumps(primary)}
    if backend == "v23":
        info["recording"]["state"]["name_domain"] = "model_name"
        info["endpoints"]["joint_states"] = "/status/motion/joint_states"
        metadata.pop("robot_api_schema")
        metadata.pop("robot_api_revision")
        metadata.update(hc_capture_driver_backend="v23", hc_capture_driver_revision=info["revision"],
                        robot_api_info=json.dumps(info))
    if paired:
        metadata["capture_snapshots"] = json.dumps({"MCAP": primary, "LEROBOT_V3": secondary})
    with path.open("wb") as stream:
        w = Writer(stream)
        w._writer.add_metadata("hc_teleop.session", metadata)
        schema = w.register_msgdef("sensor_msgs/msg/JointState", SCHEMA)
        for offset in [0, 10, 20, 30, 40]:
            def send(topic, ms, names, values):
                stamp = BASE + ms * 1_000_000
                message = {"header": {"stamp": {"sec": 3, "nanosec": stamp - BASE}, "frame_id": ""},
                           "name": names, "position": values}
                w.write_message(topic, schema, message, stamp + 720_000, stamp)
            send(REQUEST, offset, ["l", "r"], [80., 90.])
            if omit == "right" and offset > 0:
                send(COMMAND, offset, ["l"], [2.])
            else:
                send(COMMAND, offset, ["l", "r"], [2., 4.])
            if omit != "grip":
                send(GRIPS, offset + 2, ["hand.action", "hand.state"], [1., 0.])
            if backend == "v23":
                send(STATE, offset + 3, ["left_joint", "right_joint"], [11., 6.])
            else:
                send(STATE, offset + 3, ["l", "r"], [5., 6.])
        w.finish()
    return secondary


@pytest.mark.parametrize("paired", [False, True])
@pytest.mark.parametrize("backend", ["motion", "v23"])
def test_marked_task_exports_only_published_axis_values(tmp_path, paired, backend):
    source = tmp_path / "source.mcap"
    snapshot = archive(source, paired=paired, backend=backend)
    manifest = prepared(source, tmp_path, 30, "collect", "robot")
    assert manifest["source_topics"]["action"] == COMMAND
    assert manifest["sync_audit"]["frequency_policy"] == "PRESERVE"
    assert manifest["sync_audit"]["source_clocks"]["action"] == "header"
    rows = manifest["episodes"][0]
    assert len(rows) == 5
    assert rows[0]["action.source_time_ns"] == [BASE, BASE + 2_000_000, BASE]
    root = tmp_path / "dataset"
    info = write_dataset(root, [(manifest, None)])
    assert info["fps"] == 100
    assert info["features"]["action"]["names"] == NAMES
    assert info["features"]["observation.state"]["names"] == STATE_NAMES
    raw = pq.read_table(next((root / "data").rglob("*.parquet")))
    assert raw["action.source_time_ns"].to_pylist()[0] == [BASE, BASE + 2_000_000, BASE]
    assert raw["observation.state_time_ns"].to_pylist()[0] == [BASE + 2_000_000, BASE + 3_000_000, BASE + 3_000_000]
    assert raw["action"].to_pylist() == [[5., 1., 4.]] * 5
    assert raw["observation.state"].to_pylist() == [[0., 5., 6.]] * 5
    if paired:
        assert json.loads((root / "capture-context.json").read_text())["capture_snapshot"] == snapshot


@pytest.mark.parametrize(("omit", "missing"), [("right", "action.r"), ("grip", "state.hand")])
def test_marked_task_rejects_missing_required_source(tmp_path, omit, missing):
    source = tmp_path / "invalid.mcap"
    archive(source, paired=True, omit=omit)
    with pytest.raises(ValueError, match=missing):
        prepared(source, tmp_path, 30, "collect", "robot")
