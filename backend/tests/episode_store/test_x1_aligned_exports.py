"""End-to-end X1 14-topic & 22-topic aligned MCAP and HoloBrain exporter tests."""

import copy
import hashlib
import io
import json
from contextlib import contextmanager
from types import SimpleNamespace

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from mcap.reader import make_reader
from mcap.writer import Writer
from mcap_ros2._dynamic import serialize_dynamic
from mcap_ros2.decoder import DecoderFactory
from PIL import Image

from hc_data_platform.capture_schemes.hc_tj import configuration
from hc_data_platform.continuous_recordings.joint_normalization import (
    HAND_BIN_FIELD,
    HAND_SOURCE_FIELD,
    HANDS,
    JOINTS,
    X1_AUX_TOPICS,
    X1_CAMERA_NAMES,
    X1_CAMERAS,
)
from hc_data_platform.continuous_recordings.mcap_selection import select_mcap
from hc_data_platform.data_formats.lerobot_layout import DATA_PATH
from hc_data_platform.episode_store.committed_mcap import _ROS_DEFINITIONS
from hc_data_platform.episode_store.export_formats import get_format
from hc_data_platform.episode_store.holobrain.validation import validate
from hc_data_platform.episode_store.holobrain_export import (
    write_collection as write_holobrain_collection,
)
from hc_data_platform.episode_store.holobrain_export import write_dataset
from hc_data_platform.episode_store.models import canonical, digest
from hc_data_platform.episode_store.x1_aligned import detect_active_cameras
from tests.annotation.test_subtasks import snapshot  # noqa: F401


def _jpeg_bytes(width, height, color):
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, "JPEG")
    return buf.getvalue()


def _depth_bytes(width, height, value):
    buf = io.BytesIO()
    Image.fromarray(np.full((height, width), value, dtype=np.uint16)).save(buf, "PNG")
    return buf.getvalue()


def _camera_info_msg(stamp, cam):
    w, h = (640, 400) if cam == "head" else (640, 480)
    sec, ns = divmod(stamp, 10**9)
    return {
        "header": {"stamp": {"sec": sec, "nanosec": ns}, "frame_id": f"{cam}_color_optical_frame"},
        "height": h,
        "width": w,
        "distortion_model": "plumb_bob",
        "d": [0.01, -0.02, 0.0, 0.0, 0.0],
        "k": [500.0, 0.0, w / 2.0, 0.0, 501.0, h / 2.0, 0.0, 0.0, 1.0],
        "r": [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0],
        "p": [500.0, 0.0, w / 2.0, 0.0, 0.0, 501.0, h / 2.0, 0.0, 0.0, 0.0, 1.0, 0.0],
        "binning_x": 0,
        "binning_y": 0,
        "roi": {"x_offset": 0, "y_offset": 0, "height": 0, "width": 0, "do_rectify": False},
    }


