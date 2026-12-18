import hashlib
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from hc_data_platform.continuous_recordings import retention
from hc_data_platform.continuous_recordings.derived_cache import DerivedCache
from hc_data_platform.continuous_recordings.mcap_native import prepare
from hc_data_platform.object_storage.memory import InMemoryObjectStorage
from tests.continuous_recordings.test_mcap_native import synthetic_mcap


def test_rebuild_evicted_video_from_frozen_raw_without_publishing(tmp_path):
    raw = synthetic_mcap(tmp_path / "raw.mcap")
    original = {
        "object_key": "raw/capture.mcap",
        "size": raw.stat().st_size,
        "sha256": hashlib.sha256(raw.read_bytes()).hexdigest(),
    }
    cfg = {
        "state_topic": "/joint_states",
        "action_topic": "/joint_cmd",
        "primary_camera": "/color",
        "depth_scale_m_per_unit": 0.001,
        "cameras": [
            {
                "camera_id": "head",
                "topic": "/color",
                "kind": "rgb",
                "message_type": "sensor_msgs/msg/CompressedImage",
            },
            {
                "camera_id": "head_depth",
                "topic": "/depth",
                "kind": "depth",
                "message_type": "sensor_msgs/msg/CompressedImage",
            },
        ],
    }
    baseline = tmp_path / "baseline"
    prepare(raw, baseline, cfg, preserve_source=True)
    relative = "videos/head_depth.mp4"
    expected = (baseline / relative).read_bytes()
    sha = hashlib.sha256(expected).hexdigest()
    ident = "a" * 64
    key = f"derived-mcap/o/p/r/{ident}/{sha}/{relative}"
    store = InMemoryObjectStorage()
    store.objects[original["object_key"]] = raw.read_bytes()
    initial = dict(store.objects)

    @contextmanager
    def connections():
        yield SimpleNamespace(
            execute=lambda *args: SimpleNamespace(
                fetchone=lambda: (
                    original,
                    cfg,
                    {"schema_version": "capture-recording-snapshot/v1"},
                )
            )
        )

    recovery = DerivedCache(store, connections, ("o", "p", "r"), tmp_path / "cache")
    rebuilt = recovery.recover(key, relative, len(expected), sha)
    assert rebuilt.read_bytes() == expected
    assert store.objects == initial
    with pytest.raises(ValueError, match="differs from frozen receipt"):
        recovery.recover(key, relative, len(expected) + 1, sha)
    assert recovery.recover(key, relative, len(expected), sha, force=True) == rebuilt
    assert (
        DerivedCache(store, connections, ("other", "p", "r"), tmp_path).recover(
            key, relative, len(expected), sha
        )
        is None
    )


@pytest.mark.parametrize("corrupt", [False, True])
def test_retirement_verifies_exact_candidate_before_deleting(monkeypatch, corrupt):
    body = b"prepared media"
    key = "derived-mcap/o/p/r/" + "a" * 64 + "/sha/videos/head.mp4"
    item = {"key": key, "size": len(body), "sha256": hashlib.sha256(body).hexdigest()}
    store = InMemoryObjectStorage()
    store.objects = {
        "raw/original": b"raw",
        "episodes/version/native.mcap": b"episode",
        "recording-previews/media.mp4": b"preview",
        key: b"bad" if corrupt else body,
    }
    writes = []

    def execute(sql, params):
        if "UPDATE" in sql:
            writes.append(params)
        return SimpleNamespace(fetchone=lambda: ("asset-id",))

    @contextmanager
    def connections():
        yield SimpleNamespace(execute=execute, commit=lambda: None)

    monkeypatch.setattr(retention, "retirement_plan", lambda *args: [item])
    if corrupt:
        with pytest.raises(Exception):
            retention.retire_recording(connections, store, None, ("o", "p", "r"), "recording", authorize=lambda *args: {"policy_id": "test"})
        assert key in store.objects
        assert not writes
    else:
        assert retention.retire_recording(
            connections, store, None, ("o", "p", "r"), "recording", authorize=lambda *args: {"policy_id": "test"}
        ) == [{**item, "lifecycle": {"policy_id": "test"}}]
        assert key not in store.objects
        assert len(writes) == 1
    assert set(store.objects) >= {
        "raw/original",
        "episodes/version/native.mcap",
        "recording-previews/media.mp4",
    }


def test_pause_after_rebuild_prevents_cache_deletion(monkeypatch):
    body = b'cache'
    store = InMemoryObjectStorage()
    store.objects['cache'] = body
    item = {'key': 'cache', 'size': len(body), 'sha256': hashlib.sha256(body).hexdigest()}
    monkeypatch.setattr(retention, 'retirement_plan', lambda *args: [item])
    calls = iter([{'policy_id':'test'}, None])
    @contextmanager
    def connections():
        yield SimpleNamespace(execute=lambda *args: None)
    assert retention.retire_recording(connections, store, None, ('o','p','r'), 'recording',
                                      authorize=lambda *args: next(calls)) == []
    assert store.objects == {'cache':body}


