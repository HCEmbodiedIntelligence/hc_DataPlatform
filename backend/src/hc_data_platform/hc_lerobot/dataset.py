"""Write HC causal samples and normalization statistics as LeRobot v3."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from hc_data_platform.data_formats.lerobot_format import make_task_table
from hc_data_platform.data_formats.lerobot_layout import EPISODES_PATH, VIDEO_PATH
from hc_data_platform.episode_store.collection_export import DATA_TEMPLATE

from .capture_plan import LEROBOT_GENERATED_FEATURES, validate_lerobot_info
from .features import features_for
from .inputs import Progress
from .internal.training_stats import DEFAULT_QUANTILES, aggregate_stats, compute_episode_stats
from .recording_time import CAMERA_MAX_AGE_NS
from .reference import encode_episode_mp4, prepare_mcap


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=False, allow_nan=False, default=lambda a: a.tolist()),
        encoding="utf-8",
    )


GRIP_MASKS = {"observation.state": "observation.state_valid", "action": "action.valid"}


def binary_stats(zeros, ones):
    count = zeros + ones
    mean = ones / count if count else 0.0
    stats = dict(
        min=float(zeros == 0 and ones > 0),
        max=float(ones > 0),
        mean=mean,
        std=np.sqrt(mean * (1 - mean)) if count else 1.0,
    )
    for q in DEFAULT_QUANTILES:
        # Linear quantile of the sorted binary observations, without materializing them.
        stats[f"q{int(100 * q):02d}"] = np.clip((count - 1) * q - zeros + 1, 0, 1) if count else 0.0
    return stats


def episode_stats(columns, features, grips):
    if not grips:
        return compute_episode_stats(columns, features), {}
    base = columns.copy()
    body_columns = {}
    counts = {}
    for key in GRIP_MASKS:
        names = features[key]["names"]
        body_columns[key] = [i for i, name in enumerate(names) if name not in grips]
        if body_columns[key]:
            base[key] = columns[key][:, body_columns[key]]
        else:
            del base[key]
        counts[key] = {}
        for name in grips:
            bits = columns[key][:, names.index(name)]
            counts[key][name] = np.array(
                [np.count_nonzero(bits == bit) for bit in (0, 1)], dtype=np.int64
            )
    stats = compute_episode_stats(base, features)
    for key, per_axis in counts.items():
        names = features[key]["names"]
        body = stats.get(key, {})
        expanded = {"count": np.array([len(columns[key])])}
        for name, bits in per_axis.items():
            index = names.index(name)
            for field, value in binary_stats(*bits).items():
                if field not in expanded:
                    expanded[field] = np.empty(len(names), dtype=np.float64)
                    if body_columns[key]:
                        expanded[field][body_columns[key]] = body[field]
                expanded[field][index] = value
        stats[key] = expanded
    return stats, counts


def accumulate_counts(totals, counts):
    for key, per_axis in counts.items():
        group = totals.setdefault(key, {})
        for name, bits in per_axis.items():
            group[name] = group[name] + bits if name in group else bits.copy()


def valid_counts(counts):
    return {
        key: {name: int(bits.sum()) for name, bits in group.items()}
        for key, group in counts.items()
    }


def episode_columns(rows, manifest, features, episode, task, offset):
    n = len(rows)
    columns = {key: [row["values"][key] for row in rows] for key in rows[0]["values"]}
    columns["observation.source_time"] = [row["source_times"] for row in rows]
    columns["observation.recording_time"] = [[row["grid_time"]] for row in rows]
    for field in ("source_available", "source_valid", "source_age"):
        columns["observation." + field] = [row[field] for row in rows]
    if "intervention" in features:
        columns["intervention"] = [
            [True if manifest.get("correction") else row["intervention"]] for row in rows
        ]
    if "action.valid" in features:
        columns["action.valid"] = [row["action_valid"] for row in rows]
    if "observation.state_valid" in features:
        columns["observation.state_valid"] = [row["state_valid"] for row in rows]
    for key in features.keys() & rows[0].keys():
        columns[key] = [row[key] for row in rows]
    columns.update(
        timestamp=np.arange(n) / manifest["fps"],
        frame_index=np.arange(n),
        index=np.arange(offset, offset + n),
        episode_index=np.full(n, episode),
        task_index=np.full(n, task),
    )
    arrays = {}
    for key, spec in features.items():
        if spec["dtype"] == "video":
            continue
        values = np.asarray(columns[key], dtype=spec["dtype"]).reshape(n, spec["shape"][0])
        if key in GRIP_MASKS and manifest.get("nullable_logical_grips"):
            mask = np.asarray(columns[GRIP_MASKS[key]], dtype=bool)
            for name in manifest["nullable_logical_grips"]:
                index = spec["names"].index(name)
                valid = mask[:, index]
                if not np.isin(values[valid, index], (0.0, 1.0)).all():
                    raise ValueError(f"Invalid logical gripper bit marked valid: {key}.{name}")
                values[~valid, index] = np.nan
        columns[key] = values[:, 0] if key in LEROBOT_GENERATED_FEATURES else values
        flat = pa.array(values.ravel())
        width = values.shape[1]
        arrays[key] = flat if width == 1 else pa.FixedSizeListArray.from_arrays(flat, width)
    return {key: columns[key] for key in features}, pa.table(arrays)


def write_episode(root, rows, manifest, features, i, task_index, offset, checkpoint):
    n = len(rows)
    chunk, file = divmod(i, 1000)
    columns, table = episode_columns(rows, manifest, features, i, task_index, offset)
    path = root / DATA_TEMPLATE.format(chunk_index=chunk, file_index=file)
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(table, path)
    entry = {
        "episode_index": i,
        "tasks": [manifest["task"]],
        "length": n,
        "dataset_from_index": offset,
        "dataset_to_index": offset + n,
        "data/chunk_index": chunk,
        "data/file_index": file,
        "meta/episodes/chunk_index": 0,
        "meta/episodes/file_index": 0,
    }
    for key in manifest["dimensions"]:
        video = root / VIDEO_PATH.format(video_key=key, chunk_index=chunk, file_index=file)
        encode_episode_mp4(columns[key], video, manifest["fps"], Progress(checkpoint).update)
        prefix = f"videos/{key}/"
        entry.update(
            {
                prefix + "chunk_index": chunk,
                prefix + "file_index": file,
                prefix + "from_timestamp": 0.0,
                prefix + "to_timestamp": n / manifest["fps"],
            }
        )
    checkpoint()
    stats, counts = episode_stats(columns, features, manifest.get("nullable_logical_grips", ()))
    if "live_camera_keys" in manifest:
        # The native writer stores all statistics except counts as floating point.
        # Its Parquet merger combines per-episode arrays through pandas.
        stats = {
            key: {
                name: value if name == "count" else value.astype(np.float64)
                for name, value in values.items()
            }
            for key, values in stats.items()
        }
    for key, values in stats.items():
        entry.update({f"stats/{key}/{k}": v.tolist() for k, v in values.items()})
    return entry, stats, counts


def recording_stamp(row, origin):
    if "observation.timestamp_ns" in row:
        return row["observation.timestamp_ns"][0]
    return origin + round(row["grid_time"] * 1e9)


def write_dataset(destination, manifests, checkpoint=lambda: None):
    """Consume (manifest, optional half-open source window) while staging exists."""
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        raise FileExistsError(destination)
    with TemporaryDirectory(dir=destination.parent, prefix=".hc-dataset-") as directory:
        root = Path(directory) / "dataset"
        episodes, tasks, stats, sources = [], [], [], []
        offset = 0
        dataset_counts = {}
        for manifest, window in manifests:
            layout = (manifest["fps"], manifest["robot_type"], features_for(manifest))
            if not sources:
                contract = layout
            elif contract != layout:
                raise ValueError("Raw recordings have incompatible fps, robot or feature layouts")
            source_counts = {}
            first = len(episodes)
            task = manifest["task"]
            if task not in tasks:
                tasks.append(task)
            for rows in manifest["episodes"]:
                if window is not None:
                    origin = manifest["origin_log_time_ns"]
                    rows = [r for r in rows if window[0] <= recording_stamp(r, origin) < window[1]]
                if not rows:
                    continue
                checkpoint()
                entry, moments, counts = write_episode(
                    root,
                    rows,
                    manifest,
                    layout[2],
                    len(episodes),
                    tasks.index(task),
                    offset,
                    checkpoint,
                )
                episodes.append(entry)
                stats.append(moments)
                accumulate_counts(source_counts, counts)
                offset += len(rows)
            if len(episodes) == first:
                raise ValueError("Selected recording has no samples in its time window")
            sync = {
                k: manifest[k]
                for k in (
                    "origin_log_time_ns",
                    "source_keys",
                    "source_topics",
                    "source_frame_ids",
                    "joint_names",
                    "action_joint_names",
                    "action_semantics",
                    "action_axis_validity",
                    "sync_audit",
                )
            }
            if source_counts:
                sync.update(
                    grip_contract_version=manifest["grip_contract_version"],
                    binary_hand_groups=manifest["binary_hand_groups"],
                    binary_hand_sources=manifest["binary_hand_sources"],
                    logical_grip_valid_counts=valid_counts(source_counts),
                    logical_grip_statistics=(
                        "Finite binary values only. With no valid samples, std=1 and other stats=0."
                    ),
                )
                accumulate_counts(dataset_counts, source_counts)
            if manifest.get("hc_motion_capture_contract"):
                sync.update(hc_motion_capture_contract=manifest["hc_motion_capture_contract"],
                            logical_grip_topic=manifest["motion_grip_topic"])
            if window is None:
                sync.update(
                    {
                        key: manifest[key]
                        for key in (
                            "robot_api_info",
                            "action_sources",
                            "session",
                            "correction",
                            "initial_observations",
                        )
                        if key in manifest
                    }
                )
            sources.append(
                dict(sync, episode_from=first, episode_to=len(episodes), selected_time_ns=window)
            )
        if not episodes:
            raise ValueError("No raw episodes to export")
        fps, robot, features = contract
        for key in manifest["dimensions"]:
            height, width, _ = features[key]["shape"]
            features[key]["info"] = {
                "video.height": height,
                "video.width": width,
                "video.channels": 3,
                "video.fps": fps,
                "video.codec": "h264",
                "video.pix_fmt": "yuv420p" if width % 2 == height % 2 == 0 else "yuv444p",
                "video.is_depth_map": False,
                "has_audio": False,
            }
            if "live_camera_keys" in manifest:
                video_info = features[key]["info"]
                video_info["is_depth_map"] = video_info.pop("video.is_depth_map")
                video_info.update(
                    {
                        "video.g": fps,
                        "video.crf": 23,
                        "video.preset": "fast",
                        "video.fast_decode": 0,
                        "video.video_backend": "pyav",
                        "video.extra_options": {"bf": "0", "tune": "zerolatency"},
                    }
                )
        info = dict(
            codebase_version="v3.0",
            robot_type=robot,
            total_episodes=len(episodes),
            total_frames=offset,
            total_tasks=len(tasks),
            chunks_size=1000,
            fps=fps,
            data_files_size_in_mb=100,
            video_files_size_in_mb=200,
            splits={"train": f"0:{len(episodes)}"},
            features=features,
            data_path=DATA_TEMPLATE,
            video_path=VIDEO_PATH if manifest["dimensions"] else None,
        )
        metadata = root / EPISODES_PATH
        metadata.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(pa.Table.from_pylist(episodes), metadata)
        pq.write_table(make_task_table(tasks), root / "meta/tasks.parquet")
        write_json(root / "meta/info.json", info)
        combined = aggregate_stats(stats)
        for key, per_axis in dataset_counts.items():
            for name, bits in per_axis.items():
                index = features[key]["names"].index(name)
                for field, value in binary_stats(*bits).items():
                    combined[key][field][index] = value
        if dataset_counts:
            # Stable key order lets a frozen logical-grip export rebuild the same archive.
            combined = {key: combined[key] for key in sorted(combined)}
        write_json(root / "meta/stats.json", combined)
        write_json(
            root / "meta/teleop_sync.json",
            sources[0]
            if len(sources) == 1
            else {
                "recordings": sources,
                **(
                    {"logical_grip_valid_counts": valid_counts(dataset_counts)}
                    if dataset_counts
                    else {}
                ),
            },
        )
        if len(sources) == 1 and window is None and (snapshot := manifest.get("capture_snapshot")):
            write_json(
                root / "capture-context.json",
                {
                    "schema_version": "hc-capture-context/v1",
                    "recording_id": snapshot["recording_id"],
                    "capture_snapshot": snapshot,
                    "feature_presence": validate_lerobot_info(snapshot, info),
                },
            )
        if destination.exists():
            raise FileExistsError(destination)
        root.rename(destination)
    return info


def prepared(
    source,
    staging,
    fps,
    task,
    robot_type,
    checkpoint=lambda: None,
    action_sources=None,
    record_hands=None,
    *,
    logical_grip_targets=True,
    camera_max_age_ns=CAMERA_MAX_AGE_NS,
):
    if type(fps) is not int or not 1 <= fps <= 120:
        raise ValueError("fps must be an integer between 1 and 120")
    path = prepare_mcap(
        Path(source),
        Path(staging),
        fps,
        task,
        robot_type,
        Progress(checkpoint),
        action_sources,
        record_hands,
        logical_grip_targets=logical_grip_targets,
        camera_max_age_ns=camera_max_age_ns,
    )
    return json.loads(path.read_bytes())


def convert(
    source,
    destination,
    fps=20,
    task="teleoperation",
    robot_type="x1",
    action_sources=None,
    record_hands=None,
):
    with TemporaryDirectory(prefix="hc-raw-") as staging:
        manifest = prepared(
            source,
            staging,
            fps,
            task,
            robot_type,
            action_sources=action_sources,
            record_hands=record_hands,
        )
        return write_dataset(destination, [(manifest, None)])


def main():
    import argparse

    parser = argparse.ArgumentParser(description="Convert an original HC ROS MCAP to LeRobot v3")
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--fps", type=int, default=20)
    parser.add_argument("--task", default="teleoperation")
    parser.add_argument("--robot-type", default="x1")
    parser.add_argument("--action-sources", type=json.loads, default=[])
    parser.add_argument(
        "--record-hands",
        help="none, left, right, both, or comma-separated hand groups from the robot profile",
    )
    info = convert(**vars(parser.parse_args()))
    print(f"{info['total_episodes']} episodes, {info['total_frames']} frames")


if __name__ == "__main__":
    main()
