"""Project X1 hardware axes at receipt time; the shared recorder replay owns sampling and media."""

import json
import math
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from mcap.reader import make_reader
from mcap.writer import Writer
from mcap_ros2._dynamic import serialize_dynamic
from mcap_ros2.decoder import DecoderFactory

from hc_data_platform.capture_schemes.schema import native_topic
from hc_data_platform.data_formats.depth_evidence import file_hash
from hc_data_platform.episode_store.committed_mcap import _ROS_DEFINITIONS
from hc_data_platform.episode_store.models import canonical
from hc_data_platform.hc_lerobot.action_origins import PROVENANCE_TOPIC
from hc_data_platform.hc_lerobot.recording_grips import logical_grip_groups
from hc_data_platform.hc_lerobot.reference import (
    X1_BODY_JOINTS,
    _PublishedBody,
    _recording_body,
    camera_feature,
)

from .mcap_contracts import CameraMapping, McapProcessingConfig
from .mcap_selection import ALIASES

STATE = "observation.state"
ACTION = "action"
JOINT = "sensor_msgs/msg/JointState"
TIMELINE = "x1-lerobot-record-replay/v1"
TIMELINE_V2 = "x1-lerobot-record-replay/v2"
TIMELINE_V3 = "x1-lerobot-record-replay/v3"
WIRE = "/internal/recording/published_action"


@dataclass
class Sample:
    arrival: int
    source: int
    values: tuple
    valid: tuple
    times: tuple
    body_arrival: int
    body_source: int


