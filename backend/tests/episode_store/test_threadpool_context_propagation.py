"""Regression tests for propagating RequestContext across ThreadPoolExecutor workers."""

from __future__ import annotations

import hashlib
import io
import threading
from types import SimpleNamespace

import pytest

from hc_data_platform.collection_tasks.deletion import TaskObjectPurger
from hc_data_platform.core.config import Settings
from hc_data_platform.core.context import (
    RequestContext,
    bind_request_context,
    current_request_context,
    reset_request_context,
)
from hc_data_platform.core.errors import ProblemException
from hc_data_platform.episode_store.service import EpisodePackageService
from hc_data_platform.object_storage.immutable import MultipartImmutableWriter
from hc_data_platform.platform_ops.object_store_config import organization_storage_key
from hc_data_platform.storage.organization_storage import (
    OrganizationStorage,
    ScopedBotoClient,
    ScopedObjectStore,
)


class _FakeConfigRepo:
    def __init__(self, records: dict[str, object]) -> None:
        self._records = records

    def current(self, key: str):
        return self._records.get(key)


def _make_org_directory(build):
    boot = Settings(
        environment="local",
        object_store_provider="oss",
        object_store_endpoint="https://oss-cn-beijing.aliyuncs.com",
        object_store_bucket="",
        object_store_prefix="",
        object_store_owner_organization_id="01",
    )
    repo = _FakeConfigRepo(
        {
            organization_storage_key(boot.platform_environment_id, "01"): SimpleNamespace(
                revision=1,
                settings_updates=lambda: {
                    "object_store_provider": "oss",
                    "object_store_bucket": "bucket-org-01",
                    "object_store_prefix": "prefix-01",
                    "object_store_cache_root": None,
                },
            )
        }
    )
    return OrganizationStorage(boot, repo, lambda _p: None, build)


def test_recover_bundle_propagates_request_context_to_head_workers() -> None:
    seen_threads: list[int] = []
    seen_orgs: list[str] = []
    lock = threading.Lock()

    class _FakeStorage:
        def head(self, key: str):
            ctx = current_request_context()
            with lock:
                seen_threads.append(threading.get_ident())
                seen_orgs.append(ctx.organization_id)
            return SimpleNamespace(size=10)

    directory = _make_org_directory(lambda _cfg: (_FakeStorage(),))
    scoped_storage = ScopedObjectStore(directory, 0)

    entries = [
        SimpleNamespace(path=f"data/chunk-{i:03d}.parquet", size=10)
        for i in range(6)
    ]
    source = SimpleNamespace(
        identity=SimpleNamespace(
            organization_id="01",
            project_id="01",
            region_code="global",
            dataset_id="ds-1",
            episode_id="ep-1",
            rollout_id="roll-1",
            scope=("01", "01", "global"),
        ),
        data_version_id="dv-1",
        package_prefix="episodes/ep-1/dv-1",
    )
    receipt = SimpleNamespace(data=SimpleNamespace(identity=source.identity))
    manifest = SimpleNamespace(input=source, files=entries)
    package = SimpleNamespace(manifest=manifest, receipt=receipt)

    service = object.__new__(EpisodePackageService)
    service.storage = scoped_storage
    service.repository = SimpleNamespace(get=lambda _identity, _dv: object())
    service.files = SimpleNamespace(open=lambda _identity, _dv: package)
    service.schemas = SimpleNamespace(register_schema=lambda _schema: None)
    published_calls = []
    service._publish_committed = lambda r, s, sch, proj: published_calls.append(
        (r, s, sch, proj)
    ) or "published"

    class _FakePlan:
        def __init__(self, inp, schema_snapshot) -> None:
            self.input = inp
            self.schema_snapshot = schema_snapshot

        def model_dump(self, mode: str = "json") -> dict:
            return {}

        @staticmethod
        def model_validate(data: dict) -> dict:
            return data

    plan = _FakePlan(source, SimpleNamespace())
    # Without request context, recover_bundle must still fail closed.
    with pytest.raises(RuntimeError, match="no RequestContext is bound"):
        EpisodePackageService.recover_bundle(service, plan)

    token = bind_request_context(
        RequestContext(organization_id="01", project_id="01", region_code="global")
    )
    try:
        result = EpisodePackageService.recover_bundle(service, plan)
    finally:
        reset_request_context(token)

    assert result == "published"
    assert len(published_calls) == 1
    assert len(seen_orgs) == len(entries)
    assert all(org == "01" for org in seen_orgs)


