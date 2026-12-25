"""Reassemble immutable independent Episodes without encoding their media again.

This is an export writer, not a primary-store commit or an authorization boundary.
Callers must freeze authorized package/revision selections and queue the work.
"""

from __future__ import annotations

import copy
import hashlib
import queue
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from contextvars import copy_context
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from hc_data_platform.data_formats.depth_evidence import file_hash
from hc_data_platform.data_formats.lerobot_format import make_task_table
from hc_data_platform.data_formats.lerobot_layout import EPISODES_PATH, VIDEO_PATH

from .exports.lerobot_language import LANGUAGE_FEATURES, normalize_clean_video_feature_info
from .exports.lerobot_training import (
    PackedDataWriter,
    apply_body_joint_selection_to_info,
    apply_gripper_merge_to_info,
    is_kept_training_feature,
    is_unresolved_robot_type,
    plan_body_joint_selection,
    plan_gripper_merge,
    resolve_clean_robot_type,
)
from .exports.normalized_lerobot import LEGACY_PROCESSOR as LEGACY_SELECTED_PROCESSOR
from .exports.normalized_lerobot import PREVIOUS_PROCESSOR as PREVIOUS_SELECTED_PROCESSOR
from .exports.normalized_lerobot import PROCESSOR as SELECTED_PROCESSOR
from .internal.collection_export_member import (
    _write_member,
)
from .internal.collection_export_member import (
    collection_views as collection_views,
)
from .internal.collection_export_member import (
    uses_selected_views as uses_selected_views,
)
from .internal.collection_export_models import (
    ANNOTATION_FEATURES as ANNOTATION_FEATURES,
)
from .internal.collection_export_models import (
    DATA_TEMPLATE as DATA_TEMPLATE,
)
from .internal.collection_export_models import (
    DIAGNOSTIC_FEATURES as DIAGNOSTIC_FEATURES,
)
from .internal.collection_export_models import (
    PROCESSOR as PROCESSOR,
)
from .internal.collection_export_models import (
    CollectionIncompatible as CollectionIncompatible,
)
from .internal.collection_export_models import (
    CollectionMetadata as CollectionMetadata,
)
from .internal.collection_export_models import (
    CollectionSource as CollectionSource,
)
from .internal.collection_export_models import (
    LocalDerivative as LocalDerivative,
)
from .internal.collection_export_models import (
    _cast_float64_type as _cast_float64_type,
)
from .internal.collection_export_models import (
    _cast_table_float64_to_float32 as _cast_table_float64_to_float32,
)
from .internal.collection_export_models import (
    _preflight_details as _preflight_details,
)
from .internal.collection_export_models import (
    contract as contract,
)
from .internal.collection_export_models import (
    describe_export_transforms as describe_export_transforms,
)
from .internal.collection_export_models import (
    differing_field as differing_field,
)
from .internal.collection_export_models import (
    pooled_stats as pooled_stats,
)
from .internal.collection_export_models import (
    prepared as prepared,
)
from .models import FileEntry, canonical, digest
from .scope import assert_scope as assert_scope
from .writer import Moments, write_json


