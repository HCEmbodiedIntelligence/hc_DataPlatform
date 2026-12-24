"""Tests for legacy X1 MCAP normalization in mcap_collection_zip/16."""

from __future__ import annotations

import hashlib
import io
import json
import math
from types import SimpleNamespace

import numpy as np
import pytest
from mcap.reader import make_reader
from mcap.writer import Writer
from mcap_ros2._dynamic import serialize_dynamic
from mcap_ros2.decoder import DecoderFactory
from PIL import Image

from hc_data_platform.continuous_recordings.joint_normalization import JOINTS
from hc_data_platform.episode_store.committed_mcap import (
    _ROS_DEFINITIONS,
    write_x1_aligned_episodes,
)
from hc_data_platform.episode_store.export_formats import from_archive, get_format

LEGACY_CAL_JSON = json.dumps(
    {
        "schema": "hc_camera_calibration/v1",
        "camera": "eye",
        "resolution": {"color": {"width": 640, "height": 400}, "depth": {"width": 640, "height": 400}},
        "rgb": {
            "fx": 402.556,
            "fy": 403.045013,
            "cx": 315.034119,
            "cy": 191.828888,
            "distortion_order": ["k1", "k2", "p1", "p2", "k3"],
            "distortion_coefficients": [0.0111791259, -0.0383002833, -0.000515652762, -0.000721384247, 0.0149798468],
        },
    }
)

LEGACY_EXT_JSON = json.dumps(
    {
        "schema": "hc_robot_camera_extrinsics/v1",
        "common_frame": "zhi_Link",
        "transforms": [
            {
                "parent_frame": "zhi_Link",
                "child_frame": "camera_head",
                "translation_m": [0.11323, 0.100299, 0.62155],
                "rotation_xyzw": [-0.6123721767893035, 0.6123744261620395, -0.3535525403462187, 0.3535512416776083],
            }
        ],
    }
)


def _jpeg_bytes(w=64, h=40):
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (10, 20, 30)).save(buf, format="JPEG")
    return buf.getvalue()


def _png_depth_bytes(w=64, h=40):
    buf = io.BytesIO()
    Image.fromarray(np.full((h, w), 1000, dtype=np.uint16), mode="I;16").save(buf, format="PNG")
    return buf.getvalue()


