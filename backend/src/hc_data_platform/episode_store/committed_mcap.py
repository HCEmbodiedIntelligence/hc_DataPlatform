"""Export synchronized HC TJ ROS messages from immutable Episode training rows and videos."""

import io
import json
import math
import struct
from collections import Counter
from contextlib import ExitStack, closing
from fractions import Fraction
from itertools import groupby

import av
import numpy as np
import pyarrow.parquet as pq
from mcap.reader import make_reader
from mcap.records import Schema
from mcap.writer import Writer
from mcap_ros2._dynamic import serialize_dynamic
from PIL import Image

from hc_data_platform.continuous_recordings.joint_normalization import JOINTS
from hc_data_platform.continuous_recordings.mcap_selection import ros_type
from hc_data_platform.data_formats.holobrain_depth import DepthProfile, dequantize
from hc_data_platform.data_formats.lerobot_layout import DATA_PATH, VIDEO_PATH

from .models import canonical

RGB = "observation.images.head"
DEPTH = "observation.images.head_depth"
JOINT_FEATURES = {
    "/observation/joint_states": "observation.state",
    "/action/joint_states": "action",
    "/action/right_hand/joint_states": "action.hand.right",
    "/action/left_hand/joint_states": "action.hand.left",
}
IMAGE_TOPICS = {
    RGB: "/observation/cameras/head/color/compressed",
    DEPTH: "/observation/cameras/head/depth/compressed",
}
PARAMETERS = ("/observation/cameras/head/calibration", "/observation/cameras/head/extrinsics")
LEGACY_HEAD_CALIBRATION_TOPIC = "/observation/cameras/head/calibration"
HEAD_CAMERA_INFO_TOPIC = "/observation/cameras/head/camera_info"
HEAD_EXTRINSICS_TOPIC = "/observation/cameras/head/extrinsics"
ANNOTATION_INFO_TOPIC = "/annotation/info"
ANNOTATION_STAGE_TOPIC = "/annotation/stage"
_DEFAULT_STAGE_IDS = (("接近", 1), ("抓取", 2), ("上提", 3), ("移动放物品", 4), ("复位", 5))


def matches(cfg):
    from hc_data_platform.continuous_recordings.mcap_selection import selected_topics

    return bool(
        cfg.normalization
        and selected_topics(cfg)
        == set(JOINT_FEATURES) | set(IMAGE_TOPICS.values()) | set(PARAMETERS)
        and cfg.state_topic == "/observation/joint_states"
        and cfg.action_topic == "/action/joint_states"
    )


# Historical JSON channels use the same ROS fields but do not supply a ROS definition.
_SEP = "\n" + "=" * 80 + "\n"
_HEADER = (
    _SEP
    + "MSG: std_msgs/Header\nbuiltin_interfaces/Time stamp\nstring frame_id"
    + _SEP
    + "MSG: builtin_interfaces/Time\nint32 sec\nuint32 nanosec\n"
)
_VECTOR3 = _SEP + "MSG: geometry_msgs/Vector3\nfloat64 x\nfloat64 y\nfloat64 z"
_POINT = _SEP + "MSG: geometry_msgs/Point\nfloat64 x\nfloat64 y\nfloat64 z"
_QUATERNION = _SEP + "MSG: geometry_msgs/Quaternion\nfloat64 x\nfloat64 y\nfloat64 z\nfloat64 w"
_ROS_DEFINITIONS = {
    "sensor_msgs/msg/JointState": "\n".join(
        (
            "std_msgs/Header header",
            "string[] name",
            "float64[] position",
            "float64[] velocity",
            "float64[] effort",
        )
    )
    + _HEADER,
    "sensor_msgs/msg/CompressedImage": "std_msgs/Header header\nstring format\nuint8[] data"
    + _HEADER,
    "std_msgs/msg/String": "string data\n",
    "std_msgs/msg/Int32": "int32 data\n",
    "sensor_msgs/msg/CameraInfo": "\n".join(
        (
            "std_msgs/Header header",
            "uint32 height",
            "uint32 width",
            "string distortion_model",
            "float64[] d",
            "float64[9] k",
            "float64[9] r",
            "float64[12] p",
            "uint32 binning_x",
            "uint32 binning_y",
            "sensor_msgs/RegionOfInterest roi",
        )
    )
    + _SEP
    + "MSG: sensor_msgs/RegionOfInterest\nuint32 x_offset\nuint32 y_offset\nuint32 height\nuint32 width\nbool do_rectify"
    + _HEADER,
    "geometry_msgs/msg/TransformStamped": "\n".join(
        (
            "std_msgs/Header header",
            "string child_frame_id",
            "geometry_msgs/Transform transform",
        )
    )
    + _SEP
    + "MSG: geometry_msgs/Transform\ngeometry_msgs/Vector3 translation\ngeometry_msgs/Quaternion rotation"
    + _VECTOR3
    + _QUATERNION
    + _HEADER,
    "geometry_msgs/msg/PoseStamped": "std_msgs/Header header\ngeometry_msgs/Pose pose"
    + _SEP
    + "MSG: geometry_msgs/Pose\ngeometry_msgs/Point position\ngeometry_msgs/Quaternion orientation"
    + _POINT
    + _QUATERNION
    + _HEADER,
    "geometry_msgs/msg/TwistStamped": "std_msgs/Header header\ngeometry_msgs/Twist twist"
    + _SEP
    + "MSG: geometry_msgs/Twist\ngeometry_msgs/Vector3 linear\ngeometry_msgs/Vector3 angular"
    + _VECTOR3
    + _HEADER,
}


def source_contract(path, source_topics=None):
    # Only schema definitions and recorded camera parameters come from the frozen native reference.
    with path.open("rb") as stream:
        reader = make_reader(stream, validate_crcs=True)
        summary = reader.get_summary()
        if source_topics is not None and summary is None:
            return None
        schemas = {}
        parameters = []
        for channel in summary.channels.values():
            topic = channel.topic if source_topics is None else source_topics.get(channel.topic)
            if topic not in (*JOINT_FEATURES, *IMAGE_TOPICS.values(), *PARAMETERS):
                continue
            schema = summary.schemas.get(channel.schema_id)
            if source_topics is not None:
                # A frozen alias must identify one recorded channel unambiguously.
                if schema is None or topic in schemas:
                    return None
                schema = Schema(id=schema.id, data=schema.data, encoding=schema.encoding, name=ros_type(schema.name))
            if schema is None:
                raise ValueError(f"MCAP_ROS_SCHEMA_REQUIRED: {channel.topic}")
            if channel.message_encoding == "json":
                if source_topics is not None and schema.name not in _ROS_DEFINITIONS:
                    return None
                schema = Schema(
                    id=schema.id,
                    name=schema.name,
                    encoding="ros2msg",
                    data=_ROS_DEFINITIONS[schema.name].encode(),
                )
            elif (channel.message_encoding, schema.encoding) != ("cdr", "ros2msg"):
                if source_topics is not None:
                    return None
                raise ValueError(f"MCAP_ROS_SCHEMA_REQUIRED: {channel.topic}")
            schemas[topic] = schema
            if topic in PARAMETERS:
                parameters.append(channel.topic)
        if source_topics is not None and not {"/observation/joint_states", *IMAGE_TOPICS.values(), *PARAMETERS} <= schemas.keys():
            return None
        for topic in JOINT_FEATURES:
            schemas[topic] = schemas["/observation/joint_states"]
        params = {t: [] for t in PARAMETERS}
        for _, channel, msg in reader.iter_messages(topics=parameters):
            topic = channel.topic if source_topics is None else source_topics[channel.topic]
            data = msg.data
            if channel.message_encoding == "json":
                schema = schemas[topic]
                encode = serialize_dynamic(schema.name, schema.data.decode())[schema.name]
                data = encode(json.loads(data))
            params[topic].append((msg.log_time, data))
    return schemas, params


