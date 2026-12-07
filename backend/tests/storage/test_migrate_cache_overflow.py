import errno
import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from urllib.parse import parse_qs, urlsplit

import pytest

from hc_data_platform.storage import migrate_cache_overflow as migration
from hc_data_platform.storage.local_cache import LocalCacheBucket

KEY = "episode-deliveries/test/archive.zip"
OTHER = "recording-previews/test/frame.jpg"
BODY = b"archive bytes" * 300


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.setenv("HC_CACHE_OSS_OVERFLOW_ROOT", str(tmp_path / "oss"))
    monkeypatch.setenv("HC_CACHE_LOCAL_RESERVE_BYTES", "0")
    bucket = LocalCacheBucket(tmp_path / "cache", "test")
    bucket.put_object(KEY, BODY, headers={"content-length": str(len(BODY)),
                                          "x-oss-meta-sha256": hashlib.sha256(BODY).hexdigest()})
    return bucket


def available(cache, monkeypatch):
    monkeypatch.setattr(cache.overflow, "check_mount", lambda: None)


def test_read_only_inventory_and_exact_limits(cache, monkeypatch):
    cache.put_object(OTHER, b"photo")
    payload = cache.directory(KEY) / "payload"
    metadata = cache.directory(KEY) / "meta.json"
    before = (metadata.read_bytes(), metadata.stat().st_mtime_ns, payload.stat().st_ino)
    report = migration.migrate(cache, keys=[KEY, OTHER], max_bytes=len(BODY) - 1)
    assert report["selected_bytes"] == 5
    assert report["kinds"]["episode-deliveries"]["limited_objects"] == 1
    assert (metadata.read_bytes(), metadata.stat().st_mtime_ns, payload.stat().st_ino) == before
    assert not cache.overflow.root.exists()
    available(cache, monkeypatch)
    report = migration.migrate(cache, keys=[KEY, OTHER], apply=True, max_objects=1)
    assert report["selected_objects"] == 1 and report["selected_bytes"] == len(BODY)
    assert payload.is_symlink() and not (cache.directory(OTHER) / "payload").is_symlink()


def test_previous_signed_url_and_open_reader_survive_idempotent_move(cache, monkeypatch):
    available(cache, monkeypatch)
    url = urlsplit(cache.sign_url("GET", KEY, 300))
    query = parse_qs(url.query)
    path = cache.directory(KEY) / "payload"
    metadata = path.parent / "meta.json"
    opened = cache.get_object(KEY)
    before = metadata.read_bytes(), metadata.stat().st_mtime_ns
    try:
        assert migration.migrate(cache, apply=True)["selected_objects"] == 1
        assert (metadata.read_bytes(), metadata.stat().st_mtime_ns) == before
        assert opened.read() == BODY
    finally:
        opened.close()
    assert path.resolve().read_bytes() == BODY
    target, _ = cache.signed_file(*url.path.split("/")[-2:], int(query["expires"][0]), query["signature"][0])
    assert target.read_bytes() == BODY
    result = migration.migrate(cache, apply=True)
    assert result["selected_objects"] == 0 and result["kinds"]["episode-deliveries"]["linked_objects"] == 1
    assert list(cache.overflow.root.glob("*/*")) == [path.resolve()]


@pytest.mark.parametrize("failure", ["mount", "checksum", "readback", "publication", "partial_write"])
def test_failure_retains_local_with_no_unreferenced_object(cache, monkeypatch, failure):
    payload = cache.directory(KEY) / "payload"
    if failure == "mount":
        with pytest.raises(OSError, match="mount is unavailable"):
            migration.migrate(cache, apply=True)
        assert payload.read_bytes() == BODY and not payload.is_symlink()
        return
    available(cache, monkeypatch)
    if failure == "checksum":
        payload.write_bytes(b"X" * len(BODY))
    elif failure == "readback":
        monkeypatch.setattr(migration.hashlib, "file_digest", lambda *a, **kw: hashlib.sha256(b"different"))
    elif failure == "publication":
        def fail_replace(src, dst):
            raise OSError(errno.EIO, "simulated publication failure")
        monkeypatch.setattr(migration.os, "replace", fail_replace)
    elif failure == "partial_write":
        def fail_flush(_):
            raise OSError(errno.EIO, "flush failed")
        monkeypatch.setattr(migration.os, "fsync", fail_flush)
    previous = payload.read_bytes()
    result = migration.migrate(cache, apply=True)
    assert result["errors"] == 1
    assert not payload.is_symlink() and payload.read_bytes() == previous
    assert not list(cache.overflow.root.glob("*/*"))
    assert set(f.name for f in payload.parent.iterdir()) == {"meta.json", "payload"}


def test_logical_owner_receipt_bound_and_external_link_rejected(cache, monkeypatch, tmp_path):
    available(cache, monkeypatch)
    payload = cache.directory(KEY) / "payload"
    meta = payload.parent / "meta.json"
    original = json.loads(meta.read_text())
    for override in ({"key": OTHER}, {"size": -1}, {"headers": {"x-oss-meta-sha256": "0" * 64}}):
        meta.write_text(json.dumps({**original, **override}))
        assert migration.migrate(cache, apply=True)["errors"] == 1
        assert payload.read_bytes() == BODY and not payload.is_symlink()
    meta.write_text(json.dumps(original))
    outside = tmp_path / "non-cache"
    outside.write_bytes(BODY)
    payload.unlink()
    payload.symlink_to(outside)
    assert migration.migrate(cache, apply=True)["errors"] == 1
    assert outside.read_bytes() == BODY and os.readlink(payload) == str(outside)


