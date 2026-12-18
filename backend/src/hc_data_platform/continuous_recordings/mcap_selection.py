"""Lossless selection into the versioned upload format; originals are never modified."""

import hashlib
import json
import math
from bisect import bisect_left
from collections import Counter
from pathlib import Path

from mcap.reader import make_reader
from mcap.writer import Writer

from hc_data_platform.alignment.timing import JOINT_MATCH_NS
from hc_data_platform.episode_store.mcap_images import get_field
from hc_data_platform.episode_store.models import canonical
from hc_data_platform.verification.ports import McapRos2DecoderProbe

ALIASES = {
    "/observation/joint_states": ("io_teleop/joint_states", "/io_teleop/joint_states"),
    "/action/joint_states": ("io_teleop/joint_cmd", "/io_teleop/joint_cmd"),
    "/action/right_hand/joint_states": ("/io_teleop/joint_cmd_finger_right",),
    "/action/left_hand/joint_states": ("/io_teleop/joint_cmd_finger_left",),
    **{
        "/observation/cameras/head/" + target: ("/io_teleop/camera_head/" + source,)
        for target, source in (
            ("color/compressed", "color"), ("depth/compressed", "depth"),
            ("camera_info", "camera_info"), ("extrinsics", "extrinsics"),
        )
    },
}


def ros_type(name):
    parts = name.split("/")
    return "/".join((parts[0], "msg", parts[1])) if len(parts) == 2 else name


def selected_topics(cfg):
    return {t for t in (cfg.state_topic, cfg.action_topic, cfg.primary_camera) if t} | {
        c.topic for c in cfg.cameras
    } | {m.topic for m in cfg.numeric_sources.values()} | set(cfg.metadata_sources.values())


def empty_hand_position(value, field):
    """An absent scalar hand position is recoverable; malformed joint layouts are not."""
    from .joint_normalization import HAND_GRIPPER_FIELDS, resolve_hand_gripper_field

    kind, sep, axis = field.partition(".")
    if kind != "position" or not sep or not axis or axis.isdigit():
        return False
    names = list(get_field(value, "name", []))
    positions = list(get_field(value, "position", []))
    if len(set(names)) != len(names) or any(
        len(get_field(value, key, [])) not in (0, len(names))
        for key in ("position", "velocity", "effort")
    ):
        return False
    if axis in HAND_GRIPPER_FIELDS:
        resolved = resolve_hand_gripper_field(names, preferred=axis)
        if not positions:
            return not names or resolved is not None
        if resolved is None:
            return False
        sample = positions[names.index(resolved)]
        return sample is None or isinstance(sample, float) and math.isnan(sample)
    if not positions:
        return not names or axis in names
    if axis not in names:
        return False
    sample = positions[names.index(axis)]
    return sample is None or isinstance(sample, float) and math.isnan(sample)


def joint_values(value, selected, required, *, topic, stamp, nan_as_missing=(), allow_empty=False):
    names = list(get_field(value, "name", []))
    positions = list(get_field(value, "position", []))
    empty = allow_empty and not positions
    if (not names and not empty) or (not empty and len(names) != len(positions)) or len(set(names)) != len(names):
        raise ValueError(f"MCAP_JOINT_LAYOUT_MISMATCH: {topic} duplicate names or name/position length at {stamp}")
    indices = {name: i for i, name in enumerate(names)}
    absent = set(required) if empty else set(required) - indices.keys()
    if absent:
        raise ValueError(f"MCAP_JOINT_LAYOUT_MISMATCH: {topic} missing={sorted(absent)} at {stamp}")
    ignored = {
        n for n in nan_as_missing if positions and n in indices and math.isnan(float(positions[indices[n]]))
    }
    for field in ("position", "velocity", "effort"):
        values = list(get_field(value, field, []))
        if values and len(values) != len(names):
            raise ValueError(f"MCAP_JOINT_LAYOUT_MISMATCH: {topic} name/{field} length at {stamp}")
        if values and any(
            isinstance(values[indices[n]], bool) or not math.isfinite(float(values[indices[n]]))
            for n in selected if n in indices and not (field == "position" and n in ignored)
        ):
            raise ValueError(f"MCAP_NONFINITE_JOINT: {topic}.{field} at {stamp}")
    return {n: float(positions[indices[n]]) for n in selected if positions and n in indices and n not in ignored}


