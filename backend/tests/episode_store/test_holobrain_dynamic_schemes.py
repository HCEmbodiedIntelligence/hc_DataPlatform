"""Tests for dynamic schema-driven HoloBrain export across X1L and non-X1 robots."""

import hashlib
import io
import json
from contextlib import contextmanager
from types import SimpleNamespace

import duckdb
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from mcap.writer import Writer
from PIL import Image

from hc_data_platform.capture_schemes.hc_tj import configuration as hc_tj_configuration
from hc_data_platform.continuous_recordings.joint_normalization import (
    HAND_BIN_FIELD,
    LEFT_HAND_FINGER_JOINTS,
    RIGHT_HAND_FINGER_JOINTS,
    X1_CAMERAS,
)
from hc_data_platform.continuous_recordings.mcap_contracts import McapProcessingConfig
from hc_data_platform.continuous_recordings.mcap_selection import select_mcap
from hc_data_platform.data_formats.lerobot_layout import DATA_PATH
from hc_data_platform.episode_store.export_formats import get_format
from hc_data_platform.episode_store.holobrain_export import write_dataset
from hc_data_platform.episode_store.holobrain_schema import resolve_holobrain_spec
from hc_data_platform.episode_store.holobrain_validation import validate
from hc_data_platform.episode_store.normalized_export import selected_source


def _jpeg_bytes(width=640, height=400, color=(40, 80, 120)):
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, "JPEG")
    return buf.getvalue()


def _depth_bytes(width=640, height=400, value=500):
    buf = io.BytesIO()
    Image.fromarray(np.full((height, width), value, dtype=np.uint16)).save(buf, "PNG")
    return buf.getvalue()


def _x1l_config_dict():
    body = [
        *[f"Joint{i}_R" for i in range(1, 8)],
        *[f"Joint{i}_L" for i in range(1, 8)],
        "JGJ_Joint",
        "QGJ_Joint",
        "YGJ_Joint",
        "QG_Joint",
    ]
    units = ["rad"] * len(body)
    right_hand_fields = [f"position.{n}" for n in (*RIGHT_HAND_FINGER_JOINTS, HAND_BIN_FIELD)]
    left_hand_fields = [f"position.{n}" for n in (*LEFT_HAND_FINGER_JOINTS, HAND_BIN_FIELD)]
    return {
        "collection_mode": "RGB",
        "time_source": "RGB_LOG_TIME",
        "primary_camera": X1_CAMERAS["head"]["color"],
        "cameras": [
            {"camera_id": "head", "topic": X1_CAMERAS["head"]["color"], "message_type": "sensor_msgs/msg/CompressedImage", "kind": "rgb", "required": True},
            {"camera_id": "head_depth", "topic": X1_CAMERAS["head"]["depth"], "message_type": "sensor_msgs/msg/CompressedImage", "kind": "depth", "required": True},
            {"camera_id": "left_wrist", "topic": X1_CAMERAS["left_wrist"]["color"], "message_type": "sensor_msgs/msg/CompressedImage", "kind": "rgb", "required": True},
            {"camera_id": "left_wrist_depth", "topic": X1_CAMERAS["left_wrist"]["depth"], "message_type": "sensor_msgs/msg/CompressedImage", "kind": "depth", "required": True},
            {"camera_id": "right_wrist", "topic": X1_CAMERAS["right_wrist"]["color"], "message_type": "sensor_msgs/msg/CompressedImage", "kind": "rgb", "required": True},
            {"camera_id": "right_wrist_depth", "topic": X1_CAMERAS["right_wrist"]["depth"], "message_type": "sensor_msgs/msg/CompressedImage", "kind": "depth", "required": True},
        ],
        "state_topic": "/observation/joint_states",
        "action_topic": "/action/joint_states",
        "state_joint_names": body,
        "state_joint_units": units,
        "action_joint_names": body,
        "action_joint_units": units,
        "normalization": None,
        "postprocessing_rules": {
            "version": 2,
            "rules": [
                {
                    "kind": "action_from_state",
                    "enabled": True,
                    "axes": [f"Joint{i}_L" for i in range(1, 8)],
                    "match": "at_or_after",
                }
            ],
        },
        "numeric_sources": {
            "action.hand.right": {
                "topic": "/action/right_hand/joint_states",
                "message_type": "sensor_msgs/msg/JointState",
                "fields": right_hand_fields,
            },
            "action.hand.left": {
                "topic": "/action/left_hand/joint_states",
                "message_type": "sensor_msgs/msg/JointState",
                "fields": left_hand_fields,
            },
        },
        "metadata_sources": {
            "head.camera_info": X1_CAMERAS["head"]["camera_info"],
            "head.extrinsics": X1_CAMERAS["head"]["extrinsics"],
            "left_wrist.camera_info": X1_CAMERAS["left_wrist"]["camera_info"],
            "left_wrist.extrinsics": X1_CAMERAS["left_wrist"]["extrinsics"],
            "right_wrist.camera_info": X1_CAMERAS["right_wrist"]["camera_info"],
            "right_wrist.extrinsics": X1_CAMERAS["right_wrist"]["extrinsics"],
        },
        "semantic_output": {
            "features": {
                "observation.state": {"role": "state", "names": body},
                "action": {"role": "action", "names": body},
                "action.hand.right": {"role": "numeric", "names": [*RIGHT_HAND_FINGER_JOINTS, HAND_BIN_FIELD]},
                "action.hand.left": {"role": "numeric", "names": [*LEFT_HAND_FINGER_JOINTS, HAND_BIN_FIELD]},
                "observation.images.head": {"role": "rgb"},
                "observation.images.head_depth": {"role": "depth"},
                "observation.images.left_wrist": {"role": "rgb"},
                "observation.images.left_wrist_depth": {"role": "depth"},
                "observation.images.right_wrist": {"role": "rgb"},
                "observation.images.right_wrist_depth": {"role": "depth"},
            }
        },
    }


