import asyncio
import hashlib
import io
import json
from zipfile import ZipFile

import pytest

from hc_data_platform.core.errors import ProblemException
from hc_data_platform.object_storage.memory import InMemoryObjectStorage
from hc_data_platform.object_storage.providers import OssObjectStorage
from hc_data_platform.storage import export_archive
from hc_data_platform.storage.local_cache import CacheRoutingBucket
from hc_data_platform.storage.oss_prefix import PrefixedOssBucket
from tests.ingest.test_adapters import FakeOssBucket, OssPart


class ExportBucket(FakeOssBucket):
    bucket_name = "managed-datasets"

    def upload_part(self, key, upload_id, number, part, headers):
        body = part.read()
        assert len(body) == int(headers["Content-Length"])
        self.uploads[key, upload_id][number] = body
        return OssPart(number, body)


async def consume(response):
    return [json.loads(line) async for line in response.body_iterator]


def chunks(body):
    yield body[:5]
    yield body[5:]


def test_export_writes_real_object_under_configured_prefix_and_supports_repeated_reads(monkeypatch):
    monkeypatch.setattr(export_archive, "PART_SIZE", 32)
    # Actual adapter and production cache routing with an in-process OSS transport.
    bucket = ExportBucket()
    storage = OssObjectStorage(
        CacheRoutingBucket(PrefixedOssBucket(bucket, "managed"), None),
        part_info_factory=lambda number, etag, size: (number, etag, size),
    )
    zipped = io.BytesIO()
    with ZipFile(zipped, "w") as archive:
        archive.writestr("episode/a.bin", b"data")
    body = zipped.getvalue()
    response = export_archive.publish_archive(
        storage,
        ("org", "project", "cn"),
        "dataset.zip",
        chunks(body),
        expected_sha256=hashlib.sha256(body).hexdigest(),
    )
    events = asyncio.run(consume(response))
    uri = events[-1]["oss_uri"]
    assert events[0] == {"uploaded_bytes": 32}
    assert uri.startswith("oss://managed-datasets/managed/exports/org/project/cn/")
    assert uri.endswith("/dataset.zip") and "?" not in uri
    assert events[-1]["uploaded_bytes"] == len(body)
    for _ in range(2):
        assert b"".join(storage.read_chunks(uri)) == body
    assert not bucket.uploads


def test_failed_or_cancelled_upload_leaves_no_incomplete_object(monkeypatch):
    monkeypatch.setattr(export_archive, "PART_SIZE", 2)
    storage = InMemoryObjectStorage()
    events = export_archive.upload_events(storage, "k", "oss://b/k", chunks(b"broken"), "wrong")
    assert "error" in json.loads(list(events)[-1])
    assert not storage.objects and not storage._uploads
    events = export_archive.upload_events(storage, "k", "oss://b/k", chunks(b"cancel"))
    assert "uploaded_bytes" in json.loads(next(events))
    events.close()
    assert not storage.objects and not storage._uploads


def test_other_providers_cannot_issue_oss_addresses():
    with pytest.raises(ProblemException) as exc:
        export_archive.publish_archive(
            InMemoryObjectStorage(), ("o", "p", "r"), "data.zip", chunks(b"")
        )
    assert exc.value.problem.code == "OSS_EXPORT_UNAVAILABLE"

def test_complete_export_reads_multiple_oss_listparts_pages():
    # oss2 parses the XML NextPartNumberMarker into ListPartsResult.next_marker.
    from types import SimpleNamespace

    class PaginatedBucket(ExportBucket):
        def list_parts(self, key, upload_id, *, marker, max_parts):
            entries = self.uploads[key, upload_id]
            numbers = [number for number in sorted(entries) if number > int(marker)][:max_parts]
            return SimpleNamespace(
                parts=[OssPart(number, entries[number]) for number in numbers],
                is_truncated=numbers[-1] < max(entries),
                next_marker=str(numbers[-1]),
            )

    bucket = PaginatedBucket()
    storage = OssObjectStorage(bucket, part_info_factory=lambda number, etag, size: (number, etag, size))
    key = "exports/scoped/archive.zip"
    upload = storage.create_multipart(key)
    receipts = []
    for number in range(1, 1002):
        part = storage.upload_part_stream(key, upload, number, io.BytesIO(b"x"), 1)
        receipts.append(export_archive.CompletedPart(number, part.etag))
    assert storage.complete_multipart(key, upload, receipts).size == 1001

@pytest.mark.parametrize(("items", "lanes"), [(50, 1), (51, 4), (1200, 4)])
def test_bundle_parallelism_keeps_part_numbers_and_bytes(monkeypatch, items, lanes):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, Lock

    gate, filled, lock = Event(), Event(), Lock()
    active = peak = 0

    class MeasuredStorage(InMemoryObjectStorage):
        def upload_part_stream(self, *args):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(active, peak)
                if active == lanes:
                    filled.set()
            try:
                assert gate.wait(4)
                return super().upload_part_stream(*args)
            finally:
                with lock:
                    active -= 1

    storage = MeasuredStorage()
    monkeypatch.setattr(export_archive, "PART_SIZE", 8)
    data = bytes(range(120)) * items
    with ThreadPoolExecutor(max_workers=1) as reader:
        stream = export_archive.upload_events(storage, "test.zip", "oss://test/test.zip",
                                              chunks(data), item_count=items)
        result = reader.submit(list, stream)
        try:
            assert filled.wait(4)
        finally:
            gate.set()
        events = [json.loads(e) for e in result.result()]
    assert peak == lanes
    assert events[-1] == {"uploaded_bytes": len(data), "oss_uri": "oss://test/test.zip"}
    assert b"".join(storage.read_chunks("test.zip")) == data


