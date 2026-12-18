"""Full-position normalization boundaries, using real CDR serialization."""

import hashlib
import json

import pytest
from mcap.reader import make_reader
from mcap.writer import Writer
from mcap_ros2._dynamic import serialize_dynamic

from hc_data_platform.capture_schemes.hc_tj import configuration
from hc_data_platform.continuous_recordings.joint_normalization import JOINTS
from hc_data_platform.continuous_recordings.mcap_native import decoded
from hc_data_platform.continuous_recordings.mcap_selection import select_mcap
from hc_data_platform.verification.ports import McapRos2DecoderProbe

from .test_mcap_v3 import JOINT


def config():
    cfg, _ = configuration(holobrain=False, clock_evidence="synthetic shared ROS clock")
    output = dict(cfg.semantic_output)
    output["features"] = {k: v for k, v in output["features"].items() if k in {"action", "observation.state"}}
    output["time_source"] = "STATE_LOG_TIME"
    return cfg.model_copy(update={"collection_mode": "JOINT_ONLY", "time_source": "STATE_LOG_TIME",
                                  "primary_camera": None, "cameras": (), "semantic_output": output})


def fixture(path, commands, *, state_stamps=(100, 120, 140), old=False, corrupt=None, command_offset_ns=0):
    encoder = serialize_dynamic("sensor_msgs/msg/JointState", JOINT)["sensor_msgs/msg/JointState"]
    with path.open("wb") as stream:
        writer = Writer(stream, enable_crcs=True, enable_data_crcs=True)
        writer.start(profile="ros2")
        schema = writer.register_schema("sensor_msgs/JointState" if old else "sensor_msgs/msg/JointState", "ros2msg", JOINT.encode())
        state = writer.register_channel("io_teleop/joint_states" if old else "/observation/joint_states", "cdr", schema)
        action = writer.register_channel("io_teleop/joint_cmd" if old else "/action/joint_states", "cdr", schema)
        junk = writer.register_channel("/unselected/broken", "cdr", schema)
        for channel, rows in ((state, [(t, list(reversed(JOINTS))) for t in state_stamps]), (action, commands)):
            for i, (ms, names) in enumerate(rows):
                stamp = 10**12 + ms * 10**6 + (command_offset_ns if channel == action else 0)
                values = [0.0 if name == "leg_1" and channel == action else ms / 1000 + (JOINTS.index(name) if name in JOINTS else 99) for name in names]
                if channel == action and corrupt == "nan":
                    values[names.index("leg_1")] = float("nan")
                obj = dict(header=dict(stamp=dict(sec=stamp // 10**9, nanosec=stamp % 10**9), frame_id="body"),
                           name=names, position=values, velocity=[], effort=[])
                writer.add_message(channel, stamp + 5_000_000, encoder(obj), stamp, i)
        writer.add_message(junk, 10**12, b"broken", 10**12)
        writer.add_attachment(0, 0, "secret.bin", "application/octet-stream", b"hidden-original")
        writer.add_metadata("private", {"secret": "unselected"})
        writer.finish()
    return path


@pytest.mark.parametrize("old", [True, False])
def test_layouts_missing_waist_tie_earlier_and_real_zero(tmp_path, old):
    names = list(JOINTS)
    commands = [(110, names[:14]), (120, names[:14] + ["R_ban", "L_ban", "head_1", "head_2"] + names[14:]),
                (140, names[:15]), (140, list(reversed(names)))]
    raw = fixture(tmp_path / "raw.mcap", commands, old=old)
    before = hashlib.sha256(raw.read_bytes()).hexdigest()
    out = tmp_path / "selected.mcap"
    result = select_mcap(raw, out, config())
    assert result["normalization"]["fallback_messages"] == 2
    assert result["normalization"]["fallback_by_axis"] == {"leg_1": 1, "leg_2": 2, "zhi": 2}
    audit = json.loads(out.with_suffix(".audit.json").read_bytes())
    assert audit["messages"][0]["axes"]["leg_1"]["delta_ns"] == -10_000_000
    with out.open("rb") as stream:
        reader = make_reader(stream, validate_crcs=True)
        rows = [(s, c, m) for s, c, m in reader.iter_messages()]
        assert not list(reader.iter_attachments())
        assert [m.name for m in reader.iter_metadata()] == ["hc.capture.format"]
    decoder = McapRos2DecoderProbe()
    actions = [decoded(s, c, m, decoder) for s, c, m in rows if c.topic == config().action_topic]
    assert all(list(a.name) == names and len(a.position) == 17 for a in actions)
    assert actions[0].position[14] == 14.1
    assert actions[1].position[14] == 0.0
    assert actions[2].position[14] == 0.0
    assert actions[2].position[15] == 15.14
    assert {c.topic for _, c, _ in rows} == {config().state_topic, config().action_topic}
    assert hashlib.sha256(raw.read_bytes()).hexdigest() == before


@pytest.mark.parametrize("stamp,kept", [(75, True), (74, False), (165, True), (166, False)])
def test_25ms_boundary(tmp_path, stamp, kept):
    raw = fixture(tmp_path / "raw.mcap", [(stamp, list(JOINTS[:14]))])
    result = select_mcap(raw, tmp_path / "out.mcap", config())
    assert result["normalization"]["dropped_action_messages"] == (0 if kept else 1)


@pytest.mark.parametrize("names,corrupt", [(list(JOINTS), "nan"), (list(JOINTS[1:]), None), ([JOINTS[0], *JOINTS[:-1]], None)])
def test_invalid_commands_cannot_become_state_fallback(tmp_path, names, corrupt):
    raw = fixture(tmp_path / "raw.mcap", [(120, names)], corrupt=corrupt)
    with pytest.raises(ValueError, match="MCAP_(NONFINITE_JOINT|JOINT_LAYOUT_MISMATCH)"):
        select_mcap(raw, tmp_path / "out.mcap", config())


def ruled_config(**overrides):
    from hc_data_platform.continuous_recordings.mcap_contracts import McapProcessingConfig

    doc = config().model_dump()
    doc["postprocessing_rules"] = {
        "version": 1, "missing_position_axes": ["leg_1"], "nan_position_axes": ["leg_1"],
        "max_state_delta_ms": 20, "missing_action_topic": "copy_state", **overrides,
    }
    return McapProcessingConfig.model_validate(doc)


def test_new_derivation_upgrades_old_defaults_without_changing_frozen_rebuild(tmp_path):
    from hc_data_platform.continuous_recordings.mcap_contracts import McapProcessingConfig

    saved = ruled_config().model_dump(mode="json")
    saved["normalization"]["waist_fallback_ms"] = 20
    saved["semantic_output"]["normalization"]["waist_fallback_ms"] = 20
    saved["maximum_time_error_ms"] = 20
    frozen = McapProcessingConfig.model_validate(saved)
    raw = fixture(tmp_path / "raw.mcap", [(75, list(JOINTS))], corrupt="nan")
    old = select_mcap(raw, tmp_path / "historical.mcap", frozen)
    assert old["normalization"]["dropped_action_messages"] == 1
    current = frozen.current_joint_timing()
    new = select_mcap(raw, tmp_path / "new.mcap", current)
    assert new["normalization"]["fallback_by_axis"] == {"leg_1": 1}
    assert current.maximum_time_error_ms == current.normalization.waist_fallback_ms == 25
    assert current.postprocessing_rules.max_state_delta_ms == 25
    assert frozen.model_dump(mode="json") == saved
    assert ruled_config(max_state_delta_ms=9).current_joint_timing().postprocessing_rules.max_state_delta_ms == 9


def test_selected_rule_repairs_nan_only_on_allowed_axes(tmp_path):
    raw = fixture(tmp_path / "raw.mcap", [(110, list(JOINTS))], corrupt="nan")
    target = tmp_path / "derived.mcap"
    result = select_mcap(raw, target, ruled_config())
    assert result["normalization"]["fallback_by_axis"] == {"leg_1": 1}
    assert result["normalization"]["generated_action_messages"] == 0
    with target.open("rb") as stream:
        row, = make_reader(stream).iter_messages(topics=["/action/joint_states"])
        assert decoded(*row, McapRos2DecoderProbe()).position[14] == pytest.approx(14.1)
    with pytest.raises(ValueError, match="MCAP_NONFINITE_JOINT"):
        select_mcap(raw, target, ruled_config(nan_position_axes=[]))
    summary = select_mcap(raw, target, ruled_config(max_state_delta_ms=9))["normalization"]
    assert summary["dropped_action_messages"] == 1
    assert summary["generated_action_messages"] == 0


def test_absent_action_topic_uses_state_frames_only_if_selected(tmp_path):
    raw = fixture(tmp_path / "raw.mcap", [], old=True)
    target = tmp_path / "derived.mcap"
    with pytest.raises(ValueError, match="MISSING"):
        select_mcap(raw, target, ruled_config(missing_action_topic="reject"))
    result = select_mcap(raw, target, ruled_config())
    assert result["normalization"]["generated_action_messages"] == 3
    assert result["message_counts"]["/action/joint_states"] == 3
    decoder = McapRos2DecoderProbe()
    with target.open("rb") as stream:
        rows = list(make_reader(stream).iter_messages())
        def positions(topic):
            return [(m.log_time, m.sequence, list(decoded(s,c,m,decoder).position))
                    for s,c,m in rows if c.topic == topic]
        assert positions("/action/joint_states") == positions("/observation/joint_states")
    audit = json.loads(target.with_suffix(".audit.json").read_bytes())
    assert all(row["generated_from_state"] for row in audit["messages"])


def test_x1_normalization_contract_defaults_and_validators():
    from pydantic import ValidationError

    from hc_data_platform.continuous_recordings.joint_normalization import (
        HAND_BIN_FIELD,
        HAND_SOURCE_FIELD,
        HANDS,
        HOLOBRAIN_JOINTS,
        X1_AUX_TOPICS,
        X1_CAMERA_NAMES,
        X1_CAMERAS,
        X1_METADATA_FEATURES,
    )
    from hc_data_platform.continuous_recordings.mcap_contracts import JointNormalization

    assert HANDS == {
        "/action/right_hand/joint_states": "right_gripper",
        "/action/left_hand/joint_states": "left_gripper",
    }
    assert HAND_SOURCE_FIELD == "gripper"
    assert HAND_BIN_FIELD == "gripper_bin"
    assert HOLOBRAIN_JOINTS == JOINTS[:7] + ("right_gripper",) + JOINTS[7:14] + ("left_gripper",) + JOINTS[14:]
    assert X1_CAMERA_NAMES == ("head", "left_wrist", "right_wrist")
    assert len(X1_AUX_TOPICS) == 6
    assert len(X1_METADATA_FEATURES) == 6
    assert set(X1_CAMERAS) == set(X1_CAMERA_NAMES)

    policy = JointNormalization(clock_domain="ros_system_time", clock_evidence="x1")
    assert policy.camera_mode == "calibrated"
    assert policy.hand_encoding == "independent_gripper_command"

    cfg, output = configuration(holobrain=True, clock_evidence="x1", wrist_cameras=True)
    assert cfg.normalization.camera_mode == "calibrated"
    assert cfg.normalization.hand_encoding == "independent_gripper_command"
    assert set(cfg.metadata_sources) == set(X1_METADATA_FEATURES)
    assert set(output.metadata_features) == set(X1_METADATA_FEATURES)
    assert [c.camera_id for c in cfg.cameras] == [
        "head", "head_depth", "left_wrist", "left_wrist_depth", "right_wrist", "right_wrist_depth",
    ]
    assert [c.required for c in cfg.cameras] == [True, True, False, False, False, False]
    assert output.features["observation.images.left_wrist"].shape == (480, 640, 3)
    assert output.features["observation.images.left_wrist"].required is False
    assert cfg.numeric_sources["action.hand.right"].fields == ("position.gripper_bin",)
    assert cfg.numeric_sources["action.hand.left"].fields == ("position.gripper_bin",)

    bad = cfg.model_dump()
    bad["numeric_sources"]["action.hand.right"]["fields"] = ["position.R_ban"]
    with pytest.raises(ValidationError, match="gripper"):
        type(cfg).model_validate(bad)


def test_x1_hand_projection_and_22_topic_selection(tmp_path):
    encoder = serialize_dynamic("sensor_msgs/msg/JointState", JOINT)["sensor_msgs/msg/JointState"]
    raw = tmp_path / "x1_22.mcap"
    stamp = 10**12 + 120 * 10**6
    with raw.open("wb") as stream:
        writer = Writer(stream, enable_crcs=True, enable_data_crcs=True)
        writer.start(profile="ros2")
        j_schema = writer.register_schema("sensor_msgs/msg/JointState", "ros2msg", JOINT.encode())
        s_schema = writer.register_schema("std_msgs/msg/String", "jsonschema", b"{}")
        for topic in ("/observation/joint_states", "/action/joint_states"):
            ch = writer.register_channel(topic, "cdr", j_schema)
            obj = dict(header=dict(stamp=dict(sec=stamp // 10**9, nanosec=stamp % 10**9), frame_id="body"),
                       name=list(JOINTS), position=[float(i) for i in range(len(JOINTS))], velocity=[], effort=[])
            writer.add_message(ch, stamp, encoder(obj), stamp, 0)
        # Right hand includes both continuous gripper and gripper_bin plus an extra axis; left has only gripper.
        rh = writer.register_channel("/action/right_hand/joint_states", "cdr", j_schema)
        writer.add_message(rh, stamp, encoder(dict(
            header=dict(stamp=dict(sec=stamp // 10**9, nanosec=stamp % 10**9), frame_id="hand"),
            name=["gripper", "gripper_bin", "extra_finger"], position=[0.35, 0.0, 99.0], velocity=[], effort=[],
        )), stamp, 0)
        lh = writer.register_channel("/action/left_hand/joint_states", "cdr", j_schema)
        writer.add_message(lh, stamp, encoder(dict(
            header=dict(stamp=dict(sec=stamp // 10**9, nanosec=stamp % 10**9), frame_id="hand"),
            name=["gripper", "extra_finger"], position=[0.75, 42.0], velocity=[], effort=[],
        )), stamp, 0)
        from hc_data_platform.continuous_recordings.joint_normalization import (
            X1_AUX_TOPICS,
            X1_CAMERAS,
        )
        for cam in X1_CAMERAS.values():
            for topic in cam.values():
                ch = writer.register_channel(topic, "json", s_schema)
                writer.add_message(ch, stamp, b'{"data":"ok"}', stamp, 0)
        for topic in X1_AUX_TOPICS:
            ch = writer.register_channel(topic, "json", s_schema)
            writer.add_message(ch, stamp, b'{"data":"aux"}', stamp, 0)
        writer.finish()

    cfg, _ = configuration(holobrain=True, clock_evidence="x1", wrist_cameras=True)
    out = tmp_path / "selected.mcap"
    result = select_mcap(raw, out, cfg)
    assert len(result["source_topics"]) == 22
    decoder = McapRos2DecoderProbe()
    with out.open("rb") as stream:
        msgs = list(make_reader(stream, validate_crcs=True).iter_messages())
    assert len({c.topic for _, c, _ in msgs}) == 22
    rh_val = [decoded(s, c, m, decoder) for s, c, m in msgs if c.topic == "/action/right_hand/joint_states"][0]
    lh_val = [decoded(s, c, m, decoder) for s, c, m in msgs if c.topic == "/action/left_hand/joint_states"][0]
    assert list(rh_val.name) == ["gripper", "gripper_bin"]
    assert list(rh_val.position) == pytest.approx([0.35, 0.0])
    assert list(lh_val.name) == ["gripper"]
    assert list(lh_val.position) == pytest.approx([0.75])


def test_x1_optional_wrist_and_hand_no_waist_fallback(tmp_path):
    encoder = serialize_dynamic("sensor_msgs/msg/JointState", JOINT)["sensor_msgs/msg/JointState"]
    raw = tmp_path / "head_only.mcap"
    stamp = 10**12 + 120 * 10**6
    with raw.open("wb") as stream:
        writer = Writer(stream, enable_crcs=True, enable_data_crcs=True)
        writer.start(profile="ros2")
        j_schema = writer.register_schema("sensor_msgs/msg/JointState", "ros2msg", JOINT.encode())
        s_schema = writer.register_schema("std_msgs/msg/String", "jsonschema", b"{}")
        for topic in ("/observation/joint_states", "/action/joint_states"):
            ch = writer.register_channel(topic, "cdr", j_schema)
            writer.add_message(ch, stamp, encoder(dict(
                header=dict(stamp=dict(sec=stamp // 10**9, nanosec=stamp % 10**9), frame_id="body"),
                name=list(JOINTS), position=[0.1] * len(JOINTS), velocity=[], effort=[],
            )), stamp, 0)
        for topic in ("/action/right_hand/joint_states", "/action/left_hand/joint_states"):
            ch = writer.register_channel(topic, "cdr", j_schema)
            writer.add_message(ch, stamp, encoder(dict(
                header=dict(stamp=dict(sec=stamp // 10**9, nanosec=stamp % 10**9), frame_id="hand"),
                name=["gripper"], position=[0.5], velocity=[], effort=[],
            )), stamp, 0)
        from hc_data_platform.continuous_recordings.joint_normalization import X1_CAMERAS
        for topic in X1_CAMERAS["head"].values():
            ch = writer.register_channel(topic, "json", s_schema)
            writer.add_message(ch, stamp, b'{"data":"ok"}', stamp, 0)
        writer.finish()

    cfg, _ = configuration(holobrain=True, clock_evidence="x1", wrist_cameras=True)
    result = select_mcap(raw, tmp_path / "selected.mcap", cfg)
    assert len(result["source_topics"]) == 8

    # Missing required head.camera_info still fails.
    no_info = tmp_path / "no_info.mcap"
    with raw.open("rb") as src, no_info.open("wb") as dst:
        w = Writer(dst, enable_crcs=True, enable_data_crcs=True)
        w.start(profile="ros2")
        schemas, channels = {}, {}
        for s, c, m in make_reader(src).iter_messages():
            if c.topic == "/observation/cameras/head/camera_info":
                continue
            if s.id not in schemas:
                schemas[s.id] = w.register_schema(s.name, s.encoding, s.data)
            if c.id not in channels:
                channels[c.id] = w.register_channel(c.topic, c.message_encoding, schemas[s.id], c.metadata)
            w.add_message(channels[c.id], m.log_time, m.data, m.publish_time, m.sequence)
        w.finish()
    with pytest.raises(ValueError, match="MCAP_SELECTED_SOURCE_MISSING"):
        select_mcap(no_info, tmp_path / "err.mcap", cfg)

    # Hand topic missing gripper fails with MCAP_JOINT_LAYOUT_MISMATCH (no waist fallback).
    from types import SimpleNamespace

    from hc_data_platform.continuous_recordings.joint_normalization import normalize
    msg = SimpleNamespace(log_time=stamp, publish_time=stamp, sequence=0)
    with pytest.raises(ValueError, match="MCAP_JOINT_LAYOUT_MISMATCH"):
        normalize({"header": {"stamp": {"sec": stamp // 10**9, "nanosec": stamp % 10**9}, "frame_id": "hand"},
                   "name": ["other"], "position": [0.5]}, ["gripper"],
                  topic="/action/right_hand/joint_states", message=msg, ordinal=0,
                  states=[({"leg_1": 0.0}, {})], state_times=[stamp], action=True)


def test_standard_recording_configuration_and_v2_non_normalized_selection(tmp_path):
    from hc_data_platform.capture_schemes.hc_tj import standard_recording_configuration
    from hc_data_platform.capture_schemes.models import OutputContract
    from hc_data_platform.continuous_recordings.mcap_contracts import McapProcessingConfig

    std_cfg, std_out = standard_recording_configuration(clock_evidence="standard")
    assert len(std_cfg.cameras) == 6
    assert "observation.left_arm.pose" in std_cfg.numeric_sources
    assert "observation.right_arm.twist" in std_cfg.numeric_sources
    assert std_out.features["action.left_arm.pose"].required is False

    # Non-17-DOF capture-structure/v2 scheme without normalization still preserves gripper_bin and X1_AUX_TOPICS.
    axes = ("j1", "j2")
    features = {
        "observation.state": dict(dtype="float64", shape=[2], names=axes, units=["rad", "rad"], role="state",
                                  required_axes=axes, validity_feature="observation.state.valid"),
        "action": dict(dtype="float64", shape=[2], names=axes, units=["rad", "rad"], role="action",
                       required_axes=axes, validity_feature="action.valid"),
        "observation.state.valid": dict(dtype="bool", shape=[2], names=axes, role="validity"),
        "action.valid": dict(dtype="bool", shape=[2], names=axes, role="validity"),
        "action.hand.right": dict(dtype="float64", shape=[1], names=["right_gripper"], units=["command"], role="numeric"),
        "observation.images.head": dict(dtype="video", shape=[24, 32, 3], names=["height", "width", "channels"], role="rgb"),
        "observation.images.left_wrist": dict(dtype="video", shape=[24, 32, 3], names=["height", "width", "channels"], role="rgb", required=False),
    }
    output = OutputContract(
        algorithm="capture-structure/v2",
        time_source="FRAME_TIMESTAMP",
        metadata_features=("head.camera_info", "left_wrist.camera_info"),
        features=features,
    )
    v2_cfg = McapProcessingConfig(
        collection_mode="RGB",
        time_source="STATE_LOG_TIME",
        state_topic="/observation/joint_states",
        action_topic="/action/joint_states",
        state_joint_names=axes,
        action_joint_names=axes,
        state_joint_units=("rad", "rad"),
        action_joint_units=("rad", "rad"),
        cameras=[
            dict(camera_id="head", topic="/observation/cameras/head/color/compressed", message_type="sensor_msgs/msg/CompressedImage"),
            dict(camera_id="left_wrist", topic="/observation/cameras/left_wrist/color/compressed", message_type="sensor_msgs/msg/CompressedImage", required=False),
        ],
        numeric_sources={
            "action.hand.right": dict(topic="/action/right_hand/joint_states", message_type="sensor_msgs/msg/JointState", fields=["position.gripper"]),
        },
        metadata_sources={
            "head.camera_info": "/observation/cameras/head/camera_info",
            "left_wrist.camera_info": "/observation/cameras/left_wrist/camera_info",
        },
        postprocessing_rules={"version": 2, "rules": [{"kind": "forward_fill_hands", "enabled": True}]},
        semantic_output=output.model_dump(mode="json"),
    )
    encoder = serialize_dynamic("sensor_msgs/msg/JointState", JOINT)["sensor_msgs/msg/JointState"]
    raw = tmp_path / "v2_non17.mcap"
    stamp = 10**12 + 120 * 10**6
    with raw.open("wb") as stream:
        w = Writer(stream, enable_crcs=True, enable_data_crcs=True)
        w.start(profile="ros2")
        j_schema = w.register_schema("sensor_msgs/msg/JointState", "ros2msg", JOINT.encode())
        s_schema = w.register_schema("std_msgs/msg/String", "jsonschema", b"{}")
        for topic in ("/observation/joint_states", "/action/joint_states"):
            ch = w.register_channel(topic, "cdr", j_schema)
            w.add_message(ch, stamp, encoder(dict(
                header=dict(stamp=dict(sec=stamp // 10**9, nanosec=stamp % 10**9), frame_id="arm"),
                name=list(axes), position=[0.1, 0.2], velocity=[], effort=[],
            )), stamp, 0)
        rh = w.register_channel("/action/right_hand/joint_states", "cdr", j_schema)
        w.add_message(rh, stamp, encoder(dict(
            header=dict(stamp=dict(sec=stamp // 10**9, nanosec=stamp % 10**9), frame_id="hand"),
            name=["gripper", "gripper_bin", "extra"], position=[0.42, 1.0, 9.0], velocity=[], effort=[],
        )), stamp, 0)
        for topic in ("/observation/cameras/head/color/compressed", "/observation/cameras/head/camera_info", "/observation/left_arm/pose"):
            ch = w.register_channel(topic, "json", s_schema)
            w.add_message(ch, stamp, b'{"data":"ok"}', stamp, 0)
        w.finish()

    out = tmp_path / "selected_v2.mcap"
    res = select_mcap(raw, out, v2_cfg)
    assert "/observation/left_arm/pose" in res["source_topics"]
    decoder = McapRos2DecoderProbe()
    with out.open("rb") as stream:
        rh_val = [decoded(s, c, m, decoder) for s, c, m in make_reader(stream, validate_crcs=True).iter_messages() if c.topic == "/action/right_hand/joint_states"][0]
    assert list(rh_val.name) == ["gripper", "gripper_bin"]
    assert list(rh_val.position) == pytest.approx([0.42, 1.0])



def test_x1_10finger_plus_gripper_bin_and_bidirectional_compatibility(tmp_path):
    from hc_data_platform.continuous_recordings.joint_normalization import (
        LEFT_HAND_FINGER_JOINTS,
        RIGHT_HAND_FINGER_JOINTS,
    )

    encoder = serialize_dynamic("sensor_msgs/msg/JointState", JOINT)["sensor_msgs/msg/JointState"]
    stamp = 10**12 + 120 * 10**6
    hdr = dict(stamp=dict(sec=stamp // 10**9, nanosec=stamp % 10**9), frame_id="body")

    def build_hand_raw(path, *, right_names, right_pos, left_names, left_pos):
        with path.open("wb") as stream:
            w = Writer(stream, enable_crcs=True, enable_data_crcs=True)
            w.start(profile="ros2")
            j_schema = w.register_schema("sensor_msgs/msg/JointState", "ros2msg", JOINT.encode())
            s_schema = w.register_schema("std_msgs/msg/String", "jsonschema", b"{}")
            for topic in ("/observation/joint_states", "/action/joint_states"):
                ch = w.register_channel(topic, "cdr", j_schema)
                w.add_message(ch, stamp, encoder(dict(
                    header=hdr, name=list(JOINTS), position=[float(i) for i in range(len(JOINTS))], velocity=[], effort=[],
                )), stamp, 0)
            rh = w.register_channel("/action/right_hand/joint_states", "cdr", j_schema)
            w.add_message(rh, stamp, encoder(dict(
                header=hdr, name=list(right_names), position=list(right_pos), velocity=[], effort=[],
            )), stamp, 0)
            lh = w.register_channel("/action/left_hand/joint_states", "cdr", j_schema)
            w.add_message(lh, stamp, encoder(dict(
                header=hdr, name=list(left_names), position=list(left_pos), velocity=[], effort=[],
            )), stamp, 0)
            from hc_data_platform.continuous_recordings.joint_normalization import X1_CAMERAS
            for topic in X1_CAMERAS["head"].values():
                ch = w.register_channel(topic, "json", s_schema)
                w.add_message(ch, stamp, b'{"data":"ok"}', stamp, 0)
            w.finish()

    # Case 1: New X1 10 physical fingers + gripper_bin (no `gripper`), selected with new default scheme
    raw_new = tmp_path / "x1_new_hands.mcap"
    r_names = [*RIGHT_HAND_FINGER_JOINTS, "gripper_bin", "extra_noise"]
    r_pos = [0.05 * i for i in range(len(RIGHT_HAND_FINGER_JOINTS))] + [1.0, 99.0]
    l_names = [*LEFT_HAND_FINGER_JOINTS, "gripper_bin"]
    l_pos = [0.04 * i for i in range(len(LEFT_HAND_FINGER_JOINTS))] + [0.0]
    build_hand_raw(raw_new, right_names=r_names, right_pos=r_pos, left_names=l_names, left_pos=l_pos)

    cfg_new, _ = configuration(holobrain=True, clock_evidence="x1", wrist_cameras=True)
    sel_new = tmp_path / "sel_new.mcap"
    select_mcap(raw_new, sel_new, cfg_new)
    decoder = McapRos2DecoderProbe()
    with sel_new.open("rb") as stream:
        msgs = list(make_reader(stream, validate_crcs=True).iter_messages())
    rh_val = [decoded(s, c, m, decoder) for s, c, m in msgs if c.topic == "/action/right_hand/joint_states"][0]
    lh_val = [decoded(s, c, m, decoder) for s, c, m in msgs if c.topic == "/action/left_hand/joint_states"][0]
    assert list(rh_val.name) == [*RIGHT_HAND_FINGER_JOINTS, "gripper_bin"]
    assert list(lh_val.name) == [*LEFT_HAND_FINGER_JOINTS, "gripper_bin"]
    assert rh_val.position[-1] == pytest.approx(1.0)

    # Case 2: Bidirectional compatibility: new scheme (position.gripper_bin) on legacy gripper-only MCAP
    raw_legacy = tmp_path / "x1_legacy_gripper.mcap"
    build_hand_raw(
        raw_legacy,
        right_names=["gripper", "extra_noise"], right_pos=[0.33, 9.0],
        left_names=["gripper"], left_pos=[0.66],
    )
    sel_legacy = tmp_path / "sel_legacy.mcap"
    select_mcap(raw_legacy, sel_legacy, cfg_new)
    with sel_legacy.open("rb") as stream:
        rh_legacy = [decoded(s, c, m, decoder) for s, c, m in make_reader(stream, validate_crcs=True).iter_messages()
                     if c.topic == "/action/right_hand/joint_states"][0]
    assert list(rh_legacy.name) == ["gripper"]
    assert list(rh_legacy.position) == pytest.approx([0.33])

    # Case 3: Legacy scheme (position.gripper) on new gripper_bin-only MCAP
    cfg_old_dump = cfg_new.model_dump(mode="json")
    cfg_old_dump["numeric_sources"]["action.hand.right"]["fields"] = ["position.gripper"]
    cfg_old_dump["numeric_sources"]["action.hand.left"]["fields"] = ["position.gripper"]
    cfg_old = type(cfg_new).model_validate(cfg_old_dump)
    sel_rev = tmp_path / "sel_rev.mcap"
    select_mcap(raw_new, sel_rev, cfg_old)
    with sel_rev.open("rb") as stream:
        rh_rev = [decoded(s, c, m, decoder) for s, c, m in make_reader(stream, validate_crcs=True).iter_messages()
                  if c.topic == "/action/right_hand/joint_states"][0]
    assert list(rh_rev.name) == [*RIGHT_HAND_FINGER_JOINTS, "gripper_bin"]
