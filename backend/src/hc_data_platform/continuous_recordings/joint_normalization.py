"""Name-based HC TJ normalization, shared by all derived formats.

The legacy profile fills absent waist commands. Explicit rules select which missing
or NaN commands may use measured state. Raw messages and clocks stay intact.
"""

from bisect import bisect_left

from hc_data_platform.alignment.timing import JOINT_MATCH_MS
from hc_data_platform.data_formats.baselines import (
    CLOCK_DOMAIN_MAX_SKEW_NS,
    NANOSECONDS_PER_MILLISECOND,
    NANOSECONDS_PER_SECOND,
)

JOINTS = tuple(f"Joint{i}_{side}" for side in ("R", "L") for i in range(1, 8)) + (
    "leg_1", "leg_2", "zhi",
)
HANDS = {
    "/action/right_hand/joint_states": "right_gripper",
    "/action/left_hand/joint_states": "left_gripper",
}
HAND_SOURCE_FIELD = "gripper"
HAND_BIN_FIELD = "gripper_bin"
HAND_GRIPPER_FIELDS = (HAND_SOURCE_FIELD, HAND_BIN_FIELD)
RIGHT_HAND_FINGER_JOINTS = (
    "R_thumb_roll_joint",
    "R_thumb_abad_joint",
    "R_thumb_mcp_joint",
    "R_index_abad_joint",
    "R_index_pip_joint",
    "R_middle_pip_joint",
    "R_ring_abad_joint",
    "R_ring_pip_joint",
    "R_pinky_abad_joint",
    "R_pinky_pip_joint",
)
LEFT_HAND_FINGER_JOINTS = (
    "L_thumb_roll_joint",
    "L_thumb_abad_joint",
    "L_thumb_mcp_joint",
    "L_index_abad_joint",
    "L_index_pip_joint",
    "L_middle_pip_joint",
    "L_ring_abad_joint",
    "L_ring_pip_joint",
    "L_pinky_abad_joint",
    "L_pinky_pip_joint",
)
HAND_FINGER_JOINTS = {
    "/action/right_hand/joint_states": RIGHT_HAND_FINGER_JOINTS,
    "/action/left_hand/joint_states": LEFT_HAND_FINGER_JOINTS,
}
HOLOBRAIN_JOINTS = JOINTS[:7] + ("right_gripper",) + JOINTS[7:14] + ("left_gripper",) + JOINTS[14:]
X1_CAMERA_NAMES = ("head", "left_wrist", "right_wrist")
X1_CAMERAS = {
    c: {
        "color": f"/observation/cameras/{c}/color/compressed",
        "depth": f"/observation/cameras/{c}/depth/compressed",
        "camera_info": f"/observation/cameras/{c}/camera_info",
        "extrinsics": f"/observation/cameras/{c}/extrinsics",
    }
    for c in X1_CAMERA_NAMES
}
X1_AUX_TOPICS = (
    "/observation/left_arm/pose",
    "/observation/right_arm/pose",
    "/observation/left_arm/twist",
    "/observation/right_arm/twist",
    "/action/left_arm/pose",
    "/action/right_arm/pose",
)
X1_METADATA_FEATURES = (
    "head.camera_info",
    "head.extrinsics",
    "left_wrist.camera_info",
    "left_wrist.extrinsics",
    "right_wrist.camera_info",
    "right_wrist.extrinsics",
)


def get_field(value, name, default=None):
    # This module is also imported by pure workflow contract validators.
    return value.get(name, default) if isinstance(value, dict) else getattr(value, name, default)


def resolve_hand_gripper_field(raw_names, preferred=HAND_BIN_FIELD):
    """Return preferred gripper axis if present, else fallback between gripper_bin and gripper."""
    names = set(raw_names)
    if preferred in names:
        return preferred
    for candidate in (HAND_BIN_FIELD, HAND_SOURCE_FIELD):
        if candidate in names:
            return candidate
    return None


