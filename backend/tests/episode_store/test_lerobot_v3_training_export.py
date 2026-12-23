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
    CANONICAL_X1_ARM_JOINTS,
    is_unresolved_robot_type,
    merge_gripper_action_array,
    plan_body_joint_selection,
    plan_gripper_merge,
    resolve_clean_robot_type,
    sanitize_waist_action_values,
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


def test_x1l_multiepisode_default_14_to_16d_single_root_and_fixed_timestamps(tmp_path, monkeypatch):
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
        assert plan.archive_format == "lerobot_collection_zip/5"
        assert plan.merge_gripper_into_action is True
        assert plan.include_waist is False
        restored = CollectionDeliveryPlan.model_validate_json(plan.model_dump_json())
        archive = tmp_path / "x1l_train.zip"
        owner.collection.build(restored, tmp_path / "work", archive, {}, lambda: None)

        # Toggle options must produce distinct job_ids
        req_split = req.model_copy(update={"merge_gripper_into_action": False})
        plan_split, _, _ = owner.collection.freeze(req_split, auth=None)
        assert plan_split.job_id != plan.job_id

        req_waist = req.model_copy(update={"include_waist": True})
        plan_waist, _, _ = owner.collection.freeze(req_waist, auth=None)
        assert plan_waist.job_id != plan.job_id

    out = tmp_path / "extracted"
    with ZipFile(archive) as zf:
        names = zf.namelist()
        assert "episodes.json" not in names
        assert "meta/info.json" in names
        assert "data/chunk-000/file-000.parquet" in names
        assert "data/chunk-000/file-001.parquet" not in names
        zf.extractall(out)

    info = json.loads((out / "meta/info.json").read_bytes())
    assert info["codebase_version"] == "v3.0"
    assert info["fps"] == 30 and type(info["fps"]) is int
    assert info["total_episodes"] == 3
    assert info["total_frames"] == 37
    assert info["splits"] == {"train": "0:3"}
    assert info["robot_type"] == "x1l"
    assert info["features"]["observation.state"]["shape"] == [14]
    assert info["features"]["observation.state"]["names"] == list(CANONICAL_X1_ARM_JOINTS)
    assert info["features"]["action"]["shape"] == [16]
    assert info["features"]["action"]["names"] == [*CANONICAL_X1_ARM_JOINTS, "left_grip", "right_grip"]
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
    assert table.schema.field("observation.state").type == pa.list_(pa.float32(), 14)
    assert table.schema.field("action").type == pa.list_(pa.float32(), 16)

    stats = json.loads((out / "meta/stats.json").read_bytes())
    for stat_key in ("count", "min", "max", "mean", "std", "q01", "q10", "q50", "q90", "q99"):
        assert stat_key in stats["action"]
        if stat_key != "count":
            assert len(stats["action"][stat_key]) == 16
            assert len(stats["observation.state"][stat_key]) == 14
    assert stats["action"]["min"][-2:] == [0.0, 0.0]
    assert stats["action"]["max"][-2:] == [1.0, 1.0]

    ep_meta = pq.read_table(out / EPISODES_PATH).to_pylist()
    expected_by_dvid = {
        ep0.receipt.data.data_version_id: (l0, r0, 12),
        ep1.receipt.data.data_version_id: (l1, r1, 15),
        ep2.receipt.data.data_version_id: (l2, r2, 10),
    }
    ordered_dvids = sorted(expected_by_dvid)
    for row in ep_meta:
        assert row["data/chunk_index"] == 0 and row["data/file_index"] == 0
        assert len(row["stats/observation.state/mean"]) == 14
        assert len(row["stats/action/mean"]) == 16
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
        np.testing.assert_allclose(acts[:, 14], exp_l, atol=1e-6)
        np.testing.assert_allclose(acts[:, 15], exp_r, atol=1e-6)
        assert set(np.unique(acts[:, 14:]).tolist()).issubset({0.0, 1.0})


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
            assert info_m["features"]["observation.state"]["shape"] == [14]
            assert info_m["features"]["action"]["shape"] == [16]
            assert info_m["features"]["action"]["names"][-2:] == ["L_ban", "R_ban"]
            assert "action.hand.left" not in info_m["features"]

        # Whole-body (include_waist=True -> 17 state / 19 action)
        req_w = req_m.model_copy(update={"include_waist": True})
        plan_w, _, _ = owner.collection.freeze(req_w, auth=None)
        arch_w = tmp_path / "x1_waist.zip"
        owner.collection.build(plan_w, tmp_path / "ww", arch_w, {}, lambda: None)
        with ZipFile(arch_w) as zf:
            info_w = json.loads(zf.read("meta/info.json"))
            assert info_w["features"]["observation.state"]["shape"] == [17]
            assert info_w["features"]["action"]["shape"] == [19]

        # Split (keep action.hand.* but still strip waist and pose/twist)
        req_s = req_m.model_copy(update={"merge_gripper_into_action": False})
        plan_s, _, _ = owner.collection.freeze(req_s, auth=None)
        arch_s = tmp_path / "x1_split.zip"
        owner.collection.build(plan_s, tmp_path / "ws", arch_s, {}, lambda: None)
        with ZipFile(arch_s) as zf:
            info_s = json.loads(zf.read("meta/info.json"))
            assert info_s["features"]["observation.state"]["shape"] == [14]
            assert info_s["features"]["action"]["shape"] == [14]
            assert "action.hand.left" in info_s["features"]
            assert "action.hand.right" in info_s["features"]
            assert "observation.left_arm.pose" not in info_s["features"]
            assert "action.right_arm.pose" not in info_s["features"]


