"""Full readback validation of the versioned HoloBrain training package."""

import hashlib
import json
from collections import Counter
from pathlib import Path

import numpy as np
import pyarrow as pa

from .holobrain_schema import JOINT_LAYOUTS, camera_columns, features_for, profile_name, schema


def validate(root, checkpoint=lambda: None, *, trust_decoded_images: bool = False):
    import duckdb

    from .holobrain_schema import image_bytes

    root = Path(root)
    state = json.loads((root / "state.json").read_bytes())
    info = json.loads((root / "dataset_info.json").read_bytes())
    conversion = json.loads((root / "conversion_report.json").read_bytes())
    reference_report = set(conversion) == {"episode_count", "episodes", "total_frames"}
    config_name = info.get("config_name")
    if not isinstance(config_name, str) or not config_name:
        raise ValueError("HOLOBRAIN_METADATA_MISMATCH")
    profile = profile_name(config_name)

    features = info.get("features") or {}
    cam_cols = [
        key for key, spec in features.items()
        if isinstance(spec, dict) and spec.get("_type") == "BatchCameraDataEncodedFeature"
    ]
    active_cameras = tuple(col for col in cam_cols if not col.endswith("_depth"))
    if not active_cameras or cam_cols != camera_columns(active_cameras):
        raise ValueError("HOLOBRAIN_METADATA_MISMATCH")

    if (state["robo_orchard_state"]["dataset_format_version"] != "0.1.0"
            or features != features_for(active_cameras)
            or (not reference_report and conversion["target_profile"] != profile)):
        raise ValueError("HOLOBRAIN_METADATA_MISMATCH")

    expected_schema = schema(active_cameras)
    counts, starts, lengths = Counter(), {}, []
    source_positions = {}
    total = 0
    db = duckdb.connect(str(root / "meta_db.duckdb"), read_only=True)
    try:
        ep_info_row = db.execute('SELECT info FROM episode ORDER BY "index" LIMIT 1').fetchone()
        ep_info = json.loads(ep_info_row[0]) if ep_info_row and ep_info_row[0] else {}
        if "joint_names" in conversion:
            joint_names = list(conversion["joint_names"])
        elif "joint_names" in ep_info:
            joint_names = list(ep_info["joint_names"])
        elif config_name in JOINT_LAYOUTS:
            joint_names = list(JOINT_LAYOUTS[config_name])
        else:
            raise ValueError("HOLOBRAIN_METADATA_MISMATCH")
        if (
            not joint_names
            or any(not isinstance(n, str) or not n for n in joint_names)
            or len(set(joint_names)) != len(joint_names)
            or config_name != f"{len(joint_names)}dof"
        ):
            raise ValueError("HOLOBRAIN_METADATA_MISMATCH")
        width = len(joint_names)

        if "hand_proxy_indices" in conversion:
            raw_hand_indices = conversion["hand_proxy_indices"]
        elif "hand_proxy_indices" in ep_info:
            raw_hand_indices = ep_info["hand_proxy_indices"]
        elif config_name in JOINT_LAYOUTS:
            raw_hand_indices = (7, 15)
        else:
            raw_hand_indices = ()
        hand_proxy_indices = tuple(raw_hand_indices)
        if any(type(idx) is not int or idx < 0 or idx >= width for idx in hand_proxy_indices):
            raise ValueError("HOLOBRAIN_METADATA_MISMATCH")

        anchor_camera = conversion.get("anchor_camera") or ep_info.get("anchor_camera") or active_cameras[0]
        if anchor_camera not in active_cameras:
            raise ValueError("HOLOBRAIN_METADATA_MISMATCH")
        tasks = {r[0] for r in db.execute('SELECT "index" FROM task').fetchall()}
        instructions = {r[0] for r in db.execute('SELECT "index" FROM instruction').fetchall()}
        with (root / "alignment_provenance.jsonl").open() as traces:
            for entry in state["_data_files"]:
                shard_count = 0
                with pa.memory_map(str(root / entry["filename"]), "r") as stream:
                    reader = pa.ipc.open_stream(stream)
                    if not reader.schema.equals(expected_schema, check_metadata=True):
                        raise ValueError("HOLOBRAIN_ARROW_SCHEMA_MISMATCH")
                    for batch in reader:
                        for row in batch.to_pylist():
                            checkpoint()
                            trace = json.loads(next(traces))
                            episode = row["episode_index"]
                            if (row["index"] != total or row["frame_index"] != counts[episode]
                                    or trace["index"] != total or trace["episode_index"] != episode
                                    or trace["frame_index"] != row["frame_index"]):
                                raise ValueError("HOLOBRAIN_INDEX_MISMATCH")
                            previous = source_positions.get(trace["source_index"])
                            parent_index, rgb_stamp = trace["parent_frame_index"], trace["rgb_time_ns"]
                            selection_time = trace.get("training_tick_ns", rgb_stamp)
                            if (type(parent_index) is not int or parent_index < 0 or type(selection_time) is not int
                                    or (previous is not None
                                        and (parent_index <= previous[0] or selection_time <= previous[1]))):
                                raise ValueError("HOLOBRAIN_SOURCE_FRAME_MAP_INVALID")
                            if row[anchor_camera]["timestamps"] != [rgb_stamp]:
                                raise ValueError("HOLOBRAIN_SOURCE_TIMESTAMP_MISMATCH")
                            source_positions[trace["source_index"]] = (parent_index, selection_time)
                            if row["task_index"] not in tasks or row["instruction_index"] not in instructions or row["robot_index"] != 0:
                                raise ValueError("HOLOBRAIN_METADATA_REFERENCE_INVALID")
                            for key in ("joints", "actions"):
                                if row[key]["names"] != joint_names:
                                    raise ValueError("HOLOBRAIN_JOINT_ORDER_INVALID")
                                for field in ("position", "velocity", "effort"):
                                    t = row[key][field]
                                    if t["shape"] != [1, width] or len(t["data"]) != width or not np.isfinite(t["data"]).all():
                                        raise ValueError("HOLOBRAIN_TENSOR_INVALID")
                                if len(row[key]["timestamps"]) != 1:
                                    raise ValueError("HOLOBRAIN_TIMESTAMP_INVALID")
                            for joint_index in hand_proxy_indices:
                                if row["joints"]["position"]["data"][joint_index] != row["actions"]["position"]["data"][joint_index]:
                                    raise ValueError("HOLOBRAIN_HAND_PROXY_MISMATCH")
                            stamps = []
                            for key in cam_cols:
                                picture = row[key]
                                shape = picture["image_shape"]
                                if len(shape) != 2 or any(type(d) is not int or d <= 0 for d in shape):
                                    raise ValueError("HOLOBRAIN_CAMERA_SIZE_INVALID")
                                height, width_px = shape
                                if trust_decoded_images:
                                    sensor_data = picture["sensor_data"]
                                    if not sensor_data:
                                        raise ValueError("HOLOBRAIN_IMAGE_PROFILE_MISMATCH: requires JPEG / uint16 PNG")
                                    body = bytes(sensor_data[0])
                                    if key.endswith("_depth"):
                                        if not body.startswith(b"\x89PNG\r\n\x1a\n"):
                                            raise ValueError("HOLOBRAIN_IMAGE_PROFILE_MISMATCH: requires JPEG / uint16 PNG")
                                    elif not body.startswith(b"\xff\xd8\xff"):
                                        raise ValueError("HOLOBRAIN_IMAGE_PROFILE_MISMATCH: requires JPEG / uint16 PNG")
                                else:
                                    body = image_bytes(
                                        {"data": picture["sensor_data"][0]},
                                        depth=key.endswith("_depth"),
                                        expected_size=(width_px, height),
                                    )
                                    if hashlib.sha256(body).hexdigest() != trace["image_sha256"][key]:
                                        raise ValueError("HOLOBRAIN_IMAGE_PROVENANCE_MISMATCH")
                                stamps.extend(picture["timestamps"])
                            if row["timestamp_min"] != min(stamps) or row["timestamp_max"] != max(stamps):
                                raise ValueError("HOLOBRAIN_TIMESTAMP_RANGE_INVALID")
                            starts.setdefault(episode, total)
                            counts[episode] += 1
                            shard_count += 1
                            total += 1
                lengths.append(shard_count)
            if next(traces, None) is not None:
                raise ValueError("HOLOBRAIN_EXTRA_PROVENANCE_ROWS")
        episodes = db.execute('SELECT "index",dataset_begin_index,frame_num FROM episode ORDER BY "index"').fetchall()
        if episodes != [(i, starts[i], counts[i]) for i in sorted(counts)]:
            raise ValueError("HOLOBRAIN_DATABASE_FRAME_MISMATCH")
        split = info["splits"]["train"]
        reported_frames = conversion["total_frames"] if reference_report else conversion["frames"]
        if split["num_examples"] != total or split["shard_lengths"] != lengths or reported_frames != total:
            raise ValueError("HOLOBRAIN_SHARD_LENGTH_MISMATCH")
        if reference_report:
            report_episodes = conversion["episodes"]
            if (conversion["episode_count"] != len(episodes)
                    or len(report_episodes) != len(episodes)
                    or [e["frames"]["output_frames"] for e in report_episodes]
                    != [counts[i] for i in sorted(counts)]):
                raise ValueError("HOLOBRAIN_REPORT_EPISODE_MISMATCH")
            for entry in report_episodes:
                frames = entry["frames"]
                if (frames["candidate_rgb_frames"] != frames["output_frames"] + frames["dropped_frames"]
                        or sum(frames["dropped_by_reason"].values()) != frames["dropped_frames"]):
                    raise ValueError("HOLOBRAIN_REPORT_FRAME_MISMATCH")
    finally:
        db.close()
    return {
        "status": "PASSED",
        "profile": profile,
        "frames": total,
        "episodes": len(counts),
        "active_cameras": list(active_cameras),
        "all_arrow_rows": True,
        "all_images_decoded": True,
        "schema_metadata": True,
        "database_indexes": True,
        "provenance_indexes": True,
        "image_bytes_provenance": True,
        "training_integration": "NOT_RUN_BY_STORAGE_VALIDATOR",
        "accepted_assumptions": conversion.get("unverified_geometry", []),
    }
