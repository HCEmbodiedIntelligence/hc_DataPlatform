"""RoboOrchard 0.1.0 storage contract, checked against official feature types."""

import hashlib
import io
import json
import re
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pyarrow as pa

from hc_data_platform.continuous_recordings.joint_normalization import (
    HAND_BIN_FIELD,
    HAND_SOURCE_FIELD,
    HANDS,
    HOLOBRAIN_JOINTS,
    X1_CAMERAS,
    get_field,
)
from hc_data_platform.data_formats.baselines import DEFAULT_ANCHOR_CAMERA

# Historical archives append the three waist axes after both arm/hand groups.
JOINT_LAYOUTS = {"16dof": HOLOBRAIN_JOINTS[:16], "19dof": HOLOBRAIN_JOINTS}
CONTRACT = json.loads(Path(__file__).with_name("holobrain_contract.json").read_text())
METADATA_FEATURES = {k: v for k, v in CONTRACT["features"].items() if v.get("_type") == "Value"}

# Generic non-arm and end-effector axis tokens shared across dual-arm robots.
GENERIC_EXCLUDED_AXIS_TOKENS = frozenset({
    "leg", "head", "neck", "waist", "torso", "spine", "trunk",
    "wheel", "base", "chassis",
    "thumb", "index", "middle", "ring", "pinky", "finger",
})
GENERIC_GRIPPER_AXIS_TOKENS = frozenset({"gripper", "jaw", "claw"})

# Legacy HC-TJ / X1 Chinese pinyin abbreviations (isolated to fallback heuristic when
# capture_scheme does not provide explicit axis_roles).
HC_TJ_LEGACY_PINYIN_EXCLUDED_TOKENS = frozenset({"zhi", "jgj", "qgj", "ygj", "qg"})
HC_TJ_LEGACY_PINYIN_GRIPPER_TOKENS = frozenset({"ban"})

HC_TJ_EXCLUDED_AXIS_TOKENS = GENERIC_EXCLUDED_AXIS_TOKENS | HC_TJ_LEGACY_PINYIN_EXCLUDED_TOKENS
HC_TJ_GRIPPER_AXIS_TOKENS = GENERIC_GRIPPER_AXIS_TOKENS | HC_TJ_LEGACY_PINYIN_GRIPPER_TOKENS

# Backward-compatible aliases
_EXCLUDED_AXIS_TOKENS = HC_TJ_EXCLUDED_AXIS_TOKENS
_GRIPPER_AXIS_TOKENS = HC_TJ_GRIPPER_AXIS_TOKENS

_EXPLICIT_RIGHT_ARM_ROLES = frozenset({"right_arm", "arm_right"})
_EXPLICIT_LEFT_ARM_ROLES = frozenset({"left_arm", "arm_left"})
_EXPLICIT_RIGHT_GRIPPER_ROLES = frozenset({"right_gripper", "gripper_right", "right_hand"})
_EXPLICIT_LEFT_GRIPPER_ROLES = frozenset({"left_gripper", "gripper_left", "left_hand"})
_EXPLICIT_INCLUDE_ROLES = frozenset({"arm", "include", "export"})
_EXPLICIT_EXCLUDE_ROLES = frozenset({
    "exclude", "excluded", "base", "waist", "torso", "leg", "head", "neck",
    "wheel", "chassis", "finger",
})


@dataclass(frozen=True)
class HoloBrainSpec:
    config_name: str
    joint_names: tuple[str, ...]
    body_joints: tuple[str, ...]
    state_topic: str
    action_topic: str
    hand_sources: dict[str, tuple[str, tuple[str, ...]]]
    hand_proxy_indices: tuple[int, ...]
    camera_specs: dict[str, dict[str, str]]
    anchor_camera: str
    is_legacy_x1: bool
    robot_name: str


def _tokenize_axis_name(name: str) -> list[str]:
    normalized = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name)
    return [tok.lower() for tok in re.split(r"[_\-./]+", normalized) if tok]


