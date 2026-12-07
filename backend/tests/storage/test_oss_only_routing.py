import hashlib
from io import BytesIO
from types import SimpleNamespace

import pytest

from hc_data_platform.object_storage.immutable import MultipartImmutableWriter
from hc_data_platform.object_storage.models import ObjectIntegrityError
from hc_data_platform.object_storage.providers import OssObjectStorage
from hc_data_platform.storage.local_cache import CacheError, CacheRoutingBucket, LocalCacheBucket, local_cache_for
from hc_data_platform.storage.oss_prefix import PrefixedOssBucket
from tests.storage.test_oss_client import FakeOssBucket


class Remote(FakeOssBucket):
    def head_object(self, key):
        if key not in self.objects:
            raise CacheError(404, "NoSuchKey")
        return super().head_object(key)

    def get_object(self, key, byte_range=None):
        self.head_object(key)
        data = self.objects[key][0]
        if byte_range:
            first, last = byte_range
            data = data[first:last + 1]
        return BytesIO(data)

    def list_objects_v2(self, *, prefix, **kwargs):
        return SimpleNamespace(object_list=[SimpleNamespace(key=key) for key in sorted(self.objects) if key.startswith(prefix)],
                               prefix_list=[], is_truncated=False, next_continuation_token="")

    def delete_object(self, key):
        self.objects.pop(key, None)


@pytest.mark.parametrize("use_overflow", [False, True])
def test_durable_writes_and_legacy_readback(tmp_path, monkeypatch, use_overflow):
    if use_overflow:
        monkeypatch.setenv("HC_CACHE_OSS_OVERFLOW_ROOT", str(tmp_path / "overflow"))
        monkeypatch.setenv("HC_CACHE_LOCAL_RESERVE_BYTES", str(2**60))
    cache = LocalCacheBucket(tmp_path / "cache", "test")
    monkeypatch.setattr(cache.overflow, "check_mount", lambda: None)
    raw = Remote()
    remote = PrefixedOssBucket(raw, "site")
    router = CacheRoutingBucket(remote, cache, local_processing=False, remote_only=True)
    storage = OssObjectStorage(router)
    assert local_cache_for(storage) is None
    old = "recording-previews/org/record.mp4"
    key = "episode-deliveries/org/new.zip"
    derived = "derived-mcap/org/p/r/j/" + "a" * 64 + "/source/selected.mcap"
    for legacy in (old, derived):
        cache.put_object(legacy, b"legacy")
        assert (cache.directory(legacy) / "payload").is_symlink() == use_overflow
        assert router.head_object(legacy).content_length == 6
        body = router.get_object(legacy, byte_range=(1, 3))
        try:
            assert body.read() == b"ega"
        finally:
            body.close()
        assert router.sign_url("GET", legacy, 60).startswith("/api/v1/local-cache/")
    body = b"archive"
    writer = MultipartImmutableWriter(storage)
    writer.write_immutable(key, BytesIO(body), size=len(body), sha256=hashlib.sha256(body).hexdigest())
    assert raw.objects["site/" + key][0] == body and not (cache.directory(key) / "payload").exists()
    with pytest.raises(ObjectIntegrityError):
        writer.write_immutable(old, BytesIO(body), size=len(body), sha256=hashlib.sha256(body).hexdigest())
    assert "site/" + old not in raw.objects
    writer.write_immutable(old, BytesIO(b"legacy"), size=6, sha256=hashlib.sha256(b"legacy").hexdigest())
    assert raw.objects["site/" + old][0] == b"legacy"
    assert router.sign_url("GET", old, 60).startswith("https://")
    # An existing authoritative object must remain writable/verifiable when the old disk is stale.
    cache.put_object(old, b"obsolete")
    writer.write_immutable(old, BytesIO(b"legacy"), size=6, sha256=hashlib.sha256(b"legacy").hexdigest())
    seen=[]
    token=""
    while True:
        page=router.list_objects_v2(continuation_token=token, max_keys=1)
        seen.extend(obj.key for obj in page.object_list)
        if not page.is_truncated:
            break
        token=page.next_continuation_token
    assert sorted(seen) == sorted([old, key, derived])
    monkeypatch.setattr(raw, "get_object", lambda *a, **kw: (_ for _ in ()).throw(CacheError(403, "AccessDenied")))
    with pytest.raises(CacheError, match="AccessDenied"):
        router.get_object(old)


def test_inflight_legacy_multipart_finishes_to_verified_remote(tmp_path):
    remote = Remote()
    cache = LocalCacheBucket(tmp_path / "cache", "test")
    bucket = CacheRoutingBucket(PrefixedOssBucket(remote, "site"), cache, remote_only=True)
    key = "episode-deliveries/o/pending.zip"
    upload = cache.init_multipart_upload(key).upload_id
    bucket.upload_part(key, upload, 1, BytesIO(b"pending"))
    bucket.complete_multipart_upload(key, upload, bucket.list_parts(key, upload).parts)
    assert remote.objects["site/" + key][0] == b"pending"
