"""Prepare a standalone MCAP for the existing recording/slicing workbench.

Original bytes remain authoritative. Derived CFR media retains elapsed log time;
missing observations are explicit, never compressed across acquisition gaps.
"""

import bisect
import copy
import hashlib
import json
import sqlite3
import statistics
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
from mcap.reader import make_reader
from mcap.writer import CompressionType, Writer

from hc_data_platform.alignment.timing import JOINT_MATCH_NS
from hc_data_platform.data_formats.depth_evidence import DepthEvidenceVideo
from hc_data_platform.data_formats.rgb_video import RgbVideoWriter
from hc_data_platform.episode_store.mcap_images import decode_camera, get_field
from hc_data_platform.episode_store.models import canonical
from hc_data_platform.verification.ports import McapRos2DecoderProbe

from .mcap_contracts import CameraMapping as CameraMapping
from .mcap_contracts import McapProcessingConfig as McapProcessingConfig
from .mcap_selection import joint_values, ros_type, selected_topics

VERSION = "native-mcap-recording/4"
TOPICS = ("/observation/state", "/action", "/openarm/capture_validity", "source.timestamp_ns")


def capture_stamp(schema, channel, message, decoder, cfg, value=None):
    if cfg.normalization:
        from .joint_normalization import capture_time

        return capture_time(value if value is not None else decoded(schema, channel, message, decoder), message)
    return message.log_time


def decoded(schema, channel, message, decoder):
    if channel.message_encoding == "json":
        return json.loads(message.data)
    return decoder.probe(
        message_encoding=channel.message_encoding,
        schema_encoding=schema.encoding,
        schema_name=ros_type(schema.name),
        schema_data=schema.data,
        message_data=message.data,
    )


def inspect(path, progress=lambda: None, *, selected_topics=None):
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
            if (selected_topics is not None and channel.topic not in selected_topics) or entry["message_count"] > 1 or not name.endswith(
                ("/Image", "/CompressedImage", "/JointState")
            ):
                continue
            value = decoded(schema, channel, message, decoder)
            encoding = (
                get_field(value, "encoding", "")
                or get_field(value, "format", "").split(";", 1)[0].strip()
            )
            entry["encoding"] = encoding
            if name.endswith("/JointState"):
                entry.update(kind="joints", joint_names=list(get_field(value, "name", [])))
            else:
                entry["kind"] = "depth" if encoding in {"16UC1", "mono16", "32FC1"} else "rgb"
    return result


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
            and v.get("message_count", 1)
            and (not config.cameras or k in {c.topic for c in config.cameras})
            for k, v in inventory.items()
        )
        and config.depth_scale_m_per_unit is None
    ):
        raise ValueError("MCAP_DEPTH_UNITS_REQUIRED: configure depth scale from source evidence")
    return config.model_copy(update=layouts)


def depth_contract(encoding, scale):
    return {
        "schema_version": "hc-depth-source/1",
        "encoding": encoding,
        "unit": "m" if scale == 1 else "mm" if scale == 0.001 else "source_unit",
        "scale_m_per_unit": scale,
        "invalid_values": [0],
        "invalid_nonfinite": True,
        "registered_to_rgb": None,
        "registration_evidence": "",
        "evidence": {
            "kind": "explicit_configuration",
            "reference": "robot MCAP processing configuration",
            "version": VERSION,
        },
    }