def _build_x1_raw_mcap(raw_path, *, wrist_cameras=False, n_frames=5):
    cameras = X1_CAMERA_NAMES if wrist_cameras else ("head",)
    t0 = 10**12
    frame_stamps = [t0 + i * 33_333_333 for i in range(n_frames)]
    tf_stamps = [t0 + j * 10_000_000 for j in range(n_frames * 4)]

    topic_kinds = {
        "/observation/joint_states": "sensor_msgs/msg/JointState",
        "/action/joint_states": "sensor_msgs/msg/JointState",
        **{t: "sensor_msgs/msg/JointState" for t in HANDS},
        **{t: "geometry_msgs/msg/TwistStamped" if "twist" in t else "geometry_msgs/msg/PoseStamped" for t in X1_AUX_TOPICS},
    }
    for cam in cameras:
        topic_kinds[X1_CAMERAS[cam]["color"]] = "sensor_msgs/msg/CompressedImage"
        topic_kinds[X1_CAMERAS[cam]["depth"]] = "sensor_msgs/msg/CompressedImage"
        topic_kinds[X1_CAMERAS[cam]["camera_info"]] = "sensor_msgs/msg/CameraInfo"
        topic_kinds[X1_CAMERAS[cam]["extrinsics"]] = "geometry_msgs/msg/TransformStamped"

    cam_colors = {"head": (40, 80, 120), "left_wrist": (120, 40, 80), "right_wrist": (80, 120, 40)}
    cam_depths = {"head": 500, "left_wrist": 300, "right_wrist": 700}

    with raw_path.open("wb") as stream:
        w = Writer(stream, enable_crcs=True, enable_data_crcs=True)
        w.start(profile="ros2")
        schema_ids = {}
        channels = {}
        encoders = {}
        for topic, kind in topic_kinds.items():
            defn = _ROS_DEFINITIONS[kind]
            if kind not in schema_ids:
                schema_ids[kind] = w.register_schema(kind, "ros2msg", defn.encode())
            channels[topic] = w.register_channel(topic, "cdr", schema_ids[kind])
            encoders[topic] = serialize_dynamic(kind, defn)[kind]

        # Dynamic 100 Hz TransformStamped extrinsics
        for j, stamp in enumerate(tf_stamps):
            sec, ns = divmod(stamp, 10**9)
            for cam in cameras:
                topic = X1_CAMERAS[cam]["extrinsics"]
                msg = {
                    "header": {"stamp": {"sec": sec, "nanosec": ns}, "frame_id": "base_link"},
                    "child_frame_id": f"camera_{cam}",
                    "transform": {
                        "translation": {"x": 0.1 + 0.001 * j, "y": 0.2, "z": 0.3},
                        "rotation": {"x": 0.0, "y": 0.0, "z": 0.0, "w": 1.0},
                    },
                }
                w.add_message(channels[topic], stamp, encoders[topic](msg), stamp, j)

        for i, stamp in enumerate(frame_stamps):
            sec, ns = divmod(stamp, 10**9)
            hdr = {"stamp": {"sec": sec, "nanosec": ns}, "frame_id": ""}
            for topic in ("/observation/joint_states", "/action/joint_states"):
                msg = {
                    "header": hdr,
                    "name": list(JOINTS),
                    "position": [float(idx) + i * 0.1 for idx in range(len(JOINTS))],
                    "velocity": [],
                    "effort": [],
                }
                w.add_message(channels[topic], stamp, encoders[topic](msg), stamp, i)

            for h_idx, topic in enumerate(HANDS):
                g = round(0.15 + 0.2 * i + 0.05 * h_idx, 4)
                msg = {
                    "header": hdr,
                    "name": [HAND_SOURCE_FIELD, HAND_BIN_FIELD],
                    "position": [g, float(g >= 0.5)],
                    "velocity": [],
                    "effort": [],
                }
                w.add_message(channels[topic], stamp, encoders[topic](msg), stamp, i)

            for a_idx, topic in enumerate(X1_AUX_TOPICS):
                if "twist" in topic:
                    msg = {
                        "header": {**hdr, "frame_id": "base_link"},
                        "twist": {
                            "linear": {"x": 0.01 * (i + a_idx), "y": 0.0, "z": 0.0},
                            "angular": {"x": 0.0, "y": 0.0, "z": 0.02 * i},
                        },
                    }
                else:
                    msg = {
                        "header": {**hdr, "frame_id": "base_link"},
                        "pose": {
                            "position": {"x": 0.2 + 0.01 * i, "y": 0.1 * a_idx, "z": 0.5},
                            "orientation": {"x": 0.0, "y": 0.0, "z": 0.0, "w": 1.0},
                        },
                    }
                w.add_message(channels[topic], stamp, encoders[topic](msg), stamp, i)

            for cam in cameras:
                w_px, h_px = (640, 400) if cam == "head" else (640, 480)
                rgb_topic = X1_CAMERAS[cam]["color"]
                dep_topic = X1_CAMERAS[cam]["depth"]
                info_topic = X1_CAMERAS[cam]["camera_info"]
                w.add_message(
                    channels[rgb_topic],
                    stamp,
                    encoders[rgb_topic]({
                        "header": {**hdr, "frame_id": f"camera_{cam}"},
                        "format": "jpeg",
                        "data": list(_jpeg_bytes(w_px, h_px, cam_colors[cam])),
                    }),
                    stamp,
                    i,
                )
                w.add_message(
                    channels[dep_topic],
                    stamp,
                    encoders[dep_topic]({
                        "header": {**hdr, "frame_id": f"camera_{cam}"},
                        "format": "16UC1; png",
                        "data": list(_depth_bytes(w_px, h_px, cam_depths[cam] + i)),
                    }),
                    stamp,
                    i,
                )
                # Head static/1 msg or wrist 30 Hz CameraInfo with varying header.stamp
                if cam != "head" or i == 0:
                    w.add_message(
                        channels[info_topic],
                        stamp,
                        encoders[info_topic](_camera_info_msg(stamp, cam)),
                        stamp,
                        i,
                    )
        w.finish()
    return frame_stamps