def test_include_waist_sanitizes_default_and_stationary_spikes(tmp_path, monkeypatch):
    body, hl, hr = _x1l_names()
    ep, src, _, _ = _build_synthetic_episode(
        tmp_path, episode_id="ep_spike", n_frames=12, robot_type="x1l", robot_id="robot_x1l",
        body_names=body, hand_left_names=hl, hand_right_names=hr,
    )
    # Rewrite episode parquet with stationary waist state and both [-0.45,0.9,-0.45,0.0] and ramp spikes
    pq_path = ep.root / DATA_PATH
    t = pq.read_table(pq_path)
    st = np.asarray(t["observation.state"].to_pylist(), dtype=np.float64)
    ac = np.asarray(t["action"].to_pylist(), dtype=np.float64)
    waist_hold = np.array([-0.1537, 0.1538, 0.5606, 0.0016], dtype=np.float64)
    st[:, 14:] = waist_hold
    ac[:, 14:] = waist_hold
    ac[0:2, 14:] = np.array([-0.45, 0.90, -0.45, 0.0], dtype=np.float64)
    ac[5:7, 14:] = np.array([-0.25, 0.25, 0.45, 0.0], dtype=np.float64)
    t = t.set_column(
        t.column_names.index("observation.state"),
        "observation.state",
        pa.FixedSizeListArray.from_arrays(pa.array(st.reshape(-1), type=pa.float64()), 18),
    )
    t = t.set_column(
        t.column_names.index("action"),
        "action",
        pa.FixedSizeListArray.from_arrays(pa.array(ac.reshape(-1), type=pa.float64()), 18),
    )
    pq.write_table(t, pq_path)
    # Update file entry hash/size in manifest
    new_entries = tuple(
        FileEntry(
            path=e.path,
            size=(ep.root / e.path).stat().st_size,
            sha256=file_hash(ep.root / e.path),
            media_type=e.media_type,
        )
        for e in ep.manifest.files
    )
    new_manifest = ep.manifest.model_copy(update={"files": new_entries})
    ep.manifest = new_manifest
    ep.receipt = ep.receipt.model_copy(
        update={
            "data": ep.receipt.data.model_copy(update={"content_hash": new_manifest.content_hash}),
            "manifest_sha256": new_manifest.content_hash,
        }
    )
    owner = Mock()
    owner.packages.files.open.side_effect = lambda _identity, _version: ep
    owner.collection = CollectionDelivery(owner)
    monkeypatch.setattr("hc_data_platform.episode_store.collection_delivery.episode_records", lambda *a: {})
    monkeypatch.setattr("hc_data_platform.episode_store.collection_delivery._resolve_robot_types", lambda *a: {})

    with scoped(src):
        req = RequestCollectionDelivery(
            members=(CollectionEpisodeSelection(data=ep.receipt.data),),
            output_format="lerobot",
            include_waist=True,
        )
        plan, _, _ = owner.collection.freeze(req, auth=None)
        arch = tmp_path / "waist_clean.zip"
        owner.collection.build(plan, tmp_path / "wc", arch, {}, lambda: None)

    with ZipFile(arch) as zf:
        info = json.loads(zf.read("meta/info.json"))
        assert info["features"]["observation.state"]["shape"] == [18]
        assert info["features"]["action"]["shape"] == [20]
        import io as _io
        out_t = pq.read_table(_io.BytesIO(zf.read("data/chunk-000/file-000.parquet")))
        out_ac = np.asarray(out_t["action"].to_pylist(), dtype=np.float64)
        out_st = np.asarray(out_t["observation.state"].to_pylist(), dtype=np.float64)
        np.testing.assert_allclose(out_ac[:, 14:18], out_st[:, 14:18], atol=1e-6)

    # Genuine moving waist (ptp >= 0.01) keeps real commands (while still stripping default spike)
    plan_b = plan_body_joint_selection(
        {"names": body, "units": ["rad"] * 18}, include_waist=True
    )
    moving_st = np.tile(waist_hold, (6, 1))
    moving_st[:, 0] = np.linspace(-0.2, 0.2, 6)
    moving_ac = moving_st.copy()
    moving_ac[2] = np.array([-0.45, 0.90, -0.45, 0.0])
    moving_ac[4, 0] += 0.12
    full_st = np.zeros((6, 18), dtype=np.float64)
    full_ac = np.zeros((6, 18), dtype=np.float64)
    full_st[:, 14:] = moving_st
    full_ac[:, 14:] = moving_ac
    san = sanitize_waist_action_values(full_ac, full_st, plan_b, plan_b, state_waist_stationary=False)
    np.testing.assert_allclose(san[2, 14:], moving_st[2], atol=1e-6)
    assert san[4, 14] == pytest.approx(moving_st[4, 0] + 0.12)


