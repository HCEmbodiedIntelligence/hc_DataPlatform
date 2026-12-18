"""Frozen selected sources and real parent-frame selection for training writers."""

import json
from pathlib import Path

import pyarrow.parquet as pq

from hc_data_platform.alignment.timing import JOINT_MATCH_NS
from hc_data_platform.data_formats.baselines import (
    CAMERA_MAX_AGE_NS,
    LEGACY_JOINT_MATCH_NS,
)
from hc_data_platform.data_formats.lerobot_layout import DATA_PATH

from .episode_outcome import selection_outcome
from .frame_policy import describe_frame_policy
from .native_plan import NativeFile


def selected_source(package, *, holobrain=False, storage=None):
    from .x1_aligned import original_mcap_fallback, unaligned_provenance

    source = package.document("hc/source.json")
    provenance = source.get("mcap", {})
    selection = provenance.get("selected_mcap", {})
    entries = source.get("inventory", [])
    found = [e for e in entries if e.get("relative_path") == selection.get("path")]
    if not found and selection.get("retention") == "rebuild-on-demand/v1":
        from .selected_cache import selected_reference
        found = [selected_reference(provenance).model_dump(mode="json")]
    if len(found) != 1 or found[0]["object"]["sha256"] != selection.get("sha256"):
        fallback = original_mcap_fallback(package, storage)
        if fallback is not None:
            orig_file, _, _ = fallback
            return orig_file, unaligned_provenance(orig_file)
        from .delivery_errors import failure
        raise failure("MCAP_SELECTION_REQUIRED", "请按所选方案重处理原件后再导出。", 422)
    if holobrain:
        cfg = provenance.get("config") or {}
        normalization = cfg.get("normalization")
        fields = (cfg.get("semantic_output") or {}).get("features", {})
        meta_keys = set(cfg.get("metadata_sources") or {})
        if normalization is not None:
            camera_mode = normalization.get("camera_mode")
            if camera_mode not in {"calibrated", "legacy_reference"}:
                raise ValueError("HOLOBRAIN_CALIBRATED_EVIDENCE_REQUIRED: dynamic camera pose and RGB-depth registration are unverified")
            missing = {"observation.state", "action", "action.hand.right", "action.hand.left",
                       "observation.images.head", "observation.images.head_depth"} - set(fields)
            required_meta = {"head.camera_info", "head.extrinsics"}
            if camera_mode == "legacy_reference" and "head.calibration" in meta_keys:
                required_meta = {"head.calibration", "head.extrinsics"}
            missing |= required_meta - meta_keys
            if missing or selection.get("format") != "hc-selected-mcap/2":
                raise ValueError(f"HOLOBRAIN_DEPENDENCIES_REQUIRED: {sorted(missing)}; requires normalized 17-axis source")
        else:
            from .holobrain_schema import resolve_holobrain_spec

            spec = resolve_holobrain_spec(cfg)
            missing = set()
            if fields:
                missing |= {"observation.state", "action"} - set(fields)
                anchor_cam = spec.anchor_camera
                missing |= {f"observation.images.{anchor_cam}", f"observation.images.{anchor_cam}_depth"} - set(fields)
                for side in ("right", "left"):
                    if f"action.hand.{side}" in (cfg.get("numeric_sources") or {}):
                        if f"action.hand.{side}" not in fields:
                            missing.add(f"action.hand.{side}")
            anchor_specs = spec.camera_specs[spec.anchor_camera]
            meta_values = set((cfg.get("metadata_sources") or {}).values())
            for meta_role in ("camera_info", "extrinsics"):
                if anchor_specs[meta_role] not in meta_values:
                    missing.add(f"{spec.anchor_camera}.{meta_role}")
            if missing or selection.get("format") not in {"hc-selected-mcap/1", "hc-selected-mcap/2"}:
                raise ValueError(f"HOLOBRAIN_DEPENDENCIES_REQUIRED: {sorted(missing)}; requires schema-compatible calibrated RGB-D source")
    return NativeFile.model_validate(found[0]), provenance


