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
from contextvars import copy_context
from pathlib import Path

import numpy as np
from mcap.reader import make_reader
from mcap.writer import CompressionType, Writer

from hc_data_platform.alignment.timing import JOINT_MATCH_NS
from hc_data_platform.data_formats.depth_evidence import DepthEvidenceVideo
from hc_data_platform.data_formats.feature_names import native_feature_topic
from hc_data_platform.data_formats.rgb_video import RgbVideoWriter
from hc_data_platform.episode_store.mcap_images import (
    decode_camera,
    get_field,
    plain_gray16_png,
    profile_for,
)
from hc_data_platform.episode_store.models import canonical
from hc_data_platform.hc_lerobot.recording_time import (
    CAMERA_CACHE_LIMIT_NS,
    CAMERA_MAX_AGE_NS,
    JOINT_MAX_AGE_NS,
    LEROBOT_RECORD_REPLAY,
    LEROBOT_RECORD_REPLAY_V3,
    PHYSICAL_REPLAY_VERSIONS,
    REPLAY_VERSIONS,
    SOURCE_TIMING_FEATURES,
    causal_index,
    replay_camera_timing,
    replay_grid,
    source_aligned_grid,
)
from hc_data_platform.hc_lerobot.recording_time import (
    nearest_index as source_nearest_index,
)
from hc_data_platform.verification.ports import McapRos2DecoderProbe

from .mcap_contracts import CameraMapping as CameraMapping
from .mcap_contracts import McapProcessingConfig as McapProcessingConfig
from .mcap_selection import ALIASES, joint_values, ros_type, selected_topics
from .replay.camera import CameraArrival, camera_updates

VERSION = "native-mcap-recording/4"
TOPICS = ("/observation/state", "/action", "/openarm/capture_validity", "source.timestamp_ns")


def replay_timing_values(stamp, start, samples, camera_timing, camera_failures, source_diagnostics, *, source_aligned=False):
    keys = list(samples)
    times = list(samples.values())
    available, valid = [], []
    for key, source in samples.items():
        timing = camera_timing.get(key)
        if timing is None:
            available.append(source is not None)
            if source is None:
                valid.append(False)
            else:
                delta = abs(stamp - source) if source_aligned else (stamp - source)
                valid.append(0 <= delta <= JOINT_MAX_AGE_NS)
        else:
            available.append(timing["arrival_time_ns"] is not None)
            valid.append(timing["topic"] not in camera_failures and timing["topic"] not in source_diagnostics)
    return {
        "observation.source_time": dict(names=keys, values=[
            (source - start) / 1e9 if source is not None else -1.0 for source in times
        ]),
        "observation.source_available": dict(names=keys, values=list(map(float, available))),
        "observation.source_valid": dict(names=keys, values=list(map(float, valid))),
        "observation.source_age": dict(names=keys, values=[
            (stamp - source) / 1e9 if source is not None else -1.0 for source in times
        ]),
        "observation.recording_time": dict(names=["seconds_since_first_log_time"], values=[(stamp - start) / 1e9]),
    }


def replay_source_stamp(value, message, *, camera=False):
    from .joint_normalization import capture_time

    try:
        stamp = capture_time(value, message, verify_domain=False)
    except ValueError:
        stamp = None
    if stamp:
        if abs(stamp - message.log_time) <= 2_000_000_000:
            return stamp, "ros_header_stamp"
        if camera:
            return stamp, "ros_header_clock_mismatch"
    if camera:
        return None, "unavailable"
    return message.log_time, "mcap_log_time_fallback"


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


