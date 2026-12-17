from contextlib import nullcontext
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from hc_data_platform.episode_store.errors import PackageConflict
from hc_data_platform.episode_store.models import CommitReceipt, DataVersionRef, FileEntry
from hc_data_platform.episode_store.playback_cache import record_verified, verified_frames
from hc_data_platform.episode_store.previews import EpisodePreviews, PreviewReceipt
from hc_data_platform.storage.local_cache import CacheRoutingBucket, LocalCacheBucket
from hc_data_platform.storage.s3_cache_access import S3CacheAccessClient
from tests.episode_store.test_writer import identity


@pytest.fixture
def playback(tmp_path):
    cache = LocalCacheBucket(tmp_path, "test")
    data = DataVersionRef(identity=identity(), data_version_id="dv_test", version=1,
                          content_hash="1" * 64, schema_snapshot_id="s", package_prefix="episodes/test",
                          frame_count=80)
    commit = CommitReceipt(data=data, idempotency_key="2" * 64, manifest_sha256="3" * 64)
    sha = sha256(b"mp4").hexdigest()
    media = FileEntry(path="source.mp4", size=3, sha256=sha, media_type="video/mp4")
    receipt = PreviewReceipt(data=data, feature="rgb", source_hash="4" * 64, source_video_sha256=sha,
                             object_key="episodes/test/source.mp4", file=media, kind="rgb-video",
                             source_reused=True, fps=30, width=2, height=2)
    key = EpisodePreviews._playback_key(receipt)
    cache.put_object(key, b"mp4")
    return cache, key, commit, receipt


def test_verified_binding_and_replacement(playback):
    cache, key, commit, receipt = playback
    assert verified_frames(cache, key, commit, receipt) is None
    record_verified(cache, key, commit, receipt, 75)
    assert verified_frames(cache, key, commit, receipt) == 75
    assert verified_frames(cache, key, commit.model_copy(update={"manifest_sha256": "5" * 64}), receipt) is None
    assert verified_frames(cache, key, commit, receipt.model_copy(update={"fps": 20.0})) is None
    directory = cache.directory(key)
    marker = directory / "playback.json"
    marker.write_text(marker.read_text().replace('"frames":75', '"frames":76'))
    assert verified_frames(cache, key, commit, receipt) is None
    record_verified(cache, key, commit, receipt, 75)
    (directory / "payload").write_bytes(b"bad")
    assert verified_frames(cache, key, commit, receipt) is None
    with pytest.raises(PackageConflict):
        record_verified(cache, key, commit, receipt, 75)
    cache.delete_object(key)
    assert verified_frames(cache, key, commit, receipt) is None


def test_warm_grant_checks_binding_and_audits_without_object_reads(playback, monkeypatch):
    cache, key, commit, receipt = playback
    record_verified(cache, key, commit, receipt, 75)
    files = Mock()
    remote = SimpleNamespace(bucket_name="test", key_prefix="")
    files.storage = SimpleNamespace(_bucket=CacheRoutingBucket(remote, cache))
    files.repository.get.return_value = commit
    cursor = Mock()
    files.repository.transaction.side_effect = lambda: nullcontext(cursor)
    previews = EpisodePreviews(files, None, None, signer=Mock(return_value="/signed-test"))
    previews._row = Mock(return_value=("READY", receipt.source_hash, receipt.model_dump(mode="json")))
    monkeypatch.setattr("hc_data_platform.episode_store.previews.current_request_context",
                        lambda: SimpleNamespace(request_id="req"))
    args = commit.data.identity, commit.data.data_version_id, receipt.feature
    for actor in ("first", "second"):
        assert previews.authorize(*args, actor_id=actor).frame_count == 75
    assert files.repository.get.call_count == previews._row.call_count == cursor.execute.call_count == 2
    assert previews.signer.call_count == 2
    files.open.assert_not_called()
    files.repository.get.side_effect = KeyError("revoked")
    with pytest.raises(KeyError):
        previews.authorize(*args, actor_id="first")
    assert cursor.execute.call_count == 2


def test_s3_access_ledger_serves_original_playback_object(playback):
    cache, _, commit, receipt = playback
    client = S3CacheAccessClient(Mock(), cache, "test")
    files = Mock()
    files.storage = SimpleNamespace(_bucket="test", _client=client)
    files.open.return_value.receipt = commit
    previews = EpisodePreviews(files, None, None)
    previews._source = Mock(return_value=({}, {}, receipt.file, receipt.source_hash))
    previews._row = Mock(return_value=("READY", receipt.source_hash, receipt.model_dump(mode="json")))
    previews._verified = Mock(return_value=receipt)
    assert previews._prime(files.open.return_value, receipt, {}) == receipt
    assert previews.playback(commit.data.identity, commit.data.data_version_id, receipt.feature) == (
        receipt, commit.data.frame_count, receipt.object_key
    )
    assert previews._verified.call_args.kwargs["verify_bytes"]


