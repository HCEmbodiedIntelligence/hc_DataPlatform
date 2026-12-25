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


def test_lerobot_web_upload_commit_propagates_request_context_to_io_workers() -> None:
    """Verify LeRobotWebUploadService.commit propagates RequestContext to all pool workers."""
    import json

    from hc_data_platform.lerobot_imports.models import (
        CommitLeRobotImportV1,
        CompleteLeRobotAssetV1,
        CreateLeRobotImportV1,
        LeRobotSourceFileV1,
    )
    from hc_data_platform.lerobot_imports.service import LeRobotWebUploadService
    from hc_data_platform.object_storage.memory import InMemoryObjectStorage
    from hc_data_platform.security.auth import AuthContext
    from hc_data_platform.tools.hf_unitree_g1_to_mcap import CAMERAS

    lock = threading.Lock()
    seen_calls: list[tuple[str, str, str | None, int]] = []

    class _ContextCheckingMemoryStorage(InMemoryObjectStorage):
        def head(self, key: str):
            ctx = current_request_context()
            with lock:
                seen_calls.append(("head", key, ctx.organization_id, threading.get_ident()))
            return super().head(key)

        def read_chunks(self, key: str, chunk_size: int = 8 * 1024 * 1024):
            ctx = current_request_context()
            with lock:
                seen_calls.append(("read_chunks", key, ctx.organization_id, threading.get_ident()))
            yield from super().read_chunks(key, chunk_size=chunk_size)

        def put_json(self, key: str, value: dict, *, if_none_match: bool):
            ctx = current_request_context()
            with lock:
                seen_calls.append(("put_json", key, ctx.organization_id, threading.get_ident()))
            return super().put_json(key, value, if_none_match=if_none_match)

    backing = _ContextCheckingMemoryStorage()
    directory = _make_org_directory(lambda _cfg: (backing,))
    scoped_storage = ScopedObjectStore(directory, 0)
    service = LeRobotWebUploadService(storage=scoped_storage)
    auth = AuthContext(
        subject_id="uploader-01",
        organization_ids=frozenset({"01"}),
        project_ids=frozenset({"01"}),
        region_codes=frozenset({"global"}),
        capabilities=frozenset({"upload.read", "upload.manage"}),
        scope_pairs=frozenset({("01", "global")}),
        organization_scope_triples=frozenset({("01", "01", "global")}),
    )

    def _upload_all(manifest: CreateLeRobotImportV1, bodies: dict[str, bytes]) -> str:
        grant = service.begin(
            auth=auth,
            organization_id="01",
            project_id="01",
            region_code="global",
            manifest=manifest,
        )
        for asset in grant.assets:
            assert asset.multipart_upload_id is not None
            body = bodies[asset.path]
            service.upload_part(
                auth=auth,
                organization_id="01",
                project_id="01",
                region_code="global",
                import_id=grant.import_id,
                dataset_id=manifest.dataset_id,
                path=asset.path,
                multipart_upload_id=asset.multipart_upload_id,
                part_number=1,
                body=io.BytesIO(body),
                size=len(body),
            )
            service.complete_asset(
                auth=auth,
                organization_id="01",
                project_id="01",
                region_code="global",
                import_id=grant.import_id,
                command=CompleteLeRobotAssetV1(
                    dataset_id=manifest.dataset_id,
                    path=asset.path,
                    multipart_upload_id=asset.multipart_upload_id,
                    size=len(body),
                    part_count=1,
                ),
            )
        return grant.import_id

    token = bind_request_context(
        RequestContext(organization_id="01", project_id="01", region_code="global")
    )
    try:
        # Case A: Multi-file MCAP STORE_ONLY upload + idempotent re-commit fast-path.
        mcap_bodies = {f"session-{i}.mcap": f"mcap-payload-{i}".encode() for i in range(4)}
        mcap_manifest = CreateLeRobotImportV1(
            dataset_id="dataset-mcap",
            collection_task_id="task-mcap",
            robot_id="robot-mcap",
            source_format="MCAP",
            processing_mode="STORE_ONLY",
            files=tuple(
                LeRobotSourceFileV1(path=path, size=len(body), part_count=1)
                for path, body in mcap_bodies.items()
            ),
        )
        mcap_import_id = _upload_all(mcap_manifest, mcap_bodies)
        seen_calls.clear()
        accepted_mcap = service.commit(
            auth=auth,
            organization_id="01",
            project_id="01",
            region_code="global",
            import_id=mcap_import_id,
            command=CommitLeRobotImportV1(manifest=mcap_manifest),
        )
        assert accepted_mcap.source_file_count == 4
        mcap_read_orgs = [
            org for op, key, org, _ in seen_calls if op == "read_chunks" and "/source/" in key
        ]
        assert len(mcap_read_orgs) == 4
        assert all(org == "01" for org in mcap_read_orgs)
        accepted_mcap_again = service.commit(
            auth=auth,
            organization_id="01",
            project_id="01",
            region_code="global",
            import_id=mcap_import_id,
            command=CommitLeRobotImportV1(manifest=mcap_manifest),
        )
        assert accepted_mcap_again == accepted_mcap

        # Case B: Multi-episode LEROBOT_V3 PROCESS upload verifying both pools.
        features = {
            "observation.state.ee_state": {},
            "observation.state.hand_state": {},
            "observation.state.robot_q_current": {},
            "action.ee_action": {},
            "action.hand_cmd": {},
            "action.robot_q_desired": {},
            **{camera.feature_key: {"dtype": "video"} for camera in CAMERAS},
        }
        info = {
            "codebase_version": "v3.0",
            "robot_type": "unitree_g1",
            "total_episodes": 3,
            "fps": 30,
            "data_path": "data/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet",
            "video_path": "videos/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}.mp4",
            "features": features,
        }
        lerobot_bodies = {
            "meta/info.json": json.dumps(info).encode(),
            "meta/episodes/chunk-000/file-000.parquet": b"ep-parquet",
            "data/chunk-000/file-000.parquet": b"data-parquet",
            **{
                f"videos/{camera.feature_key}/chunk-000/file-000.mp4": (
                    f"video-{camera.feature_key}".encode()
                )
                for camera in CAMERAS
            },
        }
        lerobot_manifest = CreateLeRobotImportV1(
            dataset_id="dataset-lerobot",
            collection_task_id="task-lerobot",
            robot_id="robot-lerobot",
            source_format="LEROBOT_V3",
            processing_mode="PROCESS",
            info=info,
            files=tuple(
                LeRobotSourceFileV1(path=path, size=len(body), part_count=1)
                for path, body in lerobot_bodies.items()
            ),
        )
        lerobot_import_id = _upload_all(lerobot_manifest, lerobot_bodies)
        seen_calls.clear()
        accepted_lerobot = service.commit(
            auth=auth,
            organization_id="01",
            project_id="01",
            region_code="global",
            import_id=lerobot_import_id,
            command=CommitLeRobotImportV1(manifest=lerobot_manifest),
        )
        assert accepted_lerobot.status == "EPISODES_QUEUED"
        assert accepted_lerobot.episode_task_count == 3
        episode_puts = [
            org for op, key, org, _ in seen_calls if op == "put_json" and "/episodes/" in key
        ]
        assert len(episode_puts) == 3
        assert all(org == "01" for org in episode_puts)
        read_orgs = [
            org for op, key, org, _ in seen_calls if op == "read_chunks" and "/source/" in key
        ]
        assert len(read_orgs) >= len(lerobot_bodies)
        assert all(org == "01" for org in read_orgs)
    finally:
        reset_request_context(token)