def prepare(path, destination, config, progress=lambda: None, *, native_cli_receipt=None, preserve_source=False, fill_action_gaps=False, interpolate_short_gaps=False, capture_snapshot=None, source_inventory=None, source_sha256=None, preview_frames=None, training_alignment=None, rgb_keyframe_interval=RGB_KEYFRAME_INTERVAL, depth_encoder_pools=DEPTH_ENCODER_POOLS):
    cfg = McapProcessingConfig.model_validate(config)
    if training_alignment is not None and training_alignment not in REPLAY_VERSIONS:
        raise ValueError(f"Unsupported MCAP training alignment: {training_alignment}")
    options = dict(training_alignment=training_alignment, preserve_source=preserve_source, fill_action_gaps=fill_action_gaps,
                   interpolate_short_gaps=interpolate_short_gaps, preview_frames=preview_frames,
                   rgb_keyframe_interval=rgb_keyframe_interval, depth_encoder_pools=depth_encoder_pools)
    from hc_data_platform.data_formats.depth_evidence import file_hash

    from .motion_task_input import motion_task_input

    original = Path(path)
    cli = None
    if native_cli_receipt is not None:
        from .native_cli_timing import NativeCliTiming
        if training_alignment != LEROBOT_RECORD_REPLAY:
            raise ValueError("Native CLI receipts require physical replay v2")
        cli = NativeCliTiming.load(native_cli_receipt, original, cfg.fps)
        options["cli"] = cli
    with motion_task_input(original, cfg, capture_snapshot, progress, record_replay=training_alignment in REPLAY_VERSIONS) as view:
        projected = view != original
        if cli and projected:
            raise ValueError("Native CLI receipt requires the original OpenArm source topics")
        raw_inventory = source_inventory
        if projected:
            if fill_action_gaps or interpolate_short_gaps:
                raise ValueError("MCAP_MOTION_SOURCE_CONFLICT: task actions must use actual publications")
            if raw_inventory is None or training_alignment in REPLAY_VERSIONS:
                raw_inventory = inspect(original, progress, selected_topics=selected_topics(cfg))
            source_inventory = None  # The original inventory describes physical topics.
            source_sha256 = source_sha256 or file_hash(original)
        if training_alignment in REPLAY_VERSIONS:
            # Worker inventory is a header-only progress report. Derive the same physical
            # channel evidence from the recording on an initial ingest and a cold rebuild.
            with view.open("rb") as stream:
                transport = make_reader(stream).get_header().profile == "hc-episode-mcap/1"
            if cli and transport:
                raise ValueError("Native CLI receipt requires a raw ROS MCAP")
            if not transport:
                from .x1_replay import ordinary_session, prepare_recording

                meta = ordinary_session(view, cfg) if not projected else None
                configured = selected_topics(cfg)
                inspect_topics = configured | {
                    alias for topic in configured
                    for alias in cfg.topic_aliases.get(topic, ALIASES.get(topic, ()))
                }
                depth_topics = {topic for cam in cfg.cameras if cam.kind == "depth"
                                for topic in (cam.topic, *cfg.topic_aliases.get(cam.topic, ALIASES.get(cam.topic, ())))}
                source_inventory = inspect(view, progress, selected_topics=inspect_topics,
                                           depth_profiles=cfg.collection_mode == "RGB" or meta is not None,
                                           depth_topics=depth_topics if training_alignment in PHYSICAL_REPLAY_VERSIONS else ())
                cfg = include_recorded_depth(cfg, source_inventory)
                if meta is not None:
                    if cli:
                        raise ValueError("This receipt describes OpenArm reads, not an X1 session")
                    return prepare_recording(view, destination, cfg, meta, source_inventory, progress,
                                             training_alignment=training_alignment, preview_frames=preview_frames,
                                             rgb_keyframe_interval=rgb_keyframe_interval, depth_encoder_pools=depth_encoder_pools)
        recording, evidence = _prepare(view, destination, cfg, progress,
                                       source_inventory=source_inventory, source_sha256=source_sha256, **options)
        if projected:
            from hc_data_platform.hc_lerobot.motion_capture_projection import (
                COMMAND,
                GRIPS,
                MOTION_CAPTURE_VERSION,
                STATE,
            )

            from .replay.motion_timing import RawTaskTiming
            evidence["inventory"] = raw_inventory
            evidence["motion_capture"] = dict(contract=MOTION_CAPTURE_VERSION, state_topic=STATE,
                                               published_action_topic=COMMAND, logical_grip_topic=GRIPS,
                                               raw_sha256=source_sha256,
                                               raw_timing=RawTaskTiming(original, capture_snapshot).report(),
                                               training_timeline=evidence.get("training_timeline", "one causal vector per measured state"))
            if selected := evidence.get("selected_mcap"):
                selected["contents"] = "derived task vectors; original publications retained in Raw"
            if "selected_mcap" in evidence:
                evidence["selected_mcap"]["source_size_bytes"] = original.stat().st_size
            (Path(destination) / "mcap-provenance.json").write_bytes(canonical(evidence))
        return recording, evidence


