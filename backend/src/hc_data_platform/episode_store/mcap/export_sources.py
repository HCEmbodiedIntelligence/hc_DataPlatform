"""Frozen selected MCAP source lookup, parent-frame selection, and X1 action/anchor helpers."""

from __future__ import annotations

import hashlib
import json

import pyarrow.parquet as pq

from hc_data_platform.data_formats.baselines import DEFAULT_ANCHOR_CAMERA
from hc_data_platform.data_formats.lerobot_layout import DATA_PATH

from ..errors import failure
from ..holobrain.schema import resolve_holobrain_spec
from ..native_plan import NativeFile
from ..selected_cache import selected_reference
from ..x1_aligned import _package_has_file, original_mcap_fallback, unaligned_provenance

DEFAULT_STATE_TOPIC = "/observation/joint_states"


def selected_source(package, *, holobrain=False, storage=None):
    source = package.document("hc/source.json")
    provenance = source.get("mcap", {})
    selection = provenance.get("selected_mcap", {})
    entries = source.get("inventory", [])
    found = [e for e in entries if e.get("relative_path") == selection.get("path")]
    if not found and selection.get("retention") == "rebuild-on-demand/v1":
        found = [selected_reference(provenance).model_dump(mode="json")]
    if len(found) != 1 or found[0]["object"]["sha256"] != selection.get("sha256"):
        fallback = original_mcap_fallback(package, storage)
        if fallback is not None:
            orig_file, _, _ = fallback
            return orig_file, unaligned_provenance(orig_file)
        raise failure("MCAP_SELECTION_REQUIRED", "请按所选方案重处理原件后再导出。", 422)
    if holobrain:
        cfg = provenance.get("config") or {}
        normalization = cfg.get("normalization")
        fields = (cfg.get("semantic_output") or {}).get("features", {})
        meta_keys = set(cfg.get("metadata_sources") or {})
        if normalization is not None:
            camera_mode = normalization.get("camera_mode")
            if camera_mode not in {"calibrated", "legacy_reference"}:
                raise ValueError(
                    "HOLOBRAIN_CALIBRATED_EVIDENCE_REQUIRED: "
                    "dynamic camera pose and RGB-depth registration are unverified"
                )
            missing = {
                "observation.state",
                "action",
                "action.hand.right",
                "action.hand.left",
                "observation.images.head",
                "observation.images.head_depth",
            } - set(fields)
            required_meta = {"head.camera_info", "head.extrinsics"}
            if camera_mode == "legacy_reference" and "head.calibration" in meta_keys:
                required_meta = {"head.calibration", "head.extrinsics"}
            missing |= required_meta - meta_keys
            if missing or selection.get("format") != "hc-selected-mcap/2":
                raise ValueError(
                    f"HOLOBRAIN_DEPENDENCIES_REQUIRED: {sorted(missing)}; "
                    "requires normalized 17-axis source"
                )
        else:
            spec = resolve_holobrain_spec(cfg)
            missing = set()
            if fields:
                missing |= {"observation.state", "action"} - set(fields)
                anchor_cam = spec.anchor_camera
                missing |= {
                    f"observation.images.{anchor_cam}",
                    f"observation.images.{anchor_cam}_depth",
                } - set(fields)
                for side in ("right", "left"):
                    if (
                        f"action.hand.{side}" in (cfg.get("numeric_sources") or {})
                        and f"action.hand.{side}" not in fields
                    ):
                        missing.add(f"action.hand.{side}")
            anchor_specs = spec.camera_specs[spec.anchor_camera]
            meta_values = set((cfg.get("metadata_sources") or {}).values())
            for meta_role in ("camera_info", "extrinsics"):
                if anchor_specs[meta_role] not in meta_values:
                    missing.add(f"{spec.anchor_camera}.{meta_role}")
            if missing or selection.get("format") not in {
                "hc-selected-mcap/1",
                "hc-selected-mcap/2",
            }:
                raise ValueError(
                    f"HOLOBRAIN_DEPENDENCIES_REQUIRED: {sorted(missing)}; "
                    "requires schema-compatible calibrated RGB-D source"
                )
    return NativeFile.model_validate(found[0]), provenance


