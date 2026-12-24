from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from hc_data_platform.core.context import (
    RequestContext,
    bind_request_context,
    reset_request_context,
)
from hc_data_platform.episode_store.collection_delivery import CollectionDelivery
from hc_data_platform.episode_store.collection_delivery_models import (
    CollectionEpisodeSelection,
    RequestCollectionDelivery,
)
from hc_data_platform.episode_store.errors import PackageConflict
from hc_data_platform.episode_store.models import DataVersionRef, EpisodeIdentity
from hc_data_platform.security import AuthContext


def _make_ref(idx: int) -> DataVersionRef:
    return DataVersionRef(
        identity=EpisodeIdentity(
            organization_id="01",
            project_id="01",
            region_code="global",
            dataset_id="ds_scale",
            episode_id=f"ep_{idx:04d}",
            rollout_id=f"ro_{idx:04d}",
        ),
        data_version_id=f"dv_{idx:064x}",
        version=1,
        frame_count=10,
        storage_format="lerobot_v3",
        content_hash="c" * 64,
        schema_snapshot_id="ss_1",
        package_prefix=f"episodes/01/01/global/ds_scale/ep_{idx:04d}/v1",
    )


def _auth() -> AuthContext:
    return AuthContext(
        subject_id="tester",
        capabilities=frozenset(
            {"export.create", "export.read", "export.download", "annotation_task.read"}
        ),
        organization_ids=frozenset({"01"}),
        project_ids=frozenset({"01"}),
        region_codes=frozenset({"global"}),
        scope_pairs=frozenset({("01", "global")}),
        organization_scope_triples=frozenset({("01", "01", "global")}),
    )


def test_request_collection_allows_over_100_members() -> None:
    refs = [_make_ref(i) for i in range(105)]
    req = RequestCollectionDelivery(
        members=tuple(CollectionEpisodeSelection(data=r) for r in refs),
        modalities="rgbd",
        output_format="mcap",
    )
    assert len(req.members) == 105


def test_collection_delivery_freeze_runs_concurrently_and_passes_parent_manifest(
    monkeypatch,
) -> None:
    refs = [_make_ref(i) for i in range(12)]
    # Reverse input order to verify deterministic sorting by data_version_id.
    body = RequestCollectionDelivery(
        members=tuple(
            CollectionEpisodeSelection(
                data=r,
                annotation={
                    "task_id": f"task_{r.identity.episode_id}",
                    "revision": 0,
                    "track": {"track_id": "subtask", "label": "subtask", "annotation_ids": ()},
                },
            )
            for r in reversed(refs)
        ),
        modalities="rgbd",
        output_format="mcap",
    )

    active = 0
    max_active = 0
    lock = threading.Lock()
    passed_manifests: dict[str, str | None] = {}

    class FakePackage:
        def __init__(self, ref: DataVersionRef):
            self.receipt = SimpleNamespace(data=ref, manifest_sha256="a" * 64)

        def document(self, rel: str):
            if rel == "hc/modalities.json":
                return {"depth": {}}
            raise KeyError(rel)

    class FakeFiles:
        def open(self, identity, version_id):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            try:
                time.sleep(0.02)
                idx = int(identity.episode_id.split("_")[1])
                return FakePackage(refs[idx])
            finally:
                with lock:
                    active -= 1

    class FakeAnnotations:
        def authorize(self, task_id, auth, *, metadata_only=False):
            idx = int(task_id.split("_")[2])
            return SimpleNamespace(data_ref=refs[idx], current_revision=0)

        def freeze_selection(self, task_id, req, auth, *, parent_manifest_sha256=None):
            with lock:
                passed_manifests[task_id] = parent_manifest_sha256
            idx = int(task_id.split("_")[2])
            plan = SimpleNamespace(
                binding=SimpleNamespace(
                    task_id=task_id,
                    data=refs[idx],
                    revision=0,
                    track=SimpleNamespace(annotation_ids=()),
                ),
                parent_manifest_sha256=parent_manifest_sha256,
            )
            return SimpleNamespace(plan=plan)

    # Patch external helpers used inside freeze() so this runs purely in-memory.
    monkeypatch.setattr(
        "hc_data_platform.episode_store.collection_delivery.episode_records",
        lambda repo, scope, data_refs, export_filter: {},
    )
    monkeypatch.setattr(
        "hc_data_platform.episode_store.collection_delivery._resolve_approved_exclusions",
        lambda repo, scope, data_refs: {},
    )
    monkeypatch.setattr(
        "hc_data_platform.episode_store.normalized_export.selected_source",
        lambda package, holobrain=False, storage=None: None,
    )
    monkeypatch.setattr(
        "hc_data_platform.episode_store.original_export.originals",
        lambda package, storage=None: None,
    )
    monkeypatch.setattr(
        "hc_data_platform.episode_store.collection_delivery.selected_info",
        lambda package, modalities: ({}, set(), set()),
    )

    # Bypass CollectionDeliveryMember validation for our lightweight fake annotation plan.
    monkeypatch.setattr(
        "hc_data_platform.episode_store.collection_delivery.CollectionDeliveryMember",
        lambda **kwargs: SimpleNamespace(**kwargs),
    )
    monkeypatch.setattr(
        "hc_data_platform.episode_store.collection_delivery.CollectionDeliveryPlan",
        lambda **kwargs: SimpleNamespace(**kwargs),
    )

    owner = SimpleNamespace(
        repository=None,
        storage=None,
        packages=SimpleNamespace(files=FakeFiles()),
        annotations=FakeAnnotations(),
    )
    service = CollectionDelivery(owner)
    token = bind_request_context(
        RequestContext(organization_id="01", project_id="01", region_code="global")
    )
    try:
        plan, total_files, total_bytes = service.freeze(body, _auth())
    finally:
        reset_request_context(token)

    assert total_files is None and total_bytes is None
    assert [m.data.data_version_id for m in plan.members] == sorted(r.data_version_id for r in refs)
    assert max_active > 1
    assert len(passed_manifests) == len(refs)
    assert all(val == "a" * 64 for val in passed_manifests.values())


