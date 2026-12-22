"""Training-ready LeRobot v0.7.2 (v3.0) export tests (ACT / PI05 compatibility)."""

from __future__ import annotations

import json
import subprocess
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from zipfile import ZipFile

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from hc_data_platform.data_formats.depth_evidence import file_hash
from hc_data_platform.data_formats.lerobot_format import make_task_table
from hc_data_platform.data_formats.lerobot_layout import DATA_PATH, EPISODES_PATH, VIDEO_PATH
from hc_data_platform.episode_store.collection_delivery import CollectionDelivery
from hc_data_platform.episode_store.collection_delivery_models import (
    CollectionDeliveryPlan,
    CollectionEpisodeSelection,
    RequestCollectionDelivery,
)
from hc_data_platform.episode_store.exports.lerobot_training import (
    is_unresolved_robot_type,
    plan_gripper_merge,
    resolve_clean_robot_type,
    verify_exported_video_frames,
)
from hc_data_platform.episode_store.models import (
    CommitReceipt,
    DataVersionRef,
    EpisodeIdentity,
    FileEntry,
    PackageInput,
    PackageManifest,
    canonical,
    digest,
)
from hc_data_platform.episode_store.statistics import Moments
from tests.episode_store.test_commit_services import scoped


def _encode_rgb_mp4(path: Path, frames: int, fps: int = 30, width: int = 64, height: int = 48) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-y", "-nostdin", "-v", "error",
            "-f", "lavfi", "-i", f"color=c=blue:s={width}x{height}:r={fps}",
            "-frames:v", str(frames),
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-g", "2",
            str(path),
        ],
        check=True,
    )


