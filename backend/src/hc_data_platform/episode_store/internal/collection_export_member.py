"""Per-member parquet/video rewrite and view selection for collection exports."""

from __future__ import annotations

import json
from contextlib import contextmanager, nullcontext
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from hc_data_platform.data_formats.lerobot_layout import DATA_PATH, VIDEO_PATH

from ..exports.lerobot_language import (
    LANGUAGE_EVENTS,
    LANGUAGE_EVENTS_ARROW_TYPE,
    LANGUAGE_FEATURES,
    LANGUAGE_PERSISTENT,
    LANGUAGE_PERSISTENT_ARROW_TYPE,
    build_persistent_subtasks,
)
from ..exports.lerobot_training import (
    array_2d_to_fixed_size_list,
    extract_body_joint_2d,
    merge_gripper_action_array,
    plan_body_joint_selection,
    plan_gripper_merge,
    sanitize_waist_action_values,
    verify_exported_video_frames,
)
from ..exports.normalized_lerobot import LEGACY_PROCESSOR as LEGACY_SELECTED_PROCESSOR
from ..exports.normalized_lerobot import PREVIOUS_PROCESSOR as PREVIOUS_SELECTED_PROCESSOR
from ..exports.normalized_lerobot import PROCESSOR as SELECTED_PROCESSOR
from ..exports.outcome import selection_outcome
from ..writer import Moments, write_json
from .collection_export_models import (
    ANNOTATION_FEATURES,
    DATA_TEMPLATE,
    _cast_float64_type,
    _cast_table_float64_to_float32,
    prepared,
)


def uses_selected_views(selection, processor):
    if processor not in {SELECTED_PROCESSOR, PREVIOUS_SELECTED_PROCESSOR, LEGACY_SELECTED_PROCESSOR}:
        return False
    return (
        (processor == SELECTED_PROCESSOR and bool(selection.track and selection.track.annotation_ids))
        or processor == LEGACY_SELECTED_PROCESSOR
        or selection.annotation_file is None
        or selection.package.document("meta/info.json").get("hc.capture_contract", {}).get("algorithm") == "capture-structure/v3"
    )


@contextmanager
def collection_views(selection, parent, checkpoint, modalities, processor, *, clean_dataset=False):
    has_approved_exclusions = bool(getattr(selection, "approved_exclusions", ()))
    if clean_dataset:
        if uses_selected_views(selection, processor) or selection.annotation_file is not None or has_approved_exclusions:
            from ..exports.normalized_lerobot import views
            yield views(selection, parent, checkpoint, modalities,
                        compact_invalid=True,
                        split_annotations=False,
                        apply_tag_tasks=False)
        else:
            with prepared(selection, parent, checkpoint, compact_invalid=True) as view:
                yield (view,)
    elif uses_selected_views(selection, processor) or has_approved_exclusions:
        from ..exports.normalized_lerobot import views
        has_annotation = selection.annotation_file is not None
        yield views(selection, parent, checkpoint, modalities,
                    compact_invalid=processor != LEGACY_SELECTED_PROCESSOR or has_approved_exclusions,
                    split_annotations=has_annotation and processor == SELECTED_PROCESSOR,
                    apply_tag_tasks=has_annotation)
    else:
        with prepared(selection, parent, checkpoint, compact_invalid=processor in {SELECTED_PROCESSOR, PREVIOUS_SELECTED_PROCESSOR}) as view:
            yield (view,)