def write_collection(
    root,
    selections,
    *,
    modalities,
    checkpoint=lambda: None,
    processor_version=None,
    preserve_committed=False,
    strip_hc_columns=False,
    strip_diagnostic_columns=False,
    clean_dataset=False,
    cast_float64_to_float32=False,
    strip_non_training_columns=False,
    merge_gripper_into_action=False,
    include_waist=True,
    pack_data_files=False,
    normalize_timestamps=False,
    val_split_ratio=None,
    work_dir=None,
):
    """Rebuild indexes, task/subtask tables, metadata, moments and media offsets.

    Selected views compact media and preserve parent frame mappings before
    collection assembly. Legacy frozen plans retain their original behavior.
    """
    if clean_dataset:
        strip_hc_columns = True
        strip_diagnostic_columns = True
    sources, tasks, metadata, selected_by_source = _preflight_details(
        selections,
        modalities,
        processor_version=processor_version,
        preserve_committed=preserve_committed,
        strip_hc_columns=strip_hc_columns,
        strip_diagnostic_columns=strip_diagnostic_columns,
        cast_float64_to_float32=cast_float64_to_float32,
        clean_dataset=clean_dataset,
        strip_non_training_columns=strip_non_training_columns,
        merge_gripper_into_action=merge_gripper_into_action,
        include_waist=include_waist,
        assert_scope_fn=assert_scope,
        selected_info_fn=selected_info,
    )
    split_result = None
    if clean_dataset and val_split_ratio is not None and float(val_split_ratio) > 0.0 and len(sources) >= 2:
        from .exports.val_split import SplitMemberSpec, assign_stratified_val_split

        split_specs = [
            SplitMemberSpec(
                index=idx,
                data_version_id=src.package.receipt.data.data_version_id,
                episode_id=src.package.receipt.data.identity.episode_id,
                sku=getattr(src, "sku_key", None) or src.package.receipt.data.identity.dataset_id,
            )
            for idx, src in enumerate(sources)
        ]
        split_result = assign_stratified_val_split(
            split_specs,
            val_split_ratio=float(val_split_ratio),
        )
        sources = [sources[i] for i in split_result.ordered_indices]

    root = Path(root)
    root.mkdir(parents=True, exist_ok=False)
    info = metadata.info
    annotated = any(s.annotation_file is not None for s in sources)
    if annotated:
        if clean_dataset:
            info["features"].pop("subtask_index", None)
            info["features"].pop("hc.annotation.excluded", None)
            info["features"].update(LANGUAGE_FEATURES)
        else:
            info["features"].update(
                {k: v for k, v in ANNOTATION_FEATURES.items() if not (strip_hc_columns and k.startswith("hc."))}
            )
    elif clean_dataset:
        info["features"].pop("subtask_index", None)
        info["features"].pop("hc.annotation.excluded", None)
    numeric = {
        k: Moments()
        for k, v in info["features"].items()
        if v["dtype"] not in {"video", "string", "language"}
    }
    videos = {k: [] for k, v in info["features"].items() if v["dtype"] == "video"}
    episodes, members, subtask_rows = [], [], []
    offset = subtask_offset = 0
    mapping_schema = pa.schema(
        [
            ("index", pa.int64()),
            ("episode_index", pa.int64()),
            ("frame_index", pa.int64()),
            ("parent_data_version_id", pa.string()),
            ("parent_frame_index", pa.int64()),
            ("parent_timestamp_ns", pa.int64()),
        ]
    )
    if not clean_dataset:
        (root / "hc").mkdir()
        if metadata.normalization is not None:
            info["hc.metadata_normalization"] = "hc/metadata_normalization.json"
            write_json(root, info["hc.metadata_normalization"], metadata.normalization)
    data_writer = (
        PackedDataWriter(
            root,
            data_files_size_in_mb=int(info.get("data_files_size_in_mb", 100) or 100),
            chunks_size=int(info.get("chunks_size", 1000) or 1000),
        )
        if pack_data_files
        else None
    )
    try:
        with (
            nullcontext(None)
            if clean_dataset
            else pq.ParquetWriter(root / "hc/collection_frames.parquet", mapping_schema)
        ) as mapping:
            from .export_concurrency import adaptive_export_workers, run_adaptive_map

            def _tasks_for_source(source):
                override_instr = getattr(source, "task_instruction", None)
                if clean_dataset and isinstance(override_instr, str) and override_instr.strip():
                    return {override_instr.strip()}
                if metadata.processor_version in {SELECTED_PROCESSOR, PREVIOUS_SELECTED_PROCESSOR, LEGACY_SELECTED_PROCESSOR}:
                    from .normalized_export import frame_selection
                    if clean_dataset:
                        if (
                            uses_selected_views(source, metadata.processor_version)
                            or source.annotation_file is not None
                            or bool(getattr(source, "approved_exclusions", ()))
                        ):
                            return {row["task"] for row in frame_selection(
                                source, split_annotations=False, apply_tag_tasks=False
                            ).values()}
                    elif (
                        uses_selected_views(source, metadata.processor_version)
                        or bool(getattr(source, "approved_exclusions", ()))
                    ):
                        return {row["task"] for row in frame_selection(
                            source, split_annotations=metadata.processor_version == SELECTED_PROCESSOR
                        ).values()}
                with source.package.file("meta/tasks.parquet") as path:
                    return {row["task"] for row in pq.read_table(path).to_pylist()}

            if metadata.processor_version in {SELECTED_PROCESSOR, PREVIOUS_SELECTED_PROCESSOR, LEGACY_SELECTED_PROCESSOR} or (
                clean_dataset and any(
                    isinstance(getattr(s, "task_instruction", None), str) and s.task_instruction.strip()
                    for s in sources
                )
            ):
                per_src_tasks = run_adaptive_map(
                    sources,
                    thread_fn=_tasks_for_source,
                    cpu_bound=False,
                    checkpoint=checkpoint,
                    thread_name_prefix="lr-tasks",
                )
                tasks = sorted(set().union(*per_src_tasks)) if per_src_tasks else []
            def append_view(selection, view, source_selected):
                nonlocal offset, subtask_offset
                index = len(members)
                member, episode, segments = write_member(
                    root,
                    index,
                    offset,
                    subtask_offset,
                    selection,
                    view,
                    modalities,
                    tasks,
                    info,
                    numeric,
                    videos,
                    mapping,
                    annotated,
                    checkpoint,
                    preserve_committed,
                    strip_hc_columns,
                    strip_diagnostic_columns=strip_diagnostic_columns,
                    clean_dataset=clean_dataset,
                    cast_float64_to_float32=cast_float64_to_float32,
                    strip_non_training_columns=strip_non_training_columns,
                    merge_gripper_into_action=merge_gripper_into_action,
                    include_waist=include_waist,
                    normalize_timestamps=normalize_timestamps,
                    data_writer=data_writer,
                    source_selected=source_selected,
                )
                calibration_path = f"hc/episodes/{index:06d}/hc/camera_calibration.json"
                if not clean_dataset and selection.camera_calibration is not None:
                    write_json(root, calibration_path, selection.camera_calibration.model_dump(mode="json"))
                    member["camera_calibration"] = calibration_path
                else:
                    member["camera_calibration"] = None
                members.append(member)
                episodes.append(episode)
                subtask_rows.extend(segments)
                offset += episode["length"]
                subtask_offset += len(segments)

            from .export_lerobot_cache import open_cached_or_live_views

            view_cache_dir = (Path(work_dir) / "shards" / "lerobot") if work_dir is not None else None
            max_pool = max(1, min(len(sources), max(adaptive_export_workers(len(sources), cpu_bound=True), 8)))
            if len(sources) <= 1:
                for selection in sources:
                    checkpoint()
                    source_selected = selected_by_source[id(selection)]
                    with open_cached_or_live_views(
                        selection,
                        root.parent,
                        checkpoint,
                        modalities,
                        metadata.processor_version,
                        clean_dataset=clean_dataset,
                        cache_dir=view_cache_dir,
                        views_fn=collection_views,
                    ) as views:
                        for view in views:
                            append_view(selection, view, source_selected)
            else:
                abort = threading.Event()
                slots = {}
                next_submit = 0

                def produce_views(sel, q: queue.Queue):
                    try:
                        with open_cached_or_live_views(
                            sel,
                            root.parent,
                            checkpoint,
                            modalities,
                            metadata.processor_version,
                            clean_dataset=clean_dataset,
                            cache_dir=view_cache_dir,
                            views_fn=collection_views,
                        ) as views:
                            for view in views:
                                if abort.is_set():
                                    return
                                done = threading.Event()
                                q.put((True, view, done))
                                while not done.wait(timeout=0.05):
                                    if abort.is_set():
                                        return
                        q.put((False, None, None))
                    except BaseException as exc:
                        q.put((None, exc, None))

                with ThreadPoolExecutor(max_workers=max_pool, thread_name_prefix="lr-view") as pool:
                    try:
                        for idx, selection in enumerate(sources):
                            checkpoint()
                            while next_submit < len(sources):
                                budget = adaptive_export_workers(
                                    len(sources), inflight=len(slots), cpu_bound=True
                                )
                                if next_submit > idx and len(slots) >= budget:
                                    break
                                q = queue.Queue()
                                fut = pool.submit(copy_context().run, produce_views, sources[next_submit], q)
                                slots[next_submit] = (q, fut)
                                next_submit += 1
                            q, fut = slots.pop(idx)
                            source_selected = selected_by_source[id(selection)]
                            while True:
                                kind, payload, done = q.get()
                                if kind is False:
                                    fut.result()
                                    break
                                if kind is None:
                                    raise payload
                                try:
                                    append_view(selection, payload, source_selected)
                                finally:
                                    done.set()
                    finally:
                        abort.set()
                        for _, fut in slots.values():
                            try:
                                fut.result()
                            except BaseException:
                                pass
    finally:
        if data_writer is not None:
            data_writer.close()
    if not offset:
        raise ValueError("LEROBOT_NO_SELECTED_FRAMES")
    statistics = {key: moments.document() for key, moments in numeric.items() if moments.count}
    for key, items in videos.items():
        if items:
            statistics[key] = pooled_stats(items)
            statistics[key]["count"] = [offset]
        if info["features"][key].get("info", {}).get("is_depth_map"):
            if clean_dataset:
                info["features"][key]["info"].pop("hc.stats_valid_pixels", None)
                info["features"][key]["info"].pop("hc.stats_status", None)
            else:
                info["features"][key]["info"]["hc.stats_valid_pixels"] = sum(w for _, w in items)
                if items:
                    info["features"][key]["info"].pop("hc.stats_status", None)
                else:
                    info["features"][key]["info"]["hc.stats_status"] = "NO_VALID_PIXELS"
    info.update(
        {
            "total_episodes": len(episodes),
            "total_frames": offset,
            "total_tasks": len(tasks),
            "splits": split_result.splits if split_result is not None else {"train": f"0:{len(episodes)}"},
            "data_path": DATA_TEMPLATE,
            "video_path": VIDEO_PATH if videos else None,
            **(
                {}
                if strip_hc_columns
                else {
                    "hc.package_version": metadata.processor_version,
                    "hc.collection": "hc/collection.json",
                    "hc.camera_calibration": "meta/camera_calibration.json",
                }
            ),
        }
    )
    if clean_dataset:
        if isinstance(info.get("fps"), float) and info["fps"].is_integer():
            info["fps"] = int(info["fps"])
        for feature_spec in info["features"].values():
            if feature_spec.get("dtype") == "video":
                normalize_clean_video_feature_info(feature_spec, info["fps"])
                vinfo = feature_spec.get("info", {})
                if isinstance(vinfo.get("video.fps"), float) and vinfo["video.fps"].is_integer():
                    vinfo["video.fps"] = int(vinfo["video.fps"])
        if is_unresolved_robot_type(info.get("robot_type")):
            resolved_types = {
                resolve_clean_robot_type(None, getattr(s, "robot_type", None))
                for s in sources
                if not is_unresolved_robot_type(getattr(s, "robot_type", None))
            }
            if len(resolved_types) == 1:
                info["robot_type"] = next(iter(resolved_types))
            else:
                robot_ids = {
                    resolve_clean_robot_type(None, None, getattr(s.package.manifest.input, "robot_id", None))
                    for s in sources
                    if not is_unresolved_robot_type(getattr(s.package.manifest.input, "robot_id", None))
                }
                info["robot_type"] = next(iter(robot_ids)) if len(robot_ids) == 1 else "unknown"
    if strip_hc_columns:
        for hc_key in [k for k in info if k.startswith("hc.")]:
            info.pop(hc_key, None)
    if not clean_dataset:
        write_json(
            root,
            "meta/camera_calibration.json",
            {
                "format": "hc-collection-camera-calibration/1",
                "episodes": [
                    {
                        "episode_index": index,
                        "path": member["camera_calibration"],
                        "status": "CONFIGURED" if member["camera_calibration"] else "UNCONFIGURED",
                    }
                    for index, member in enumerate(members)
                ],
                "scope": "static parameters; not per-frame observations",
            },
        )
    (root / EPISODES_PATH).parent.mkdir(parents=True, exist_ok=True)
    # Arrow otherwise infers only the first row's keys, losing later measured
    # statistics when the first Episode has no valid depth. Null means absent.
    columns = dict.fromkeys(key for episode in episodes for key in episode)
    pq.write_table(
        pa.Table.from_pylist([{key: episode.get(key) for key in columns} for episode in episodes]),
        root / EPISODES_PATH,
    )
    pq.write_table(make_task_table(tasks), root / "meta/tasks.parquet")
    if subtask_rows and not clean_dataset:
        (root / "hc/subtasks.jsonl").write_bytes(
            b"".join(canonical(r) + b"\n" for r in subtask_rows)
        )
    documents = {
        "meta/info.json": info,
        "meta/stats.json": statistics,
    }
    if split_result is not None:
        n_train = len(split_result.train_indices)
        train_ep_indices = list(range(n_train))
        val_ep_indices = list(range(n_train, len(sources)))
        documents["meta/split_manifest.json"] = {
            "format": "hc-episode-split/1",
            "val_split_ratio": float(val_split_ratio),
            "train_count": n_train,
            "val_count": len(split_result.val_indices),
            "splits": split_result.splits,
            "train_episode_indices": train_ep_indices,
            "val_episode_indices": val_ep_indices,
            "lerobot_train_episodes_arg": f"--dataset.episodes=[{','.join(str(i) for i in train_ep_indices)}]",
            "lerobot_exclude_val_episodes_arg": (
                f"--dataset.exclude_episodes=[{','.join(str(i) for i in val_ep_indices)}]"
                if val_ep_indices
                else None
            ),
            "lerobot_train_note": (
                "LeRobot 0.7.2 lerobot-train loads all episodes by default and ignores "
                "meta/info.json['splits']. Pass --dataset.episodes from train_episode_indices "
                "(or --dataset.exclude_episodes from val_episode_indices) to exclude held-out val episodes."
            ),
            "per_sku": list(split_result.per_sku),
            "episodes": [
                {
                    "episode_index": idx,
                    "data_version_id": src.package.receipt.data.data_version_id,
                    "episode_id": src.package.receipt.data.identity.episode_id,
                    "sku": getattr(src, "sku_key", None) or src.package.receipt.data.identity.dataset_id,
                    "split": split_result.episode_splits.get(
                        src.package.receipt.data.data_version_id, "train"
                    ),
                }
                for idx, src in enumerate(sources)
            ],
        }
    export_transforms = describe_export_transforms(
        strip_hc_columns=strip_hc_columns,
        strip_diagnostic_columns=strip_diagnostic_columns,
        clean_dataset=clean_dataset,
        cast_float64_to_float32=cast_float64_to_float32,
        compact_invalid=metadata.processor_version != LEGACY_SELECTED_PROCESSOR,
        strip_non_training_columns=strip_non_training_columns,
        merge_gripper_into_action=merge_gripper_into_action,
        include_waist=include_waist,
        pack_data_files=pack_data_files,
        normalize_timestamps=normalize_timestamps,
    )
    if not clean_dataset:
        documents["hc/collection.json"] = {
            "format": metadata.processor_version,
            "members": members,
            "modalities": modalities,
            "is_reassembled_collection": True,
            "source_frames": "hc/collection_frames.parquet",
            "subtask_index_scope": "collection" if annotated else None,
            "media_policy": "committed_frame_selection" if metadata.processor_version in {SELECTED_PROCESSOR, PREVIOUS_SELECTED_PROCESSOR, LEGACY_SELECTED_PROCESSOR} else "verified_byte_copy",
            "transcoded": any(op["transcoded"] for member in members for op in member.get("media_operations", [])),
            "requantized": False,
            "model_depth_training_support": "NOT_VALIDATED",
            "export_transforms": export_transforms,
        }
    for path, document in documents.items():
        write_json(root, path, document)
    manifest = {
        "format": metadata.processor_version,
        "reader_version": "lerobot/0.7.1" if clean_dataset else "lerobot/0.6.1",
        "modalities": modalities,
        "members": members,
        "total_frames": offset,
        "export_transforms": export_transforms,
        "files": [
            FileEntry(
                path=p.relative_to(root).as_posix(),
                size=p.stat().st_size,
                sha256=file_hash(p),
                media_type="application/octet-stream",
            ).model_dump(mode="json")
            for p in sorted(root.rglob("*"))
            if p.is_file()
        ],
    }
    if not clean_dataset:
        write_json(root, "hc/collection_manifest.json", manifest)
    return manifest, digest(manifest)


