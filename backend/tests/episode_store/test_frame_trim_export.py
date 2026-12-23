"""End-to-end export test verifying approved exclusions sync-crop parquet + 3 RGB videos."""

from __future__ import annotations

import json
import subprocess
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from zipfile import ZipFile

import av
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from hc_data_platform.continuous_recordings.frame_trimming import (
    CANONICAL_DUAL_ARM_JOINTS,
    detect_package_static_trim,
)
from hc_data_platform.data_formats.depth_evidence import file_hash
from hc_data_platform.data_formats.lerobot_format import make_task_table
from hc_data_platform.data_formats.video import inspect_video
from hc_data_platform.data_formats.lerobot_layout import DATA_PATH, EPISODES_PATH, VIDEO_PATH
from hc_data_platform.episode_store.collection_delivery import CollectionDelivery
from hc_data_platform.episode_store.collection_delivery_models import (
    ApprovedExclusionSpan,
    CollectionDeliveryPlan,
    CollectionEpisodeSelection,
    RequestCollectionDelivery,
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


def _encode_rgb_mp4(path: Path, frames: int, fps: int = 30) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-y", "-nostdin", "-v", "error",
            "-f", "lavfi", "-i", f"color=c=green:s=64x48:r={fps}",
            "-frames:v", str(frames),
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-g", "2",
            str(path),
        ],
        check=True,
    )