def frame_selection(selection, *, compact_invalid=False, split_annotations=True, apply_tag_tasks=True):
    """Select source frames, optionally keeping a task across invalid samples."""
    package = selection.package
    with package.file(DATA_PATH) as path:
        parquet = pq.ParquetFile(path)
        fields = (
            "source.timestamp_ns",
            "hc.timestamp_ns",
            "timestamp",
            "hc.sample_valid",
            "task_index",
            "hc.annotation.excluded",
        )
        table = parquet.read(columns=[c for c in fields if c in parquet.schema_arrow.names])
    if "source.timestamp_ns" in table.column_names:
        stamps = table["source.timestamp_ns"].to_pylist()
        stamps = [s[0] if isinstance(s, list) else s for s in stamps]
    elif "hc.timestamp_ns" in table.column_names:
        stamps = table["hc.timestamp_ns"].to_pylist()
    elif "timestamp" in table.column_names:
        stamps = [round(float(t) * 1_000_000_000) for t in table["timestamp"].to_pylist()]
    else:
        raise ValueError("EXPORT_SOURCE_FRAME_MAP_REQUIRED: missing timestamp column")
    valid = (
        table["hc.sample_valid"].to_pylist()
        if "hc.sample_valid" in table.column_names
        else [True] * len(stamps)
    )
    available_stamps = [t for t, ok in zip(stamps, valid, strict=True) if ok]
    if any(type(t) is not int for t in available_stamps) or any(
        a >= b for a, b in zip(available_stamps, available_stamps[1:], strict=False)
    ):
        raise ValueError(
            "EXPORT_SOURCE_FRAME_MAP_REQUIRED: acquisition timestamps must increase"
        )
    with package.file("meta/tasks.parquet") as path:
        tasks = {r["task_index"]: r["task"] for r in pq.read_table(path).to_pylist()}
    task_indexes = table["task_index"].to_pylist()
    labels, annotation_segments = {}, {}
    selected_only = bool(
        apply_tag_tasks and split_annotations and selection.track and selection.track.annotation_ids
    )
    excluded = (
        {i for i, value in enumerate(table["hc.annotation.excluded"].to_pylist()) if value}
        if "hc.annotation.excluded" in table.column_names
        else set()
    )
    if selection.annotation_file is not None:
        from hc_data_platform.annotation.subtasks import SubtaskProjection, verify_snapshot

        if (
            hashlib.sha256(selection.annotation_file.content).hexdigest()
            != selection.annotation_file.file.content_sha256
        ):
            raise ValueError("EXPORT_ANNOTATION_HASH_MISMATCH")
        annotation = json.loads(selection.annotation_file.content)
        if apply_tag_tasks:
            projection = SubtaskProjection.freeze(
                annotation,
                package.receipt.data,
                selection.annotation_file.file.content_sha256,
                selection.track,
            )
            for tag_index, segment in enumerate(projection.segments):
                for index in range(segment.start_step, segment.end_step):
                    labels[index] = segment.label or segment.tag_id
                    annotation_segments[index] = (tag_index, segment.annotation_id)
        else:
            verify_snapshot(annotation, package.receipt.data)
        for span in annotation["effective_exclusions"]:
            if not 0 <= span["start_step"] < span["end_step"] <= len(stamps):
                raise ValueError("annotation exclusion outside parent")
            excluded.update(range(span["start_step"], span["end_step"]))
    for start_step, end_step in getattr(selection, "approved_exclusions", ()):
        if not 0 <= start_step < end_step <= len(stamps):
            raise ValueError("approved exclusion outside parent")
        excluded.update(range(start_step, end_step))
    result, segment_id, last = {}, -1, None
    source = package.document("hc/source.json")
    end = int(source.get("mcap", {}).get("source_origin_ns", 0)) + int(
        source.get("end_offset_ns", 0)
    )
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
        result[stamp] = {
            "parent_frame_index": index,
            "task": task,
            "segment": annotation_segments[index][0] if selected_only else segment_id,
            "end_ns": next_stamp if type(next_stamp) is int and next_stamp > stamp else stamp + 1,
        }
        if selected_only:
            result[stamp]["annotation_id"] = annotation_segments[index][1]
        last = (task, index)
    if not result:
        raise ValueError("EXPORT_NO_SELECTED_FRAMES: all frames were excluded")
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


def committed_action_labels(package, frames, *, state_topic=DEFAULT_STATE_TOPIC):
    """Recover only selected, state-derived action labels from this immutable Episode."""
    if not _package_has_file(package, DATA_PATH):
        return {}
    with package.file(DATA_PATH) as path:
        parquet = pq.ParquetFile(path)
        origin_column = "hc.action_source_origins"
        if origin_column not in parquet.schema_arrow.names:
            return {}
        origins = parquet.read(columns=[origin_column])[origin_column].to_pylist()
        fills = {}
        for stamp, frame in frames.items():
            index = frame["parent_frame_index"]
            origin = json.loads(origins[index]) if origins[index] else {}
            if origin.get("origin") in {"next_frame_state", "terminal_state"}:
                fills[stamp] = (index, origin)
        if not fills:
            return {}
        table = parquet.read(columns=["action", "hc.valid.action", "hc.axis_validity.action"])

    names = package.document("meta/info.json")["features"]["action"]["names"]
    labels = {}
    for stamp, (index, origin) in fills.items():
        if (
            not table["hc.valid.action"][index].as_py()
            or origin.get("source_topic") != state_topic
            or type(origin.get("source_timestamp_ns")) is not int
        ):
            raise ValueError("HOLOBRAIN_INVALID_COMMITTED_ACTION")
        mask = json.loads(table["hc.axis_validity.action"][index].as_py())
        positions = table["action"][index].as_py()
        valid = [
            (name, value) for name, value, ok in zip(names, positions, mask, strict=True) if ok
        ]
        sample = {"name": [name for name, _ in valid], "position": [value for _, value in valid]}
        labels[stamp] = (sample, {**origin, "capture_time_ns": origin["source_timestamp_ns"]})
    return labels


def replay_anchors(package, frames, *, anchor_camera=DEFAULT_ANCHOR_CAMERA):
    """Recover the selected camera exposure for each committed replay tick."""
    anchors, selected_ticks = [], set()
    with package.file("hc/recording/source_frames.jsonl") as path, path.open("rb") as stream:
        for line in stream:
            row = json.loads(line)["row"]
            tick = row["target_time_ns"]
            rgb = row["camera_timing"][anchor_camera]
            arrival, source = rgb["arrival_time_ns"], rgb["source_timestamp_ns"]
            if type(tick) is not int or (anchors and tick <= anchors[-1][0]):
                raise ValueError("HOLOBRAIN_REPLAY_TICK_ORDER_INVALID")
            if type(arrival) is not int or type(source) is not int:
                if tick in frames:
                    raise ValueError("HOLOBRAIN_REPLAY_CAMERA_EVIDENCE_INVALID")
                continue
            anchors.append((tick, arrival, source))
            if tick in frames:
                selected_ticks.add(tick)
    if len(selected_ticks) != len(frames):
        raise ValueError("HOLOBRAIN_REPLAY_CAMERA_EVIDENCE_MISSING")
    return anchors

