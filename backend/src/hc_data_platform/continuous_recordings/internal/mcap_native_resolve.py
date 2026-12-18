"""Channel inspection, depth discovery, and layout resolution for mcap_native."""

import hashlib
from pathlib import Path

from mcap.reader import make_reader

from hc_data_platform.episode_store.mcap_images import (
    get_field,
    plain_gray16_png,
    profile_for,
)
from hc_data_platform.verification.ports import McapRos2DecoderProbe

from ..mcap_contracts import CameraMapping as CameraMapping
from ..mcap_contracts import McapProcessingConfig as McapProcessingConfig
from ..mcap_selection import ALIASES, ros_type
from .mcap_native_support import decoded


def inspect(path, progress=lambda: None, *, selected_topics=None, depth_profiles=False, depth_topics=()):
    result, decoder = {}, McapRos2DecoderProbe()
    last_arrival = {}
    with Path(path).open("rb") as stream:
        reader = make_reader(stream, validate_crcs=True)
        summary = reader.get_summary()
        if summary:
            for channel in summary.channels.values():
                schema = summary.schemas.get(channel.schema_id)
                name = ros_type(schema.name) if schema else ""
                result[channel.topic] = {
                    "schema": name,
                    "kind": "joints"
                    if name.endswith("/JointState")
                    else "rgb"
                    if name.endswith(("/Image", "/CompressedImage"))
                    else "other",
                    "encoding": "",
                    "joint_names": [],
                    "message_count": 0,
                    "first_log_time_ns": None,
                    "last_log_time_ns": None,
                }
        for schema, channel, message in reader.iter_messages(log_time_order=False):
            progress()
            name = ros_type(schema.name) if schema else ""
            entry = result.setdefault(
                channel.topic,
                {
                    "schema": name,
                    "kind": "other",
                    "encoding": "",
                    "joint_names": [],
                    "message_count": 0,
                    "first_log_time_ns": None,
                    "last_log_time_ns": None,
                },
            )
            entry["message_count"] += 1
            previous = last_arrival.get(channel.topic)
            for key, condition in (
                ("backwards_timestamps", previous is not None and message.log_time < previous),
                ("duplicate_timestamps", previous == message.log_time),
            ):
                entry[key] = entry.get(key, 0) + int(condition)
            last_arrival[channel.topic] = message.log_time
            entry["first_log_time_ns"] = min(
                entry["first_log_time_ns"]
                if entry["first_log_time_ns"] is not None
                else message.log_time,
                message.log_time,
            )
            entry["last_log_time_ns"] = max(
                entry["last_log_time_ns"]
                if entry["last_log_time_ns"] is not None
                else message.log_time,
                message.log_time,
            )
            image_stream = name.endswith(("/Image", "/CompressedImage"))
            requested = selected_topics is None or channel.topic in selected_topics or (depth_profiles and image_stream)
            if not requested or entry["message_count"] > 1 or not (image_stream or name.endswith("/JointState")):
                continue
            value = decoded(schema, channel, message, decoder)
            encoding = (
                get_field(value, "encoding", "")
                or get_field(value, "format", "").split(";", 1)[0].strip()
            )
            if channel.topic in depth_topics and plain_gray16_png(value):
                source_profile = profile_for(channel, value)
                encoding = source_profile["encoding"] if source_profile else "16UC1"
            entry["encoding"] = encoding
            if name.endswith("/JointState"):
                entry.update(kind="joints", joint_names=list(get_field(value, "name", [])))
            else:
                entry["kind"] = "depth" if encoding in {"16UC1", "mono16", "32FC1"} else "rgb"
                if depth_profiles:
                    profile = profile_for(channel, value) if channel.metadata.get("hc.depth_source") or isinstance(value, dict) and value.get("source_profile") else None
                    if profile is not None:
                        entry.update(kind="depth", depth_profile=profile)
    return result



def include_recorded_depth(config, inventory):
    if not config.cameras or config.collection_mode != "RGB":
        return config
    mapped = {topic for camera in config.cameras for topic in
              (camera.topic, *config.topic_aliases.get(camera.topic, ALIASES.get(camera.topic, ())))}
    additions = []
    ids = {camera.camera_id for camera in config.cameras}
    for topic, channel in sorted(inventory.items()):
        if topic in mapped or channel["kind"] != "depth" or not channel["message_count"]:
            continue
        camera_id = "cam_" + hashlib.sha256(topic.encode()).hexdigest()[:10] + "_depth"
        if camera_id in ids:
            raise ValueError(f"MCAP_CAMERA_ID_COLLISION: {camera_id}")
        ids.add(camera_id)
        additions.append(CameraMapping(camera_id=camera_id, topic=topic,
                                       message_type=channel["schema"], kind="depth", required=False))
    return config.model_copy(update={"cameras": (*config.cameras, *additions)}) if additions else config