def test_two_simultaneous_migrations_copy_once(cache, monkeypatch):
    available(cache, monkeypatch)
    barrier = Barrier(2)
    def worker(_):
        barrier.wait(timeout=5)
        return migration.migrate(cache, keys=[KEY], apply=True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(worker, (1, 2)))
    assert sorted(x["selected_objects"] for x in results) == [0, 1]
    assert sum(x["errors"] for x in results) == 0
    assert len(list(cache.overflow.root.glob("*/*"))) == 1



def test_creation_collision_and_postpublication_error_preserve_other_data(cache, monkeypatch):
    available(cache, monkeypatch)
    path = cache.directory(KEY) / "payload"
    root = cache.overflow.root
    token = "1" * 32
    remote = root / token[:2] / token
    remote.parent.mkdir(parents=True)
    remote.write_bytes(b"unrelated")
    from types import SimpleNamespace
    monkeypatch.setattr(migration.uuid, "uuid4", lambda: SimpleNamespace(hex=token))
    assert migration.migrate(cache, apply=True)["errors"] == 1
    assert remote.read_bytes() == b"unrelated"
    assert path.read_bytes() == BODY and not path.is_symlink()

    token = "2" * 32
    original_replace = os.replace
    def replace_then_fail(src, dest):
        original_replace(src, dest)
        raise OSError(errno.EIO, "reported after publication")
    monkeypatch.setattr(migration.os, "replace", replace_then_fail)
    assert migration.migrate(cache, apply=True)["errors"] == 1
    assert path.is_symlink() and path.read_bytes() == BODY
    assert remote.read_bytes() == b"unrelated"
    assert migration.migrate(cache, apply=True)["kinds"]["episode-deliveries"]["linked_objects"] == 1


def test_inode_device_filter_is_checked_without_touching_other_payloads(cache, monkeypatch):
    available(cache, monkeypatch)
    path = cache.directory(KEY) / "payload"
    dev = path.lstat().st_dev
    actual = f"{os.major(dev)}:{os.minor(dev)}"
    other = f"{os.major(dev)}:{os.minor(dev) + 1}"
    report = migration.migrate(cache, payload_device=actual)
    assert report["selected_bytes"] == len(BODY)
    skipped = migration.migrate(cache, apply=True, payload_device=other)
    assert skipped["selected_objects"] == 0 and not path.is_symlink()
    stats = skipped["kinds"]["episode-deliveries"]
    assert stats["skipped_other_device_objects"] == 1
    assert stats["skipped_other_device_bytes"] == len(BODY)
    assert stats["skipped_other_device_allocated_bytes"] == path.lstat().st_blocks * 512
    assert not cache.overflow.root.exists()
    assert migration.migrate(cache, apply=True, payload_device=actual)["selected_objects"] == 1
    assert migration.migrate(cache, payload_device=other)["kinds"]["episode-deliveries"]["linked_objects"] == 1
    with pytest.raises(ValueError, match="MAJOR:MINOR"):
        migration.migrate(cache, payload_device="suspicious-device")

def test_remote_index_can_restore_an_old_url_without_original_local_catalog(cache, tmp_path, monkeypatch):
    import gzip
    from hc_data_platform.storage.cache_overflow_index import save_index

    available(cache, monkeypatch)
    cache.put_object(KEY, BODY, headers={"content-type": "application/zip", "authorization": "not-stored"})
    cache.put_object(OTHER, b"unmigrated")
    signature = cache.sign_url("GET", KEY, 60)
    assert migration.migrate(cache, apply=True, keys=[KEY])["errors"] == 0

    report = save_index(cache)
    assert report["indexed_objects"] == report["pending_local"] == 1
    path = cache.overflow.root / report["index_relative"]
    assert hashlib.sha256(path.read_bytes()).hexdigest() == report["index_sha256"]
    entry = json.loads(gzip.decompress(path.read_bytes()))
    assert "authorization" not in entry["metadata"]["headers"]

    restored = LocalCacheBucket(tmp_path / "restored", cache.signing_key.decode())
    restored.overflow.check_mount = cache.overflow.check_mount  # isolated filesystem stands in for OSSFS
    folder = restored.directory(KEY)
    folder.mkdir(parents=True)
    (folder / "meta.json").write_text(json.dumps(entry["metadata"]))
    (folder / "payload").symlink_to(cache.overflow.root / entry["payload"])
    assert restored.metadata(KEY)["sha256"] == hashlib.sha256(BODY).hexdigest()
    body = restored.get_object(KEY, byte_range=(2, 11))
    try:
        assert body.read() == BODY[2:12]
    finally:
        body.close()
    assert urlsplit(signature).path == urlsplit(restored.sign_url("GET", KEY, 60)).path