def test_gripper_thumb_fallback_and_nan_rejection():
    body, _, _ = _x1l_names()
    thumb_only_features = {
        "action": {"shape": [18], "names": body, "units": ["rad"] * 18},
        "action.hand.left": {"shape": [1], "names": ["L_thumb_mcp_joint"], "units": ["rad"]},
        "action.hand.right": {"shape": [1], "names": ["R_thumb_mcp_joint"], "units": ["rad"]},
    }
    plan_t = plan_gripper_merge({
        "action": thumb_only_features["action"],
        "action.hand.left": {"shape": [2], "names": ["L_index_pip_joint", "L_thumb_mcp_joint"]},
        "action.hand.right": {"shape": [2], "names": ["R_index_pip_joint", "R_thumb_mcp_joint"]},
    })
    assert plan_t is not None
    assert [(a.mode, a.out_name) for a in plan_t.axes] == [("abs_threshold", "left_grip"), ("abs_threshold", "right_grip")]
    raw_t = pa.table({
        "action": pa.FixedSizeListArray.from_arrays(pa.array(np.zeros(4 * 18, dtype=np.float32)), 18),
        "action.hand.left": pa.FixedSizeListArray.from_arrays(pa.array(np.array([0.0, 0.1, 0.0, -0.5, 0.0, 0.46, 0.0, 0.44], dtype=np.float32)), 2),
        "action.hand.right": pa.FixedSizeListArray.from_arrays(pa.array(np.array([0.0, 0.5, 0.0, 0.0, 0.0, -0.9, 0.0, 0.2], dtype=np.float32)), 2),
    })
    merged = merge_gripper_action_array(raw_t, plan_t, pa.list_(pa.float32(), 20))
    arr = np.asarray(merged.to_pylist(), dtype=np.float32)
    np.testing.assert_array_equal(arr[:, 18], [0.0, 1.0, 1.0, 0.0])
    np.testing.assert_array_equal(arr[:, 19], [1.0, 0.0, 1.0, 0.0])

    # NaN in gripper_bin falls back to L_thumb_mcp_joint; unfillable NaN raises
    plan_f = plan_gripper_merge({
        "action": thumb_only_features["action"],
        "action.hand.left": {"shape": [2], "names": ["L_thumb_mcp_joint", "gripper_bin"]},
    })
    raw_ok = pa.table({
        "action": pa.FixedSizeListArray.from_arrays(pa.array(np.zeros(2 * 18, dtype=np.float32)), 18),
        "action.hand.left": pa.FixedSizeListArray.from_arrays(pa.array(np.array([0.8, np.nan, 0.1, 1.0], dtype=np.float32)), 2),
    })
    arr_ok = np.asarray(merge_gripper_action_array(raw_ok, plan_f, pa.list_(pa.float32(), 19)).to_pylist(), dtype=np.float32)
    np.testing.assert_array_equal(arr_ok[:, 18], [1.0, 1.0])

    raw_bad = pa.table({
        "action": pa.FixedSizeListArray.from_arrays(pa.array(np.zeros(1 * 18, dtype=np.float32)), 18),
        "action.hand.left": pa.FixedSizeListArray.from_arrays(pa.array(np.array([np.nan, np.nan], dtype=np.float32)), 2),
    })
    with pytest.raises(ValueError, match="LEROBOT_GRIPPER_NON_FINITE"):
        merge_gripper_action_array(raw_bad, plan_f, pa.list_(pa.float32(), 19))