def selected_info(
    package,
    modalities,
    *,
    preserve_committed=False,
    strip_hc_columns=False,
    strip_diagnostic_columns=False,
    cast_float64_to_float32=False,
    clean_dataset=False,
    strip_non_training_columns=False,
    merge_gripper_into_action=False,
    include_waist=True,
    robot_type=None,
):
    info = copy.deepcopy(package.document("meta/info.json"))
    if info["codebase_version"] != "v3.0" or info["total_episodes"] != 1:
        raise CollectionIncompatible("independent LeRobot v3 package layout")
    depth = {
        key for key, value in info["features"].items() if value.get("info", {}).get("is_depth_map")
    }
    excluded = depth if modalities == "rgb" else set()
    state_plan = (
        plan_body_joint_selection(info["features"].get("observation.state"), include_waist=include_waist)
        if strip_non_training_columns
        else None
    )
    action_plan = (
        plan_body_joint_selection(info["features"].get("action"), include_waist=include_waist)
        if strip_non_training_columns
        else None
    )
    if state_plan is not None:
        apply_body_joint_selection_to_info(info["features"], "observation.state", state_plan)
    if action_plan is not None:
        apply_body_joint_selection_to_info(info["features"], "action", action_plan)
    gripper_plan = plan_gripper_merge(info["features"]) if merge_gripper_into_action else None
    # HC columns for excluded streams cannot masquerade as selected modalities.
    excluded_columns = {
        key
        for key in info["features"]
        if key in excluded
        or any(key.startswith("hc.") and key.endswith("." + d) for d in excluded)
        or (strip_hc_columns and key.startswith("hc."))
        or (strip_diagnostic_columns and key in DIAGNOSTIC_FEATURES)
        or (
            strip_non_training_columns
            and not is_kept_training_feature(
                key, include_hand_actions=not merge_gripper_into_action
            )
        )
    }
    declaration = info.get("hc.capture_contract", {}).get("features")
    if declaration and not preserve_committed:
        bookkeeping = {"index", "frame_index", "episode_index", "task_index", "timestamp",
                       "hc.timestamp_ns", "hc.sample_valid", "hc.action_source_origins",
                       "subtask_index", "hc.annotation.excluded"}
        allowed = set(declaration) | bookkeeping
        for key in info["features"]:
            if key.startswith("hc.") and any(key.endswith("." + name) for name in declaration):
                allowed.add(key)
        excluded_columns.update(set(info["features"]) - allowed)
    for key in excluded_columns:
        info["features"].pop(key, None)
    if gripper_plan is not None:
        apply_gripper_merge_to_info(info["features"], gripper_plan)
        excluded_columns.update(gripper_plan.consumed_features)
    if cast_float64_to_float32:
        for spec in info["features"].values():
            if spec.get("dtype") == "float64":
                spec["dtype"] = "float32"
    if clean_dataset:
        if isinstance(info.get("fps"), float) and info["fps"].is_integer():
            info["fps"] = int(info["fps"])
        for spec in info["features"].values():
            if spec.get("dtype") == "video":
                normalize_clean_video_feature_info(spec, info["fps"])
                vinfo = spec.get("info", {})
                if isinstance(vinfo.get("video.fps"), float) and vinfo["video.fps"].is_integer():
                    vinfo["video.fps"] = int(vinfo["video.fps"])
        info["robot_type"] = resolve_clean_robot_type(
            info.get("robot_type"),
            robot_type,
            getattr(package.manifest.input, "robot_id", None),
        )
    for key in ("hc.feature_mapping", "hc.structured_features", "hc.source_shapes"):
        info[key] = {
            k: v
            for k, v in info.get(key, {}).items()
            if (v if key == "hc.feature_mapping" else k) not in excluded
        }
    return info, depth, excluded_columns


