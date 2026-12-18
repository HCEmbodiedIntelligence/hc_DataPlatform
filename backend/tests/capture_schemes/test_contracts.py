import copy

import pytest
from pydantic import ValidationError

from hc_data_platform.capture_schemes.internal.contracts import (
    compare_lerobot,
    effective_adapter,
    structure_summary,
)
from hc_data_platform.capture_schemes.models import DeviceMapping, SchemeDraft
from hc_data_platform.core.errors import ProblemException


def draft(revision=0, *, fps=15):
    return SchemeDraft.model_validate(
        {
            "expected_revision": revision,
            "name": "Joint capture",
            "software": "fixture/v1",
            "adapters": [{"source_format": "LEROBOT_V3"}],
            "output": {
                "frequency_hz": fps,
                "time_source": "FRAME_TIMESTAMP",
                "features": {
                    "observation.state": {
                        "dtype": "float32",
                        "shape": [2],
                        "names": ["left", "right"],
                        "units": ["rad", "rad"],
                        "role": "state",
                    },
                    "action": {
                        "dtype": "float32",
                        "shape": [2],
                        "names": ["right", "left"],
                        "units": ["rad", "rad"],
                        "role": "action",
                    },
                    "observation.base.velocity": {
                        "dtype": "float32",
                        "shape": [1],
                        "names": ["vx"],
                        "units": ["m/s"],
                        "role": "numeric",
                        "required": False,
                    },
                },
            },
        }
    )


def info():
    return {
        "codebase_version": "v3.0",
        "fps": 15,
        "total_frames": 167,
        "features": {
            "observation.state": {
                "dtype": "float32",
                "shape": [2],
                "names": ["left", "right"],
            },
            "action": {"dtype": "float32", "shape": [2], "names": ["right", "left"]},
        },
    }


def test_semantic_comparison_preserves_axis_order_units_and_batch_independent_hash():
    command = draft()
    adapter = command.adapters[0].model_dump(mode="json")
    result = compare_lerobot(command.output, adapter, info())
    assert result["differences"] == []
    assert result["presence"] == {
        "observation.state": True,
        "action": True,
        "observation.base.velocity": False,
    }
    for field, actual in (
        ("names", ["left", "right"]),
        ("shape", [3]),
        ("dtype", "float64"),
        ("units", ["degree", "degree"]),
    ):
        changed = info()
        changed["features"]["action"][field] = actual
        delta = compare_lerobot(command.output, adapter, changed)
        assert any(d["path"] == "features.action." + field for d in delta["differences"])
    assert structure_summary(info()) == structure_summary({**info(), "total_frames": 1000})
    changed = info()
    changed["fps"] = 99.5
    assert compare_lerobot(command.output, adapter, changed)["differences"] == []


def test_device_mapping_cannot_override_units_layout_or_unknown_features():
    with pytest.raises(ValidationError):
        DeviceMapping.model_validate({"units": ["degrees"]})
    document = draft().model_dump(mode="json", exclude={"expected_revision"})
    with pytest.raises(ProblemException, match="CAPTURE_MAPPING_INVALID"):
        effective_adapter(
            document,
            "LEROBOT_V3",
            DeviceMapping(
                sources={"LEROBOT_V3": {"unknown": "arbitrary"}},
            ),
        )
    original = copy.deepcopy(document)
    adapter = effective_adapter(
        document,
        "LEROBOT_V3",
        DeviceMapping(
            sources={"LEROBOT_V3": {"observation.state": "observation.joints"}},
        ),
    )
    assert adapter["feature_sources"]["observation.state"] == "observation.joints"
    assert document == original


def test_unknown_axis_semantics_cannot_be_published_as_a_dimension_guess():
    for change in ({"names": None}, {"units": ["unknown", "unknown"]}, {"names": ["a", "a"]}):
        value = draft().model_dump(mode="json")
        value["output"]["features"]["action"].update(change)
        with pytest.raises(ValidationError):
            SchemeDraft.model_validate(value)


def test_automatic_inputs_share_one_definition_and_one_ros_mapping():
    from hc_data_platform.capture_schemes.internal.draft_frequency import with_frequency

    value = draft(fps=None).model_dump(mode="json")
    value["input_mode"] = "AUTO"
    auto = SchemeDraft.model_validate(value).model_dump(mode="json")
    assert {a["source_format"] for a in auto["adapters"]} == {
        "MCAP",
        "CAPTURE_BUNDLE",
        "LEROBOT_V3",
    }
    resolved = with_frequency(auto, 15)
    assert resolved["adapters"][1]["configuration"] == resolved["adapters"][2]["configuration"]
    assert resolved["adapters"][1]["configuration"]["semantic_output"] == resolved["output"]
    mapping = DeviceMapping(sources={"MCAP": {"state": "/actual/state"}})
    for fmt in ("MCAP", "CAPTURE_BUNDLE"):
        assert (
            effective_adapter(resolved, fmt, mapping)["configuration"]["state_topic"]
            == "/actual/state"
        )
    with pytest.raises(ProblemException):
        effective_adapter(
            resolved,
            "MCAP",
            DeviceMapping(sources={"MCAP": {"state": "/one"}, "CAPTURE_BUNDLE": {"state": "/two"}}),
        )