def ros_header(stamp):
    return {"stamp": {"sec": stamp // 10**9, "nanosec": stamp % 10**9}, "frame_id": ""}


def ordinary_session(path, cfg):
    from hc_data_platform.hc_lerobot.inputs import read_recording_metadata

    if (
        cfg.semantic_output is not None
        or cfg.normalization
        or (cfg.postprocessing_rules and getattr(cfg.postprocessing_rules, "active", True))
    ):
        return None
    meta = read_recording_metadata(path)
    if not meta or any(
        meta.get(key) for key in ("capture_snapshot", "capture_snapshots", "capture_mode")
    ):
        return None
    api = json.loads(meta.get("robot_api_info") or "{}")
    if (api.get("recording") or {}).get("schema") == "hc-servoj-recording/v1" or (
        meta.get("profile_id") == "x1" or meta.get("robot_name") == "x1"
    ):
        return meta
    return None


def physical_axes(raw, cfg, meta, inventory, checkpoint):
    from .mcap_native import replay_source_stamp

    info = json.loads(meta.get("robot_api_info") or "{}")
    body = _recording_body(info)
    public = info.get("endpoints", {}).get("commanded_joint_states")
    logical = info.get("endpoints", {}).get("grip_targets")
    state = "/observation/joint_states"
    raw_action = "/action/joint_states"
    state = state if inventory.get(state, {}).get("message_count") else cfg.state_topic
    raw_action = (
        raw_action if inventory.get(raw_action, {}).get("message_count") else cfg.action_topic
    )
    channels = {x for x in (state, public, WIRE, raw_action, logical) if x}
    messages = {topic: [] for topic in channels}
    decoder = DecoderFactory()
    translator = _PublishedBody(info) if public and body else None
    with raw.open("rb") as stream:
        for schema, channel, msg in make_reader(stream, validate_crcs=True).iter_messages(
            topics=sorted(channels)
        ):
            checkpoint()
            if schema is None or schema.name != JOINT or channel.message_encoding != "cdr":
                raise ValueError(f"X1_JOINT_SOURCE_SCHEMA: {channel.topic}")
            value = decoder.decoder_for(channel.message_encoding, schema)(msg.data)
            measured, _ = replay_source_stamp(value, msg)
            if channel.topic == public and translator is not None:
                value = translator.select(value)
                if value is None:
                    continue
            if len(value.name) != len(value.position):
                raise ValueError(f"X1_JOINT_LAYOUT: {channel.topic}")
            messages[channel.topic].append(
                (msg.log_time, measured, tuple(value.name), tuple(value.position))
            )
    if not messages.get(state):
        raise ValueError("X1_STATE_SOURCE_MISSING")
    if body and public and messages.get(public):
        action = public
    elif body and (inventory.get(WIRE, {}).get("message_count") or PROVENANCE_TOPIC in inventory):
        action = WIRE
    elif body and public in inventory:
        action = public
    else:
        action = raw_action
    if not messages.get(action):
        raise ValueError("X1_PUBLISHED_ACTION_SOURCE_MISSING")
    actual = messages[state][0][2]
    if body:
        body_names, units = body["body"]["model_names"], body["body"]["units"]
    else:
        body_names = (
            list(X1_BODY_JOINTS) if set(actual).intersection(X1_BODY_JOINTS) else list(actual)
        )
        units = list(cfg.layout("state")[1]) if tuple(body_names) == cfg.layout("state")[0] else []
        units = units or ["rad"] * len(body_names)
    groups = logical_grip_groups(info) if logical and body else {}
    hand_groups = [g for g in (body or {}).get("hands", groups) if g in groups]
    grips = [groups[g] for g in hand_groups]
    names = [*body_names, *grips]
    if len(set(names)) != len(names):
        raise ValueError("X1_DUPLICATE_MODEL_AXIS")
    histories = {}
    for role, source in ((STATE, state), (ACTION, action)):
        # All updates at the same arrival time are visible on that tick.
        events = [(row, False) for row in messages[source]]
        if grips:
            events.extend((row, True) for row in messages.get(logical, ()))
        events.sort(key=lambda entry: entry[0][0])
        values = [None] * len(names)
        valid = [False] * len(names)
        stamps = [-1] * len(names)
        body_receipt = body_source = None
        samples = []
        # Some historic X1 files contain only a subset of the model axes. Keep their masks.
        observed = {name for _, _, axis, _ in messages[source] for name in axis}
        required = set(body_names) if body else set(body_names).intersection(observed)
        if not required:
            raise ValueError(f"X1_NO_REQUIRED_AXES: {source}")
        for (arrival, measured, axes, positions), hand in events:
            if hand:
                fields = [g + (".state" if role == STATE else ".action") for g in grips]
                for i, field in enumerate(fields, len(body_names)):
                    bit = positions[axes.index(field)] if axes.count(field) == 1 else None
                    valid[i] = bit in (0.0, 1.0)
                    values[i] = float(bit) if valid[i] else None
                    if valid[i]:
                        stamps[i] = measured
            else:
                if len(set(axes)) != len(axes):
                    raise ValueError(f"X1_DUPLICATE_JOINT: {source}")
                lookup = dict(zip(axes, positions, strict=True))
                if not required.intersection(lookup):
                    continue
                body_receipt, body_source = arrival, measured
                for i, name in enumerate(body_names):
                    position = lookup.get(name)
                    valid[i] = position is not None and math.isfinite(position)
                    if position is not None and math.isinf(position):
                        raise ValueError(f"X1_NONFINITE_JOINT: {source}.{name}")
                    if valid[i]:
                        values[i], stamps[i] = float(position), measured
            if body_receipt is None or any(
                stamps[i] < 0 for i, n in enumerate(body_names) if n in required
            ):
                continue
            samples.append(
                Sample(
                    arrival,
                    max(stamps),
                    tuple(values),
                    tuple(valid),
                    tuple(stamps),
                    body_receipt,
                    body_source,
                )
            )
        if not samples:
            raise ValueError(f"X1_INCOMPLETE_BODY: {source}")
        histories[role] = samples
    return dict(
        names=names,
        units=[*units, *(["1"] * len(grips))],
        histories=histories,
        source_topics={STATE: state, ACTION: action},
        grips=grips,
        groups=hand_groups,
        grip_topic=logical,
        info=info,
    )


def cameras_for(cfg, axes, inventory):
    available = {
        t: d
        for t, d in inventory.items()
        if d.get("message_count") and d["kind"] in {"rgb", "depth"}
    }
    result = []
    declared = {
        c["topic"]: c["feature"].removeprefix("observation.images.")
        for c in axes["info"].get("recording", {}).get("cameras", ())
    }
    for camera in cfg.cameras:
        found = [
            t
            for t in (
                camera.topic,
                *cfg.topic_aliases.get(camera.topic, ALIASES.get(camera.topic, ())),
            )
            if t in available
        ]
        if not found and camera.required:
            raise ValueError(f"X1_REQUIRED_CAMERA_MISSING: {camera.topic}")
        if len(found) > 1:
            raise ValueError(f"X1_AMBIGUOUS_CAMERA: {found}")
        if found:
            topic = found[0]
            result.append(
                camera.model_copy(
                    update={"topic": topic, "camera_id": declared.get(topic, camera.camera_id)}
                )
            )
    used = {c.topic for c in result}
    for topic, desc in available.items():
        if topic in used or topic + "/compressed" in available:
            continue
        name = declared.get(topic, camera_feature(topic).removeprefix("observation.images."))
        if desc["kind"] == "depth" and not name.endswith("_depth"):
            name += "_depth"
        result.append(
            CameraMapping(
                camera_id=name,
                topic=topic,
                kind=desc["kind"],
                message_type=desc["schema"],
                required=desc["kind"] == "rgb",
            )
        )
    return result


def project(raw, target, cfg, meta, inventory, checkpoint):
    axes = physical_axes(raw, cfg, meta, inventory, checkpoint)
    cameras = cameras_for(cfg, axes, inventory)
    camera_topics = {c.topic for c in cameras}
    counts = Counter()
    channels = {}
    original_topics = axes["source_topics"]
    with target.open("xb") as output, raw.open("rb") as stream:
        writer = Writer(output, enable_crcs=True, enable_data_crcs=True)
        writer.start(profile="ros2", library=TIMELINE)
        definition = _ROS_DEFINITIONS[JOINT]
        schema_id = writer.register_schema(JOINT, "ros2msg", definition.encode())
        encode = serialize_dynamic(JOINT, definition)[JOINT]
        for role, samples in axes["histories"].items():
            topic = original_topics[role]
            cid = writer.register_channel(topic, "cdr", schema_id)
            for seq, sample in enumerate(samples):
                checkpoint()
                selected = [
                    (n, v)
                    for n, v in zip(axes["names"], sample.values, strict=True)
                    if v is not None
                ]
                names, values = zip(*selected, strict=True)
                msg = dict(
                    header=ros_header(sample.body_source),
                    name=list(names),
                    position=list(values),
                    velocity=[],
                    effort=[],
                )
                writer.add_message(cid, sample.arrival, encode(msg), sample.arrival, seq)
                counts[topic] += 1
        if camera_topics:
            for schema, channel, msg in make_reader(stream, validate_crcs=True).iter_messages(
                topics=sorted(camera_topics)
            ):
                checkpoint()
                if channel.id not in channels:
                    sid = writer.register_schema(schema.name, schema.encoding, schema.data)
                    channels[channel.id] = writer.register_channel(
                        channel.topic, channel.message_encoding, sid, channel.metadata
                    )
                writer.add_message(
                    channels[channel.id], msg.log_time, msg.data, msg.publish_time, msg.sequence
                )
                counts[channel.topic] += 1
        writer.add_metadata(
            "hc.capture.format",
            dict(parser_version=TIMELINE, output=json.dumps(cfg.semantic_output)),
        )
        writer.finish()
    # Preserve public logical names and the frozen unit order, including nullable grip axes.
    media_cfg = McapProcessingConfig(
        collection_mode="RGB" if cameras else "JOINT_ONLY",
        time_source="STATE_LOG_TIME",
        state_topic=original_topics[STATE],
        action_topic=original_topics[ACTION],
        state_joint_names=axes["names"],
        action_joint_names=axes["names"],
        state_joint_units=axes["units"],
        action_joint_units=axes["units"],
        state_required_axes=[],
        action_required_axes=[],
        fps=cfg.fps,
        cameras=cameras,
        depth_scale_m_per_unit=cfg.depth_scale_m_per_unit,
    )
    return axes, media_cfg, counts


def latest(samples, target):
    index = bisect_right(samples, target, key=lambda sample: sample.arrival) - 1
    if index < 0:
        raise ValueError("X1_REPLAY_SOURCE_NOT_READY")
    return samples[index]


def nearest_sample(sorted_samples, stamps, target):
    from hc_data_platform.hc_lerobot.recording_time import nearest_index

    index = nearest_index(stamps, target)
    if index is None:
        raise ValueError("X1_REPLAY_SOURCE_NOT_READY")
    return sorted_samples[index]


def frameset_ticks(view, writer, channels, ticks, declared, counts, checkpoint, *, source_aligned=False):
    """Resolve pair arrivals before reading the selected payloads a second time."""
    from hc_data_platform.episode_store.mcap_images import get_field
    from hc_data_platform.verification.ports import McapRos2DecoderProbe

    from .mcap_native import decoded, replay_source_stamp
    from .replay.camera import CameraArrival, camera_updates

    events = {topic: [] for topic in declared}
    decoder = McapRos2DecoderProbe()

    def messages(stream):
        return make_reader(stream, validate_crcs=True).iter_messages(
            topics=sorted(declared), log_time_order=False
        )

    with view.open("rb") as stream:
        for ordinal, (schema, channel, msg) in enumerate(messages(stream)):
            checkpoint()
            value = decoded(schema, channel, msg, decoder)
            source, clock = replay_source_stamp(value, msg, camera=True)
            frame = get_field(get_field(value, "header", {}), "frame_id", "")
            events[channel.topic].append(
                CameraArrival(msg.log_time, source, clock, ordinal, msg.sequence, frame)
            )
    from hc_data_platform.hc_lerobot.recording_time import nearest_index

    updates, _ = camera_updates(events, declared, pair_devices=True, index_by_source=source_aligned)
    needed = defaultdict(list)
    for published in updates.values():
        times = sorted(published)
        for seq, tick in enumerate(ticks):
            index = nearest_index(times, tick) if source_aligned else (bisect_right(times, tick) - 1)
            if index is not None and index >= 0:
                needed[published[times[index]].ordinal].append((seq, tick))
    with view.open("rb") as stream:
        for ordinal, (schema, channel, msg) in enumerate(messages(stream)):
            checkpoint()
            if ordinal not in needed:
                continue
            if channel.topic not in channels:
                sid = writer.register_schema(schema.name, schema.encoding, schema.data)
                channels[channel.topic] = writer.register_channel(
                    channel.topic, channel.message_encoding, sid, channel.metadata
                )
            for seq, tick in needed[ordinal]:
                writer.add_message(channels[channel.topic], tick, msg.data, tick, seq)
                counts[channel.topic] += 1


def select_ticks(view, target, axes, media_cfg, ticks, cfg, checkpoint, *, timeline=TIMELINE):
    """Freeze the selected ROS messages on each tick, preserving source image payloads."""
    camera_topics = {camera.topic for camera in media_cfg.cameras}
    counts = Counter()
    channels = {}
    latest_camera = {}
    source_aligned = timeline == TIMELINE_V3
    sorted_histories = (
        {role: sorted(samples, key=lambda s: (s.body_source, s.arrival))
         for role, samples in axes["histories"].items()}
        if source_aligned else {}
    )
    source_stamps = (
        {role: [s.body_source for s in samples] for role, samples in sorted_histories.items()}
        if source_aligned else {}
    )
    with view.open("rb") as stream, target.open("xb") as output:
        writer = Writer(output, enable_crcs=True, enable_data_crcs=True)
        writer.start(profile="ros2", library=timeline)
        definition = _ROS_DEFINITIONS[JOINT]
        schema_id = writer.register_schema(JOINT, "ros2msg", definition.encode())
        encode = serialize_dynamic(JOINT, definition)[JOINT]
        for topic in axes["source_topics"].values():
            channels[topic] = writer.register_channel(topic, "cdr", schema_id)
        messages = (
            make_reader(stream, validate_crcs=True).iter_messages(topics=sorted(camera_topics))
            if camera_topics and timeline == TIMELINE
            else iter(())
        )
        upcoming = next(messages, None)
        for seq, tick in enumerate(ticks):
            checkpoint()
            for role, topic in axes["source_topics"].items():
                sample = (
                    nearest_sample(sorted_histories[role], source_stamps[role], tick)
                    if source_aligned
                    else latest(axes["histories"][role], tick)
                )
                selected = [
                    (name, value)
                    for name, value, valid in zip(
                        axes["names"], sample.values, sample.valid, strict=True
                    )
                    if valid and value is not None
                ]
                msg = dict(
                    header=ros_header(sample.body_source),
                    name=[a[0] for a in selected],
                    position=[a[1] for a in selected],
                    velocity=[],
                    effort=[],
                )
                writer.add_message(channels[topic], tick, encode(msg), tick, seq)
                counts[topic] += 1
            while upcoming is not None and upcoming[2].log_time <= tick:
                schema, channel, msg = upcoming
                if channel.topic not in channels:
                    sid = writer.register_schema(schema.name, schema.encoding, schema.data)
                    channels[channel.topic] = writer.register_channel(
                        channel.topic, channel.message_encoding, sid, channel.metadata
                    )
                latest_camera[channel.topic] = msg.data
                upcoming = next(messages, None)
            for topic, payload in sorted(latest_camera.items()):
                writer.add_message(channels[topic], tick, payload, tick, seq)
                counts[topic] += 1
        if camera_topics and timeline in {TIMELINE_V2, TIMELINE_V3}:
            frameset_ticks(
                view,
                writer,
                channels,
                ticks,
                {c.topic: c for c in media_cfg.cameras},
                counts,
                checkpoint,
                source_aligned=source_aligned,
            )
        writer.add_metadata(
            "hc.capture.format",
            dict(parser_version=timeline, output=json.dumps(cfg.semantic_output)),
        )
        writer.finish()
    return counts


def annotate_axes(root, axes, recording, evidence, cfg, checkpoint, *, source_aligned=False):
    from .mcap_native import TOPICS

    source = root / "sensors/robot.mcap"
    trace = root / "source/frames.jsonl"
    fields = {
        STATE: ("observation.state_valid", "observation.state_time_ns"),
        ACTION: ("action.valid", "action.source_time_ns"),
    }
    camera_ids = [c["camera_id"] for c in recording["cameras"]]
    camera_names = ["observation.images." + c for c in camera_ids]
    source_names = sorted([STATE, ACTION, *camera_names])
    extra_fields = {
        "observation.timestamp_ns": ("int64", ["ros_epoch"]),
        "observation.source_timestamp_ns": ("int64", source_names),
    }
    if camera_ids:
        extra_fields["observation.camera_time_ns"] = ("int64", camera_names)
        extra_fields["observation.camera_valid"] = ("bool", camera_names)
    for mask, times in fields.values():
        extra_fields[mask] = ("bool", axes["names"])
        extra_fields[times] = ("int64", axes["names"])
    for name, (dtype, names) in extra_fields.items():
        evidence["output_features"][name] = dict(dtype=dtype, shape=[len(names)], names=list(names))
    for role in (STATE, ACTION):
        spec = evidence["output_features"][role]
        spec["dtype"] = (
            (cfg.semantic_output or {}).get("features", {}).get(role, {}).get("dtype", "float32")
        )
        if axes["grips"]:
            spec["hc.hand_semantics"] = {g: "binary_grasp" for g in axes["groups"]}
            spec["hc.grip_contract_version"] = 1
            if role == STATE:
                spec["hc.grip_state_semantics"] = "previous_command_target"
    channels = {}
    with (
        source.open("rb") as src,
        source.with_suffix(".new").open("xb") as out,
        trace.open() as traces,
    ):
        writer = Writer(out, enable_crcs=True, enable_data_crcs=True)
        writer.start(profile=TIMELINE)
        schema = writer.register_schema("hc-recording-value/1", "jsonschema", b"{}")

        def emit(topic, value, offset, seq):
            if topic not in channels:
                channels[topic] = writer.register_channel(topic, "json", schema)
            writer.add_message(channels[topic], offset, canonical(value), offset, seq)

        sorted_histories = (
            {role: sorted(samples, key=lambda s: (s.body_source, s.arrival))
             for role, samples in axes["histories"].items()}
            if source_aligned else {}
        )
        source_stamps_idx = (
            {role: [s.body_source for s in samples] for role, samples in sorted_histories.items()}
            if source_aligned else {}
        )
        target = None
        last_seq = -1
        for _, channel, msg in make_reader(src, validate_crcs=True).iter_messages(
            log_time_order=True
        ):
            checkpoint()
            topic = channel.topic
            if msg.sequence != last_seq:
                line = json.loads(next(traces))
                target = line["row"]["target_time_ns"]
                if msg.sequence != line["source_frame"]:
                    raise ValueError("X1_REPLAY_FRAME_MAP_MISMATCH")
                last_seq = msg.sequence
                samples = {
                    role: (
                        nearest_sample(sorted_histories[role], source_stamps_idx[role], target)
                        if source_aligned
                        else latest(axes["histories"][role], target)
                    )
                    for role in (STATE, ACTION)
                }
                timing = line["row"].get("camera_timing", {})
                cam_stamps = [timing[c]["source_timestamp_ns"] for c in camera_ids]
                cam_stamps = [value if value is not None else -1 for value in cam_stamps]
                source_stamps = dict(zip(camera_names, cam_stamps, strict=True))
                source_stamps.update({role: samples[role].source for role in (STATE, ACTION)})
                epoch_fields = {
                    "observation.timestamp_ns": [target],
                    "observation.source_timestamp_ns": [source_stamps[key] for key in source_names],
                }
                if camera_ids:
                    reasons = line["row"]["invalid_reasons"]
                    epoch_fields["observation.camera_time_ns"] = cam_stamps
                    epoch_fields["observation.camera_valid"] = [
                        not any(reason.startswith(timing[c]["topic"] + ":") for reason in reasons)
                        for c in camera_ids
                    ]
                for name, value in epoch_fields.items():
                    emit(native_topic(name), value, msg.log_time, msg.sequence)
            if topic not in TOPICS[:2]:
                emit(topic, json.loads(msg.data), msg.log_time, msg.sequence)
                continue
            role = STATE if topic == TOPICS[0] else ACTION
            sample = samples[role]
            value = json.loads(msg.data)
            value.update(
                values=list(sample.values),
                validity=list(sample.valid),
                source_timestamp_ns=sample.body_source,
                arrival_time_ns=sample.body_arrival,
                available_time_ns=sample.arrival,
                source_topic=axes["source_topics"][role],
            )
            emit(topic, value, msg.log_time, msg.sequence)
            if cfg.semantic_output:
                emit(native_topic(role), value, msg.log_time, msg.sequence)
            valid, times = fields[role]
            emit(native_topic(valid), list(sample.valid), msg.log_time, msg.sequence)
            emit(native_topic(times), list(sample.times), msg.log_time, msg.sequence)
        if next(traces, None) is not None:
            raise ValueError("X1_REPLAY_FRAME_MAP_MISMATCH")
        writer.finish()
    source.with_suffix(".new").replace(source)
    if cfg.semantic_output:
        for c in recording["cameras"]:
            c["topic"] = native_topic("observation.images." + c["camera_id"])
    recording["sensors"] = [
        dict(
            topic=t,
            clock_domain="recording_grid",
            timestamp_mode="RECORDING_OFFSET_NS",
            required=True,
        )
        for t in sorted(channels)
    ]


def prepare_recording(
    raw, root, cfg, meta, inventory, checkpoint, *, training_alignment, **options
):
    from hc_data_platform.hc_lerobot.recording_time import (
        LEROBOT_RECORD_REPLAY,
        LEROBOT_RECORD_REPLAY_V3,
        REPLAY_VERSIONS,
    )

    from .mcap_native import _prepare

    timeline = (
        TIMELINE_V3 if training_alignment == LEROBOT_RECORD_REPLAY_V3
        else TIMELINE_V2 if training_alignment == LEROBOT_RECORD_REPLAY
        else TIMELINE
    )
    if training_alignment not in REPLAY_VERSIONS:
        raise ValueError(f"Unsupported X1 recording clock: {training_alignment}")
    raw, root = Path(raw), Path(root)
    with TemporaryDirectory(dir=root.parent, prefix=".x1-replay-") as temp:
        view = Path(temp) / "projected.mcap"
        axes, media_cfg, counts = project(raw, view, cfg, meta, inventory, checkpoint)
        recording, evidence = _prepare(
            view, root, media_cfg, checkpoint, training_alignment=training_alignment, **options
        )
        annotate_axes(
            root, axes, recording, evidence, cfg, checkpoint,
            source_aligned=training_alignment == LEROBOT_RECORD_REPLAY_V3,
        )
        selected = root / "source/selected.mcap"
        from hc_data_platform.hc_lerobot.recording_time import replay_grid

        first, end = (
            evidence["required_observations_ready_ns"],
            evidence["last_relevant_arrival_ns"],
        )
        counts = select_ticks(
            view,
            selected,
            axes,
            media_cfg,
            replay_grid([first], end, cfg.fps, training_alignment=training_alignment),
            cfg,
            checkpoint,
            timeline=timeline,
        )
        selected_cfg = cfg.model_copy(
            update={
                "state_topic": media_cfg.state_topic,
                "action_topic": media_cfg.action_topic,
                "cameras": media_cfg.cameras,
            }
        )
        evidence.update(
            config=selected_cfg.model_dump(mode="json"),
            inventory=inventory,
            training_timeline=timeline,
            source_frequency_hz=cfg.fps,
            hc_reference=dict(
                nullable_logical_grips=axes["grips"],
                binary_hand_groups=axes["groups"],
                source_topics=axes["source_topics"],
                robot_api_info=axes["info"],
                binary_hand_sources={
                    k: dict.fromkeys(axes["grips"], axes["grip_topic"]) for k in (STATE, ACTION)
                },
                joint_names=axes["names"],
                action_joint_names=axes["names"],
            ),
            selected_mcap=dict(
                format="hc-selected-mcap/1",
                path="source/selected.mcap",
                reference_fps=cfg.fps,
                input_config=cfg.model_dump(mode="json"),
                format_metadata_output=json.dumps(cfg.semantic_output),
                source_sha256=file_hash(raw),
                source_size_bytes=raw.stat().st_size,
                sha256=file_hash(selected),
                size_bytes=selected.stat().st_size,
                source_topics={t: t for t in counts},
                message_counts=dict(counts),
                source_retained=True,
                contents="X1 recording ticks with logical joint axes and original camera payloads",
            ),
        )
        for name, body in (
            ("mcap-provenance.json", evidence),
            ("recording-config.json", recording),
        ):
            (root / name).write_bytes(canonical(body))
        return recording, evidence


def rebuild(raw, target, provenance, checkpoint):
    from hc_data_platform.hc_lerobot.inputs import read_recording_metadata

    cfg = McapProcessingConfig.model_validate(provenance["selected_mcap"]["input_config"])
    from hc_data_platform.hc_lerobot.recording_time import replay_grid

    with TemporaryDirectory(dir=target.parent, prefix=".x1-rebuild-") as temp:
        view = Path(temp) / "projection.mcap"
        axes, media_cfg, _ = project(
            raw, view, cfg, read_recording_metadata(raw), provenance["inventory"], checkpoint
        )
        ticks = replay_grid(
            [provenance["required_observations_ready_ns"]],
            provenance["last_relevant_arrival_ns"],
            cfg.fps,
            training_alignment=provenance["training_alignment"],
        )
        select_ticks(
            view,
            target,
            axes,
            media_cfg,
            ticks,
            cfg,
            checkpoint,
            timeline=provenance["training_timeline"],
        )