def select_mcap(path, target, cfg, progress=lambda: None, *, metadata_output=None, source_inventory=None, source_sha256=None, legacy_tail=False, preserve_depth_profiles=False, record_replay=False):
    """Validate the full container, decode only selected fields, preserve all three clocks."""
    from .joint_normalization import (
        HAND_BIN_FIELD,
        HAND_FINGER_JOINTS,
        HAND_GRIPPER_FIELDS,
        HANDS,
        JOINTS,
        X1_AUX_TOPICS,
        X1_CAMERAS,
        capture_time,
        get_field,
        normalize,
        reference,
        resolve_hand_gripper_field,
    )
    from .mcap_contracts import HAND_COMMAND_FEATURES
    if metadata_output is None:
        metadata_output = json.dumps(cfg.semantic_output)
    elif (not isinstance(metadata_output, str) or len(metadata_output) > 1024**2
          or json.loads(metadata_output) != cfg.semantic_output):
        raise ValueError("MCAP_REBUILD_METADATA_MISMATCH")
    from .mcap_native import decoded, inspect
    inventory = (source_inventory if source_inventory is not None
                 else inspect(path, progress, selected_topics=set()))
    sources = {}
    for topic in selected_topics(cfg):
        aliases = cfg.topic_aliases.get(topic, ALIASES.get(topic, ()))
        found = [t for t in (topic, *aliases) if inventory.get(t, {}).get("message_count", 0)]
        if len(set(found)) > 1:
            raise ValueError(f"MCAP_AMBIGUOUS_SOURCE: {topic}: {found}")
        if found:
            if found[0] in sources:
                raise ValueError(f"MCAP_AMBIGUOUS_SOURCE: {found[0]}")
            sources[found[0]] = topic
    algo = (cfg.semantic_output or {}).get("algorithm")
    if cfg.normalization or algo in {"capture-structure/v2", "capture-structure/v3"}:
        extra_x1 = (*X1_AUX_TOPICS, *(t for cam in ("left_wrist", "right_wrist") for t in X1_CAMERAS[cam].values()))
        for topic in extra_x1:
            if topic not in sources and topic not in sources.values() and inventory.get(topic, {}).get("message_count", 0):
                sources[topic] = topic
    counts, layouts = Counter(), {}
    decoder = McapRos2DecoderProbe()
    encoders, schemas, channels = {}, {}, {}
    states, state_times, audit, dropped = [], [], [], []
    edits = cfg.postprocessing_rules if cfg.postprocessing_rules and cfg.postprocessing_rules.version == 2 else None
    hold_hands = edits is not None and "forward_fill_hands" in edits.active
    if edits and not edits.has_joint_edits and not cfg.normalization:
        edits = None
    fill_initial = bool(edits and "fill_initial_action" in edits.active)
    first_action_time = None
    first_action_log = None
    generated = 0
    action_messages_seen = 0
    first_unmatched_tail_error = None
    last_action_stamp = None
    ordered_for_tail = True
    synthesize_action = False
    if cfg.normalization or edits:
        required_topics = selected_topics(cfg) if cfg.normalization else {cfg.state_topic, cfg.action_topic}
        absent = required_topics - set(sources.values())
        cam_required = {c.camera_id: c.required for c in cfg.cameras}
        optional = {c.topic for c in cfg.cameras if not c.required}
        optional.update(
            topic for key, topic in cfg.metadata_sources.items()
            if key.startswith(("left_wrist.", "right_wrist.")) and not cam_required.get(key.split(".", 1)[0], False)
        )
        optional.update(X1_AUX_TOPICS)
        if record_replay or cfg.semantic_output:
            optional.update(m.topic for key, m in cfg.numeric_sources.items()
                            if not (cfg.semantic_output or {}).get("features", {}).get(key, {}).get("required", True))
        absent -= optional - {cfg.primary_camera, cfg.state_topic, cfg.action_topic}
        if (
            cfg.action_topic in absent
            and cfg.postprocessing_rules
            and cfg.postprocessing_rules.missing_action_topic == "copy_state"
            and all(signal.topic != cfg.action_topic for signal in cfg.numeric_sources.values())
        ):
            absent.remove(cfg.action_topic)
            synthesize_action = True
        if edits and "fill_action_from_next_frame" in edits.active:
            absent.discard(cfg.action_topic)
        if absent:
            raise ValueError(f"MCAP_SELECTED_SOURCE_MISSING: {sorted(absent)}")
        with Path(path).open("rb") as source:
            for ordinal, (schema, channel, message) in enumerate(
                make_reader(source, validate_crcs=True).iter_messages(log_time_order=False)
            ):
                if fill_initial and sources.get(channel.topic) == cfg.action_topic:
                    stamp = message.log_time
                    if cfg.normalization:
                        value = decoded(schema, channel, message, decoder)
                        stamp = capture_time(value, message)
                    first_action_time = stamp if first_action_time is None else min(stamp, first_action_time)
                    first_action_log = message.log_time if first_action_log is None else min(message.log_time, first_action_log)
                    continue
                if edits and not (edits.action_from_state or "fill_position" in edits.active):
                    if fill_initial:
                        continue
                    break
                if sources.get(channel.topic) != cfg.state_topic:
                    continue
                value = decoded(schema, channel, message, decoder)
                stamp = capture_time(value, message, verify_domain=bool(cfg.normalization))
                if edits:
                    needed = set(edits.action_from_state)
                    fill = edits.active.get("fill_position")
                    if fill:
                        needed.update(JOINTS[14:] if fill.missing_position_axes is None else fill.missing_position_axes)
                        needed.update(fill.nan_position_axes)
                    measured = read_fields(value, needed - set(edits.zero_joints), topic=channel.topic, stamp=stamp)
                else:
                    measured = joint_values(value, JOINTS, JOINTS, topic=channel.topic, stamp=stamp)
                states.append((measured, reference(message, stamp, ordinal)))
        ordered_for_tail = all(a[1]["capture_time_ns"] < b[1]["capture_time_ns"]
                               for a, b in zip(states, states[1:]))
        states.sort(key=lambda item: (item[1]["capture_time_ns"], item[1]["message_index"]))
        state_times = [item[1]["capture_time_ns"] for item in states]
        if len(set(state_times)) != len(state_times):
            raise ValueError("MCAP_TIME_DISCONTINUITY: duplicate state acquisition time")
    with Path(path).open("rb") as source, Path(target).open("wb") as output:
        reader = make_reader(source, validate_crcs=True)
        writer = Writer(output, enable_crcs=True, enable_data_crcs=True)
        generated_channels = {}
        writer.start(profile="ros2", library="hc-selected-mcap/2" if cfg.normalization else "hc-selected-mcap/1")
        for ordinal, (schema, channel, message) in enumerate(reader.iter_messages(log_time_order=False)):
            progress()
            topic = sources.get(channel.topic)
            if topic is None:
                continue
            if schema is None:
                raise ValueError(f"MCAP_SCHEMA_REQUIRED: {topic}")
            kind = ros_type(schema.name)
            data = message.data
            roles = [role for role in ("state", "action") if getattr(cfg, role + "_topic") == topic]
            numeric = {name: mapping for name, mapping in cfg.numeric_sources.items() if mapping.topic == topic and ros_type(mapping.message_type) == "sensor_msgs/msg/JointState"}
            if roles or numeric:
                if kind != "sensor_msgs/msg/JointState":
                    raise ValueError(f"MCAP_MAPPING_INVALID: {topic} requires JointState")
                value = decoded(schema, channel, message, decoder)
                names = list(dict.fromkeys(n for role in roles for n in cfg.layout(role)[0]))
                required = {n for role in roles for n in cfg.required_axes(role)}
                for name, mapping in numeric.items():
                    for field in mapping.fields:
                        parts = field.split(".")
                        if len(parts) != 2 or parts[0] not in {"position", "velocity", "effort"} or parts[1].isdigit():
                            raise ValueError("MCAP_NAMED_JOINT_REQUIRED: use position.<joint_name> for selected JointState fields")
                        if parts[1] not in names:
                            names.append(parts[1])
                        required.add(parts[1])
                empty_hand = (
                    hold_hands and not roles and bool(numeric)
                    and numeric.keys() <= HAND_COMMAND_FEATURES
                    and all(len(m.fields) == 1 and empty_hand_position(value, m.fields[0])
                            for m in numeric.values())
                )
                if not empty_hand and topic in HANDS and any(n in HAND_GRIPPER_FIELDS for n in names):
                    raw_names = list(get_field(value, "name", []))
                    preferred = next((n for n in names if n in HAND_GRIPPER_FIELDS), HAND_BIN_FIELD)
                    if resolve_hand_gripper_field(raw_names, preferred=preferred) is not None:
                        non_hand = [n for n in names if n not in HAND_GRIPPER_FIELDS]
                        canonical_fingers = [j for j in HAND_FINGER_JOINTS.get(topic, ()) if j in raw_names]
                        present_grippers = [n for n in raw_names if n in HAND_GRIPPER_FIELDS]
                        names = list(dict.fromkeys([*non_hand, *canonical_fingers, *present_grippers]))
                        required = (required - set(HAND_GRIPPER_FIELDS)) | set(canonical_fingers) | set(present_grippers)
                if empty_hand:
                    selected = {}
                elif not cfg.normalization and not (edits and roles):
                    selected = joint_values(value, names, required, topic=topic, stamp=message.log_time)
                elif numeric and not (edits and roles):
                    mapped = (
                        names
                        if topic in HANDS
                        else [field.split(".")[1] for mapping in numeric.values() for field in mapping.fields]
                    )
                    joint_values(value, mapped, mapped, topic=topic, stamp=message.log_time)
                if edits and roles:
                    if "action" in roles:
                        action_messages_seen += 1
                        if edits.action_from_state:
                            stamp = capture_time(value, message, verify_domain=bool(cfg.normalization))
                            if first_unmatched_tail_error and stamp <= state_times[-1]:
                                raise ValueError(first_unmatched_tail_error)
                            if last_action_stamp is not None and stamp <= last_action_stamp:
                                ordered_for_tail = False
                            last_action_stamp = stamp
                    try:
                        projected, evidence = edit_joints(
                            value, names, rules=edits, action="action" in roles, states=states, state_times=state_times,
                            topic=topic, message=message, ordinal=ordinal, profile=bool(cfg.normalization), required=required,
                        )
                    except ValueError as exc:
                        reason = str(exc)
                        drop = {"topic": topic, "message_index": ordinal, "log_time_ns": message.log_time, "reason": reason}
                        if reason.startswith("MCAP_FOLLOWING_STATE_UNAVAILABLE:"):
                            if topic != cfg.action_topic or not state_times or counts[topic] <= generated:
                                raise
                            if not legacy_tail and not ordered_for_tail:
                                raise ValueError("MCAP_TIME_DISCONTINUITY: unordered capture times before or in action tail") from exc
                            first_unmatched_tail_error = first_unmatched_tail_error or reason
                            drop.update(
                                action_number=action_messages_seen,
                                capture_time_ns=capture_time(value, message, verify_domain=bool(cfg.normalization)),
                                last_state_capture_time_ns=state_times[-1],
                            )
                        elif not reason.startswith("MCAP_WAIST_STATE_UNAVAILABLE:"):
                            raise
                        dropped.append(drop)
                        continue
                    if "action" in roles:
                        audit.append(evidence)
                    elif edits.zero_joints:
                        audit.append({**evidence, "axes": {n: evidence["axes"][n] for n in edits.zero_joints}})
                    selected = dict(zip(projected["name"], projected["position"], strict=True))
                elif cfg.normalization and not empty_hand:
                    try:
                        projected, evidence = normalize(
                            value, names, topic=topic, message=message, ordinal=ordinal,
                            rules=cfg.postprocessing_rules if "action" in roles else None,
                            fallback_ms=cfg.normalization.waist_fallback_ms,
                            states=states, state_times=state_times, action="action" in roles or topic.startswith("/action/"),
                        )
                    except ValueError as exc:
                        if not str(exc).startswith("MCAP_WAIST_STATE_UNAVAILABLE:"):
                            raise
                        dropped.append({"topic": topic, "message_index": ordinal,
                                        "log_time_ns": message.log_time, "reason": str(exc)})
                        continue
                    if "action" in roles or numeric:
                        audit.append(evidence)
                    selected = dict(zip(projected["name"], projected["position"], strict=True))
                else:
                    order = [] if empty_hand else [i for n in names for i, old in enumerate(get_field(value, "name")) if n == old]
                    header = get_field(value, "header", {})
                    stamp = get_field(header, "stamp", {})
                    projected = {"header": {
                        "stamp": {"sec": get_field(stamp, "sec", 0), "nanosec": get_field(stamp, "nanosec", 0)},
                        "frame_id": get_field(header, "frame_id", ""),
                    }}
                    for field in ("name", "position", "velocity", "effort"):
                        values = list(get_field(value, field, []))
                        replacement = [values[i] for i in order] if values else []
                        projected[field] = replacement
                if channel.message_encoding == "json":
                    data = canonical(projected)
                else:
                    from mcap_ros2._dynamic import serialize_dynamic
                    if schema.id not in encoders:
                        encoders[schema.id] = serialize_dynamic(kind, schema.data.decode())[kind]
                    data = encoders[schema.id](projected)
                stats = layouts.setdefault(topic, {"messages": 0, "valid_axes": Counter(), "layouts": Counter()})
                stats["messages"] += 1
                stats["valid_axes"].update(selected.keys())
                stats["layouts"][len(selected)] += 1
            if schema.id not in schemas:
                schemas[schema.id] = writer.register_schema(kind, schema.encoding, schema.data)
            if channel.id not in channels:
                metadata = {}
                if preserve_depth_profiles and "hc.depth_source" in channel.metadata:
                    metadata["hc.depth_source"] = channel.metadata["hc.depth_source"]
                channels[channel.id] = writer.register_channel(topic, channel.message_encoding, schemas[schema.id], metadata)
            writer.add_message(channels[channel.id], message.log_time, data, message.publish_time, message.sequence)
            counts[topic] += 1
            if topic != cfg.state_topic:
                continue
            if first_action_time is not None:
                stamp = capture_time(value, message) if cfg.normalization else message.log_time
                before_action = stamp < first_action_time and message.log_time < first_action_log
            else:
                before_action = False
            if synthesize_action or before_action:
                generated += 1
                if channel.id not in generated_channels:
                    generated_channels[channel.id] = writer.register_channel(cfg.action_topic, channel.message_encoding, schemas[schema.id])
                action = {**projected, "velocity": [], "effort": []}
                if edits:
                    axes = list(dict.fromkeys([*cfg.layout("action")[0], *edits.zero_joints]))
                    indices = {n: i for i, n in enumerate(projected["name"])}
                    if any(n not in indices for n in axes):
                        raise ValueError("MCAP_GENERATED_ACTION_AXIS_MISSING")
                    action = {**projected, "name": axes, **{
                        f: [projected[f][indices[n]] for n in axes] if projected[f] else []
                        for f in ("position", "velocity", "effort")}}
                payload = canonical(action) if channel.message_encoding == "json" else encoders[schema.id](action)
                writer.add_message(generated_channels[channel.id], message.log_time, payload, message.publish_time, message.sequence)
                counts[cfg.action_topic] += 1
                stats = layouts.setdefault(cfg.action_topic, {"messages": 0, "valid_axes": Counter(), "layouts": Counter()})
                stats["messages"] += 1
                stats["valid_axes"].update(action["name"])
                stats["layouts"][len(action["name"])] += 1
                state_ref = evidence["message"]
                audit.append({
                    "topic": cfg.action_topic, "action": state_ref, "generated_from_state": True,
                    "axes": {name: ({"source": "constant", "value": 0} if edits and name in edits.zero_joints
                                    else {"source": "state_fallback", "state": state_ref, "delta_ns": 0})
                             for name in action["name"]},
                    "unavailable_fields": [key for key in ("velocity", "effort") if not action[key]],
                })
        # Source metadata/attachments are not an implicit export whitelist.
        writer.add_metadata("hc.capture.format", {"parser_version": "native-mcap-recording/4" if cfg.normalization else "native-mcap-recording/3", "output": metadata_output})
        writer.finish()
    tail = None
    if first_unmatched_tail_error and not legacy_tail:
        tail = summarize_tail(Path(path), cfg, sources, dropped, progress)
    def sha(file):
        h = hashlib.sha256()
        with Path(file).open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                h.update(block)
        return h.hexdigest()
    normalization = None
    if cfg.normalization or edits:
        audit_path = Path(target).with_suffix(".audit.json")
        fallback_counts = Counter(
            name for row in audit for name, detail in row["axes"].items()
            if detail["source"] == "state_fallback"
        )
        normalization = {
            **({"policy": cfg.normalization.model_dump(mode="json")} if cfg.normalization else {}),
            **({"postprocessing_rules": cfg.postprocessing_rules.model_dump(mode="json"),
                "generated_action_messages": generated}
               if cfg.postprocessing_rules else {}),
            **({"replaced_action_messages": sum(any(v["source"] == "state_replacement"
                                                       for v in row["axes"].values()) for row in audit)}
               if edits else {}),
            **({"initial_action_messages": generated if not synthesize_action else 0,
                "first_recorded_action_time_ns": first_action_time} if fill_initial else {}),
            "fallback_by_axis": dict(fallback_counts),
            "fallback_messages": sum(any(v["source"] == "state_fallback" for v in row["axes"].values()) for row in audit),
            "dropped_action_messages": len(dropped),
            **({"action_tail": tail} if tail else {}),
            "unavailable_fields": dict(Counter(f for row in audit for f in row["unavailable_fields"])),
        }
        audit_path.write_bytes(canonical({**normalization, "messages": audit, "dropped": dropped}))
        normalization["audit"] = {"path": "source/normalization.json", "sha256": sha(audit_path)}
    return {
        **({"preserve_depth_profiles": True} if preserve_depth_profiles else {}),
        **({"record_replay": True} if record_replay else {}),
        "format": "hc-selected-mcap/2" if cfg.normalization else "hc-selected-mcap/1", "path": "source/selected.mcap",
        "sha256": sha(target), "size_bytes": Path(target).stat().st_size,
        "source_sha256": source_sha256 or sha(path), "source_size_bytes": Path(path).stat().st_size,
        "format_metadata_output": metadata_output,
        "source_retained": True, "requires_original_for_unselected_fields": True,
        "source_topics": sources, "message_counts": dict(counts), "joint_evidence": layouts,
        **({"normalization": normalization} if normalization else {}),
    }


