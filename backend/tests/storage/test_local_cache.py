import hashlib
import io
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hc_data_platform.object_storage.immutable import MultipartImmutableWriter
from hc_data_platform.object_storage.providers import OssObjectStorage
from hc_data_platform.storage.local_cache import CacheError, CacheRoutingBucket, LocalCacheBucket

KEY = "episode-deliveries/project/job/archive.zip"


def test_streamed_immutable_multipart_and_partial_read(tmp_path):
    cache = LocalCacheBucket(tmp_path, "test-secret")
    storage = OssObjectStorage(cache)
    body = b"archive-content" * 600000
    sha = hashlib.sha256(body).hexdigest()
    MultipartImmutableWriter(storage).write_immutable(
        KEY, io.BytesIO(body), size=len(body), sha256=sha
    )
    assert storage.head(KEY).size == len(body)
    assert b"".join(storage.read_chunks(KEY)) == body
    response = cache.get_object(KEY, byte_range=(10, 29))
    assert response.read() == body[10:30]
    assert response.read() == b""
    response.close()
    with pytest.raises(CacheError):
        cache.put_object(KEY, b"overwrite", headers={"x-oss-forbid-overwrite": "true"})
    assert not list((tmp_path / ".uploads").iterdir())


@pytest.mark.parametrize("size,sha", [(4, hashlib.sha256(b"zip").hexdigest()), (3, "0" * 64)])
def test_streamed_archive_is_only_published_after_verification(tmp_path, size, sha):
    cache = LocalCacheBucket(tmp_path, "test")
    with pytest.raises(ValueError, match="frozen receipt"):
        cache.put_object(KEY, io.BytesIO(b"zip"), headers={
            "content-length": str(size), "x-oss-meta-sha256": sha, "x-oss-forbid-overwrite": "true",
        })
    assert not cache.directory(KEY).exists()


def test_expiry_uses_reads_not_capacity_inspection(tmp_path):
    now = [1800000000.0]
    cache = LocalCacheBucket(tmp_path, "test", ttl_days=30, clock=lambda: now[0])
    cache.put_object(KEY, b"zip")
    now[0] += 29 * 86400
    cache.head_object(KEY)
    cache.listing()
    now[0] += 86401
    assert cache.sweep(force=True) == 1
    assert cache.listing() == []
    cache.put_object(KEY, b"zip")
    now[0] += 29 * 86400
    cache.get_object(KEY).close()
    now[0] += 2 * 86400
    assert cache.sweep(force=True) == 0
    with pytest.raises(ValueError):
        cache.put_object("raw/source.mcap", b"raw")
    with pytest.raises(ValueError):
        cache.put_object("episode-deliveries/../source", b"bad")


def test_signed_http_range_tampering_and_expiry(tmp_path, monkeypatch):
    from hc_data_platform.core.config import Settings
    from hc_data_platform.storage import local_cache_http

    settings = Settings(
        object_store_cache_root=str(tmp_path),
        data_source_credential_key="test-key-for-local-cache-signing",
    )
    monkeypatch.setattr(local_cache_http, "get_settings", lambda: settings)
    cache = LocalCacheBucket(tmp_path, "test-key-for-local-cache-signing")
    cache.put_object(KEY, b"0123456789")
    app = FastAPI()
    app.include_router(local_cache_http.router)
    with TestClient(app) as client:
        url = cache.sign_url("GET", KEY, 300)
        response = client.get(url, headers={"Range": "bytes=2-5"})
        assert response.status_code == 206 and response.content == b"2345"
        assert response.headers["content-range"] == "bytes 2-5/10"
        assert client.head(url).status_code == 200
        named = cache.sign_url(
            "GET",
            KEY,
            300,
            params={
                "response-content-disposition": "attachment; filename*=UTF-8''frozen-export.zip"
            },
        )
        assert "frozen-export.zip" in client.get(named).headers["content-disposition"]
        assert client.get(named.replace("frozen-export.zip", "changed.zip")).status_code == 403
        assert client.get(url.replace("signature=", "signature=bad")).status_code == 403
        parsed = urlsplit(url)
        query = parse_qs(parsed.query)
        assert (
            client.get(
                parsed.path, params={"expires": 1, "signature": query["signature"][0]}
            ).status_code
            == 403
        )
        assert (
            client.get(
                parsed.path, params={"expires": query["expires"][0], "signature": "中文"}
            ).status_code
            == 403
        )


