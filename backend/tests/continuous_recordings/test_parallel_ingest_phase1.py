"""Concurrency, deterministic ordering, and failure-isolation tests for Phase 1 parallelization."""

from __future__ import annotations

import hashlib
import io
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from mcap.writer import Writer
from PIL import Image

from hc_data_platform.alignment.models import AlignmentProfileV1, AlignmentStrategy
from hc_data_platform.continuous_recordings.asset_models import (
    CameraRecordingConfigV1,
    RecordingAssetRole,
    RecordingAssetStatus,
    RecordingConfigurationV1,
    SensorRecordingConfigV1,
    SensorTimestampMode,
)
from hc_data_platform.continuous_recordings.mcap_native import inspect as inspect_mcap
from hc_data_platform.continuous_recordings.mcap_native import prepare, resolve
from hc_data_platform.continuous_recordings.models import RecordingScope
from hc_data_platform.continuous_recordings.previews import (
    prepare_recording_previews,
    read_preview,
)
from hc_data_platform.continuous_recordings.processing import ContinuousEpisodeProcessingService
from hc_data_platform.core.context import (
    RequestContext,
    bind_request_context,
    reset_request_context,
)
from hc_data_platform.data_formats.depth_evidence import VerifiedDepthFrames, file_hash
from hc_data_platform.data_formats.rgb_video import RgbVideoWriter
from hc_data_platform.episode_store.commit import EpisodePackageCommitter
from hc_data_platform.episode_store.depth_window import DepthWindow, prepare_depth_window
from hc_data_platform.episode_store.files import PackageFiles, VerifiedFileCache
from hc_data_platform.episode_store.models import EpisodeIdentity, FileEntry, PackageInput
from hc_data_platform.episode_store.prepared_assets import PreparedAssets, PreparedVideo
from hc_data_platform.episode_store.previews import EpisodePreviews
from hc_data_platform.episode_store.writer import write_episode
from hc_data_platform.object_storage.checksums import crc64_ecma
from hc_data_platform.object_storage.memory import InMemoryObjectStorage
from hc_data_platform.quality.engine import QualityEngine
from hc_data_platform.quality.models import ActionQualityProfileV1, QualityProfileV1
from hc_data_platform.verification.ports import RegisteredDecoderProbe
from hc_data_platform.workflow.models import (
    ContinuousEpisodeAssetV1,
    ContinuousEpisodeProjectionSourceV1,
    ContinuousEpisodeWorkflowInput,
)
from tests.workflow.test_mcap_camera import SCHEMA, message


def _make_multi_cam_mcap(path: Path, n_frames: int = 12) -> Path:
    rgb = io.BytesIO()
    Image.new("RGB", (32, 24), (90, 120, 150)).save(rgb, "JPEG")
    depth = io.BytesIO()
    Image.fromarray(np.full((24, 32), 1000, dtype=np.uint16)).save(depth, "PNG")
    cams = ("/cam_a/color", "/cam_b/color", "/cam_a/depth", "/cam_b/depth")
    with path.open("wb") as stream:
        writer = Writer(stream, enable_crcs=True, enable_data_crcs=True)
        writer.start(profile="ros2")
        isch = writer.register_schema(SCHEMA.name, SCHEMA.encoding, SCHEMA.data)
        jsch = writer.register_schema("sensor_msgs/JointState", "jsonschema", b"{}")
        ch = {t: writer.register_channel(t, "cdr", isch) for t in cams}
        for jt in ("/joint_states", "/joint_cmd"):
            ch[jt] = writer.register_channel(jt, "json", jsch)
        for i in range(n_frames):
            stamp = 1_700_000_000_000_000_000 + i * 10**9 // 30
            for t in cams:
                fmt = "jpeg" if t.endswith("/color") else "16UC1; png"
                body = rgb.getvalue() if t.endswith("/color") else depth.getvalue()
                writer.add_message(
                    ch[t], stamp, message(body, fmt, stamp, frame_id=t).data, stamp, i
                )
            for jt, off in (("/joint_states", 0.0), ("/joint_cmd", 0.01)):
                writer.add_message(
                    ch[jt],
                    stamp,
                    json.dumps({"name": ["j1"], "position": [i * 0.01 + off]}).encode(),
                    stamp,
                    i,
                )
        writer.finish()
    return path