def resolve(config, inventory, *, fill_action_gaps=False):
    config = McapProcessingConfig.model_validate(config)
    joints = [
        k for k, v in inventory.items() if v["kind"] == "joints" and v.get("message_count", 1) > 0
    ]
    missing = [
        role
        for role in ("state", "action")
        if not getattr(config, role + "_topic")
        and not (role == "action" and config.derive_action_from_next_state)
    ]
    if missing:
        raise ValueError(
            f"MCAP_MAPPING_REQUIRED: missing {', '.join(missing)} mapping; candidates={joints}"
        )
    state, action = config.state_topic, config.action_topic
    for role, topic in (("state", state), ("action", action)):
        can_fill_empty = (fill_action_gaps and role == "action" and
                          (topic not in inventory or not inventory[topic].get("message_count", 1)))
        if topic and topic not in joints and not can_fill_empty:
            raise ValueError(
                f"MCAP_MAPPING_INVALID: {role} topic {topic!r} absent, empty or incompatible; "
                f"candidates={joints}"
            )
    rgb = [k for k, v in inventory.items() if v["kind"] == "rgb" and v.get("message_count", 1) > 0]
    primary = config.primary_camera
    if config.collection_mode == "RGB" and config.time_source == "RGB_LOG_TIME":
        if primary and (
            primary not in inventory or inventory[primary].get("message_count", 1) == 0
        ):
            raise ValueError(
                f"MCAP_REQUIRED_RGB_MISSING: required topic={primary}; message_count=0; "
                "文件中未录入必需的 RGB 图像"
            )
        if primary and primary not in rgb:
            raise ValueError(
                f"MCAP_MAPPING_INVALID: primary RGB topic {primary!r} has incompatible type"
            )
        if not rgb:
            raise ValueError(
                "MCAP_REQUIRED_RGB_MISSING: no RGB messages; 文件中未录入必需的 RGB 图像"
            )
        if not primary:
            raise ValueError(f"MCAP_MAPPING_REQUIRED: missing primary camera; candidates={rgb}")
    elif config.collection_mode == "JOINT_ONLY" and (
        primary or config.cameras or config.time_source != "STATE_LOG_TIME"
    ):
        raise ValueError(
            "MCAP_MAPPING_INVALID: JOINT_ONLY requires no cameras and explicit STATE_LOG_TIME"
        )
    for camera in config.cameras:
        found = inventory.get(camera.topic)
        if not found or found.get("message_count", 1) == 0:
            if camera.required:
                code = (
                    "MCAP_REQUIRED_RGB_MISSING"
                    if camera.kind == "rgb"
                    else "MCAP_REQUIRED_DEPTH_MISSING"
                )
                raise ValueError(f"{code}: required topic={camera.topic}; message_count=0")
        elif found["kind"] != camera.kind or found["schema"] != ros_type(camera.message_type):
            raise ValueError(
                f"MCAP_MAPPING_INVALID: {camera.topic} "
                f"expected {camera.message_type}/{camera.kind}, "
                f"actual {found['schema']}/{found['kind']}"
            )
    state_names = inventory[state]["joint_names"]
    action_names = inventory[action]["joint_names"] if action in joints else state_names
    if (
        not state_names
        or not action_names
        or len(set(state_names)) != len(state_names)
        or len(set(action_names)) != len(action_names)
    ):
        raise ValueError("MCAP_JOINT_LAYOUT_MISMATCH: empty or duplicate joints")
    if (
        not config.layout("state")[0]
        and not config.layout("action")[0]
        and set(state_names) != set(action_names)
    ):
        raise ValueError(
            f"MCAP_JOINT_LAYOUT_MISMATCH: state={state_names}; action={action_names}"
        )
    layouts = {}
    for role, observed in (("state", state_names), ("action", action_names)):
        names, _ = config.layout(role)
        names = names or tuple(observed)
        layouts[role + "_joint_names"] = names
        required = config.required_axes(role) if config.layout(role)[0] else names
        absent = sorted(set(required) - set(observed))
        if absent:
            raise ValueError(
                f"MCAP_JOINT_LAYOUT_MISMATCH: {role} missing={absent}; actual={observed}"
            )
    if (
        config.collection_mode == "RGB"
        and any(
            v["kind"] == "depth"
            and not v.get("depth_profile")
            and v.get("message_count", 1)
            and (not config.cameras or k in {c.topic for c in config.cameras})
            for k, v in inventory.items()
        )
        and config.depth_scale_m_per_unit is None
    ):
        raise ValueError("MCAP_DEPTH_UNITS_REQUIRED: configure depth scale from source evidence")
    return config.model_copy(update=layouts)