def _extract_explicit_axis_roles(cfg: dict) -> dict[str, str]:
    """Collect explicit axis role declarations (highest precedence over legacy name heuristics)."""
    semantic = cfg.get("semantic_output") or {}
    semantic_features = semantic.get("features") or {}
    sources = (
        cfg.get("axis_roles"),
        cfg.get("joint_roles"),
        semantic.get("axis_roles"),
        semantic.get("joint_roles"),
        (semantic_features.get("action") or {}).get("axis_roles"),
        (semantic_features.get("observation.state") or {}).get("axis_roles"),
    )
    roles: dict[str, str] = {}
    for mapping in sources:
        if not isinstance(mapping, dict):
            continue
        for axis, role in mapping.items():
            if isinstance(axis, str) and isinstance(role, str) and axis not in roles:
                roles[axis] = role.strip().lower()
    return roles


def _classify_dual_arm_axes(
    body_names,
    *,
    axis_roles: dict[str, str] | None = None,
) -> tuple[list[str], list[str], list[str], list[str], list[str]]:
    right_arm: list[str] = []
    left_arm: list[str] = []
    inline_right: list[str] = []
    inline_left: list[str] = []
    non_excluded: list[str] = []
    explicit_roles = axis_roles or {}
    for axis in body_names:
        tokens = _tokenize_axis_name(axis)
        if axis in explicit_roles:
            role = explicit_roles[axis]
            if role in _EXPLICIT_EXCLUDE_ROLES:
                continue
            if role in _EXPLICIT_RIGHT_ARM_ROLES:
                non_excluded.append(axis)
                right_arm.append(axis)
                continue
            if role in _EXPLICIT_LEFT_ARM_ROLES:
                non_excluded.append(axis)
                left_arm.append(axis)
                continue
            if role in _EXPLICIT_RIGHT_GRIPPER_ROLES:
                non_excluded.append(axis)
                inline_right.append(axis)
                continue
            if role in _EXPLICIT_LEFT_GRIPPER_ROLES:
                non_excluded.append(axis)
                inline_left.append(axis)
                continue
            if role in _EXPLICIT_INCLUDE_ROLES:
                non_excluded.append(axis)
                is_right = bool(tokens) and ("right" in tokens or tokens[0] == "r" or tokens[-1] == "r")
                is_left = bool(tokens) and ("left" in tokens or tokens[0] == "l" or tokens[-1] == "l")
                if is_right and not is_left:
                    right_arm.append(axis)
                elif is_left and not is_right:
                    left_arm.append(axis)
                continue
            raise ValueError(f"HOLOBRAIN_AXIS_ROLE_INVALID: axis={axis!r} role={role!r}")

        if not tokens or any(tok in HC_TJ_EXCLUDED_AXIS_TOKENS for tok in tokens):
            continue
        non_excluded.append(axis)
        is_right = "right" in tokens or tokens[0] == "r" or tokens[-1] == "r"
        is_left = "left" in tokens or tokens[0] == "l" or tokens[-1] == "l"
        is_gripper = any(tok in HC_TJ_GRIPPER_AXIS_TOKENS for tok in tokens)
        if is_right and not is_left:
            (inline_right if is_gripper else right_arm).append(axis)
        elif is_left and not is_right:
            (inline_left if is_gripper else left_arm).append(axis)
    return right_arm, left_arm, inline_right, inline_left, non_excluded


def _preferred_hand_fields(fields) -> tuple[str, ...]:
    candidates = [HAND_SOURCE_FIELD, HAND_BIN_FIELD]
    plain = [
        f[len("position."):] if f.startswith("position.") else f
        for f in (fields or ())
    ]
    if len(plain) == 1:
        candidates.append(plain[0])
        return tuple(dict.fromkeys(candidates))
    non_finger = [
        name for name in plain
        if name not in candidates and not any(
            tok in HC_TJ_EXCLUDED_AXIS_TOKENS for tok in _tokenize_axis_name(name)
        )
    ]
    for extra in non_finger:
        candidates.append(extra)
    return tuple(dict.fromkeys(candidates))