class AlignedCameraFrames:
    """Keep small recordings in RAM and put excess pixels in an indexed scratch file."""

    def __init__(self, path, max_bytes=768 * 1024**2):
        self.path = path
        self.remaining = max_bytes
        self.memory = {}
        self.db = None

    def add(self, topic, stamp, sequence, pixels):
        key = (topic, stamp)
        if key in self.memory:
            return
        cost = pixels.nbytes + len(topic.encode()) + 256
        if self.db is None and cost <= self.remaining:
            owned = pixels.copy(order="C")
            owned.setflags(write=False)
            self.memory[key] = (sequence, owned)
            self.remaining -= cost
            return
        if self.db is None:
            self.db = sqlite3.connect(self.path)
            self.db.execute("CREATE TABLE frames(topic TEXT, stamp INTEGER, seq INTEGER, data BLOB, shape TEXT, dtype TEXT)")
        self.db.execute("INSERT INTO frames VALUES(?,?,?,?,?,?)", (
            topic, stamp, sequence, pixels.tobytes(), json.dumps(pixels.shape), pixels.dtype.str,
        ))

    def finish_writes(self):
        if self.db is not None:
            self.db.execute("CREATE INDEX frame_time ON frames(topic,stamp)")
            self.db.commit()

    def get(self, topic, stamp):
        cached = self.memory.get((topic, stamp))
        if cached is not None or self.db is None:
            return cached
        row = self.db.execute("SELECT seq,data,shape,dtype FROM frames WHERE topic=? AND stamp=? ORDER BY rowid LIMIT 1",
                              (topic, stamp)).fetchone()
        if row is None:
            return None
        seq, body, shape, dtype = row
        return seq, np.frombuffer(body, dtype=dtype).reshape(json.loads(shape))

    def release_memory(self):
        self.memory.clear()

    def close(self):
        self.release_memory()
        if self.db is not None:
            self.db.close()


# A keyframe every second keeps LeRobot random frame access to ~15 decoded
# frames instead of ~125 with x264's default 250-frame GOP (+12% bytes).
RGB_KEYFRAME_INTERVAL = 30
# x265 WPP threads for the lossless depth encoder: ~15 s -> ~6 s per 837 frames
# with 4 free cores. Decoded codes are identical; the bitstream bytes are not.
DEPTH_ENCODER_POOLS = 4


def prepare(path, destination, config, progress=lambda: None, *, preserve_source=False, fill_action_gaps=False, interpolate_short_gaps=False, capture_snapshot=None, source_inventory=None, source_sha256=None, preview_frames=None, rgb_keyframe_interval=RGB_KEYFRAME_INTERVAL, depth_encoder_pools=DEPTH_ENCODER_POOLS):
    cfg = McapProcessingConfig.model_validate(config)
    options = dict(preserve_source=preserve_source, fill_action_gaps=fill_action_gaps,
                   interpolate_short_gaps=interpolate_short_gaps, preview_frames=preview_frames,
                   rgb_keyframe_interval=rgb_keyframe_interval, depth_encoder_pools=depth_encoder_pools)
    from .motion_task_input import motion_task_input
    from hc_data_platform.data_formats.depth_evidence import file_hash

    original = Path(path)
    with motion_task_input(original, cfg, capture_snapshot, progress) as view:
        projected = view != original
        raw_inventory = source_inventory
        if projected:
            if fill_action_gaps or interpolate_short_gaps:
                raise ValueError("MCAP_MOTION_SOURCE_CONFLICT: task actions must use actual publications")
            if raw_inventory is None:
                raw_inventory = inspect(original, progress, selected_topics=selected_topics(cfg))
            source_inventory = None  # The original inventory describes physical topics.
            source_sha256 = source_sha256 or file_hash(original)
        recording, evidence = _prepare(view, destination, cfg, progress,
                                       source_inventory=source_inventory, source_sha256=source_sha256, **options)
        if projected:
            from hc_data_platform.hc_lerobot.motion_capture_projection import COMMAND, GRIPS, STATE, MOTION_CAPTURE_VERSION
            from .motion_source_timing import RawTaskTiming
            evidence["inventory"] = raw_inventory
            evidence["motion_capture"] = dict(contract=MOTION_CAPTURE_VERSION, state_topic=STATE,
                                               published_action_topic=COMMAND, logical_grip_topic=GRIPS,
                                               raw_sha256=source_sha256,
                                               raw_timing=RawTaskTiming(original, capture_snapshot).report(),
                                               training_timeline="one causal vector per measured state")
            if selected := evidence.get("selected_mcap"):
                selected["contents"] = "derived task vectors; original publications retained in Raw"
            if "selected_mcap" in evidence:
                evidence["selected_mcap"]["source_size_bytes"] = original.stat().st_size
            (Path(destination) / "mcap-provenance.json").write_bytes(canonical(evidence))
        return recording, evidence