def _build_synthetic_episode(
    base: Path,
    *,
    episode_id: str,
    n_frames: int,
    robot_type: str,
    robot_id: str,
    body_names: list[str],
    hand_left_names: list[str],
    hand_right_names: list[str],
    include_aux: bool = True,
    drift_last_ts: bool = False,
    capture_presence_extra: dict | None = None,
    source_shapes_extra: dict | None = None,
    task: str = "x1l 翻包",
    fps: int = 30,
    cameras: tuple[str, ...] = ("head", "left_wrist", "right_wrist"),
):
    root = base / episode_id
    root.mkdir(parents=True, exist_ok=True)
    dim_body = len(body_names)
    dim_hl = len(hand_left_names)
    dim_hr = len(hand_right_names)

    body_state = np.linspace(-0.5, 0.5, n_frames * dim_body, dtype=np.float64).reshape(n_frames, dim_body)
    body_action = np.linspace(-0.4, 0.6, n_frames * dim_body, dtype=np.float64).reshape(n_frames, dim_body)
    hand_l = np.zeros((n_frames, dim_hl), dtype=np.float64)
    hand_l[:, -1] = np.array([1.0 if i >= n_frames // 2 else 0.0 for i in range(n_frames)], dtype=np.float64)
    hand_r = np.zeros((n_frames, dim_hr), dtype=np.float64)
    hand_r[:, -1] = np.array([1.0 if i % 3 == 0 else 0.0 for i in range(n_frames)], dtype=np.float64)

    timestamps = [i / fps for i in range(n_frames)]
    if drift_last_ts:
        # Reproduce ed_27871d81 ep07/ep23 drift where round(max_ts * fps) == n_frames
        timestamps = [(i + (1 if i >= n_frames // 2 else 0)) / fps for i in range(n_frames)]

    cols: dict[str, pa.Array] = {
        "index": pa.array(list(range(n_frames)), type=pa.int64()),
        "frame_index": pa.array(list(range(n_frames)), type=pa.int64()),
        "episode_index": pa.array([0] * n_frames, type=pa.int64()),
        "task_index": pa.array([0] * n_frames, type=pa.int64()),
        "timestamp": pa.array(timestamps, type=pa.float64()),
        "observation.state": pa.FixedSizeListArray.from_arrays(
            pa.array(body_state.reshape(-1), type=pa.float64()), dim_body
        ),
        "action": pa.FixedSizeListArray.from_arrays(
            pa.array(body_action.reshape(-1), type=pa.float64()), dim_body
        ),
        "action.hand.left": pa.FixedSizeListArray.from_arrays(
            pa.array(hand_l.reshape(-1), type=pa.float64()), dim_hl
        ),
        "action.hand.right": pa.FixedSizeListArray.from_arrays(
            pa.array(hand_r.reshape(-1), type=pa.float64()), dim_hr
        ),
    }

    features: dict[str, dict] = {
        "index": {"dtype": "int64", "shape": [1], "names": None},
        "frame_index": {"dtype": "int64", "shape": [1], "names": None},
        "episode_index": {"dtype": "int64", "shape": [1], "names": None},
        "task_index": {"dtype": "int64", "shape": [1], "names": None},
        "timestamp": {"dtype": "float64", "shape": [1], "names": None},
        "observation.state": {"dtype": "float64", "shape": [dim_body], "names": body_names, "units": ["rad"] * dim_body},
        "action": {"dtype": "float64", "shape": [dim_body], "names": body_names, "units": ["rad"] * dim_body},
        "action.hand.left": {
            "dtype": "float64", "shape": [dim_hl], "names": hand_left_names,
            "units": (["rad"] * (dim_hl - 1)) + ["command"],
        },
        "action.hand.right": {
            "dtype": "float64", "shape": [dim_hr], "names": hand_right_names,
            "units": (["rad"] * (dim_hr - 1)) + ["command"],
        },
    }

    if include_aux:
        for aux_key, aux_dim, aux_names in (
            ("observation.left_arm.pose", 7, ["x", "y", "z", "qx", "qy", "qz", "qw"]),
            ("observation.left_arm.twist", 6, ["vx", "vy", "vz", "wx", "wy", "wz"]),
            ("observation.right_arm.pose", 7, ["x", "y", "z", "qx", "qy", "qz", "qw"]),
            ("observation.right_arm.twist", 6, ["vx", "vy", "vz", "wx", "wy", "wz"]),
            ("action.left_arm.pose", 7, ["x", "y", "z", "qx", "qy", "qz", "qw"]),
            ("action.right_arm.pose", 7, ["x", "y", "z", "qx", "qy", "qz", "qw"]),
        ):
            cols[aux_key] = pa.FixedSizeListArray.from_arrays(
                pa.array(np.zeros((n_frames, aux_dim), dtype=np.float64).reshape(-1), type=pa.float64()), aux_dim
            )
            features[aux_key] = {"dtype": "float64", "shape": [aux_dim], "names": aux_names}

    stats: dict[str, dict] = {}
    for key in ("index", "frame_index", "episode_index", "task_index", "timestamp",
                "observation.state", "action", "action.hand.left", "action.hand.right"):
        m = Moments()
        m.add(cols[key].to_pylist())
        stats[key] = m.document()

    for cam in cameras:
        vkey = f"observation.images.{cam}"
        vrel = VIDEO_PATH.format(video_key=vkey, chunk_index=0, file_index=0)
        _encode_rgb_mp4(root / vrel, frames=n_frames, fps=fps)
        features[vkey] = {
            "dtype": "video",
            "shape": [48, 64, 3],
            "names": ["height", "width", "channels"],
            "info": {
                "video.height": 48,
                "video.width": 64,
                "video.channels": 3,
                "video.fps": fps,
                "video.codec": "h264",
                "video.pix_fmt": "yuv420p",
                "has_audio": False,
                "is_depth_map": False,
            },
        }
        stats[vkey] = {
            "count": [n_frames],
            "min": [[[0.0]], [[0.0]], [[0.0]]],
            "max": [[[1.0]], [[1.0]], [[1.0]]],
            "mean": [[[0.2]], [[0.2]], [[0.2]]],
            "std": [[[0.1]], [[0.1]], [[0.1]]],
        }

    data_path = root / DATA_PATH
    data_path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.table(cols), data_path)

    (root / "meta").mkdir(parents=True, exist_ok=True)
    pq.write_table(make_task_table([task]), root / "meta/tasks.parquet")

    ep_row = {
        "episode_index": 0,
        "tasks": [task],
        "length": n_frames,
        "data/chunk_index": 0,
        "data/file_index": 0,
        "meta/episodes/chunk_index": 0,
        "meta/episodes/file_index": 0,
        "dataset_from_index": 0,
        "dataset_to_index": n_frames,
    }
    (root / EPISODES_PATH).parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pylist([ep_row]), root / EPISODES_PATH)

    info = {
        "codebase_version": "v3.0",
        "robot_type": robot_type,
        "total_episodes": 1,
        "total_frames": n_frames,
        "total_tasks": 1,
        "chunks_size": 1000,
        "data_files_size_in_mb": 100,
        "video_files_size_in_mb": 100,
        "fps": fps,
        "splits": {"train": "0:1"},
        "data_path": "data/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet",
        "video_path": VIDEO_PATH,
        "features": features,
        "hc.media_frame_count": n_frames,
        "hc.feature_mapping": {f"/cam/{c}": f"observation.images.{c}" for c in cameras},
        "hc.source_shapes": {"observation.state": [dim_body], **(source_shapes_extra or {})},
        "hc.capture_presence": {"observation.state": True, "action": True, **(capture_presence_extra or {})},
    }
    (root / "meta/info.json").write_bytes(canonical(info))
    (root / "meta/stats.json").write_bytes(canonical(stats))
    (root / "hc").mkdir(exist_ok=True)
    (root / "hc/modalities.json").write_bytes(canonical({"depth": {}}))

    identity = EpisodeIdentity(
        organization_id="01",
        project_id="01",
        region_code="global",
        dataset_id="dataset_x1l",
        episode_id=episode_id,
        rollout_id=f"rollout-{episode_id}",
    )
    entries = tuple(
        FileEntry(
            path=p.relative_to(root).as_posix(),
            size=p.stat().st_size,
            sha256=file_hash(p),
            media_type="application/octet-stream",
        )
        for p in sorted(root.rglob("*"))
        if p.is_file()
    )
    src_sha = digest([e.model_dump(mode="json") for e in entries])
    source = PackageInput(
        identity=identity,
        source_sha256=src_sha,
        processor_version="hc-test/1",
        configuration_sha256=digest({"cfg": "test"}),
        schema_snapshot_id="schema-x1l",
        required_features=tuple(features.keys()),
        required_depth_features=(),
        recording_date="2026-12-21",
        robot_id=robot_id,
        task_id="task-test",
    )
    manifest = PackageManifest(
        input=source,
        frame_count=n_frames,
        files=entries,
    )
    data_ref = DataVersionRef(
        identity=identity,
        data_version_id=source.data_version_id,
        version=1,
        content_hash=manifest.content_hash,
        schema_snapshot_id=source.schema_snapshot_id,
        package_prefix=source.package_prefix,
        frame_count=n_frames,
    )
    pkg = SimpleNamespace(
        root=root,
        manifest=manifest,
        file=lambda name, r=root: nullcontext(r / name),
        document=lambda name, r=root: json.loads((r / name).read_bytes()),
        receipt=CommitReceipt(
            data=data_ref,
            idempotency_key=source.idempotency_key,
            manifest_sha256=manifest.content_hash,
        ),
    )
    return pkg, source, hand_l[:, -1], hand_r[:, -1]


def _x1l_names():
    body = [f"Joint{i}_{s}" for s in ("R", "L") for i in range(1, 8)] + [
        "JGJ_Joint", "QGJ_Joint", "YGJ_Joint", "QG_Joint"
    ]
    left = [f"L_f{i}" for i in range(10)] + ["gripper_bin"]
    right = [f"R_f{i}" for i in range(10)] + ["gripper_bin"]
    return body, left, right


def test_robot_type_and_gripper_helpers():
    opaque = "robot_877e643f21795c5bb8ac6ced9695aed0"
    assert is_unresolved_robot_type(opaque)
    assert is_unresolved_robot_type("unknown")
    assert is_unresolved_robot_type("")
    assert not is_unresolved_robot_type("x1l")
    assert resolve_clean_robot_type(opaque, "X1L", opaque) == "x1l"
    assert resolve_clean_robot_type(opaque, None, opaque) == "unknown"
    assert resolve_clean_robot_type("x1", "x1l", opaque) == "x1"

    body, hl, hr = _x1l_names()
    plan = plan_gripper_merge({
        "action": {"shape": [18], "names": body, "units": ["rad"] * 18},
        "action.hand.left": {"shape": [11], "names": hl, "units": ["rad"] * 10 + ["command"]},
        "action.hand.right": {"shape": [11], "names": hr, "units": ["rad"] * 10 + ["command"]},
    })
    assert plan is not None
    assert [(a.out_name, a.source_index) for a in plan.axes] == [("left_grip", 10), ("right_grip", 10)]


def test_x1l_multiepisode_merges_single_root_with_20d_action_and_fixed_timestamps(tmp_path, monkeypatch):
    body, hl, hr = _x1l_names()
    opaque_id = "robot_877e643f21795c5bb8ac6ced9695aed0"
    ep0, src0, l0, r0 = _build_synthetic_episode(
        tmp_path, episode_id="ep0", n_frames=12, robot_type=opaque_id, robot_id=opaque_id,
        body_names=body, hand_left_names=hl, hand_right_names=hr,
        capture_presence_extra={"observation.images.head_depth": True},
        source_shapes_extra={"observation.source_age": [8]},
    )
    ep1, src1, l1, r1 = _build_synthetic_episode(
        tmp_path, episode_id="ep1", n_frames=15, robot_type=opaque_id, robot_id=opaque_id,
        body_names=body, hand_left_names=hl, hand_right_names=hr,
        drift_last_ts=True,
        capture_presence_extra={"observation.images.head_depth": False},
        source_shapes_extra={"observation.source_age": [9]},
    )
    ep2, src2, l2, r2 = _build_synthetic_episode(
        tmp_path, episode_id="ep2", n_frames=10, robot_type=opaque_id, robot_id=opaque_id,
        body_names=body, hand_left_names=hl, hand_right_names=hr,
    )
    packages = {p.receipt.data.data_version_id: p for p in (ep0, ep1, ep2)}
    owner = Mock()
    owner.packages.files.open.side_effect = lambda _identity, version: packages[version]
    owner.collection = CollectionDelivery(owner)
    monkeypatch.setattr("hc_data_platform.episode_store.collection_delivery.episode_records", lambda *a: {})
    monkeypatch.setattr("hc_data_platform.episode_store.collection_delivery._resolve_robot_types", lambda *a: {opaque_id: "X1L"})

    with scoped(src0):
        req = RequestCollectionDelivery(
            members=tuple(CollectionEpisodeSelection(data=p.receipt.data) for p in (ep0, ep1, ep2)),
            output_format="lerobot",
            merge_gripper_into_action=True,
        )
        plan, _, _ = owner.collection.freeze(req, auth=None)
        assert plan.archive_format == "lerobot_collection_zip/4"
        assert plan.merge_gripper_into_action is True
        restored = CollectionDeliveryPlan.model_validate_json(plan.model_dump_json())
        archive = tmp_path / "x1l_train.zip"
        owner.collection.build(restored, tmp_path / "work", archive, {}, lambda: None)

        # Toggle option must produce a distinct job_id
        req_split = req.model_copy(update={"merge_gripper_into_action": False})
        plan_split, _, _ = owner.collection.freeze(req_split, auth=None)
        assert plan_split.job_id != plan.job_id

    out = tmp_path / "extracted"
    with ZipFile(archive) as zf:
        names = zf.namelist()
        assert "episodes.json" not in names
        assert "meta/info.json" in names
        assert "data/chunk-000/file-000.parquet" in names
        assert "data/chunk-000/file-001.parquet" not in names
        zf.extractall(out)

    info = json.loads((out / "meta/info.json").read_bytes())
    assert info["total_episodes"] == 3
    assert info["total_frames"] == 37
    assert info["splits"] == {"train": "0:3"}
    assert info["robot_type"] == "x1l"
    assert info["features"]["action"]["shape"] == [20]
    assert info["features"]["action"]["names"][-2:] == ["left_grip", "right_grip"]
    assert info["features"]["observation.state"]["shape"] == [18]
    for dropped in (
        "action.hand.left", "action.hand.right",
        "observation.left_arm.pose", "observation.left_arm.twist",
        "observation.right_arm.pose", "observation.right_arm.twist",
        "action.left_arm.pose", "action.right_arm.pose",
    ):
        assert dropped not in info["features"]

    table = pq.read_table(out / "data/chunk-000/file-000.parquet")
    assert table.num_rows == 37
    assert table["index"].to_pylist() == list(range(37))
    assert sorted(set(table["episode_index"].to_pylist())) == [0, 1, 2]
    assert table.schema.field("action").type == pa.list_(pa.float32(), 20)

    stats = json.loads((out / "meta/stats.json").read_bytes())
    for stat_key in ("count", "min", "max", "mean", "std", "q01", "q10", "q50", "q90", "q99"):
        assert stat_key in stats["action"]
        if stat_key != "count":
            assert len(stats["action"][stat_key]) == 20

    ep_meta = pq.read_table(out / EPISODES_PATH).to_pylist()
    expected_by_dvid = {
        ep0.receipt.data.data_version_id: (l0, r0, 12),
        ep1.receipt.data.data_version_id: (l1, r1, 15),
        ep2.receipt.data.data_version_id: (l2, r2, 10),
    }
    ordered_dvids = sorted(expected_by_dvid)
    for row in ep_meta:
        assert row["data/chunk_index"] == 0 and row["data/file_index"] == 0
        assert len(row["stats/action/mean"]) == 20
        sub = table.slice(row["dataset_from_index"], row["length"])
        ts = sub["timestamp"].to_pylist()
        n = row["length"]
        assert ts == [float(np.float32(i / 30)) for i in range(n)]
        assert round(max(ts) * 30) < n
        for cam in ("head", "left_wrist", "right_wrist"):
            assert row[f"videos/observation.images.{cam}/from_timestamp"] == 0.0
            assert row[f"videos/observation.images.{cam}/to_timestamp"] == pytest.approx(n / 30)
        exp_l, exp_r, _ = expected_by_dvid[ordered_dvids[row["episode_index"]]]
        acts = np.asarray(sub["action"].to_pylist(), dtype=np.float32)
        np.testing.assert_allclose(acts[:, 18], exp_l, atol=1e-6)
        np.testing.assert_allclose(acts[:, 19], exp_r, atol=1e-6)


def test_x1_gripper_merge_and_split_option(tmp_path, monkeypatch):
    body_x1 = [f"Joint{i}_{s}" for s in ("R", "L") for i in range(1, 8)] + ["leg_1", "leg_2", "zhi"]
    ep0, src0, _, _ = _build_synthetic_episode(
        tmp_path, episode_id="x1_ep0", n_frames=10, robot_type="x1", robot_id="robot_x1",
        body_names=body_x1, hand_left_names=["L_ban"], hand_right_names=["R_ban"],
        cameras=("head",), task="料框物品抓取",
    )
    owner = Mock()
    owner.packages.files.open.side_effect = lambda _identity, _version: ep0
    owner.collection = CollectionDelivery(owner)
    monkeypatch.setattr("hc_data_platform.episode_store.collection_delivery.episode_records", lambda *a: {})
    monkeypatch.setattr("hc_data_platform.episode_store.collection_delivery._resolve_robot_types", lambda *a: {})

    with scoped(src0):
        # Merged (19-dim)
        req_m = RequestCollectionDelivery(
            members=(CollectionEpisodeSelection(data=ep0.receipt.data),),
            output_format="lerobot",
            merge_gripper_into_action=True,
        )
        plan_m, _, _ = owner.collection.freeze(req_m, auth=None)
        arch_m = tmp_path / "x1_merged.zip"
        owner.collection.build(plan_m, tmp_path / "wm", arch_m, {}, lambda: None)
        with ZipFile(arch_m) as zf:
            info_m = json.loads(zf.read("meta/info.json"))
            assert info_m["robot_type"] == "x1"
            assert info_m["features"]["action"]["shape"] == [19]
            assert info_m["features"]["action"]["names"][-2:] == ["L_ban", "R_ban"]
            assert "action.hand.left" not in info_m["features"]

        # Split (keep action.hand.* but still strip pose/twist)
        req_s = req_m.model_copy(update={"merge_gripper_into_action": False})
        plan_s, _, _ = owner.collection.freeze(req_s, auth=None)
        arch_s = tmp_path / "x1_split.zip"
        owner.collection.build(plan_s, tmp_path / "ws", arch_s, {}, lambda: None)
        with ZipFile(arch_s) as zf:
            info_s = json.loads(zf.read("meta/info.json"))
            assert info_s["features"]["action"]["shape"] == [17]
            assert "action.hand.left" in info_s["features"]
            assert "action.hand.right" in info_s["features"]
            assert "observation.left_arm.pose" not in info_s["features"]
            assert "action.right_arm.pose" not in info_s["features"]


def test_verify_exported_video_frames_rejects_mismatch(tmp_path):
    mp4 = tmp_path / "v.mp4"
    _encode_rgb_mp4(mp4, frames=10, fps=30)
    verify_exported_video_frames(mp4, expected_frames=10, fps=30)
    with pytest.raises(ValueError, match="LEROBOT_VIDEO_FRAME_COUNT_MISMATCH"):
        verify_exported_video_frames(mp4, expected_frames=12, fps=30)
