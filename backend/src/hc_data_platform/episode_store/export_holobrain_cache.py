"""Adaptive parallel episode preparation and checkpoint cache for HoloBrain exports."""

from __future__ import annotations

import json
import pickle
import shutil
from pathlib import Path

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
from .mcap.export_sources import committed_action_labels
from .mcap.export_sources import selected_source as selected_source
from .native_sources import resolve_mcap_source_and_frames


def prepare_one_holobrain_source(
    idx: int,
    selected,
    shard_dir: Path,
    storage,
    checkpoint,
    options: dict,
    *,
    state_topic: str,
) -> Path:
    vid = selected.package.receipt.data.data_version_id
    ep_dir = shard_dir / f"ep-{idx:06d}"
    done_path = shard_dir / f"ep-{idx:06d}.done.json"
    if read_episode_checkpoint(done_path, ep_dir, cleanup_dir=ep_dir) is not None:
        cached = json.loads(done_path.read_bytes())
        if cached.get("data_version_id") == vid and cached.get("options") == options:
            return ep_dir

    shutil.rmtree(ep_dir, ignore_errors=True)
    ep_dir.mkdir(parents=True, exist_ok=True)
    try:
        outcome = selection_outcome(selected)
        resolved = resolve_mcap_source_and_frames(
            selected,
            storage,
            str(ep_dir),
            checkpoint,
            compact_invalid=options["compact_invalid"],
            split_annotations=options["split_annotations"],
            require_holobrain=True,
            validate_holobrain_source=selected_source,
        )
        identity = {**selected.package.receipt.data.model_dump(mode="json"), **outcome}
        if selected.annotation_file is not None:
            identity.update(
                annotation_revision=selected.annotation_file.file.revision,
                annotation_file_sha256=selected.annotation_file.file.content_sha256,
                subtask_track=selected.track.model_dump(mode="json"),
            )
        src_path = Path(resolved.path)
        local_mcap = ep_dir / "source.mcap"
        if src_path.resolve() != local_mcap.resolve():
            shutil.copyfile(src_path, local_mcap)
        audit_name = None
        if resolved.audit_path is not None and Path(resolved.audit_path).is_file():
            audit_name = "normalization.json"
            dst_audit = ep_dir / audit_name
            if Path(resolved.audit_path).resolve() != dst_audit.resolve():
                shutil.copyfile(resolved.audit_path, dst_audit)
        meta = {
            **outcome,
            "path": str(local_mcap),
            "audit_path": str(ep_dir / audit_name) if audit_name else None,
            "provenance": resolved.provenance,
            "frames": resolved.frames,
            "replay_anchors": resolved.replay_anchors,
            "action_labels": committed_action_labels(
                selected.package,
                resolved.frames,
                state_topic=(resolved.provenance.get("config") or {}).get("state_topic") or state_topic,
            ) if options["use_committed_actions"] else {},
            "identity": identity,
        }
        meta_path = ep_dir / "meta.pkl"
        meta_path.write_bytes(pickle.dumps(meta, protocol=pickle.HIGHEST_PROTOCOL))
        files = [
            {"path": "source.mcap", "size": local_mcap.stat().st_size},
            {"path": "meta.pkl", "size": meta_path.stat().st_size},
        ]
        if audit_name:
            files.append({"path": audit_name, "size": (ep_dir / audit_name).stat().st_size})
        write_episode_checkpoint(
            done_path,
            {"data_version_id": vid, "options": options, "files": files},
        )
        touch_workspace_heartbeat(shard_dir.parent.parent)
        return ep_dir
    except BaseException:
        shutil.rmtree(ep_dir, ignore_errors=True)
        done_path.unlink(missing_ok=True)
        raise


def _prepare_one_holobrain_subprocess(spec: dict) -> str:
    storage, cache = get_subprocess_runtime(spec["storage_spec"])
    selected = deserialize_collection_source(spec["source"], storage, cache)
    return str(
        prepare_one_holobrain_source(
            spec["idx"],
            selected,
            Path(spec["shard_dir"]),
            storage,
            lambda: None,
            spec["options"],
            state_topic=spec["state_topic"],
        )
    )


def prepare_holobrain_shard(
    selections,
    indices,
    *,
    storage,
    shard_dir: Path,
    checkpoint=lambda: None,
    compact_invalid: bool = True,
    split_annotations: bool = True,
    use_committed_actions: bool = False,
    state_topic: str = "/observation/joint_states",
) -> list[Path]:
    shard_dir.mkdir(parents=True, exist_ok=True)
    options = {
        "compact_invalid": bool(compact_invalid),
        "split_annotations": bool(split_annotations),
        "use_committed_actions": bool(use_committed_actions),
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
                "state_topic": state_topic,
            }
            for i, sel in items
        ]
        if storage_spec is not None
        else None
    )
    return run_adaptive_map(
        items,
        thread_fn=lambda pair: prepare_one_holobrain_source(
            pair[0], pair[1], shard_dir, storage, checkpoint, options, state_topic=state_topic
        ),
        process_fn=_prepare_one_holobrain_subprocess if proc_items is not None else None,
        process_items=proc_items,
        cpu_bound=True,
        checkpoint=checkpoint,
        thread_name_prefix="hb-shard",
    )


def prebuild_holobrain_episodes(
    selections,
    indices,
    *,
    storage,
    work_dir,
    checkpoint=lambda: None,
    compact_invalid: bool = True,
    split_annotations: bool = True,
    use_committed_actions: bool = False,
    state_topic: str = "/observation/joint_states",
) -> None:
    prepare_holobrain_shard(
        selections,
        indices,
        storage=storage,
        shard_dir=Path(work_dir) / "shards" / "holobrain",
        checkpoint=checkpoint,
        compact_invalid=compact_invalid,
        split_annotations=split_annotations,
        use_committed_actions=use_committed_actions,
        state_topic=state_topic,
    )