def test_x1_replay_v3_derived_cache_recovers_rgb_and_selected_mcap(tmp_path):
    from hc_data_platform.hc_lerobot.recording_time import LEROBOT_RECORD_REPLAY_V3
    from tests.publishing.test_hc_logical_grip_projection import archive

    raw = tmp_path / "raw_x1.mcap"
    archive(raw, with_camera=True)
    cfg = {
        "state_topic": "/observation/joint_states",
        "action_topic": "/action/joint_states",
        "primary_camera": "/camera/front/compressed",
        "fps": 100,
    }
    baseline = tmp_path / "baseline"
    prepare(raw, baseline, cfg, training_alignment=LEROBOT_RECORD_REPLAY_V3, preserve_source=True)
    rel = "videos/" + next((baseline / "videos").glob("*.mp4")).name
    expected = (baseline / rel).read_bytes()
    sha = hashlib.sha256(expected).hexdigest()
    original = {
        "object_key": "raw/capture.mcap",
        "size": raw.stat().st_size,
        "sha256": hashlib.sha256(raw.read_bytes()).hexdigest(),
        "training_alignment": LEROBOT_RECORD_REPLAY_V3,
    }
    ident = "b" * 64
    key = f"derived-mcap/o/p/r/{ident}/{sha}/{rel}"
    store = InMemoryObjectStorage()
    store.objects[original["object_key"]] = raw.read_bytes()

    @contextmanager
    def connections():
        yield SimpleNamespace(
            execute=lambda *args: SimpleNamespace(
                fetchone=lambda: (original, cfg, {"schema_version": "capture-recording-snapshot/v1"})
            )
        )

    rebuilt = DerivedCache(store, connections, ("o", "p", "r"), tmp_path / "cache").recover(
        key, rel, len(expected), sha
    )
    assert rebuilt.read_bytes() == expected


