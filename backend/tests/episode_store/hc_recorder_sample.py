"""Actual ordinary X1 recorder protocol with independently distinguishable source clocks."""

import json
from io import BytesIO

import av
import numpy as np
import pyarrow.parquet as pq
from mcap_ros2.writer import Writer
from PIL import Image

from hc_data_platform.hc_lerobot.reference import X1_BODY_JOINTS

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


CAMERA = "/camera/front/compressed"
FEATURE = "observation.images.camera_front"
STATE = "/observation/joint_states"
PUBLISHED = "/internal/recording/published_action"
HANDS = ["custom_switch", "left_grip", "right_grip"]


# Source dates and arrival dates are deliberately different. The two arrivals
# at 16 ms have acquisition stamps before 15 ms. A replay at 15 ms can see neither.
TICK_MS = (5, 15, 25, 35, 45, 55)
BODY_INDEX = (0, 0, 2, 3, 4, 5)
BODY_SOURCE_MS = (0, 0, 21, 31, 41, 51)
CAMERA_SOURCE_MS = (3, 3, 23, 32, 32, 53)
CAMERA_ARRIVAL_MS = (5, 5, 25, 34, 34, 55)
RGB_INDEX = (0, 0, 2, 3, 3, 5)
REPLAY = "lerobot-record-replay/1"


def epoch(ms):
    return ORIGIN + ms * 1_000_000