def _cam_info(w, h):
    return {
        "height": h,
        "width": w,
        "distortion_model": "plumb_bob",
        "d": [0.0] * 5,
        "k": [400.0, 0.0, w / 2.0, 0.0, 401.0, h / 2.0, 0.0, 0.0, 1.0],
    }


def _extrinsics(child):
    return {
        "header": {"frame_id": "base_link"},
        "child_frame_id": child,
        "transform": {
            "translation": {"x": 0.1, "y": 0.2, "z": 0.3},
            "rotation": {"x": 0.0, "y": 0.0, "z": 0.0, "w": 1.0},
        },
    }


def _build_x1l_mcap(raw_path, n_frames=5):
    body = _x1l_config_dict()["state_joint_names"]
    stamps = [10**12 + i * 33_000_000 for i in range(n_frames)]
    topics = {
        "/observation/joint_states": "sensor_msgs/msg/JointState",
        "/action/joint_states": "sensor_msgs/msg/JointState",
        "/action/right_hand/joint_states": "sensor_msgs/msg/JointState",
        "/action/left_hand/joint_states": "sensor_msgs/msg/JointState",
        **{X1_CAMERAS[c]["color"]: "sensor_msgs/msg/CompressedImage" for c in ("head", "left_wrist", "right_wrist")},
        **{X1_CAMERAS[c]["depth"]: "sensor_msgs/msg/CompressedImage" for c in ("head", "left_wrist", "right_wrist")},
        **{X1_CAMERAS[c]["camera_info"]: "sensor_msgs/msg/CameraInfo" for c in ("head", "left_wrist", "right_wrist")},
        **{X1_CAMERAS[c]["extrinsics"]: "geometry_msgs/msg/TransformStamped" for c in ("head", "left_wrist", "right_wrist")},
    }
    head_rgb, head_d = _jpeg_bytes(640, 400), _depth_bytes(640, 400)
    wrist_rgb, wrist_d = _jpeg_bytes(640, 480, (80, 90, 100)), _depth_bytes(640, 480, 420)
    with raw_path.open("wb") as stream:
        w = Writer(stream)
        w.start(profile="ros2")
        ch = {t: w.register_channel(t, "json", w.register_schema(k, "jsonschema", b"{}")) for t, k in topics.items()}
        for i, stamp in enumerate(stamps):
            header = {"stamp": {"sec": stamp // 10**9, "nanosec": stamp % 10**9}, "frame_id": "base_link"}
            state_pos = [10.0 + i * 0.1 + j * 0.01 for j in range(len(body))]
            action_pos = [-5.0 + j * 0.01 for j in range(len(body))]
            w.add_message(ch["/observation/joint_states"], stamp, json.dumps({"header": header, "name": body, "position": state_pos, "velocity": [], "effort": []}).encode(), stamp, i)
            w.add_message(ch["/action/joint_states"], stamp, json.dumps({"header": header, "name": body, "position": action_pos, "velocity": [], "effort": []}).encode(), stamp, i)
            r_pos = [0.2] * len(RIGHT_HAND_FINGER_JOINTS) + [float(i % 2)]
            l_pos = [0.4] * len(LEFT_HAND_FINGER_JOINTS) + [float((i + 1) % 2)]
            w.add_message(ch["/action/right_hand/joint_states"], stamp, json.dumps({"header": header, "name": [*RIGHT_HAND_FINGER_JOINTS, HAND_BIN_FIELD], "position": r_pos, "velocity": [], "effort": []}).encode(), stamp, i)
            w.add_message(ch["/action/left_hand/joint_states"], stamp, json.dumps({"header": header, "name": [*LEFT_HAND_FINGER_JOINTS, HAND_BIN_FIELD], "position": l_pos, "velocity": [], "effort": []}).encode(), stamp, i)
            for cam in ("head", "left_wrist", "right_wrist"):
                w_px, h_px = (640, 400) if cam == "head" else (640, 480)
                rgb, dep = (head_rgb, head_d) if cam == "head" else (wrist_rgb, wrist_d)
                w.add_message(ch[X1_CAMERAS[cam]["color"]], stamp, json.dumps({"header": header, "format": "jpeg", "data": list(rgb)}).encode(), stamp, i)
                w.add_message(ch[X1_CAMERAS[cam]["depth"]], stamp, json.dumps({"header": header, "format": "16UC1; png", "data": list(dep)}).encode(), stamp, i)
                if i == 0:
                    w.add_message(ch[X1_CAMERAS[cam]["camera_info"]], stamp, json.dumps({"header": header, **_cam_info(w_px, h_px)}).encode(), stamp, i)
                w.add_message(ch[X1_CAMERAS[cam]["extrinsics"]], stamp, json.dumps({**_extrinsics(f"camera_{cam}"), "header": header}).encode(), stamp, i)
        w.finish()
    return stamps


def test_x1l_18dof_with_action_from_state_exports_16dof_holobrain_and_validates(tmp_path):
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    raw = raw_dir / "x1l.mcap"
    stamps = _build_x1l_mcap(raw, n_frames=5)

    cfg = McapProcessingConfig.model_validate(_x1l_config_dict())
    sel = raw_dir / "selected.mcap"
    evidence = select_mcap(raw, sel, cfg)
    assert evidence["format"] == "hc-selected-mcap/1"
    provenance = {"config": cfg.model_dump(mode="json"), "selected_mcap": evidence}

    pkg_dir = tmp_path / "pkg"
    (pkg_dir / DATA_PATH).parent.mkdir(parents=True)
    pq.write_table(
        pa.table({"source.timestamp_ns": stamps, "task_index": [0] * len(stamps), "hc.sample_valid": [True] * len(stamps)}),
        pkg_dir / DATA_PATH,
    )
    (pkg_dir / "meta").mkdir(parents=True)
    pq.write_table(pa.table({"task_index": [0], "task": ["pick box"]}), pkg_dir / "meta/tasks.parquet")

    sel_bytes = sel.read_bytes()
    audit_bytes = sel.with_suffix(".audit.json").read_bytes()
    objects = {
        "source/selected.mcap": [sel_bytes],
        "source/normalization.json": [audit_bytes],
    }
    source_doc = {
        "inventory": [
            {"relative_path": "source/selected.mcap", "object": {"key": "source/selected.mcap", "size": len(sel_bytes), "sha256": hashlib.sha256(sel_bytes).hexdigest()}},
            {"relative_path": "source/normalization.json", "object": {"key": "source/normalization.json", "size": len(audit_bytes), "sha256": hashlib.sha256(audit_bytes).hexdigest()}},
        ],
        "original_inventory": [],
        "mcap": provenance,
        "task": "pick box",
    }

    @contextmanager
    def open_file(rel):
        yield pkg_dir / rel

    package = SimpleNamespace(
        file=open_file,
        document=lambda key: source_doc if key == "hc/source.json" else {"fps": 30},
        manifest=SimpleNamespace(files=[SimpleNamespace(path=DATA_PATH), SimpleNamespace(path="meta/tasks.parquet")]),
        receipt=SimpleNamespace(data=SimpleNamespace(
            data_version_id="dv-x1l",
            package_prefix="packages/dv-x1l",
            model_dump=lambda mode="json": {"data_version_id": "dv-x1l", "package_prefix": "packages/dv-x1l"},
        )),
    )
    storage = SimpleNamespace(
        head=lambda key: SimpleNamespace(size=len(b"".join(objects[key]))) if key in objects else None,
        read_chunks=lambda key, chunk_size=1024**2: iter(objects[key]),
    )
    _, checked_prov = selected_source(package, holobrain=True, storage=storage)
    assert checked_prov["selected_mcap"]["format"] == "hc-selected-mcap/1"

    selected = SimpleNamespace(package=package, annotation_file=None, track=None, review_document=None)
    hb_out = tmp_path / "hb_out"
    manifest, _ = get_format("holobrain").writer(hb_out, [selected], storage=storage, modalities="rgbd", checkpoint=lambda: None)
    assert {f["path"] for f in manifest["files"]} == {"data-00000-of-00001.arrow", "dataset_info.json", "state.json", "meta_db.duckdb"}

    rows = pa.ipc.open_stream(str(hb_out / "data-00000-of-00001.arrow")).read_all().to_pylist()
    assert len(rows) == 5
    expected_names = [*[f"Joint{i}_R" for i in range(1, 8)], "right_gripper", *[f"Joint{i}_L" for i in range(1, 8)], "left_gripper"]
    for i, row in enumerate(rows):
        assert row["joints"]["names"] == expected_names
        assert row["actions"]["names"] == expected_names
        assert np.isclose(row["joints"]["position"]["data"][7], float(i % 2))
        assert np.isclose(row["joints"]["position"]["data"][15], float((i + 1) % 2))
        assert np.allclose(row["actions"]["position"]["data"][8:15], row["joints"]["position"]["data"][8:15])
        assert np.allclose(row["actions"]["position"]["data"][:7], [-5.0 + j * 0.01 for j in range(7)], atol=1e-5)

    ds_out = tmp_path / "ds_out"
    write_dataset(
        ds_out,
        [{"path": sel, "audit_path": sel.with_suffix(".audit.json"), "provenance": provenance, "task": "pick box"}],
        reference_report=True,
    )
    val = validate(ds_out)
    assert val["status"] == "PASSED"
    assert val["active_cameras"] == ["head", "left_wrist", "right_wrist"]
    assert val["frames"] == 5


def _build_generic_robot_source(tmp_path, *, cam_name="head", include_inline_grippers=False, omit_depth=False, validate_contract=True):
    right = [f"right_joint{i}" for i in range(1, 7)]
    left = [f"left_joint{i}" for i in range(1, 7)]
    joints = [*right, *left, "waist_yaw"]
    if include_inline_grippers:
        joints.extend(["right_gripper", "left_gripper"])
    units = ["rad"] * len(joints)
    cameras = [{"camera_id": cam_name, "topic": f"/{cam_name}/color/compressed", "message_type": "sensor_msgs/msg/CompressedImage", "kind": "rgb", "required": True}]
    meta_sources = {f"{cam_name}.camera_info": f"/{cam_name}/camera_info", f"{cam_name}.extrinsics": f"/{cam_name}/extrinsics"}
    if not omit_depth:
        cameras.append({"camera_id": f"{cam_name}_depth", "topic": f"/{cam_name}/depth/compressed", "message_type": "sensor_msgs/msg/CompressedImage", "kind": "depth", "required": True})

    raw_cfg = {
        "collection_mode": "RGB",
        "primary_camera": f"/{cam_name}/color/compressed",
        "cameras": cameras,
        "state_topic": "/robot/joint_states",
        "action_topic": "/robot/joint_commands",
        "state_joint_names": joints,
        "state_joint_units": units,
        "action_joint_names": joints,
        "action_joint_units": units,
        "normalization": None,
        "metadata_sources": meta_sources,
    }
    cfg = McapProcessingConfig.model_validate(raw_cfg) if validate_contract else SimpleNamespace(model_dump=lambda mode="json": raw_cfg)
    raw = tmp_path / "generic.mcap"
    sel = tmp_path / "selected_generic.mcap"
    rgb, dep = _jpeg_bytes(320, 240), _depth_bytes(320, 240, 777)
    stamps = [2 * 10**12 + i * 33_000_000 for i in range(4)]
    with raw.open("wb") as stream:
        w = Writer(stream)
        w.start(profile="ros2")
        ch = {
            "/robot/joint_states": w.register_channel("/robot/joint_states", "json", w.register_schema("sensor_msgs/msg/JointState", "jsonschema", b"{}")),
            "/robot/joint_commands": w.register_channel("/robot/joint_commands", "json", w.register_schema("sensor_msgs/msg/JointState", "jsonschema", b"{}")),
            f"/{cam_name}/color/compressed": w.register_channel(f"/{cam_name}/color/compressed", "json", w.register_schema("sensor_msgs/msg/CompressedImage", "jsonschema", b"{}")),
            f"/{cam_name}/camera_info": w.register_channel(f"/{cam_name}/camera_info", "json", w.register_schema("sensor_msgs/msg/CameraInfo", "jsonschema", b"{}")),
            f"/{cam_name}/extrinsics": w.register_channel(f"/{cam_name}/extrinsics", "json", w.register_schema("geometry_msgs/msg/TransformStamped", "jsonschema", b"{}")),
        }
        if not omit_depth:
            ch[f"/{cam_name}/depth/compressed"] = w.register_channel(f"/{cam_name}/depth/compressed", "json", w.register_schema("sensor_msgs/msg/CompressedImage", "jsonschema", b"{}"))
        for i, stamp in enumerate(stamps):
            header = {"stamp": {"sec": stamp // 10**9, "nanosec": stamp % 10**9}, "frame_id": "base"}
            w.add_message(ch["/robot/joint_states"], stamp, json.dumps({"header": header, "name": joints, "position": [0.1 * i + 0.01 * j for j in range(len(joints))], "velocity": [], "effort": []}).encode(), stamp, i)
            w.add_message(ch["/robot/joint_commands"], stamp, json.dumps({"header": header, "name": joints, "position": [0.5 + 0.1 * i + 0.01 * j for j in range(len(joints))], "velocity": [], "effort": []}).encode(), stamp, i)
            w.add_message(ch[f"/{cam_name}/color/compressed"], stamp, json.dumps({"header": header, "format": "jpeg", "data": list(rgb)}).encode(), stamp, i)
            if not omit_depth:
                w.add_message(ch[f"/{cam_name}/depth/compressed"], stamp, json.dumps({"header": header, "format": "16UC1; png", "data": list(dep)}).encode(), stamp, i)
            if i == 0:
                w.add_message(ch[f"/{cam_name}/camera_info"], stamp, json.dumps({"header": header, **_cam_info(320, 240)}).encode(), stamp, i)
            w.add_message(ch[f"/{cam_name}/extrinsics"], stamp, json.dumps({**_extrinsics(f"camera_{cam_name}"), "header": header}).encode(), stamp, i)
        w.finish()
    if omit_depth:
        return cfg, raw
    if not validate_contract:
        return {
            "path": raw,
            "provenance": {
                "config": raw_cfg,
                "selected_mcap": {
                    "format": "hc-selected-mcap/1",
                    "path": "source/selected.mcap",
                    "sha256": hashlib.sha256(raw.read_bytes()).hexdigest(),
                    "source_sha256": hashlib.sha256(raw.read_bytes()).hexdigest(),
                    "size_bytes": raw.stat().st_size,
                },
            },
            "task": "clean table",
        }
    evidence = select_mcap(raw, sel, cfg)
    return {"path": sel, "provenance": {"config": cfg.model_dump(mode="json"), "selected_mcap": evidence}, "task": "clean table"}


def test_generic_6dof_dual_arm_and_custom_non_head_camera(tmp_path):
    d_head, d_front = tmp_path / "d_head", tmp_path / "d_front"
    d_head.mkdir()
    d_front.mkdir()

    src_head = _build_generic_robot_source(d_head, cam_name="head", include_inline_grippers=False, validate_contract=True)
    out = d_head / "out_12dof"
    write_dataset(out, [src_head])
    val = validate(out)
    assert val["status"] == "PASSED"
    assert val["profile"] == "hc_tj_12dof_robo_orchard_0.1.0/v2"
    assert val["active_cameras"] == ["head"]
    assert val["frames"] == 4
    info = json.loads((out / "dataset_info.json").read_bytes())
    assert info["config_name"] == "12dof"
    with duckdb.connect(str(out / "meta_db.duckdb"), read_only=True) as db:
        assert db.execute('SELECT name FROM robot').fetchall() == [("hc_robot_12dof",)]
    rows = pa.ipc.open_stream(str(out / "data-00000-of-00001.arrow")).read_all().to_pylist()
    assert rows[0]["joints"]["names"] == [f"right_joint{i}" for i in range(1, 7)] + [f"left_joint{i}" for i in range(1, 7)]

    src_custom_cam = _build_generic_robot_source(d_front, cam_name="cam_front", include_inline_grippers=False, validate_contract=False)
    out_custom = d_front / "out_custom"
    write_dataset(out_custom, [src_custom_cam])
    val_custom = validate(out_custom)
    assert val_custom["status"] == "PASSED"
    assert val_custom["active_cameras"] == ["cam_front"]
    custom_info = json.loads((out_custom / "dataset_info.json").read_bytes())
    assert set(custom_info["features"]) >= {"cam_front", "cam_front_depth"}


def test_inline_grippers_keep_independent_state_and_action(tmp_path):
    src = _build_generic_robot_source(tmp_path, cam_name="head", include_inline_grippers=True, validate_contract=True)
    out = tmp_path / "out_14dof"
    write_dataset(out, [src])
    val = validate(out)
    assert val["status"] == "PASSED"
    assert val["profile"] == "hc_tj_14dof_robo_orchard_0.1.0/v2"
    rows = pa.ipc.open_stream(str(out / "data-00000-of-00001.arrow")).read_all().to_pylist()
    assert rows[0]["joints"]["names"] == [f"right_joint{i}" for i in range(1, 7)] + ["right_gripper"] + [f"left_joint{i}" for i in range(1, 7)] + ["left_gripper"]
    assert not np.isclose(rows[0]["joints"]["position"]["data"][6], rows[0]["actions"]["position"]["data"][6])


def test_dynamic_holobrain_rejections_and_mixed_layouts(tmp_path):
    cfg_no_depth, _ = _build_generic_robot_source(tmp_path, cam_name="head", omit_depth=True, validate_contract=True)
    with pytest.raises(ValueError, match="HOLOBRAIN_CALIBRATED_EVIDENCE_REQUIRED"):
        resolve_holobrain_spec(cfg_no_depth.model_dump(mode="json"))

    d1, d2 = tmp_path / "d1", tmp_path / "d2"
    d1.mkdir()
    d2.mkdir()
    _build_x1l_mcap(d1 / "x1l.mcap", n_frames=2)
    cfg_x1l = McapProcessingConfig.model_validate(_x1l_config_dict())
    ev1 = select_mcap(d1 / "x1l.mcap", d1 / "sel1.mcap", cfg_x1l)
    src_16 = {"path": d1 / "sel1.mcap", "audit_path": d1 / "sel1.audit.json", "provenance": {"config": cfg_x1l.model_dump(mode="json"), "selected_mcap": ev1}, "task": "pick"}
    src_12 = _build_generic_robot_source(d2, cam_name="head", include_inline_grippers=False, validate_contract=True)
    with pytest.raises(ValueError, match="HOLOBRAIN_JOINT_LAYOUT_MISMATCH"):
        write_dataset(tmp_path / "mixed_layout", [src_16, src_12])

    legacy_cfg, _ = hc_tj_configuration(clock_evidence="synthetic shared ROS time")
    legacy_dict = legacy_cfg.model_dump(mode="json")
    legacy_dict["normalization"]["camera_mode"] = "uncalibrated"
    with pytest.raises(ValueError, match="HOLOBRAIN_PROFILE_MISMATCH"):
        resolve_holobrain_spec(legacy_dict)