MAX_ACTION_TAIL_NS = 100_000_000


def summarize_tail(path, cfg, sources, dropped, progress):
    tail = [row for row in dropped if "last_state_capture_time_ns" in row]
    first, last = tail[0], tail[-1]
    end = first["last_state_capture_time_ns"]
    gap = last["capture_time_ns"] - end
    summary = {
        "first_action_number": first["action_number"], "last_action_number": last["action_number"],
        "first_capture_time_ns": first["capture_time_ns"], "last_capture_time_ns": last["capture_time_ns"],
        "last_state_capture_time_ns": end, "action_count": len(tail), "tail_delta_ns": gap,
        "limit_ns": MAX_ACTION_TAIL_NS,
    }
    rgb_detail = ""
    if cfg.normalization and cfg.time_source == "RGB_LOG_TIME":
        from hc_data_platform.verification.ports import McapRos2DecoderProbe

        from .mcap_native import capture_stamp

        topics = [topic for topic, selected in sources.items() if selected == cfg.primary_camera]
        decoder = McapRos2DecoderProbe()
        outside = set()
        with path.open("rb") as stream:
            for schema, channel, message in make_reader(stream, validate_crcs=True).iter_messages(topics=topics):
                progress()
                stamp = capture_stamp(schema, channel, message, decoder, cfg)
                if stamp > end + JOINT_MATCH_NS:
                    outside.add(stamp)
        summary["rgb_after_state_window"] = len(outside)
        rgb_detail = f" rgb_after_state_window={len(outside)}"
    if gap > MAX_ACTION_TAIL_NS:
        raise ValueError(
            f"{first['reason']} last_state_ns={end} tail_actions={len(tail)} "
            f"tail_delta_ns={gap} limit_ns={MAX_ACTION_TAIL_NS}{rgb_detail}"
        )
    return summary