def frame_selection(selection, *, compact_invalid=False, split_annotations=True):
    """Select source frames, optionally keeping a task across invalid samples.

    Parent indices and acquisition times always remain original. Training writers
    assign dense output indices. Without selected labels, exclusions and task
    changes break segments.
    A nonempty annotation selection keeps only its intervals and uses annotation
    identity for episode boundaries, including adjacent tags with identical text.
    Empty selections and historical plans retain the full-frame task policy.
    """
    package = selection.package
    with package.file(DATA_PATH) as path:
        parquet = pq.ParquetFile(path)
        fields = ("source.timestamp_ns", "hc.timestamp_ns", "hc.sample_valid", "task_index", "hc.annotation.excluded")
        table = parquet.read(columns=[c for c in fields if c in parquet.schema_arrow.names])
    if "source.timestamp_ns" in table.column_names:
        stamps = table["source.timestamp_ns"].to_pylist()
        stamps = [s[0] if isinstance(s, list) else s for s in stamps]
    else:
        stamps = table["hc.timestamp_ns"].to_pylist()
    valid = table["hc.sample_valid"].to_pylist() if "hc.sample_valid" in table.column_names else [True] * len(stamps)
    available_stamps = [t for t, ok in zip(stamps, valid, strict=True) if ok]
    if any(type(t) is not int for t in available_stamps) or any(a >= b for a, b in zip(available_stamps, available_stamps[1:])):
        raise ValueError("EXPORT_SOURCE_FRAME_MAP_REQUIRED: acquisition timestamps must increase")
    with package.file("meta/tasks.parquet") as path:
        tasks = {r["task_index"]: r["task"] for r in pq.read_table(path).to_pylist()}
    task_indexes = table["task_index"].to_pylist()
    labels, annotation_segments = {}, {}
    selected_only = bool(split_annotations and selection.track and selection.track.annotation_ids)
    excluded = {i for i, value in enumerate(table["hc.annotation.excluded"].to_pylist()) if value} if "hc.annotation.excluded" in table.column_names else set()
    if selection.annotation_file is not None:
        import hashlib

        from hc_data_platform.annotation.subtasks import SubtaskProjection

        if hashlib.sha256(selection.annotation_file.content).hexdigest() != selection.annotation_file.file.content_sha256:
            raise ValueError("EXPORT_ANNOTATION_HASH_MISMATCH")
        annotation = json.loads(selection.annotation_file.content)
        projection = SubtaskProjection.freeze(annotation, package.receipt.data,
            selection.annotation_file.file.content_sha256, selection.track)
        for tag_index, segment in enumerate(projection.segments):
            for index in range(segment.start_step, segment.end_step):
                labels[index] = segment.label or segment.tag_id
                annotation_segments[index] = (tag_index, segment.annotation_id)
        for span in annotation["effective_exclusions"]:
            if not 0 <= span["start_step"] < span["end_step"] <= len(stamps):
                raise ValueError("annotation exclusion outside parent")
            excluded.update(range(span["start_step"], span["end_step"]))
    result, segment_id, last = {}, -1, None
    source = package.document("hc/source.json")
    end = int(source.get("mcap", {}).get("source_origin_ns", 0)) + int(source.get("end_offset_ns", 0))
    for index, stamp in enumerate(stamps):
        if index in excluded or (selected_only and index not in labels):
            last = None
            continue
        task = labels.get(index, tasks[task_indexes[index]])
        if not valid[index]:
            # Bridge only unavailable samples of the same task. A task change
            # inside a discarded run must not join otherwise separate episodes.
            last = (task, index) if compact_invalid and last == (task, index - 1) else None
            continue
        if not task or task == "unknown":
            raise ValueError("EXPORT_TASK_TEXT_REQUIRED: missing real task instruction")
        key = (task, index - 1)
        if last != key:
            segment_id += 1
        next_stamp = stamps[index + 1] if index + 1 < len(stamps) else end
        result[stamp] = {"parent_frame_index": index, "task": task,
                         "segment": annotation_segments[index][0] if selected_only else segment_id,
                         "end_ns": next_stamp if type(next_stamp) is int and next_stamp > stamp else stamp + 1}
        if selected_only:
            result[stamp]["annotation_id"] = annotation_segments[index][1]
        last = (task, index)
    return result


def windows(rows):
    ordered = sorted(rows.items())
    spans = []
    for stamp, row in ordered:
        next_stamp = row["end_ns"]
        if spans and spans[-1]["segment"] == row["segment"]:
            spans[-1]["end_ns"] = next_stamp
        else:
            spans.append({**row, "start_ns": stamp, "end_ns": next_stamp})
    return spans