def copy_member(root, view, entry, relative, checkpoint):
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    checksum = hashlib.sha256()
    written = 0
    with view.file(entry.path) as origin, origin.open("rb") as source, target.open("xb") as output:
        for block in iter(lambda: source.read(1024**2), b""):
            checkpoint()
            written += len(block)
            checksum.update(block)
            output.write(block)
    if written != entry.size or checksum.hexdigest() != entry.sha256:
        raise ValueError("copied collection member differs from its frozen inventory")


def preflight(
    selections,
    modalities,
    *,
    processor_version=None,
    preserve_committed=False,
    strip_hc_columns=False,
    strip_diagnostic_columns=False,
    cast_float64_to_float32=False,
    clean_dataset=False,
    strip_non_training_columns=False,
    merge_gripper_into_action=False,
    include_waist=True,
    preselected=None,
):
    sources, tasks, metadata, _ = _preflight_details(
        selections,
        modalities,
        processor_version=processor_version,
        preserve_committed=preserve_committed,
        strip_hc_columns=strip_hc_columns,
        strip_diagnostic_columns=strip_diagnostic_columns,
        cast_float64_to_float32=cast_float64_to_float32,
        clean_dataset=clean_dataset,
        strip_non_training_columns=strip_non_training_columns,
        merge_gripper_into_action=merge_gripper_into_action,
        include_waist=include_waist,
        preselected=preselected,
        assert_scope_fn=assert_scope,
        selected_info_fn=selected_info,
    )
    return sources, tasks, metadata