_EDIT_FIELDS = ("position", "velocity", "effort")


def read_fields(value, names, *, topic, stamp, optional=(), nan_axes=()):
    """Validate only retained values, but always check the raw array layout."""
    positions = joint_values(value, names, set(names) - set(optional), topic=topic, stamp=stamp,
                             nan_as_missing=nan_axes, allow_empty=not names or bool(optional))
    indices = {name: i for i, name in enumerate(get_field(value, "name", []))}
    result = {"position": positions}
    for field in _EDIT_FIELDS[1:]:
        values = get_field(value, field, [])
        result[field] = {n: float(values[indices[n]]) for n in names if n in indices} if len(values) else {}
    return result


def edit_joints(value, names, *, rules, action, states, state_times, topic, message, ordinal, profile=True, required=None):
    from .joint_normalization import JOINTS, capture_time, nearest_index, reference

    aligns = rules.action_from_state or "fill_position" in rules.active
    stamp = capture_time(value, message, verify_domain=profile) if profile or aligns else message.log_time
    names = list(dict.fromkeys([*names, *rules.zero_joints]))
    zeros = set(rules.zero_joints)
    copies = set(rules.action_from_state) if action else set()
    kept = [n for n in names if n not in zeros and n not in copies]
    fill = rules.active.get("fill_position") if action else None
    optional = (JOINTS[14:] if fill.missing_position_axes is None else fill.missing_position_axes) if fill else ()
    sparse = set(kept) - set(required) if required is not None and not profile else set()
    raw = read_fields(value, kept, topic=topic, stamp=stamp, optional=set(optional) | sparse, nan_axes=fill.nan_position_axes if fill else ())
    absent = sparse - raw["position"].keys() - set(optional) - set(fill.nan_position_axes if fill else ())
    kept = [n for n in kept if n not in absent]
    names = [n for n in names if n not in absent]
    missing = [n for n in kept if n not in raw["position"]]
    audited = {n: {"source": "command" if action else "measured_state"} for n in kept}
    measured = {}
    if copies:
        # Sorted ROS header stamps, never arrival order, log time or an earlier sample.
        idx = bisect_left(state_times, stamp)
        if idx == len(state_times):
            raise ValueError(f"MCAP_FOLLOWING_STATE_UNAVAILABLE: {topic} capture_time_ns={stamp}")
        measured, ref = states[idx]
        audited.update({n: {"source": "state_replacement", "state": ref, "delta_ns": state_times[idx] - stamp}
                        for n in copies})
    if missing:
        idx = nearest_index(state_times, stamp, round(fill.max_state_delta_ms * 1_000_000)) if fill else None
        if idx is None:
            raise ValueError(f"MCAP_WAIST_STATE_UNAVAILABLE: {topic} axes={missing} capture_time_ns={stamp}")
        snapshot, ref = states[idx]
        for n in missing:
            raw["position"][n] = snapshot["position"][n]
            audited[n] = {"source": "state_fallback", "state": ref, "delta_ns": state_times[idx] - stamp}
    audited.update({n: {"source": "constant", "value": 0} for n in zeros})
    header = get_field(value, "header", {})
    raw_stamp = get_field(header, "stamp", {})
    result = {"header": {"stamp": {"sec": get_field(raw_stamp, "sec", 0), "nanosec": get_field(raw_stamp, "nanosec", 0)},
                         "frame_id": get_field(header, "frame_id", "")}, "name": names}
    unavailable = []
    for field in _EDIT_FIELDS:
        values = {**raw[field], **{n: 0.0 for n in zeros}}
        values.update({n: measured[field][n] for n in copies if n in measured[field]})
        # JointState optional arrays must be either complete or empty.
        result[field] = [values[n] for n in names] if len(values) == len(names) else []
        if not result[field]:
            unavailable.append(field)
    return result, {"topic": topic, "action" if action else "message": reference(message, stamp, ordinal),
                    "axes": audited, "unavailable_fields": unavailable}