# Call sites verified not to inherit RequestContext because they either bind it
# explicitly inside the worker function or never touch ScopedObjectStore.
_VERIFIED_THREADPOOL_ALLOWLIST: frozenset[tuple[str, str]] = frozenset(
    {
        ("annotation/model_router.py", "_run_job_item"),
        ("episode_store/governance/releases.py", "_verify_remote_one"),
        ("episode_store/capture/media.py", "select"),
        ("episode_store/validation.py", "check_video"),
        ("storage/usage_objects.py", "list_interval"),
        ("continuous_recordings/internal/mcap_native_prepare.py", "writers[topic].write"),
        ("episode_store/export_concurrency.py", "process_fn"),
    }
)


def test_all_threadpool_submissions_propagate_or_bind_request_context() -> None:
    """Guard against new ThreadPoolExecutor submit/map calls dropping RequestContext."""
    import ast
    from pathlib import Path

    src_root = Path(__file__).resolve().parents[2] / "src" / "hc_data_platform"
    assert src_root.is_dir(), f"source root missing: {src_root}"
    violations: list[str] = []
    for py_file in sorted(src_root.rglob("*.py")):
        source = py_file.read_text(encoding="utf-8", errors="ignore")
        if "ThreadPoolExecutor" not in source:
            continue
        rel = py_file.relative_to(src_root).as_posix()
        tree = ast.parse(source, filename=str(py_file))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("submit", "map")
                and node.args
            ):
                target = ast.unparse(node.args[0])
                if "copy_context" in target or "caller.copy" in target:
                    continue
                if (rel, target) in _VERIFIED_THREADPOOL_ALLOWLIST:
                    continue
                violations.append(f"{rel}:{node.lineno}: {ast.unparse(node)[:140]}")
    assert not violations, (
        "Found ThreadPoolExecutor submit/map calls without copy_context().run; "
        "use pool.submit(copy_context().run, fn, ...) so ScopedObjectStore keeps "
        "RequestContext:\n" + "\n".join(violations)
    )