def _prepare(path, destination, config, progress=lambda: None, *, preserve_source=False, fill_action_gaps=False, interpolate_short_gaps=False, source_inventory=None, source_sha256=None, preview_frames=None, rgb_keyframe_interval=RGB_KEYFRAME_INTERVAL, depth_encoder_pools=DEPTH_ENCODER_POOLS):
    config = McapProcessingConfig.model_validate(config).current_joint_timing()
    if config.semantic_output is not None:
        from .mcap_semantic import prepare_semantic

        return prepare_semantic(path, destination, config, progress, source_inventory=source_inventory, source_sha256=source_sha256, preview_frames=preview_frames, rgb_keyframe_interval=rgb_keyframe_interval, depth_encoder_pools=depth_encoder_pools)
    path, destination = Path(path), Path(destination)
    with path.open("rb") as stream:
        if make_reader(stream).get_header().profile == "hc-episode-mcap/1":
            from .mcap_transport import prepare_transport

            return prepare_transport(path, destination, progress)
    inventory = inspect(path, progress, selected_topics=selected_topics(config)
                        if config.cameras or config.collection_mode == "JOINT_ONLY" else None)
    cfg = resolve(config, inventory, fill_action_gaps=fill_action_gaps)
    version = VERSION if cfg.normalization else "native-mcap-recording/3"
    clock = cfg.primary_camera if cfg.time_source == "RGB_LOG_TIME" else cfg.state_topic
    if inventory[clock].get("backwards_timestamps"):
        raise ValueError(
            f"MCAP_TIME_DISCONTINUITY: declared clock {clock} moves backwards; "
            "inspect original channel evidence"
        )
    destination.mkdir(parents=True, exist_ok=False)
    (destination / "sensors").mkdir()
    (destination / "videos").mkdir()
    (destination / "source").mkdir()
    decoder = McapRos2DecoderProbe()
    frames = AlignedCameraFrames(destination.parent / (destination.name + "-frames.sqlite3"))
    numeric = {cfg.state_topic: [], **({cfg.action_topic: []} if cfg.action_topic else {})}
    cameras, times = {}, {}
    declared_cameras = {c.topic: c for c in cfg.cameras}
    try:
        with path.open("rb") as stream:
            for schema, channel, message in make_reader(stream, validate_crcs=True).iter_messages(
                log_time_order=False
            ):
                progress()
                kind = inventory.get(channel.topic, {}).get("kind", "other")
                if kind in {"rgb", "depth"} and cfg.collection_mode == "RGB":
                    if declared_cameras and channel.topic not in declared_cameras:
                        continue
                    projected = copy.copy(channel)
                    if kind == "depth":
                        projected.metadata = {
                            **channel.metadata,
                            "hc.depth_source": json.dumps(
                                depth_contract(
                                    inventory[channel.topic]["encoding"], cfg.depth_scale_m_per_unit
                                )
                            ),
                        }
                    frame = decode_camera(schema, projected, message, decoder)
                    camera = cameras.setdefault(
                        channel.topic,
                        {
                            "id": declared_cameras[channel.topic].camera_id
                            if channel.topic in declared_cameras
                            else "cam_"
                            + hashlib.sha256(channel.topic.encode()).hexdigest()[:10]
                            + ("_depth" if kind == "depth" else ""),
                            "kind": kind,
                            "shape": frame.pixels.shape,
                            "profile": frame.profile,
                        },
                    )
                    if camera["shape"] != frame.pixels.shape:
                        raise ValueError("MCAP_CAMERA_LAYOUT_CHANGED")
                    stamp = capture_stamp(schema, channel, message, decoder, cfg)
                    frames.add(channel.topic, stamp, message.sequence, frame.pixels)
                    times.setdefault(channel.topic, []).append(stamp)
                elif channel.topic in numeric:
                    value = decoded(schema, channel, message, decoder)
                    roles = [role for role in ("state", "action")
                             if (getattr(cfg, role + "_topic") or cfg.state_topic) == channel.topic]
                    names = {name for role in roles for name in cfg.layout(role)[0]}
                    required = {name for role in roles for name in cfg.required_axes(role)}
                    selected = joint_values(value, names, required, topic=channel.topic, stamp=message.log_time)
                    numeric[channel.topic].append((capture_stamp(schema, channel, message, decoder, cfg, value), selected))
        frames.finish_writes()
        for topic in times:
            times[topic] = sorted(set(times[topic]))
        for topic in numeric:
            numeric[topic].sort(key=lambda x: x[0])
            if not numeric[topic] and not (fill_action_gaps and topic == cfg.action_topic):
                raise ValueError("MCAP_EMPTY_REQUIRED_TOPIC")
        primary = (
            times[clock]
            if cfg.time_source == "RGB_LOG_TIME"
            else [x[0] for x in numeric[cfg.state_topic]]
        )
        start = primary[0]
        # Nanosecond rounding at fractional periods must not manufacture a frame.
        duration_ns = primary[-1] - start
        if preserve_source:
            # A scheme's historical sample rate must not downsample this Raw.
            # Retain every source frame; fps is only nominal media metadata.
            if any(b <= a for a, b in zip(primary, primary[1:], strict=False)):
                raise ValueError("MCAP_TIME_DISCONTINUITY: duplicate primary timestamps")
            if duration_ns:
                cfg = cfg.model_copy(
                    update={"fps": max(1, round((len(primary) - 1) * 1e9 / duration_ns))}
                )
            count = len(primary)
        else:
            count = (
                (2 * duration_ns * cfg.fps + cfg.fps) // 2_000_000_000
                if cfg.alignment_policy == "FIXED_GRID"
                else round(duration_ns * cfg.fps / 1e9)
            ) + 1
        if duration_ns > 24 * 3600 * 1_000_000_000:
            raise ValueError("MCAP_DURATION_LIMIT: split recordings exceeding 24 hours")
        limit = round(cfg.maximum_time_error_ms * 1e6)

        def nearest(stamps, target, tolerance=None):
            if cfg.normalization:
                from .joint_normalization import nearest_index

                return nearest_index(stamps, target, JOINT_MATCH_NS if tolerance is None else tolerance)
            if cfg.action_required_axes is not None or cfg.state_required_axes is not None:
                index = bisect.bisect_right(stamps, target) - 1
                return index if index >= 0 and target - stamps[index] <= limit else None
            if cfg.alignment_policy == "FIXED_GRID":
                # Shared outputs use causal hold; source age/validity retain gaps.
                index = bisect.bisect_right(stamps, target) - 1
                return index if index >= 0 else None
            if not stamps:
                return None
            i = bisect.bisect_left(stamps, target)
            candidates = [j for j in (i - 1, i) if 0 <= j < len(stamps)]
            j = min(candidates, key=lambda j: (abs(stamps[j] - target), stamps[j]))
            return j if abs(stamps[j] - target) <= limit else None

        writers = {}
        media = {}
        for topic, c in cameras.items():
            target = destination / f"videos/{c['id']}.mp4"
            evidence = "hc/depth/" + c["id"].removesuffix("_depth")
            writers[topic] = (
                DepthEvidenceVideo(
                    target, destination / evidence, cfg.fps, c["shape"], require_source_profile=True, preview_frames=preview_frames,
                    encoder_pools=depth_encoder_pools,
                )
                if c["kind"] == "depth"
                else RgbVideoWriter(target, cfg.fps, c["shape"], keyframe_interval=rgb_keyframe_interval)
            )
            media[c["id"]] = {
                "kind": c["kind"],
                "video_path": str(target.relative_to(destination)),
                **({"evidence_path": evidence} if c["kind"] == "depth" else {}),
            }
        numeric_times = {k: [x[0] for x in v] for k, v in numeric.items()}
        repairs = {}
        if interpolate_short_gaps:
            from .joint_interpolation import short_gap_fills

            repairs = {topic: short_gap_fills(primary, samples, numeric_times[topic], nearest)
                       for topic, samples in numeric.items()}
        # This rule uses the preserved training clock. Only the leading and
        # trailing runs outside accepted command frames may use state labels.
        first_command = count
        last_command = -1
        if fill_action_gaps:
            action_times = numeric_times[cfg.action_topic]
            first_command = next((i for i, t in enumerate(primary)
                                  if nearest(action_times, t) is not None), count)
            if first_command < count:
                last_command = next(i for i in range(count - 1, first_command - 1, -1)
                                    if nearest(action_times, primary[i]) is not None)
        filled = {"next_frame_state": 0, "terminal_state": 0}
        invalid = 0
        previous_primary = None
        with (
            (destination / "sensors/robot.mcap").open("wb") as output,
            (destination / "source/frames.jsonl").open("wb") as trace,
        ):
            writer = Writer(output, compression=CompressionType.ZSTD, enable_crcs=True)
            writer.start(profile=version)
            schema = writer.register_schema("hc-recording-value/1", "jsonschema", b"{}")
            channels = {t: writer.register_channel(t, "json", schema) for t in TOPICS}
            depth_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mcap-depth")
            pending_depth = None
            try:
                for index in range(count):
                    progress()
                    offset = (
                        primary[index] - start
                        if preserve_source
                        else round(index * 10**9 / cfg.fps)
                    )
                    target = start + offset
                    reasons, images = [], {}
                    p = index if preserve_source else nearest(primary, target)
                    stamp = primary[p] if p is not None else target
                    stale = stamp == previous_primary
                    if cfg.alignment_policy == "FIXED_GRID":
                        stale = p is not None and target - primary[p] > 200_000_000
                        stamp = target
                    if p is None or stale:
                        reasons.append(
                            "primary_camera_missing_or_repeated"
                            if cfg.primary_camera
                            else "state_missing_or_repeated"
                        )
                    previous_primary = stamp
                    values = {}
                    for key, topic in (
                        (TOPICS[0], cfg.state_topic),
                        (TOPICS[1], cfg.action_topic or cfg.state_topic),
                    ):
                        names, units = cfg.layout("state" if key == TOPICS[0] else "action")
                        reference = stamp
                        if key == TOPICS[1] and not cfg.action_topic:
                            reference = (
                                primary[p + 1]
                                if p is not None
                                and p + 1 < len(primary)
                                and primary[p + 1] - stamp <= 100_000_000
                                else -1
                            )
                        pos = nearest(numeric_times[topic], reference)
                        sample = numeric[topic][pos][1] if pos is not None else {}
                        # Diagnostic evidence is not an accepted alignment. Retain
                        # the closest timestamp even when it exceeds tolerance.
                        times_for_topic = numeric_times[topic]
                        insertion = bisect.bisect_left(times_for_topic, reference)
                        candidates = [j for j in (insertion - 1, insertion) if 0 <= j < len(times_for_topic)]
                        closest = min(candidates, key=lambda j: (abs(times_for_topic[j] - reference), times_for_topic[j])) if candidates else None
                        origin = {}
                        source_time = numeric[topic][pos][0] if pos is not None else None
                        source_topic = topic
                        if (fill_action_gaps and key == TOPICS[1] and pos is None
                                and not first_command < index < last_command):
                            # Use the very same state selection as observation.state on the
                            # next preserved training frame, including its acceptance window.
                            next_index = min(index + 1, count - 1)
                            state_target = primary[next_index]
                            state_pos = nearest(numeric_times[cfg.state_topic], state_target)
                            origin = {"action_origin": "unfilled_state", "source_frame": next_index,
                                      "state_reference_timestamp_ns": state_target}
                            source_topic = cfg.state_topic
                            if state_pos is not None:
                                state_time, state = numeric[cfg.state_topic][state_pos]
                                if set(cfg.required_axes("action")).issubset(state):
                                    source_time, sample, source_topic = state_time, state, cfg.state_topic
                                    kind = "terminal_state" if next_index == index else "next_frame_state"
                                    origin = {"action_origin": kind, "source_frame": next_index,
                                              "state_reference_timestamp_ns": state_target}
                                    filled[kind] += 1
                        repair = repairs.get(topic, {}).get(index)
                        if repair and not origin:
                            sample = {**sample, **{name: item[0] for name, item in repair.items()}}
                            origin["source_origins"] = {name: item[1] for name, item in repair.items()}
                            if key == TOPICS[1] and source_time is None and set(cfg.required_axes("action")) <= sample.keys():
                                origin["action_origin"] = "linear_interpolation"
                        if source_time is None and (not sample or not set(cfg.required_axes(
                                "state" if key == TOPICS[0] else "action")).issubset(sample)):
                            reasons.append(key + ":missing")
                        values[key] = {
                            "values": [sample.get(name, 0.0) for name in names]
                            if source_time is not None or sample
                            else [0.0 if cfg.action_required_axes is not None or cfg.state_required_axes is not None else None] * len(names),
                            "validity": [name in sample for name in names],
                            "source_timestamp_ns": source_time,
                            **origin,
                            "nearest_source_timestamp_ns": times_for_topic[closest] if closest is not None and reference >= 0 else None,
                            "alignment_reference_timestamp_ns": reference if reference >= 0 else None,
                            "source_topic": source_topic,
                            "names": list(names),
                            "units": list(units) if units else ["unknown"] * len(names),
                        }
                    for topic, c in cameras.items():
                        j = nearest(times[topic], stamp, 50_000_000 if c["kind"] == "depth" else JOINT_MATCH_NS)
                        row = frames.get(topic, times[topic][j]) if j is not None else None
                        if row is None:
                            reasons.append(topic + ":missing")
                        pixels = row[1] if row is not None else np.zeros(
                            c["shape"], dtype=np.uint16 if c["kind"] == "depth" else np.uint8
                        )
                        if c["kind"] == "depth":
                            # Each queued write retains its read-only input frame.
                            if pending_depth is not None:
                                pending_depth.result()
                            pending_depth = depth_executor.submit(
                                writers[topic].write, pixels,
                                cfg.depth_scale_m_per_unit if row else None,
                                source_id=topic,
                                source_seq=row[0] if row else None,
                                source_timestamp_ns=times[topic][j] if row else None,
                                target_timestamp_ns=target,
                                missing=row is None,
                                invalid_values=(0,) if row else (),
                                source_profile=c["profile"] if row else None,
                            )
                        else:
                            writers[topic].write(pixels)
                        if row:
                            images.setdefault(c["id"].removesuffix("_depth"), {})[c["kind"]] = {
                                "source_timestamp_ns": times[topic][j]
                            }
                    valid = not reasons
                    invalid += not valid
                    values[TOPICS[2]] = {"valid": valid, "source_frame": index, "reasons": reasons}
                    values[TOPICS[3]] = stamp
                    for topic, value in values.items():
                        writer.add_message(
                            channels[topic], offset, canonical(value), offset, sequence=index
                        )
                    trace.write(
                        canonical(
                            {
                                "source_frame": index,
                                "offset_ns": offset,
                                "valid": valid,
                                "row": {
                                    "images": images,
                                    "target_time_ns": stamp,
                                    "invalid_reasons": reasons,
                                },
                            }
                        )
                        + b"\n"
                    )
                if pending_depth is not None:
                    pending_depth.result()
                writer.finish()
            finally:
                depth_executor.shutdown(wait=True)
                frames.release_memory()
                for video in writers.values():
                    video.close()
        import av

        for c in cameras.values():
            with av.open(str(destination / f"videos/{c['id']}.mp4")) as container:
                stream = container.streams.video[0]
                c["time_base"] = stream.time_base
                c["codec"] = stream.codec_context.name
        recording_config = {
            "schema_version": "recording-config/v2" if not cameras else "recording-config/v1",
            "collection_mode": cfg.collection_mode if cameras else "JOINT_ONLY",
            "time_source": cfg.time_source,
            "recorder_version": version,
            "primary_clock_domain": "recording_grid",
            "cameras": [
                {
                    "camera_id": c["id"],
                    "topic": "observation.images." + c["id"],
                    "fps": cfg.fps,
                    "height": c["shape"][0],
                    "width": c["shape"][1],
                    "codec": c["codec"],
                    "clock_domain": "recording_grid",
                    "time_base_numerator": c["time_base"].numerator,
                    "time_base_denominator": c["time_base"].denominator,
                    "capture_start_offset_ns": "0",
                }
                for c in cameras.values()
            ],
            "sensors": [
                {
                    "topic": t,
                    "clock_domain": "recording_grid",
                    "timestamp_mode": "RECORDING_OFFSET_NS",
                    "required": True,
                }
                for t in TOPICS
            ],
        }
        recording_duration_ns = round(count * 1e9 / cfg.fps)
        if preserve_source:
            # Registration stores datetimes at microsecond precision. A whole-recording
            # half-open slice must still include the last actual exposure after truncation.
            minimum_end_us = primary[-1] // 1000 + 1
            minimum_duration_ns = (minimum_end_us - start // 1000) * 1000
            recording_duration_ns = max(recording_duration_ns, minimum_duration_ns)
        provenance = {
            "format": version,
            "source_origin_ns": start,
            "duration_ns": recording_duration_ns,
            "clock": "ros_header_stamp" if cfg.normalization else "mcap_log_time",
            "time_source": cfg.time_source,
            "collection_mode": cfg.collection_mode,
            "config": cfg.model_dump(mode="json"),
            "inventory": inventory,
            **({"action_gap_fill": {"policy": "edge_runs_next_frame_state_terminal_current",
                                    "filled_frames": sum(filled.values()), **filled}}
               if fill_action_gaps else {}),
            **({"short_gap_interpolation": {"max_consecutive_frames": 2, "filled_frames": {
                role: len(repairs[getattr(cfg, role + "_topic")]) for role in ("state", "action")
            }}} if interpolate_short_gaps else {}),
            "invalid_frames": invalid,
            "frames": count,
            "source_frequency_hz": (
                1e9
                / statistics.median(
                    b - a for a, b in zip(primary, primary[1:], strict=False) if b > a
                )
                if len(set(primary)) > 1
                else None
            ),
            "output_features": {
                **{
                    name: {
                        "dtype": "float64",
                        "shape": [len(cfg.layout(role)[0])],
                        "names": list(cfg.layout(role)[0]),
                        "units": list(cfg.layout(role)[1]),
                    }
                    for role, name in (("state", "observation.state"), ("action", "action"))
                },
                **{
                    "observation.images." + c["id"]: {
                        "dtype": "video",
                        "shape": list(c["shape"]) if c["kind"] == "rgb" else [*c["shape"], 1],
                        "names": ["height", "width", "channels"],
                        "info": {
                            "video.fps": cfg.fps,
                            "video.codec": c["codec"],
                            "video.pix_fmt": "yuv420p" if c["kind"] == "rgb" else "gray12le",
                            "is_depth_map": c["kind"] == "depth",
                        },
                    }
                    for c in cameras.values()
                },
                "source.timestamp_ns": {"dtype": "int64", "shape": [1]},
            },
            "action_origin": "sent" if cfg.action_topic else "next_state",
            "joint_value_semantics": "source position values; no delta conversion",
            "topic_mapping": {
                **{
                    topic: "observation.images." + camera["id"] for topic, camera in cameras.items()
                },
                cfg.state_topic: "/observation/state",
                **({cfg.action_topic: "/action"} if cfg.action_topic else {}),
            },
        }
        for name, body in (
            ("recording-config.json", recording_config),
            ("recording-media.json", {"format": "hc-recording-media/1", "cameras": media}),
            ("mcap-provenance.json", provenance),
        ):
            (destination / name).write_bytes(canonical(body))
        return recording_config, provenance
    finally:
        frames.close()