def test_retirement_plan_handles_rgb_local_cache_and_pure_oss_fallback(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from uuid import NAMESPACE_URL, uuid5

    from hc_data_platform.continuous_recordings.asset_models import (
        CameraRecordingConfigV1,
        CreateRecordingUploadCommand,
        RecordingAsset,
        RecordingConfigurationV1,
        RecordingScope,
        RecordingUpload,
    )
    from hc_data_platform.core.context import (
        RequestContext,
        bind_request_context,
        reset_request_context,
    )
    from hc_data_platform.episode_store.models import DataVersionRef, EpisodeIdentity

    scope = ("o", "p", "r")
    ident = "c" * 64
    video_bytes = b"dummy-mp4-stream"
    video_sha = hashlib.sha256(video_bytes).hexdigest()
    video_key = f"derived-mcap/o/p/r/{ident}/{video_sha}/videos/head.mp4"
    raw_bytes = b"raw-mcap"
    raw_sha = hashlib.sha256(raw_bytes).hexdigest()
    ep_prefix = "episodes/o/p/r/20260828/robot/task/ep/id-dv_" + "e" * 64
    ep_video_key = f"{ep_prefix}/videos/observation.images.head/chunk-000/file-000.mp4"

    now = datetime.now(timezone.utc)
    uid = uuid5(NAMESPACE_URL, "test-ret-rgb")
    camera = CameraRecordingConfigV1(
        camera_id="head",
        topic="/camera/head/image",
        fps=30,
        width=64,
        height=48,
        codec="h264",
        clock_domain="ros2",
        time_base_denominator=30,
    )
    cfg = RecordingConfigurationV1(
        collection_mode="RGB",
        time_source="RGB_LOG_TIME",
        recorder_version="native-mcap-recording/3",
        primary_clock_domain="ros2",
        cameras=(camera,),
    )
    cmd = CreateRecordingUploadCommand(
        recording_id="rec-1",
        rollout_id="rec-1-ep-1",
        data_package_id="pkg-1",
        collection_task_id="task-1",
        collection_job_id="job-1",
        robot_id="rob-1",
        device_id="rob-1",
        capture_started_at=now,
        capture_ended_at=now + timedelta(seconds=10),
        recording_config=cfg,
        assets=(
            {
                "path": "videos/head.mp4",
                "role": "RAW_VIDEO",
                "camera_id": "head",
                "media_type": "video/mp4",
                "size": len(video_bytes),
                "sha256": video_sha,
            },
            {
                "path": "sensors/robot.mcap",
                "role": "SENSOR_DATA",
                "media_type": "application/mcap",
                "size": len(raw_bytes),
                "sha256": raw_sha,
            },
            {
                "path": "recording-config.json",
                "role": "RECORDING_CONFIG",
                "media_type": "application/json",
                "size": 2,
                "sha256": "2" * 64,
            },
        ),
    )
    upload = RecordingUpload(
        scope=RecordingScope(organization_id="o", project_id="p", region_code="r"),
        upload_id=uid,
        command=cmd,
        manifest_sha256="f" * 64,
        status="COMMITTED",
        created_by="test",
        created_at=now,
        updated_at=now,
    )
    asset = RecordingAsset(
        scope=upload.scope,
        upload_id=uid,
        asset_id=uuid5(uid, "videos/head.mp4"),
        manifest=cmd.assets[0],
        object_key=video_key,
        multipart_upload_id="platform-derived",
        status="COMMITTED",
        committed_at=now,
    )
    ep_ident = EpisodeIdentity(
        organization_id="o",
        project_id="p",
        region_code="r",
        dataset_id="ds-1",
        episode_id="ep",
        rollout_id="rec-1:ep",
    )
    dv = DataVersionRef(
        identity=ep_ident,
        data_version_id="dv_" + "e" * 64,
        version=1,
        content_hash="1" * 64,
        schema_snapshot_id="s-1",
        package_prefix=ep_prefix,
        frame_count=10,
    )
    store = InMemoryObjectStorage()
    store.objects = {
        "raw/capture.mcap": raw_bytes,
        video_key: video_bytes,
        ep_video_key: video_bytes,
    }
    monkeypatch.setattr(retention, "reference_ready", lambda *a: True)

    class FakeRecovery:
        def __init__(self, *a):
            pass

        def recover(self, *a, **k):
            p = tmp_path / "recovered.mp4"
            p.write_bytes(video_bytes)
            return p

    monkeypatch.setattr(retention, "DerivedCache", FakeRecovery)

    pkg = SimpleNamespace(
        receipt=SimpleNamespace(data=dv),
        document=lambda rel: {"hc.media_frame_count": 10, "total_frames": 10},
    )
    packages = SimpleNamespace(files=SimpleNamespace(open=lambda *a: pkg))

    def make_conns(num_episodes):
        ep_rows = [("READY", dv.model_dump(mode="json")) for _ in range(num_episodes)]
        @contextmanager
        def _conns():
            def execute(sql, params=()):
                if "FROM ingest.mcap_processing_files" in sql:
                    return SimpleNamespace(fetchone=lambda: (ident, {"object_key": "raw/capture.mcap", "size": len(raw_bytes), "sha256": raw_sha}, str(uid)))
                if "FROM ingest.recording_episode_processing" in sql:
                    return SimpleNamespace(fetchall=lambda: ep_rows)
                if "FROM ingest.recording_uploads" in sql:
                    return SimpleNamespace(fetchone=lambda: (upload.model_dump(mode="json"),))
                if "FROM ingest.recording_upload_assets" in sql:
                    return SimpleNamespace(fetchall=lambda: [(asset.model_dump(mode="json"),)])
                return SimpleNamespace(fetchone=lambda: None, fetchall=lambda: [])
            yield SimpleNamespace(execute=execute)
        return _conns

    tok = bind_request_context(RequestContext(organization_id="o", project_id="p", region_code="r"))
    try:
        # 1) Pure OSS (local_cache_for None) + 2 sliced episodes -> keep RGB RAW_VIDEO so p23 never 404s.
        monkeypatch.setattr(retention, "local_cache_for", lambda s: None)
        assert retention.retirement_plan(make_conns(2), store, packages, scope, "rec-1") == []

        # 2) Pure OSS + single whole-recording committed episode -> allow retiring RGB RAW_VIDEO safely.
        plan_whole = retention.retirement_plan(make_conns(1), store, packages, scope, "rec-1")
        assert len(plan_whole) == 1 and plan_whole[0]["key"] == video_key

        # 3) With local_cache configured + 2 sliced episodes -> allow retiring RGB RAW_VIDEO via cache rebuild.
        monkeypatch.setattr(retention, "local_cache_for", lambda s: object())
        plan_cached = retention.retirement_plan(make_conns(2), store, packages, scope, "rec-1")
        assert len(plan_cached) == 1 and plan_cached[0]["key"] == video_key
    finally:
        reset_request_context(tok)


def test_video_media_pure_oss_fallback_uses_committed_episode_video():
    from datetime import datetime, timedelta, timezone
    from uuid import NAMESPACE_URL, uuid5

    from hc_data_platform.continuous_recordings.asset_models import (
        CameraRecordingConfigV1,
        CreateRecordingUploadCommand,
        RecordingAsset,
        RecordingConfigurationV1,
        RecordingScope,
        RecordingUpload,
    )
    from hc_data_platform.continuous_recordings.service import ContinuousRecordingService

    now = datetime.now(timezone.utc)
    uid = uuid5(NAMESPACE_URL, "test-svc-fallback")
    ep_key = "episodes/o/p/r/ds/ep/videos/observation.images.head/chunk-000/file-000.mp4"
    camera = CameraRecordingConfigV1(
        camera_id="head",
        topic="/camera/head/image",
        fps=30,
        width=64,
        height=48,
        codec="h264",
        clock_domain="ros2",
        time_base_denominator=30,
    )
    cfg = RecordingConfigurationV1(
        collection_mode="RGB",
        time_source="RGB_LOG_TIME",
        recorder_version="native-mcap-recording/3",
        primary_clock_domain="ros2",
        cameras=(camera,),
    )
    cmd = CreateRecordingUploadCommand(
        recording_id="rec-1",
        rollout_id="rec-1-ep-1",
        data_package_id="pkg-1",
        collection_task_id="task-1",
        collection_job_id="job-1",
        robot_id="rob-1",
        device_id="rob-1",
        capture_started_at=now,
        capture_ended_at=now + timedelta(seconds=10),
        recording_config=cfg,
        assets=(
            {
                "path": "videos/head.mp4",
                "role": "RAW_VIDEO",
                "camera_id": "head",
                "media_type": "video/mp4",
                "size": 5,
                "sha256": "0" * 64,
            },
            {
                "path": "sensors/robot.mcap",
                "role": "SENSOR_DATA",
                "media_type": "application/mcap",
                "size": 5,
                "sha256": "1" * 64,
            },
            {
                "path": "recording-config.json",
                "role": "RECORDING_CONFIG",
                "media_type": "application/json",
                "size": 2,
                "sha256": "2" * 64,
            },
        ),
    )
    upload = RecordingUpload(
        scope=RecordingScope(organization_id="o", project_id="p", region_code="r"),
        upload_id=uid,
        command=cmd,
        manifest_sha256="a" * 64,
        status="COMMITTED",
        created_by="test",
        created_at=now,
        updated_at=now,
    )
    asset = RecordingAsset(
        scope=upload.scope,
        upload_id=uid,
        asset_id=uuid5(uid, "videos/head.mp4"),
        manifest=cmd.assets[0],
        object_key="derived-mcap/o/p/r/" + "a" * 64 + "/sha/videos/head.mp4",
        multipart_upload_id="platform-derived",
        status="COMMITTED",
        committed_at=now,
    )
    store = InMemoryObjectStorage()
    store.objects[ep_key] = b"epmp4"
    store.presign_read = lambda key, ttl: f"https://oss.example/{key}?ttl={ttl}"

    @contextmanager
    def conns():
        yield SimpleNamespace(
            execute=lambda *a: SimpleNamespace(
                fetchall=lambda: [("READY", {"package_prefix": "episodes/o/p/r/ds/ep"})]
            )
        )

    svc = SimpleNamespace(
        _storage=store,
        _preview_ttl=600,
        _assets=SimpleNamespace(_connection_factory=conns),
    )
    svc._committed_episode_video_fallback = ContinuousRecordingService._committed_episode_video_fallback.__get__(svc)
    media = ContinuousRecordingService._video_media(svc, upload, asset, (asset,), camera)
    assert ep_key in media["source_url"]



def test_evictable_includes_restored_mcap_and_default_retirement_skips_ffmpeg(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from uuid import NAMESPACE_URL, uuid5

    from hc_data_platform.continuous_recordings.asset_models import (
        CameraRecordingConfigV1,
        CreateRecordingUploadCommand,
        RecordingAsset,
        RecordingConfigurationV1,
        RecordingScope,
        RecordingUpload,
    )
    from hc_data_platform.continuous_recordings.derived_cache import evictable
    from hc_data_platform.core.context import (
        RequestContext,
        bind_request_context,
        reset_request_context,
    )
    from hc_data_platform.episode_store.models import DataVersionRef, EpisodeIdentity

    assert evictable("restored.mcap")
    assert evictable("source/selected.mcap")
    assert evictable("videos/head.mp4")
    assert not evictable("sensors/robot.mcap")

    scope = ("o", "p", "r")
    ident = "d" * 64
    restored_bytes = b"restored-mcap-bytes"
    restored_sha = hashlib.sha256(restored_bytes).hexdigest()
    restored_key = f"derived-mcap/o/p/r/{ident}/{restored_sha}/restored.mcap"
    raw_bytes = b"raw-source"
    raw_sha = hashlib.sha256(raw_bytes).hexdigest()
    now = datetime.now(timezone.utc)
    uid = uuid5(NAMESPACE_URL, "test-restored-mcap")
    cam = CameraRecordingConfigV1(
        camera_id="head",
        topic="/camera/head/image",
        fps=30,
        width=64,
        height=48,
        codec="h264",
        clock_domain="ros2",
        time_base_denominator=30,
    )
    cfg = RecordingConfigurationV1(
        collection_mode="RGB",
        time_source="RGB_LOG_TIME",
        recorder_version="native-mcap-recording/3",
        primary_clock_domain="ros2",
        cameras=(cam,),
    )
    cmd = CreateRecordingUploadCommand(
        recording_id="rec-restored",
        rollout_id="rec-restored-ep-1",
        data_package_id="pkg-1",
        collection_task_id="task-1",
        collection_job_id="job-1",
        robot_id="rob-1",
        device_id="rob-1",
        capture_started_at=now,
        capture_ended_at=now + timedelta(seconds=5),
        recording_config=cfg,
        assets=(
            {
                "path": "videos/head.mp4",
                "role": "RAW_VIDEO",
                "camera_id": "head",
                "media_type": "video/mp4",
                "size": 5,
                "sha256": "3" * 64,
            },
            {
                "path": "restored.mcap",
                "role": "SENSOR_DATA",
                "media_type": "application/mcap",
                "size": len(restored_bytes),
                "sha256": restored_sha,
            },
            {
                "path": "recording-config.json",
                "role": "RECORDING_CONFIG",
                "media_type": "application/json",
                "size": 2,
                "sha256": "2" * 64,
            },
        ),
    )
    upload = RecordingUpload(
        scope=RecordingScope(organization_id="o", project_id="p", region_code="r"),
        upload_id=uid,
        command=cmd,
        manifest_sha256="f" * 64,
        status="COMMITTED",
        created_by="test",
        created_at=now,
        updated_at=now,
    )
    asset = RecordingAsset(
        scope=upload.scope,
        upload_id=uid,
        asset_id=uuid5(uid, "restored.mcap"),
        manifest=cmd.assets[1],
        object_key=restored_key,
        multipart_upload_id="platform-derived",
        status="COMMITTED",
        committed_at=now,
    )
    dv = DataVersionRef(
        identity=EpisodeIdentity(
            organization_id="o",
            project_id="p",
            region_code="r",
            dataset_id="ds-1",
            episode_id="ep",
            rollout_id="rec-restored:ep",
        ),
        data_version_id="dv_" + "e" * 64,
        version=1,
        content_hash="1" * 64,
        schema_snapshot_id="s-1",
        package_prefix="episodes/o/p/r/ds-1/ep/id-dv_" + "e" * 64,
        frame_count=10,
    )
    store = InMemoryObjectStorage()
    store.objects = {"raw/capture.mcap": raw_bytes, restored_key: restored_bytes}
    monkeypatch.setattr(retention, "reference_ready", lambda *a: True)

    class FailIfRebuilt:
        def __init__(self, *a):
            raise AssertionError("DerivedCache rebuild should not run when verify_rebuild=False")

    monkeypatch.setattr(retention, "DerivedCache", FailIfRebuilt)
    pkg = SimpleNamespace(receipt=SimpleNamespace(data=dv), document=lambda rel: {})
    packages = SimpleNamespace(files=SimpleNamespace(open=lambda *a: pkg))

    @contextmanager
    def conns():
        def execute(sql, params=()):
            if "FROM ingest.mcap_processing_files" in sql:
                return SimpleNamespace(fetchone=lambda: (ident, {"object_key": "raw/capture.mcap", "size": len(raw_bytes), "sha256": raw_sha}, str(uid)))
            if "FROM ingest.recording_episode_processing" in sql:
                return SimpleNamespace(fetchall=lambda: [("READY", dv.model_dump(mode="json"))])
            if "FROM ingest.recording_uploads" in sql:
                return SimpleNamespace(fetchone=lambda: (upload.model_dump(mode="json"),))
            if "FROM ingest.recording_upload_assets" in sql:
                return SimpleNamespace(fetchall=lambda: [(asset.model_dump(mode="json"),)])
            return SimpleNamespace(fetchone=lambda: None, fetchall=lambda: [])
        yield SimpleNamespace(execute=execute)

    tok = bind_request_context(RequestContext(organization_id="o", project_id="p", region_code="r"))
    try:
        plan = retention.retirement_plan(conns, store, packages, scope, "rec-restored")
        assert len(plan) == 1
        assert plan[0]["key"] == restored_key
        assert plan[0]["rebuild_verified"] is True
        assert plan[0]["verification_mode"] == "metadata_verified"
    finally:
        reset_request_context(tok)


def test_retirement_plan_skips_qc_retired_episode_without_keyerror_and_retire_skips_full_hash(monkeypatch):
    from contextlib import contextmanager
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from uuid import NAMESPACE_URL, uuid5

    from hc_data_platform.continuous_recordings import retention
    from hc_data_platform.continuous_recordings.asset_models import (
        CameraRecordingConfigV1,
        CreateRecordingUploadCommand,
        RecordingAsset,
        RecordingConfigurationV1,
        RecordingScope,
        RecordingUpload,
    )
    from hc_data_platform.core.context import (
        RequestContext,
        bind_request_context,
        reset_request_context,
    )
    from hc_data_platform.episode_store.models import DataVersionRef, EpisodeIdentity

    now = datetime.now(timezone.utc)
    scope = ("o", "p", "r")
    ident = "f" * 64
    uid = uuid5(NAMESPACE_URL, "native-mcap:" + ident)
    restored_key = f"derived-mcap/o/p/r/{ident}/restored.mcap"
    camera = CameraRecordingConfigV1(
        camera_id="head",
        topic="/camera/head/image",
        fps=30,
        width=64,
        height=48,
        codec="h264",
        clock_domain="ros2",
        time_base_denominator=30,
    )
    cfg = RecordingConfigurationV1(
        collection_mode="RGB",
        time_source="RGB_LOG_TIME",
        recorder_version="native-mcap-recording/3",
        primary_clock_domain="ros2",
        cameras=(camera,),
    )
    cmd = CreateRecordingUploadCommand(
        recording_id="rec-retired-ep",
        rollout_id="rec-retired-ep-1",
        data_package_id="pkg-1",
        collection_task_id="task-1",
        collection_job_id="job-1",
        robot_id="rob-1",
        device_id="rob-1",
        capture_started_at=now,
        capture_ended_at=now + timedelta(seconds=10),
        recording_config=cfg,
        assets=(
            {"path": "videos/head.mp4", "role": "RAW_VIDEO", "camera_id": "head", "media_type": "video/mp4", "size": 5, "sha256": "0" * 64},
            {"path": "sensors/robot.mcap", "role": "SENSOR_DATA", "media_type": "application/mcap", "size": 5, "sha256": "1" * 64},
            {"path": "recording-config.json", "role": "RECORDING_CONFIG", "media_type": "application/json", "size": 2, "sha256": "2" * 64},
        ),
    )
    upload = RecordingUpload(
        scope=RecordingScope(organization_id="o", project_id="p", region_code="r"),
        upload_id=uid,
        command=cmd,
        manifest_sha256="a" * 64,
        created_by="op-1",
    )
    asset = RecordingAsset(
        scope=RecordingScope(organization_id="o", project_id="p", region_code="r"),
        upload_id=uid,
        asset_id=uid,
        multipart_upload_id="platform-derived",
        object_key=restored_key,
        manifest={"path": "restored.mcap", "role": "AUXILIARY", "media_type": "application/mcap", "size": 6, "sha256": "3" * 64},
    )
    dv = DataVersionRef(
        identity=EpisodeIdentity(organization_id="o", project_id="p", region_code="r", dataset_id="ds-1", episode_id="ep", rollout_id="rec-retired-ep:ep"),
        data_version_id="dv_" + "e" * 64,
        version=1,
        content_hash="1" * 64,
        schema_snapshot_id="s-1",
        package_prefix="episodes/o/p/r/ds-1/ep/id-dv_" + "e" * 64,
        frame_count=10,
    )
    store = InMemoryObjectStorage()
    store.objects = {"raw/capture.mcap": b"raw", restored_key: b"cache6"}
    monkeypatch.setattr(retention, "verify_object", lambda *a: (_ for _ in ()).throw(AssertionError("should not download whole object")))

    def fail_open(*a):
        raise KeyError("committed Episode data version not found in request scope")

    packages = SimpleNamespace(files=SimpleNamespace(open=fail_open))

    @contextmanager
    def conns():
        def execute(sql, params=()):
            if "FROM ingest.mcap_processing_files" in sql:
                return SimpleNamespace(fetchone=lambda: (ident, {"object_key": "raw/capture.mcap", "size": 3}, str(uid)))
            if "FROM ingest.recording_episode_processing" in sql:
                return SimpleNamespace(fetchall=lambda: [("READY", dv.model_dump(mode="json"))])
            if "FROM episode_store.qc_retired_versions" in sql:
                return SimpleNamespace(fetchone=lambda: (1,))
            if "FROM ingest.recording_uploads" in sql:
                return SimpleNamespace(fetchone=lambda: (upload.model_dump(mode="json"),))
            if "INSERT INTO ingest.recording_cache_retirements" in sql:
                return SimpleNamespace(fetchone=lambda: (restored_key,))
            if "FROM ingest.recording_upload_assets" in sql:
                return SimpleNamespace(fetchall=lambda: [(asset.model_dump(mode="json"),)])
            return SimpleNamespace(fetchone=lambda: None, fetchall=lambda: [])
        yield SimpleNamespace(execute=execute, commit=lambda: None)

    tok = bind_request_context(RequestContext(organization_id="o", project_id="p", region_code="r"))
    try:
        deleted = retention.retire_recording(
            conns,
            store,
            packages,
            scope,
            "rec-retired-ep",
            authorize=lambda s, r: {"policy_id": "p-1", "policy_version": 1, "minimum_age_days": 7},
        )
        assert len(deleted) == 1
        assert deleted[0]["rebuild_verified"] is True
        assert deleted[0]["verification_mode"] == "metadata_verified"
        assert restored_key not in store.objects
    finally:
        reset_request_context(tok)


def test_evictable_includes_normalization_json_and_excludes_provenance() -> None:
    from hc_data_platform.continuous_recordings.derived_cache import evictable

    assert evictable("source/normalization.json") is True
    assert evictable("source/selected.mcap") is True
    assert evictable("restored.mcap") is True
    assert evictable("videos/head.mp4") is True
    assert evictable("mcap-provenance.json") is False
    assert evictable("recording-config.json") is False


def test_recover_evicted_normalization_json_from_frozen_raw(tmp_path, monkeypatch) -> None:
    expected = b'{"normalized": true, "joint_count": 7}'
    sha = hashlib.sha256(expected).hexdigest()
    ident = "b" * 64
    relative = "source/normalization.json"
    key = f"derived-mcap/o/p/r/{ident}/{sha}/{relative}"
    raw_bytes = b"raw-mcap-bytes"
    original = {
        "object_key": "raw/capture.mcap",
        "size": len(raw_bytes),
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
    }
    store = InMemoryObjectStorage()
    store.objects[original["object_key"]] = raw_bytes

    def fake_prepare(source, destination, cfg, **kwargs):
        out = destination / relative
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(expected)

    monkeypatch.setattr("hc_data_platform.continuous_recordings.mcap_native.prepare", fake_prepare)

    @contextmanager
    def connections():
        yield SimpleNamespace(
            execute=lambda *args: SimpleNamespace(
                fetchone=lambda: (original, {"cameras": []}, None)
            )
        )

    recovery = DerivedCache(store, connections, ("o", "p", "r"), tmp_path / "cache")
    rebuilt = recovery.recover(key, relative, len(expected), sha)
    assert rebuilt is not None
    assert rebuilt.read_bytes() == expected


def test_retirement_plan_retires_depth_video_only_with_committed_evidence(monkeypatch) -> None:
    from datetime import datetime, timedelta, timezone
    from uuid import NAMESPACE_URL, uuid5

    from hc_data_platform.continuous_recordings.asset_models import (
        CameraRecordingConfigV1,
        CreateRecordingUploadCommand,
        RecordingConfigurationV1,
        RecordingScope,
        RecordingUpload,
    )
    from hc_data_platform.core.context import (
        RequestContext,
        bind_request_context,
        reset_request_context,
    )
    from hc_data_platform.episode_store.models import DataVersionRef, EpisodeIdentity

    now = datetime.now(timezone.utc)
    scope = ("o", "p", "r")
    ident = "d" * 64
    uid = uuid5(NAMESPACE_URL, "test-depth-ret")
    depth_bytes = b"depth-hevc"
    depth_sha = hashlib.sha256(depth_bytes).hexdigest()
    raw_bytes = b"raw-mcap"
    raw_sha = hashlib.sha256(raw_bytes).hexdigest()
    depth_key = f"derived-mcap/o/p/r/{ident}/{depth_sha}/videos/head_depth.mp4"
    profile_key = f"derived-mcap/o/p/r/{ident}/hc/depth/head/profile.json"
    flags_key = f"derived-mcap/o/p/r/{ident}/hc/depth/head/validity/flags.parquet"

    camera = CameraRecordingConfigV1(
        camera_id="head_depth",
        topic="/camera/head/depth/image_raw",
        fps=30,
        width=64,
        height=48,
        codec="hevc",
        clock_domain="ros2",
        time_base_denominator=30,
    )
    cfg = RecordingConfigurationV1(
        collection_mode="RGB",
        time_source="RGB_LOG_TIME",
        recorder_version="native-mcap-recording/3",
        primary_clock_domain="ros2",
        cameras=(camera,),
    )
    cmd = CreateRecordingUploadCommand(
        recording_id="rec-d",
        rollout_id="rec-d-ep-1",
        data_package_id="pkg-d",
        collection_task_id="task-d",
        collection_job_id="job-d",
        robot_id="rob-d",
        device_id="rob-d",
        capture_started_at=now,
        capture_ended_at=now + timedelta(seconds=10),
        recording_config=cfg,
        assets=(
            {
                "path": "videos/head_depth.mp4",
                "role": "RAW_VIDEO",
                "camera_id": "head_depth",
                "media_type": "video/mp4",
                "size": len(depth_bytes),
                "sha256": depth_sha,
            },
            {
                "path": "hc/depth/head/profile.json",
                "role": "AUXILIARY",
                "media_type": "application/json",
                "size": 2,
                "sha256": "1" * 64,
            },
            {
                "path": "hc/depth/head/validity/flags.parquet",
                "role": "AUXILIARY",
                "media_type": "application/vnd.apache.parquet",
                "size": 4,
                "sha256": "2" * 64,
            },
            {
                "path": "sensors/robot.mcap",
                "role": "SENSOR_DATA",
                "media_type": "application/mcap",
                "size": len(raw_bytes),
                "sha256": raw_sha,
            },
            {
                "path": "recording-config.json",
                "role": "RECORDING_CONFIG",
                "media_type": "application/json",
                "size": 2,
                "sha256": "3" * 64,
            },
        ),
    )
    upload = RecordingUpload(
        scope=RecordingScope(organization_id="o", project_id="p", region_code="r"),
        upload_id=uid,
        command=cmd,
        manifest_sha256="e" * 64,
        status="COMMITTED",
        created_by="test",
        created_at=now,
        updated_at=now,
    )
    store = InMemoryObjectStorage()
    store.objects = {
        "raw/capture.mcap": raw_bytes,
        depth_key: depth_bytes,
        profile_key: b"{}",
        flags_key: b"PAR1",
    }

    def asset_rows(include_evidence: bool):
        rows = [
            {
                "scope": {"organization_id": "o", "project_id": "p", "region_code": "r"},
                "upload_id": str(uid),
                "asset_id": str(uuid5(uid, "videos/head_depth.mp4")),
                "manifest": cmd.assets[0].model_dump(mode="json"),
                "object_key": depth_key,
                "multipart_upload_id": "platform-derived",
                "status": "COMMITTED",
                "committed_at": now.isoformat(),
            }
        ]
        if include_evidence:
            rows.append(
                {
                    "scope": {"organization_id": "o", "project_id": "p", "region_code": "r"},
                    "upload_id": str(uid),
                    "asset_id": str(uuid5(uid, "profile.json")),
                    "manifest": cmd.assets[1].model_dump(mode="json"),
                    "object_key": profile_key,
                    "multipart_upload_id": "platform-derived",
                    "status": "COMMITTED",
                    "committed_at": now.isoformat(),
                }
            )
            rows.append(
                {
                    "scope": {"organization_id": "o", "project_id": "p", "region_code": "r"},
                    "upload_id": str(uid),
                    "asset_id": str(uuid5(uid, "flags.parquet")),
                    "manifest": cmd.assets[2].model_dump(mode="json"),
                    "object_key": flags_key,
                    "multipart_upload_id": "platform-derived",
                    "status": "COMMITTED",
                    "committed_at": now.isoformat(),
                }
            )
        return [(r,) for r in rows]

    def make_conns(include_evidence: bool):
        @contextmanager
        def _conns():
            def execute(sql, params=()):
                if "FROM ingest.mcap_processing_files" in sql:
                    orig = {
                        "object_key": "raw/capture.mcap",
                        "size": len(raw_bytes),
                        "sha256": raw_sha,
                    }
                    return SimpleNamespace(fetchone=lambda: (ident, orig, str(uid)))
                if "FROM ingest.recording_episode_processing" in sql:
                    dv_doc = dv.model_dump(mode="json")
                    return SimpleNamespace(fetchall=lambda: [("READY", dv_doc), ("READY", dv_doc)])
                if "FROM ingest.recording_uploads" in sql:
                    return SimpleNamespace(fetchone=lambda: (upload.model_dump(mode="json"),))
                if "FROM ingest.recording_upload_assets" in sql:
                    return SimpleNamespace(fetchall=lambda: asset_rows(include_evidence))
                return SimpleNamespace(fetchone=lambda: None, fetchall=lambda: [])

            yield SimpleNamespace(execute=execute)

        return _conns

    dv = DataVersionRef(
        identity=EpisodeIdentity(
            organization_id="o",
            project_id="p",
            region_code="r",
            dataset_id="ds-1",
            episode_id="ep",
            rollout_id="rec-d:ep",
        ),
        data_version_id="dv_" + "a" * 64,
        version=1,
        content_hash="1" * 64,
        schema_snapshot_id="s-1",
        package_prefix="episodes/o/p/r/ds-1/ep",
        frame_count=10,
    )
    monkeypatch.setattr(retention, "reference_ready", lambda *a: True)
    monkeypatch.setattr(retention, "local_cache_for", lambda s: None)
    pkg = SimpleNamespace(receipt=SimpleNamespace(data=dv), entries={})
    packages = SimpleNamespace(files=SimpleNamespace(open=lambda *a: pkg))
    tok = bind_request_context(
        RequestContext(organization_id="o", project_id="p", region_code="r")
    )
    try:
        plan = retention.retirement_plan(make_conns(True), store, packages, scope, "rec-d")
        assert len(plan) == 1 and plan[0]["key"] == depth_key
        assert retention.retirement_plan(make_conns(False), store, packages, scope, "rec-d") == []
    finally:
        reset_request_context(tok)


def test_restore_preview_supports_pure_oss_with_pg_advisory_lock(monkeypatch) -> None:
    from datetime import datetime, timedelta, timezone
    from uuid import NAMESPACE_URL, uuid5

    from hc_data_platform.continuous_recordings.asset_models import (
        CameraRecordingConfigV1,
        CreateRecordingUploadCommand,
        RecordingAsset,
        RecordingConfigurationV1,
        RecordingScope,
        RecordingUpload,
    )
    from hc_data_platform.continuous_recordings.media import preview_cache
    from hc_data_platform.continuous_recordings.previews import preview_key

    now = datetime.now(timezone.utc)
    uid = uuid5(NAMESPACE_URL, "test-pure-oss-preview-rebuild")
    camera = CameraRecordingConfigV1(
        camera_id="head",
        topic="/camera/head/image",
        fps=30,
        width=64,
        height=48,
        codec="h264",
        clock_domain="ros2",
        time_base_denominator=30,
    )
    cfg = RecordingConfigurationV1(
        collection_mode="RGB",
        time_source="RGB_LOG_TIME",
        recorder_version="native-mcap-recording/3",
        primary_clock_domain="ros2",
        cameras=(camera,),
    )
    cmd = CreateRecordingUploadCommand(
        recording_id="rec-p",
        rollout_id="rec-p-ep-1",
        data_package_id="pkg-p",
        collection_task_id="task-p",
        collection_job_id="job-p",
        robot_id="rob-p",
        device_id="rob-p",
        capture_started_at=now,
        capture_ended_at=now + timedelta(seconds=10),
        recording_config=cfg,
        assets=(
            {
                "path": "videos/head.mp4",
                "role": "RAW_VIDEO",
                "camera_id": "head",
                "media_type": "video/mp4",
                "size": 5,
                "sha256": "a" * 64,
            },
            {
                "path": "source/frames.jsonl",
                "role": "AUXILIARY",
                "media_type": "application/x-ndjson",
                "size": 2,
                "sha256": "b" * 64,
            },
            {
                "path": "sensors/robot.mcap",
                "role": "SENSOR_DATA",
                "media_type": "application/mcap",
                "size": 4,
                "sha256": "9" * 64,
            },
            {
                "path": "recording-config.json",
                "role": "RECORDING_CONFIG",
                "media_type": "application/json",
                "size": 2,
                "sha256": "c" * 64,
            },
        ),
    )
    upload = RecordingUpload(
        scope=RecordingScope(organization_id="o", project_id="p", region_code="r"),
        upload_id=uid,
        command=cmd,
        manifest_sha256="d" * 64,
        status="COMMITTED",
        created_by="test",
        created_at=now,
        updated_at=now,
    )
    asset = RecordingAsset(
        scope=upload.scope,
        upload_id=uid,
        asset_id=uuid5(uid, "videos/head.mp4"),
        manifest=cmd.assets[0],
        object_key="derived-mcap/o/p/r/" + "e" * 64 + "/videos/head.mp4",
        multipart_upload_id="platform-derived",
        status="COMMITTED",
        committed_at=now,
    )
    assets = [
        asset,
        RecordingAsset(
            scope=upload.scope,
            upload_id=uid,
            asset_id=uuid5(uid, "source/frames.jsonl"),
            manifest=cmd.assets[1],
            object_key="derived-mcap/o/p/r/" + "e" * 64 + "/source/frames.jsonl",
            multipart_upload_id="platform-derived",
            status="COMMITTED",
            committed_at=now,
        ),
    ]
    pkey = preview_key(upload, asset, assets)
    store = InMemoryObjectStorage()
    store.objects[pkey + ".json"] = b'{"source_sha256":"stale","size":999}'

    executed = []

    @contextmanager
    def connections():
        yield SimpleNamespace(execute=lambda sql, params=(): executed.append(sql))

    rebuilt = []

    def fake_prepare(recovering_storage, up, all_assets):
        rebuilt.append(up.upload_id)
        recovering_storage.put_bytes(pkey, b"rebuilt-mp4", if_none_match=True)
        recovering_storage.put_json(
            pkey + ".json", {"source_sha256": "a" * 64, "size": 11}, if_none_match=True
        )

    monkeypatch.setattr(preview_cache, "prepare_recording_previews", fake_prepare)
    preview_cache.restore_preview(store, upload, asset, assets, connections)
    assert rebuilt == [uid]
    assert store.objects[pkey] == b"rebuilt-mp4"
    assert any("pg_advisory_lock" in s for s in executed)
    assert any("pg_advisory_unlock" in s for s in executed)