def _resolve_camera_specs(cfg: dict, *, legacy_x1: bool) -> tuple[dict[str, dict[str, str]], str]:
    raw_cameras = cfg.get("cameras") or ()
    meta = cfg.get("metadata_sources") or {}
    primary_topic = cfg.get("primary_camera")

    partial_specs: dict[str, dict[str, str]] = {}
    for entry in raw_cameras:
        cam_id = get_field(entry, "camera_id", None)
        topic = get_field(entry, "topic", None)
        kind = get_field(entry, "kind", "rgb")
        if not cam_id or not topic:
            continue
        if kind == "depth" or cam_id.endswith("_depth"):
            base_id = cam_id[:-len("_depth")] if cam_id.endswith("_depth") else cam_id
            partial_specs.setdefault(base_id, {})["depth"] = topic
        else:
            partial_specs.setdefault(cam_id, {})["color"] = topic

    for cam_id, roles in partial_specs.items():
        cam_info = meta.get(f"{cam_id}.camera_info") or meta.get(f"{cam_id}.calibration")
        extrinsics = meta.get(f"{cam_id}.extrinsics")
        if cam_info:
            roles["camera_info"] = cam_info
        if extrinsics:
            roles["extrinsics"] = extrinsics

    if legacy_x1 and not partial_specs:
        partial_specs = {cam: dict(roles) for cam, roles in X1_CAMERAS.items()}

    calibrated = {
        cam_id: dict(roles)
        for cam_id, roles in partial_specs.items()
        if {"color", "depth", "camera_info", "extrinsics"} <= roles.keys()
    }
    if not calibrated:
        raise ValueError(
            "HOLOBRAIN_CALIBRATED_EVIDENCE_REQUIRED: requires at least one calibrated RGB-D camera with camera_info and extrinsics"
        )

    anchor = None
    if primary_topic:
        for cam_id, roles in calibrated.items():
            if roles["color"] == primary_topic:
                anchor = cam_id
                break
    if anchor is None:
        anchor = (
            DEFAULT_ANCHOR_CAMERA if DEFAULT_ANCHOR_CAMERA in calibrated else next(iter(calibrated))
        )

    ordered = {anchor: calibrated[anchor]}
    for cam_id, roles in calibrated.items():
        if cam_id != anchor:
            ordered[cam_id] = roles
    return ordered, anchor


