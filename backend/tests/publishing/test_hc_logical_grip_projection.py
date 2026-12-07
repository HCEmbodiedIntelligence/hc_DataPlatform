import json
from types import SimpleNamespace

import pytest
from mcap_ros2.writer import Writer

from hc_data_platform.hc_lerobot.recording_grips import RecordingGrips
from hc_data_platform.hc_lerobot.reference import prepare_mcap

GRIPS = "/status/motion/grip_targets"
ORIGIN = 3_000_000_000
SCHEMA = """std_msgs/Header header
string[] name
float64[] position
float64[] velocity
float64[] effort
================================================================================
MSG: std_msgs/Header
builtin_interfaces/Time stamp
string frame_id
================================================================================
MSG: builtin_interfaces/Time
int32 sec
uint32 nanosec
"""


def profile():
    return {
        "joints": [dict(public_name="joint_1", model_name="joint1", scale=1, offset=0)],
        "groups": {
            name: {"command_semantics": "binary_grasp", "joint_names": [axis]}
            for name, axis in [
                ("left_hand", "left_grip"),
                ("right_hand", "right_grip"),
                ("tool_hand", "custom_switch"),
            ]
        },
        "endpoints": {"grip_targets": GRIPS},
        "recording": {
            "schema": "hc-servoj-recording/v1",
            "hands": ["tool_hand", "left_hand", "right_hand"],
            "body": {"model_names": ["joint1"], "joint_names": ["joint_1"], "units": ["rad"]},
        },
    }