def _write_member(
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
    selected_info_fn=None,
    copy_member_fn=None,
):
    if selected_info_fn is None or copy_member_fn is None:
        raise ValueError("selected_info_fn and copy_member_fn are required")

    parent = selection.package
    data = parent.receipt.data
    source_info, depth, excluded_columns = (
        source_selected
        if source_selected is not None
        else selected_info_fn(
            parent,
            modalities,
            preserve_committed=preserve_committed,
            strip_hc_columns=strip_hc_columns,
            strip_diagnostic_columns=strip_diagnostic_columns,
            cast_float64_to_float32=cast_float64_to_float32,
            clean_dataset=clean_dataset,
            strip_non_training_columns=strip_non_training_columns,
            merge_gripper_into_action=merge_gripper_into_action,
            include_waist=include_waist,
            robot_type=selection.robot_type,
        )
    )
    excluded = depth if modalities == "rgb" else set()
    attachment = f"hc/episodes/{index:06d}"
    local_info = view.document("meta/info.json")
    depth_paths = view.document("hc/modalities.json").get("depth", {})
    members = {e.path: e for e in view.manifest.files}
    if not clean_dataset:
        for entry in view.manifest.files:
            if entry.path.startswith("videos/") or entry.path.startswith("data/"):
                continue
            if entry.path.startswith(("source/", "raw/")) or Path(entry.path).suffix.lower() in {".mcap", ".zip"}:
                continue
            if any(entry.path.startswith(depth_paths[d]["evidence_path"] + "/") for d in excluded):
                continue
            copy_member_fn(root, view, entry, f"{attachment}/{entry.path}", checkpoint)
        for name, document in (("parent_manifest", parent.manifest), ("parent_commit", parent.receipt)):
            write_json(root, f"{attachment}/{name}.json", document.model_dump(mode="json"))
    with view.file("meta/tasks.parquet") as path:
        override_task = (
            selection.task_instruction.strip()
            if clean_dataset and getattr(selection, "task_instruction", None) and selection.task_instruction.strip()
            else None
        )
        task_map = {
            r["task_index"]: tasks.index(override_task or r["task"])
            for r in pq.read_table(path).to_pylist()
        }
    segments = []
    if not clean_dataset:
        if hasattr(view, "segments"):
            segments = [{**s, "episode_index": index, "source_subtask_index": s["subtask_index"],
                         "subtask_index": subtask_offset + s["subtask_index"]} for s in view.segments]
        elif selection.annotation_file is not None and selection.track.annotation_ids:
            with view.file("hc/subtasks.jsonl") as path:
                for line in path.read_bytes().splitlines():
                    original = json.loads(line)
                    segments.append(
                        {
                            **original,
                            "episode_index": index,
                            "source_subtask_index": original["subtask_index"],
                            "subtask_index": subtask_offset + original["subtask_index"],
                        }
                    )
    episode_stats = {key: Moments() for key in numeric}
    state_plan = (
        plan_body_joint_selection(local_info["features"].get("observation.state"), include_waist=include_waist)
        if strip_non_training_columns
        else None
    )
    action_plan = (
        plan_body_joint_selection(local_info["features"].get("action"), include_waist=include_waist)
        if strip_non_training_columns
        else None
    )
    gripper_plan = plan_gripper_merge(local_info["features"]) if merge_gripper_into_action else None
    fps = float(info["fps"])
    data_chunk_index = index // 1000
    data_file_index = index % 1000
    relative_data = DATA_TEMPLATE.format(chunk_index=data_chunk_index, file_index=data_file_index)
    destination = root / relative_data
    if data_writer is None:
        destination.parent.mkdir(parents=True, exist_ok=True)
    seen, used_tasks = 0, set()
    ep_batches: list[pa.Table] = []
    with view.file(DATA_PATH) as path:
        parquet = pq.ParquetFile(path)
        schema_fields = []
        for f in parquet.schema_arrow:
            if (
                f.name in excluded_columns
                or (gripper_plan is not None and f.name in gripper_plan.consumed_features)
                or (strip_hc_columns and f.name.startswith("hc."))
                or (clean_dataset and f.name == "subtask_index")
                or (clean_dataset and annotated and f.name in LANGUAGE_FEATURES)
            ):
                continue
            field_type = _cast_float64_type(f.type) if cast_float64_to_float32 else f.type
            if f.name == "observation.state" and state_plan is not None:
                target_width = int(source_info["features"]["observation.state"]["shape"][0])
                value_type = (
                    field_type.value_type
                    if pa.types.is_fixed_size_list(field_type) or pa.types.is_list(field_type) or pa.types.is_large_list(field_type)
                    else field_type
                )
                field_type = pa.list_(value_type, target_width)
            elif f.name == "action" and (action_plan is not None or gripper_plan is not None):
                merged_width = int(source_info["features"]["action"]["shape"][0])
                value_type = (
                    field_type.value_type
                    if pa.types.is_fixed_size_list(field_type) or pa.types.is_list(field_type) or pa.types.is_large_list(field_type)
                    else field_type
                )
                field_type = pa.list_(value_type, merged_width)
            schema_fields.append(pa.field(f.name, field_type, nullable=f.nullable, metadata=f.metadata))
        schema = pa.schema(schema_fields)
        persistent_rows = []
        if clean_dataset and annotated:
            schema = schema.append(pa.field(LANGUAGE_PERSISTENT, LANGUAGE_PERSISTENT_ARROW_TYPE))
            schema = schema.append(pa.field(LANGUAGE_EVENTS, LANGUAGE_EVENTS_ARROW_TYPE))
            if selection.annotation_file is not None:
                if normalize_timestamps:
                    output_timestamps = [
                        float(np.float32(n / fps)) for n in range(parquet.metadata.num_rows)
                    ]
                else:
                    ts_col = parquet.read(columns=["timestamp"])["timestamp"]
                    if cast_float64_to_float32 and pa.types.is_float64(ts_col.type):
                        output_timestamps = [float(t) for t in ts_col.cast(pa.float32()).to_pylist()]
                    else:
                        output_timestamps = [float(t) for t in ts_col.to_pylist()]
                parent_frame_indices = (
                    [view.frames[n][1]["parent_frame_index"] for n in range(len(output_timestamps))]
                    if hasattr(view, "frames")
                    else list(range(len(output_timestamps)))
                )
                persistent_rows = build_persistent_subtasks(
                    selection, parent_frame_indices, output_timestamps
                )
        elif annotated and selection.annotation_file is None:
            schema = schema.append(pa.field("subtask_index", pa.int64()))
            if not strip_hc_columns:
                schema = schema.append(pa.field("hc.annotation.excluded", pa.bool_()))
        state_waist_stationary = False
        if (
            strip_non_training_columns
            and include_waist
            and action_plan is not None
            and state_plan is not None
            and action_plan.waist_output_indices
            and action_plan.waist_names == state_plan.waist_names
            and "observation.state" in parquet.schema_arrow.names
        ):
            ep_state_col = parquet.read(columns=["observation.state"])["observation.state"]
            ep_state_2d = extract_body_joint_2d(
                pa.table({"observation.state": ep_state_col}),
                "observation.state",
                state_plan,
                np.dtype(np.float64),
            )
            if len(ep_state_2d) > 0:
                ep_state_waist = ep_state_2d[:, list(state_plan.waist_output_indices)]
                finite_rows = np.all(np.isfinite(ep_state_waist), axis=1)
                if np.any(finite_rows):
                    state_waist_stationary = bool(
                        np.all(np.ptp(ep_state_waist[finite_rows], axis=0) < 0.01)
                    )
        with (nullcontext(None) if data_writer is not None else pq.ParquetWriter(destination, schema)) as output:
            for batch in parquet.iter_batches(batch_size=1024):
                checkpoint()
                raw_table = pa.Table.from_batches([batch])
                if clean_dataset and annotated:
                    select_names = [n for n in schema.names if n not in LANGUAGE_FEATURES]
                elif annotated and selection.annotation_file is None:
                    select_names = [n for n in schema.names if n not in ANNOTATION_FEATURES]
                else:
                    select_names = schema.names
                table = raw_table.select(select_names)
                frames = list(range(seen, seen + len(batch)))
                if table["frame_index"].to_pylist() != frames or table[
                    "episode_index"
                ].to_pylist() != [0] * len(batch):
                    raise ValueError("collection source is not an ordered independent Episode")
                replacements = {
                    "index": [offset + n for n in frames],
                    "episode_index": [index] * len(batch),
                    "task_index": [task_map[t] for t in table["task_index"].to_pylist()],
                }
                if normalize_timestamps and "timestamp" in schema.names:
                    replacements["timestamp"] = [float(np.float32(n / fps)) for n in frames]
                if strip_non_training_columns:
                    state_2d = None
                    if "observation.state" in schema.names:
                        st_type = schema.field("observation.state").type
                        if pa.types.is_fixed_size_list(st_type):
                            st_np_dtype = np.dtype(
                                np.float32 if pa.types.is_float32(st_type.value_type) else np.float64
                            )
                            state_2d = extract_body_joint_2d(
                                raw_table, "observation.state", state_plan, st_np_dtype
                            )
                            replacements["observation.state"] = array_2d_to_fixed_size_list(
                                state_2d, st_type, feature_name="observation.state"
                            )
                    if "action" in schema.names:
                        ac_type = schema.field("action").type
                        if pa.types.is_fixed_size_list(ac_type):
                            ac_np_dtype = np.dtype(
                                np.float32 if pa.types.is_float32(ac_type.value_type) else np.float64
                            )
                            action_2d = extract_body_joint_2d(
                                raw_table, "action", action_plan, ac_np_dtype
                            )
                            if (
                                include_waist
                                and action_plan is not None
                                and action_plan.waist_output_indices
                            ):
                                action_2d = sanitize_waist_action_values(
                                    action_2d,
                                    state_2d,
                                    action_plan,
                                    state_plan,
                                    state_waist_stationary=state_waist_stationary,
                                )
                            if gripper_plan is not None:
                                replacements["action"] = merge_gripper_action_array(
                                    raw_table, gripper_plan, ac_type, base_action_2d=action_2d
                                )
                            else:
                                replacements["action"] = array_2d_to_fixed_size_list(
                                    action_2d, ac_type, feature_name="action"
                                )
                        elif gripper_plan is not None:
                            replacements["action"] = merge_gripper_action_array(
                                raw_table, gripper_plan, ac_type
                            )
                elif gripper_plan is not None and "action" in schema.names:
                    replacements["action"] = merge_gripper_action_array(
                        raw_table, gripper_plan, schema.field("action").type
                    )
                used_tasks.update(replacements["task_index"])
                if clean_dataset and annotated:
                    replacements[LANGUAGE_PERSISTENT] = [persistent_rows] * len(batch)
                    replacements[LANGUAGE_EVENTS] = [[]] * len(batch)
                elif annotated:
                    original = (
                        table["subtask_index"].to_pylist()
                        if "subtask_index" in table.column_names
                        else [-1] * len(batch)
                    )
                    if any(s < -1 or s >= len(segments) for s in original):
                        raise ValueError("subtask index differs from selected track")
                    replacements["subtask_index"] = [
                        s + subtask_offset if s >= 0 else -1 for s in original
                    ]
                    if not strip_hc_columns and "hc.annotation.excluded" not in table.column_names:
                        replacements["hc.annotation.excluded"] = [False] * len(batch)
                for key, values in replacements.items():
                    array = (
                        values
                        if isinstance(values, (pa.Array, pa.ChunkedArray))
                        else pa.array(values, type=schema.field(key).type)
                    )
                    table = (
                        table.set_column(table.column_names.index(key), key, array)
                        if key in table.column_names
                        else table.append_column(key, array)
                    )
                if cast_float64_to_float32:
                    table = _cast_table_float64_to_float32(table, schema)
                if output is not None:
                    output.write_table(table)
                else:
                    ep_batches.append(table)
                for key in numeric:
                    values = table[key].to_pylist()
                    validity_cols = ["hc.valid." + key]
                    if gripper_plan is not None and key == "action":
                        validity_cols.extend(
                            "hc.valid." + src for src in sorted(gripper_plan.consumed_features)
                        )
                    present_validity = [c for c in validity_cols if c in raw_table.column_names]
                    if present_validity:
                        masks = [raw_table[c].to_pylist() for c in present_validity]
                        values = [
                            value
                            for value, *flags in zip(values, *masks, strict=True)
                            if all(flags)
                        ]
                    if values:
                        numeric[key].add(values)
                        episode_stats[key].add(values)
                if mapping is not None:
                    mapping.write_table(
                        pa.Table.from_arrays(
                            [
                                table["index"],
                                table["episode_index"],
                                table["frame_index"],
                                pa.array([data.data_version_id] * len(batch)),
                                pa.array([view.frames[n][1]["parent_frame_index"] for n in frames], type=pa.int64()) if hasattr(view, "frames") else table["frame_index"],
                                pa.array([view.frames[n][0] for n in frames], type=pa.int64()) if hasattr(view, "frames") else raw_table["hc.timestamp_ns"],
                            ],
                            schema=mapping.schema,
                        )
                    )
                seen += len(batch)
    if seen != local_info["total_frames"]:
        raise ValueError("collection source frame count differs from its receipt")
    if data_writer is not None:
        ep_table = ep_batches[0] if len(ep_batches) == 1 else pa.concat_tables(ep_batches)
        data_chunk_index, data_file_index, relative_data = data_writer.write_episode(ep_table)
    outcome = selection_outcome(selection)
    episode = {
        **outcome,
        "episode_index": index,
        "tasks": [tasks[t] for t in sorted(used_tasks)],
        "length": seen,
        "data/chunk_index": data_chunk_index,
        "data/file_index": data_file_index,
        "meta/episodes/chunk_index": 0,
        "meta/episodes/file_index": 0,
        "dataset_from_index": offset,
        "dataset_to_index": offset + seen,
    }
    statistics = {
        key: moments.document() for key, moments in episode_stats.items() if moments.count
    }
    source_stats, media = view.document("meta/stats.json"), {}
    for feature in videos:
        original = VIDEO_PATH.format(video_key=feature, chunk_index=0, file_index=0)
        relative = VIDEO_PATH.format(
            video_key=feature, chunk_index=index // 1000, file_index=index % 1000
        )
        entry = members[original]
        copy_member_fn(root, view, entry, relative, checkpoint)
        if normalize_timestamps:
            media_frames = local_info.get("hc.media_frame_count")
            if media_frames is not None and media_frames != seen:
                raise ValueError(
                    f"LEROBOT_VIDEO_FRAME_COUNT_MISMATCH: media={media_frames} parquet={seen}"
                )
            verify_exported_video_frames(root / relative, expected_frames=seen, fps=fps)
        media_info = local_info["features"][feature].get("info", {})
        weight = media_info.get("hc.stats_valid_pixels", seen)
        if feature in source_stats:
            if weight <= 0:
                raise ValueError("media statistics claim measurements without valid pixels")
            statistics[feature] = source_stats[feature]
            videos[feature].append((statistics[feature], weight))
        elif not (
            media_info.get("is_depth_map")
            and media_info.get("hc.stats_status") == "NO_VALID_PIXELS"
            and weight == 0
        ):
            raise ValueError("media statistics are missing without an explicit absence contract")
        media[feature] = {
            "path": relative,
            "source_path": original,
            "sha256": entry.sha256,
            "evidence_path": f"{attachment}/{depth_paths[feature]['evidence_path']}"
            if feature in depth
            else None,
        }
        for key, value in {
            "chunk_index": index // 1000,
            "file_index": index % 1000,
            "from_timestamp": 0.0,
            "to_timestamp": (seen if normalize_timestamps else local_info.get("hc.media_frame_count", seen)) / info["fps"],
        }.items():
            episode[f"videos/{feature}/{key}"] = value
    for feature, values in statistics.items():
        for key, value in values.items():
            episode[f"stats/{feature}/{key}"] = value
    annotation = getattr(view, "annotation", None)
    member = {
        **outcome,
        "episode_index": index,
        "data": data.model_dump(mode="json"),
        "source_manifest_sha256": parent.receipt.manifest_sha256,
        "dataset_from_index": offset,
        "dataset_to_index": offset + seen,
        "data_path": relative_data,
        "attachments_root": attachment,
        "media": media,
        "excluded_depth_features": sorted(excluded),
        "annotation": annotation.subtasks.model_dump(mode="json") if annotation else None,
        "annotation_review": annotation.review.model_dump(mode="json") if annotation else None,
        "camera_mapping": {
            name: feature
            for name, feature in source_info.get("hc.feature_mapping", {}).items()
            if feature in videos
        },
    }
    if hasattr(view, "selection"):
        member["selection"] = view.selection
        member["media_operations"] = view.operations
    return member, episode, segments