def _build_episode_pkg(base: Path, episode_id: str, states: np.ndarray, fps: int = 30):
    root = base / episode_id
    root.mkdir(parents=True, exist_ok=True)
    n_frames, dim = states.shape
    body_names = [*CANONICAL_DUAL_ARM_JOINTS, "JGJ_Joint", "QGJ_Joint", "YGJ_Joint", "QG_Joint"]
    timestamps = [i / fps for i in range(n_frames)]

    table = pa.table(
        {
            "index": pa.array(list(range(n_frames)), type=pa.int64()),
            "frame_index": pa.array(list(range(n_frames)), type=pa.int64()),
            "episode_index": pa.array([0] * n_frames, type=pa.int64()),
            "task_index": pa.array([0] * n_frames, type=pa.int64()),
            "timestamp": pa.array(timestamps, type=pa.float64()),
            "observation.state": pa.FixedSizeListArray.from_arrays(
                pa.array(states.reshape(-1), type=pa.float64()), dim
            ),
            "action": pa.FixedSizeListArray.from_arrays(
                pa.array(states.reshape(-1), type=pa.float64()), dim
            ),
            "hc.timestamp_ns": pa.array(
                [round(i * 1_000_000_000 / fps) for i in range(n_frames)], type=pa.int64()
            ),
            "hc.sample_valid": pa.array([True] * n_frames, type=pa.bool_()),
        }
    )
    (root / DATA_PATH).parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(table, root / DATA_PATH)
    (root / "meta").mkdir(parents=True, exist_ok=True)
    pq.write_table(make_task_table(["x1l 翻包"]), root / "meta/tasks.parquet")

    features = {
        "index": {"dtype": "int64", "shape": [1], "names": None},
        "frame_index": {"dtype": "int64", "shape": [1], "names": None},
        "episode_index": {"dtype": "int64", "shape": [1], "names": None},
        "task_index": {"dtype": "int64", "shape": [1], "names": None},
        "timestamp": {"dtype": "float64", "shape": [1], "names": None},
        "observation.state": {"dtype": "float64", "shape": [dim], "names": body_names, "units": ["rad"] * dim},
        "action": {"dtype": "float64", "shape": [dim], "names": body_names, "units": ["rad"] * dim},
    }
    stats = {}
    for col in ("observation.state", "action"):
        m = Moments()
        m.add(states.tolist())
        stats[col] = m.document()

    for cam in ("head", "left_wrist", "right_wrist"):
        key = f"observation.images.{cam}"
        mp4_path = root / VIDEO_PATH.format(video_key=key, chunk_index=0, file_index=0)
        _encode_rgb_mp4(mp4_path, n_frames, fps)
        _, stats[key] = inspect_video(mp4_path, frame_count=n_frames, fps=fps)
        features[key] = {
            "dtype": "video",
            "shape": [48, 64, 3],
            "names": ["height", "width", "channels"],
            "info": {
                "video.fps": float(fps),
                "video.height": 48,
                "video.width": 64,
                "video.channels": 3,
                "video.codec": "h264",
                "video.pix_fmt": "yuv420p",
            },
        }

    info = {
        "codebase_version": "v3.0",
        "robot_type": "x1l",
        "total_episodes": 1,
        "total_frames": n_frames,
        "total_tasks": 1,
        "fps": fps,
        "splits": {"train": "0:1"},
        "data_path": "data/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet",
        "video_path": "videos/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}.mp4",
        "features": features,
        "hc.media_frame_count": n_frames,
        "hc.feature_mapping": {},
    }
    (root / "meta/info.json").write_bytes(canonical(info))
    (root / "meta/stats.json").write_bytes(canonical(stats))
    (root / EPISODES_PATH).parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(
        pa.Table.from_pylist(
            [
                {
                    "episode_index": 0,
                    "tasks": ["x1l 翻包"],
                    "length": n_frames,
                    "data/chunk_index": 0,
                    "data/file_index": 0,
                    "meta/episodes/chunk_index": 0,
                    "meta/episodes/file_index": 0,
                    "dataset_from_index": 0,
                    "dataset_to_index": n_frames,
                }
            ]
        ),
        root / EPISODES_PATH,
    )
    (root / "hc").mkdir(parents=True, exist_ok=True)
    (root / "hc/modalities.json").write_bytes(canonical({"depth": {}}))
    (root / "hc/source.json").write_bytes(
        canonical({"mcap": {"source_origin_ns": 0}, "end_offset_ns": round(n_frames * 1e9 / fps)})
    )

    files = tuple(
        FileEntry(
            path=p.relative_to(root).as_posix(),
            size=p.stat().st_size,
            sha256=file_hash(p),
            media_type="application/octet-stream",
        )
        for p in sorted(root.rglob("*"))
        if p.is_file()
    )
    identity = EpisodeIdentity(
        organization_id="org-1",
        project_id="proj-1",
        region_code="cn-1",
        dataset_id="ds-1",
        episode_id=episode_id,
        rollout_id=f"roll-{episode_id}",
    )
    dv_id = "dv_" + digest({"ep": episode_id})
    pkg_input = PackageInput(
        identity=identity,
        source_sha256=digest({"src": episode_id}),
        processor_version="hc-lerobot-test/1",
        configuration_sha256=digest({"cfg": episode_id}),
        schema_snapshot_id="ss_1",
        required_features=("observation.state", "action"),
        robot_id="robot-x1l",
    )
    manifest = PackageManifest(
        input=pkg_input,
        frame_count=n_frames,
        files=files,
    )
    data = DataVersionRef(
        identity=identity,
        data_version_id=dv_id,
        version=1,
        content_hash=manifest.content_hash,
        schema_snapshot_id="ss_1",
        frame_count=n_frames,
        storage_format="lerobot_v3",
        package_prefix=f"pkg/{episode_id}",
    )
    receipt = CommitReceipt(
        data=data,
        idempotency_key=pkg_input.idempotency_key,
        manifest_sha256=manifest.content_hash,
    )
    return SimpleNamespace(
        root=root,
        receipt=receipt,
        manifest=manifest,
        file=lambda rel: nullcontext(root / rel),
        document=lambda rel: json.loads((root / rel).read_bytes()),
    )


def _count_mp4_frames(path: Path) -> int:
    with av.open(str(path)) as container:
        return sum(1 for _ in container.decode(video=0))


