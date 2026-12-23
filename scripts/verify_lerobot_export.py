#!/usr/bin/env python3
"""Post-export acceptance self-check for LeRobot v3.0 datasets.

Runs all mandatory release checks before distributing exported datasets:
1. Metadata, parquet, timestamp, video-frame alignment & NaN/Inf integrity check
2. Official ``recompute_stats`` check (all state dims std > threshold, gripper min/max 0/1, zero NaN/Inf)
3. ``lerobot-edit-dataset --operation.type info`` CLI check
4. ``LeRobotDataset`` first/last/random frame decoding across every episode (zero IndexError)
"""

from __future__ import annotations

import argparse
import json
import random
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from zipfile import ZipFile

import av
import numpy as np
import pyarrow.parquet as pq

CANONICAL_X1_ARM_JOINTS = [f"Joint{i}_{side}" for side in ("R", "L") for i in range(1, 8)]
X1L_WAIST_JOINTS = ["JGJ_Joint", "QGJ_Joint", "YGJ_Joint", "QG_Joint"]
REQUIRED_RGB_CAMERAS = (
    "observation.images.head",
    "observation.images.left_wrist",
    "observation.images.right_wrist",
)
BOOKKEEPING_COLUMNS = {"index", "frame_index", "episode_index", "task_index", "timestamp"}
LANGUAGE_COLUMNS = {"language_persistent", "language_events"}
_OPAQUE_ROBOT_ID_RE = re.compile(r"^robot_[0-9a-f]{32}$")


def _all_finite(obj: Any) -> bool:
    if isinstance(obj, bool) or obj is None:
        return True
    if isinstance(obj, (int, float)):
        return bool(np.isfinite(obj))
    if isinstance(obj, (list, tuple)):
        return all(_all_finite(x) for x in obj)
    if isinstance(obj, np.ndarray):
        return bool(np.isfinite(obj).all())
    return True


def _probe_video_frames(path: Path, fps: float) -> tuple[int, float | None, float]:
    with av.open(str(path)) as container:
        if not container.streams.video:
            raise ValueError(f"Missing video stream in {path}")
        stream = container.streams.video[0]
        nb_frames = int(stream.frames or 0)
        avg_fps = float(stream.average_rate) if stream.average_rate else fps
        duration = (
            float(stream.duration * stream.time_base)
            if stream.duration is not None and stream.time_base is not None
            else None
        )
        if nb_frames <= 0:
            nb_frames = sum(1 for pkt in container.demux(stream) if pkt.dts is not None)
    return nb_frames, duration, avg_fps