def joint_payload(row, feature, names, header):
    values = row[feature]
    values = values if isinstance(values, list) else [values]
    valid = json.loads(row["hc.axis_validity." + feature])
    if len(names) != len(set(names)) or len(values) != len(names) or len(valid) != len(names):
        raise ValueError(f"MCAP_COMMITTED_JOINT_LAYOUT: {feature}")
    axes = {n: v for n, v, ok in zip(names, values, valid, strict=True) if ok}
    if feature == "observation.state":
        order = JOINTS
    elif feature == "action":
        order = [n for n in names if n in axes]
        if not set(JOINTS[:14]) <= axes.keys():
            raise ValueError("MCAP_COMMITTED_ARM_ACTION_MISSING")
    else:
        order = ["R_ban" if feature.endswith("right") else "L_ban"]
    if not row["hc.valid." + feature] or any(
        n not in axes or not math.isfinite(axes[n]) for n in order
    ):
        raise ValueError(f"MCAP_COMMITTED_JOINT_INVALID: {feature}")
    if feature.startswith("action.hand.") and axes[order[0]] not in (0, 1):
        raise ValueError(f"MCAP_COMMITTED_GRIPPER_INVALID: {feature}")
    return {
        "header": header,
        "name": list(order),
        "position": [axes[n] for n in order],
        "velocity": [],
        "effort": [],
    }


def depth_png_encoder(width, height):
    # MCAP applies Zstandard to the full chunk. Store filtered 16-bit samples
    # in the PNG and compress them once, together with the ROS messages.
    encoder = av.CodecContext.create("png", "w")
    encoder.width, encoder.height = width, height
    encoder.pix_fmt = "gray16be"
    encoder.time_base = Fraction(1, 30)
    encoder.thread_count = 1
    encoder.options = {"compression_level": "0", "pred": "up"}
    encoder.open()
    return encoder


def media_frames(package, wanted, info, *, fast_png=False):
    evidence = package.document("hc/modalities.json")["depth"][DEPTH]["evidence_path"]
    declaration = package.document(evidence + "/profile.json")
    profile = DepthProfile(
        **{k: declaration[k] for k in ("depth_min", "depth_max", "shift", "use_log", "version")}
    )
    if profile.sha256 != declaration["profile_sha256"]:
        raise ValueError("MCAP_DEPTH_PROFILE_MISMATCH")
    depth_mm = dequantize(np.arange(4096, dtype=np.uint16), profile, output_unit="mm")
    if depth_mm.max() <= 65535:
        depth_mm = depth_mm.astype(np.uint16)
    with ExitStack() as stack:
        videos = []
        for feature in (RGB, DEPTH):
            name = VIDEO_PATH.format(video_key=feature, chunk_index=0, file_index=0)
            path = stack.enter_context(package.file(name))
            container = stack.enter_context(av.open(str(path)))
            if fast_png:
                container.streams.video[0].codec_context.thread_count = 1
            videos.append(container.decode(video=0))
        flags_path = stack.enter_context(package.file(evidence + "/validity/flags.parquet"))
        masks = (
            row
            for batch in pq.ParquetFile(flags_path).iter_batches(batch_size=32)
            for row in batch.to_pylist()
        )
        samples = zip(*videos, masks, strict=True)
        png_encoder = None
        current = -1
        for index in wanted:
            if index < current or index < 0:
                raise ValueError("MCAP_COMMITTED_VIDEO_ORDER")
            while current < index:
                rgb, depth, mask = next(samples, (None, None, None))
                current += 1
                if mask is None or mask["frame_index"] != current:
                    raise ValueError("MCAP_COMMITTED_MEDIA_MISSING")
                if any(
                    abs(float(f.pts * f.time_base) - current / info["fps"]) > 1e-6
                    for f in (rgb, depth)
                ):
                    raise ValueError("MCAP_COMMITTED_VIDEO_TIMESTAMP")
            with Image.open(io.BytesIO(mask["flags_png"])) as im:
                valid = (np.asarray(im) & 1) != 0
            mm = depth_mm[depth.to_ndarray(format="gray12le")]
            if valid.shape != mm.shape:
                raise ValueError("MCAP_COMMITTED_DEPTH_INVALID")
            mm[~valid] = 0
            if mm.dtype != np.uint16 and mm.max() > 65535:
                raise ValueError("MCAP_COMMITTED_DEPTH_INVALID")
            jpg = io.BytesIO()
            rgb.to_image().save(jpg, format="JPEG", quality=95, subsampling=0)
            if not fast_png:
                png = io.BytesIO()
                Image.fromarray(mm.astype(np.uint16, copy=False)).save(png, format="PNG", compress_level=1)
                yield jpg.getvalue(), png.getvalue()
                continue
            if png_encoder is None:
                png_encoder = depth_png_encoder(mm.shape[1], mm.shape[0])
            frame = av.VideoFrame.from_ndarray(mm.astype(np.uint16, copy=False), format="gray16le")
            packet, = png_encoder.encode(frame.reformat(format="gray16be"))
            yield jpg.getvalue(), bytes(packet)