def _write_legacy_x1_mcap(path):
    encoders = {k: serialize_dynamic(k, v)[k] for k, v in _ROS_DEFINITIONS.items()}
    names_19 = [*JOINTS, "head_1", "head_2"]
    rgb = _jpeg_bytes()
    depth = _png_depth_bytes()
    stamps = [1_700_000_000_000_000_000 + i * 33_333_333 for i in range(4)]
    waist_seq = [
        (0.0, 0.0, 0.0),
        (0.1, -0.05, 0.08),
        (0.2, -0.1, 0.15),
        (0.3, -0.15, 0.2),
    ]
    with path.open("wb") as out:
        w = Writer(out, enable_crcs=True, enable_data_crcs=True)
        w.start(profile="ros2", library="legacy-test")
        s_js = w.register_schema("sensor_msgs/msg/JointState", "ros2msg", _ROS_DEFINITIONS["sensor_msgs/msg/JointState"].encode())
        s_im = w.register_schema("sensor_msgs/msg/CompressedImage", "ros2msg", _ROS_DEFINITIONS["sensor_msgs/msg/CompressedImage"].encode())
        s_st = w.register_schema("std_msgs/msg/String", "ros2msg", _ROS_DEFINITIONS["std_msgs/msg/String"].encode())
        c_obs = w.register_channel("/observation/joint_states", "cdr", s_js)
        c_act = w.register_channel("/action/joint_states", "cdr", s_js)
        c_lh = w.register_channel("/action/left_hand/joint_states", "cdr", s_js)
        c_rh = w.register_channel("/action/right_hand/joint_states", "cdr", s_js)
        c_rgb = w.register_channel("/observation/cameras/head/color/compressed", "cdr", s_im)
        c_dep = w.register_channel("/observation/cameras/head/depth/compressed", "cdr", s_im)
        c_cal = w.register_channel("/observation/cameras/head/calibration", "cdr", s_st)
        c_ext = w.register_channel("/observation/cameras/head/extrinsics", "cdr", s_st)

        w.add_message(c_cal, stamps[0], encoders["std_msgs/msg/String"]({"data": LEGACY_CAL_JSON}), stamps[0], 0)
        w.add_message(c_ext, stamps[0], encoders["std_msgs/msg/String"]({"data": LEGACY_EXT_JSON}), stamps[0], 0)
        for i, (stamp, (l1, l2, zh)) in enumerate(zip(stamps, waist_seq, strict=True)):
            sec, ns = divmod(stamp, 10**9)
            hdr = {"stamp": {"sec": sec, "nanosec": ns}, "frame_id": ""}
            pos = [0.05 * j for j in range(14)] + [l1, l2, zh, 0.9, -0.9]
            vel = [0.1 * j for j in range(19)]
            eff = [0.2 * j for j in range(19)]
            w.add_message(c_obs, stamp, encoders["sensor_msgs/msg/JointState"]({"header": hdr, "name": names_19, "position": pos, "velocity": vel, "effort": eff}), stamp, i)
            w.add_message(c_act, stamp, encoders["sensor_msgs/msg/JointState"]({"header": hdr, "name": names_19, "position": pos, "velocity": [], "effort": []}), stamp, i)
            w.add_message(c_lh, stamp, encoders["sensor_msgs/msg/JointState"]({"header": hdr, "name": ["L_ban"], "position": [0.0], "velocity": [], "effort": []}), stamp, i)
            w.add_message(c_rh, stamp, encoders["sensor_msgs/msg/JointState"]({"header": hdr, "name": ["R_ban"], "position": [1.0], "velocity": [], "effort": []}), stamp, i)
            w.add_message(c_rgb, stamp, encoders["sensor_msgs/msg/CompressedImage"]({"header": {**hdr, "frame_id": "eye"}, "format": "jpeg", "data": rgb}), stamp, i)
            w.add_message(c_dep, stamp, encoders["sensor_msgs/msg/CompressedImage"]({"header": {**hdr, "frame_id": "eye"}, "format": "16UC1; png", "data": depth}), stamp, i)
        w.finish()
    return stamps


def _make_annotation_file(stamps):
    from hc_data_platform.annotation.subtasks import verify_snapshot

    _ = verify_snapshot
    doc = {
        "schema_version": "hc-annotation-revision/2",
        "episode_id": "ep-1",
        "data_version_id": "dv-1",
        "revision": 1,
        "episode_outcome": "success",
        "tag_schema": {
            "document": {
                "nodes": [
                    {"tag_id": "approach", "code": "approach", "display_name": "接近"},
                    {"tag_id": "grasp", "code": "grasp", "display_name": "抓取"},
                ]
            }
        },
        "tags": [
            {"annotation_id": "a1", "tag_id": "approach", "label": "接近", "start_step": 0, "end_step": 2, "path": ["approach"]},
            {"annotation_id": "a2", "tag_id": "grasp", "label": "抓取", "start_step": 2, "end_step": 4, "path": ["grasp"]},
        ],
    }
    raw = json.dumps(doc, ensure_ascii=False).encode("utf-8")
    return SimpleNamespace(
        file=SimpleNamespace(revision=1, content_sha256=hashlib.sha256(raw).hexdigest()),
        content=raw,
    )


