"""Versioned HC TJ position scheme, with optional HoloBrain dependencies."""

from hc_data_platform.alignment.timing import JOINT_MATCH_MS
from hc_data_platform.continuous_recordings.joint_normalization import (
    HAND_BIN_FIELD,
    HANDS,
    JOINTS,
    X1_AUX_TOPICS,
    X1_CAMERAS,
)
from hc_data_platform.continuous_recordings.mcap_contracts import (
    JointNormalization,
    McapProcessingConfig,
)

from .models import OutputContract


def configuration(*, holobrain=True, clock_evidence, wrist_cameras=False, include_ee_topics=False):
    policy = JointNormalization(
        clock_domain="ros_system_time",
        clock_evidence=clock_evidence,
        camera_mode="calibrated",
        hand_encoding="independent_gripper_command",
    )
    features = {
        name: dict(dtype="float64", shape=[17], names=JOINTS, units=["rad"] * 17, role=role)
        for name, role in (("observation.state", "state"), ("action", "action"))
    }
    cameras = [dict(
        camera_id="head",
        topic=X1_CAMERAS["head"]["color"],
        message_type="sensor_msgs/msg/CompressedImage",
        kind="rgb",
    )]
    numeric = {}
    metadata = {}
    if holobrain:
        cameras.append(dict(
            camera_id="head_depth",
            topic=X1_CAMERAS["head"]["depth"],
            message_type="sensor_msgs/msg/CompressedImage",
            kind="depth",
        ))
        for topic, joint in HANDS.items():
            name = "action.hand." + ("right" if joint == "right_gripper" else "left")
            numeric[name] = dict(
                topic=topic,
                message_type="sensor_msgs/msg/JointState",
                fields=[f"position.{HAND_BIN_FIELD}"],
            )
            features[name] = dict(dtype="float64", shape=[1], names=[joint], units=["command"], role="numeric")
        metadata = {
            "head.camera_info": X1_CAMERAS["head"]["camera_info"],
            "head.extrinsics": X1_CAMERAS["head"]["extrinsics"],
        }
    if wrist_cameras:
        for cam in ("left_wrist", "right_wrist"):
            cameras.append(dict(
                camera_id=cam,
                topic=X1_CAMERAS[cam]["color"],
                message_type="sensor_msgs/msg/CompressedImage",
                kind="rgb",
                required=False,
            ))
            if holobrain:
                cameras.append(dict(
                    camera_id=f"{cam}_depth",
                    topic=X1_CAMERAS[cam]["depth"],
                    message_type="sensor_msgs/msg/CompressedImage",
                    kind="depth",
                    required=False,
                ))
                metadata[f"{cam}.camera_info"] = X1_CAMERAS[cam]["camera_info"]
                metadata[f"{cam}.extrinsics"] = X1_CAMERAS[cam]["extrinsics"]
    if include_ee_topics:
        for topic in X1_AUX_TOPICS:
            parts = topic.strip("/").split("/")
            key = f"{parts[0]}.{parts[1]}.{parts[2]}"
            if parts[2] == "pose":
                numeric[key] = dict(
                    topic=topic,
                    message_type="geometry_msgs/msg/PoseStamped",
                    fields=[f"pose.position.{a}" for a in "xyz"] + [f"pose.orientation.{a}" for a in "xyzw"],
                )
                features[key] = dict(
                    dtype="float64",
                    shape=[7],
                    names=["x", "y", "z", "qx", "qy", "qz", "qw"],
                    units=["m", "m", "m", "1", "1", "1", "1"],
                    role="numeric",
                    required=False,
                )
            else:
                numeric[key] = dict(
                    topic=topic,
                    message_type="geometry_msgs/msg/TwistStamped",
                    fields=[f"twist.{p}.{a}" for p in ("linear", "angular") for a in "xyz"],
                )
                features[key] = dict(
                    dtype="float64",
                    shape=[6],
                    names=["vx", "vy", "vz", "wx", "wy", "wz"],
                    units=["m/s", "m/s", "m/s", "rad/s", "rad/s", "rad/s"],
                    role="numeric",
                    required=False,
                )
    for camera in cameras:
        height = 480 if camera["camera_id"].startswith(("left_wrist", "right_wrist")) else 400
        feature = dict(
            dtype="video",
            shape=[height, 640, 1 if camera["kind"] == "depth" else 3],
            names=["height", "width", "channels"],
            role=camera["kind"],
        )
        if not camera.get("required", True):
            feature["required"] = False
        features["observation.images." + camera["camera_id"]] = feature
    output = OutputContract(
        algorithm="capture-structure/v3",
        time_source="RGB_LOG_TIME",
        normalization=policy,
        metadata_features=tuple(metadata),
        features=features,
    )
    cfg = McapProcessingConfig(
        state_topic="/observation/joint_states",
        action_topic="/action/joint_states",
        primary_camera=cameras[0]["topic"],
        state_joint_names=JOINTS,
        action_joint_names=JOINTS,
        state_joint_units=["rad"] * 17,
        action_joint_units=["rad"] * 17,
        normalization=policy,
        cameras=cameras,
        numeric_sources=numeric,
        metadata_sources=metadata,
        depth_scale_m_per_unit=0.001 if holobrain else None,
        depth_unit_evidence="HC TJ depth recording 16UC1 millimetres" if holobrain else None,
        semantic_output=output.model_dump(mode="json"),
        maximum_time_error_ms=JOINT_MATCH_MS,
    )
    return cfg, output


def standard_recording_configuration(*, clock_evidence):
    return configuration(
        holobrain=True,
        clock_evidence=clock_evidence,
        wrist_cameras=True,
        include_ee_topics=True,
    )
