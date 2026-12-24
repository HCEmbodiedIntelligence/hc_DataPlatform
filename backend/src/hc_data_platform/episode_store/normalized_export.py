"""Frozen selected sources and real parent-frame selection for training writers."""

import json
from pathlib import Path

from hc_data_platform.alignment.timing import JOINT_MATCH_NS
from hc_data_platform.data_formats.baselines import (
    CAMERA_MAX_AGE_NS,
    LEGACY_JOINT_MATCH_NS,
)

from .capture.frame_policy import describe_frame_policy
from .exports.outcome import selection_outcome
from .mcap.export_sources import (
    committed_action_labels,
    frame_selection,
    windows,
)
from .mcap.export_sources import (
    selected_source as selected_source,
)
from .native_sources import export_source, resolve_mcap_source_and_frames


def write_mcap_collection(root, selections, *, storage, checkpoint=lambda: None,
                          compact_invalid=True, split_annotations=True, committed_rows=False, upload_names=False, legacy_sync=False, fast_png=False, hash_files=True, aligned_x1=False, normalize_legacy_x1=False):
    from tempfile import TemporaryDirectory

    from mcap.reader import make_reader
    from mcap.writer import Writer

    from hc_data_platform.continuous_recordings.joint_normalization import capture_time
    from hc_data_platform.continuous_recordings.mcap_contracts import McapProcessingConfig
    from hc_data_platform.continuous_recordings.mcap_native import decoded
    from hc_data_platform.continuous_recordings.mcap_selection import selected_topics
    from hc_data_platform.verification.ports import McapRos2DecoderProbe

    from .models import canonical
    from .original_export import inventory

    root = Path(root)
    root.mkdir(parents=True, exist_ok=False)
    joint_match_ns = LEGACY_JOINT_MATCH_NS if legacy_sync else JOINT_MATCH_NS
    members = []
    stems, digests = {}, {}
    with TemporaryDirectory(dir=root.parent) as temporary:
        if aligned_x1:
            import shutil
            from concurrent.futures import ThreadPoolExecutor
            from contextvars import copy_context

            from .committed_mcap import write_x1_aligned_episodes
            from .mcap.upload_names import name_members, upload_stem

            if len(selections) > 1:
                def _convert_one(idx, selected):
                    part_dir = Path(temporary) / f"part-{idx:06d}"
                    part_dir.mkdir(parents=True, exist_ok=True)
                    part_members = []
                    part_digests = {}
                    stem_val = None
                    try:
                        with TemporaryDirectory(dir=part_dir) as scratch_dir:
                            outcome = selection_outcome(selected)
                            resolved = resolve_mcap_source_and_frames(
                                selected,
                                storage,
                                scratch_dir,
                                checkpoint,
                                compact_invalid=compact_invalid,
                                split_annotations=split_annotations,
                                require_holobrain=False,
                            )
                            if upload_names:
                                stem_val = upload_stem(
                                    resolved.provenance,
                                    storage,
                                    checkpoint,
                                    part_digests,
                                    local_path=resolved.path if resolved.is_unaligned else None,
                                )
                            action_labels = (
                                committed_action_labels(selected.package, resolved.frames)
                                if committed_rows
                                else {}
                            )
                            write_x1_aligned_episodes(
                                part_dir,
                                part_members,
                                selected,
                                resolved.provenance,
                                resolved.file,
                                resolved.path,
                                resolved.frames,
                                outcome,
                                checkpoint,
                                action_labels=action_labels,
                                legacy_sync=legacy_sync,
                                split_annotations=split_annotations,
                                normalize_legacy_x1=normalize_legacy_x1,
                            )
                        return idx, selected.package.receipt.data.data_version_id, stem_val, part_dir, part_members
                    except Exception:
                        shutil.rmtree(part_dir, ignore_errors=True)
                        raise

                workers = min(4, len(selections))
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    futures = [
                        pool.submit(copy_context().run, _convert_one, idx, sel)
                        for idx, sel in enumerate(selections)
                    ]
                    results = [f.result() for f in futures]
                for _, vid, stem_val, part_dir, part_members in results:
                    try:
                        if upload_names and stem_val is not None:
                            stems[vid] = stem_val
                        for m in part_members:
                            old_path = part_dir / m["path"]
                            target_name = f"episode-{len(members):06d}.mcap"
                            target_path = root / target_name
                            old_path.rename(target_path)
                            for suffix in ("-frames.json", "-normalization.json"):
                                sidecar = old_path.with_name(old_path.stem + suffix)
                                if sidecar.exists():
                                    sidecar.rename(target_path.with_name(target_path.stem + suffix))
                            m["path"] = target_name
                            members.append(m)
                    finally:
                        shutil.rmtree(part_dir, ignore_errors=True)
            else:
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
                        split_annotations=split_annotations,
                        normalize_legacy_x1=normalize_legacy_x1,
                    )
            if not members:
                raise ValueError("MCAP_NO_SELECTED_FRAMES")
            if upload_names:
                name_members(root, members, stems)
            return inventory(root, members, "hc-mcap-collection/6", hash_files=hash_files)

        for selected in selections:
            outcome = selection_outcome(selected)
            file, provenance, native_audit = export_source(selected.package, storage, checkpoint)
            from .committed_mcap import matches, source_contract, write_episodes
            from .selected_cache import (
                RETENTION,
                SELECTED_PATH,
                materialize_audit,
                materialize_selected,
            )

            cfg = McapProcessingConfig.model_validate(provenance["config"])
            # A physical LeRobot action and the frozen HC-TJ business action can have different values.
            # The normalized MCAP contract consumes its audited source when the two views differ.
            committed = (committed_rows and matches(cfg)
                         and not provenance.get("training_joint_values"))
            receipt = provenance["selected_mcap"]
            aliases = receipt.get("source_topics")
            contract = None
            if upload_names:
                from .mcap.upload_names import upload_stem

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
                materialize_audit(
                    storage, native_audit, file, provenance, local, audit_path, checkpoint
                )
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
        from .mcap.upload_names import name_members

        name_members(root, members, stems)
        version = 5
    return inventory(root, members, f"hc-mcap-collection/{version}", hash_files=hash_files)