def _make_package(tmp_path, raw_path, *, selected_path=None, provenance=None, frame_stamps=None, task="抓取积木", data_ref=None, include_parquet=True):
    pkg_dir = tmp_path / "pkg"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    raw_bytes = raw_path.read_bytes()
    raw_sha = hashlib.sha256(raw_bytes).hexdigest()
    objects = {"uploads/raw.mcap": [raw_bytes]}

    inventory_entries = [
        {
            "relative_path": "source/original/raw.mcap",
            "object": {"key": "uploads/raw.mcap", "size": len(raw_bytes), "sha256": raw_sha},
        }
    ]
    mcap_doc = {}
    manifest_files = []
    if selected_path is not None and provenance is not None:
        sel_bytes = selected_path.read_bytes()
        sel_sha = hashlib.sha256(sel_bytes).hexdigest()
        audit_path = selected_path.with_suffix(".audit.json")
        audit_bytes = audit_path.read_bytes()
        audit_sha = hashlib.sha256(audit_bytes).hexdigest()
        objects["source/selected.mcap"] = [sel_bytes]
        objects["source/normalization.json"] = [audit_bytes]
        inventory_entries.extend([
            {"relative_path": "source/selected.mcap", "object": {"key": "source/selected.mcap", "size": len(sel_bytes), "sha256": sel_sha}},
            {"relative_path": "source/normalization.json", "object": {"key": "source/normalization.json", "size": len(audit_bytes), "sha256": audit_sha}},
        ])
        provenance = copy.deepcopy(provenance)
        provenance["source_object"] = {
            "path": raw_path.name,
            "object_key": "uploads/raw.mcap",
            "size": len(raw_bytes),
            "sha256": raw_sha,
        }
        mcap_doc = provenance

    if include_parquet and frame_stamps is not None:
        (pkg_dir / DATA_PATH).parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(
            pa.table({
                "source.timestamp_ns": frame_stamps,
                "task_index": [0] * len(frame_stamps),
                "hc.sample_valid": [True] * len(frame_stamps),
            }),
            pkg_dir / DATA_PATH,
        )
        (pkg_dir / "meta").mkdir(parents=True, exist_ok=True)
        pq.write_table(pa.table({"task_index": [0], "task": [task]}), pkg_dir / "meta/tasks.parquet")
        manifest_files.extend([SimpleNamespace(path=DATA_PATH), SimpleNamespace(path="meta/tasks.parquet")])

    source_doc = {
        "inventory": inventory_entries,
        "original_inventory": [inventory_entries[0]],
        "mcap": mcap_doc,
        "task": task,
    }
    docs = {
        "hc/source.json": source_doc,
        "meta/info.json": {"fps": 30},
    }

    @contextmanager
    def open_file(rel):
        yield pkg_dir / rel

    receipt_data = data_ref or SimpleNamespace(
        data_version_id="dv-1",
        package_prefix="packages/dv-1",
        model_dump=lambda mode="json": {"data_version_id": "dv-1", "package_prefix": "packages/dv-1"},
    )
    package = SimpleNamespace(
        file=open_file,
        document=lambda key: docs[key],
        manifest=SimpleNamespace(files=manifest_files),
        receipt=SimpleNamespace(data=receipt_data),
    )
    storage = SimpleNamespace(
        head=lambda key: SimpleNamespace(size=len(b"".join(objects[key]))) if key in objects else None,
        read_chunks=lambda key, chunk_size=1024**2: iter(objects[key]),
    )
    selected = SimpleNamespace(
        package=package,
        annotation_file=None,
        track=None,
        review_document=None,
    )
    return selected, storage, raw_bytes