def archive(path, *, missing=None, with_camera=False, resume=False, camera_offset_ns=25_000_000):
    with path.open("wb") as f:
        w = Writer(f)
        info = profile()
        camera_topic = "/camera/front/compressed"
        if with_camera:
            info["recording"]["cameras"] = [
                {"feature": "observation.images.camera_front", "topic": camera_topic}
            ]
        w._writer.add_metadata(
            "hc_teleop.session", {"profile_id": "robot", "robot_api_info": json.dumps(info)}
        )
        schema = w.register_msgdef("sensor_msgs/msg/JointState", SCHEMA)

        def emit(topic, offset, names, values):
            if missing == topic:
                return
            if missing in names:
                pairs = [(n, v) for n, v in zip(names, values, strict=True) if n != missing]
                names = [n for n, _ in pairs]
                values = [v for _, v in pairs]
            stamp = ORIGIN + offset
            msg = {
                "name": names,
                "position": values,
                "header": {
                    "stamp": {"sec": stamp // 10**9, "nanosec": stamp % 10**9},
                    "frame_id": "",
                },
            }
            w.write_message(topic, schema, msg, stamp, stamp)

        for t in [0, 50_000_000]:
            emit("/observation/joint_states", t, ["joint1"], [0.1])
            emit("/action/joint_states", t, ["joint1"], [0.2])
        emit(
            GRIPS,
            10_000_000,
            [
                "left_grip.action",
                "left_grip.state",
                "custom_switch.action",
                "custom_switch.state",
                "right_grip.state",
                "right_grip.action",
            ],
            [0.0, 1.0, 1.0, 0.0, 0.0, 1.0],
        )
        emit(
            GRIPS,
            49_000_000,
            ["left_grip.action", "left_grip.action", "right_grip.action"],
            [1.0, 0.0, 0.0],
        )
        if resume:
            for role in ("/action/joint_states", "/observation/joint_states"):
                emit(role, 100_000_000, ["joint1"], [0.3])
            emit(GRIPS, 100_000_000, ["left_grip.state", "left_grip.action"], [0.0, 1.0])
        if with_camera and missing != camera_topic:
            from io import BytesIO

            from PIL import Image

            buf = BytesIO()
            Image.new("RGB", (4, 4), (15, 35, 55)).save(buf, format="PNG")
            text = SCHEMA.replace(
                "string[] name\nfloat64[] position\nfloat64[] velocity\nfloat64[] effort",
                "string format\nuint8[] data",
            )
            image_schema = w.register_msgdef("sensor_msgs/msg/CompressedImage", text)
            stamp = ORIGIN + camera_offset_ns
            msg = {
                "header": {"stamp": {"sec": stamp // 10**9, "nanosec": stamp % 10**9}, "frame_id": "camera"},
                "format": "png",
                "data": buf.getvalue(),
            }
            w.write_message(camera_topic, image_schema, msg, stamp, stamp)
        w.finish()


@pytest.mark.parametrize(
    ("hands", "names"),
    [
        (None, ["custom_switch", "left_grip", "right_grip"]),
        ("both", ["left_grip", "right_grip"]),
        ("left", ["left_grip"]),
        ("tool_hand", ["custom_switch"]),
        ("none", []),
    ],
)
def test_new_contract_selects_recorded_binary_groups(tmp_path, hands, names):
    source = tmp_path / "recording.mcap"
    archive(source)
    m = json.loads(
        prepare_mcap(source, tmp_path, 100, "demo", "robot", record_hands=hands).read_text()
    )
    assert m["joint_names"] == m["action_joint_names"] == ["joint1", *names]
    if not names:
        assert "grip_contract_version" not in m
        return
    assert m["grip_contract_version"] == 1 and m["nullable_logical_grips"] == names
    assert m["binary_hand_sources"] == {
        k: dict.fromkeys(names, GRIPS) for k in ("observation.state", "action")
    }
    rows = m["episodes"][0]
    assert len(rows) == 5
    assert m["sync_audit"]["startup_skipped_frames"] == 1
    assert all(rows[0]["state_valid"]) and all(rows[0]["action_valid"])
    if "left_grip" in names:
        axis = names.index("left_grip") + 1
        assert rows[3]["values"]["action"][axis] == 0.0 and rows[3]["action_valid"][axis]
        assert rows[3]["values"]["observation.state"][axis] == 1.0 and rows[3]["state_valid"][axis]
        assert rows[4]["values"]["action"][axis] is None and not rows[4]["action_valid"][axis]
        t = ORIGIN + 10_000_000
        assert rows[4]["action.source_time_ns"][axis] == t
        for role in ("action", "observation.state"):
            assert rows[3]["observation.source_timestamp_ns"][m["source_keys"].index(role)] == t


def test_frozen_selector_keeps_prelogical_layout(tmp_path):
    source = tmp_path / "recording.mcap"
    archive(source)
    m = json.loads(
        prepare_mcap(source, tmp_path, 100, "demo", "robot", logical_grip_targets=False).read_text()
    )
    assert m["joint_names"] == m["action_joint_names"] == ["joint1"]
    assert "grip_contract_version" not in m and "binary_hand_sources" not in m
    with pytest.raises(ValueError, match="not configured"):
        prepare_mcap(source, tmp_path, 100, "demo", "robot", record_hands="absent_hand")


def test_delayed_logical_tick_never_refreshes_expired_field_with_receipt_time():
    grips = RecordingGrips(["left"], profile(), "robot", logical_topic=GRIPS)
    msg = SimpleNamespace(name=["left_grip.action", "left_grip.state"], position=[0.0, 0.5])
    for track in grips.by_topic[GRIPS]:
        track.observe(msg, ORIGIN + 3_000_000_000, ORIGIN)
        track.observe(msg, ORIGIN + 4_000_000_000, None)
    grips.finish(None)
    for age, valid in [(30_000_000, True), (30_000_001, False), (3_000_000_000, False)]:
        r = {
            "values": {"action": [], "observation.state": []},
            "action_valid": [],
            "state_valid": [],
            "action.source_time_ns": [],
            "observation.state_time_ns": [],
        }
        grips.append(r, ORIGIN + age, 30_000_000)
        assert r["values"]["action"] == [0.0 if valid else None] and r["action_valid"] == [valid]
        assert r["action.source_time_ns"] == [ORIGIN]
        assert r["values"]["observation.state"] == [None] and r["observation.state_time_ns"] == [-1]


@pytest.mark.parametrize(
    ("source", "field"),
    [
        ("right_grip.state", "right_grip.state"),
        (GRIPS, "left_grip.action"),
        ("/observation/joint_states", "observation.state: joint1"),
        ("/action/joint_states", "action: joint1"),
        ("/camera/front/compressed", "/camera/front/compressed"),
    ],
)
def test_entirely_missing_startup_input_is_named(tmp_path, source, field):
    path = tmp_path / "recording.mcap"
    archive(path, missing=source, with_camera=True)
    with pytest.raises(ValueError, match=field):
        prepare_mcap(path, tmp_path, 100, "demo", "robot")


def test_first_real_camera_and_all_fields_start_the_grid(tmp_path):
    source = tmp_path / "recording.mcap"
    archive(source, with_camera=True)
    m = json.loads(prepare_mcap(source, tmp_path, 100, "demo", "robot").read_text())
    audit = m["sync_audit"]
    assert (
        audit["candidate_frames"],
        audit["retained_frames"],
        audit["startup_skipped_frames"],
    ) == (6, 3, 3)
    assert audit["first_retained_grid_ns"] == ORIGIN + 30_000_000
    (rows,) = m["episodes"]
    assert all(all(r["observation.camera_time_ns"]) for r in rows)
    assert rows[0]["observation.camera_time_ns"] == [ORIGIN + 25_000_000]
    assert all(rows[0]["state_valid"]) and all(rows[0]["action_valid"])
    assert rows[-1]["values"]["action"][2] is None
    assert not list(tmp_path.rglob("missing.png"))


def test_later_gap_and_stale_real_camera_keep_original_grid(tmp_path):
    path = tmp_path / "with-gap.mcap"
    archive(path, with_camera=True, resume=True)
    m = json.loads(
        prepare_mcap(path, tmp_path, 100, "demo", "robot", record_hands="left").read_text()
    )
    (rows,) = m["episodes"]
    assert [r["observation.timestamp_ns"][0] for r in rows] == list(
        range(ORIGIN + 30_000_000, ORIGIN + 100_000_001, 10_000_000)
    )
    assert rows[-2]["values"]["action"][-1] is None and not rows[-2]["action_valid"][-1]
    assert rows[-1]["values"]["action"][-1] == 1.0 and rows[-1]["action_valid"][-1]
    assert rows[-1]["observation.camera_time_ns"] == [ORIGIN + 25_000_000]
    assert (
        rows[-1]["values"]["observation.images.camera_front"]
        == rows[0]["values"]["observation.images.camera_front"]
    )


@pytest.mark.parametrize(
    ("age_ns", "options", "valid"),
    [
        (50_000_000, {}, True),
        (50_000_001, {}, False),
        (50_000_001, {"camera_max_age_ns": 250_000_000}, True),
    ],
)
def test_camera_freshness_at_last_tick(tmp_path, age_ns, options, valid):
    path = tmp_path / "camera.mcap"
    camera_offset = 50_000_000 - age_ns
    archive(path, with_camera=True, camera_offset_ns=camera_offset)
    manifest = json.loads(prepare_mcap(path, tmp_path, 100, "demo", "robot", **options).read_text())
    last = manifest["episodes"][0][-1]
    camera = "observation.images.camera_front"
    index = manifest["source_keys"].index(camera)
    assert last["observation.timestamp_ns"] == [ORIGIN + 50_000_000]
    assert last["observation.camera_time_ns"] == [ORIGIN + camera_offset]
    assert last["observation.camera_valid"] == [valid]
    assert bool(last["source_valid"][index]) is valid
    assert manifest["sync_audit"]["invalid_by_stream"].get(camera, 0) == int(not valid)