def test_routing_never_writes_cache_to_oss_and_lists_both(tmp_path):
    remote_calls = []

    class Remote:
        bucket_name = "bucket"
        key_prefix = "root/"
        key_layout = None

        def put_object(self, key, body, **kwargs):
            remote_calls.append(key)

        def list_objects_v2(self, **kwargs):
            return SimpleNamespace(
                object_list=[
                    SimpleNamespace(key="raw/source", size=10),
                    SimpleNamespace(key=KEY, size=3),
                ],
                prefix_list=[],
                is_truncated=False,
                next_continuation_token="",
            )

    cache = LocalCacheBucket(tmp_path, "test")
    bucket = CacheRoutingBucket(Remote(), cache)
    bucket.put_object(KEY, b"zip")
    bucket.put_object("raw/source", b"raw")
    assert remote_calls == ["raw/source"]
    assert bucket.local_key("oss://bucket/root/" + KEY) == KEY
    page = bucket.list_objects_v2(max_keys=1)
    assert [x.key for x in page.object_list] == ["raw/source"]
    assert page.is_truncated
    page = bucket.list_objects_v2(max_keys=1, continuation_token=page.next_continuation_token)
    assert [x.key for x in page.object_list] == [KEY]
    assert not page.is_truncated
    assert [x.key for x in bucket.list_objects_v2(prefix="episode-deliveries/").object_list] == [
        KEY
    ]


def test_overflow_preserves_range_expiry_and_releases_multipart_objects(tmp_path, monkeypatch):
    remote = tmp_path / "oss"
    monkeypatch.setenv("HC_CACHE_OSS_OVERFLOW_ROOT", str(remote))
    monkeypatch.setenv("HC_CACHE_LOCAL_RESERVE_BYTES", str(2**60))
    now = [1800000000.0]
    cache = LocalCacheBucket(tmp_path / "cache", "key", ttl_days=1, clock=lambda: now[0])
    monkeypatch.setattr(cache.overflow, "check_mount", lambda: None)
    upload = cache.init_multipart_upload(KEY).upload_id
    for i, part in enumerate((b"aaa", b"bbb"), start=1):
        cache.upload_part(KEY, upload, i, io.BytesIO(part))
    parts = cache.list_parts(KEY, upload).parts
    cache.complete_multipart_upload(KEY, upload, parts)
    payload = cache.directory(KEY) / "payload"
    assert payload.is_symlink() and payload.read_bytes() == b"aaabbb"
    assert list(remote.glob("*/*")) == [payload.resolve()]
    body = cache.get_object(KEY, byte_range=(2, 4))
    assert body.read() == b"abb"
    body.close()
    cache.overflow.reserve = 0
    assert cache.head_object(KEY).content_length == 6
    cache.put_object(KEY, b"local")
    assert not payload.is_symlink() and not list(remote.glob("*/*"))
    cache.overflow.reserve = 2**60
    cache.put_object(KEY, b"remote")
    now[0] += 86401
    assert cache.sweep(force=True) == 1
    assert not list(remote.glob("*/*"))


def test_unmounted_overflow_refuses_write_without_losing_existing_payload(tmp_path, monkeypatch):
    monkeypatch.setenv("HC_CACHE_OSS_OVERFLOW_ROOT", str(tmp_path / "unmounted"))
    cache = LocalCacheBucket(tmp_path / "cache", "key")
    cache.overflow.reserve = 0
    cache.put_object(KEY, b"old")
    cache.overflow.reserve = 2**60
    with pytest.raises(OSError, match="mount is unavailable"):
        cache.put_object(KEY, io.BytesIO(b"new"))
    assert (cache.directory(KEY) / "payload").read_bytes() == b"old"