@pytest.mark.parametrize("wrist_cameras", [False, True])
def test_x1_selected_mcap_and_holobrain_exports(tmp_path, wrist_cameras):
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    raw = raw_dir / "x1_episode.mcap"
    stamps = _build_x1_raw_mcap(raw, wrist_cameras=wrist_cameras, n_frames=5)

    cfg, _ = configuration(clock_evidence="synthetic shared ROS time", wrist_cameras=wrist_cameras)
    selected_mcap = raw_dir / "selected.mcap"
    evidence = select_mcap(raw, selected_mcap, cfg)
    provenance = {"config": cfg.model_dump(mode="json"), "selected_mcap": evidence}

    selected, storage, raw_bytes = _make_package(
        tmp_path, raw, selected_path=selected_mcap, provenance=provenance, frame_stamps=stamps
    )

    # 1. MCAP export (mcap_collection_zip/11)
    mcap_out = tmp_path / "mcap_out"
    mcap_manifest, _ = get_format("mcap").writer(
        mcap_out, [selected], storage=storage, modalities="rgbd", checkpoint=lambda: None
    )
    expected_md5 = hashlib.md5(raw_bytes, usedforsecurity=False).hexdigest()
    exported_mcap = mcap_out / f"x1_episode_{expected_md5}.mcap"
    assert exported_mcap.exists()
    assert not exported_mcap.with_name(exported_mcap.stem + "-frames.json").exists()
    assert [f["path"] for f in mcap_manifest["files"]] == [exported_mcap.name]

    expected_topics = {
        "/observation/joint_states",
        "/action/joint_states",
        *HANDS,
        *X1_AUX_TOPICS,
        *(
            X1_CAMERAS[cam][role]
            for cam in (X1_CAMERA_NAMES if wrist_cameras else ("head",))
            for role in ("color", "depth", "camera_info", "extrinsics")
        ),
    }
    with exported_mcap.open("rb") as stream:
        reader = make_reader(stream, validate_crcs=True, decoder_factories=[DecoderFactory()])
        meta = [m.metadata for m in reader.iter_metadata() if m.name == "hc.capture.selection"]
        assert len(meta) == 1
        meta_doc = json.loads(meta[0]["document"])
        assert meta_doc["topic_policy"] == "x1_aligned_topics/v1"
        assert set(meta_doc["topics"]) == expected_topics
        assert meta_doc["active_cameras"] == list(X1_CAMERA_NAMES if wrist_cameras else ("head",))

        decoded_by_topic = {}
        for item in reader.iter_decoded_messages():
            decoded_by_topic.setdefault(item.channel.topic, []).append(item)

    assert set(decoded_by_topic) == expected_topics
    assert len(mcap_manifest["members"]) == 1
    for topic, items in decoded_by_topic.items():
        assert len(items) == 5, topic
        assert [it.message.log_time for it in items] == stamps
        assert [it.message.publish_time for it in items] == stamps
        assert [it.message.sequence for it in items] == list(range(5))

    right_hand = decoded_by_topic["/action/right_hand/joint_states"][1].decoded_message
    assert list(right_hand.name) == [HAND_SOURCE_FIELD, HAND_BIN_FIELD]
    assert np.isclose(right_hand.position[0], 0.35)
    assert np.isclose(right_hand.position[1], 0.0)

    # 2. HoloBrain export (holobrain_collection_zip/9) — strictly 4 native files
    import duckdb

    hb_out = tmp_path / "hb_out"
    hb_manifest, _ = get_format("holobrain").writer(
        hb_out, [selected], storage=storage, modalities="rgbd", checkpoint=lambda: None
    )
    native_files = {"data-00000-of-00001.arrow", "dataset_info.json", "state.json", "meta_db.duckdb"}
    assert {p.name for p in hb_out.iterdir()} == native_files
    assert {f["path"] for f in hb_manifest["files"]} == native_files
    with duckdb.connect(str(hb_out / "meta_db.duckdb"), read_only=True) as db:
        ep_rows = db.execute('SELECT frame_num, info FROM episode').fetchall()
    assert len(ep_rows) == 1 and ep_rows[0][0] == 5
    assert json.loads(ep_rows[0][1])["active_cameras"] == list(X1_CAMERA_NAMES if wrist_cameras else ("head",))

    info = json.loads((hb_out / "dataset_info.json").read_bytes())
    assert info["builder_name"] == "hc_tj"
    arrow_rows = pa.ipc.open_stream(str(hb_out / "data-00000-of-00001.arrow")).read_all().to_pylist()
    assert len(arrow_rows) == 5
    # Verify continuous gripper float & dynamic base_link extrinsics
    row2 = arrow_rows[2]
    assert row2["joints"]["names"][7] == "right_gripper"
    assert row2["joints"]["names"][15] == "left_gripper"
    assert np.isclose(row2["joints"]["position"]["data"][7], 0.55, atol=1e-5)
    assert np.isclose(row2["joints"]["position"]["data"][15], 0.60, atol=1e-5)
    assert row2["head"]["pose"]["parent_frame_id"] == "base_link"
    assert row2["head"]["pose"]["child_frame_id"] == "camera_head"
    assert row2["head"]["image_shape"] == [400, 640]
    if wrist_cameras:
        assert row2["left_wrist"]["image_shape"] == [480, 640]
        assert row2["right_wrist"]["image_shape"] == [480, 640]
        assert row2["left_wrist"]["pose"]["child_frame_id"] == "camera_left_wrist"
        assert row2["head"]["pose"]["xyz"]["data"] != arrow_rows[0]["head"]["pose"]["xyz"]["data"]


def test_unaligned_raw_mcap_fallback_for_mcap_and_holobrain(tmp_path, snapshot):  # noqa: F811
    from hc_data_platform.annotation.models import AnnotationRevision
    from hc_data_platform.annotation.validation import revision_content_hash

    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    raw = raw_dir / "unaligned_x1.mcap"
    stamps = _build_x1_raw_mcap(raw, wrist_cameras=True, n_frames=6)

    document, data, track = copy.deepcopy(snapshot)
    document["revision"]["tags"] = [
        dict(document["revision"]["tags"][-1], annotation_id="seg-1", label="抓取", start_step=1, end_step=4)
    ]
    revision = AnnotationRevision.model_validate(document["revision"])
    document["revision"]["content_hash"] = revision_content_hash(
        base_lance_version=None,
        data_ref=data,
        tag_schema_id=revision.tag_schema_id,
        tag_schema_version=revision.tag_schema_version,
        tags=revision.tags,
        operations=(),
    )
    document["effective_exclusions"] = []

    selected, storage, raw_bytes = _make_package(
        tmp_path, raw, selected_path=None, provenance=None, frame_stamps=stamps, data_ref=data, include_parquet=False
    )
    selected.annotation_file = SimpleNamespace(
        content=canonical(document),
        file=SimpleNamespace(
            content_sha256=digest(document),
            revision=0,
            task_id=revision.task_id,
            revision_content_hash=document["revision"]["content_hash"],
            status="READY",
        ),
    )
    selected.track = track.model_copy(update={"annotation_ids": ("seg-1",)})

    mcap_out = tmp_path / "mcap_unaligned"
    get_format("mcap").writer(
        mcap_out, [selected], storage=storage, modalities="rgbd", checkpoint=lambda: None
    )
    expected_md5 = hashlib.md5(raw_bytes, usedforsecurity=False).hexdigest()
    out_mcap = mcap_out / f"raw_{expected_md5}.mcap"
    assert out_mcap.exists()
    with out_mcap.open("rb") as stream:
        reader = make_reader(stream)
        meta_by_name = {m.name: json.loads(m.metadata["document"]) for m in reader.iter_metadata()}
        msgs = list(reader.iter_messages(topics=["/observation/joint_states"]))
    assert len(msgs) == 5
    ann_doc = meta_by_name["hc.annotations"]
    assert meta_by_name["hc.capture.selection"]["annotations"] == ann_doc
    assert ann_doc["selection_mode"] == "selected_tags"
    assert ann_doc["segment_count"] == 1
    assert ann_doc["segments"][0]["annotation_id"] == "seg-1"
    assert ann_doc["segments"][0]["label"] == "抓取"
    assert (ann_doc["segments"][0]["start_step"], ann_doc["segments"][0]["end_step"]) == (1, 4)
    assert (ann_doc["segments"][0]["frame_start"], ann_doc["segments"][0]["frame_end"]) == (1, 4)

    hb_out = tmp_path / "hb_unaligned"
    write_holobrain_collection(hb_out, [selected], storage=storage, modalities="rgbd")
    val = validate(hb_out)
    assert val["status"] == "PASSED"
    assert val["frames"] == 3
    assert val["active_cameras"] == ["head", "left_wrist", "right_wrist"]