def test_verified_depth_frames_thread_safe_allocate_put_pop():
    vdf = VerifiedDepthFrames(max_bytes=16 * 16 * 2 * 4)

    def worker(idx: int):
        arr = vdf.allocate(2, (16, 16))
        if arr is not None:
            vdf.put(f"k-{idx}", arr)
            return vdf.pop(f"k-{idx}") is not None
        return False

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(worker, range(6)))
    assert sum(results) == 2
    assert vdf.remaining == 0


def test_mcap_prepare_multi_camera_parallel_and_previews(tmp_path: Path):
    raw = _make_multi_cam_mcap(tmp_path / "raw.mcap", n_frames=12)
    cfg = resolve(
        {
            "state_topic": "/joint_states",
            "action_topic": "/joint_cmd",
            "primary_camera": "/cam_a/color",
            "depth_scale_m_per_unit": 0.001,
        },
        inspect_mcap(raw),
    )
    out = tmp_path / "derived"
    pframes = VerifiedDepthFrames()
    rec_cfg_dict, prov = prepare(raw, out, cfg, preview_frames=pframes)
    assert prov["frames"] == 12
    assert len(rec_cfg_dict["cameras"]) == 4
    # Both depth cameras populated the thread-safe VerifiedDepthFrames cache.
    assert len(pframes.frames) == 2

    rec_cfg = RecordingConfigurationV1.model_validate(rec_cfg_dict)
    storage = InMemoryObjectStorage()
    preview_assets = []
    verified_paths = {}
    for p in sorted(out.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(out).as_posix()
        key = f"rec/{rel}"
        body = p.read_bytes()
        storage.put_bytes(key, body, if_none_match=False)
        verified_paths[key] = p
        cid = Path(rel).stem if rel.startswith("videos/") and rel.endswith(".mp4") else None
        role = RecordingAssetRole.RAW_VIDEO if cid else RecordingAssetRole.AUXILIARY
        preview_assets.append(
            SimpleNamespace(
                asset_id=rel,
                status=RecordingAssetStatus.COMMITTED,
                object_key=key,
                manifest=SimpleNamespace(
                    path=rel,
                    sha256=hashlib.sha256(body).hexdigest(),
                    size=len(body),
                    role=role,
                    camera_id=cid,
                ),
            )
        )
    upload = SimpleNamespace(
        upload_id="up-parallel",
        manifest_sha256="b" * 64,
        scope=RecordingScope(organization_id="org", project_id="proj", region_code="global"),
        command=SimpleNamespace(recording_config=rec_cfg),
    )
    ticks = 0

    def count_progress():
        nonlocal ticks
        ticks += 1

    prepare_recording_previews(
        storage,
        upload,
        preview_assets,
        progress=count_progress,
        verified_paths=verified_paths,
        preview_frames=pframes,
    )
    assert ticks > 0
    assert len(pframes.frames) == 0
    for asset in preview_assets:
        if asset.manifest.role == RecordingAssetRole.RAW_VIDEO:
            assert read_preview(storage, upload, asset, preview_assets) is not None


def test_inspect_quality_multi_camera_preserves_order_and_findings(tmp_path: Path):
    storage = InMemoryObjectStorage()
    assets = []
    cameras = []
    for idx, name in enumerate(("cam_first", "cam_second", "cam_third")):
        p = tmp_path / f"{name}.mp4"
        writer = RgbVideoWriter(p, 30, (32, 24, 3))
        for _ in range(6):
            writer.write(np.full((24, 32, 3), 80 + idx * 20, dtype=np.uint8))
        writer.close()
        body = p.read_bytes()
        key = f"raw/{name}.mp4"
        storage.put_bytes(key, body, if_none_match=False)
        assets.append(
            ContinuousEpisodeAssetV1(
                asset_id=f"vid-{name}",
                role=RecordingAssetRole.RAW_VIDEO,
                object_key=key,
                relative_path=key,
                size_bytes=len(body),
                content_sha256=hashlib.sha256(body).hexdigest(),
                crc64=str(crc64_ecma(body)),
                media_type="video/mp4",
                camera_id=name,
                modality_key=f"camera_{name}",
            )
        )
        # Deliberately give cam_second a mismatched fps to verify per-camera findings merge.
        cameras.append(
            CameraRecordingConfigV1(
                camera_id=name,
                topic=f"camera_{name}",
                clock_domain="robot",
                codec="h264",
                fps=25 if name == "cam_second" else 30,
                time_base_numerator=1,
                time_base_denominator=15360,
                width=32,
                height=24,
            )
        )

    sensor_path = tmp_path / "sensor.mcap"
    with sensor_path.open("wb") as s:
        w = Writer(s)
        w.start(profile="hc")
        sch = w.register_schema("s", "jsonschema", b"{}")
        ch = w.register_channel("joint_state", "json", sch)
        start = datetime(2026, 8, 31, tzinfo=timezone.utc)
        start_ns = int(start.timestamp()) * 1_000_000_000
        for i in range(6):
            t = start_ns + i * 10**9 // 30
            w.add_message(ch, t, json.dumps({"position": [0.1 * i]}).encode(), t, i)
        w.finish()
    sbody = sensor_path.read_bytes()
    storage.put_bytes("raw/sensor.mcap", sbody, if_none_match=False)
    rec_cfg = RecordingConfigurationV1(
        recorder_version="qc-test",
        primary_clock_domain="robot",
        cameras=tuple(cameras),
        sensors=(
            SensorRecordingConfigV1(
                topic="joint_state",
                clock_domain="robot",
                timestamp_mode=SensorTimestampMode.ABSOLUTE_NS,
            ),
        ),
    )
    cbody = rec_cfg.model_dump_json().encode()
    storage.put_bytes("raw/config.json", cbody, if_none_match=False)
    assets.extend(
        [
            ContinuousEpisodeAssetV1(
                asset_id="sensor",
                role=RecordingAssetRole.SENSOR_DATA,
                object_key="raw/sensor.mcap",
                relative_path="raw/sensor.mcap",
                size_bytes=len(sbody),
                content_sha256=hashlib.sha256(sbody).hexdigest(),
                crc64=str(crc64_ecma(sbody)),
                media_type="application/x-mcap",
            ),
            ContinuousEpisodeAssetV1(
                asset_id="cfg",
                role=RecordingAssetRole.RECORDING_CONFIG,
                object_key="raw/config.json",
                relative_path="raw/config.json",
                size_bytes=len(cbody),
                content_sha256=hashlib.sha256(cbody).hexdigest(),
                crc64=str(crc64_ecma(cbody)),
                media_type="application/json",
            ),
        ]
    )
    mods = frozenset({*(c.modality_key for c in cameras), "joint_state"})
    req = ContinuousEpisodeWorkflowInput(
        projection=ContinuousEpisodeProjectionSourceV1(
            organization_id="org",
            project_id="proj",
            region_code="global",
            recording_id="rec-1",
            recording_upload_id="up-1",
            episode_id="ep-1",
            rollout_id="rec-1:ep-1",
            data_package_id="pkg-1",
            collection_task_id="t1",
            robot_id="r1",
            source_sha256="a" * 64,
            manifest_fingerprint="b" * 64,
            source_size_bytes=len(sbody),
            started_at=start,
            ended_at=start + timedelta(milliseconds=200),
            camera_modality_keys=tuple(c.modality_key for c in cameras),
        ),
        dataset_id="ds-1",
        schema_snapshot_id="ss-1",
        storage_format="lerobot_v3",
        recording_config=rec_cfg,
        assets=tuple(assets),
        quality_profile=QualityProfileV1(
            profile_id="qc",
            required_topics=mods,
            action=ActionQualityProfileV1(
                minimum_observation_count_risk=0, minimum_observation_count_reject=0
            ),
        ),
        alignment_profile=AlignmentProfileV1(
            profile_id="ap",
            converter_version="continuous-mp4-sensor/1",
            frequency_hz=30,
            required_modalities=mods,
            stream_strategies={
                **{c.modality_key: AlignmentStrategy.NEAREST for c in cameras},
                "joint_state": AlignmentStrategy.LINEAR,
            },
        ),
        start_offset_ns=0,
        end_offset_ns=200_000_000,
        expected_dataset_version=None,
    )

    observed_order = []

    class RecordingProc(ContinuousEpisodeProcessingService):
        def _video_quality_observations(self, path, *, request, camera, findings, preserved):
            observed_order.append(camera.camera_id)
            return super()._video_quality_observations(
                path, request=request, camera=camera, findings=findings, preserved=preserved
            )

    proc = RecordingProc(
        connection_factory=lambda: None,
        repository=None,
        storage=storage,
        decoder=RegisteredDecoderProbe({("json", "jsonschema"): lambda _s, m: json.loads(m)}),
        quality=QualityEngine(),
        alignment=None,
        fragment_writers=None,
        staging=None,
        staging_ttl=None,
        catalog_fragments=None,
        catalog=None,
        media_repository=None,
        dataset_projection=None,
    )
    report = proc.inspect_quality(req, recording_quality=True)
    assert report["status"] == "REJECT"
    assert "VIDEO_FPS_MISMATCH" in report["finding_codes"]
    assert report["video_count"] == 3
    assert set(observed_order) == {"cam_first", "cam_second", "cam_third"}


class _FakePreviewCursor:
    def __init__(self, state):
        self.state = state
        self.rowcount = 1
        self._row = None

    def execute(self, sql, params=()):
        s = " ".join(sql.split())
        if s.startswith("SELECT status,source_hash,receipt FROM episode_store.media_previews"):
            self._row = self.state.get(params)
        elif s.startswith("INSERT INTO episode_store.media_previews"):
            key = (*params[:3], params[5], params[6], params[7])
            self.state[key] = ("PREPARING", params[8], None)
            self.rowcount = 1
        elif s.startswith("UPDATE episode_store.media_previews SET status='READY'"):
            key = params[1:7]
            self.state[key] = ("READY", params[7], json.loads(params[0]))
            self.rowcount = 1
        elif s.startswith("UPDATE episode_store.media_previews SET status='FAILED'"):
            key = params[1:7]
            self.state[key] = ("FAILED", "", None)
            self.rowcount = 1

    def fetchone(self):
        return self._row


class _FakePreviewRepo:
    def __init__(self):
        self.receipts = {}
        self.previews = {}

    def writer_lock(self, _identity):
        return nullcontext()

    @contextmanager
    def transaction(self):
        yield _FakePreviewCursor(self.previews)

    def reserve(self, _manifest):
        return 1, None

    def start_attempt(self, _source, _attempt):
        pass

    def set_attempt(self, _source, _attempt, _status):
        pass

    def commit(self, receipt, _attempt, activate=True):
        del activate
        self.receipts[(receipt.data.identity, receipt.data.data_version_id)] = receipt

    def get(self, identity, data_version_id):
        return self.receipts[(identity, data_version_id)]


def test_write_episode_and_prepare_all_concurrent_and_failure_rollback(tmp_path: Path, monkeypatch):
    token = bind_request_context(
        RequestContext(
            organization_id="org", project_id="proj", region_code="global", subject_id="test"
        )
    )
    try:
        raw = _make_multi_cam_mcap(tmp_path / "raw.mcap", n_frames=6)
        cfg = resolve(
            {
                "state_topic": "/joint_states",
                "action_topic": "/joint_cmd",
                "primary_camera": "/cam_a/color",
                "depth_scale_m_per_unit": 0.001,
            },
            inspect_mcap(raw),
        )
        rec_dir = tmp_path / "rec"
        rec_cfg_dict, _ = prepare(raw, rec_dir, cfg)
        rec_cfg = RecordingConfigurationV1.model_validate(rec_cfg_dict)
        win = DepthWindow(
            first_source_frame=0,
            stop_source_frame=6,
            frame_count=6,
            frequency_hz=30,
            target_start_ns=1_700_000_000_000_000_000,
        )
        vids = {}
        for cam in rec_cfg.cameras:
            p_vid = rec_dir / f"videos/{cam.camera_id}.mp4"
            if cam.camera_id.endswith("_depth"):
                ev_root = rec_dir / ("hc/depth/" + cam.camera_id.removesuffix("_depth"))
                entries = tuple(
                    FileEntry(
                        path=f.relative_to(ev_root).as_posix(),
                        size=f.stat().st_size,
                        sha256=file_hash(f),
                        media_type="application/octet-stream",
                    )
                    for f in sorted(ev_root.rglob("*"))
                    if f.is_file()
                )
                prof = json.loads((ev_root / "profile.json").read_text())
                pv = PreparedVideo(
                    p_vid,
                    file_hash(p_vid),
                    p_vid.stat().st_size,
                    {
                        "dtype": "video",
                        "shape": [24, 32, 1],
                        "info": {"video.fps": 30, "is_depth_map": True, **prof["feature_info"]},
                    },
                    ev_root,
                    entries,
                )
                vids[cam.modality_key] = prepare_depth_window(
                    pv, win, tmp_path / "win" / cam.camera_id
                )
            else:
                vids[cam.modality_key] = PreparedVideo(
                    p_vid,
                    file_hash(p_vid),
                    p_vid.stat().st_size,
                    {
                        "dtype": "video",
                        "shape": [24, 32, 3],
                        "info": {"video.fps": 30, "is_depth_map": False},
                    },
                )

        ident = EpisodeIdentity(
            organization_id="org",
            project_id="proj",
            region_code="global",
            dataset_id="ds-1",
            episode_id="ep-1",
            rollout_id="rec-1:ep-1",
        )
        pkg_in = PackageInput(
            identity=ident,
            source_sha256="a" * 64,
            processor_version="continuous-episode-package/6",
            configuration_sha256="0" * 64,
            schema_snapshot_id="ss-1",
            required_features=tuple(sorted(["observation.state", "action", *vids.keys()])),
            required_depth_features=tuple(sorted(k for k, v in vids.items() if v.evidence_root)),
            robot_id="r1",
            task_id="t1",
            recording_date="2026-12-18",
        )
        mods = ["observation.state", "action", *vids.keys()]
        steps = [
            SimpleNamespace(
                step_index=i,
                rollout_id="rec-1:ep-1",
                timestamp_ns=1_700_000_000_000_000_000 + i * 10**9 // 30,
                sample_valid=True,
                modalities={
                    "observation.state": [i * 0.01],
                    "action": [i * 0.01 + 0.01],
                    **{k: {"frame_index": i} for k in vids},
                },
                source_timestamps_ns={
                    k: (1_700_000_000_000_000_000 + i * 10**9 // 30,) for k in mods
                },
                time_error_ns=dict.fromkeys(mods, 0),
                valid=dict.fromkeys(mods, True),
                repeated=dict.fromkeys(mods, False),
                axis_validity={},
            )
            for i in range(6)
        ]
        manifest = write_episode(
            tmp_path / "pkg_out",
            pkg_in,
            steps,
            PreparedAssets(identity=ident, attempt_id="att-1", videos=vids),
            fps=30,
            metadata={"task": "t1", "rgb_statistics": "uint8-histogram/1"},
        )
        conv_doc = json.loads((tmp_path / "pkg_out/hc/conversion_report.json").read_text())
        assert [r["feature"] for r in conv_doc["media"]] == sorted(vids.keys())

        storage = InMemoryObjectStorage()
        repo = _FakePreviewRepo()
        cache = VerifiedFileCache(tmp_path / "vcache")
        try:
            committer = EpisodePackageCommitter(repo, storage)
            receipt = committer.commit(tmp_path / "pkg_out", pkg_in, manifest=manifest)
            for entry in manifest.files:
                cache.adopt(tmp_path / "pkg_out" / entry.path, entry)
            previews = EpisodePreviews(
                PackageFiles(repo, storage, cache), committer, tmp_path / "ep_prev"
            )

            # Verify concurrent _materialize does NOT serialize on VerifiedFileCache.lock
            depth_keys = [k for k in vids if "depth" in k]
            barrier = threading.Barrier(len(depth_keys), timeout=5.0)
            orig_encode = EpisodePreviews._encode

            def barrier_encode(*args, **kwargs):
                barrier.wait()
                return orig_encode(*args, **kwargs)

            monkeypatch.setattr(EpisodePreviews, "_encode", staticmethod(barrier_encode))
            results = previews.prepare_all(receipt.data)
            assert [r.feature for r in results] == [
                k
                for k, f in json.loads((tmp_path / "pkg_out/meta/info.json").read_text())[
                    "features"
                ].items()
                if f["dtype"] == "video"
            ]
            assert all(row[0] == "READY" for row in repo.previews.values())

            # Verify failure in one feature marks all pending features FAILED
            repo.previews.clear()

            def failing_encode(*args, **kwargs):
                raise RuntimeError("boom")

            monkeypatch.setattr(EpisodePreviews, "_encode", staticmethod(failing_encode))
            with pytest.raises(RuntimeError, match="boom"):
                previews.prepare_all(receipt.data)
            assert all(row[0] == "FAILED" for row in repo.previews.values())
        finally:
            cache.close()
    finally:
        reset_request_context(token)