def test_cache_service_uid_is_checked_before_creating_files(tmp_path, monkeypatch):
    import os

    root = tmp_path / "cache"
    monkeypatch.setenv("HC_CACHE_SERVICE_UID", str(os.geteuid() + 1))
    with pytest.raises(RuntimeError, match="platform service account"):
        LocalCacheBucket(root, "test")
    assert not root.exists()

    monkeypatch.setenv("HC_CACHE_SERVICE_UID", str(os.geteuid()))
    cache = LocalCacheBucket(root, "test")
    cache.put_object(KEY, b"data")
    assert cache.head_object(KEY).content_length == 4



def test_cleanup_cache_for_remote_only_and_sweep_orphans(tmp_path, monkeypatch):
    import os

    from hc_data_platform.storage.local_cache import cleanup_cache_for, local_cache_for

    remote = tmp_path / "oss"
    monkeypatch.setenv("HC_CACHE_OSS_OVERFLOW_ROOT", str(remote))
    monkeypatch.setenv("HC_CACHE_LOCAL_RESERVE_BYTES", str(2**60))
    now = [1800000000.0]
    cache = LocalCacheBucket(tmp_path / "cache", "key", clock=lambda: now[0])
    monkeypatch.setattr(cache.overflow, "check_mount", lambda: None)

    storage = OssObjectStorage(
        CacheRoutingBucket(
            SimpleNamespace(bucket_name="b", key_prefix=""),
            cache,
            remote_only=True,
        )
    )
    assert local_cache_for(storage) is None
    assert cleanup_cache_for(storage) is cache

    # Linked overflow payload must be kept
    cache.put_object(KEY, b"linked-payload")
    linked_target = (cache.directory(KEY) / "payload").resolve()

    # Unlinked old orphan overflow payload must be removed
    orphan_dir = remote / "ab"
    orphan_dir.mkdir(parents=True, exist_ok=True)
    orphan_file = orphan_dir / ("a" * 32)
    orphan_file.write_bytes(b"orphan-bytes")
    old_ts = now[0] - 7200
    os.utime(orphan_file, (old_ts, old_ts))

    # Recovery index & recent orphan must be preserved
    idx_dir = remote / ".recovery-index-v1"
    idx_dir.mkdir(parents=True, exist_ok=True)
    idx_file = idx_dir / "index.jsonl.gz"
    idx_file.write_bytes(b"idx")
    os.utime(idx_file, (old_ts, old_ts))

    recent_file = remote / "cd" / ("b" * 32)
    recent_file.parent.mkdir(parents=True, exist_ok=True)
    recent_file.write_bytes(b"fresh")
    os.utime(recent_file, (now[0], now[0]))

    # Old .uploads and .work dirs must be cleaned
    stale_upload = cache.root / ".uploads" / ("f" * 32)
    stale_upload.mkdir(parents=True, exist_ok=True)
    (stale_upload / "owner.json").write_text("{}")
    os.utime(stale_upload / "owner.json", (old_ts, old_ts))
    stale_work = cache.root / ".work" / "stale-dir"
    stale_work.mkdir(parents=True, exist_ok=True)
    os.utime(stale_work, (old_ts, old_ts))

    stats = cache.sweep_orphans(grace_seconds=3600.0)
    assert stats["orphan_overflow_files"] == 1
    assert stats["orphan_overflow_bytes"] == len(b"orphan-bytes")
    assert stats["orphan_uploads"] == 1
    assert stats["orphan_work_dirs"] == 1
    assert not orphan_file.exists()
    assert not stale_upload.exists()
    assert not stale_work.exists()
    assert linked_target.exists()
    assert idx_file.exists()
    assert recent_file.exists()
