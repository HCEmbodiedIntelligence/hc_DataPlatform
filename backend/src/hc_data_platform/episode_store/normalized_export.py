"""Frozen selected sources and real parent-frame selection for training writers."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from hc_data_platform.alignment.timing import JOINT_MATCH_NS
from hc_data_platform.data_formats.baselines import (
    CAMERA_MAX_AGE_NS,
    LEGACY_JOINT_MATCH_NS,
)

from .capture.frame_policy import describe_frame_policy
from .export_concurrency import (
    deserialize_collection_source,
    extract_storage_spec,
    get_subprocess_runtime,
    run_adaptive_map,
    serialize_collection_source,
)
from .export_workspace import (
    read_episode_checkpoint,
    touch_workspace_heartbeat,
    write_episode_checkpoint,
)
from .exports.outcome import selection_outcome
from .mcap.export_sources import (
    committed_action_labels,
    frame_selection,
    windows,
)
from .mcap.export_sources import (
    selected_source as selected_source,
)
from .models import canonical
from .native_sources import export_source, resolve_mcap_source_and_frames
from .original_export import inventory


def _hash_part_files(part_dir: Path, *, hash_files: bool) -> list[dict]:
    files = []
    for path in sorted(part_dir.iterdir()):
        if not path.is_file():
            continue
        entry: dict = {"path": path.name, "size": path.stat().st_size}
        if hash_files:
            with path.open("rb") as stream:
                entry["sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
        files.append(entry)
    return files


def _convert_aligned_x1_episode(
    part_dir: Path,
    selected,
    storage,
    checkpoint,
    *,
    compact_invalid: bool,
    split_annotations: bool,
    committed_rows: bool,
    upload_names: bool,
    legacy_sync: bool,
    normalize_legacy_x1: bool,
) -> tuple[str | None, list[dict]]:
    from .committed_mcap import write_x1_aligned_episodes
    from .mcap.upload_names import upload_stem

    part_members: list[dict] = []
    part_digests: dict[str, str] = {}
    stem_val = None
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
    return stem_val, part_members


def _convert_standard_mcap_episode(
    part_dir: Path,
    selected,
    storage,
    checkpoint,
    *,
    compact_invalid: bool,
    split_annotations: bool,
    committed_rows: bool,
    upload_names: bool,
    legacy_sync: bool,
    fast_png: bool,
) -> tuple[str | None, list[dict]]:
    from mcap.reader import make_reader
    from mcap.writer import Writer

    from hc_data_platform.continuous_recordings.joint_normalization import capture_time
    from hc_data_platform.continuous_recordings.mcap_contracts import McapProcessingConfig
    from hc_data_platform.continuous_recordings.mcap_native import decoded
    from hc_data_platform.continuous_recordings.mcap_selection import selected_topics
    from hc_data_platform.verification.ports import McapRos2DecoderProbe

    from .committed_mcap import matches, source_contract, write_episodes
    from .selected_cache import (
        RETENTION,
        SELECTED_PATH,
        materialize_audit,
        materialize_selected,
    )

    joint_match_ns = LEGACY_JOINT_MATCH_NS if legacy_sync else JOINT_MATCH_NS
    part_members: list[dict] = []
    part_digests: dict[str, str] = {}
    stem_val = None

    with TemporaryDirectory(dir=part_dir) as scratch_dir:
        scratch = Path(scratch_dir)
        outcome = selection_outcome(selected)
        file, provenance, native_audit = export_source(selected.package, storage, checkpoint)
        cfg = McapProcessingConfig.model_validate(provenance["config"])
        committed = (
            committed_rows
            and matches(cfg)
            and not provenance.get("training_joint_values")
        )
        receipt = provenance["selected_mcap"]
        aliases = receipt.get("source_topics")
        contract = None
        local = scratch / "selected.mcap"
        if upload_names:
            from .mcap.upload_names import upload_stem

            if (
                committed
                and receipt.get("retention") == RETENTION
                and receipt.get("path") == SELECTED_PATH
                and aliases
            ):
                with (scratch / "original.mcap").open("wb") as original_out:
                    stem_val = upload_stem(
                        provenance, storage, checkpoint, part_digests, copy_to=original_out
                    )
                contract = source_contract(scratch / "original.mcap", aliases)
            else:
                stem_val = upload_stem(provenance, storage, checkpoint, part_digests)
        if contract is None:
            local.unlink(missing_ok=True)
            materialize_selected(storage, file, provenance, local, checkpoint)
        kept = frame_selection(
            selected,
            compact_invalid=compact_invalid,
            split_annotations=split_annotations,
        )
        if committed:
            write_episodes(
                part_dir,
                part_members,
                selected,
                provenance,
                file,
                kept,
                contract or source_contract(local),
                outcome,
                checkpoint,
                fast_png=fast_png,
            )
            return stem_val, part_members

        audit = None
        if provenance["selected_mcap"].get("normalization"):
            if native_audit is None:
                raise ValueError("native normalized capture has no audit")
            audit_path = scratch / "audit.json"
            materialize_audit(
                storage, native_audit, file, provenance, local, audit_path, checkpoint
            )
            audit = json.loads(audit_path.read_bytes())

        for span in windows(kept):
            target = part_dir / f"episode-{len(part_members):06d}.mcap"
            decoder = McapRos2DecoderProbe()
            allowed = selected_topics(cfg)
            parameter_topics = set(cfg.metadata_sources.values())
            carry = {}
            counts: dict[str, int] = {}
            edge_before, edge_after, context_messages = {}, {}, []
            with local.open("rb") as incoming, target.open("wb") as outgoing:
                reader = make_reader(incoming, validate_crcs=True)
                writer = Writer(outgoing, enable_crcs=True, enable_data_crcs=True)
                writer.start(profile="ros2", library="hc-selected-export/2")
                schemas, channels = {}, {}

                def emit(schema, channel, message):
                    if schema.id not in schemas:
                        schemas[schema.id] = writer.register_schema(
                            schema.name, schema.encoding, schema.data
                        )
                    if channel.id not in channels:
                        channels[channel.id] = writer.register_channel(
                            channel.topic, channel.message_encoding, schemas[schema.id]
                        )
                    writer.add_message(
                        channels[channel.id],
                        message.log_time,
                        message.data,
                        message.publish_time,
                        message.sequence,
                    )
                    counts[channel.topic] = counts.get(channel.topic, 0) + 1

                for schema, channel, message in reader.iter_messages():
                    checkpoint()
                    if channel.topic not in allowed:
                        continue
                    stamp = (
                        capture_time(decoded(schema, channel, message, decoder), message)
                        if cfg.normalization and channel.topic not in parameter_topics
                        else message.log_time
                    )
                    if channel.topic in parameter_topics and stamp < span["start_ns"]:
                        carry[channel.topic] = (schema, channel, message)
                    if (
                        span["start_ns"] <= stamp < span["end_ns"]
                        and (
                            not compact_invalid
                            or channel.topic != (cfg.primary_camera or cfg.state_topic)
                            or stamp in kept
                        )
                    ):
                        emit(schema, channel, message)
                    elif (
                        cfg.normalization
                        and channel.topic not in parameter_topics
                        and channel.topic != (cfg.primary_camera or cfg.state_topic)
                    ):
                        tolerance = (
                            150_000_000
                            if "/hand/" in channel.topic or "_hand/" in channel.topic
                            else CAMERA_MAX_AGE_NS
                            if "/depth/" in channel.topic
                            else joint_match_ns
                        )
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
                for stamp, schema, channel, message in (
                    *edge_before.values(),
                    *edge_after.values(),
                ):
                    emit(schema, channel, message)
                    context_messages.append(
                        {
                            "topic": channel.topic,
                            "capture_time_ns": stamp,
                            "log_time_ns": message.log_time,
                            "sequence": message.sequence,
                        }
                    )
                document = {
                    "format": "hc-mcap-selection/2",
                    "span": span,
                    **outcome,
                    "data": selected.package.receipt.data.model_dump(mode="json"),
                    "output": cfg.semantic_output,
                    "parser": provenance["format"],
                    "source_sha256": provenance["selected_mcap"]["source_sha256"],
                    "selected_sha256": file.object.sha256,
                    "annotation_revision": (
                        selected.annotation_file.file.revision
                        if selected.annotation_file
                        else None
                    ),
                    "frame_policy": describe_frame_policy(compact_invalid=compact_invalid),
                    "alignment_context": context_messages,
                }
                writer.add_metadata(
                    "hc.capture.selection", {"document": canonical(document).decode()}
                )
                writer.finish()
            if audit:
                subset = {
                    **audit,
                    "messages": [
                        r
                        for r in audit["messages"]
                        if span["start_ns"]
                        <= r.get("action", r.get("message"))["capture_time_ns"]
                        < span["end_ns"]
                        or any(
                            r["topic"] == c["topic"]
                            and r.get("action", r.get("message"))["log_time_ns"]
                            == c["log_time_ns"]
                            and r.get("action", r.get("message"))["sequence"] == c["sequence"]
                            for c in context_messages
                        )
                    ],
                    "summary_scope": "complete_parent_normalization; messages filtered to exported interval",
                    "export_span": span,
                }
                (part_dir / (target.stem + "-normalization.json")).write_bytes(canonical(subset))
            if compact_invalid:
                frame_map = [
                    {
                        "frame_index": i,
                        "parent_frame_index": row["parent_frame_index"],
                        "source_timestamp_ns": stamp,
                    }
                    for i, (stamp, row) in enumerate(
                        item for item in kept.items() if item[1]["segment"] == span["segment"]
                    )
                ]
                (part_dir / (target.stem + "-frames.json")).write_bytes(canonical(frame_map))
            part_members.append(
                {
                    **document,
                    "path": target.name,
                    "message_counts": counts,
                    "topic_policy": "frozen_scheme_whitelist_normalized",
                }
            )
    return stem_val, part_members


def _convert_one_mcap_episode(
    idx: int,
    selected,
    shard_dir: Path,
    storage,
    checkpoint,
    options: dict,
):
    vid = selected.package.receipt.data.data_version_id
    ep_dir = shard_dir / f"ep-{idx:06d}"
    done_path = shard_dir / f"ep-{idx:06d}.done.json"
    cached = read_episode_checkpoint(done_path, ep_dir, cleanup_dir=ep_dir)
    if (
        cached is not None
        and cached.get("data_version_id") == vid
        and cached.get("options") == options
    ):
        return (
            idx,
            vid,
            cached.get("stem_val"),
            cached["part_members"],
            {f["path"]: f.get("sha256") for f in cached.get("files", []) if f.get("sha256")},
        )

    shutil.rmtree(ep_dir, ignore_errors=True)
    ep_dir.mkdir(parents=True, exist_ok=True)
    try:
        if options["aligned_x1"]:
            stem_val, part_members = _convert_aligned_x1_episode(
                ep_dir,
                selected,
                storage,
                checkpoint,
                compact_invalid=options["compact_invalid"],
                split_annotations=options["split_annotations"],
                committed_rows=options["committed_rows"],
                upload_names=options["upload_names"],
                legacy_sync=options["legacy_sync"],
                normalize_legacy_x1=options["normalize_legacy_x1"],
            )
        else:
            stem_val, part_members = _convert_standard_mcap_episode(
                ep_dir,
                selected,
                storage,
                checkpoint,
                compact_invalid=options["compact_invalid"],
                split_annotations=options["split_annotations"],
                committed_rows=options["committed_rows"],
                upload_names=options["upload_names"],
                legacy_sync=options["legacy_sync"],
                fast_png=options["fast_png"],
            )
        file_entries = _hash_part_files(ep_dir, hash_files=bool(options["hash_files"]))
        write_episode_checkpoint(
            done_path,
            {
                "data_version_id": vid,
                "options": options,
                "stem_val": stem_val,
                "part_members": part_members,
                "files": file_entries,
            },
        )
        touch_workspace_heartbeat(shard_dir.parent.parent)
        return (
            idx,
            vid,
            stem_val,
            part_members,
            {f["path"]: f.get("sha256") for f in file_entries if f.get("sha256")},
        )
    except BaseException:
        shutil.rmtree(ep_dir, ignore_errors=True)
        done_path.unlink(missing_ok=True)
        raise


def _convert_one_mcap_subprocess(spec: dict):
    storage, cache = get_subprocess_runtime(spec["storage_spec"])
    selected = deserialize_collection_source(spec["source"], storage, cache)
    return _convert_one_mcap_episode(
        spec["idx"],
        selected,
        Path(spec["shard_dir"]),
        storage,
        lambda: None,
        spec["options"],
    )


def prebuild_mcap_episodes(
    selections,
    indices,
    *,
    storage,
    work_dir,
    checkpoint=lambda: None,
    compact_invalid=True,
    split_annotations=True,
    committed_rows=False,
    upload_names=False,
    legacy_sync=False,
    fast_png=False,
    hash_files=True,
    aligned_x1=False,
    normalize_legacy_x1=False,
):
    shard_dir = Path(work_dir) / "shards" / "mcap"
    shard_dir.mkdir(parents=True, exist_ok=True)
    options = {
        "compact_invalid": bool(compact_invalid),
        "split_annotations": bool(split_annotations),
        "committed_rows": bool(committed_rows),
        "upload_names": bool(upload_names),
        "legacy_sync": bool(legacy_sync),
        "fast_png": bool(fast_png),
        "hash_files": bool(hash_files),
        "aligned_x1": bool(aligned_x1),
        "normalize_legacy_x1": bool(normalize_legacy_x1),
    }
    items = [(i, selections[i]) for i in indices]
    storage_spec = extract_storage_spec(storage)
    proc_items = (
        [
            {
                "idx": i,
                "source": serialize_collection_source(sel),
                "shard_dir": str(shard_dir),
                "storage_spec": storage_spec,
                "options": options,
            }
            for i, sel in items
        ]
        if storage_spec is not None
        else None
    )
    return run_adaptive_map(
        items,
        thread_fn=lambda pair: _convert_one_mcap_episode(
            pair[0], pair[1], shard_dir, storage, checkpoint, options
        ),
        process_fn=_convert_one_mcap_subprocess if proc_items is not None else None,
        process_items=proc_items,
        cpu_bound=True,
        checkpoint=checkpoint,
        thread_name_prefix="mcap-export",
    )


def write_mcap_collection(
    root,
    selections,
    *,
    storage,
    checkpoint=lambda: None,
    compact_invalid=True,
    split_annotations=True,
    committed_rows=False,
    upload_names=False,
    legacy_sync=False,
    fast_png=False,
    hash_files=True,
    aligned_x1=False,
    normalize_legacy_x1=False,
    work_dir=None,
):
    from .mcap.upload_names import name_members

    root = Path(root)
    root.mkdir(parents=True, exist_ok=False)
    options = {
        "compact_invalid": bool(compact_invalid),
        "split_annotations": bool(split_annotations),
        "committed_rows": bool(committed_rows),
        "upload_names": bool(upload_names),
        "legacy_sync": bool(legacy_sync),
        "fast_png": bool(fast_png),
        "hash_files": bool(hash_files),
        "aligned_x1": bool(aligned_x1),
        "normalize_legacy_x1": bool(normalize_legacy_x1),
    }

    with TemporaryDirectory(dir=root.parent) as temporary:
        shard_dir = (
            Path(work_dir) / "shards" / "mcap"
            if work_dir is not None
            else Path(temporary) / "shards"
        )
        shard_dir.mkdir(parents=True, exist_ok=True)
        items = list(enumerate(selections))
        storage_spec = extract_storage_spec(storage)
        proc_items = (
            [
                {
                    "idx": i,
                    "source": serialize_collection_source(sel),
                    "shard_dir": str(shard_dir),
                    "storage_spec": storage_spec,
                    "options": options,
                }
                for i, sel in items
            ]
            if storage_spec is not None
            else None
        )
        built = run_adaptive_map(
            items,
            thread_fn=lambda pair: _convert_one_mcap_episode(
                pair[0], pair[1], shard_dir, storage, checkpoint, options
            ),
            process_fn=_convert_one_mcap_subprocess if proc_items is not None else None,
            process_items=proc_items,
            cpu_bound=True,
            checkpoint=checkpoint,
            thread_name_prefix="mcap-export",
        )

        members: list[dict] = []
        stems: dict[str, str] = {}
        temp_hash_by_initial_name: dict[str, str] = {}

        for idx, vid, stem_val, part_members, part_hashes in built:
            ep_dir = shard_dir / f"ep-{idx:06d}"
            if upload_names and stem_val is not None:
                stems[vid] = stem_val
            for orig_m in part_members:
                m = dict(orig_m)
                old_name = m["path"]
                old_path = ep_dir / old_name
                target_name = f"episode-{len(members):06d}.mcap"
                target_path = root / target_name
                old_path.rename(target_path)
                if old_name in part_hashes:
                    temp_hash_by_initial_name[target_name] = part_hashes[old_name]
                for suffix in ("-frames.json", "-normalization.json"):
                    sidecar_name = Path(old_name).stem + suffix
                    sidecar = ep_dir / sidecar_name
                    if sidecar.exists():
                        dst_sidecar_name = target_path.stem + suffix
                        sidecar.rename(root / dst_sidecar_name)
                        if sidecar_name in part_hashes:
                            temp_hash_by_initial_name[dst_sidecar_name] = part_hashes[sidecar_name]
                m["path"] = target_name
                m["_initial_path"] = target_name
                members.append(m)
            (shard_dir / f"ep-{idx:06d}.done.json").unlink(missing_ok=True)
            shutil.rmtree(ep_dir, ignore_errors=True)

        if not members:
            raise ValueError("MCAP_NO_SELECTED_FRAMES")
        if upload_names:
            name_members(root, members, stems)

        known_hashes: dict[str, str] = {}
        for m in members:
            init_name = m.pop("_initial_path", None)
            final_rel = m["path"]
            if init_name and init_name in temp_hash_by_initial_name:
                known_hashes[final_rel] = temp_hash_by_initial_name[init_name]
                init_stem = Path(init_name).stem
                final_stem_rel = final_rel[:-5] if final_rel.endswith(".mcap") else final_rel
                for suffix in ("-frames.json", "-normalization.json"):
                    if init_stem + suffix in temp_hash_by_initial_name:
                        known_hashes[final_stem_rel + suffix] = temp_hash_by_initial_name[
                            init_stem + suffix
                        ]

        if aligned_x1:
            return inventory(
                root, members, "hc-mcap-collection/6", hash_files=hash_files, known_hashes=known_hashes
            )
        version = 4 if committed_rows else (3 if compact_invalid else 2)
        if upload_names:
            version = 5
        return inventory(
            root,
            members,
            f"hc-mcap-collection/{version}",
            hash_files=hash_files,
            known_hashes=known_hashes,
        )