def _prepare(path, destination, config, progress=lambda: None, *, cli=None, replay_dependencies=None, replay_required=(), replay_extra=(), replay_end=None, preserve_source=False, fill_action_gaps=False, interpolate_short_gaps=False, source_inventory=None, source_sha256=None, preview_frames=None, training_alignment=None, rgb_keyframe_interval=RGB_KEYFRAME_INTERVAL, depth_encoder_pools=DEPTH_ENCODER_POOLS):
    config = McapProcessingConfig.model_validate(config)
    if training_alignment not in REPLAY_VERSIONS:
        config = config.current_joint_timing()
    if config.semantic_output is not None:
        from .mcap.semantic import prepare_semantic

        return prepare_semantic(path, destination, config, progress, cli=cli, training_alignment=training_alignment, source_inventory=source_inventory, source_sha256=source_sha256, preview_frames=preview_frames, rgb_keyframe_interval=rgb_keyframe_interval, depth_encoder_pools=depth_encoder_pools)
    path, destination = Path(path), Path(destination)
    with path.open("rb") as stream:
        if make_reader(stream).get_header().profile == "hc-episode-mcap/1":
            from .mcap.transport import prepare_transport

            return prepare_transport(path, destination, progress)
    replay = training_alignment in REPLAY_VERSIONS
    physical_replay = training_alignment in PHYSICAL_REPLAY_VERSIONS
    source_aligned = training_alignment == LEROBOT_RECORD_REPLAY_V3
    camera_policy = getattr(config, "camera_quality_policy", None) or (
        "source-time-nearest/1" if source_aligned
        else "lerobot-cache/1" if training_alignment == LEROBOT_RECORD_REPLAY
        else "source-age-strict/1")
    replay_dependencies = replay_dependencies or {}
    if replay:
        preserve_source = False
        if not source_aligned:
            fill_action_gaps = interpolate_short_gaps = False
    inventory = inspect(path, progress, selected_topics=selected_topics(config)
                        if config.cameras or config.collection_mode == "JOINT_ONLY" else None,
                        depth_profiles=training_alignment in REPLAY_VERSIONS,
                        depth_topics={c.topic for c in config.cameras if c.kind == "depth"}
                        if physical_replay else ())
    cfg = resolve(config, inventory, fill_action_gaps=fill_action_gaps)
    if replay and not cfg.action_topic:
        raise ValueError("MCAP_REPLAY_ACTION_SOURCE_REQUIRED: the recording has no explicitly mapped command stream")
    version = VERSION if cfg.normalization else "native-mcap-recording/3"
    clock = cfg.primary_camera if cfg.time_source == "RGB_LOG_TIME" else cfg.state_topic
    if not replay and inventory[clock].get("backwards_timestamps"):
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
    cameras, times, camera_events, pixel_hashes = {}, {}, {}, {}
    declared_cameras = {c.topic: c for c in cfg.cameras}
    extra_required_topics = (set(replay_required) - set(numeric) - set(declared_cameras)) if source_aligned else set()
    extra_required_bounds = {}
    try:
        with path.open("rb") as stream:
            for ordinal, (schema, channel, message) in enumerate(make_reader(stream, validate_crcs=True).iter_messages(
                log_time_order=False
            )):
                progress()
                kind = inventory.get(channel.topic, {}).get("kind", "other")
                if kind in {"rgb", "depth"} and cfg.collection_mode == "RGB":
                    if declared_cameras and channel.topic not in declared_cameras:
                        continue
                    projected = copy.copy(channel)
                    if kind == "depth" and not inventory[channel.topic].get("depth_profile"):
                        projected.metadata = {
                            **channel.metadata,
                            "hc.depth_source": json.dumps(
                                depth_contract(
                                    inventory[channel.topic]["encoding"], cfg.depth_scale_m_per_unit
                                )
                            ),
                        }
                    frame = decode_camera(schema, projected, message, decoder,
                                          declared_png_depth=physical_replay and kind == "depth")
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
                    if kind == "depth" and cfg.depth_scale_m_per_unit is not None and frame.profile["scale_m_per_unit"] != cfg.depth_scale_m_per_unit:
                        raise ValueError("MCAP_DEPTH_UNITS_CONFLICT: source profile differs from configured physical scale")
                    if frame.profile != camera["profile"]:
                        raise ValueError("MCAP_DEPTH_PROFILE_CHANGED")
                    if camera["shape"] != frame.pixels.shape:
                        raise ValueError("MCAP_CAMERA_LAYOUT_CHANGED")
                    if replay:
                        stamp = message.log_time
                        body = decoded(schema, channel, message, decoder)
                        measured, source_clock = replay_source_stamp(body, message, camera=True)
                        frame_id = get_field(get_field(body, "header", {}), "frame_id", "")
                        camera_events.setdefault(channel.topic, []).append(
                            CameraArrival(stamp, measured, source_clock, ordinal, message.sequence, frame_id)
                        )
                        frame_key = ordinal
                        if physical_replay:
                            pixel_hashes[ordinal] = hashlib.sha256(np.ascontiguousarray(frame.pixels)).hexdigest()
                    else:
                        stamp = capture_stamp(schema, channel, message, decoder, cfg)
                        frame_key = stamp
                    frames.add(channel.topic, frame_key, message.sequence, frame.pixels)
                    times.setdefault(channel.topic, []).append(stamp)
                elif channel.topic in numeric:
                    value = decoded(schema, channel, message, decoder)
                    roles = [role for role in ("state", "action")
                             if (getattr(cfg, role + "_topic") or cfg.state_topic) == channel.topic]
                    names = {name for role in roles for name in cfg.layout(role)[0]}
                    required = {name for role in roles for name in cfg.required_axes(role)}
                    selected = joint_values(value, names, required, topic=channel.topic, stamp=message.log_time)
                    if replay:
                        ready = replay_dependencies.get((channel.topic, message.log_time, message.sequence), message.log_time)
                        source, _ = replay_source_stamp(value, message)
                        index_stamp = source if source_aligned else ready
                        numeric[channel.topic].append((index_stamp, selected, source, message.log_time))
                    else:
                        numeric[channel.topic].append((capture_stamp(schema, channel, message, decoder, cfg, value), selected))
                elif channel.topic in extra_required_topics:
                    value = decoded(schema, channel, message, decoder)
                    source, _ = replay_source_stamp(value, message)
                    prev = extra_required_bounds.get(channel.topic)
                    extra_required_bounds[channel.topic] = (source, source) if prev is None else (min(prev[0], source), max(prev[1], source))
        frames.finish_writes()
        last_camera_arrivals = [max(topic_times) for topic_times in times.values()]
        if replay:
            camera_sources, camera_models = camera_updates(
                camera_events, declared_cameras, pair_devices=physical_replay, index_by_source=source_aligned)
            times = {topic: sorted(stamps) for topic, stamps in camera_sources.items()}
            undated_cameras = {topic for topic, events in camera_events.items() if any(event.source is None for event in events)}
        else:
            times = {topic: sorted(set(stamps)) for topic, stamps in times.items()}
        for topic in numeric:
            numeric[topic].sort(key=(lambda x: (x[0], x[3])) if replay else (lambda x: x[0]))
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
        if replay:
            required = [samples[0][0] for samples in numeric.values() if samples]
            required += [samples[0] for topic, samples in times.items()
                         if topic not in declared_cameras or declared_cameras[topic].required or topic == cfg.primary_camera]
            if source_aligned:
                required_ends = [samples[-1][0] for samples in numeric.values() if samples]
                required_ends += [samples[-1] for topic, samples in times.items()
                                  if topic not in declared_cameras or declared_cameras[topic].required or topic == cfg.primary_camera]
                for topic in replay_required:
                    if not inventory.get(topic, {}).get("message_count"):
                        raise ValueError(f"MCAP_REQUIRED_SIGNAL_MISSING: {topic}")
                    if topic in numeric:
                        required.append(numeric[topic][0][0])
                        required_ends.append(numeric[topic][-1][0])
                    elif topic in times:
                        required.append(times[topic][0])
                        required_ends.append(times[topic][-1])
                    else:
                        bounds = extra_required_bounds.get(topic)
                        if bounds is None:
                            raise ValueError(f"MCAP_REQUIRED_SIGNAL_MISSING: {topic}")
                        required.append(bounds[0])
                        required_ends.append(bounds[1])
                anchor_sources = times.get(cfg.primary_camera) if cfg.primary_camera and cfg.primary_camera in times else None
                ticks = source_aligned_grid(required, required_ends, cfg.fps, anchor_sources=anchor_sources)
                start, end = ticks[0], ticks[len(ticks) - 1]
                duration_ns = end - start
            else:
                for topic in replay_required:
                    if not inventory.get(topic, {}).get("message_count"):
                        raise ValueError(f"MCAP_REQUIRED_SIGNAL_MISSING: {topic}")
                    required.append(inventory[topic]["first_log_time_ns"])
                endings = [samples[-1][0] for samples in numeric.values()] + last_camera_arrivals
                endings += [inventory[topic]["last_log_time_ns"] for topic in replay_extra if topic in inventory and inventory[topic]["message_count"]]
                if replay_end is not None:
                    endings.append(replay_end)
                start, end = max(required), max(endings)
                duration_ns = end - start
                if cli:
                    cli.check_layout(cfg)
                    start = cli.rows[0].read_ns["state"]
                    duration_ns = cli.rows[-1].read_ns["action"] - start
                    ticks = [row.read_ns["state"] for row in cli.rows]
                else:
                    ticks = replay_grid(required, end, cfg.fps, training_alignment)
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
        elif replay:
            count = len(ticks)
        else:
            count = (
                (2 * duration_ns * cfg.fps + cfg.fps) // 2_000_000_000
                if cfg.alignment_policy == "FIXED_GRID"
                else round(duration_ns * cfg.fps / 1e9)
            ) + 1
        if duration_ns > 24 * 3600 * 1_000_000_000:
            raise ValueError("MCAP_DURATION_LIMIT: split recordings exceeding 24 hours")
        limit = round(cfg.maximum_time_error_ms * 1e6)

        def sample_index(stamps, target, tolerance=None):
            if source_aligned:
                return source_nearest_index(stamps, target, JOINT_MAX_AGE_NS if tolerance is None else tolerance)
            if replay:
                return causal_index(stamps, target)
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
        depth_count = sum(1 for c in cameras.values() if c["kind"] == "depth")
        per_depth_pools = (
            max(2, depth_encoder_pools // depth_count)
            if (depth_encoder_pools and depth_count > 1)
            else depth_encoder_pools
        )
        for topic, c in cameras.items():
            target = destination / f"videos/{c['id']}.mp4"
            evidence = "hc/depth/" + c["id"].removesuffix("_depth")
            writers[topic] = (
                DepthEvidenceVideo(
                    target, destination / evidence, cfg.fps, c["shape"], require_source_profile=True, preview_frames=preview_frames,
                    encoder_pools=per_depth_pools,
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
        grid_times = ticks if replay else primary
        repairs = {}
        if interpolate_short_gaps:
            repairs = {topic: short_gap_fills(grid_times, [(x[0], x[1]) for x in samples], numeric_times[topic], sample_index)
                       for topic, samples in numeric.items()}
        # This rule uses the preserved training clock. Only the leading and
        # trailing runs outside accepted command frames may use state labels.
        first_command = count
        last_command = -1
        if fill_action_gaps:
            action_times = numeric_times[cfg.action_topic]
            first_command = next((i for i, t in enumerate(grid_times)
                                  if sample_index(action_times, t) is not None), count)
            if first_command < count:
                last_command = next(i for i in range(count - 1, first_command - 1, -1)
                                    if sample_index(action_times, grid_times[i]) is not None)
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
            sensor_topics = list(TOPICS)
            if replay:
                sensor_topics.extend(native_feature_topic(name) for name in SOURCE_TIMING_FEATURES)
            channels = {t: writer.register_channel(t, "json", schema) for t in sensor_topics}
            parallel_cameras = len(cameras) > 1
            cam_executors = (
                {
                    t: ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"mcap-cam-{i}")
                    for i, t in enumerate(cameras)
                }
                if parallel_cameras
                else {"__depth__": ThreadPoolExecutor(max_workers=1, thread_name_prefix="mcap-depth")}
            )
            pending_writes = dict.fromkeys(cameras) if parallel_cameras else {"__depth__": None}
            body_failed = False
            try:
                for index in range(count):
                    progress()
                    offset = (
                        primary[index] - start
                        if preserve_source
                        else ticks[index] - start if replay else round(index * 10**9 / cfg.fps)
                    )
                    target = start + offset
                    read = cli.rows[index] if cli else None
                    if read:
                        # The dataset runs on its nominal presentation clock. Source reads do not.
                        offset = (index * 10**9 + cfg.fps // 2) // cfg.fps
                    reasons, images = [], {}
                    camera_timing, camera_failures, source_diagnostics = {}, {}, {}
                    p = index if preserve_source else sample_index(primary, read.cutoff(clock) if read else target)
                    stamp = primary[p] if p is not None else target
                    stale = stamp == previous_primary
                    if replay:
                        stale, stamp = False, target
                    elif cfg.alignment_policy == "FIXED_GRID":
                        primary_age = JOINT_MAX_AGE_NS
                        stale = p is not None and target - primary[p] > primary_age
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
                        reference = read.cutoff(topic) if read else stamp
                        if key == TOPICS[1] and not cfg.action_topic:
                            reference = (
                                primary[p + 1]
                                if p is not None
                                and p + 1 < len(primary)
                                and primary[p + 1] - stamp <= 100_000_000
                                else -1
                            )
                        pos = sample_index(numeric_times[topic], reference)
                        if read and pos is None:
                            raise ValueError("Native CLI receipt has no available input for " + topic)
                        sample = numeric[topic][pos][1] if pos is not None else {}
                        # Diagnostic evidence is not an accepted alignment. Retain
                        # the closest timestamp even when it exceeds tolerance.
                        times_for_topic = numeric_times[topic]
                        insertion = bisect.bisect_left(times_for_topic, reference)
                        candidates = [j for j in (insertion - 1, insertion) if 0 <= j < len(times_for_topic)]
                        closest = min(candidates, key=lambda j: (abs(times_for_topic[j] - reference), times_for_topic[j])) if candidates else None
                        origin = {}
                        source_time = numeric[topic][pos][2 if replay else 0] if pos is not None else None
                        if replay and pos is not None:
                            origin.update(arrival_time_ns=numeric[topic][pos][3], available_time_ns=numeric[topic][pos][0])
                            if read:
                                origin["available_time_ns"] = cli.delivered_ns(numeric[topic][pos][3])
                        source_topic = topic
                        if (fill_action_gaps and key == TOPICS[1] and pos is None
                                and not first_command < index < last_command):
                            # Use the very same state selection as observation.state on the
                            # next preserved training frame, including its acceptance window.
                            next_index = min(index + 1, count - 1)
                            state_target = grid_times[next_index]
                            state_pos = sample_index(numeric_times[cfg.state_topic], state_target)
                            origin = {"action_origin": "unfilled_state", "source_frame": next_index,
                                      "state_reference_timestamp_ns": state_target}
                            source_topic = cfg.state_topic
                            if state_pos is not None:
                                state_entry = numeric[cfg.state_topic][state_pos]
                                state_time, state = state_entry[2 if replay else 0], state_entry[1]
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
                            "nearest_source_timestamp_ns": source_time if replay else times_for_topic[closest] if closest is not None and reference >= 0 else None,
                            "alignment_reference_timestamp_ns": reference if reference >= 0 else None,
                            "source_topic": source_topic,
                            "names": list(names),
                            "units": list(units) if units else ["unknown"] * len(names),
                        }
                    for topic, c in cameras.items():
                        j = (
                            source_nearest_index(times[topic], stamp)
                            if source_aligned
                            else sample_index(times[topic], read.cutoff(topic) if read else stamp, 50_000_000 if c["kind"] == "depth" else JOINT_MATCH_NS)
                        )
                        arrival = times[topic][j] if j is not None else None
                        source_ns = arrival
                        frame_key = arrival
                        if replay:
                            sample = camera_sources[topic].get(arrival)
                            source_ns = sample.source if sample else None
                            source_clock = sample.clock if sample else None
                            frame_key = sample.ordinal if sample else None
                            if read and sample is None:
                                raise ValueError("Native CLI receipt has no available image for " + topic)
                            cache_ns = cli.delivered_ns(arrival) if read else arrival
                            at = read.read_ns[c["kind"]] if read else stamp
                            timing, failure, diagnostic = replay_camera_timing(at, cache_ns, source_ns, source_clock, camera_policy)
                            if physical_replay:
                                physical = dict(arrival_time_ns=sample.arrival if sample else None,
                                                cache_ready_time_ns=cache_ns, source_sequence=sample.sequence if sample else None,
                                                frame_id=sample.frame_id if sample else None,
                                                source_pixel_sha256=pixel_hashes[sample.ordinal] if sample else None)
                                timing.update(physical)
                                if diagnostic:
                                    diagnostic.update(physical)
                                    source_diagnostics[topic] = diagnostic
                                if failure:
                                    failure.update(physical)
                            camera_timing[c["id"]] = {**timing, "topic": topic, "kind": c["kind"]}
                            if failure:
                                reasons.extend(topic + ":" + reason for reason in failure["reasons"])
                                camera_failures[topic] = failure
                        row = frames.get(topic, frame_key) if frame_key is not None else None
                        if row is None:
                            reasons.append(topic + ":missing")
                        pixels = row[1] if row is not None else np.zeros(
                            c["shape"], dtype=np.uint16 if c["kind"] == "depth" else np.uint8
                        )
                        if c["kind"] == "depth":
                            # Each queued write retains its read-only input frame.
                            slot = topic if parallel_cameras else "__depth__"
                            if pending_writes[slot] is not None:
                                pending_writes[slot].result()
                            pending_writes[slot] = cam_executors[slot].submit(
                                writers[topic].write, pixels,
                                c["profile"]["scale_m_per_unit"] if row else None,
                                source_id=topic,
                                source_seq=(row[0] if row[0] else j) if row else None,
                                source_identity=(topic, frame_key) if row else None,
                                source_timestamp_ns=source_ns if row else None,
                                target_timestamp_ns=read.read_ns["depth"] if read else target,
                                source_clock=(source_clock or "not_received")
                                if replay and topic in undated_cameras else None,
                                missing=row is None,
                                invalid_values=c["profile"]["invalid_values"] if row else (),
                                max_time_error_ns=CAMERA_MAX_AGE_NS if training_alignment in REPLAY_VERSIONS else None,
                                source_profile=c["profile"] if row else None,
                            )
                        elif parallel_cameras:
                            if pending_writes[topic] is not None:
                                pending_writes[topic].result()
                            pending_writes[topic] = cam_executors[topic].submit(writers[topic].write, pixels)
                        else:
                            writers[topic].write(pixels)
                        if row:
                            images.setdefault(c["id"].removesuffix("_depth"), {})[c["kind"]] = {
                                "source_timestamp_ns": source_ns, **({"arrival_time_ns": timing["arrival_time_ns"]} if replay else {}),
                            }
                    valid = not reasons
                    invalid += not valid
                    values[TOPICS[2]] = {"valid": valid, "source_frame": index, "reasons": reasons}
                    if camera_failures:
                        values[TOPICS[2]]["camera_failures"] = camera_failures
                    if source_diagnostics:
                        values[TOPICS[2]]["camera_source_diagnostics"] = source_diagnostics
                    values[TOPICS[3]] = stamp
                    if replay:
                        camera_samples = {"observation.images." + camera: timing["source_timestamp_ns"]
                                          for camera, timing in camera_timing.items()}
                        samples = {"observation.state": values[TOPICS[0]]["source_timestamp_ns"],
                                   "action": values[TOPICS[1]]["source_timestamp_ns"], **camera_samples}
                        camera_evidence = {"observation.images." + camera: timing for camera, timing in camera_timing.items()}
                        timing_values = replay_timing_values(stamp, start, samples, camera_evidence, camera_failures, source_diagnostics, source_aligned=source_aligned)
                        values.update({native_feature_topic(name): value for name, value in timing_values.items()})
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
                                    **({"camera_timing": camera_timing} if camera_timing else {}),
                                    "target_time_ns": stamp,
                                    **({"device_read_ns": read.read_ns} if read else {}),
                                    "invalid_reasons": reasons,
                                },
                            }
                        )
                        + b"\n"
                    )
                for future in pending_writes.values():
                    if future is not None:
                        future.result()
                writer.finish()
            except BaseException:
                body_failed = True
                raise
            finally:
                for executor in cam_executors.values():
                    executor.shutdown(wait=True)
                frames.release_memory()
                writer_list = list(writers.values())
                if len(writer_list) <= 1:
                    for video in writer_list:
                        try:
                            video.close()
                        except BaseException:
                            if not body_failed:
                                raise
                else:
                    with ThreadPoolExecutor(
                        max_workers=min(6, len(writer_list)),
                        thread_name_prefix="mcap-close",
                    ) as close_pool:
                        close_futures = [
                            close_pool.submit(copy_context().run, video.close)
                            for video in writer_list
                        ]
                        first_close_exc = None
                        for future in close_futures:
                            try:
                                future.result()
                            except BaseException as exc:
                                if first_close_exc is None:
                                    first_close_exc = exc
                        if first_close_exc is not None and not body_failed:
                            raise first_close_exc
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
                for t in sensor_topics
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
            **({"training_alignment": training_alignment,
                "training_timeline": "configured_fps_source_nearest" if source_aligned else "configured_fps_latest_arrival",
                "camera_timing": "source-and-cache-age/1", "last_relevant_arrival_ns": end,
                "required_observations_ready_ns": start} if replay else {}),
            **({"camera_cache_models": camera_models, "camera_quality_policy": camera_policy,
                "pixel_digest": "sha256 of C-contiguous decoded source pixels before video encoding",
                "clock_rounding": "nearest_integer_ns",
                "camera_source_limit_ns": CAMERA_MAX_AGE_NS, "camera_cache_limit_ns": CAMERA_CACHE_LIMIT_NS}
               if physical_replay else {}),
            **({"training_timeline": "native-cli-device-read-times/1", "native_cli_timing": cli.evidence,
                "required_observations_ready_ns": max(required)} if cli else {}),
            "source_origin_ns": start,
            "duration_ns": recording_duration_ns,
            "clock": "ros_header_stamp" if source_aligned or (not replay and cfg.normalization) else "mcap_log_time",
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
                **({name: dict(dtype="float64" if name in {"observation.source_time", "observation.recording_time"} else "float32",
                               shape=[len(value["names"])], names=value["names"])
                    for name, value in timing_values.items()} if replay else {}),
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


def short_gap_fills(timeline, samples, sample_times, nearest):
    """Return sparse per-frame repairs. Only aligned input values can be endpoints."""
    fills = {}
    last = {}
    for right, target in enumerate(timeline):
        pos = nearest(sample_times, target)
        if pos is None:
            continue
        source_stamp, sample = samples[pos]
        for axis, right_value in sample.items():
            previous = last.get(axis)
            last[axis] = (right, right_value, source_stamp)
            if previous is None:
                continue
            left, left_value, left_stamp = previous
            if not 1 <= right - left - 1 <= 2:
                continue
            for frame in range(left + 1, right):
                weight = (timeline[frame] - timeline[left]) / (target - timeline[left])
                value = (1.0 - weight) * left_value + weight * right_value
                evidence = {
                    "source": "linear_interpolation",
                    "left_frame": left,
                    "right_frame": right,
                    "left_source_timestamp_ns": left_stamp,
                    "right_source_timestamp_ns": source_stamp,
                }
                fills.setdefault(frame, {})[axis] = (value, evidence)
    return fills