def capture_time(value, message, *, verify_domain=True):
    """Read integer ROS acquisition time; reject missing or unrelated clocks."""
    stamp = get_field(get_field(value, "header", {}), "stamp", {})
    sec, ns = get_field(stamp, "sec", None), get_field(stamp, "nanosec", None)
    if type(sec) is not int or type(ns) is not int or not 0 <= ns < NANOSECONDS_PER_SECOND:
        raise ValueError(f"MCAP_CAPTURE_CLOCK_REQUIRED: log_time={message.log_time}")
    result = sec * NANOSECONDS_PER_SECOND + ns
    # Evidence is explicitly bound in the profile; this catches epoch/domain errors.
    if result < 0 or (
        verify_domain and (result == 0 or abs(result - message.log_time) > CLOCK_DOMAIN_MAX_SKEW_NS)
    ):
        raise ValueError(f"MCAP_CLOCK_DOMAIN_MISMATCH: header={result} log={message.log_time}")
    return result


def nearest_index(stamps, target, tolerance):
    i = bisect_left(stamps, target)
    candidates = [j for j in (i - 1, i) if 0 <= j < len(stamps)]
    if not candidates:
        return None
    j = min(candidates, key=lambda j: (abs(stamps[j] - target), stamps[j], j))
    return j if abs(stamps[j] - target) <= tolerance else None


def reference(message, stamp, ordinal):
    return {"message_index": ordinal, "sequence": message.sequence,
            "capture_time_ns": stamp, "log_time_ns": message.log_time,
            "publish_time_ns": message.publish_time}


def normalize(value, names, *, topic, message, ordinal, states=(), state_times=(), action=False, rules=None, fallback_ms=JOINT_MATCH_MS):
    from .mcap_selection import joint_values

    stamp = capture_time(value, message)
    is_hand = topic in HANDS
    fallback_axes = set(rules.missing_position_axes if rules else JOINTS[14:]) if (action and not is_hand) else set()
    selected = joint_values(
        value, names, set(names) - fallback_axes, topic=topic, stamp=stamp,
        nan_as_missing=rules.nan_position_axes if (rules and not is_hand) else (),
        allow_empty=rules is not None and not is_hand,
    )
    source = reference(message, stamp, ordinal)
    axes = {name: {"source": "command" if action else "measured_state"}
            for name in selected}
    missing = [name for name in names if name not in selected]
    fallback = None
    if missing:
        tolerance_ms = rules.max_state_delta_ms if rules else fallback_ms
        match = nearest_index(state_times, stamp, round(tolerance_ms * NANOSECONDS_PER_MILLISECOND))
        if not action or is_hand or match is None:
            raise ValueError(f"MCAP_WAIST_STATE_UNAVAILABLE: {topic} axes={missing} capture_time_ns={stamp} tolerance_ms={tolerance_ms}")
        measured, fallback = states[match]
        for name in missing:
            selected[name] = measured[name]
            axes[name] = {"source": "state_fallback", "state": fallback,
                          "delta_ns": fallback["capture_time_ns"] - stamp}
            if rules:
                axes[name]["trigger"] = (
                    "nan_position" if name in get_field(value, "name", [])
                    and len(get_field(value, "position", [])) else "missing_position"
                )
    header = get_field(value, "header", {})
    raw_stamp = get_field(header, "stamp", {})
    result = {"header": {"stamp": {"sec": get_field(raw_stamp, "sec"),
                                    "nanosec": get_field(raw_stamp, "nanosec")},
                         "frame_id": get_field(header, "frame_id", "")},
              "name": list(names), "position": [selected[name] for name in names]}
    original_names = list(get_field(value, "name", []))
    unavailable = []
    for field in ("velocity", "effort"):
        values = list(get_field(value, field, []))
        complete = bool(values) and all(name in original_names for name in names)
        result[field] = [values[original_names.index(name)] for name in names] if complete else []
        if not complete:
            unavailable.append(field)
    return result, {"topic": topic, "action" if action else "message": source,
                    "axes": axes, "unavailable_fields": unavailable}