def write_member(
    root,
    index,
    offset,
    subtask_offset,
    selection,
    view,
    modalities,
    tasks,
    info,
    numeric,
    videos,
    mapping,
    annotated,
    checkpoint,
    preserve_committed,
    strip_hc_columns=False,
    *,
    strip_diagnostic_columns=False,
    clean_dataset=False,
    cast_float64_to_float32=False,
    strip_non_training_columns=False,
    merge_gripper_into_action=False,
    include_waist=True,
    normalize_timestamps=False,
    data_writer=None,
    source_selected=None,
):
    return _write_member(
        root,
        index,
        offset,
        subtask_offset,
        selection,
        view,
        modalities,
        tasks,
        info,
        numeric,
        videos,
        mapping,
        annotated,
        checkpoint,
        preserve_committed,
        strip_hc_columns,
        strip_diagnostic_columns=strip_diagnostic_columns,
        clean_dataset=clean_dataset,
        cast_float64_to_float32=cast_float64_to_float32,
        strip_non_training_columns=strip_non_training_columns,
        merge_gripper_into_action=merge_gripper_into_action,
        include_waist=include_waist,
        normalize_timestamps=normalize_timestamps,
        data_writer=data_writer,
        source_selected=source_selected,
        selected_info_fn=selected_info,
        copy_member_fn=copy_member,
    )