def test_holobrain_rejects_mixed_camera_sets_and_partial_wrist_streams(tmp_path):
    d1, d2 = tmp_path / "c1", tmp_path / "c3"
    d1.mkdir()
    d2.mkdir()
    r1, r2 = d1 / "one.mcap", d2 / "three.mcap"
    _build_x1_raw_mcap(r1, wrist_cameras=False, n_frames=3)
    _build_x1_raw_mcap(r2, wrist_cameras=True, n_frames=3)

    c1, _ = configuration(clock_evidence="synthetic shared ROS time", wrist_cameras=False)
    c2, _ = configuration(clock_evidence="synthetic shared ROS time", wrist_cameras=True)
    s1, s2 = d1 / "sel1.mcap", d2 / "sel2.mcap"
    ev1 = select_mcap(r1, s1, c1)
    ev2 = select_mcap(r2, s2, c2)

    src1 = {"path": s1, "audit_path": s1.with_suffix(".audit.json"),
            "provenance": {"config": c1.model_dump(mode="json"), "selected_mcap": ev1}, "task": "pick"}
    src2 = {"path": s2, "audit_path": s2.with_suffix(".audit.json"),
            "provenance": {"config": c2.model_dump(mode="json"), "selected_mcap": ev2}, "task": "pick"}
    with pytest.raises(ValueError, match="HOLOBRAIN_CAMERA_SET_MISMATCH"):
        write_dataset(tmp_path / "mixed", [src1, src2])

    partial_topics = {
        X1_CAMERAS["head"]["color"]: 5,
        X1_CAMERAS["head"]["depth"]: 5,
        X1_CAMERAS["head"]["camera_info"]: 1,
        X1_CAMERAS["head"]["extrinsics"]: 5,
        X1_CAMERAS["left_wrist"]["color"]: 5,
    }
    with pytest.raises(ValueError, match="X1_CAMERA_STREAMS_INCOMPLETE: left_wrist"):
        detect_active_cameras(partial_topics, require_rgbd_metadata=True)


def test_fast_cdr_compressed_image_bytes_all_lengths():
    from hc_data_platform.episode_store.x1_aligned import fast_cdr_compressed_image_bytes
    from hc_data_platform.verification.ports import McapRos2DecoderProbe

    defn = _ROS_DEFINITIONS["sensor_msgs/msg/CompressedImage"]
    encode = serialize_dynamic("sensor_msgs/msg/CompressedImage", defn)["sensor_msgs/msg/CompressedImage"]
    decoder = McapRos2DecoderProbe()
    schema = SimpleNamespace(name="sensor_msgs/msg/CompressedImage", encoding="ros2msg", data=defn.encode())
    channel = SimpleNamespace(message_encoding="cdr")
    payload = b"\xff\xd8\xff\xe0fast-cdr-compressed-image-payload-0123456789\xff\xd9"

    for flen in range(8):
        for mlen in range(8):
            raw = encode({
                "header": {"stamp": {"sec": 1000, "nanosec": 123456789}, "frame_id": "f" * flen},
                "format": "m" * mlen,
                "data": list(payload),
            })
            message = SimpleNamespace(data=raw)
            fast_bytes = fast_cdr_compressed_image_bytes(schema, channel, message, decoder)
            probed = bytes(decoder.probe(
                message_encoding="cdr",
                schema_encoding="ros2msg",
                schema_name="sensor_msgs/msg/CompressedImage",
                schema_data=defn.encode(),
                message_data=raw,
            ).data)
            assert fast_bytes == probed == payload