def test_parallel_failure_aborts_upload_after_workers_exit(monkeypatch):
    from threading import Event
    failed = Event()

    class BrokenStorage(InMemoryObjectStorage):
        def upload_part_stream(self, key, upload, number, stream, size):
            if number == 2:
                failed.set()
                raise OSError("part failed")
            assert failed.wait(3)
            return super().upload_part_stream(key, upload, number, stream, size)

    storage = BrokenStorage()
    monkeypatch.setattr(export_archive, "PART_SIZE", 2)
    events = list(export_archive.upload_events(storage, "failed.zip", "unused", chunks(b"12345678"), item_count=51))
    assert "error" in json.loads(events[-1])
    assert not storage.objects and not storage._uploads


def test_copy_archive_uses_server_copy_and_skips_read_chunks(monkeypatch):
    class CopyBucket(ExportBucket):
        def __init__(self):
            super().__init__()
            self.copy_calls = []
            self.upload_part_copy_calls = []

        def copy_object(self, source_bucket, source_key, target_key, headers=None):
            self.copy_calls.append((source_bucket, source_key, target_key, headers))
            self.objects[target_key] = self.objects[source_key]
            return SimpleNamespace(etag=hashlib.md5(self.objects[target_key], usedforsecurity=False).hexdigest())

        def upload_part_copy(
            self,
            source_bucket,
            source_key,
            byte_range,
            target_key,
            upload_id,
            part_number,
            headers=None,
        ):
            self.upload_part_copy_calls.append((source_bucket, source_key, byte_range, target_key, upload_id, part_number))
            start, end = byte_range
            chunk = self.objects[source_key][start : end + 1]
            self.uploads[target_key, upload_id][part_number] = chunk
            return OssPart(part_number, chunk)

    from types import SimpleNamespace

    bucket = CopyBucket()
    storage = OssObjectStorage(
        CacheRoutingBucket(PrefixedOssBucket(bucket, "managed"), None, remote_only=True),
        part_info_factory=lambda number, etag, size: (number, etag, size),
    )
    payload = b"server-copied-zip-payload"
    src_key = "episode-deliveries/scope/job-1.zip"
    bucket.objects["managed/" + src_key] = payload
    read_calls = []
    orig_get = bucket.get_object
    bucket.get_object = lambda k: read_calls.append(k) or orig_get(k)

    completed = []
    resp = export_archive.copy_archive(
        storage,
        ("org", "project", "cn"),
        "dataset.zip",
        src_key,
        size=len(payload),
        sha256=hashlib.sha256(payload).hexdigest(),
        on_complete=lambda: completed.append(True),
    )
    events = asyncio.run(consume(resp))
    assert len(events) == 1
    assert events[0]["uploaded_bytes"] == len(payload)
    uri = events[0]["oss_uri"]
    assert uri.startswith("oss://managed-datasets/managed/exports/org/project/cn/")
    assert uri.endswith("/dataset.zip")
    assert completed == [True]
    assert read_calls == []
    assert len(bucket.copy_calls) == 1
    assert b"".join(storage.read_chunks(uri)) == payload


def test_copy_archive_multipart_upload_part_copy_and_abort_on_failure(monkeypatch):
    from hc_data_platform.object_storage import providers

    class CopyBucket(ExportBucket):
        def __init__(self):
            super().__init__()
            self.upload_part_copy_calls = []
            self.fail_part = None

        def copy_object(self, source_bucket, source_key, target_key, headers=None):
            raise AssertionError("single copy_object should not be used above limit")

        def upload_part_copy(
            self,
            source_bucket,
            source_key,
            byte_range,
            target_key,
            upload_id,
            part_number,
            headers=None,
        ):
            self.upload_part_copy_calls.append((byte_range, part_number))
            if self.fail_part == part_number:
                raise OSError("copy part failed")
            start, end = byte_range
            chunk = self.objects[source_key][start : end + 1]
            self.uploads[target_key, upload_id][part_number] = chunk
            return OssPart(part_number, chunk)

    monkeypatch.setattr(providers, "OSS_SINGLE_COPY_LIMIT", 4)
    monkeypatch.setattr(providers, "OSS_COPY_PART_SIZE", 4)

    bucket = CopyBucket()
    storage = OssObjectStorage(
        CacheRoutingBucket(PrefixedOssBucket(bucket, "managed"), None, remote_only=True),
        part_info_factory=lambda number, etag, size: (number, etag, size),
    )
    payload = b"0123456789"
    src_key = "episode-deliveries/scope/big.zip"
    bucket.objects["managed/" + src_key] = payload

    resp = export_archive.copy_archive(
        storage, ("org", "project", "cn"), "big.zip", src_key, size=len(payload)
    )
    events = asyncio.run(consume(resp))
    assert events[-1]["uploaded_bytes"] == 10
    assert bucket.upload_part_copy_calls == [((0, 3), 1), ((4, 7), 2), ((8, 9), 3)]
    assert b"".join(storage.read_chunks(events[-1]["oss_uri"])) == payload
    assert not bucket.uploads

    bucket.fail_part = 2
    resp_fail = export_archive.copy_archive(
        storage, ("org", "project", "cn"), "fail.zip", src_key, size=len(payload)
    )
    fail_events = asyncio.run(consume(resp_fail))
    assert "error" in fail_events[-1]
    assert not bucket.uploads