def source(root):
    raw = root / "live-x1.mcap"
    body = list(X1_BODY_JOINTS)
    body_units = ["rad"] * 16 + ["m"]
    names, units = body + HANDS, body_units + ["1"] * len(HANDS)
    with raw.open("wb") as handle:
        writer = Writer(handle)
        info = profile()
        info["profile_id"] = "x1"
        info["joints"] = [dict(public_name=n, model_name=n, scale=1, offset=0) for n in body]
        recording = info["recording"]
        recording["body"] = dict(joint_names=body, model_names=body, units=body_units)
        recording["cameras"] = [{"feature": FEATURE, "topic": CAMERA}]
        writer._writer.add_metadata(
            "hc_teleop.session", {"profile_id": "x1", "robot_api_info": json.dumps(info)}
        )
        joint_schema = writer.register_msgdef("sensor_msgs/msg/JointState", SCHEMA)
        image_schema = writer.register_msgdef(
            "sensor_msgs/msg/CompressedImage",
            SCHEMA.replace(
                "string[] name\nfloat64[] position\nfloat64[] velocity\nfloat64[] effort",
                "string format\nuint8[] data",
            ),
        )

        def emit(topic, schema, t, lag, payload):
            receipt = ORIGIN + t * 1_000_000
            clock = receipt - lag * 1_000_000
            header = {
                "frame_id": "camera" if topic == CAMERA else "base_link",
                "stamp": {"sec": clock // 10**9, "nanosec": clock % 10**9},
            }
            writer.write_message(topic, schema, {"header": header, **payload}, receipt, receipt)

        def joints(topic, t, lag, axes, values):
            emit(topic, joint_schema, t, lag, {"name": axes, "position": values})

        for i, t in enumerate([0, 16, 22, 32, 42, 52, 60]):
            delay = 5 if t == 16 else int(t > 0)
            joints(STATE, t, delay, body, [i + j / 100 for j in range(len(body))])
            joints(PUBLISHED, t, delay, body, [10 + i + j / 100 for j in range(len(body))])
            joints("/action/joint_states", t, delay, body, [999.0] * len(body))
        for i, t in enumerate([5, 16, 25, 34, 46, 55]):
            buf = BytesIO()
            Image.new("RGB", (32, 24), (12 + i * 30, 30, 210 - i * 30)).save(buf, "PNG")
            emit(
                CAMERA,
                image_schema,
                t,
                4 if t == 16 else 2,
                {"format": "png", "data": buf.getvalue()},
            )
        axes = [
            n + "." + k
            for n in ["right_grip", "custom_switch", "left_grip"]
            for k in ("action", "state")
        ]
        for t in (5, 25):
            joints(GRIPS, t, 1, axes, [1.0, 0.0, 1.0, 0.0, 0.0, 1.0])
        joints(
            GRIPS,
            49,
            1,
            ["left_grip.action", "left_grip.action", "right_grip.action"],
            [1.0, 0.0, 0.0],
        )
        writer.finish()

    features = {
        key: dict(dtype="float32", shape=[len(names)], names=names, units=units, role=role)
        for key, role in (("observation.state", "state"), ("action", "action"))
    }
    for key, mask in (("observation.state", "observation.state_valid"), ("action", "action.valid")):
        features[key].update(required_axes=body, validity_feature=mask)
        features[mask] = dict(dtype="bool", shape=[len(names)], names=names, role="validity")
    features[FEATURE] = dict(
        dtype="video", shape=[24, 32, 3], names=["height", "width", "channels"], role="rgb"
    )
    output = dict(algorithm="capture-structure/v2", time_source="RGB_LOG_TIME", features=features)
    config = dict(
        state_topic=STATE,
        action_topic=PUBLISHED,
        joint_names=names,
        joint_units=units,
        state_required_axes=body,
        action_required_axes=body,
        fps=100,
        time_source="RGB_LOG_TIME",
        primary_camera=CAMERA,
        cameras=[
            dict(
                camera_id="camera_front",
                topic=CAMERA,
                message_type="sensor_msgs/msg/CompressedImage",
                kind="rgb",
                required=True,
            )
        ],
        semantic_output=output,
        maximum_time_error_ms=50,
    )
    return raw.read_bytes(), config, output


def expected_values(i, role):
    body = [BODY_INDEX[i] + j / 100 + (10 if role == "action" else 0) for j in range(17)]
    hands = [1, 0, 1] if role == "action" else [0, 1, 0]
    if i == 5:
        hands = [np.nan, np.nan, 0 if role == "action" else np.nan]
    return np.array(body + hands, dtype=np.float32)


def assert_preserved_control(root, config):
    from hc_data_platform.continuous_recordings.mcap_native import prepare

    prepare(root / "live-x1.mcap", root / "old-preserve", config, preserve_source=True)
    trace = (root / "old-preserve/source/frames.jsonl").read_text().splitlines()
    observed = [json.loads(line)["row"]["target_time_ns"] for line in trace]
    assert observed == [epoch(t) for t in (5, 16, 25, 34, 46, 55)]
    assert observed != [epoch(t) for t in TICK_MS]


def assert_trace(steps):
    assert len(steps) == len(TICK_MS)
    for i, step in enumerate(steps):
        row = step["row"]
        camera = row["camera_timing"]["camera_front"]
        assert row["target_time_ns"] == epoch(TICK_MS[i])
        assert camera["arrival_time_ns"] == epoch(CAMERA_ARRIVAL_MS[i])
        assert camera["source_timestamp_ns"] == epoch(CAMERA_SOURCE_MS[i])
        assert camera["cache_age_ns"] == (TICK_MS[i] - CAMERA_ARRIVAL_MS[i]) * 1_000_000
        assert camera["age_ns"] == (TICK_MS[i] - CAMERA_SOURCE_MS[i]) * 1_000_000
        assert camera["limit_ns"] == 50_000_000 and camera["cache_limit_ns"] == 500_000_000


def assert_roundtrip(archive, *, annotated):
    info = json.loads(archive.read("meta/info.json"))
    axes = list(X1_BODY_JOINTS) + HANDS
    assert info["fps"] == 100
    for key in ("action", "observation.state"):
        assert info["features"][key]["names"] == axes
        assert info["features"][key]["units"] == ["rad"] * 16 + ["m", "1", "1", "1"]
        assert info["features"][key]["hc.hand_semantics"] == {
            "tool_hand": "binary_grasp",
            "left_hand": "binary_grasp",
            "right_hand": "binary_grasp",
        }
    filename = next(
        n for n in archive.namelist() if n.startswith("data/") and n.endswith(".parquet")
    )
    rows = pq.read_table(BytesIO(archive.read(filename))).to_pylist()
    count = 2 if annotated else 6
    assert len(rows) == count
    for i, row in enumerate(rows):
        assert row["frame_index"] == i
        assert np.isclose(row["timestamp"], i / 100)
        assert row["observation.timestamp_ns"] == epoch(TICK_MS[i])
        assert row["observation.camera_time_ns"] == epoch(CAMERA_SOURCE_MS[i])
        for key, valid, clock in (
            ("action", "action.valid", "action.source_time_ns"),
            ("observation.state", "observation.state_valid", "observation.state_time_ns"),
        ):
            expected = expected_values(i, key)
            # np.testing leaves Arrow nulls as None, distinguishing them from NaN.
            np.testing.assert_array_equal(row[key], expected, err_msg=key)
            assert row[valid] == np.isfinite(expected).tolist()
            assert row[clock][:17] == [epoch(BODY_SOURCE_MS[i])] * 17

    filename = next(n for n in archive.namelist() if n.startswith("videos/") and n.endswith(".mp4"))
    with av.open(BytesIO(archive.read(filename))) as video:
        frames = [f.to_ndarray(format="rgb24") for f in video.decode(video=0)]
    assert len(frames) == count
    for i, frame in enumerate(frames):
        index = RGB_INDEX[i]
        color = [12 + index * 30, 30, 210 - index * 30]
        np.testing.assert_allclose(frame.mean(axis=(0, 1)), color, rtol=0, atol=5)


def assert_selected_messages(messages, *, annotated):
    from hc_data_platform.continuous_recordings.mcap_native import decoded
    from hc_data_platform.verification.ports import McapRos2DecoderProbe

    ticks = [epoch(t) for t in TICK_MS[: 2 if annotated else 6]]
    decoder = McapRos2DecoderProbe()
    axes = list(X1_BODY_JOINTS) + HANDS
    for topic, feature in ((STATE, "observation.state"), (PUBLISHED, "action"), (CAMERA, FEATURE)):
        selected = [(s, ch, m) for s, ch, m in messages if ch.topic == topic]
        assert [m.log_time for _, _, m in selected] == ticks, (topic, ticks)
        for i, (schema, ch, msg) in enumerate(selected):
            value = decoded(schema, ch, msg, decoder)
            if topic == CAMERA:
                hdr = value.header.stamp
                assert hdr.sec * 10**9 + hdr.nanosec == epoch(CAMERA_SOURCE_MS[i])
                with Image.open(BytesIO(bytes(value.data))) as frame:
                    rgb = RGB_INDEX[i]
                    assert frame.getpixel((0, 0)) == (12 + rgb * 30, 30, 210 - rgb * 30)
            else:
                truth = dict(zip(axes, expected_values(i, feature), strict=True))
                observed = dict(zip(value.name, value.position, strict=True))
                assert set(observed) == {axis for axis, v in truth.items() if np.isfinite(v)}
                for axis, position in observed.items():
                    assert np.isclose(position, truth[axis], rtol=1e-6)