def _check_static_integrity(
    root: Path,
    *,
    include_waist: bool,
    expected_robot_type: str | None,
    expected_fps: int,
    check_cameras: bool,
) -> dict[str, Any]:
    info_path = root / "meta/info.json"
    if not info_path.is_file():
        raise ValueError(f"Missing {info_path}")
    info = json.loads(info_path.read_text(encoding="utf-8"))

    if info.get("codebase_version") != "v3.0":
        raise ValueError(f"Expected codebase_version='v3.0', got {info.get('codebase_version')!r}")
    robot_type = info.get("robot_type")
    if not isinstance(robot_type, str) or robot_type.strip().lower() in {"", "unknown"} or _OPAQUE_ROBOT_ID_RE.fullmatch(robot_type.strip()):
        raise ValueError(f"Invalid robot_type placeholder: {robot_type!r}")
    if expected_robot_type is not None and robot_type != expected_robot_type:
        raise ValueError(f"Expected robot_type={expected_robot_type!r}, got {robot_type!r}")
    fps = info.get("fps")
    if fps != expected_fps:
        raise ValueError(f"Expected fps={expected_fps}, got {fps!r}")

    for req_path in ("meta/stats.json", "meta/tasks.parquet", "meta/episodes"):
        if not (root / req_path).exists():
            raise ValueError(f"Missing required path: {req_path}")
    if (root / "episodes.json").exists():
        raise ValueError("Legacy multi-folder episodes.json must not exist in single-root export")

    features = info.get("features", {})
    if "observation.state" not in features or "action" not in features:
        raise ValueError("Missing observation.state or action in meta/info.json features")

    state_feat = features["observation.state"]
    action_feat = features["action"]
    expected_state_names = CANONICAL_X1_ARM_JOINTS + (X1L_WAIST_JOINTS if include_waist else [])
    expected_action_names = expected_state_names + ["left_grip", "right_grip"]

    if expected_robot_type == "x1l":
        if state_feat.get("names") != expected_state_names:
            raise ValueError(
                f"observation.state names mismatch: got {state_feat.get('names')}, expected {expected_state_names}"
            )
        if state_feat.get("shape") != [len(expected_state_names)]:
            raise ValueError(f"observation.state shape mismatch: got {state_feat.get('shape')}")
        if action_feat.get("names") != expected_action_names:
            raise ValueError(
                f"action names mismatch: got {action_feat.get('names')}, expected {expected_action_names}"
            )
        if action_feat.get("shape") != [len(expected_action_names)]:
            raise ValueError(f"action shape mismatch: got {action_feat.get('shape')}")

    if state_feat.get("dtype") != "float32" or action_feat.get("dtype") != "float32":
        raise ValueError(
            f"Expected float32 state/action dtypes, got state={state_feat.get('dtype')} action={action_feat.get('dtype')}"
        )

    for key in features:
        if key.startswith("hc."):
            raise ValueError(f"Unexpected HC metadata feature in clean dataset: {key}")
        if key in {"action.hand.left", "action.hand.right"}:
            raise ValueError(f"Unexpected unmerged hand action feature: {key}")
        if key.startswith("observation.") and key != "observation.state" and not key.startswith("observation.images."):
            raise ValueError(f"Unexpected redundant observation feature: {key}")

    rgb_cameras = sorted(
        k
        for k, v in features.items()
        if k.startswith("observation.images.") and not v.get("info", {}).get("is_depth_map")
    )
    if check_cameras:
        for cam in REQUIRED_RGB_CAMERAS:
            if cam not in features:
                raise ValueError(f"Missing required camera feature: {cam}")

    # Verify parquet files and row integrity
    data_files = sorted((root / "data").glob("chunk-*/file-*.parquet"))
    if not data_files:
        raise ValueError("No data/chunk-*/file-*.parquet files found")

    ep_files = sorted((root / "meta/episodes").glob("chunk-*/file-*.parquet"))
    if not ep_files:
        raise ValueError("No meta/episodes/chunk-*/file-*.parquet files found")
    ep_rows: list[dict[str, Any]] = []
    for ef in ep_files:
        ep_rows.extend(pq.read_table(ef).to_pylist())
    ep_rows.sort(key=lambda r: r["episode_index"])

    if len(ep_rows) != info.get("total_episodes"):
        raise ValueError(
            f"Episode metadata count {len(ep_rows)} != info.total_episodes {info.get('total_episodes')}"
        )

    shard_tables: dict[tuple[int, int], Any] = {}
    for df_path in data_files:
        m = re.search(r"chunk-(\d+)/file-(\d+)\.parquet$", df_path.as_posix())
        if not m:
            continue
        t = pq.read_table(df_path)
        for col_name in t.column_names:
            if col_name in LANGUAGE_COLUMNS:
                continue
            col = t[col_name]
            if col_name in {"observation.state", "action"}:
                arr = np.asarray(col.to_pylist(), dtype=np.float64)
                if not np.isfinite(arr).all():
                    raise ValueError(f"Non-finite values found in {col_name} ({df_path.name})")
            elif col_name == "timestamp":
                arr = col.to_numpy(zero_copy_only=False)
                if not np.isfinite(arr).all():
                    raise ValueError(f"Non-finite values found in timestamp ({df_path.name})")
        shard_tables[(int(m.group(1)), int(m.group(2)))] = t

    video_template = info.get("video_path", "videos/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}.mp4")
    total_frames = 0
    episode_bounds: list[tuple[int, int, int]] = []
    gripper_values: list[np.ndarray] = []

    for row in ep_rows:
        ep_idx = int(row["episode_index"])
        n = int(row["length"])
        ep_from = int(row["dataset_from_index"])
        ep_to = int(row["dataset_to_index"])
        if ep_to - ep_from != n:
            raise ValueError(f"Episode {ep_idx}: length {n} != dataset_to_index - dataset_from_index ({ep_to - ep_from})")
        episode_bounds.append((ep_idx, ep_from, ep_to))
        total_frames += n

        shard = shard_tables[(int(row["data/chunk_index"]), int(row["data/file_index"]))]
        # Slice rows belonging to this episode_index within the shard
        ep_col = shard["episode_index"].to_numpy(zero_copy_only=False)
        mask = ep_col == ep_idx
        sub = shard.filter(mask.tolist())
        if sub.num_rows != n:
            raise ValueError(f"Episode {ep_idx}: parquet row count {sub.num_rows} != length {n}")

        fi = sub["frame_index"].to_pylist()
        if fi != list(range(n)):
            raise ValueError(f"Episode {ep_idx}: frame_index is not 0..{n - 1}")
        expected_ts = np.array([np.float32(i / float(fps)) for i in range(n)], dtype=np.float32)
        actual_ts = sub["timestamp"].to_numpy(zero_copy_only=False).astype(np.float32)
        if not np.array_equal(actual_ts, expected_ts):
            raise ValueError(f"Episode {ep_idx}: timestamp does not equal float32(frame_index / fps)")

        actions = np.asarray(sub["action"].to_pylist(), dtype=np.float32)
        if actions.shape[1] >= 2 and expected_robot_type == "x1l":
            gripper_values.append(actions[:, -2:])

        for cam in rgb_cameras:
            v_chunk = int(row[f"videos/{cam}/chunk_index"])
            v_file = int(row[f"videos/{cam}/file_index"])
            v_from = float(row[f"videos/{cam}/from_timestamp"])
            v_to = float(row[f"videos/{cam}/to_timestamp"])
            v_rel = video_template.format(video_key=cam, chunk_index=v_chunk, file_index=v_file)
            v_path = root / v_rel
            if not v_path.is_file():
                raise ValueError(f"Episode {ep_idx}: missing video file {v_rel}")
            nb_frames, dur, avg_fps = _probe_video_frames(v_path, float(fps))
            if nb_frames != n:
                raise ValueError(f"Episode {ep_idx} {cam}: video frames {nb_frames} != parquet rows {n}")
            if abs(v_from - 0.0) > 1e-6:
                raise ValueError(f"Episode {ep_idx} {cam}: from_timestamp={v_from} != 0.0")
            expected_to = n / float(fps)
            if abs(v_to - expected_to) > 1e-5:
                raise ValueError(f"Episode {ep_idx} {cam}: to_timestamp={v_to} != {expected_to}")
            if dur is not None and abs(dur - expected_to) > (1.0 / float(fps)) + 1e-3:
                raise ValueError(f"Episode {ep_idx} {cam}: duration {dur:.6f}s != {expected_to:.6f}s")
            max_idx = round(float(expected_ts[-1]) * avg_fps)
            if not (0 <= max_idx < nb_frames):
                raise ValueError(f"Episode {ep_idx} {cam}: max_idx {max_idx} >= nb_frames {nb_frames}")

    if total_frames != info.get("total_frames"):
        raise ValueError(f"Summed episode frames {total_frames} != info.total_frames {info.get('total_frames')}")

    if gripper_values:
        g_all = np.concatenate(gripper_values, axis=0)
        unique_g = sorted({float(x) for x in np.unique(g_all)})
        if not set(unique_g).issubset({0.0, 1.0}):
            raise ValueError(f"Gripper action values must be strictly {{0.0, 1.0}}, got {unique_g}")

    print(
        f"[STATIC OK] robot_type={robot_type} fps={fps} episodes={len(ep_rows)} "
        f"frames={total_frames} state={state_feat['shape']} action={action_feat['shape']} "
        f"rgb_cameras={rgb_cameras}"
    )
    return {"info": info, "episode_bounds": episode_bounds, "rgb_cameras": rgb_cameras}