def _depth_fixture(tmp_path):
    from hc_data_platform.episode_store.realsense_colorizer import display_profile

    cache = LocalCacheBucket(tmp_path, "test")
    remote = SimpleNamespace(bucket_name="test", key_prefix="")
    data = DataVersionRef(
        identity=identity(),
        data_version_id="dv_depth",
        version=1,
        content_hash="1" * 64,
        schema_snapshot_id="s",
        package_prefix="episodes/test",
        frame_count=4,
    )
    commit = CommitReceipt(data=data, idempotency_key="2" * 64, manifest_sha256="3" * 64)
    source = FileEntry(
        path="videos/observation.images.head_depth/chunk-000/file-000.mp4",
        size=10,
        sha256="a" * 64,
        media_type="video/mp4",
    )
    feature = "observation.images.head_depth"
    prefix = EpisodePreviews._prefix(data, feature)
    old_sha = "b" * 64
    colorizer = display_profile(10.0)
    receipt = PreviewReceipt(
        data=data,
        feature=feature,
        source_hash="4" * 64,
        source_video_sha256=source.sha256,
        object_key=f"{prefix}/{old_sha}.mp4",
        file=FileEntry(path=f"{old_sha}.mp4", size=100, sha256=old_sha, media_type="video/mp4"),
        kind="depth-preview",
        source_reused=False,
        fps=30,
        width=16,
        height=16,
        depth_min_m=0.01,
        depth_max_m=10.0,
        colorizer=colorizer,
    )
    info = {"fps": 30}
    camera = {
        "dtype": "video",
        "info": {"is_depth_map": True, "video.depth_min": 0.01, "video.depth_max": 10.0},
    }
    return cache, remote, commit, source, feature, prefix, receipt, info, camera


def test_remote_only_missing_depth_preview_rebuilds_and_updates_receipt_when_encoded_bytes_differ(
    tmp_path,
):
    cache, remote, commit, source, feature, prefix, old_receipt, info, camera = _depth_fixture(
        tmp_path
    )
    new_sha = "c" * 64
    new_receipt = old_receipt.model_copy(
        update={
            "object_key": f"{prefix}/{new_sha}.mp4",
            "file": FileEntry(
                path=f"{new_sha}.mp4", size=104, sha256=new_sha, media_type="video/mp4"
            ),
        }
    )
    cursor = Mock()
    files = Mock()
    files.repository.transaction.side_effect = lambda: nullcontext(cursor)
    files.storage = SimpleNamespace(
        _bucket=CacheRoutingBucket(remote, cache, remote_only=True),
        head=Mock(
            side_effect=lambda key: (
                SimpleNamespace(size=104) if key == new_receipt.object_key else None
            )
        ),
    )
    package = SimpleNamespace(receipt=commit)
    previews = EpisodePreviews(files, Mock(), tmp_path / "work")
    row = ("READY", old_receipt.source_hash, old_receipt.model_dump(mode="json"))
    previews._row = Mock(return_value=row)
    previews._materialize = Mock(return_value=new_receipt)

    result = previews._verified(
        package,
        feature,
        row,
        old_receipt.source_hash,
        verify_bytes=False,
        source_details=(info, camera, source, old_receipt.source_hash),
    )
    assert result == new_receipt
    previews._materialize.assert_called_once()
    assert cursor.execute.call_count == 1
    assert "UPDATE episode_store.media_previews" in cursor.execute.call_args[0][0]


def test_remote_only_missing_depth_preview_rejects_contract_mismatch(tmp_path):
    cache, remote, commit, source, feature, prefix, old_receipt, info, camera = _depth_fixture(
        tmp_path
    )
    bad_receipt = old_receipt.model_copy(update={"fps": 15.0})
    cursor = Mock()
    files = Mock()
    files.repository.transaction.side_effect = lambda: nullcontext(cursor)
    files.storage = SimpleNamespace(
        _bucket=CacheRoutingBucket(remote, cache, remote_only=True),
        head=Mock(return_value=None),
    )
    package = SimpleNamespace(receipt=commit)
    previews = EpisodePreviews(files, Mock(), tmp_path / "work")
    row = ("READY", old_receipt.source_hash, old_receipt.model_dump(mode="json"))
    previews._row = Mock(return_value=row)
    previews._materialize = Mock(return_value=bad_receipt)

    with pytest.raises(PackageConflict, match="rebuilt preview differs from its committed receipt"):
        previews._verified(
            package,
            feature,
            row,
            old_receipt.source_hash,
            verify_bytes=False,
            source_details=(info, camera, source, old_receipt.source_hash),
        )
    cursor.execute.assert_not_called()


def test_missing_reused_rgb_preview_never_rebuilds(playback, tmp_path):
    cache, _, commit, receipt = playback
    remote = SimpleNamespace(bucket_name="test", key_prefix="")
    files = Mock()
    files.storage = SimpleNamespace(
        _bucket=CacheRoutingBucket(remote, cache, remote_only=True),
        head=Mock(return_value=None),
    )
    package = SimpleNamespace(receipt=commit)
    previews = EpisodePreviews(files, Mock(), tmp_path / "work")
    previews._materialize = Mock()
    row = ("READY", receipt.source_hash, receipt.model_dump(mode="json"))
    info = {"fps": 30}
    camera = {"dtype": "video", "info": {"is_depth_map": False}}

    with pytest.raises(PackageConflict, match="ready preview file is missing or changed"):
        previews._verified(
            package,
            receipt.feature,
            row,
            receipt.source_hash,
            verify_bytes=False,
            source_details=(info, camera, receipt.file, receipt.source_hash),
        )
    previews._materialize.assert_not_called()


def test_migration_0023_allows_rebuilt_derived_ready_preview_receipt_only():
    from pathlib import Path

    backend_root = Path(__file__).resolve().parents[2]
    migration = backend_root / "migrations/episode_store/0023_media_preview_rebuild_receipt.sql"
    manifest = backend_root / "migrations/manifest.txt"
    assert migration.is_file()
    manifest_lines = [
        line.strip() for line in manifest.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    assert "episode_store/0023_media_preview_rebuild_receipt.sql" in manifest_lines
    sql = migration.read_text(encoding="utf-8")
    assert "CREATE OR REPLACE FUNCTION episode_store.immutable_ready_preview()" in sql
    assert "collection_tasks.purge_permitted" in sql
    assert "NEW.receipt - 'object_key' - 'file'" in sql
    assert "OLD.receipt->>'source_reused'" in sql
    assert "RAISE EXCEPTION 'ready Episode preview is immutable'" in sql