def test_legacy_v4_archive_keeps_waist_on_replay(tmp_path, monkeypatch):
    from hc_data_platform.episode_store.export_formats import from_archive

    body, hl, hr = _x1l_names()
    ep, src, _, _ = _build_synthetic_episode(
        tmp_path, episode_id="ep_v4", n_frames=8, robot_type="x1l", robot_id="robot_x1l",
        body_names=body, hand_left_names=hl, hand_right_names=hr,
    )
    adapter = from_archive("lerobot_collection_zip/4")
    with scoped(src):
        from hc_data_platform.episode_store.internal.collection_export_models import CollectionSource
        manifest, _ = adapter.writer(
            tmp_path / "v4_out",
            [CollectionSource(ep)],
            storage=None,
            modalities="rgb",
            checkpoint=lambda: None,
        )
    info = json.loads((tmp_path / "v4_out/meta/info.json").read_bytes())
    assert info["features"]["observation.state"]["shape"] == [18]
    assert info["features"]["action"]["shape"] == [20]


def test_verify_exported_video_frames_rejects_mismatch(tmp_path, monkeypatch):
    mp4 = tmp_path / "v.mp4"
    _encode_rgb_mp4(mp4, frames=10, fps=30)
    verify_exported_video_frames(mp4, expected_frames=10, fps=30)
    with pytest.raises(ValueError, match="LEROBOT_VIDEO_FRAME_COUNT_MISMATCH"):
        verify_exported_video_frames(mp4, expected_frames=12, fps=30)

    # Simulate missing stream.frames header (== 0): must demux-count packets and still catch mismatch
    import av
    real_open = av.open

    class _ZeroFrameStream:
        def __init__(self, s):
            self._s = s
            self.frames = 0
            self.average_rate = s.average_rate
            self.duration = s.duration
            self.time_base = s.time_base

    class _WrapContainer:
        def __init__(self, c):
            self._c = c
            self.streams = SimpleNamespace(video=[_ZeroFrameStream(c.streams.video[0])])

        def demux(self, stream):
            return self._c.demux(stream._s)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return self._c.__exit__(*a)

    monkeypatch.setattr(av, "open", lambda path: _WrapContainer(real_open(path)))
    verify_exported_video_frames(mp4, expected_frames=10, fps=30)
    with pytest.raises(ValueError, match="LEROBOT_VIDEO_FRAME_COUNT_MISMATCH"):
        verify_exported_video_frames(mp4, expected_frames=11, fps=30)