def _check_recompute_stats(
    root: Path,
    repo_id: str,
    *,
    min_state_std: float,
    write_stats: bool,
    expect_binary_grippers: bool,
) -> None:
    from lerobot.datasets.dataset_tools import recompute_stats
    from lerobot.datasets.lerobot_dataset import LeRobotDataset

    stats_path = root / "meta/stats.json"
    orig_bytes = stats_path.read_bytes() if stats_path.is_file() else None
    try:
        ds = LeRobotDataset(repo_id, root=root)
        recompute_stats(ds, skip_image_video=True)
        stats = json.loads(stats_path.read_text(encoding="utf-8"))
        for feat_name, feat_stats in stats.items():
            if not _all_finite(feat_stats):
                raise ValueError(f"Non-finite value in recomputed meta/stats.json[{feat_name!r}]")

        state_std = [float(x) for x in stats["observation.state"]["std"]]
        min_std_val = min(state_std)
        bad_dims = [(i, s) for i, s in enumerate(state_std) if s <= min_state_std]
        if bad_dims:
            raise ValueError(
                f"observation.state has low-variance/frozen dims <= {min_state_std}: {bad_dims}"
            )

        act_min = [float(x) for x in stats["action"]["min"]]
        act_max = [float(x) for x in stats["action"]["max"]]
        if expect_binary_grippers:
            if act_min[-2:] != [0.0, 0.0] or act_max[-2:] != [1.0, 1.0]:
                raise ValueError(
                    f"action last 2 gripper dims expected min=0.0 max=1.0, got min={act_min[-2:]} max={act_max[-2:]}"
                )
        print(
            f"[CHECK 1 OK] recompute_stats: state_dims={len(state_std)} min_std={min_std_val:.6f} "
            f"(>{min_state_std}) action_grip_min={act_min[-2:]} action_grip_max={act_max[-2:]}"
        )
    finally:
        if not write_stats and orig_bytes is not None:
            stats_path.write_bytes(orig_bytes)


