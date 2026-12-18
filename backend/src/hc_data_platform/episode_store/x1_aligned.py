"""Shared helpers for X1 22-topic MCAP & HoloBrain aligned exports."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import math
import struct
from bisect import bisect_left
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from mcap.reader import make_reader

from hc_data_platform.continuous_recordings.joint_normalization import (
    HANDS,
    X1_AUX_TOPICS,
    X1_CAMERA_NAMES,
    X1_CAMERAS,
    capture_time,
    get_field,
    nearest_index,
)
from hc_data_platform.continuous_recordings.mcap_native import decoded
from hc_data_platform.continuous_recordings.mcap_selection import ros_type
from hc_data_platform.data_formats.baselines import (
    CAMERA_MAX_AGE_NS,
    CLOCK_DOMAIN_MAX_SKEW_NS,
    DEFAULT_ANCHOR_CAMERA,
    DEFAULT_CAPTURE_FPS,
    JOINT_MAX_AGE_NS,
    NANOSECONDS_PER_SECOND,
)
from hc_data_platform.data_formats.lerobot_layout import DATA_PATH
from hc_data_platform.hc_lerobot.recording_time import PHYSICAL_REPLAY_VERSIONS, source_aligned_grid
from hc_data_platform.verification.ports import McapRos2DecoderProbe

X1_ALL_TOPICS = (
    "/observation/joint_states",
    "/action/joint_states",
    *HANDS,
    *X1_AUX_TOPICS,
    *(
        X1_CAMERAS[cam][role]
        for cam in X1_CAMERA_NAMES
        for role in ("color", "depth", "camera_info", "extrinsics")
    ),
)

_METADATA_TOPICS = frozenset(
    X1_CAMERAS[cam][role]
    for cam in X1_CAMERA_NAMES
    for role in ("camera_info", "extrinsics")
)


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def detect_active_cameras(
    topics_with_counts,
    *,
    require_rgbd_metadata: bool = True,
    camera_specs: dict[str, dict[str, str]] | None = None,
    anchor_camera: str | None = None,
) -> tuple[str, ...]:
    """Detect active calibrated cameras from recorded topic counts."""
    if isinstance(topics_with_counts, dict):
        counts = {k: int(v) for k, v in topics_with_counts.items()}
    else:
        counts = {k: 1 for k in topics_with_counts}

    specs = camera_specs if camera_specs is not None else X1_CAMERAS
    if not specs:
        raise ValueError("X1_CAMERA_SPECS_EMPTY: no camera specifications configured")
    if anchor_camera is not None:
        if anchor_camera not in specs:
            raise ValueError(
                f"X1_ANCHOR_CAMERA_UNKNOWN: anchor_camera={anchor_camera!r} "
                f"not in configured cameras {sorted(specs)}"
            )
        anchor = anchor_camera
    else:
        anchor = DEFAULT_ANCHOR_CAMERA if DEFAULT_ANCHOR_CAMERA in specs else next(iter(specs))
    ordered = [anchor, *[c for c in specs if c != anchor]]

    active: list[str] = []
    for cam in ordered:
        roles = specs[cam]
        present = {role for role, topic in roles.items() if counts.get(topic, 0) > 0}
        if cam == anchor:
            required = {"color", "depth", "camera_info", "extrinsics"} if require_rgbd_metadata else {"color"}
            if not required <= present:
                missing = sorted(required - present)
                raise ValueError(f"X1_CAMERA_STREAMS_INCOMPLETE: {cam} missing={missing}")
            active.append(cam)
            continue
        if not present or present == {"extrinsics"}:
            continue
        if require_rgbd_metadata and present != {"color", "depth", "camera_info", "extrinsics"}:
            missing = sorted({"color", "depth", "camera_info", "extrinsics"} - present)
            raise ValueError(f"X1_CAMERA_STREAMS_INCOMPLETE: {cam} missing={missing}")
        if "color" in present:
            active.append(cam)
    return tuple(active)


def parse_camera_info(value) -> dict:
    """Parse ROS2 sensor_msgs/msg/CameraInfo ignoring header.stamp."""
    width = get_field(value, "width", None)
    height = get_field(value, "height", None)
    distortion_model = get_field(value, "distortion_model", None)
    d = get_field(value, "d", None)
    k = get_field(value, "k", None)

    if not _is_int(width) or not _is_int(height) or width <= 0 or height <= 0:
        raise ValueError("X1_CAMERA_INFO_INVALID: width and height must be positive integers")
    if not isinstance(distortion_model, str):
        raise ValueError("X1_CAMERA_INFO_INVALID: distortion_model must be a string")
    if k is None:
        raise ValueError("X1_CAMERA_INFO_INVALID: k is required")
    k_list = list(k)
    if len(k_list) != 9 or any(not _is_number(v) for v in k_list):
        raise ValueError("X1_CAMERA_INFO_INVALID: k must contain 9 finite numbers")
    if d is None:
        raise ValueError("X1_CAMERA_INFO_INVALID: d is required")
    d_list = list(d)
    if any(not _is_number(v) for v in d_list):
        raise ValueError("X1_CAMERA_INFO_INVALID: d must contain finite numbers")
    return {
        "width": int(width),
        "height": int(height),
        "distortion_model": distortion_model,
        "d": [float(v) for v in d_list],
        "k": [float(v) for v in k_list],
    }


def parse_transform_stamped(value) -> dict:
    """Parse ROS2 geometry_msgs/msg/TransformStamped and convert quaternion to wxyz."""
    header = get_field(value, "header", {})
    parent_frame_id = get_field(header, "frame_id", None)
    child_frame_id = get_field(value, "child_frame_id", None)
    if not isinstance(parent_frame_id, str) or not parent_frame_id.strip():
        raise ValueError("X1_TRANSFORM_INVALID: header.frame_id must be non-empty")
    if not isinstance(child_frame_id, str) or not child_frame_id.strip():
        raise ValueError("X1_TRANSFORM_INVALID: child_frame_id must be non-empty")
    transform = get_field(value, "transform", {})
    trans = get_field(transform, "translation", {})
    rot = get_field(transform, "rotation", {})
    coords = [
        get_field(trans, "x", None),
        get_field(trans, "y", None),
        get_field(trans, "z", None),
        get_field(rot, "x", None),
        get_field(rot, "y", None),
        get_field(rot, "z", None),
        get_field(rot, "w", None),
    ]
    if any(not _is_number(v) for v in coords):
        raise ValueError("X1_TRANSFORM_INVALID: transform coordinates must be finite numbers")
    tx, ty, tz, rx, ry, rz, rw = (float(v) for v in coords)
    if not np.isclose(np.linalg.norm([rx, ry, rz, rw]), 1.0, atol=1e-5):
        raise ValueError("HOLOBRAIN_CAMERA_QUATERNION_INVALID")
    return {
        "parent_frame_id": parent_frame_id,
        "child_frame_id": child_frame_id,
        "translation": [tx, ty, tz],
        "rotation_xyzw": [rx, ry, rz, rw],
        "rotation_wxyz": [rw, rx, ry, rz],
    }


def metadata_timestamp(value, message) -> int:
    """Timestamp for camera_info/extrinsics, tolerating static transient_local zero/old stamps."""
    stamp = get_field(get_field(value, "header", {}), "stamp", {})
    sec, ns = get_field(stamp, "sec", None), get_field(stamp, "nanosec", None)
    if type(sec) is int and type(ns) is int and 0 <= ns < NANOSECONDS_PER_SECOND:
        hdr = sec * NANOSECONDS_PER_SECOND + ns
        if hdr > 0 and abs(hdr - message.log_time) <= CLOCK_DOMAIN_MAX_SKEW_NS:
            return hdr
    return int(message.log_time)


HEADER_FIRST_ROS_TYPES = frozenset({
    "sensor_msgs/msg/JointState",
    "sensor_msgs/msg/CompressedImage",
    "sensor_msgs/msg/CameraInfo",
    "geometry_msgs/msg/TransformStamped",
    "geometry_msgs/msg/PoseStamped",
    "geometry_msgs/msg/TwistStamped",
})


def fast_cdr_header_stamp(schema, channel, message, decoder, *, metadata: bool = False) -> int:
    """Read header.stamp directly from CDR payload for header-first ROS2 messages."""
    if (
        channel.message_encoding == "cdr"
        and schema is not None
        and schema.encoding == "ros2msg"
        and ros_type(schema.name) in HEADER_FIRST_ROS_TYPES
        and len(message.data) >= 12
    ):
        fmt = "<iI" if (message.data[1] & 1) else ">iI"
        sec, ns = struct.unpack_from(fmt, message.data, 4)
        if metadata:
            if 0 <= ns < NANOSECONDS_PER_SECOND:
                hdr = sec * NANOSECONDS_PER_SECOND + ns
                if hdr > 0 and abs(hdr - message.log_time) <= CLOCK_DOMAIN_MAX_SKEW_NS:
                    return hdr
            return int(message.log_time)
        if not (0 <= ns < NANOSECONDS_PER_SECOND):
            raise ValueError(f"MCAP_CAPTURE_CLOCK_REQUIRED: log_time={message.log_time}")
        result = sec * NANOSECONDS_PER_SECOND + ns
        if result <= 0 or abs(result - message.log_time) > CLOCK_DOMAIN_MAX_SKEW_NS:
            raise ValueError(f"MCAP_CLOCK_DOMAIN_MISMATCH: header={result} log={message.log_time}")
        return result
    value = decoded(schema, channel, message, decoder)
    return metadata_timestamp(value, message) if metadata else capture_time(value, message)


def _slice_cdr_compressed_image_bytes(schema, channel, message) -> bytes | None:
    buf = message.data
    if (
        channel.message_encoding == "cdr"
        and schema is not None
        and schema.encoding == "ros2msg"
        and ros_type(schema.name) == "sensor_msgs/msg/CompressedImage"
        and len(buf) >= 24
    ):
        buf_len = len(buf)
        u32 = "<I" if (buf[1] & 1) else ">I"
        pos = 12
        fid_len = struct.unpack_from(u32, buf, pos)[0]
        pos = (pos + 4 + fid_len + 3) & ~3
        if pos + 4 <= buf_len:
            fmt_len = struct.unpack_from(u32, buf, pos)[0]
            pos = (pos + 4 + fmt_len + 3) & ~3
            if pos + 4 <= buf_len:
                data_len = struct.unpack_from(u32, buf, pos)[0]
                pos += 4
                if pos + data_len <= buf_len:
                    return bytes(buf[pos : pos + data_len])
    return None


def extract_compressed_image(
    schema,
    channel,
    message,
    decoder,
    *,
    depth: bool = False,
    jpeg_quality: int = 80,
) -> tuple[str, bytes]:
    """Extract (format, bytes) from CDR CompressedImage or hc-topic-video/v1 JSON messages."""
    sliced = _slice_cdr_compressed_image_bytes(schema, channel, message)
    if sliced is not None:
        return ("16UC1; png" if depth else "jpeg"), sliced
    val = decoded(schema, channel, message, decoder)
    if isinstance(val, dict) and "data_base64" in val:
        raw = base64.b64decode(val["data_base64"], validate=True)
        if depth:
            return "16UC1; png", raw
        if raw[:3] == b"\xff\xd8\xff":
            return "jpeg", raw
        if raw[:8] == b"\x89PNG\r\n\x1a\n":
            from PIL import Image

            buf = io.BytesIO()
            with Image.open(io.BytesIO(raw)) as img:
                img.convert("RGB").save(buf, format="JPEG", quality=jpeg_quality)
            return "jpeg", buf.getvalue()
        return str(val.get("encoding") or "jpeg"), raw
    fmt = get_field(val, "format", None) or ("16UC1; png" if depth else "jpeg")
    return str(fmt), bytes(get_field(val, "data", b""))


def fast_cdr_compressed_image_bytes(schema, channel, message, decoder, *, depth: bool = False) -> bytes:
    """Slice CompressedImage.data directly out of a CDR payload, or decode JSON/base64 fallback."""
    sliced = _slice_cdr_compressed_image_bytes(schema, channel, message)
    if sliced is not None:
        return sliced
    return extract_compressed_image(schema, channel, message, decoder, depth=depth)[1]


def original_mcap_fallback(package, storage=None):
    """Locate an unaligned original MCAP when selected_mcap is absent."""
    from . import original_export

    source = package.document("hc/source.json")
    if source.get("mcap", {}).get("source_profile") == "hc-episode-mcap/1":
        return None
    window = original_export.original_mcap_window(package)
    if window is not None:
        return window
    try:
        files = original_export.originals(package, storage)
    except ValueError:
        return None
    mcaps = [f for f in files if f.relative_path.lower().endswith(".mcap")]
    ros_originals = [f for f in mcaps if Path(f.relative_path).name == "originals.mcap"]
    if ros_originals:
        mcaps = ros_originals
    if len(mcaps) != 1:
        return None
    return mcaps[0], None, None


def unaligned_provenance(file) -> dict:
    """Construct synthetic provenance for an unaligned original MCAP."""
    return {
        "format": "hc-x1-unaligned-fallback/1",
        "source_object": {
            "path": file.relative_path,
            "object_key": file.object.key,
            "size": file.object.size,
            "sha256": file.object.sha256,
        },
        "selected_mcap": {
            "path": file.relative_path,
            "sha256": file.object.sha256,
            "source_sha256": file.object.sha256,
            "size_bytes": file.object.size,
        },
        "config": {
            "normalization": {
                "profile": "hc_tj_17dof/v1",
                "camera_mode": "calibrated",
            },
            "semantic_output": {},
        },
        "unaligned_source": True,
    }


@dataclass(frozen=True)
class ResolvedMcapSource:
    path: Path
    file: object
    provenance: dict
    audit_path: Path | None
    frames: dict
    replay_anchors: list | None
    is_unaligned: bool


def _package_has_file(package, relative_path: str) -> bool:
    manifest = getattr(package, "manifest", None)
    if manifest is not None and getattr(manifest, "files", None) is not None:
        return any(e.path == relative_path for e in manifest.files)
    try:
        with package.file(relative_path):
            return True
    except Exception:
        return False


def _unaligned_frames_and_anchors(
    local: Path,
    selected,
    start_ns: int | None,
    end_ns: int | None,
    *,
    compact_invalid: bool,
    split_annotations: bool,
    require_holobrain: bool,
    checkpoint,
):
    import pyarrow.parquet as pq

    package = selected.package
    try:
        info = package.document("meta/info.json") or {}
    except Exception:
        info = {}
    fps = int(info.get("fps") or DEFAULT_CAPTURE_FPS)

    decoder = McapRos2DecoderProbe()
    topic_counts: dict[str, int] = {}
    topic_stamps: dict[str, list[int]] = {}
    head_rgb_pairs: list[tuple[int, int]] = []
    head_rgb_topic = X1_CAMERAS[DEFAULT_ANCHOR_CAMERA]["color"]

    lo = start_ns - JOINT_MAX_AGE_NS if start_ns is not None else None
    hi = end_ns + JOINT_MAX_AGE_NS if end_ns is not None else None

    with local.open("rb") as stream:
        for s, c, m in make_reader(stream, validate_crcs=True).iter_messages(log_time_order=False):
            checkpoint()
            if c.topic not in X1_ALL_TOPICS:
                continue
            topic_counts[c.topic] = topic_counts.get(c.topic, 0) + 1
            if c.topic in _METADATA_TOPICS:
                continue
            stamp = fast_cdr_header_stamp(s, c, m, decoder)
            if lo is not None and stamp < lo:
                continue
            if hi is not None and stamp >= hi:
                continue
            topic_stamps.setdefault(c.topic, []).append(stamp)
            if c.topic == head_rgb_topic:
                head_rgb_pairs.append((stamp, int(m.log_time)))

    active_cameras = detect_active_cameras(topic_counts, require_rgbd_metadata=require_holobrain)
    for stamps in topic_stamps.values():
        stamps.sort()

    required_topics = ["/observation/joint_states", "/action/joint_states", *HANDS]
    for cam in active_cameras:
        required_topics.append(X1_CAMERAS[cam]["color"])
        if require_holobrain or topic_counts.get(X1_CAMERAS[cam]["depth"], 0) > 0:
            required_topics.append(X1_CAMERAS[cam]["depth"])

    first_required: list[int] = []
    last_required: list[int] = []
    for topic in required_topics:
        stamps = topic_stamps.get(topic)
        if not stamps:
            if topic in HANDS and topic_counts.get(topic, 0) == 0:
                continue
            raise ValueError(f"MCAP_REQUIRED_SIGNAL_MISSING: {topic}")
        if start_ns is not None and end_ns is not None:
            clipped = [t for t in stamps if start_ns <= t < end_ns]
            if clipped:
                first_required.append(clipped[0])
                last_required.append(clipped[-1])
                continue
        first_required.append(stamps[0])
        last_required.append(stamps[-1])

    if start_ns is not None and end_ns is not None:
        first_required.append(start_ns)
        last_required.append(end_ns - 1)

    head_stamps_all = sorted(set(topic_stamps.get(head_rgb_topic, [])))
    if start_ns is not None and end_ns is not None:
        anchor_sources = [t for t in head_stamps_all if start_ns <= t < end_ns] or head_stamps_all
    else:
        anchor_sources = head_stamps_all

    ticks = list(source_aligned_grid(first_required, last_required, fps, anchor_sources=anchor_sources))
    if not ticks:
        raise ValueError("MCAP_NO_SELECTED_FRAMES")

    # Read optional committed parquet metadata (tasks, validity, exclusions).
    row_stamps = None
    row_valid = None
    row_task_indexes = None
    row_excluded: set[int] = set()
    tasks: dict[int, str] = {}
    if _package_has_file(package, "meta/tasks.parquet"):
        with package.file("meta/tasks.parquet") as path:
            tasks = {r["task_index"]: r["task"] for r in pq.read_table(path).to_pylist()}

    if _package_has_file(package, DATA_PATH):
        with package.file(DATA_PATH) as path:
            parquet = pq.ParquetFile(path)
            fields = ("source.timestamp_ns", "hc.timestamp_ns", "hc.sample_valid", "task_index", "hc.annotation.excluded")
            table = parquet.read(columns=[c for c in fields if c in parquet.schema_arrow.names])
        if "source.timestamp_ns" in table.column_names:
            raw_stamps = table["source.timestamp_ns"].to_pylist()
            row_stamps = [s[0] if isinstance(s, list) else s for s in raw_stamps]
        elif "hc.timestamp_ns" in table.column_names:
            row_stamps = table["hc.timestamp_ns"].to_pylist()
        if "hc.sample_valid" in table.column_names:
            row_valid = table["hc.sample_valid"].to_pylist()
        if "task_index" in table.column_names:
            row_task_indexes = table["task_index"].to_pylist()
        if "hc.annotation.excluded" in table.column_names:
            row_excluded = {i for i, v in enumerate(table["hc.annotation.excluded"].to_pylist()) if v}

    default_task = None
    if tasks and 0 in tasks:
        default_task = tasks[0]
    elif tasks:
        default_task = next(iter(tasks.values()))
    else:
        try:
            src_doc = package.document("hc/source.json") or {}
        except Exception:
            src_doc = {}
        default_task = src_doc.get("task") or (src_doc.get("mcap") or {}).get("task")

    labels: dict[int, str] = {}
    annotation_segments: dict[int, tuple[int, str]] = {}
    selected_only = bool(split_annotations and getattr(selected, "track", None) and selected.track.annotation_ids)
    excluded_ticks: set[int] = set()

    n_rows = len(row_stamps) if row_stamps is not None else len(ticks)
    if getattr(selected, "annotation_file", None) is not None:
        from hc_data_platform.annotation.subtasks import SubtaskProjection

        if hashlib.sha256(selected.annotation_file.content).hexdigest() != selected.annotation_file.file.content_sha256:
            raise ValueError("EXPORT_ANNOTATION_HASH_MISMATCH")
        annotation = json.loads(selected.annotation_file.content)
        projection = SubtaskProjection.freeze(
            annotation,
            package.receipt.data,
            selected.annotation_file.file.content_sha256,
            selected.track,
        )
        if row_stamps is not None and len(row_stamps) != len(ticks):
            row_end = (
                end_ns
                if end_ns is not None
                else (ticks[-1] + max(1, NANOSECONDS_PER_SECOND // fps))
            )
            for tag_index, segment in enumerate(projection.segments):
                seg_start = row_stamps[segment.start_step]
                seg_end = row_stamps[segment.end_step] if segment.end_step < len(row_stamps) else row_end
                for ti, tick in enumerate(ticks):
                    if seg_start <= tick < seg_end:
                        labels[ti] = segment.label or segment.tag_id
                        annotation_segments[ti] = (tag_index, segment.annotation_id)
            for span in annotation["effective_exclusions"]:
                if not 0 <= span["start_step"] < span["end_step"] <= n_rows:
                    raise ValueError("annotation exclusion outside parent")
                ex_start = row_stamps[span["start_step"]]
                ex_end = row_stamps[span["end_step"]] if span["end_step"] < len(row_stamps) else row_end
                for ti, tick in enumerate(ticks):
                    if ex_start <= tick < ex_end:
                        excluded_ticks.add(ti)
        else:
            for tag_index, segment in enumerate(projection.segments):
                for index in range(segment.start_step, min(segment.end_step, len(ticks))):
                    labels[index] = segment.label or segment.tag_id
                    annotation_segments[index] = (tag_index, segment.annotation_id)
            for span in annotation["effective_exclusions"]:
                if not 0 <= span["start_step"] < span["end_step"] <= n_rows:
                    raise ValueError("annotation exclusion outside parent")
                excluded_ticks.update(range(span["start_step"], min(span["end_step"], len(ticks))))

    if row_excluded:
        if row_stamps is not None and len(row_stamps) != len(ticks):
            excluded_stamps = {row_stamps[i] for i in row_excluded if i < len(row_stamps)}
            for ti, tick in enumerate(ticks):
                if tick in excluded_stamps:
                    excluded_ticks.add(ti)
        else:
            excluded_ticks.update(row_excluded)

    period_ns = max(1, NANOSECONDS_PER_SECOND // fps)
    frames: dict[int, dict] = {}
    segment_id = -1
    last = None
    for index, tick in enumerate(ticks):
        if index in excluded_ticks or (selected_only and index not in labels):
            last = None
            continue
        is_valid = True
        task = labels.get(index)
        if row_valid is not None and row_stamps is not None and len(row_stamps) == len(ticks):
            is_valid = bool(row_valid[index])
            if task is None and row_task_indexes is not None:
                task = tasks.get(row_task_indexes[index], default_task)
        elif task is None:
            if row_task_indexes is not None and row_stamps is not None:
                pos = min(bisect_left(row_stamps, tick), len(row_stamps) - 1)
                task = tasks.get(row_task_indexes[pos], default_task)
            else:
                task = default_task
        if not is_valid:
            last = (task, index) if compact_invalid and last == (task, index - 1) else None
            continue
        if not task or task == "unknown":
            raise ValueError("EXPORT_TASK_TEXT_REQUIRED: missing real task instruction")
        key = (task, index - 1)
        if last != key:
            segment_id += 1
        next_stamp = ticks[index + 1] if index + 1 < len(ticks) else tick + period_ns
        frames[tick] = {
            "parent_frame_index": index,
            "task": task,
            "segment": annotation_segments[index][0] if selected_only else segment_id,
            "end_ns": next_stamp if next_stamp > tick else tick + 1,
        }
        if selected_only:
            frames[tick]["annotation_id"] = annotation_segments[index][1]
        last = (task, index)

    head_rgb_pairs.sort(key=lambda item: (item[0], item[1]))
    head_rgb_stamps = [item[0] for item in head_rgb_pairs]
    anchors: list[tuple[int, int, int]] = []
    for tick in ticks:
        idx = nearest_index(head_rgb_stamps, tick, CAMERA_MAX_AGE_NS)
        if idx is None:
            if tick in frames:
                del frames[tick]
            continue
        stamp, arrival = head_rgb_pairs[idx]
        anchors.append((tick, arrival, stamp))

    return frames, anchors


def _resolve_anchor_camera(cfg: dict, *, require_holobrain: bool) -> str:
    """Resolve anchor camera explicitly from config without silently swallowing misconfigurations."""
    if require_holobrain:
        from .holobrain_schema import resolve_holobrain_spec

        return resolve_holobrain_spec(cfg).anchor_camera

    raw_cameras = cfg.get("cameras") or ()
    rgb_cameras: dict[str, str] = {}
    for entry in raw_cameras:
        cam_id = get_field(entry, "camera_id", None)
        topic = get_field(entry, "topic", None)
        kind = get_field(entry, "kind", "rgb")
        if not cam_id or not topic or kind == "depth" or cam_id.endswith("_depth"):
            continue
        rgb_cameras[cam_id] = topic

    primary_topic = cfg.get("primary_camera")
    if rgb_cameras:
        if primary_topic:
            for cam_id, topic in rgb_cameras.items():
                if topic == primary_topic:
                    return cam_id
            raise ValueError(
                f"X1_ANCHOR_CAMERA_UNRESOLVED: primary_camera={primary_topic!r} "
                f"not found in configured cameras {sorted(rgb_cameras)}"
            )
        return (
            DEFAULT_ANCHOR_CAMERA
            if DEFAULT_ANCHOR_CAMERA in rgb_cameras
            else next(iter(rgb_cameras))
        )
    return DEFAULT_ANCHOR_CAMERA


def resolve_mcap_source_and_frames(
    selected,
    storage,
    temporary,
    checkpoint,
    *,
    compact_invalid: bool = True,
    split_annotations: bool = True,
    require_holobrain: bool = False,
) -> ResolvedMcapSource:
    """Resolve either a frozen selected MCAP or fall back to an unaligned original MCAP."""
    from . import holobrain_export, native_sources, normalized_export, original_export, selected_cache

    if require_holobrain:
        holobrain_export.selected_source(selected.package, holobrain=True)

    file, provenance, audit = native_sources.export_source(selected.package, storage, checkpoint)
    temp_dir = Path(temporary)

    if not provenance.get("unaligned_source"):
        local = temp_dir / "selected.mcap"
        local.unlink(missing_ok=True)
        selected_cache.materialize_selected(storage, file, provenance, local, checkpoint)
        audit_path = None
        if audit is not None:
            audit_path = temp_dir / "audit.json"
            audit_path.unlink(missing_ok=True)
            original_export.copy_original(storage, audit, audit_path, checkpoint)
        frames = normalized_export.frame_selection(
            selected, compact_invalid=compact_invalid, split_annotations=split_annotations
        )
        if provenance.get("training_alignment") in PHYSICAL_REPLAY_VERSIONS:
            anchor_camera = _resolve_anchor_camera(
                provenance.get("config") or {},
                require_holobrain=require_holobrain,
            )
            anchors = holobrain_export.replay_anchors(
                selected.package, frames, anchor_camera=anchor_camera
            )
        else:
            anchors = None
        return ResolvedMcapSource(
            path=local,
            file=file,
            provenance=provenance,
            audit_path=audit_path,
            frames=frames,
            replay_anchors=anchors,
            is_unaligned=False,
        )

    fallback = original_mcap_fallback(selected.package, storage)
    if fallback is None:
        orig_file, start_ns, end_ns = file, None, None
    else:
        orig_file, start_ns, end_ns = fallback
    local = temp_dir / "original.mcap"
    local.unlink(missing_ok=True)
    original_export.copy_original(storage, orig_file, local, checkpoint)
    original_export.validate_original_mcap(local)
    frames, anchors = _unaligned_frames_and_anchors(
        local,
        selected,
        start_ns,
        end_ns,
        compact_invalid=compact_invalid,
        split_annotations=split_annotations,
        require_holobrain=require_holobrain,
        checkpoint=checkpoint,
    )
    return ResolvedMcapSource(
        path=local,
        file=orig_file,
        provenance=provenance,
        audit_path=None,
        frames=frames,
        replay_anchors=anchors,
        is_unaligned=True,
    )