def test_collection_delivery_authorize_batches_query_and_detects_mismatch() -> None:
    refs = [_make_ref(1), _make_ref(2)]
    members = tuple(
        SimpleNamespace(
            data=r,
            annotation=SimpleNamespace(binding=SimpleNamespace(task_id=f"task_{i}")),
        )
        for i, r in enumerate(refs, start=1)
    )
    plan = SimpleNamespace(members=members)

    executed: list[tuple[str, tuple]] = []
    returned_rows = [
        ("task_1", refs[0].model_dump(mode="json")),
        ("task_2", refs[1].model_dump(mode="json")),
    ]

    class FakeCursor:
        def execute(self, sql, params=()):
            executed.append((sql, params))

        def fetchall(self):
            return returned_rows

    class FakeTx:
        def __enter__(self):
            return FakeCursor()

        def __exit__(self, *args):
            return False

    class FakeAnnotations:
        files = object()

        def authorize(self, task_id, auth, *, metadata_only=False):
            raise AssertionError("single-row authorize should not run when batch succeeds")

    owner = SimpleNamespace(
        repository=SimpleNamespace(transaction=lambda: FakeTx()),
        annotations=FakeAnnotations(),
    )
    service = CollectionDelivery(owner)
    token = bind_request_context(
        RequestContext(organization_id="01", project_id="01", region_code="global")
    )
    try:
        service.authorize(plan, _auth(), metadata_only=True)
        assert len(executed) == 1
        assert "FROM annotation.annotation_tasks" in executed[0][0]
        assert executed[0][1][3] == ["task_1", "task_2"]

        returned_rows[1] = ("task_2", refs[0].model_dump(mode="json"))
        with pytest.raises(PackageConflict):
            service.authorize(plan, _auth(), metadata_only=True)
    finally:
        reset_request_context(token)