def write_episodes(root, members, selected, provenance, file, kept, contract, outcome, checkpoint, *, fast_png=False):
    package = selected.package
    info = package.document("meta/info.json")
    features = info["features"]
    with package.file(DATA_PATH) as path:
        parquet = pq.ParquetFile(path)
        columns = [
            c
            for f in JOINT_FEATURES.values()
            for c in (f, "hc.valid." + f, "hc.axis_validity." + f)
        ]
        for c in ("frame_index", "hc.video_frame_index", "hc.action_source_origins"):
            if c in parquet.schema_arrow.names:
                columns.append(c)
        rows = parquet.read(columns=columns).to_pylist()
    selected_rows = [
        (stamp, frame, rows[frame["parent_frame_index"]]) for stamp, frame in sorted(kept.items())
    ]
    schemas, parameters = contract
    encoders = {}
    for topic in ("/observation/joint_states", IMAGE_TOPICS[RGB]):
        schema = schemas[topic]
        encoders[schema.name] = serialize_dynamic(schema.name, schema.data.decode())[schema.name]
    indices = (row.get("hc.video_frame_index", row["frame_index"]) for _, _, row in selected_rows)
    media = media_frames(package, indices, info, fast_png=fast_png)
    with closing(media):
        for _, grouped in groupby(selected_rows, key=lambda item: item[1]["segment"]):
            group = list(grouped)
            first, frame, _ = group[0]
            end = group[-1][1]["end_ns"]
            target = root / f"episode-{len(members):06d}.mcap"
            span = {**frame, "start_ns": first, "end_ns": end}
            doc = {
                "format": "hc-mcap-selection/3",
                "span": span,
                **outcome,
                "data": package.receipt.data.model_dump(mode="json"),
                "output": provenance["config"]["semantic_output"],
                "parser": provenance["format"],
                "source_sha256": provenance["selected_mcap"]["source_sha256"],
                "selected_sha256": file.object.sha256,
                "annotation_revision": selected.annotation_file.file.revision
                if selected.annotation_file
                else None,
                "topic_policy": "committed_episode_rows_and_media/v1",
            }
            counts = Counter()
            frame_map = []
            with target.open("wb") as out:
                writer = Writer(out, enable_crcs=True, enable_data_crcs=True)
                writer.start(profile="ros2", library="hc-episode-training-mcap/1")
                ids, channels = {}, {}
                for topic in (*JOINT_FEATURES, *IMAGE_TOPICS.values(), *PARAMETERS):
                    schema = schemas[topic]
                    if schema.id not in ids:
                        ids[schema.id] = writer.register_schema(
                            schema.name, schema.encoding, schema.data
                        )
                    channels[topic] = writer.register_channel(topic, "cdr", ids[schema.id])
                for topic in PARAMETERS:
                    before = [v for v in parameters[topic] if v[0] < first]
                    within = [v for v in parameters[topic] if first <= v[0] < end]
                    values = before[-1:] + within
                    if not values:
                        raise ValueError(f"MCAP_CAMERA_PARAMETER_MISSING: {topic}")
                    for stamp, data in values:
                        writer.add_message(channels[topic], stamp, data, stamp)
                        counts[topic] += 1
                for i, (stamp, _, row) in enumerate(group):
                    checkpoint()
                    sec, ns = divmod(stamp, 10**9)
                    header = {"stamp": {"sec": sec, "nanosec": ns}, "frame_id": ""}
                    for topic, feature in JOINT_FEATURES.items():
                        msg = joint_payload(row, feature, features[feature]["names"], header)
                        writer.add_message(
                            channels[topic], stamp, encoders[schemas[topic].name](msg), stamp, i
                        )
                        counts[topic] += 1
                    for feature, body, fmt in zip(
                        (RGB, DEPTH), next(media), ("jpeg", "16UC1; png"), strict=True
                    ):
                        topic = IMAGE_TOPICS[feature]
                        msg = {"header": {**header, "frame_id": "eye"}, "data": body, "format": fmt}
                        writer.add_message(
                            channels[topic], stamp, encoders[schemas[topic].name](msg), stamp, i
                        )
                        counts[topic] += 1
                    record = {
                        "frame_index": i,
                        "parent_frame_index": row["frame_index"],
                        "source_timestamp_ns": stamp,
                        "video_frame_index": row.get("hc.video_frame_index", row["frame_index"]),
                    }
                    if row.get("hc.action_source_origins"):
                        record["action_source"] = json.loads(row["hc.action_source_origins"])
                    frame_map.append(record)
                writer.add_metadata("hc.capture.selection", {"document": canonical(doc).decode()})
                writer.finish()
            target.with_name(target.stem + "-frames.json").write_bytes(canonical(frame_map))
            members.append({**doc, "path": target.name, "message_counts": dict(counts)})



def _episode_base_task(package, fallback_task):
    try:
        with package.file("meta/tasks.parquet") as path:
            rows = pq.read_table(path).to_pylist()
    except Exception:
        return fallback_task
    by_idx = {r["task_index"]: r["task"] for r in rows if "task_index" in r and "task" in r}
    if 0 in by_idx and by_idx[0]:
        return by_idx[0]
    if by_idx:
        first = next(iter(by_idx.values()))
        if first:
            return first
    return fallback_task


def _encode_cdr_int32(value: int) -> bytes:
    return b"\x00\x01\x00\x00" + struct.pack("<i", int(value))


def _encode_cdr_string(value: str) -> bytes:
    raw = value.encode("utf-8") + b"\x00"
    return b"\x00\x01\x00\x00" + struct.pack("<I", len(raw)) + raw


def _resolve_stage_ids(raw_doc: dict, kept_tags) -> tuple[dict[str, int], dict[str, str]]:
    schema_nodes = raw_doc.get("tag_schema", {}).get("document", {}).get("nodes") or ()
    schema_by_id = {
        n["tag_id"]: (idx, n.get("display_name") or n.get("code") or n["tag_id"])
        for idx, n in enumerate(schema_nodes, 1)
    }
    stage_map: dict[str, str] = {"0": "未标注"}
    tag_id_to_stage: dict[str, int] = {}
    default_ids = dict(_DEFAULT_STAGE_IDS)

    if kept_tags and all(tag.tag_id in schema_by_id for tag in kept_tags):
        for idx, n in enumerate(schema_nodes, 1):
            tag_id_to_stage[n["tag_id"]] = idx
            stage_map[str(idx)] = n.get("display_name") or n.get("code") or n["tag_id"]
    elif any((tag.label or tag.tag_id) in default_ids for tag in kept_tags):
        label_to_id = dict(default_ids)
        for name, sid in _DEFAULT_STAGE_IDS:
            stage_map[str(sid)] = name
        next_id = len(_DEFAULT_STAGE_IDS) + 1
        for tag in kept_tags:
            if tag.tag_id in tag_id_to_stage:
                continue
            label = tag.label or tag.tag_id
            if label in label_to_id:
                sid = label_to_id[label]
            else:
                sid = next_id
                next_id += 1
                label_to_id[label] = sid
                stage_map[str(sid)] = label
            tag_id_to_stage[tag.tag_id] = sid
    else:
        next_id = 1
        for tag in kept_tags:
            if tag.tag_id in tag_id_to_stage:
                continue
            tag_id_to_stage[tag.tag_id] = next_id
            stage_map[str(next_id)] = tag.label or tag.tag_id
            next_id += 1
    return tag_id_to_stage, dict(sorted(stage_map.items(), key=lambda kv: int(kv[0])))