def test_v2_non_17dof_scheme_allows_metadata_features_and_device_mapping_override():
    value = draft(fps=None).model_dump(mode="json")
    value["input_mode"] = "AUTO"
    value["output"]["algorithm"] = "capture-structure/v2"
    value["output"]["metadata_features"] = ["head.camera_info", "left_wrist.extrinsics"]
    auto = SchemeDraft.model_validate(value).model_dump(mode="json")
    mcap_cfg = auto["adapters"][1]["configuration"]
    assert mcap_cfg["metadata_sources"] == {
        "head.camera_info": "/observation/cameras/head/camera_info",
        "left_wrist.extrinsics": "/observation/cameras/left_wrist/extrinsics",
    }
    overridden = effective_adapter(
        auto,
        "MCAP",
        DeviceMapping(sources={"MCAP": {"head.camera_info": "/custom/head/camera_info"}}),
    )
    assert overridden["configuration"]["metadata_sources"]["head.camera_info"] == "/custom/head/camera_info"

    v1 = copy.deepcopy(value)
    v1["output"]["algorithm"] = "capture-structure/v1"
    with pytest.raises(ValidationError, match="capture-structure/v2 or capture-structure/v3"):
        SchemeDraft.model_validate(v1)


def test_automatic_22_topic_defaults_cover_cameras_pose_twist_hand_and_metadata():
    from hc_data_platform.continuous_recordings.joint_normalization import X1_METADATA_FEATURES

    value = draft(fps=None).model_dump(mode="json")
    value["input_mode"] = "AUTO"
    value["output"]["algorithm"] = "capture-structure/v2"
    value["output"]["metadata_features"] = list(X1_METADATA_FEATURES)
    features = value["output"]["features"]
    for cam in ("head", "left_wrist", "right_wrist"):
        features[f"observation.images.{cam}"] = {
            "dtype": "video", "shape": [400 if cam == "head" else 480, 640, 3],
            "names": ["height", "width", "channels"], "role": "rgb", "required": cam == "head",
        }
        features[f"observation.images.{cam}_depth"] = {
            "dtype": "video", "shape": [400 if cam == "head" else 480, 640, 1],
            "names": ["height", "width", "channels"], "role": "depth", "required": cam == "head",
        }
    for pose in ("observation.left_arm.pose", "observation.right_arm.pose", "action.left_arm.pose", "action.right_arm.pose"):
        features[pose] = {
            "dtype": "float64", "shape": [7], "names": ["x", "y", "z", "qx", "qy", "qz", "qw"],
            "units": ["m", "m", "m", "1", "1", "1", "1"], "role": "numeric", "required": False,
        }
    for twist in ("observation.left_arm.twist", "observation.right_arm.twist"):
        features[twist] = {
            "dtype": "float64", "shape": [6], "names": ["vx", "vy", "vz", "wx", "wy", "wz"],
            "units": ["m/s", "m/s", "m/s", "rad/s", "rad/s", "rad/s"], "role": "numeric", "required": False,
        }
    for side in ("left", "right"):
        features[f"action.hand.{side}"] = {
            "dtype": "float64", "shape": [1], "names": [f"{side}_gripper"], "units": ["command"], "role": "numeric",
        }

    auto = SchemeDraft.model_validate(value).model_dump(mode="json")
    cfg = auto["adapters"][1]["configuration"]
    cams = {c["camera_id"]: c for c in cfg["cameras"]}
    assert cams["head"]["topic"] == "/observation/cameras/head/color/compressed"
    assert cams["left_wrist_depth"]["topic"] == "/observation/cameras/left_wrist/depth/compressed"
    assert cams["left_wrist_depth"]["message_type"] == "sensor_msgs/msg/CompressedImage"
    assert cams["left_wrist"]["required"] is False
    assert cfg["numeric_sources"]["observation.left_arm.pose"]["message_type"] == "geometry_msgs/msg/PoseStamped"
    assert cfg["numeric_sources"]["action.right_arm.pose"]["topic"] == "/action/right_arm/pose"
    assert cfg["numeric_sources"]["observation.left_arm.twist"]["message_type"] == "geometry_msgs/msg/TwistStamped"
    assert cfg["numeric_sources"]["action.hand.right"] == {
        "topic": "/action/right_hand/joint_states",
        "message_type": "sensor_msgs/msg/JointState",
        "fields": ["position.gripper_bin"],
    }
    assert set(cfg["metadata_sources"]) == set(X1_METADATA_FEATURES)


def test_legacy_hc_tj_ban_and_head_calibration_remain_valid():
    from hc_data_platform.continuous_recordings.joint_normalization import JOINTS
    from hc_data_platform.continuous_recordings.mcap_contracts import (
        JointNormalization,
        McapDraftConfig,
    )

    policy = JointNormalization(
        clock_domain="ros_system_time",
        clock_evidence="legacy",
        camera_mode="legacy_reference",
        hand_encoding="independent_ban_command",
    )
    cfg = McapDraftConfig(
        state_topic="/observation/joints",
        action_topic="/action/joints",
        joint_names=JOINTS,
        joint_units=("rad",) * 17,
        cameras=(
            {
                "camera_id": "head",
                "topic": "/observation/cameras/head/color/compressed",
                "message_type": "sensor_msgs/msg/CompressedImage",
                "kind": "rgb",
            },
        ),
        primary_camera="/observation/cameras/head/color/compressed",
        time_source="RGB_LOG_TIME",
        normalization=policy,
        numeric_sources={
            "action.hand.right": {
                "topic": "/action/right_hand/joint_states",
                "message_type": "sensor_msgs/msg/JointState",
                "fields": ("position.R_ban",),
            },
            "action.hand.left": {
                "topic": "/action/left_hand/joint_states",
                "message_type": "sensor_msgs/msg/JointState",
                "fields": ("position.L_ban",),
            },
        },
        metadata_sources={
            "head.calibration": "/observation/cameras/head/calibration",
            "head.extrinsics": "/observation/cameras/head/extrinsics",
        },
    )
    assert cfg.normalization.hand_encoding == "independent_ban_command"
    assert "head.calibration" in cfg.metadata_sources