def test_fast_cdr_header_stamp_and_trusted_validation(tmp_path):
    from hc_data_platform.episode_store.x1_aligned import fast_cdr_header_stamp
    from hc_data_platform.verification.ports import McapRos2DecoderProbe

    defn = _ROS_DEFINITIONS["sensor_msgs/msg/CompressedImage"]
    encode = serialize_dynamic("sensor_msgs/msg/CompressedImage", defn)["sensor_msgs/msg/CompressedImage"]
    decoder = McapRos2DecoderProbe()
    schema = SimpleNamespace(name="sensor_msgs/msg/CompressedImage", encoding="ros2msg", data=defn.encode())
    cdr_channel = SimpleNamespace(message_encoding="cdr")
    json_channel = SimpleNamespace(message_encoding="json")

    stamp = 1_000_000_123_456
    sec, ns = divmod(stamp, 10**9)
    valid_raw = encode({"header": {"stamp": {"sec": sec, "nanosec": ns}, "frame_id": "cam"}, "format": "jpeg", "data": [1, 2, 3]})
    assert fast_cdr_header_stamp(schema, cdr_channel, SimpleNamespace(data=valid_raw, log_time=stamp), decoder) == stamp

    zero_raw = encode({"header": {"stamp": {"sec": 0, "nanosec": 0}, "frame_id": "cam"}, "format": "jpeg", "data": [1]})
    assert fast_cdr_header_stamp(schema, cdr_channel, SimpleNamespace(data=zero_raw, log_time=stamp), decoder, metadata=True) == stamp
    with pytest.raises(ValueError, match="MCAP_CLOCK_DOMAIN_MISMATCH"):
        fast_cdr_header_stamp(schema, cdr_channel, SimpleNamespace(data=zero_raw, log_time=stamp), decoder)

    bad_ns_raw = encode({"header": {"stamp": {"sec": sec, "nanosec": 10**9}, "frame_id": "cam"}, "format": "jpeg", "data": [1]})
    with pytest.raises(ValueError, match="MCAP_CAPTURE_CLOCK_REQUIRED"):
        fast_cdr_header_stamp(schema, cdr_channel, SimpleNamespace(data=bad_ns_raw, log_time=stamp), decoder)

    json_payload = json.dumps({"header": {"stamp": {"sec": sec, "nanosec": ns}, "frame_id": "cam"}}).encode()
    assert fast_cdr_header_stamp(schema, json_channel, SimpleNamespace(data=json_payload, log_time=stamp), decoder) == stamp

    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    raw = raw_dir / "trusted_val.mcap"
    _build_x1_raw_mcap(raw, wrist_cameras=False, n_frames=2)
    cfg, _ = configuration(clock_evidence="synthetic shared ROS time", wrist_cameras=False)
    sel = raw_dir / "selected.mcap"
    ev = select_mcap(raw, sel, cfg)
    out = tmp_path / "hb_trusted"
    write_dataset(out, [{"path": sel, "audit_path": sel.with_suffix(".audit.json"),
                         "provenance": {"config": cfg.model_dump(mode="json"), "selected_mcap": ev}, "task": "pick"}])
    assert validate(out, trust_decoded_images=True)["status"] == "PASSED"

    arrow = out / "data-00000-of-00001.arrow"
    table = pa.ipc.open_stream(str(arrow)).read_all()
    rows_list = table.to_pylist()
    rows_list[0]["head"]["sensor_data"] = [b"NOT_A_JPEG"]
    with arrow.open("wb") as stream, pa.ipc.new_stream(stream, table.schema) as writer:
        writer.write_table(pa.Table.from_pylist(rows_list, schema=table.schema))
    with pytest.raises(ValueError, match="HOLOBRAIN_IMAGE_PROFILE_MISMATCH"):
        validate(out, trust_decoded_images=True)