def test_approved_exclusions_sync_crop_parquet_and_three_videos(tmp_path, monkeypatch):
    states_ep0 = np.zeros((60, 18), dtype=np.float64)
    states_ep0[20:45, 7] = np.linspace(0.05, 0.5, 25)
    states_ep0[45:, 7] = 0.0
    ep0 = _build_episode_pkg(tmp_path, "ep0", states_ep0)

    states_ep1 = np.linspace(0.0, 0.4, 20 * 18, dtype=np.float64).reshape(20, 18)
    ep1 = _build_episode_pkg(tmp_path, "ep1", states_ep1)

    det, fps = detect_package_static_trim(
        ep0,
        threshold_rad=0.02,
        head_buffer_frames=5,
        tail_buffer_frames=10,
    )
    assert fps == 30.0
    assert det.exclusions == ((0, 15), (56, 60))

    packages = {p.receipt.data.data_version_id: p for p in (ep0, ep1)}
    owner = Mock()
    owner.packages.files.open.side_effect = lambda _ident, ver: packages[ver]
    owner.annotations = None
    owner.storage = Mock()
    owner.collection = CollectionDelivery(owner)
    monkeypatch.setattr("hc_data_platform.episode_store.collection_delivery.episode_records", lambda *a: {})
    monkeypatch.setattr("hc_data_platform.episode_store.collection_delivery._resolve_robot_types", lambda *a: {})

    with scoped(ep0.receipt.data):
        # 1) Unapproved (no approved exclusions): keeps full 60 frames.
        owner.repository = Mock()
        owner.repository.transaction = None
        req = RequestCollectionDelivery(
            members=(CollectionEpisodeSelection(data=ep0.receipt.data),),
            output_format="lerobot",
            include_waist=True,
        )
        plan_unapproved, _, _ = owner.collection.freeze(req, auth=None)
        assert "approved_exclusions" not in plan_unapproved.members[0].model_dump(mode="json")

        # 2) Approved exclusions on ep0 + untrimmed ep1 merged into single-root LeRobot v3.0 dataset.
        exclusions_map = {
            ep0.receipt.data.data_version_id: (
                ApprovedExclusionSpan(start_step=0, end_step=15),
                ApprovedExclusionSpan(start_step=55, end_step=60),
            )
        }
        monkeypatch.setattr(
            "hc_data_platform.episode_store.collection_delivery._resolve_approved_exclusions",
            lambda *_a, **_kw: exclusions_map,
        )
        req_mixed = RequestCollectionDelivery(
            members=(
                CollectionEpisodeSelection(data=ep0.receipt.data),
                CollectionEpisodeSelection(data=ep1.receipt.data),
            ),
            output_format="lerobot",
            include_waist=True,
        )
        plan_approved, _, _ = owner.collection.freeze(req_mixed, auth=None)
        plan_approved = CollectionDeliveryPlan.model_validate(plan_approved.model_dump(mode="json"))

        out_dir = tmp_path / "export_out"
        zip_path = tmp_path / "export.zip"
        owner.collection.build(plan_approved, out_dir, zip_path, {"job_id": "j1"}, lambda: None)

    extract = tmp_path / "extracted"
    with ZipFile(zip_path) as zf:
        zf.extractall(extract)

    info = json.loads((extract / "meta/info.json").read_text())
    assert info["total_episodes"] == 2
    assert info["total_frames"] == 60  # 40 trimmed ep0 + 20 untrimmed ep1

    data_table = pq.read_table(extract / "data/chunk-000/file-000.parquet")
    assert data_table.num_rows == 60

    ep_rows = data_table.to_pylist()
    # Find whichever episode index corresponds to ep0 (length 40).
    ep_groups: dict[int, list[dict]] = {}
    for row in ep_rows:
        ep_groups.setdefault(row["episode_index"], []).append(row)
    trimmed_rows = next(rows for rows in ep_groups.values() if len(rows) == 40)
    assert [r["frame_index"] for r in trimmed_rows] == list(range(40))
    assert np.allclose(trimmed_rows[0]["observation.state"], states_ep0[15], atol=1e-5)
    assert np.allclose(trimmed_rows[-1]["observation.state"], states_ep0[54], atol=1e-5)
    assert np.isclose(trimmed_rows[0]["timestamp"], 0.0)
    assert np.isclose(trimmed_rows[-1]["timestamp"], np.float32(39 / 30))

    # Verify ALL 3 RGB videos match exact total frame count = 60.
    for cam in ("head", "left_wrist", "right_wrist"):
        vid_dir = extract / f"videos/observation.images.{cam}/chunk-000"
        total_vid_frames = sum(_count_mp4_frames(mp4) for mp4 in sorted(vid_dir.glob("*.mp4")))
        assert total_vid_frames == 60