def test_legacy_x1_normalizes_joints_camera_info_and_fk_extrinsics(tmp_path):
    assert get_format("mcap").archive == "mcap_collection_zip/16"
    assert get_format("mcap").writer.keywords["normalize_legacy_x1"] is True
    assert "normalize_legacy_x1" not in from_archive("mcap_collection_zip/15").writer.keywords

    src_mcap = tmp_path / "legacy_x1.mcap"
    stamps = _write_legacy_x1_mcap(src_mcap)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    kept = {
        stamp: {"segment": 0, "task": "抓取水瓶", "parent_frame_index": i, "end_ns": stamp + 33_333_333}
        for i, stamp in enumerate(stamps)
    }
    provenance = {
        "format": "native-mcap-recording/4",
        "config": {
            "state_joint_names": list(JOINTS),
            "action_joint_names": list(JOINTS),
            "semantic_output": {"features": {"observation.state": {"names": list(JOINTS)}, "action": {"names": list(JOINTS)}}},
        },
        "selected_mcap": {"source_sha256": "a" * 64},
    }
    data_ref = SimpleNamespace(model_dump=lambda mode="json": {"episode_id": "ep-1"})
    pkg = SimpleNamespace(receipt=SimpleNamespace(data=data_ref))
    selected = SimpleNamespace(package=pkg, annotation_file=None, track=None)
    members = []
    write_x1_aligned_episodes(
        out_dir,
        members,
        selected,
        provenance,
        SimpleNamespace(object=SimpleNamespace(sha256="b" * 64)),
        src_mcap,
        kept,
        {"episode_outcome": "success"},
        lambda: None,
        legacy_sync=False,
        split_annotations=False,
        normalize_legacy_x1=True,
    )
    assert len(members) == 1
    out_mcap = out_dir / members[0]["path"]
    with out_mcap.open("rb") as f:
        r = make_reader(f, decoder_factories=[DecoderFactory()])
        s = r.get_summary()
        schemas = {ch.topic: s.schemas[ch.schema_id].name for ch in s.channels.values()}
        assert "/observation/cameras/head/calibration" not in schemas
        assert schemas["/observation/cameras/head/camera_info"] == "sensor_msgs/msg/CameraInfo"
        assert schemas["/observation/cameras/head/extrinsics"] == "geometry_msgs/msg/TransformStamped"
        obs_msgs = list(r.iter_decoded_messages(topics=["/observation/joint_states"]))
        act_msgs = list(r.iter_decoded_messages(topics=["/action/joint_states"]))
        ci_msgs = list(r.iter_decoded_messages(topics=["/observation/cameras/head/camera_info"]))
        ext_msgs = list(r.iter_decoded_messages(topics=["/observation/cameras/head/extrinsics"]))

    assert len(obs_msgs) == 4
    assert len(act_msgs) == 4
    assert len(ci_msgs) == 4
    assert len(ext_msgs) == 4
    for m in obs_msgs:
        names = list(m.decoded_message.name)
        assert names == list(JOINTS)
        assert "head_1" not in names and "head_2" not in names
        assert len(m.decoded_message.velocity) == 17
        assert len(m.decoded_message.effort) == 17
    for m in act_msgs:
        assert list(m.decoded_message.name) == list(JOINTS)

    ci0 = ci_msgs[0].decoded_message
    assert ci0.width == 640 and ci0.height == 400
    assert ci0.distortion_model == "plumb_bob"
    assert ci0.k[0] == pytest.approx(402.556)
    assert ci0.k[2] == pytest.approx(315.034119)
    assert ci0.k[4] == pytest.approx(403.045013)
    assert ci0.k[5] == pytest.approx(191.828888)
    assert len(ci0.d) == 5

    # Frame 0 has waist (0, 0, 0) -> exact known translation sum.
    ext0 = ext_msgs[0].decoded_message
    assert ext0.header.frame_id == "base_link"
    assert ext0.child_frame_id == "camera_head"
    assert ext0.transform.translation.x == pytest.approx(0.2649426, abs=1e-6)
    assert ext0.transform.translation.y == pytest.approx(0.02134989, abs=1e-6)
    assert ext0.transform.translation.z == pytest.approx(1.69238, abs=1e-6)
    q0 = ext0.transform.rotation
    assert math.sqrt(q0.x**2 + q0.y**2 + q0.z**2 + q0.w**2) == pytest.approx(1.0, abs=1e-6)

    # Frame 3 has non-zero waist -> FK pose changes dynamically.
    ext3 = ext_msgs[3].decoded_message
    assert abs(ext3.transform.translation.x - ext0.transform.translation.x) > 1e-3
    assert abs(ext3.transform.translation.z - ext0.transform.translation.z) > 1e-3