def test_verified_file_cache_downloads_concurrently_and_protects_pinned(tmp_path) -> None:
    import hashlib
    from concurrent.futures import ThreadPoolExecutor

    from hc_data_platform.episode_store.files import VerifiedFileCache
    from hc_data_platform.episode_store.models import FileEntry

    payloads = {
        f"k{i}": f"payload-{i:04d}".encode()
        for i in range(6)
    }
    active = 0
    max_active = 0
    lock = threading.Lock()

    class SlowStorage:
        def head(self, key: str):
            raise AssertionError("head() must not be called")

        def read_chunks(self, key: str):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            try:
                time.sleep(0.05)
                yield payloads[key]
            finally:
                with lock:
                    active -= 1

    cache = VerifiedFileCache(tmp_path / "cache", capacity_bytes=200, max_object_bytes=200)
    try:
        entries = {
            key: FileEntry(
                path=key,
                size=len(body),
                sha256=hashlib.sha256(body).hexdigest(),
                media_type="application/octet-stream",
            )
            for key, body in payloads.items()
        }

        def fetch(item):
            key, entry = item
            with cache.file(SlowStorage(), key, entry) as path:
                assert path.read_bytes() == payloads[key]

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(fetch, entries.items()))

        assert max_active > 1

        # Verify read_verified_bytes skips head() and serves warm hits without OSS reads.
        calls = 0

        class CountingStorage:
            def head(self, key: str):
                raise AssertionError("head() must not be called")

            def read_chunks(self, key: str):
                nonlocal calls
                calls += 1
                yield payloads[key]

        k0 = "k0"
        body0 = payloads[k0]
        sha0 = hashlib.sha256(body0).hexdigest()
        cache2 = VerifiedFileCache(tmp_path / "cache2", capacity_bytes=1024, max_object_bytes=1024)
        try:
            assert cache2.read_verified_bytes(
                CountingStorage(), k0, expected_sha256=sha0, expected_size=len(body0)
            ) == body0
            assert calls == 1
            # Warm hit: zero additional OSS calls.
            assert cache2.read_verified_bytes(
                CountingStorage(), k0, expected_sha256=sha0, expected_size=len(body0)
            ) == body0
            assert calls == 1

            with pytest.raises(PackageConflict):
                cache2.read_verified_bytes(
                    CountingStorage(), k0, expected_sha256="0" * 64, expected_size=len(body0)
                )
        finally:
            cache2.close()
    finally:
        cache.close()


def test_build_oss_bucket_configures_large_session_pool(monkeypatch) -> None:
    import sys
    import types

    captured = {}

    class FakeSession:
        def __init__(self, *, pool_size=None):
            captured["pool_size"] = pool_size

    class FakeAuth:
        def __init__(self, ak, sk):
            pass

    class FakeBucket:
        def __init__(self, auth, endpoint, bucket, **options):
            self.bucket_name = bucket
            captured["options"] = options

    fake_oss2 = types.SimpleNamespace(Auth=FakeAuth, Bucket=FakeBucket, Session=FakeSession)
    monkeypatch.setitem(sys.modules, "oss2", fake_oss2)

    from hc_data_platform.storage.oss_client import build_oss_bucket

    build_oss_bucket(
        endpoint="https://oss-cn-beijing.aliyuncs.com",
        bucket="test-bucket",
        access_key="ak",
        secret_key="sk",
    )
    assert captured["pool_size"] == 64
    assert "session" in captured["options"]


def test_read_verified_bytes_uses_in_memory_cache_when_disk_capacity_is_zero(tmp_path) -> None:
    import hashlib

    from hc_data_platform.episode_store.files import VerifiedFileCache

    body = b'{"ok": true}'
    sha = hashlib.sha256(body).hexdigest()
    calls = 0

    class CountingStorage:
        def read_chunks(self, key: str):
            nonlocal calls
            calls += 1
            yield body

    cache = VerifiedFileCache(tmp_path, capacity_bytes=0, max_object_bytes=1024)
    try:
        assert cache.read_verified_bytes(
            CountingStorage(), "k", expected_sha256=sha, expected_size=len(body)
        ) == body
        assert calls == 1
        assert cache.read_verified_bytes(
            CountingStorage(), "k", expected_sha256=sha, expected_size=len(body)
        ) == body
        assert calls == 1
    finally:
        cache.close()


def test_batch_load_frozen_annotations_uses_canonical_format_constant() -> None:
    from hc_data_platform.annotation.revision_files import FORMAT as ANN_FORMAT
    from hc_data_platform.episode_store.collection_delivery import (
        _batch_load_frozen_annotations,
    )

    ref = _make_ref(1)
    member = CollectionEpisodeSelection(
        data=ref,
        annotation={
            "task_id": "task_1",
            "revision": 0,
            "track": {"track_id": "subtask", "label": "subtask", "annotation_ids": ()},
        },
    )
    executed: list[tuple[str, tuple]] = []

    class FakeCursor:
        def execute(self, sql, params=()):
            executed.append((sql, params))

        def fetchall(self):
            return []

    class FakeTx:
        def __enter__(self):
            return FakeCursor()

        def __exit__(self, *args):
            return False

    repo = SimpleNamespace(transaction=lambda: FakeTx())
    result = _batch_load_frozen_annotations(repo, ("01", "01", "global"), [member], _auth())
    assert result == {}
    rf_queries = [q for q in executed if "FROM annotation.revision_files" in q[0]]
    assert len(rf_queries) == 1
    assert ANN_FORMAT in rf_queries[0][1]