def test_copy_archive_falls_back_when_read_chunks_monkeypatched_or_local_cache_only(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from hc_data_platform.storage.local_cache import LocalCacheBucket

    class CopyBucket(ExportBucket):
        def __init__(self):
            super().__init__()
            self.copy_calls = 0

        def copy_object(self, source_bucket, source_key, target_key, headers=None):
            self.copy_calls += 1
            self.objects[target_key] = self.objects[source_key]
            return SimpleNamespace(etag=hashlib.md5(self.objects[target_key], usedforsecurity=False).hexdigest())

        def upload_part_copy(self, *args, **kwargs):
            raise AssertionError("not expected")

    payload = b"fallback-payload"
    sha = hashlib.sha256(payload).hexdigest()

    # Case 1: monkeypatched read_chunks on storage instance disables can_server_copy
    bucket1 = CopyBucket()
    storage1 = OssObjectStorage(
        PrefixedOssBucket(bucket1, "managed"),
        part_info_factory=lambda number, etag, size: (number, etag, size),
    )
    src_key = "episode-deliveries/scope/job.zip"
    bucket1.objects["managed/" + src_key] = payload
    patched_reads = []
    monkeypatch.setattr(storage1, "read_chunks", lambda k: patched_reads.append(k) or (b for b in (payload,)))
    resp1 = export_archive.copy_archive(
        storage1, ("org", "project", "cn"), "patched.zip", src_key, size=len(payload), sha256=sha
    )
    events1 = asyncio.run(consume(resp1))
    assert events1[-1]["uploaded_bytes"] == len(payload)
    assert patched_reads == [src_key]
    assert bucket1.copy_calls == 0

    # Case 2: CacheRoutingBucket holding key in local cache (local_key != None)
    bucket2 = CopyBucket()
    cache = LocalCacheBucket(tmp_path / "cache", "test-signing-key")
    routing = CacheRoutingBucket(PrefixedOssBucket(bucket2, "managed"), cache, local_processing=True)
    storage2 = OssObjectStorage(routing, part_info_factory=lambda number, etag, size: (number, etag, size))
    local_key = "episode-previews/local-only.zip"
    routing.put_object(local_key, payload)
    assert not storage2.can_server_copy(local_key)
    resp2 = export_archive.copy_archive(
        storage2, ("org", "project", "cn"), "local.zip", local_key, size=len(payload), sha256=sha
    )
    events2 = asyncio.run(consume(resp2))
    assert events2[-1]["uploaded_bytes"] == len(payload)
    assert bucket2.copy_calls == 0
    assert b"".join(storage2.read_chunks(events2[-1]["oss_uri"])) == payload


def test_copy_and_publish_archive_invoke_on_published():
    from types import SimpleNamespace

    class CopyBucket(ExportBucket):
        def copy_object(self, source_bucket, source_key, target_key, headers=None):
            self.objects[target_key] = self.objects[source_key]
            return SimpleNamespace(
                etag=hashlib.md5(self.objects[target_key], usedforsecurity=False).hexdigest()
            )

    payload = b"published-callback-bytes"
    sha = hashlib.sha256(payload).hexdigest()
    bucket = CopyBucket()
    storage = OssObjectStorage(
        PrefixedOssBucket(bucket, "managed"),
        part_info_factory=lambda number, etag, size: (number, etag, size),
    )
    src_key = "episode-deliveries/scope/job.zip"
    bucket.objects["managed/" + src_key] = payload

    copied = []
    resp_copy = export_archive.copy_archive(
        storage,
        ("org", "project", "cn"),
        "copied.zip",
        src_key,
        size=len(payload),
        on_published=lambda uri, size: copied.append((uri, size)),
    )
    events_copy = asyncio.run(consume(resp_copy))
    assert copied == [(events_copy[-1]["oss_uri"], len(payload))]

    uploaded = []
    resp_pub = export_archive.publish_archive(
        storage,
        ("org", "project", "cn"),
        "uploaded.zip",
        (b for b in (payload,)),
        expected_sha256=sha,
        on_published=lambda uri, size: uploaded.append((uri, size)),
    )
    events_pub = asyncio.run(consume(resp_pub))
    assert uploaded == [(events_pub[-1]["oss_uri"], len(payload))]