def test_legacy_x1_with_annotations_keeps_single_mcap_and_writes_stage_topics(tmp_path, monkeypatch):
    import hc_data_platform.annotation.subtasks as subtasks

    src_mcap = tmp_path / "legacy_x1_ann.mcap"
    stamps = _write_legacy_x1_mcap(src_mcap)
    out_dir = tmp_path / "out_ann"
    out_dir.mkdir()
    kept = {
        stamp: {"segment": 0, "task": "抓取水瓶", "parent_frame_index": i, "end_ns": stamp + 33_333_333}
        for i, stamp in enumerate(stamps)
    }
    provenance = {
        "format": "native-mcap-recording/4",
        "config": {"state_joint_names": list(JOINTS), "action_joint_names": list(JOINTS)},
        "selected_mcap": {"source_sha256": "a" * 64},
    }
    fake_saved = SimpleNamespace(
        episode_outcome="success",
        tags=[
            SimpleNamespace(annotation_id="a1", tag_id="approach", label="接近", start_step=0, end_step=2),
            SimpleNamespace(annotation_id="a2", tag_id="grasp", label="抓取", start_step=2, end_step=4),
        ],
    )
    monkeypatch.setattr(subtasks, "verify_snapshot", lambda doc, data: fake_saved)
    data_ref = SimpleNamespace(model_dump=lambda mode="json": {"episode_id": "ep-1"})
    selected = SimpleNamespace(
        package=SimpleNamespace(receipt=SimpleNamespace(data=data_ref)),
        annotation_file=_make_annotation_file(stamps),
        track=None,
    )
    members = []
    write_x1_aligned_episodes(
        out_dir,
        members,
        selected,
        provenance,
        SimpleNamespace(object=SimpleNamespace(sha256="b" * 64)),
        src_mcap,
        kept,
        {"episode_outcome": "success"},
        lambda: None,
        legacy_sync=False,
        split_annotations=False,
        normalize_legacy_x1=True,
    )
    assert len(members) == 1
    out_mcap = out_dir / members[0]["path"]
    with out_mcap.open("rb") as f:
        r = make_reader(f, decoder_factories=[DecoderFactory()])
        meta = {m.name: json.loads(m.metadata["document"]) for m in r.iter_metadata()}
        info = list(r.iter_decoded_messages(topics=["/annotation/info"]))
        stages = list(r.iter_decoded_messages(topics=["/annotation/stage"]))
        ext_msgs = list(r.iter_decoded_messages(topics=["/observation/cameras/head/extrinsics"]))
        ci_msgs = list(r.iter_decoded_messages(topics=["/observation/cameras/head/camera_info"]))
        obs_msgs = list(r.iter_decoded_messages(topics=["/observation/joint_states"]))

    assert len(obs_msgs) == len(ci_msgs) == len(ext_msgs) == len(stages) == 4
    assert len(info) == 1
    assert [m.decoded_message.data for m in stages] == [1, 1, 2, 2]
    assert meta["hc.annotations"]["format"] == "hc-mcap-annotations/2"
    assert meta["hc.annotations"]["stage_map"] == {"0": "未标注", "1": "接近", "2": "抓取"}
    assert stages[0].channel.metadata == meta["hc.annotations"]["stage_map"]
    assert all(list(m.decoded_message.name) == list(JOINTS) for m in obs_msgs)
