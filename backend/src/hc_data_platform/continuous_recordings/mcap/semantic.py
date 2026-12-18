"""Project explicit ROS signal mappings into a shared capture output contract.

The original MCAP stays untouched. Numeric precision, source timestamps and
availability are carried into the derived recording alongside the camera data.
"""

from __future__ import annotations

import bisect
import json
import math
from pathlib import Path

import numpy as np
from mcap.reader import make_reader
from mcap.writer import Writer

from hc_data_platform.alignment.timing import JOINT_MATCH_NS
from hc_data_platform.episode_store.mcap_images import get_field
from hc_data_platform.episode_store.models import canonical
from hc_data_platform.hc_lerobot.recording_time import (
    CAMERA_CACHE_LIMIT_NS,
    CAMERA_MAX_AGE_NS,
    JOINT_MAX_AGE_NS,
    LEROBOT_RECORD_REPLAY_V3,
    PHYSICAL_REPLAY_VERSIONS,
    REPLAY_VERSIONS,
)
from hc_data_platform.hc_lerobot.recording_time import (
    nearest_index as source_nearest_index,
)
from hc_data_platform.verification.ports import McapRos2DecoderProbe

GENERATED = {
    "observation.source_time",
    "observation.source_age",
    "observation.source_available",
    "observation.source_valid",
    "observation.recording_time",
}


def _number(value, path, *, dtype=None):
    parts = path.split(".")
    if len(parts) == 2 and parts[0] in {"position", "velocity", "effort"} and not parts[1].isdigit():
        from ..joint_normalization import HAND_GRIPPER_FIELDS, resolve_hand_gripper_field
        from ..mcap_selection import joint_values

        names = list(get_field(value, "name", []))
        axis = parts[1]
        if parts[0] == "position" and axis in HAND_GRIPPER_FIELDS:
            axis = resolve_hand_gripper_field(names, preferred=axis) or axis
        joint_values(value, [axis], [axis], topic="numeric:" + path, stamp="selected")
        values = list(get_field(value, parts[0], []))
        if not values:
            raise ValueError(f"MCAP_NUMERIC_INVALID: {path} array absent")
        value = values[names.index(axis)]
        path = ""
    for part in path.split(".") if path else ():
        if isinstance(value, (list, tuple, np.ndarray)) and part.isdigit():
            if int(part) >= len(value):
                raise ValueError(f"MCAP_NUMERIC_INVALID: {path}")
            value = value[int(part)]
        else:
            value = get_field(value, part)
    if dtype == "bool":
        if type(value) is not bool:
            raise ValueError(f"MCAP_BOOLEAN_INVALID: {path}")
        return value
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"MCAP_NUMERIC_INVALID: {path}")
    return value


def _cast(values, feature):
    dtype = feature.dtype
    if dtype not in {"bool", "float32", "float64", "int32", "int64", "uint32", "uint64"}:
        raise ValueError(f"MCAP_NUMERIC_DTYPE_UNSUPPORTED: {dtype}")
    if len(feature.shape) != 1 or len(values) != feature.shape[0]:
        raise ValueError("MCAP_NUMERIC_LAYOUT_MISMATCH")
    if dtype == "bool":
        if any(v is not None and type(v) is not bool for v in values):
            raise ValueError("MCAP_BOOLEAN_INVALID")
        return values
    if any(v is None for v in values):
        return values
    if dtype.startswith(("int", "uint")):
        bounds = np.iinfo(dtype)
        if any(int(v) != v or not bounds.min <= v <= bounds.max for v in values):
            raise ValueError("MCAP_NUMERIC_RANGE_INVALID")
    with np.errstate(over="raise", invalid="raise"):
        result = np.asarray(values, dtype=dtype)
    if not np.isfinite(result).all():
        raise ValueError("MCAP_NUMERIC_RANGE_INVALID")
    return result.tolist()


def _definition(feature):
    return {
        key: feature.model_dump(mode="json")[key] for key in ("dtype", "shape", "names", "units")
    }