def _build_mcap_annotations(selected, emitted, *, task_name=None):
    annotation_file = getattr(selected, "annotation_file", None)
    if annotation_file is None:
        return None
    import hashlib

    from hc_data_platform.annotation.subtasks import verify_snapshot

    from .exports.outcome import outcome_fields

    receipt = annotation_file.file
    if hashlib.sha256(annotation_file.content).hexdigest() != receipt.content_sha256:
        raise ValueError("EXPORT_ANNOTATION_HASH_MISMATCH")
    raw_doc = json.loads(annotation_file.content)
    saved = verify_snapshot(raw_doc, selected.package.receipt.data)
    track = getattr(selected, "track", None)
    selected_ids = set(track.annotation_ids) if track and track.annotation_ids else set()
    if selected_ids:
        kept_tags = [tag for tag in saved.tags if tag.annotation_id in selected_ids]
    else:
        kept_tags = list(saved.tags)
    kept_tags.sort(key=lambda tag: (tag.start_step, tag.end_step, tag.annotation_id))
    tag_id_to_stage, stage_map = _resolve_stage_ids(raw_doc, kept_tags)

    frame_count = len(emitted)
    frame_stages = [0] * frame_count
    segments = []
    for tag in kept_tags:
        matched_i = [
            i
            for i, (_stamp, frame, _matched) in enumerate(emitted)
            if tag.start_step <= frame["parent_frame_index"] < tag.end_step
        ]
        if not matched_i:
            continue
        sid = tag_id_to_stage[tag.tag_id]
        label = tag.label or stage_map.get(str(sid)) or tag.tag_id
        frame_start = matched_i[0]
        frame_end = matched_i[-1] + 1
        keyframe = matched_i[-1]
        start_ns = emitted[frame_start][0]
        end_ns = emitted[keyframe][1]["end_ns"]
        for i in matched_i:
            frame_stages[i] = sid
        segments.append(
            {
                "stage": sid,
                "label": label,
                "start_frame": frame_start,
                "end_frame": frame_end,
                "keyframe": keyframe,
                "start_ns": start_ns,
                "end_ns": end_ns,
            }
        )
    annotations_doc = {
        "format": "hc-mcap-annotations/2",
        "task": task_name,
        "outcome": outcome_fields(saved.episode_outcome)["episode_outcome"],
        "frame_count": frame_count,
        "stage_map": stage_map,
        "segments": segments,
    }
    return annotations_doc, frame_stages, stage_map




# Exact X1 waist kinematic chain from hc_tj_robot.urdf:
#   leg_1: base_link -> leg_1_Link, origin=(0.14903, -0.072533, 0.347), axis=(0, -1, 0)
#   leg_2: leg_1_Link -> leg_2_Link, origin=(0.0026826, 0.00018389, 0.37383), axis=(0, 1, 0)
#   zhi:   leg_2_Link -> zhi_Link,   origin=(0.0, -0.0066, 0.35), axis=(0, 1, 0)
_X1_WAIST_CHAIN = (
    ((0.14903, -0.072533, 0.347), -1.0),
    ((0.0026826, 0.00018389, 0.37383), 1.0),
    ((0.0, -0.0066, 0.35), 1.0),
)


def _quat_xyzw_to_matrix(qx: float, qy: float, qz: float, qw: float) -> np.ndarray:
    norm = math.sqrt(qx * qx + qy * qy + qz * qz + qw * qw)
    if norm <= 0.0 or not math.isfinite(norm):
        raise ValueError("LEGACY_X1_EXTRINSICS_INVALID_QUATERNION")
    x, y, z, w = qx / norm, qy / norm, qz / norm, qw / norm
    return np.array(
        [
            [1.0 - 2.0 * (y * y + z * z), 2.0 * (x * y - z * w), 2.0 * (x * z + y * w)],
            [2.0 * (x * y + z * w), 1.0 - 2.0 * (x * x + z * z), 2.0 * (y * z - x * w)],
            [2.0 * (x * z - y * w), 2.0 * (y * z + x * w), 1.0 - 2.0 * (x * x + y * y)],
        ],
        dtype=np.float64,
    )


def _rot_matrix_to_quat_xyzw(rot: np.ndarray) -> tuple[float, float, float, float]:
    trace = float(rot[0, 0] + rot[1, 1] + rot[2, 2])
    if trace > 0.0:
        s = math.sqrt(trace + 1.0) * 2.0
        w = 0.25 * s
        x = float(rot[2, 1] - rot[1, 2]) / s
        y = float(rot[0, 2] - rot[2, 0]) / s
        z = float(rot[1, 0] - rot[0, 1]) / s
    elif rot[0, 0] > rot[1, 1] and rot[0, 0] > rot[2, 2]:
        s = math.sqrt(1.0 + float(rot[0, 0] - rot[1, 1] - rot[2, 2])) * 2.0
        w = float(rot[2, 1] - rot[1, 2]) / s
        x = 0.25 * s
        y = float(rot[0, 1] + rot[1, 0]) / s
        z = float(rot[0, 2] + rot[2, 0]) / s
    elif rot[1, 1] > rot[2, 2]:
        s = math.sqrt(1.0 + float(rot[1, 1] - rot[0, 0] - rot[2, 2])) * 2.0
        w = float(rot[0, 2] - rot[2, 0]) / s
        x = float(rot[0, 1] + rot[1, 0]) / s
        y = 0.25 * s
        z = float(rot[1, 2] + rot[2, 1]) / s
    else:
        s = math.sqrt(1.0 + float(rot[2, 2] - rot[0, 0] - rot[1, 1])) * 2.0
        w = float(rot[1, 0] - rot[0, 1]) / s
        x = float(rot[0, 2] + rot[2, 0]) / s
        y = float(rot[1, 2] + rot[2, 1]) / s
        z = 0.25 * s
    norm = math.sqrt(x * x + y * y + z * z + w * w)
    if norm <= 0.0:
        raise ValueError("LEGACY_X1_EXTRINSICS_INVALID_ROTATION")
    x, y, z, w = x / norm, y / norm, z / norm, w / norm
    if w < 0.0:
        x, y, z, w = -x, -y, -z, -w
    return (x, y, z, w)


def _x1_base_to_zhi_transform(leg_1: float, leg_2: float, zhi: float) -> np.ndarray:
    """Compute 4x4 homogeneous transform T_base_link^zhi_Link from X1 waist joints."""
    mat = np.eye(4, dtype=np.float64)
    for (ox, oy, oz), sign in _X1_WAIST_CHAIN:
        angle = sign * (leg_1 if sign < 0 else (leg_2 if ox > 0 else zhi))
        ca, sa = math.cos(angle), math.sin(angle)
        step = np.array(
            [
                [ca, 0.0, sa, ox],
                [0.0, 1.0, 0.0, oy],
                [-sa, 0.0, ca, oz],
                [0.0, 0.0, 0.0, 1.0],
            ],
            dtype=np.float64,
        )
        mat = mat @ step
    return mat


def _parse_legacy_camera_calibration(raw_text: str) -> dict:
    """Parse legacy hc_camera_calibration/v1 JSON into CameraInfo numeric fields."""
    value = json.loads(raw_text)
    if value.get("schema") != "hc_camera_calibration/v1":
        raise ValueError(f"LEGACY_X1_CALIBRATION_SCHEMA_INVALID: {value.get('schema')!r}")
    color_res = value["resolution"]["color"]
    width, height = int(color_res["width"]), int(color_res["height"])
    if width <= 0 or height <= 0:
        raise ValueError("LEGACY_X1_CALIBRATION_RESOLUTION_INVALID")
    rgb = value["rgb"]
    fx, fy, cx, cy = float(rgb["fx"]), float(rgb["fy"]), float(rgb["cx"]), float(rgb["cy"])
    if not all(math.isfinite(v) for v in (fx, fy, cx, cy)) or min(fx, fy) <= 0.0:
        raise ValueError("LEGACY_X1_CALIBRATION_INTRINSIC_INVALID")
    if rgb.get("distortion_order") != ["k1", "k2", "p1", "p2", "k3"]:
        raise ValueError(f"LEGACY_X1_CALIBRATION_DISTORTION_ORDER: {rgb.get('distortion_order')!r}")
    d = [float(v) for v in rgb["distortion_coefficients"]]
    if len(d) != 5 or not all(math.isfinite(v) for v in d):
        raise ValueError("LEGACY_X1_CALIBRATION_DISTORTION_INVALID")
    return {
        "width": width,
        "height": height,
        "distortion_model": "plumb_bob",
        "d": d,
        "k": [fx, 0.0, cx, 0.0, fy, cy, 0.0, 0.0, 1.0],
        "r": [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0],
        "p": [fx, 0.0, cx, 0.0, 0.0, fy, cy, 0.0, 0.0, 0.0, 1.0, 0.0],
    }