def resolve_holobrain_spec(cfg: dict, *, config_name: str | None = None) -> HoloBrainSpec:
    """Resolve HoloBrain joint layout, hand topics, and calibrated cameras from frozen scheme config."""
    cfg = cfg or {}
    norm = cfg.get("normalization")
    state_topic = cfg.get("state_topic") or "/observation/joint_states"
    action_topic = cfg.get("action_topic") or "/action/joint_states"
    numeric_sources = cfg.get("numeric_sources") or {}

    if norm is not None:
        if norm.get("profile") != "hc_tj_17dof/v1" or norm.get("camera_mode") not in {"calibrated", "legacy_reference"}:
            raise ValueError("HOLOBRAIN_PROFILE_MISMATCH")
        effective_config = config_name or "16dof"
        if effective_config not in JOINT_LAYOUTS:
            raise ValueError("HOLOBRAIN_PROFILE_MISMATCH")
        joint_names = tuple(JOINT_LAYOUTS[effective_config])
        hand_sources: dict[str, tuple[str, tuple[str, ...]]] = {}
        for side, output_joint in (("right", "right_gripper"), ("left", "left_gripper")):
            mapping = numeric_sources.get(f"action.hand.{side}")
            if mapping is not None:
                topic = get_field(mapping, "topic")
                preferred = _preferred_hand_fields(get_field(mapping, "fields", ()))
            else:
                topic = next((t for t, j in HANDS.items() if j == output_joint))
                preferred = (HAND_SOURCE_FIELD, HAND_BIN_FIELD)
            hand_sources[output_joint] = (topic, preferred)
        hand_proxy_indices = tuple(i for i, name in enumerate(joint_names) if name in hand_sources)
        body_joints = tuple(name for name in joint_names if name not in hand_sources)
        camera_specs, anchor = _resolve_camera_specs(cfg, legacy_x1=True)
        return HoloBrainSpec(
            config_name=effective_config,
            joint_names=joint_names,
            body_joints=body_joints,
            state_topic=state_topic,
            action_topic=action_topic,
            hand_sources=hand_sources,
            hand_proxy_indices=hand_proxy_indices,
            camera_specs=camera_specs,
            anchor_camera=anchor,
            is_legacy_x1=True,
            robot_name=f"hc_tj_{effective_config}",
        )

    semantic_features = (cfg.get("semantic_output") or {}).get("features") or {}
    state_names = tuple(
        cfg.get("state_joint_names")
        or cfg.get("joint_names")
        or (semantic_features.get("observation.state") or {}).get("names")
        or ()
    )
    action_names = tuple(
        cfg.get("action_joint_names")
        or cfg.get("joint_names")
        or (semantic_features.get("action") or {}).get("names")
        or ()
    )
    if action_names and state_names:
        state_set = set(state_names)
        common_body = [n for n in action_names if n in state_set]
    else:
        common_body = list(action_names or state_names)
    if not common_body:
        raise ValueError("HOLOBRAIN_PROFILE_MISMATCH: missing state/action joint names")

    hand_sources = {}
    for side, output_joint in (("right", "right_gripper"), ("left", "left_gripper")):
        mapping = numeric_sources.get(f"action.hand.{side}")
        if mapping is not None:
            topic = get_field(mapping, "topic", None)
            if topic:
                preferred = _preferred_hand_fields(get_field(mapping, "fields", ()))
                hand_sources[output_joint] = (topic, preferred)

    axis_roles = _extract_explicit_axis_roles(cfg)
    right_arm, left_arm, inline_r, inline_l, non_excluded = _classify_dual_arm_axes(
        common_body, axis_roles=axis_roles
    )
    if right_arm or left_arm:
        ordered_joints: list[str] = []
        ordered_joints.extend(right_arm)
        if "right_gripper" in hand_sources:
            ordered_joints.append("right_gripper")
        elif inline_r:
            ordered_joints.append(inline_r[0])
        ordered_joints.extend(left_arm)
        if "left_gripper" in hand_sources:
            ordered_joints.append("left_gripper")
        elif inline_l:
            ordered_joints.append(inline_l[0])
    else:
        ordered_joints = list(non_excluded or common_body)
        ordered_joints.extend(hand_sources.keys())

    if not ordered_joints:
        raise ValueError("HOLOBRAIN_PROFILE_MISMATCH: no exportable arm/gripper joints")

    joint_names = tuple(ordered_joints)
    effective_config = f"{len(joint_names)}dof"
    if config_name is not None and config_name != effective_config:
        if config_name in JOINT_LAYOUTS and joint_names == JOINT_LAYOUTS[config_name]:
            effective_config = config_name
        else:
            raise ValueError("HOLOBRAIN_PROFILE_MISMATCH")

    hand_proxy_indices = tuple(i for i, name in enumerate(joint_names) if name in hand_sources)
    body_joints = tuple(name for name in joint_names if name not in hand_sources)
    camera_specs, anchor = _resolve_camera_specs(cfg, legacy_x1=False)
    robot_name = (
        f"hc_tj_{effective_config}"
        if effective_config in JOINT_LAYOUTS and joint_names == tuple(JOINT_LAYOUTS[effective_config])
        else f"hc_robot_{effective_config}"
    )
    return HoloBrainSpec(
        config_name=effective_config,
        joint_names=joint_names,
        body_joints=body_joints,
        state_topic=state_topic,
        action_topic=action_topic,
        hand_sources=hand_sources,
        hand_proxy_indices=hand_proxy_indices,
        camera_specs=camera_specs,
        anchor_camera=anchor,
        is_legacy_x1=False,
        robot_name=robot_name,
    )


def camera_columns(active_cameras=(DEFAULT_ANCHOR_CAMERA,)):
    return [col for cam in active_cameras for col in (cam, f"{cam}_depth")]


def features_for(active_cameras=(DEFAULT_ANCHOR_CAMERA,)):
    features = {
        "joints": {"_type": "BatchJointsStateFeature"},
        "actions": {"_type": "BatchJointsStateFeature"},
    }
    for col in camera_columns(active_cameras):
        features[col] = {"_type": "BatchCameraDataEncodedFeature"}
    features.update(METADATA_FEATURES)
    return features


FEATURES = features_for((DEFAULT_ANCHOR_CAMERA,))


def profile_name(config_name):
    return f"hc_tj_{config_name}_robo_orchard_0.1.0/v2"