def prepare_semantic(path, destination, cfg, progress=lambda: None, *, cli=None, training_alignment=None, source_inventory=None, source_sha256=None, preview_frames=None, rgb_keyframe_interval=None, depth_encoder_pools=None):
    from hc_data_platform.capture_schemes.models import OutputContract
    from hc_data_platform.capture_schemes.schema import native_topic

    from ..mcap_contracts import HAND_COMMAND_FEATURES, JointEditRules
    from ..mcap_native import _prepare, decoded, prepare, replay_source_stamp
    from ..mcap_selection import empty_hand_position, ros_type, select_mcap

    path, destination = Path(path), Path(destination)
    output = OutputContract.model_validate(cfg.semantic_output)
    # FRAME_TIMESTAMP means the preserved state timeline for this ROS adapter.
    if output.time_source == "FRAME_TIMESTAMP" and cfg.time_source != "STATE_LOG_TIME":
        raise ValueError("MCAP_FRAME_CLOCK_REQUIRES_STATE")
    replay = training_alignment in REPLAY_VERSIONS
    physical = training_alignment in PHYSICAL_REPLAY_VERSIONS
    source_aligned = training_alignment == LEROBOT_RECORD_REPLAY_V3
    original_path = path
    versioned = output.algorithm in {"capture-structure/v2", "capture-structure/v3"}
    rules = cfg.postprocessing_rules
    edits = rules.active if isinstance(rules, JointEditRules) else {}
    has_active_rules = bool(edits) or (rules is not None and not isinstance(rules, JointEditRules))
    apply_postprocessing = source_aligned and has_active_rules
    use_physical_raw = physical and not apply_postprocessing
    held_hands = HAND_COMMAND_FEATURES.intersection(cfg.numeric_sources) if "forward_fill_hands" in edits else set()
    selection = None
    if versioned or (isinstance(rules, JointEditRules) and rules.has_joint_edits) or (rules is not None and not isinstance(rules, JointEditRules)):
        selected = destination.parent / (destination.name + "-selected.mcap")
        selection = select_mcap(path, selected, cfg, progress, source_inventory=source_inventory, source_sha256=source_sha256,
                                preserve_depth_profiles=replay, record_replay=replay)
        path = selected
    from ..replay.physical_joints import (
        RecordedJointFields,
        physical_message_identity,
        physical_topics,
    )

    sensors_cfg = physical_topics(cfg, selection["source_topics"] if selection else {}) if use_physical_raw else cfg
    raw_joints = RecordedJointFields(sensors_cfg) if use_physical_raw else None
    if use_physical_raw:
        held_hands = set()
    base = sensors_cfg.model_copy(update={
        "semantic_output": None, "postprocessing_rules": None, "numeric_sources": {}, "alignment_policy": "PRESERVE",
        **({role + "_required_axes": cfg.required_axes(role) for role in ("state", "action")} if versioned else {}),
    })
    fill_gaps = "fill_action_from_next_frame" in edits and (not replay or source_aligned)
    dependencies = {}
    if replay and not physical and selection and selection.get("normalization"):
        # A frozen calibration can consume measured axes from a later ROS message.
        # It becomes observable only once every referenced physical input has arrived.
        audit = json.loads(path.with_suffix(".audit.json").read_bytes())
        for item in audit["messages"]:
            original = item.get("action") or item.get("message")
            if original is None:
                continue
            stamp = original["log_time_ns"]
            ready = max([stamp, *(axis["state"]["log_time_ns"] for axis in item["axes"].values() if "state" in axis)])
            if ready > stamp:
                dependencies[item["topic"], stamp, original["sequence"]] = ready
    required_topics = [mapping.topic for key, mapping in sensors_cfg.numeric_sources.items() if output.features[key].required]
    last_raw = None
    if replay and source_inventory and selection:
        relevant = selection["source_topics"]
        if use_physical_raw:
            relevant = {sensors_cfg.state_topic, sensors_cfg.action_topic,
                        *(c.topic for c in sensors_cfg.cameras),
                        *(m.topic for m in sensors_cfg.numeric_sources.values())}
        last_raw = max((source_inventory[topic]["last_log_time_ns"] for topic in relevant
                        if source_inventory.get(topic, {}).get("message_count")), default=None)
    entry, options = (prepare, {}) if not replay else (_prepare, dict(replay_end=last_raw, cli=cli,
        replay_dependencies=dependencies, replay_required=required_topics,
        replay_extra=[mapping.topic for mapping in sensors_cfg.numeric_sources.values()]))
    recording, evidence = entry(original_path if use_physical_raw else path, destination, base, progress, **options, preserve_source=True, training_alignment=training_alignment,
                                  fill_action_gaps=fill_gaps, interpolate_short_gaps="interpolate_short_gaps" in edits,
                                  preview_frames=preview_frames,
                                  rgb_keyframe_interval=rgb_keyframe_interval,
                                  depth_encoder_pools=depth_encoder_pools)
    if selection:
        target = destination / selection["path"]
        if selection.get("normalization"):
            path.with_suffix(".audit.json").replace(destination / "source/normalization.json")
        path.replace(target)
        path = target
        normalization = selection.get("normalization") or {}
        if evidence.get("action_gap_fill", {}).get("filled_frames"):
            evidence["action_origin"] = "sent_with_training_state_labels"
        elif normalization.get("initial_action_messages"):
            evidence["action_origin"] = "sent_with_initial_state_fill"
        elif normalization.get("generated_action_messages"):
            evidence["action_origin"] = "generated_from_state"
        elif normalization.get("replaced_action_messages"):
            evidence["action_origin"] = "sent_with_state_replacement"
        elif normalization.get("postprocessing_rules") and normalization.get("fallback_messages"):
            evidence["action_origin"] = "sent_with_state_fallback"
        if use_physical_raw:
            selection["joint_value_semantics"] = evidence["action_origin"]
            evidence["action_origin"] = "as_recorded"
        evidence["selected_mcap"] = selection
        from hc_data_platform.capture_schemes.schema import format_version
        evidence["format_version"] = format_version(cfg.semantic_output)
    if use_physical_raw:
        # Re-open the upload for per-topic auxiliary sampling; the selected MCAP is the frozen business view.
        path = original_path
        evidence["training_joint_values"] = "recorded_positions_by_name/v1"
    features = output.features
    masks = {f.validity_feature: name for name, f in features.items() if f.validity_feature and f.role in {"state", "action"}}
    cameras = {"observation.images." + camera.camera_id: camera for camera in sensors_cfg.cameras}
    supported = {"observation.state", "action", *cameras, *cfg.numeric_sources, *GENERATED, *masks}
    if set(features) - supported:
        raise ValueError(
            "MCAP_SOURCE_MAPPING_REQUIRED: " + ", ".join(sorted(set(features) - supported))
        )
    if set(cfg.numeric_sources) - set(features):
        raise ValueError("MCAP_SOURCE_MAPPING_INVALID: undeclared numeric output")
    logical_topics = {
        "observation.state": sensors_cfg.state_topic,
        "action": sensors_cfg.action_topic,
        **{key: camera.topic for key, camera in cameras.items()},
        **{key: mapping.topic for key, mapping in sensors_cfg.numeric_sources.items()},
    }
    source_times = {name: [] for name in logical_topics}
    acquisition_times = {name: [] for name in logical_topics}
    values = {name: [] for name in cfg.numeric_sources}
    identities = {name: [] for name in logical_topics if name not in cameras} if physical else {}
    by_topic = {}
    for name, topic in logical_topics.items():
        by_topic.setdefault(topic, []).append(name)
    decoder = McapRos2DecoderProbe()
    origin = None
    reference_frames = {}
    with path.open("rb") as stream:
        messages = make_reader(stream, validate_crcs=True).iter_messages(log_time_order=not use_physical_raw)
        for message_index, (schema, channel, message) in enumerate(messages):
            progress()
            origin = message.log_time if origin is None else min(origin, message.log_time)
            names = by_topic.get(channel.topic, ())
            stamp = message.log_time
            value = None
            measured = stamp
            if names and replay:
                value = decoded(schema, channel, message, decoder)
                measured, clock = replay_source_stamp(value, message, camera=any(name in cameras for name in names))
                if source_aligned:
                    stamp = measured if measured is not None else message.log_time
                else:
                    stamp = dependencies.get((channel.topic, message.log_time, message.sequence), message.log_time)
            elif names and cfg.normalization:
                from ..joint_normalization import capture_time

                value = decoded(schema, channel, message, decoder)
                stamp = capture_time(value, message)
            for name in names:
                source_times[name].append(stamp)
                acquisition_times[name].append(measured if replay else stamp)
                if raw_joints is not None:
                    raw_joints.observe(name, value)
                if name in identities:
                    ids = identities[name]
                    ids.append(physical_message_identity(
                        channel.topic, message, value, message_index=message_index,
                        topic_index=len(ids), source_ns=measured, clock=clock,
                    ))
                mapping = sensors_cfg.numeric_sources.get(name)
                if mapping is None:
                    continue
                if schema is None or ros_type(schema.name) != ros_type(mapping.message_type):
                    raise ValueError(f"MCAP_NUMERIC_TYPE_MISMATCH: {name}")
                if value is None:
                    value = decoded(schema, channel, message, decoder)
                header = get_field(value, "header", None)
                frame = get_field(header, "frame_id", "") if header is not None else ""
                if reference_frames.setdefault(name, frame) != frame:
                    raise ValueError(f"MCAP_REFERENCE_FRAME_CHANGED: {name}")
                numbers = [
                    None if name in held_hands and empty_hand_position(value, field)
                    else _number(value, field, dtype=features[name].dtype)
                    for field in mapping.fields
                ]
                values[name].append(_cast(numbers, features[name]))
    for name, times in source_times.items():
        # Stable sorting resolves equal arrivals in the original MCAP message order.
        order = sorted(range(len(times)), key=times.__getitem__)
        acquisition_times[name] = [acquisition_times[name][i] for i in order]
        if name in values:
            values[name] = [values[name][i] for i in order]
        if name in identities:
            identities[name] = [identities[name][i] for i in order]
        if raw_joints is not None and name in raw_joints.samples:
            raw_joints.samples[name] = [raw_joints.samples[name][i] for i in order]
        times.sort()
    if replay:
        origin = evidence["source_origin_ns"]
    if origin is None:
        raise ValueError("MCAP_EMPTY_REQUIRED_TOPIC")
    for name, samples in values.items():
        if not samples and features[name].required:
            raise ValueError(f"MCAP_REQUIRED_SIGNAL_MISSING: {name}")

    actual = dict(evidence["output_features"])
    if raw_joints is not None:
        actual.update(raw_joints.definitions())
    actual.update({name: _definition(features[name]) for name in masks})
    for name in ("observation.state", "action"):
        feature = features.get(name)
        if feature is None:
            continue
        observed = actual[name]
        if (
            list(feature.shape) != observed["shape"]
            or list(feature.names) != observed["names"]
            or list(feature.units) != observed["units"]
        ):
            raise ValueError(f"MCAP_JOINT_LAYOUT_MISMATCH: {name}")
        actual[name] = _definition(feature)
    for name, samples in values.items():
        if samples:
            actual[name] = _definition(features[name])
    for name in set(features) & GENERATED:
        feature = features[name]
        if name == "observation.recording_time":
            if feature.shape != (1,) or feature.names != ("seconds_since_first_log_time",):
                raise ValueError("MCAP_RECORDING_TIME_LAYOUT_INVALID")
        elif (
            not isinstance(feature.names, tuple)
            or len(feature.names) != feature.shape[0]
            or set(feature.names) - set(logical_topics)
        ):
            raise ValueError(f"MCAP_SOURCE_TIME_LAYOUT_INVALID: {name}")
        actual[name] = _definition(feature)
    for name in cameras:
        if name not in actual:
            continue
        item = actual[name]
        height, width, channels = item["shape"]
        item["info"].update(
            {
                "has_audio": False,
                "video.width": width,
                "video.height": height,
                "video.channels": channels,
                "video.is_depth_map": cameras[name].kind == "depth",
            }
        )

    original = destination / "sensors/robot.mcap"
    replacement = destination / "sensors/semantic.mcap"
    present = {name for name, samples in values.items() if samples} | (set(features) & GENERATED)
    # History belongs to one recording and one side; carried values never become observations.
    last_hand = {}
    interpolated_axes = {}
    aligned_action = None
    fill_counts = {name: 0 for name in held_hands}
    no_history = {name: 0 for name in held_hands}
    regenerated = {native_topic(name) for name in present & GENERATED}
    with (original.open("rb") as source, replacement.open("wb") as target,
          (destination / "source/frames.jsonl").open("rb") as traces):
        writer = Writer(target, enable_crcs=True, enable_data_crcs=True)
        writer.start(profile=evidence["format"])
        schema_id = writer.register_schema("hc-recording-value/1", "jsonschema", b"{}")
        channels = {}

        def emit(topic, value, message):
            channel_id = channels.setdefault(topic, 0)
            if not channel_id:
                channel_id = channels[topic] = writer.register_channel(topic, "json", schema_id)
            writer.add_message(
                channel_id,
                message.log_time,
                canonical(value),
                message.publish_time,
                message.sequence,
            )

        for _, channel, message in make_reader(source, validate_crcs=True).iter_messages():
            progress()
            if channel.topic in regenerated:
                # The frozen capture contract specifies the axes of its validity features.
                continue
            value = json.loads(message.data)
            logical = {"/observation/state": "observation.state", "/action": "action"}.get(
                channel.topic
            )
            if logical in features:
                value["values"] = _cast(value["values"], features[logical])
            if logical and value.get("source_origins") and "interpolate_short_gaps" in edits:
                interpolated_axes[logical] = value["source_origins"]
            if fill_gaps and channel.topic == "/action":
                aligned_action = (message.sequence, value)
            emit(channel.topic, value, message)
            if logical in features:
                emit(native_topic(logical), value, message)
                mask = features[logical].validity_feature
                if mask:
                    emit(native_topic(mask), value["validity"], message)
            if channel.topic != "source.timestamp_ns":
                continue
            stamp = value
            camera_timing = {}
            if physical:
                trace = json.loads(next(traces))["row"]
                if trace["target_time_ns"] != stamp:
                    raise ValueError("MCAP_PHYSICAL_REPLAY_TICK_MISMATCH")
                camera_timing = trace.get("camera_timing", {})
            if fill_gaps:
                if aligned_action is None or aligned_action[0] != message.sequence:
                    raise ValueError("MCAP_ACTION_EVIDENCE_MISSING")
                action_row = aligned_action[1]
            read = cli.rows[message.sequence] if cli else None
            if source_aligned:
                selected = {
                    name: pos if (pos := source_nearest_index(times, stamp, None if name in cameras else JOINT_MAX_AGE_NS)) is not None else -1
                    for name, times in source_times.items()
                }
            else:
                selected = {
                    name: bisect.bisect_right(times, read.cutoff(logical_topics[name]) if read else stamp) - 1
                    for name, times in source_times.items()
                }
            if cfg.normalization and not replay:
                from ..joint_normalization import nearest_index

                selected = {
                    name: nearest_index(times, stamp, JOINT_MATCH_NS if name in {"observation.state", "action"} else 150_000_000)
                    for name, times in source_times.items()
                }
                selected = {name: -1 if pos is None else pos for name, pos in selected.items()}
            if raw_joints is not None:
                for field, axes in raw_joints.at(selected):
                    emit(native_topic(field), axes, message)
            carried = {}
            for name in present:
                feature = features[name]
                if name in values:
                    pos = selected[name]
                    fresh = pos >= 0 and (replay or abs(stamp - source_times[name][pos]) <= (150_000_000 if cfg.normalization else round(cfg.maximum_time_error_ms * 1e6)))
                    row = values[name][pos] if fresh else [None] * feature.shape[0]
                    if name in held_hands:
                        if row[0] is not None:
                            last_hand[name] = (row, message.sequence, source_times[name][pos])
                        elif name in last_hand and last_hand[name][2] <= stamp:
                            row, frame, observed_ns = last_hand[name]
                            carried[name] = {"source_frame": frame, "source_timestamp_ns": observed_ns}
                            fill_counts[name] += 1
                        else:
                            no_history[name] += 1
                elif name == "observation.recording_time":
                    row = [(stamp - origin) / 1e9]
                else:
                    row = []
                    for key in feature.names:
                        pos = selected[key]
                        source_stamp = acquisition_times[key][pos] if pos >= 0 else None
                        chosen_camera = camera_timing.get(cameras[key].camera_id) if key in cameras else None
                        if chosen_camera is not None:
                            source_stamp = chosen_camera["source_timestamp_ns"]
                            pos = 0 if chosen_camera["arrival_time_ns"] is not None else -1
                        if fill_gaps and key == "action":
                            source_stamp = action_row["source_timestamp_ns"]
                            pos = 0 if source_stamp is not None else -1
                        age = (stamp - source_stamp) / 1e9 if source_stamp is not None else -1.0
                        if name == "observation.source_time":
                            sample = (source_stamp - origin) / 1e9 if source_stamp is not None else -1.0
                        elif name == "observation.source_age":
                            sample = age
                        elif name == "observation.source_available":
                            sample = pos >= 0
                        elif chosen_camera is not None:
                            age_ns = chosen_camera["age_ns"]
                            cache_age = chosen_camera["cache_age_ns"]
                            cache_ok = (chosen_camera["arrival_time_ns"] is not None) if source_aligned else (
                                cache_age is not None and 0 <= cache_age <= chosen_camera["cache_limit_ns"]
                            )
                            sample = (age_ns is not None and abs(age_ns) <= chosen_camera["limit_ns"]
                                      and cache_ok
                                      and chosen_camera.get("source_clock") != "ros_header_clock_mismatch")
                        elif key in cameras and replay:
                            sample = (source_stamp is not None and abs(stamp - source_stamp) <= CAMERA_MAX_AGE_NS
                                      and (source_aligned or 0 <= stamp - source_times[key][pos] <= CAMERA_CACHE_LIMIT_NS))
                        elif key in cameras:
                            # Existing receipts retain their original source-validity flags on replay.
                            sample = pos >= 0 and age <= 0.25
                        else:
                            sample = bool(interpolated_axes.get(key)) or (
                                pos >= 0 and (abs(age) <= 0.2 if source_aligned else age <= 0.2)
                            )
                        row.append(sample)
                emit(native_topic(name), _cast(row, feature), message)
            provenance = {"format": "MCAP", "source_timestamp_ns": stamp}
            if physical:
                provenance["physical_numeric_sources"] = {
                    name: items[selected[name]] if selected[name] >= 0 else None
                    for name, items in identities.items()
                }
            if fill_gaps:
                provenance["recording_origin_ns"] = origin
            if interpolated_axes:
                provenance["short_gap_interpolation"] = dict(interpolated_axes)
                interpolated_axes.clear()
            if fill_gaps and "state_reference_timestamp_ns" in action_row:
                provenance["action_fill"] = {k: action_row[k] for k in (
                    "action_origin", "source_frame", "source_timestamp_ns", "source_topic",
                    "state_reference_timestamp_ns", "nearest_source_timestamp_ns")}
            if carried:
                provenance["hand_command_forward_fill"] = carried
            emit("/metadata/source", provenance, message)
        writer.finish()
    replacement.replace(original)
    canonical_sensors = {
        native_topic(name): features[name].required
        for name in present | set(masks) | ({"observation.state", "action"} & set(features))
    }
    if raw_joints is not None:
        canonical_sensors.update({native_topic(name): False for name in raw_joints.definitions()})
    canonical_sensors["/metadata/source"] = True
    recording["sensors"] = [sensor for sensor in recording["sensors"] if sensor["topic"] not in canonical_sensors]
    recording["sensors"].extend(
        {
            "topic": name,
            "clock_domain": "recording_grid",
            "timestamp_mode": "RECORDING_OFFSET_NS",
            "required": required,
        }
        for name, required in sorted(canonical_sensors.items())
    )
    for camera in recording["cameras"]:
        camera["topic"] = native_topic(camera["topic"])
    if held_hands:
        evidence["hand_command_forward_fill"] = {
            "filled_frames": fill_counts, "unfilled_frames": no_history,
        }
    evidence.update(
        config={
            **cfg.model_dump(mode="json"),
            "fps": evidence["config"]["fps"],
            "alignment_policy": "FIXED_GRID" if replay else "PRESERVE",
        },
        output_features=actual,
        semantic_projection="explicit-ros-features/v2" if versioned else "explicit-ros-features/v1",
        source_reference_frames=reference_frames,
    )
    for name, document in (
        ("recording-config.json", recording),
        ("mcap-provenance.json", evidence),
    ):
        (destination / name).write_bytes(canonical(document))
    return recording, evidence