def _parse_legacy_extrinsics(raw_text: str) -> np.ndarray:
    """Parse legacy hc_robot_camera_extrinsics/v1 JSON into 4x4 T_zhi_Link^camera_head."""
    value = json.loads(raw_text)
    if value.get("schema") != "hc_robot_camera_extrinsics/v1":
        raise ValueError(f"LEGACY_X1_EXTRINSICS_SCHEMA_INVALID: {value.get('schema')!r}")
    if value.get("common_frame") != "zhi_Link":
        raise ValueError(f"LEGACY_X1_EXTRINSICS_COMMON_FRAME: {value.get('common_frame')!r}")
    matches_tf = [
        item
        for item in value.get("transforms", ())
        if item.get("parent_frame") == "zhi_Link" and item.get("child_frame") == "camera_head"
    ]
    if len(matches_tf) != 1:
        raise ValueError("LEGACY_X1_EXTRINSICS_CAMERA_HEAD_REQUIRED")
    tf = matches_tf[0]
    tx, ty, tz = (float(v) for v in tf["translation_m"])
    if not all(math.isfinite(v) for v in (tx, ty, tz)):
        raise ValueError("LEGACY_X1_EXTRINSICS_TRANSLATION_INVALID")
    qx, qy, qz, qw = (float(v) for v in tf["rotation_xyzw"])
    norm = math.sqrt(qx * qx + qy * qy + qz * qz + qw * qw)
    if not math.isclose(norm, 1.0, rel_tol=0.0, abs_tol=1e-4):
        raise ValueError("LEGACY_X1_EXTRINSICS_QUATERNION_UNNORMALIZED")
    mat = np.eye(4, dtype=np.float64)
    mat[:3, :3] = _quat_xyzw_to_matrix(qx, qy, qz, qw)
    mat[:3, 3] = (tx, ty, tz)
    return mat


def _target_joint_names(provenance: dict, topic: str) -> tuple[str, ...] | None:
    cfg = provenance.get("config") or {}
    if topic == "/observation/joint_states":
        names = cfg.get("state_joint_names")
        if not names:
            names = ((cfg.get("semantic_output") or {}).get("features") or {}).get(
                "observation.state", {}
            ).get("names")
    elif topic == "/action/joint_states":
        names = cfg.get("action_joint_names")
        if not names:
            names = ((cfg.get("semantic_output") or {}).get("features") or {}).get(
                "action", {}
            ).get("names")
    else:
        return None
    if isinstance(names, (list, tuple)) and names:
        return tuple(str(n) for n in names)
    return None


def _decode_cdr_ros_msg(schema: Schema, raw_bytes: bytes, decoder):
    return decoder.probe(
        message_encoding="cdr",
        schema_encoding=schema.encoding,
        schema_name=schema.name,
        schema_data=schema.data,
        message_data=raw_bytes,
    )


def _extract_string_from_cdr(schema: Schema, raw_bytes: bytes, decoder) -> str:
    from .mcap_images import get_field

    val = _decode_cdr_ros_msg(schema, raw_bytes, decoder)
    data = get_field(val, "data", None)
    if not isinstance(data, str):
        raise ValueError("LEGACY_X1_STRING_PAYLOAD_INVALID")
    return data


def _filter_joint_state_cdr(
    schema: Schema,
    raw_bytes: bytes,
    target_names: tuple[str, ...] | None,
    decoder,
    encoder,
    *,
    extract_waist: bool = False,
) -> tuple[bytes, tuple[float, float, float] | None]:
    from .mcap_images import get_field

    if target_names is None and not extract_waist:
        return raw_bytes, None
    val = _decode_cdr_ros_msg(schema, raw_bytes, decoder)
    raw_names = [str(n) for n in (get_field(val, "name", ()) or ())]
    raw_pos = [float(v) for v in (get_field(val, "position", ()) or ())]
    waist = None
    if extract_waist and all(w in raw_names for w in ("leg_1", "leg_2", "zhi")):
        waist = (
            raw_pos[raw_names.index("leg_1")],
            raw_pos[raw_names.index("leg_2")],
            raw_pos[raw_names.index("zhi")],
        )
    if target_names is None or tuple(raw_names) == target_names:
        return raw_bytes, waist
    if not (set(target_names) <= set(raw_names)):
        return raw_bytes, waist
    idx_map = {n: i for i, n in enumerate(raw_names)}
    raw_vel = list(get_field(val, "velocity", ()) or ())
    raw_eff = list(get_field(val, "effort", ()) or ())
    header = get_field(val, "header", {}) or {}
    stamp_obj = get_field(header, "stamp", {}) or {}
    msg_dict = {
        "header": {
            "stamp": {
                "sec": int(get_field(stamp_obj, "sec", 0)),
                "nanosec": int(get_field(stamp_obj, "nanosec", 0)),
            },
            "frame_id": str(get_field(header, "frame_id", "")),
        },
        "name": list(target_names),
        "position": [float(raw_pos[idx_map[n]]) for n in target_names],
        "velocity": (
            [float(raw_vel[idx_map[n]]) for n in target_names]
            if len(raw_vel) == len(raw_names)
            else []
        ),
        "effort": (
            [float(raw_eff[idx_map[n]]) for n in target_names]
            if len(raw_eff) == len(raw_names)
            else []
        ),
    }
    return encoder(msg_dict), waist


def _build_camera_info_msg(cal: dict, stamp: int, frame_id: str = "camera_head") -> dict:
    sec, ns = divmod(int(stamp), 10**9)
    return {
        "header": {"stamp": {"sec": sec, "nanosec": ns}, "frame_id": frame_id},
        "height": int(cal["height"]),
        "width": int(cal["width"]),
        "distortion_model": str(cal["distortion_model"]),
        "d": list(cal["d"]),
        "k": list(cal["k"]),
        "r": list(cal["r"]),
        "p": list(cal["p"]),
        "binning_x": 0,
        "binning_y": 0,
        "roi": {"x_offset": 0, "y_offset": 0, "height": 0, "width": 0, "do_rectify": False},
    }