def test_delivery_work_directory_routing(tmp_path, monkeypatch) -> None:
    from hc_data_platform.episode_store.delivery import delivery_work_directory

    pkg_dir = tmp_path / "packages"
    tmp_dir = tmp_path / "var_tmp"
    overflow_dir = tmp_path / "overflow"
    explicit_dir = tmp_path / "explicit"
    tmp_dir.mkdir()
    overflow_dir.mkdir()

    monkeypatch.delenv("HC_DELIVERY_WORK_ROOT", raising=False)
    monkeypatch.delenv("TMPDIR", raising=False)
    monkeypatch.delenv("HC_CACHE_OSS_OVERFLOW_ROOT", raising=False)
    assert delivery_work_directory(pkg_dir, member_count=10) == pkg_dir / "complete-deliveries"

    monkeypatch.setenv("TMPDIR", str(tmp_dir))
    assert delivery_work_directory(pkg_dir, member_count=10) == tmp_dir / "hc-complete-deliveries"

    monkeypatch.setenv("HC_CACHE_OSS_OVERFLOW_ROOT", str(overflow_dir))
    assert (
        delivery_work_directory(pkg_dir, member_count=1201)
        == overflow_dir / "complete-deliveries"
    )

    monkeypatch.setenv("HC_DELIVERY_WORK_ROOT", str(explicit_dir))
    assert delivery_work_directory(pkg_dir, member_count=1201) == explicit_dir


def test_collection_delivery_build_unlinks_staged_files_after_archiving(
    tmp_path, monkeypatch
) -> None:
    import hashlib
    import zipfile

    from hc_data_platform.episode_store.collection_delivery import CollectionDelivery

    root = tmp_path / "collection"
    root.mkdir()
    payload_a = b"mcap-bytes-alpha" * 10
    payload_b = b"mcap-bytes-beta" * 10
    (root / "a.mcap").write_bytes(payload_a)
    (root / "b.mcap").write_bytes(payload_b)
    archive_path = tmp_path / "delivery.zip"

    manifest = {
        "files": [
            {
                "path": "a.mcap",
                "size": len(payload_a),
                "sha256": hashlib.sha256(payload_a).hexdigest(),
            },
            {
                "path": "b.mcap",
                "size": len(payload_b),
                "sha256": hashlib.sha256(payload_b).hexdigest(),
            },
        ],
        "members": [],
    }

    fake_adapter = SimpleNamespace(
        standalone_dataset=False,
        homogeneous=False,
        writer=lambda *args, **kwargs: (manifest, None),
    )
    monkeypatch.setattr(
        "hc_data_platform.episode_store.export_formats.from_archive",
        lambda archive_format: fake_adapter,
    )

    repo = SimpleNamespace(
        phase=lambda *args: None,
        pin_totals=lambda *args: None,
        progress=lambda *args: None,
    )
    owner = SimpleNamespace(repository=repo, storage=None)
    service = CollectionDelivery(owner)
    service.sources = lambda plan: []
    plan = SimpleNamespace(
        archive_format="mcap_collection_zip/16",
        modalities="rgbd",
        members=(),
        processor_version="hc-export/1",
    )

    checksum, size = service.build(plan, tmp_path, archive_path, {}, lambda: None)
    assert size == archive_path.stat().st_size
    assert checksum == hashlib.sha256(archive_path.read_bytes()).hexdigest()
    # Both staged source files must be unlinked once safely verified inside delivery.zip.
    assert not (root / "a.mcap").exists()
    assert not (root / "b.mcap").exists()
    with zipfile.ZipFile(archive_path) as zf:
        assert zf.read("collection/a.mcap") == payload_a
        assert zf.read("collection/b.mcap") == payload_b