def test_orphan_wrist_extrinsics_ignored_and_topic_video_exports_valid(tmp_path):
    import av

    from hc_data_platform.continuous_recordings.joint_normalization import (
        LEFT_HAND_FINGER_JOINTS,
        RIGHT_HAND_FINGER_JOINTS,
    )
    from hc_data_platform.continuous_recordings.topic_video import VERSION as TV_VERSION
    from hc_data_platform.continuous_recordings.topic_video import restore as restore_tv

    orphan_topics = {
        X1_CAMERAS["head"]["color"]: 5,
        X1_CAMERAS["head"]["depth"]: 5,
        X1_CAMERAS["head"]["camera_info"]: 1,
        X1_CAMERAS["head"]["extrinsics"]: 5,
        X1_CAMERAS["left_wrist"]["extrinsics"]: 5,
        X1_CAMERAS["right_wrist"]["extrinsics"]: 5,
    }
    assert detect_active_cameras(orphan_topics, require_rgbd_metadata=True) == ("head",)

    # Build minimal hc-topic-video/v1 bundle: 16 topics (head RGB MP4 + FFV1 depth MKV + 10-finger+gripper_bin + orphan wrist extrinsics)
    bundle_dir = tmp_path / "bundle"
    (bundle_dir / "videos").mkdir(parents=True)
    n_frames = 3
    rgb_rel = "videos/head.mp4"
    depth_rel = "videos/head_depth.mkv"
    with av.open(str(bundle_dir / rgb_rel), "w") as container:
        stream = container.add_stream("libx264", rate=30)
        stream.width, stream.height = 640, 400
        stream.pix_fmt = "yuv420p"
        for i in range(n_frames):
            arr = np.full((400, 640, 3), 40 + i * 30, dtype=np.uint8)
            frame = av.VideoFrame.from_ndarray(arr, format="rgb24")
            for pkt in stream.encode(frame):
                container.mux(pkt)
        for pkt in stream.encode():
            container.mux(pkt)
    with av.open(str(bundle_dir / depth_rel), "w") as container:
        stream = container.add_stream("ffv1", rate=30)
        stream.width, stream.height = 640, 400
        stream.pix_fmt = "gray16le"
        for i in range(n_frames):
            arr = np.full((400, 640), 1000 + i * 100, dtype=np.uint16)
            frame = av.VideoFrame.from_ndarray(arr, format="gray16le")
            for pkt in stream.encode(frame):
                container.mux(pkt)
        for pkt in stream.encode():
            container.mux(pkt)

    (bundle_dir / "session.json").write_text(json.dumps({
        "schema_version": TV_VERSION,
        "videos": [
            {"path": rgb_rel, "topic": X1_CAMERAS["head"]["color"], "kind": "rgb", "codec": "h264", "pix_fmt": "yuv420p", "frame_count": n_frames},
            {"path": depth_rel, "topic": X1_CAMERAS["head"]["depth"], "kind": "depth", "codec": "ffv1", "pix_fmt": "gray16le", "frame_count": n_frames},
        ],
    }))

    stamps = [1_000_000_000_000 + i * 33_333_333 for i in range(n_frames)]
    cam_info_schema = _ROS_DEFINITIONS["sensor_msgs/msg/CameraInfo"]
    tf_schema = _ROS_DEFINITIONS["geometry_msgs/msg/TransformStamped"]
    encode_joint = serialize_dynamic("sensor_msgs/msg/JointState", _ROS_DEFINITIONS["sensor_msgs/msg/JointState"])["sensor_msgs/msg/JointState"]
    encode_ci = serialize_dynamic("sensor_msgs/msg/CameraInfo", cam_info_schema)["sensor_msgs/msg/CameraInfo"]
    encode_tf = serialize_dynamic("geometry_msgs/msg/TransformStamped", tf_schema)["geometry_msgs/msg/TransformStamped"]

    with (bundle_dir / "raw.mcap").open("wb") as stream:
        w = Writer(stream, enable_crcs=True, enable_data_crcs=True)
        w.start(profile="ros2")
        s_joint = w.register_schema("sensor_msgs/msg/JointState", "ros2msg", _ROS_DEFINITIONS["sensor_msgs/msg/JointState"].encode())
        s_img = w.register_schema("sensor_msgs/msg/CompressedImage", "ros2msg", _ROS_DEFINITIONS["sensor_msgs/msg/CompressedImage"].encode())
        s_ci = w.register_schema("sensor_msgs/msg/CameraInfo", "ros2msg", cam_info_schema.encode())
        s_tf = w.register_schema("geometry_msgs/msg/TransformStamped", "ros2msg", tf_schema.encode())

        ch_obs = w.register_channel("/observation/joint_states", "cdr", s_joint)
        ch_act = w.register_channel("/action/joint_states", "cdr", s_joint)
        ch_rh = w.register_channel("/action/right_hand/joint_states", "cdr", s_joint)
        ch_lh = w.register_channel("/action/left_hand/joint_states", "cdr", s_joint)
        ch_rgb = w.register_channel(X1_CAMERAS["head"]["color"], TV_VERSION, s_img)
        ch_dep = w.register_channel(X1_CAMERAS["head"]["depth"], TV_VERSION, s_img)
        ch_ci = w.register_channel(X1_CAMERAS["head"]["camera_info"], "cdr", s_ci)
        ch_tf_h = w.register_channel(X1_CAMERAS["head"]["extrinsics"], "cdr", s_tf)
        ch_tf_lw = w.register_channel(X1_CAMERAS["left_wrist"]["extrinsics"], "cdr", s_tf)
        ch_tf_rw = w.register_channel(X1_CAMERAS["right_wrist"]["extrinsics"], "cdr", s_tf)

        for i, st in enumerate(stamps):
            hdr = {"stamp": {"sec": st // 10**9, "nanosec": st % 10**9}, "frame_id": "base_link"}
            w.add_message(ch_obs, st, encode_joint({"header": hdr, "name": list(JOINTS), "position": [0.1] * 17, "velocity": [], "effort": []}), st, i)
            w.add_message(ch_act, st, encode_joint({"header": hdr, "name": list(JOINTS[:14]), "position": [0.2] * 14, "velocity": [], "effort": []}), st, i)
            w.add_message(ch_rh, st, encode_joint({"header": hdr, "name": [*RIGHT_HAND_FINGER_JOINTS, HAND_BIN_FIELD], "position": [0.1] * 10 + [float(i % 2)], "velocity": [], "effort": []}), st, i)
            w.add_message(ch_lh, st, encode_joint({"header": hdr, "name": [*LEFT_HAND_FINGER_JOINTS, HAND_BIN_FIELD], "position": [0.2] * 10 + [float((i + 1) % 2)], "velocity": [], "effort": []}), st, i)
            w.add_message(ch_rgb, st, json.dumps({"video_path": rgb_rel, "frame_index": i, "width": 640, "height": 400, "header": hdr}).encode(), st, i)
            w.add_message(ch_dep, st, json.dumps({"video_path": depth_rel, "frame_index": i, "kind": "depth", "codec": "ffv1", "pix_fmt": "gray16le", "source_encoding": "16uc1; png", "width": 640, "height": 400, "header": hdr}).encode(), st, i)
            w.add_message(ch_ci, st, encode_ci({"header": hdr, "width": 640, "height": 400, "distortion_model": "plumb_bob", "d": [0.0]*5, "k": [400.0, 0.0, 320.0, 0.0, 400.0, 200.0, 0.0, 0.0, 1.0], "r": [1.0,0.0,0.0,0.0,1.0,0.0,0.0,0.0,1.0], "p": [400.0,0.0,320.0,0.0,0.0,400.0,200.0,0.0,0.0,0.0,1.0,0.0], "binning_x": 0, "binning_y": 0, "roi": {"x_offset": 0, "y_offset": 0, "height": 0, "width": 0, "do_rectify": False}}), st, i)
            for ch_tf, child in ((ch_tf_h, "camera_head"), (ch_tf_lw, "left_wrist_color_optical_frame"), (ch_tf_rw, "right_wrist_color_optical_frame")):
                w.add_message(ch_tf, st, encode_tf({"header": hdr, "child_frame_id": child, "transform": {"translation": {"x": 0.1, "y": 0.2, "z": 0.3}, "rotation": {"x": 0.0, "y": 0.0, "z": 0.0, "w": 1.0}}}), st, i)
        w.finish()

    restored = restore_tv(bundle_dir, tmp_path / "restored.mcap", normalized=True)
    cfg, _ = configuration(holobrain=True, clock_evidence="x1", wrist_cameras=True, include_ee_topics=True)
    selected_mcap = tmp_path / "selected.mcap"
    evidence = select_mcap(restored, selected_mcap, cfg)
    provenance = {"config": cfg.model_dump(mode="json"), "selected_mcap": evidence}

    selected, storage, raw_bytes = _make_package(
        tmp_path, restored, selected_path=selected_mcap, provenance=provenance, frame_stamps=stamps
    )
    mcap_out = tmp_path / "mcap_tv_out"
    mcap_manifest, _ = get_format("mcap").writer(
        mcap_out, [selected], storage=storage, modalities="rgbd", checkpoint=lambda: None
    )
    exported_mcap = mcap_out / mcap_manifest["files"][0]["path"]
    with exported_mcap.open("rb") as stream:
        msgs = list(make_reader(stream, validate_crcs=True, decoder_factories=[DecoderFactory()]).iter_decoded_messages())
    rgb_msgs = [it.decoded_message for it in msgs if it.channel.topic == X1_CAMERAS["head"]["color"]]
    dep_msgs = [it.decoded_message for it in msgs if it.channel.topic == X1_CAMERAS["head"]["depth"]]
    rh_msgs = [it.decoded_message for it in msgs if it.channel.topic == "/action/right_hand/joint_states"]
    assert len(rgb_msgs) == n_frames and bytes(rgb_msgs[0].data)[:3] == b"\xff\xd8\xff"
    assert len(dep_msgs) == n_frames and bytes(dep_msgs[0].data)[:8] == b"\x89PNG\r\n\x1a\n"
    assert list(rh_msgs[0].name) == [*RIGHT_HAND_FINGER_JOINTS, HAND_BIN_FIELD]

    hb_out = tmp_path / "hb_tv_out"
    write_dataset(hb_out, [{"path": selected_mcap, "audit_path": selected_mcap.with_suffix(".audit.json"), "provenance": provenance, "task": "pick"}])
    assert validate(hb_out, trust_decoded_images=False)["status"] == "PASSED"
    hb_rows = pa.ipc.open_stream(str(hb_out / "data-00000-of-00001.arrow")).read_all().to_pylist()
    assert len(hb_rows) == n_frames
    assert hb_rows[1]["actions"]["position"]["data"][7] == 1.0