def _build_transform_stamped_msg(
    mat: np.ndarray,
    stamp: int,
    *,
    parent_frame: str = "base_link",
    child_frame: str = "camera_head",
) -> dict:
    sec, ns = divmod(int(stamp), 10**9)
    qx, qy, qz, qw = _rot_matrix_to_quat_xyzw(mat[:3, :3])
    return {
        "header": {"stamp": {"sec": sec, "nanosec": ns}, "frame_id": parent_frame},
        "child_frame_id": child_frame,
        "transform": {
            "translation": {
                "x": float(mat[0, 3]),
                "y": float(mat[1, 3]),
                "z": float(mat[2, 3]),
            },
            "rotation": {"x": qx, "y": qy, "z": qz, "w": qw},
        },
    }


def write_x1_aligned_episodes(
    root,
    members,
    selected,
    provenance,
    file,
    source_path,
    kept,
    outcome,
    checkpoint,
    *,
    action_labels=None,
    legacy_sync=False,
    split_annotations=True,
    normalize_legacy_x1=False,
):
    """Align all present X1 topics onto the selected 30 Hz frame grid as CDR ROS2 MCAPs."""
    from bisect import bisect_right
    from pathlib import Path

    from hc_data_platform.alignment.timing import JOINT_MATCH_MS
    from hc_data_platform.continuous_recordings.joint_normalization import (
        HANDS,
        X1_AUX_TOPICS,
        X1_CAMERAS,
        nearest_index,
    )
    from hc_data_platform.continuous_recordings.mcap_native import decoded
    from hc_data_platform.verification.ports import McapRos2DecoderProbe

    from .mcap_images import get_field
    from .x1_aligned import (
        X1_ALL_TOPICS,
        detect_active_cameras,
        extract_compressed_image,
        fast_cdr_header_stamp,
    )

    action_labels = action_labels or {}
    joint_match_ns = (20 if legacy_sync else JOINT_MATCH_MS) * 1_000_000
    camera_info_topics = {X1_CAMERAS[cam]["camera_info"] for cam in X1_CAMERAS}
    extrinsics_topics = {X1_CAMERAS[cam]["extrinsics"] for cam in X1_CAMERAS}
    image_topics = {X1_CAMERAS[cam][role] for cam in X1_CAMERAS for role in ("color", "depth")}
    metadata_topics = camera_info_topics | extrinsics_topics

    decoder = McapRos2DecoderProbe()
    schemas: dict[str, Schema] = {}
    source_schemas: dict[str, Schema] = {}
    json_encoders: dict[str, object] = {}
    legacy_cal_raw: tuple[Schema, str, bytes] | None = None
    scan_topics = (
        {*X1_ALL_TOPICS, LEGACY_HEAD_CALIBRATION_TOPIC} if normalize_legacy_x1 else set(X1_ALL_TOPICS)
    )
    records: dict[str, list[tuple[int, int]]] = {}
    topic_counts: Counter = Counter()
    source_file = Path(source_path)
    stash_cdr_blobs = source_file.stat().st_size <= 512 * 1024**2
    stashed_blobs: dict[tuple[str, int], bytes] = {}

    # Phase 1: index timestamps/schemas and stash <=512 MiB CDR payloads to skip a 2nd pass.
    with source_file.open("rb") as stream:
        reader = make_reader(stream, validate_crcs=True)
        for schema, channel, msg in reader.iter_messages(log_time_order=False):
            checkpoint()
            topic = channel.topic
            if topic not in scan_topics:
                continue
            if schema is None:
                raise ValueError(f"MCAP_ROS_SCHEMA_REQUIRED: {topic}")
            kind = ros_type(schema.name)
            if normalize_legacy_x1 and topic == LEGACY_HEAD_CALIBRATION_TOPIC:
                if legacy_cal_raw is None:
                    legacy_cal_raw = (schema, channel.message_encoding, msg.data)
                continue
            if topic not in schemas:
                source_schemas[topic] = schema
                if channel.message_encoding == "json":
                    if kind not in _ROS_DEFINITIONS:
                        raise ValueError(f"MCAP_ROS_SCHEMA_REQUIRED: {topic}")
                    defn = _ROS_DEFINITIONS[kind]
                    schemas[topic] = Schema(
                        id=schema.id,
                        name=kind,
                        encoding="ros2msg",
                        data=defn.encode(),
                    )
                    json_encoders[topic] = serialize_dynamic(kind, defn)[kind]
                elif (channel.message_encoding, schema.encoding) == ("cdr", "ros2msg"):
                    schemas[topic] = Schema(
                        id=schema.id,
                        name=kind,
                        encoding="ros2msg",
                        data=schema.data,
                    )
                else:
                    raise ValueError(f"MCAP_ROS_SCHEMA_REQUIRED: {topic}")
            if channel.message_encoding == "json" and stash_cdr_blobs:
                stash_cdr_blobs = False
                stashed_blobs.clear()
            if (
                normalize_legacy_x1
                and topic == HEAD_EXTRINSICS_TOPIC
                and kind == "std_msgs/msg/String"
            ):
                stamp = int(msg.log_time)
            else:
                stamp = fast_cdr_header_stamp(
                    schema, channel, msg, decoder, metadata=(topic in metadata_topics)
                )
            idx = topic_counts[topic]
            topic_counts[topic] = idx + 1
            records.setdefault(topic, []).append((stamp, idx))
            if stash_cdr_blobs:
                stashed_blobs[(topic, idx)] = msg.data

    if action_labels and "/action/joint_states" not in schemas:
        defn = _ROS_DEFINITIONS["sensor_msgs/msg/JointState"]
        schemas["/action/joint_states"] = Schema(
            id=0,
            name="sensor_msgs/msg/JointState",
            encoding="ros2msg",
            data=defn.encode(),
        )

    legacy_camera_info = None
    legacy_cam_info_encoder = None
    legacy_tf_encoder = None
    if normalize_legacy_x1:
        if topic_counts.get(HEAD_CAMERA_INFO_TOPIC, 0) == 0 and legacy_cal_raw is not None:
            cal_schema, cal_enc, cal_bytes = legacy_cal_raw
            if cal_enc == "json":
                cal_text = json.loads(cal_bytes)["data"]
            else:
                cal_text = _extract_string_from_cdr(cal_schema, cal_bytes, decoder)
            legacy_camera_info = _parse_legacy_camera_calibration(cal_text)
            cam_info_defn = _ROS_DEFINITIONS["sensor_msgs/msg/CameraInfo"]
            schemas[HEAD_CAMERA_INFO_TOPIC] = Schema(
                id=0,
                name="sensor_msgs/msg/CameraInfo",
                encoding="ros2msg",
                data=cam_info_defn.encode(),
            )
            legacy_cam_info_encoder = serialize_dynamic(
                "sensor_msgs/msg/CameraInfo", cam_info_defn
            )["sensor_msgs/msg/CameraInfo"]
        if (
            HEAD_EXTRINSICS_TOPIC in source_schemas
            and ros_type(source_schemas[HEAD_EXTRINSICS_TOPIC].name) == "std_msgs/msg/String"
        ):
            tf_defn = _ROS_DEFINITIONS["geometry_msgs/msg/TransformStamped"]
            schemas[HEAD_EXTRINSICS_TOPIC] = Schema(
                id=0,
                name="geometry_msgs/msg/TransformStamped",
                encoding="ros2msg",
                data=tf_defn.encode(),
            )
            legacy_tf_encoder = serialize_dynamic(
                "geometry_msgs/msg/TransformStamped", tf_defn
            )["geometry_msgs/msg/TransformStamped"]

    active_cameras = detect_active_cameras(topic_counts, require_rgbd_metadata=False)
    active_cam_topics = {
        X1_CAMERAS[cam][role]
        for cam in active_cameras
        for role in ("color", "depth", "camera_info", "extrinsics")
        if topic_counts.get(X1_CAMERAS[cam][role], 0) > 0
    }
    if legacy_camera_info is not None:
        active_cam_topics.add(HEAD_CAMERA_INFO_TOPIC)
    present_topics = tuple(
        t
        for t in X1_ALL_TOPICS
        if (
            t in {"/observation/joint_states"}
            or (t == "/action/joint_states" and (topic_counts[t] > 0 or bool(action_labels)))
            or (t in HANDS and topic_counts[t] > 0)
            or (t in X1_AUX_TOPICS and topic_counts[t] > 0)
            or (t in active_cam_topics)
        )
    )
    for topic in ("/observation/joint_states", "/action/joint_states"):
        if topic not in present_topics:
            raise ValueError(f"MCAP_REQUIRED_SIGNAL_MISSING: {topic}")

    sorted_times: dict[str, list[int]] = {}
    sorted_indices: dict[str, list[int]] = {}
    for topic, items in records.items():
        items.sort(key=lambda pair: (pair[0], pair[1]))
        sorted_times[topic] = [pair[0] for pair in items]
        sorted_indices[topic] = [pair[1] for pair in items]

    action_encoder = None
    if action_labels:
        action_schema = schemas["/action/joint_states"]
        action_encoder = serialize_dynamic(
            action_schema.name, action_schema.data.decode()
        )[action_schema.name]

    def match_topic(topic: str, stamp: int):
        times = sorted_times.get(topic, ())
        if topic == "/action/joint_states":
            idx = nearest_index(times, stamp, joint_match_ns) if times else None
            if (legacy_sync or idx is None) and stamp in action_labels:
                sample, ref = action_labels[stamp]
                ref_stamp = ref["capture_time_ns"]
                sec, ns = divmod(ref_stamp, 10**9)
                msg_dict = {
                    "header": {"stamp": {"sec": sec, "nanosec": ns}, "frame_id": ""},
                    "name": list(sample["name"]),
                    "position": [float(v) for v in sample["position"]],
                    "velocity": [],
                    "effort": [],
                }
                return ("raw", action_encoder(msg_dict))
            if idx is None:
                return None
            return ("blob", sorted_indices[topic][idx])
        if topic == HEAD_CAMERA_INFO_TOPIC and legacy_camera_info is not None:
            return ("synth_camera_info", 0)
        if not times:
            return None
        if topic in HANDS:
            idx = nearest_index(times, stamp, 150_000_000)
        elif topic in image_topics:
            idx = nearest_index(times, stamp, 50_000_000)
        elif topic in camera_info_topics:
            pos = bisect_right(times, stamp) - 1
            idx = pos if pos >= 0 else 0
        elif topic in extrinsics_topics:
            idx = nearest_index(times, stamp, joint_match_ns)
            if idx is None:
                pos = bisect_right(times, stamp) - 1
                idx = pos if pos >= 0 else 0
        else:
            idx = nearest_index(times, stamp, joint_match_ns)
        if idx is None:
            return None
        return ("blob", sorted_indices[topic][idx])

    selected_rows = sorted(kept.items())
    package = selected.package
    data_ref = (
        package.receipt.data.model_dump(mode="json")
        if getattr(package.receipt, "data", None) is not None
        else None
    )
    annotation_rev = selected.annotation_file.file.revision if selected.annotation_file else None
    semantic_output = (provenance.get("config") or {}).get("semantic_output")

    segments_emitted = []
    grouped_rows = (
        (
            list(grouped)
            for _, grouped in groupby(selected_rows, key=lambda item: item[1]["segment"])
        )
        if split_annotations
        else ([selected_rows] if selected_rows else ())
    )
    for group in grouped_rows:
        emitted = []
        for stamp, frame in group:
            checkpoint()
            matched = {}
            for topic in present_topics:
                res = match_topic(topic, stamp)
                if res is None:
                    matched = None
                    break
                matched[topic] = res
            if matched is None:
                continue
            emitted.append((stamp, frame, matched))
        if emitted:
            segments_emitted.append(emitted)

    needed_blobs: set[tuple[str, int]] = {
        (topic, val)
        for seg in segments_emitted
        for _, _, matched in seg
        for topic, (kind, val) in matched.items()
        if kind == "blob"
    }

    # Phase 2: reuse Phase 1 CDR payloads when available, else scan the verified MCAP.
    payloads: dict[tuple[str, int], bytes] = {}
    if needed_blobs and stash_cdr_blobs:
        for key_pair in needed_blobs:
            payloads[key_pair] = stashed_blobs[key_pair]
        stashed_blobs.clear()
    elif needed_blobs:
        stashed_blobs.clear()
        pass2_counts: Counter = Counter()
        with Path(source_path).open("rb") as stream:
            reader = make_reader(stream, validate_crcs=False)
            for schema, channel, msg in reader.iter_messages(log_time_order=False):
                checkpoint()
                topic = channel.topic
                if topic not in X1_ALL_TOPICS:
                    continue
                idx = pass2_counts[topic]
                pass2_counts[topic] = idx + 1
                if (topic, idx) in needed_blobs:
                    if topic in json_encoders:
                        if topic in image_topics:
                            val = decoded(schema, channel, msg, decoder)
                            header = get_field(val, "header", {}) or {}
                            stamp_obj = get_field(header, "stamp", {}) or {}
                            fmt, raw_bytes = extract_compressed_image(
                                schema,
                                channel,
                                msg,
                                decoder,
                                depth=topic.endswith("/depth/compressed"),
                            )
                            payloads[(topic, idx)] = json_encoders[topic](
                                {
                                    "header": {
                                        "stamp": {
                                            "sec": int(get_field(stamp_obj, "sec", 0)),
                                            "nanosec": int(get_field(stamp_obj, "nanosec", 0)),
                                        },
                                        "frame_id": str(get_field(header, "frame_id", "")),
                                    },
                                    "format": fmt,
                                    "data": raw_bytes,
                                }
                            )
                        else:
                            payloads[(topic, idx)] = json_encoders[topic](
                                decoded(schema, channel, msg, decoder)
                            )
                    else:
                        payloads[(topic, idx)] = msg.data
                    if len(payloads) == len(needed_blobs):
                        break

    for emitted in segments_emitted:
        first_stamp, first_frame, _ = emitted[0]
        end_stamp = emitted[-1][1]["end_ns"]
        target = root / f"episode-{len(members):06d}.mcap"
        if split_annotations:
            span = {**first_frame, "start_ns": first_stamp, "end_ns": end_stamp}
        else:
            span = {
                **first_frame,
                "segment": 0,
                "start_ns": first_stamp,
                "end_ns": end_stamp,
                "task": _episode_base_task(package, first_frame["task"]),
            }
            span.pop("annotation_id", None)
        annotation_bundle = _build_mcap_annotations(selected, emitted, task_name=span.get("task"))
        if annotation_bundle is not None:
            annotations_doc, frame_stages, stage_map = annotation_bundle
            exported_topics = [*present_topics, ANNOTATION_INFO_TOPIC, ANNOTATION_STAGE_TOPIC]
        else:
            annotations_doc = frame_stages = stage_map = None
            exported_topics = list(present_topics)
        doc = {
            "format": "hc-x1-aligned-mcap/1",
            "span": span,
            **outcome,
            "data": data_ref,
            "output": semantic_output,
            "parser": provenance.get("format"),
            "source_sha256": provenance["selected_mcap"]["source_sha256"],
            "selected_sha256": file.object.sha256,
            "annotation_revision": annotation_rev,
            "active_cameras": list(active_cameras),
            "topics": exported_topics,
            "topic_policy": "x1_aligned_topics/v1",
        }
        counts = Counter()
        with target.open("wb") as out:
            writer = Writer(out, enable_crcs=True, enable_data_crcs=True)
            writer.start(profile="ros2", library="hc-x1-aligned-mcap/1")
            schema_ids, channels = {}, {}
            for topic in present_topics:
                schema = schemas[topic]
                if schema.name not in schema_ids:
                    schema_ids[schema.name] = writer.register_schema(
                        schema.name, schema.encoding, schema.data
                    )
                channels[topic] = writer.register_channel(topic, "cdr", schema_ids[schema.name])
            if annotations_doc is not None:
                for schema_name in ("std_msgs/msg/String", "std_msgs/msg/Int32"):
                    if schema_name not in schema_ids:
                        schema_ids[schema_name] = writer.register_schema(
                            schema_name,
                            "ros2msg",
                            _ROS_DEFINITIONS[schema_name].encode(),
                        )
                channels[ANNOTATION_INFO_TOPIC] = writer.register_channel(
                    ANNOTATION_INFO_TOPIC,
                    "cdr",
                    schema_ids["std_msgs/msg/String"],
                )
                channels[ANNOTATION_STAGE_TOPIC] = writer.register_channel(
                    ANNOTATION_STAGE_TOPIC,
                    "cdr",
                    schema_ids["std_msgs/msg/Int32"],
                    metadata=stage_map,
                )
                info_json = json.dumps(stage_map, ensure_ascii=False, separators=(",", ":"))
                writer.add_message(
                    channels[ANNOTATION_INFO_TOPIC],
                    first_stamp,
                    _encode_cdr_string(info_json),
                    first_stamp,
                    0,
                )
                counts[ANNOTATION_INFO_TOPIC] += 1
            joint_targets = (
                {
                    jt: _target_joint_names(provenance, jt)
                    for jt in ("/observation/joint_states", "/action/joint_states")
                }
                if normalize_legacy_x1
                else {}
            )
            joint_encoders = {}
            if normalize_legacy_x1:
                for jt in ("/observation/joint_states", "/action/joint_states"):
                    if joint_targets.get(jt) is not None and jt in schemas:
                        js_sc = schemas[jt]
                        joint_encoders[jt] = serialize_dynamic(
                            js_sc.name, js_sc.data.decode()
                        )[js_sc.name]
            filtered_joint_cache: dict[tuple[str, int], tuple[bytes, tuple[float, float, float] | None]] = {}
            t_zhi_cache: dict[int, np.ndarray] = {}
            for i, (stamp, _frame, matched) in enumerate(emitted):
                checkpoint()
                waist_angles = None
                if normalize_legacy_x1 and (
                    legacy_tf_encoder is not None
                    or joint_targets.get("/observation/joint_states") is not None
                ):
                    ok, ov = matched["/observation/joint_states"]
                    if ok == "blob":
                        cache_key = ("/observation/joint_states", ov)
                        if cache_key not in filtered_joint_cache:
                            obs_raw = payloads[cache_key]
                            filtered_joint_cache[cache_key] = _filter_joint_state_cdr(
                                schemas["/observation/joint_states"],
                                obs_raw,
                                joint_targets.get("/observation/joint_states"),
                                decoder,
                                joint_encoders.get("/observation/joint_states"),
                                extract_waist=(legacy_tf_encoder is not None),
                            )
                        waist_angles = filtered_joint_cache[cache_key][1]
                for topic in present_topics:
                    kind, val = matched[topic]
                    if kind == "raw":
                        payload = val
                    elif kind == "synth_camera_info":
                        payload = legacy_cam_info_encoder(
                            _build_camera_info_msg(legacy_camera_info, stamp, "camera_head")
                        )
                    elif (
                        normalize_legacy_x1
                        and topic in ("/observation/joint_states", "/action/joint_states")
                        and (joint_targets.get(topic) is not None or (topic == "/observation/joint_states" and legacy_tf_encoder is not None))
                    ):
                        cache_key = (topic, val)
                        if cache_key not in filtered_joint_cache:
                            filtered_joint_cache[cache_key] = _filter_joint_state_cdr(
                                schemas[topic],
                                payloads[cache_key],
                                joint_targets.get(topic),
                                decoder,
                                joint_encoders.get(topic),
                                extract_waist=False,
                            )
                        payload = filtered_joint_cache[cache_key][0]
                    elif (
                        normalize_legacy_x1
                        and topic == HEAD_EXTRINSICS_TOPIC
                        and legacy_tf_encoder is not None
                    ):
                        if val not in t_zhi_cache:
                            ext_sc = Schema(id=0, name="std_msgs/msg/String", encoding="ros2msg", data=_ROS_DEFINITIONS["std_msgs/msg/String"].encode())
                            ext_text = _extract_string_from_cdr(ext_sc, payloads[(topic, val)], decoder)
                            t_zhi_cache[val] = _parse_legacy_extrinsics(ext_text)
                        leg_1, leg_2, zhi = waist_angles if waist_angles is not None else (0.0, 0.0, 0.0)
                        t_base_cam = _x1_base_to_zhi_transform(leg_1, leg_2, zhi) @ t_zhi_cache[val]
                        payload = legacy_tf_encoder(
                            _build_transform_stamped_msg(
                                t_base_cam, stamp, parent_frame="base_link", child_frame="camera_head"
                            )
                        )
                    else:
                        payload = payloads[(topic, val)]
                    writer.add_message(channels[topic], stamp, payload, stamp, i)
                    counts[topic] += 1
                if annotations_doc is not None:
                    writer.add_message(
                        channels[ANNOTATION_STAGE_TOPIC],
                        stamp,
                        _encode_cdr_int32(frame_stages[i]),
                        stamp,
                        i,
                    )
                    counts[ANNOTATION_STAGE_TOPIC] += 1
            writer.add_metadata("hc.capture.selection", {"document": canonical(doc).decode()})
            if annotations_doc is not None:
                writer.add_metadata(
                    "hc.annotations",
                    {
                        "document": json.dumps(
                            annotations_doc,
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                            allow_nan=False,
                        )
                    },
                )
            writer.finish()
        members.append({**doc, "path": target.name, "message_counts": dict(counts)})