def _check_edit_dataset_info(root: Path, repo_id: str) -> None:
    cli = Path(sys.executable).with_name("lerobot-edit-dataset")
    cmd = [
        str(cli) if cli.is_file() else (shutil.which("lerobot-edit-dataset") or "lerobot-edit-dataset"),
        "--repo_id",
        repo_id,
        "--root",
        str(root),
        "--operation.type",
        "info",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(
            f"lerobot-edit-dataset info failed (exit {res.returncode}):\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        )
    print("[CHECK 2 OK] lerobot-edit-dataset --operation.type info exited 0")


def _check_dataset_frame_decode(
    root: Path,
    repo_id: str,
    episode_bounds: list[tuple[int, int, int]],
    rgb_cameras: list[str],
    *,
    video_backend: str,
) -> None:
    import torch
    from lerobot.datasets.lerobot_dataset import LeRobotDataset

    ds = LeRobotDataset(repo_id, root=root, video_backend=video_backend)
    rng = random.Random(42)
    checked = 0
    for ep_idx, ep_from, ep_to in episode_bounds:
        mid = rng.randrange(ep_from, ep_to)
        indices = list(dict.fromkeys([ep_from, mid, ep_to - 1]))
        for frame_global in indices:
            sample = ds[frame_global]
            for cam in rgb_cameras:
                img = sample[cam]
                if not torch.isfinite(img).all():
                    raise ValueError(f"Episode {ep_idx} idx={frame_global} {cam}: non-finite image tensor")
            for k in ("observation.state", "action"):
                val = sample[k]
                if not torch.isfinite(val).all():
                    raise ValueError(f"Episode {ep_idx} idx={frame_global} {k}: non-finite tensor")
            checked += 1
    print(
        f"[CHECK 3 OK] LeRobotDataset(video_backend={video_backend!r}): "
        f"decoded {checked} samples across {len(episode_bounds)} episodes with zero IndexError"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify exported LeRobot v3.0 dataset")
    parser.add_argument("--path", type=Path, required=True, help="Dataset directory or .zip archive")
    parser.add_argument("--repo-id", required=True, help="Dataset repo_id for LeRobotDataset loader")
    parser.add_argument("--include-waist", action="store_true", help="Expect 18->20d whole-body layout with waist")
    parser.add_argument("--min-state-std", type=float, default=1e-3, help="Minimum allowed std for observation.state")
    parser.add_argument("--expected-robot-type", default="x1l", help="Expected robot_type (empty string to skip exact match)")
    parser.add_argument("--expected-fps", type=int, default=30, help="Expected dataset fps")
    parser.add_argument("--video-backend", default="torchcodec", help="Video backend for LeRobotDataset decode check")
    parser.add_argument("--write-stats", action="store_true", help="Persist recomputed meta/stats.json back to directory")
    parser.add_argument("--skip-camera-list-check", action="store_true", help="Skip requiring all 3 X1L cameras (for synthetic tests)")
    args = parser.parse_args()

    expected_rt = args.expected_robot_type.strip() or None
    target = args.path.resolve()
    with tempfile.TemporaryDirectory(prefix="verify_lerobot_") as tmp:
        if target.is_file() and target.suffix.lower() == ".zip":
            work_root = Path(tmp) / "dataset"
            work_root.mkdir(parents=True)
            with ZipFile(target) as zf:
                zf.extractall(work_root)
            write_stats = False
        elif target.is_dir():
            work_root = target
            write_stats = args.write_stats
        else:
            raise SystemExit(f"Invalid --path: {target}")

        static = _check_static_integrity(
            work_root,
            include_waist=args.include_waist,
            expected_robot_type=expected_rt,
            expected_fps=args.expected_fps,
            check_cameras=not args.skip_camera_list_check,
        )
        _check_recompute_stats(
            work_root,
            args.repo_id,
            min_state_std=args.min_state_std,
            write_stats=write_stats,
            expect_binary_grippers=(expected_rt == "x1l"),
        )
        _check_edit_dataset_info(work_root, args.repo_id)
        _check_dataset_frame_decode(
            work_root,
            args.repo_id,
            static["episode_bounds"],
            static["rgb_cameras"],
            video_backend=args.video_backend,
        )
    print("ALL VERIFICATION CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