def schema(active_cameras=(DEFAULT_ANCHOR_CAMERA,)):
    tensor = pa.struct([("data", pa.list_(pa.float32())), ("shape", pa.list_(pa.int32()))])
    times = pa.list_(pa.int64())
    joint = pa.struct([(f, tensor) for f in ("position", "velocity", "effort")] +
                      [("names", pa.list_(pa.string())), ("timestamps", times)])
    pose = pa.struct([("xyz", tensor), ("quat", tensor), ("timestamps", times),
                      ("parent_frame_id", pa.string()), ("child_frame_id", pa.string())])
    camera = pa.struct([
        ("topic", pa.string()), ("frame_id", pa.string()), ("image_shape", pa.list_(pa.int32())),
        ("intrinsic_matrices", tensor), ("transform_matrices", tensor),
        ("distortion", pa.struct([("model", pa.string()), ("coefficients", tensor)])),
        ("pose", pose), ("sensor_data", pa.list_(pa.binary())), ("format", pa.string()),
        ("timestamps", times),
    ])
    cam_cols = camera_columns(active_cameras)
    features = features_for(active_cameras)
    return pa.schema(
        [("joints", joint), ("actions", joint)]
        + [(col, camera) for col in cam_cols]
        + [(key, pa.int64()) for key in METADATA_FEATURES],
        metadata={b"huggingface": json.dumps({"info": {"features": features}}).encode()},
    )


def tensor(values, shape):
    a = np.asarray(values, dtype=np.float32)
    if a.size != int(np.prod(shape)) or not np.isfinite(a).all():
        raise ValueError("HOLOBRAIN_TENSOR_INVALID")
    return {"data": a.reshape(-1).tolist(), "shape": shape}


def create_database(path, robot, tasks, episodes):
    import duckdb

    db = duckdb.connect(str(path), config={"storage_compatibility_version": "v1.0.0"})
    try:
        tables = {row[0]: row for row in CONTRACT["database"]["table_info"]}
        for name in ("robot", "task", "instruction", "episode", "table_info"):
            # SQLAlchemy's unquoted portable DDL needs the reserved DuckDB identifier quoted.
            import re
            db.execute(re.sub(r"\bindex\b", '"index"', tables[name][3]))
        for _, statement in CONTRACT["database"]["indexes"]:
            db.execute(statement)
        for row in tables.values():
            db.execute("INSERT INTO table_info VALUES (?,?,?,?)", row)
        robot_content = {"name": robot, "content": None, "content_format": None}
        robot_hash = hashlib.md5(json.dumps(robot_content, sort_keys=True).encode()).digest()
        db.execute("INSERT INTO robot VALUES (0,?,NULL,NULL,?)", [robot, robot_hash])
        for index, task in enumerate(tasks):
            # Official Task 0.0.2 canonical content includes normalized info.
            task_content = {"name": task, "description": task, "info": None}
            md5 = hashlib.md5(json.dumps(task_content, sort_keys=True).encode()).digest()
            db.execute("INSERT INTO task VALUES (?,?,?,NULL,?)", [index, task, task, md5])
            content = {"description": task}
            md5 = hashlib.md5((task + json.dumps(content, sort_keys=True)).encode()).digest()
            db.execute("INSERT INTO instruction VALUES (?,?,?,?)", [index, task, json.dumps(content), md5])
        for episode in episodes:
            db.execute("INSERT INTO episode VALUES (?,0,?,NULL,?,?,?,NULL,?)", [
                episode["index"], episode["task_index"], episode["begin"], episode["frames"],
                episode["truncated"],
                json.dumps(episode["info"], ensure_ascii=False),
            ])
        db.execute("CHECKPOINT")
    finally:
        db.close()


def image_bytes(value, *, depth: bool, expected_size=None) -> bytes:
    """Validate and extract JPEG RGB or 16-bit PNG depth payload bytes."""
    from PIL import Image

    body = bytes(get_field(value, "data", b""))
    with Image.open(io.BytesIO(body)) as image:
        image.load()
        if expected_size is not None and image.size != tuple(expected_size):
            raise ValueError(
                "HOLOBRAIN_IMAGE_PROFILE_MISMATCH: "
                f"expected {tuple(expected_size)} JPEG / uint16 PNG, got {image.size}"
            )
        if image.size[0] <= 0 or image.size[1] <= 0 or image.format != ("PNG" if depth else "JPEG"):
            raise ValueError("HOLOBRAIN_IMAGE_PROFILE_MISMATCH: requires JPEG / uint16 PNG")
        if depth and (np.asarray(image).dtype != np.uint16 or len(image.getbands()) != 1):
            raise ValueError("HOLOBRAIN_DEPTH_DTYPE_INVALID: requires uint16")
        if not depth and image.mode != "RGB":
            raise ValueError("HOLOBRAIN_RGB_MODE_INVALID")
    return body