def test_recover_bundle_missing_context_fails_closed_inside_storage() -> None:
    """Confirm ScopedObjectStore rejects unbound context when called without a binding."""
    directory = _make_org_directory(
        lambda _cfg: (SimpleNamespace(head=lambda _k: SimpleNamespace(size=10)),)
    )
    scoped_storage = ScopedObjectStore(directory, 0)
    with pytest.raises(ProblemException) as exc:
        scoped_storage.head("episodes/ep-1/dv-1/a")
    assert exc.value.problem.code == "STORAGE_ORGANIZATION_REQUIRED"


def test_task_object_purger_propagates_request_context_to_delete_workers() -> None:
    deleted: list[tuple[str, str, str]] = []
    lock = threading.Lock()

    class _FakeBotoClient:
        def delete_object(self, *, Bucket: str, Key: str) -> None:
            ctx = current_request_context()
            with lock:
                deleted.append((ctx.organization_id, Bucket, Key))

        def get_bucket_versioning(self, *, Bucket: str) -> dict:
            return {}

        def head_object(self, *, Bucket: str, Key: str):
            err = Exception("NotFound")
            err.response = {"Error": {"Code": "404"}}
            raise err

    directory = _make_org_directory(lambda _cfg: (_FakeBotoClient(),))
    scoped_client = ScopedBotoClient(directory, 0)
    purger = TaskObjectPurger(scoped_client, "bucket-org-01")
    keys = [f"org/proj/obj-{i}" for i in range(6)]

    token = bind_request_context(
        RequestContext(organization_id="01", project_id="01", region_code="global")
    )
    try:
        purger.purge({"multiparts": [], "objects": keys, "local_files": []})
    finally:
        reset_request_context(token)

    assert len(deleted) == len(keys)
    assert all(org == "01" and bucket == "bucket-org-01" for org, bucket, _ in deleted)
    assert {key for _, _, key in deleted} == set(keys)


def test_multipart_immutable_writer_propagates_request_context_to_part_workers() -> None:
    part_orgs: list[tuple[int, str]] = []
    lock = threading.Lock()
    payload = b"a" * (9 * 1024 * 1024)
    digest = hashlib.sha256(payload).hexdigest()

    class _FakeMultipartStorage:
        def __init__(self) -> None:
            self._stored: dict[str, bytes] = {}
            self._parts: dict[int, bytes] = {}

        def head(self, key: str):
            if key not in self._stored:
                return None
            return SimpleNamespace(size=len(self._stored[key]), crc64=None)

        def create_multipart(self, key: str) -> str:
            return "upload-1"

        def upload_part_stream(self, key: str, upload: str, part_no: int, body, length: int):
            ctx = current_request_context()
            data = body.read()
            assert len(data) == length
            with lock:
                self._parts[part_no] = data
                part_orgs.append((part_no, ctx.organization_id))
            return SimpleNamespace(etag=f"etag-{part_no}")

        def complete_multipart(self, key: str, upload: str, parts) -> None:
            self._stored[key] = b"".join(self._parts[p.part_number] for p in parts)

        def abort_multipart(self, key: str, upload: str) -> None:
            self._parts.clear()

        def read_stream(self, key: str):
            return io.BytesIO(self._stored[key])

        def get_stream(self, key: str):
            return io.BytesIO(self._stored[key])

        def read_bytes(self, key: str) -> bytes:
            return self._stored[key]

        def read_chunks(self, key: str):
            yield self._stored[key]

    directory = _make_org_directory(lambda _cfg: (_FakeMultipartStorage(),))
    scoped_storage = ScopedObjectStore(directory, 0)
    writer = MultipartImmutableWriter(scoped_storage)

    token = bind_request_context(
        RequestContext(organization_id="01", project_id="01", region_code="global")
    )
    try:
        verified = writer.write_immutable(
            "episodes/big.bin",
            io.BytesIO(payload),
            size=len(payload),
            sha256=digest,
        )
    finally:
        reset_request_context(token)

    assert verified.size == len(payload)
    assert verified.sha256 == digest
    assert len(part_orgs) == 2
    assert all(org == "01" for _, org in part_orgs)