def write_mcap_collection(root, selections, *, storage, checkpoint=lambda: None,
                          compact_invalid=True, split_annotations=True, committed_rows=False, upload_names=False, legacy_sync=False, fast_png=False, hash_files=True, aligned_x1=False):
    from tempfile import TemporaryDirectory

    from mcap.reader import make_reader
    from mcap.writer import Writer

    from hc_data_platform.continuous_recordings.joint_normalization import capture_time
    from hc_data_platform.continuous_recordings.mcap_contracts import McapProcessingConfig
    from hc_data_platform.continuous_recordings.mcap_native import decoded
    from hc_data_platform.continuous_recordings.mcap_selection import selected_topics
    from hc_data_platform.verification.ports import McapRos2DecoderProbe

    from .models import canonical
    from .original_export import copy_original, inventory

    root = Path(root)
    root.mkdir(parents=True, exist_ok=False)
    joint_match_ns = LEGACY_JOINT_MATCH_NS if legacy_sync else JOINT_MATCH_NS
    members = []
    stems, digests = {}, {}
    with TemporaryDirectory(dir=root.parent) as temporary:
        if aligned_x1:
            from .committed_mcap import write_x1_aligned_episodes
            from .holobrain_export import committed_action_labels
            from .mcap_upload_names import name_members, upload_stem
            from .x1_aligned import resolve_mcap_source_and_frames

            for selected in selections:
                outcome = selection_outcome(selected)
                resolved = resolve_mcap_source_and_frames(
                    selected,
                    storage,
                    temporary,
                    checkpoint,
                    compact_invalid=compact_invalid,
                    split_annotations=split_annotations,
                    require_holobrain=False,
                )
                if upload_names:
                    stems[selected.package.receipt.data.data_version_id] = upload_stem(
                        resolved.provenance,
                        storage,
                        checkpoint,
                        digests,
                        local_path=resolved.path if resolved.is_unaligned else None,
                    )
                action_labels = (
                    committed_action_labels(selected.package, resolved.frames)
                    if committed_rows
                    else {}
                )
                write_x1_aligned_episodes(
                    root,
                    members,
                    selected,
                    resolved.provenance,
                    resolved.file,
                    resolved.path,
                    resolved.frames,
                    outcome,
                    checkpoint,
                    action_labels=action_labels,
                    legacy_sync=legacy_sync,
                )
            if not members:
                raise ValueError("MCAP_NO_SELECTED_FRAMES")
            if upload_names:
                name_members(root, members, stems)
            return inventory(root, members, "hc-mcap-collection/6", hash_files=hash_files)

        for selected in selections:
            outcome = selection_outcome(selected)
            from .native_sources import export_source
            file, provenance, native_audit = export_source(selected.package, storage, checkpoint)
            from .committed_mcap import matches, source_contract, write_episodes
            from .selected_cache import RETENTION, SELECTED_PATH, materialize_selected

            cfg = McapProcessingConfig.model_validate(provenance["config"])
            # A physical LeRobot action and the frozen HC-TJ business action can have different values.
            # The normalized MCAP contract consumes its audited source when the two views differ.
            committed = (committed_rows and matches(cfg)
                         and not provenance.get("training_joint_values"))
            receipt = provenance["selected_mcap"]
            aliases = receipt.get("source_topics")
            contract = None
            if upload_names:
                from .mcap_upload_names import upload_stem

                # Joint values and images come from committed rows and videos. Only the
                # ROS schemas and camera parameters are copied from the frozen upload.
                if (committed and not legacy_sync and aliases and file.relative_path == SELECTED_PATH
                        and receipt.get("retention") == RETENTION
                        and (file.object.sha256, file.object.size) == (receipt["sha256"], receipt["size_bytes"])):
                    original = Path(temporary) / "upload.mcap"
                    with original.open("wb") as stream:
                        stem = upload_stem(provenance, storage, checkpoint, digests, copy_to=stream)
                    contract = source_contract(original, aliases)
                    original.unlink()
                else:
                    stem = upload_stem(provenance, storage, checkpoint, digests)
                stems[selected.package.receipt.data.data_version_id] = stem
            local = Path(temporary) / "selected.mcap"
            if contract is None:
                local.unlink(missing_ok=True)
                materialize_selected(storage, file, provenance, local, checkpoint)
            kept = frame_selection(selected, compact_invalid=compact_invalid,
                                   split_annotations=split_annotations)
            if committed:
                write_episodes(root, members, selected, provenance, file, kept,
                               contract or source_contract(local), outcome, checkpoint, fast_png=fast_png)
                continue
            audit = None
            if provenance["selected_mcap"].get("normalization"):
                if native_audit is None:
                    raise ValueError("native normalized capture has no audit")
                audit_path = Path(temporary) / "audit.json"
                if audit_path.exists():
                    audit_path.unlink()
                copy_original(storage, native_audit, audit_path, checkpoint)
                audit = json.loads(audit_path.read_bytes())
            for span in windows(kept):
                target = root / f"episode-{len(members):06d}.mcap"
                decoder = McapRos2DecoderProbe()
                allowed = selected_topics(cfg)
                parameter_topics = set(cfg.metadata_sources.values())
                carry = {}
                counts = {}
                edge_before, edge_after, context_messages = {}, {}, []
                with local.open("rb") as incoming, target.open("wb") as outgoing:
                    reader = make_reader(incoming, validate_crcs=True)
                    writer = Writer(outgoing, enable_crcs=True, enable_data_crcs=True)
                    writer.start(profile="ros2", library="hc-selected-export/2")
                    schemas, channels = {}, {}

                    def emit(schema, channel, message):
                        if schema.id not in schemas:
                            schemas[schema.id] = writer.register_schema(schema.name, schema.encoding, schema.data)
                        if channel.id not in channels:
                            channels[channel.id] = writer.register_channel(channel.topic, channel.message_encoding, schemas[schema.id])
                        writer.add_message(channels[channel.id], message.log_time, message.data, message.publish_time, message.sequence)
                        counts[channel.topic] = counts.get(channel.topic, 0) + 1

                    for schema, channel, message in reader.iter_messages():
                        checkpoint()
                        if channel.topic not in allowed:
                            continue
                        stamp = (capture_time(decoded(schema, channel, message, decoder), message)
                                 if cfg.normalization and channel.topic not in parameter_topics else message.log_time)
                        if channel.topic in parameter_topics and stamp < span["start_ns"]:
                            carry[channel.topic] = (schema, channel, message)
                        if (span["start_ns"] <= stamp < span["end_ns"]
                                and (not compact_invalid or channel.topic != (cfg.primary_camera or cfg.state_topic) or stamp in kept)):
                            emit(schema, channel, message)
                        elif cfg.normalization and channel.topic not in parameter_topics and channel.topic != (cfg.primary_camera or cfg.state_topic):
                            tolerance = 150_000_000 if "/hand/" in channel.topic or "_hand/" in channel.topic else CAMERA_MAX_AGE_NS if "/depth/" in channel.topic else joint_match_ns
                            if span["start_ns"] - tolerance <= stamp < span["start_ns"]:
                                prior = edge_before.get(channel.topic)
                                if prior is None or stamp > prior[0]:
                                    edge_before[channel.topic] = (stamp, schema, channel, message)
                            elif span["end_ns"] <= stamp <= span["end_ns"] + tolerance:
                                prior = edge_after.get(channel.topic)
                                if prior is None or stamp < prior[0]:
                                    edge_after[channel.topic] = (stamp, schema, channel, message)
                    for value in carry.values():
                        emit(*value)
                    for stamp, schema, channel, message in (*edge_before.values(), *edge_after.values()):
                        emit(schema, channel, message)
                        context_messages.append({"topic": channel.topic, "capture_time_ns": stamp,
                            "log_time_ns": message.log_time, "sequence": message.sequence})
                    document = {"format": "hc-mcap-selection/2", "span": span, **outcome,
                                "data": selected.package.receipt.data.model_dump(mode="json"),
                                "output": cfg.semantic_output, "parser": provenance["format"],
                                "source_sha256": provenance["selected_mcap"]["source_sha256"],
                                "selected_sha256": file.object.sha256,
                                "annotation_revision": (
                                    selected.annotation_file.file.revision
                                    if selected.annotation_file
                                    else None
                                ),
                                "frame_policy": describe_frame_policy(
                                    compact_invalid=compact_invalid
                                )}
                    document["alignment_context"] = context_messages
                    writer.add_metadata("hc.capture.selection", {"document": canonical(document).decode()})
                    writer.finish()
                if audit:
                    subset = {**audit, "messages": [r for r in audit["messages"]
                        if span["start_ns"] <= r.get("action", r.get("message"))["capture_time_ns"] < span["end_ns"]
                        or any(r["topic"] == c["topic"] and r.get("action", r.get("message"))["log_time_ns"] == c["log_time_ns"]
                               and r.get("action", r.get("message"))["sequence"] == c["sequence"] for c in context_messages)]}
                    subset["summary_scope"] = "complete_parent_normalization; messages filtered to exported interval"
                    subset["export_span"] = span
                    (root / (target.stem + "-normalization.json")).write_bytes(canonical(subset))
                if compact_invalid:
                    frame_map = [{"frame_index": i, "parent_frame_index": row["parent_frame_index"],
                                  "source_timestamp_ns": stamp}
                                 for i, (stamp, row) in enumerate(
                                     (item for item in kept.items() if item[1]["segment"] == span["segment"]))]
                    (root / (target.stem + "-frames.json")).write_bytes(canonical(frame_map))
                members.append({**document, "path": target.name, "message_counts": counts,
                                "topic_policy": "frozen_scheme_whitelist_normalized"})
    if not members:
        raise ValueError("MCAP_NO_SELECTED_FRAMES")
    version = 4 if committed_rows else (3 if compact_invalid else 2)
    if upload_names:
        from .mcap_upload_names import name_members

        name_members(root, members, stems)
        version = 5
    return inventory(root, members, f"hc-mcap-collection/{version}", hash_files=hash_files)
