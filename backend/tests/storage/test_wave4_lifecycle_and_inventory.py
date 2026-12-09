from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5

from hc_data_platform.continuous_recordings.asset_models import (
    CameraRecordingConfigV1,
    CreateRecordingUploadCommand,
    RecordingAsset,
    RecordingConfigurationV1,
    RecordingScope,
    RecordingUpload,
)
from hc_data_platform.continuous_recordings.previews import preview_key
from hc_data_platform.core.config import Settings
from hc_data_platform.core.context import (
    RequestContext,
    bind_request_context,
    reset_request_context,
)
from hc_data_platform.object_storage.providers import OssObjectStorage
from hc_data_platform.platform_ops.object_store_config import organization_storage_key
from hc_data_platform.storage.cache_lifecycle import ACTIONS, CacheLifecycle
from hc_data_platform.storage.inventory import (
    PostgresStorageInventoryCatalog,
    S3StorageInventoryProvider,
    StorageInventorySnapshotProducer,
)
from hc_data_platform.storage.inventory_worker import run_inventory_cycle
from hc_data_platform.storage.local_cache import (
    CacheError,
    CacheRoutingBucket,
    LocalCacheBucket,
    cleanup_cache_for,
    local_cache_for,
    remote_inventory_client,
    unwrap_storage_target,
)
from hc_data_platform.storage.models import LifecyclePolicyState
from hc_data_platform.storage.organization_storage import (
    OrganizationStorage,
    ScopedBotoClient,
    ScopedObjectStore,
)
from hc_data_platform.storage.oss_client import OssBotoCompatClient
from hc_data_platform.storage.oss_prefix import PrefixedOssBucket
from hc_data_platform.storage.service import S3PersistentExportStore
from tests.storage.test_oss_client import FakeOssBucket


def test_unwrap_storage_target_handles_scoped_store_and_boto_client(tmp_path) -> None:
    raw_bucket = FakeOssBucket()
    cache = LocalCacheBucket(tmp_path / "cache", "secret")
    routing = CacheRoutingBucket(PrefixedOssBucket(raw_bucket, "site"), cache, remote_only=True)
    oss_store = OssObjectStorage(routing)
    boto_fake = SimpleNamespace(_bucket=routing, head_object=lambda **kw: {})

    boot = Settings(
        environment="local",
        object_store_owner_organization_id="o",
        object_store_bucket="unconfigured",
    )
    stored = SimpleNamespace(
        revision=1,
        settings_updates=lambda: {
            "object_store_provider": "oss",
            "object_store_bucket": "org-bucket",
            "object_store_prefix": "site",
            "object_store_cache_root": None,
        },
    )
    repo_cfg = SimpleNamespace(
        current=lambda key: stored
        if key == organization_storage_key(boot.platform_environment_id, "o")
        else None
    )
    directory = OrganizationStorage(
        boot,
        repo_cfg,
        lambda _p: "o",
        lambda _cfg: (boto_fake, boto_fake, oss_store, None, None),
    )

    scoped_client = ScopedBotoClient(directory, 0)
    scoped_store = ScopedObjectStore(directory, 2)

    tok = bind_request_context(
        RequestContext(organization_id="o", project_id="p", region_code="r")
    )
    try:
        assert unwrap_storage_target(scoped_store) is oss_store
        assert unwrap_storage_target(scoped_client) is boto_fake
        assert cleanup_cache_for(scoped_store) is cache
        assert local_cache_for(scoped_store) is None
        inv_client = remote_inventory_client(scoped_client)
        assert getattr(inv_client, "_bucket", None) is routing.remote
    finally:
        reset_request_context(tok)


def test_inventory_uses_dynamic_org_settings_and_triggers_usage_refresh(
    monkeypatch,
) -> None:
    boot_bucket = "hc-unconfigured"
    active_settings = SimpleNamespace(
        object_store_bucket="real-org-bucket",
        object_store_provider="oss",
        artifact_prefix="exports",
    )

    class FakeClient:
        def __init__(self) -> None:
            self.calls = []

        def current_settings(self):
            return active_settings

        def head_object(self, **kwargs):
            self.calls.append(("head", kwargs))
            return {
                "ContentLength": 42,
                "LastModified": datetime(2026, 12, 8, tzinfo=timezone.utc),
            }

        def list_objects_v2(self, **kwargs):
            self.calls.append(("list", kwargs))
            prefix = str(kwargs.get("Prefix", ""))
            if prefix.startswith("lance/"):
                return {
                    "Contents": [
                        {
                            "Key": "lance/p/ds-1/data/0.lance",
                            "Size": 100,
                            "LastModified": datetime(2026, 12, 8, tzinfo=timezone.utc),
                        }
                    ],
                    "IsTruncated": False,
                }
            return {"Contents": [], "IsTruncated": False}

    class FakeCursor:
        def __init__(self) -> None:
            self._rows = []
            self.description = ()

        def execute(self, sql, params=()):
            if "FROM publishing.publication_assets" in sql:
                self._rows = [
                    (
                        "ds-1",
                        "v1",
                        "MANIFEST",
                        "/ds-1/manifest.json",
                        42,
                        datetime(2026, 12, 8, tzinfo=timezone.utc),
                    )
                ]
                self.description = tuple(
                    (col,)
                    for col in (
                        "dataset_id",
                        "dataset_version",
                        "asset_kind",
                        "artifact_uri",
                        "size_bytes",
                        "created_at",
                    )
                )
            elif "FROM lance_datasets" in sql:
                self._rows = [
                    (
                        "ds-1",
                        "oss://real-org-bucket/lance/p/ds-1/",
                        datetime(2026, 12, 8, tzinfo=timezone.utc),
                    )
                ]
                self.description = tuple(
                    (col,) for col in ("dataset_id", "dataset_uri", "updated_at")
                )
            else:
                self._rows = []
                self.description = ()

        def fetchall(self):
            return self._rows

        def close(self):
            return None

    class FakeConn:
        def cursor(self):
            return FakeCursor()

        def close(self):
            return None

    monkeypatch.setattr(
        "hc_data_platform.storage.inventory.package_inventory_rows",
        lambda cursor, project_id: cursor.execute("empty"),
    )

    catalog = PostgresStorageInventoryCatalog(
        lambda: FakeConn(),
        object_store_bucket=boot_bucket,
        object_store_scheme="s3",
        artifact_prefix="legacy",
        settings_resolver=lambda: active_settings,
    )
    client = FakeClient()
    provider = S3StorageInventoryProvider(
        client,
        boot_bucket,
        bucket_resolver=lambda: active_settings.object_store_bucket,
    )
    recorded = []
    call_order = []

    def _record_snapshot(**kw):
        call_order.append("producer.run")
        recorded.append(kw)
        return SimpleNamespace(snapshot_id=kw["snapshot_id"], physical_total_bytes="42")

    service = SimpleNamespace(record_inventory_snapshot=_record_snapshot)
    producer = StorageInventorySnapshotProducer(
        catalog,
        provider,
        service,
        provider_name="s3",
        provider_name_resolver=lambda: active_settings.object_store_provider,
        clock=lambda: datetime(2026, 12, 8, tzinfo=timezone.utc),
    )

    refreshed = []

    def failing_refresh(raw_scope: str) -> None:
        call_order.append("usage_report_refresh")
        refreshed.append(raw_scope)
        raise RuntimeError("sqlite busy should not block snapshot publication")

    snapshots = run_inventory_cycle(
        producer,
        scopes=("org-1/p/global",),
        strict=True,
        cache_retention=lambda _s: call_order.append("cache_retention"),
        retired_episode_cleanup=lambda _s: call_order.append("retired_episode_cleanup"),
        inventory_retention=lambda _s: call_order.append("inventory_retention"),
        usage_report_refresh=failing_refresh,
    )
    assert len(snapshots) == 1
    assert refreshed == ["org-1/p/global"]
    assert call_order == [
        "cache_retention",
        "retired_episode_cleanup",
        "producer.run",
        "inventory_retention",
        "usage_report_refresh",
    ]
    assert all(call[1]["Bucket"] == "real-org-bucket" for call in client.calls)
    facts = recorded[0]["facts"]
    assert all(f.physical_instance_id.startswith("oss:") for f in facts)


def test_cache_lifecycle_batch_loads_recording_previews_and_expires_dead_batches() -> None:
    now = datetime(2026, 12, 8, tzinfo=timezone.utc)
    old_ts = (now - timedelta(days=10)).timestamp()
    raw = FakeOssBucket()
    raw._modified = {}

    def _head(key):
        if key not in raw.objects:
            raise CacheError(404, "NoSuchKey")
        hdr = raw.objects[key][1]
        return SimpleNamespace(
            content_length=len(raw.objects[key][0]),
            etag=hdr.get("etag", "etag"),
            headers={
                "x-oss-meta-sha256": hdr.get("etag", "etag"),
                "Content-Length": str(len(raw.objects[key][0])),
            },
            last_modified=raw._modified.get(key, old_ts),
        )

    raw.head_object = _head
    raw.get_object_meta = _head
    raw.list_objects_v2 = lambda *, prefix="", **kw: SimpleNamespace(
        object_list=[
            SimpleNamespace(key=k, size=len(v[0]), last_modified=raw._modified.get(k, old_ts))
            for k, v in sorted(raw.objects.items())
            if k.startswith(prefix)
        ],
        prefix_list=[],
        is_truncated=False,
        next_continuation_token="",
    )
    raw.delete_object = lambda key: raw.objects.pop(key, None)

    storage = OssObjectStorage(PrefixedOssBucket(raw, ""))

    def make_upload_and_asset(suffix: str, rec_id: str):
        uid = uuid5(NAMESPACE_URL, f"upload-{suffix}")
        cam = CameraRecordingConfigV1(
            camera_id="head",
            topic="/cam/head",
            fps=30,
            width=64,
            height=48,
            codec="h264",
            clock_domain="ros2",
            time_base_denominator=30,
        )
        cmd = CreateRecordingUploadCommand(
            recording_id=rec_id,
            rollout_id=f"{rec_id}-ep",
            data_package_id="pkg",
            collection_task_id="task",
            collection_job_id="job",
            robot_id="rob",
            device_id="rob",
            capture_started_at=now,
            capture_ended_at=now + timedelta(seconds=1),
            recording_config=RecordingConfigurationV1(
                collection_mode="RGB",
                time_source="RGB_LOG_TIME",
                recorder_version="native-mcap-recording/3",
                primary_clock_domain="ros2",
                cameras=(cam,),
            ),
            assets=(
                {
                    "path": "videos/head.mp4",
                    "role": "RAW_VIDEO",
                    "camera_id": "head",
                    "media_type": "video/mp4",
                    "size": 3,
                    "sha256": suffix[0] * 64,
                },
                {
                    "path": "sensors/robot.mcap",
                    "role": "SENSOR_DATA",
                    "media_type": "application/mcap",
                    "size": 4,
                    "sha256": "8" * 64,
                },
                {
                    "path": "recording-config.json",
                    "role": "RECORDING_CONFIG",
                    "media_type": "application/json",
                    "size": 2,
                    "sha256": suffix[1] * 64,
                },
            ),
        )
        up = RecordingUpload(
            scope=RecordingScope(organization_id="o", project_id="p", region_code="r"),
            upload_id=uid,
            command=cmd,
            manifest_sha256=suffix[1] * 64,
            status="COMMITTED",
            created_by="t",
            created_at=now,
            updated_at=now,
        )
        ast = RecordingAsset(
            scope=up.scope,
            upload_id=uid,
            asset_id=uuid5(uid, "videos/head.mp4"),
            manifest=cmd.assets[0],
            object_key=f"derived-mcap/o/p/r/{suffix * 32}/videos/head.mp4",
            multipart_upload_id="platform-derived",
            status="COMMITTED",
            committed_at=now,
        )
        return up, ast

    up_qc, ast_qc = make_upload_and_asset("12", "rec-qc")
    up_active, ast_active = make_upload_and_asset("34", "rec-active")
    up_sup, ast_sup = make_upload_and_asset("56", "rec-sup")

    qc_preview = preview_key(up_qc, ast_qc, [ast_qc])
    active_preview = preview_key(up_active, ast_active, [ast_active])
    sup_preview = preview_key(up_sup, ast_sup, [ast_sup])

    raw.objects[qc_preview] = (b"qc", {"etag": "e1"})
    raw.objects[qc_preview + ".json"] = (b"{}", {"etag": "e1j"})
    raw.objects[active_preview] = (b"act", {"etag": "e2"})
    raw.objects[sup_preview] = (b"sup", {"etag": "e3"})
    raw.objects["raw/active.mcap"] = (b"rawact", {"etag": "eraw"})

    query_count = 0

    def execute(sql, params=()):
        nonlocal query_count
        query_count += 1
        if "FROM ingest.recording_uploads" in sql:
            return SimpleNamespace(
                fetchall=lambda: [
                    (str(up_qc.upload_id), up_qc.model_dump(mode="json")),
                    (str(up_active.upload_id), up_active.model_dump(mode="json")),
                    (str(up_sup.upload_id), up_sup.model_dump(mode="json")),
                ]
            )
        if "FROM ingest.recording_upload_assets" in sql:
            return SimpleNamespace(
                fetchall=lambda: [
                    (str(up_qc.upload_id), ast_qc.model_dump(mode="json")),
                    (str(up_active.upload_id), ast_active.model_dump(mode="json")),
                    (str(up_sup.upload_id), ast_sup.model_dump(mode="json")),
                ]
            )
        if "FROM ingest.continuous_recordings" in sql:
            return SimpleNamespace(
                fetchall=lambda: [
                    ("rec-qc", str(up_qc.upload_id), "QC_FAILED", None),
                    ("rec-active", str(up_active.upload_id), "SLICED", None),
                    ("rec-sup", str(up_sup.upload_id), "SLICED", "9" * 64),
                ]
            )
        if "FROM ingest.mcap_processing_files" in sql:
            return SimpleNamespace(
                fetchall=lambda: [
                    (
                        "1" * 64,
                        "rs1",
                        "rec-qc",
                        "READY",
                        True,
                        {"object_key": "raw/missing", "size": 5},
                        now,
                    ),
                    (
                        "2" * 64,
                        "rs2",
                        "rec-active",
                        "READY",
                        True,
                        {"object_key": "raw/active.mcap", "size": 6},
                        now,
                    ),
                    (
                        "3" * 64,
                        "rs3",
                        "rec-sup",
                        "READY",
                        True,
                        {"object_key": "raw/missing2", "size": 5},
                        now,
                    ),
                ]
            )
        return SimpleNamespace(fetchall=lambda: [], fetchone=lambda: None)

    @contextmanager
    def conns():
        yield SimpleNamespace(execute=execute)

    rec_policy = SimpleNamespace(
        action=ACTIONS["recording-previews"],
        state=LifecyclePolicyState.ENABLED,
        minimum_age_days=7,
        priority=100,
        policy_id="p-rec",
        version=1,
    )
    events = []
    repo = SimpleNamespace(all_policies=lambda **kw: [rec_policy], append_audit=events.append)
    collector = CacheLifecycle(conns, storage, repo, clock=lambda: now)
    collector._processing_lifecycle = lambda raw_scope: None
    collector.test_copies = lambda scope: None

    tok = bind_request_context(
        RequestContext(organization_id="o", project_id="p", region_code="r")
    )
    try:
        collector("o/p/r")
    finally:
        reset_request_context(tok)

    assert query_count == 5
    assert qc_preview not in raw.objects
    assert qc_preview + ".json" not in raw.objects
    assert sup_preview not in raw.objects
    assert active_preview not in raw.objects
    assert len(events) == 4



def test_preview_eligibility_handles_ret_rows_with_7_col_proc_rows() -> None:
    now = datetime(2026, 12, 8, tzinfo=timezone.utc)
    old_ts = (now - timedelta(days=10)).timestamp()
    raw = FakeOssBucket()
    raw._modified = {}

    def _head(key):
        if key not in raw.objects:
            raise CacheError(404, "NoSuchKey")
        hdr = raw.objects[key][1]
        return SimpleNamespace(
            content_length=len(raw.objects[key][0]),
            etag=hdr.get("etag", "etag"),
            headers={
                "x-oss-meta-sha256": hdr.get("etag", "etag"),
                "Content-Length": str(len(raw.objects[key][0])),
            },
            last_modified=raw._modified.get(key, old_ts),
        )

    raw.head_object = _head
    raw.get_object_meta = _head
    raw.list_objects_v2 = lambda *, prefix="", **kw: SimpleNamespace(
        object_list=[
            SimpleNamespace(key=k, size=len(v[0]), last_modified=raw._modified.get(k, old_ts))
            for k, v in sorted(raw.objects.items())
            if k.startswith(prefix)
        ],
        prefix_list=[],
        is_truncated=False,
        next_continuation_token="",
    )
    raw.delete_object = lambda key: raw.objects.pop(key, None)

    storage = OssObjectStorage(PrefixedOssBucket(raw, ""))
    dead_pid = "a" * 64
    active_pid = "b" * 64
    retired_preview = "recording-previews/o/p/r/" + "c" * 64 + "/media.mp4"
    raw.objects["raw/retired-src.mcap"] = (b"raw-9bytes", {"etag": "eraw"})
    # Batch directory is NOT empty so eligibility relies strictly on source_document index 5.
    raw.objects[f"derived-mcap/o/p/r/{dead_pid}/videos/head.mp4"] = (b"drv", {"etag": "edrv"})

    def execute(sql, params=()):
        if "FROM ingest.mcap_processing_files" in sql:
            return SimpleNamespace(
                fetchall=lambda: [
                    (
                        dead_pid,
                        "rs-ret",
                        "rec-ret",
                        "READY",
                        True,
                        {"object_key": "raw/retired-src.mcap", "size": 10},
                        now,
                    ),
                    (
                        active_pid,
                        "rs-act",
                        "rec-act",
                        "READY",
                        True,
                        {"object_key": "raw/active-src.mcap", "size": 5},
                        now,
                    ),
                ]
            )
        if "FROM ingest.mcap_batch_retirements" in sql:
            return SimpleNamespace(
                fetchall=lambda: [
                    (
                        dead_pid,
                        [{"key": retired_preview}, {"key": retired_preview + ".json"}],
                        False,
                    )
                ]
            )
        return SimpleNamespace(fetchall=lambda: [], fetchone=lambda: None)

    @contextmanager
    def conns():
        yield SimpleNamespace(execute=execute)

    collector = CacheLifecycle(
        conns,
        storage,
        SimpleNamespace(all_policies=lambda **kw: [], append_audit=lambda *a: None),
        clock=lambda: now,
    )
    eligibility, _allow_unmapped = collector._load_recording_preview_eligibility(("o", "p", "r"))
    assert eligibility[retired_preview] is True



def test_persistent_export_store_defers_unwrap_until_request_context(tmp_path) -> None:
    raw_bucket = FakeOssBucket()
    raw_bucket.bucket_name = "org-bucket"
    raw_bucket._modified = {}

    def _head(key):
        if key not in raw_bucket.objects:
            raise CacheError(404, "NoSuchKey")
        return raw_bucket.head_object(key)

    raw_bucket.get_object_meta = _head
    raw_bucket.list_objects_v2 = lambda *, prefix="", **kw: SimpleNamespace(
        object_list=[
            SimpleNamespace(key=k, size=len(v[0]), last_modified=0.0)
            for k, v in sorted(raw_bucket.objects.items())
            if k.startswith(prefix)
        ],
        prefix_list=[],
        is_truncated=False,
        next_continuation_token="",
    )
    raw_bucket.objects["site/exports/ds-1/export.zip"] = (b"zip-bytes", {"etag": "ez"})

    cache = LocalCacheBucket(tmp_path / "cache", "secret")
    routing = CacheRoutingBucket(PrefixedOssBucket(raw_bucket, "site"), cache, remote_only=False)
    oss_store = OssObjectStorage(routing)
    boto_client = OssBotoCompatClient(routing)

    boot = Settings(
        environment="local",
        object_store_owner_organization_id="o",
        object_store_bucket="",
        object_store_provider="oss",
        object_store_endpoint="https://oss-cn-beijing.aliyuncs.com",
        object_store_prefix="",
    )
    org_settings = SimpleNamespace(
        object_store_provider="oss",
        object_store_bucket="org-bucket",
        object_store_prefix="site",
        object_store_cache_root=None,
    )
    stored = SimpleNamespace(
        revision=1,
        settings_updates=lambda: {
            "object_store_provider": org_settings.object_store_provider,
            "object_store_bucket": org_settings.object_store_bucket,
            "object_store_prefix": org_settings.object_store_prefix,
            "object_store_cache_root": None,
        },
    )
    repo_cfg = SimpleNamespace(
        current=lambda key: stored
        if key == organization_storage_key(boot.platform_environment_id, "o")
        else None
    )
    directory = OrganizationStorage(
        boot,
        repo_cfg,
        lambda _p: "o",
        lambda _cfg: (boto_client, boto_client, oss_store, None, None),
    )

    scoped_client = ScopedBotoClient(directory, 0)
    scoped_store = ScopedObjectStore(directory, 2)

    # No RequestContext bound here (simulating API startup before requests arrive).
    provider = S3StorageInventoryProvider(
        scoped_client,
        boot.object_store_bucket,
        client_transform=remote_inventory_client,
    )
    store_with_dynamic_uri = S3PersistentExportStore(
        provider,
        SimpleNamespace(),
        bucket=boot.object_store_bucket,
        scheme=boot.object_store_provider,
        prefix=boot.object_store_prefix,
        settings_resolver=lambda: scoped_client.current_settings(),
    )
    store_with_scoped_oss = S3PersistentExportStore(
        provider,
        scoped_store,
        bucket=boot.object_store_bucket,
        scheme=boot.object_store_provider,
        prefix=boot.object_store_prefix,
        settings_resolver=lambda: scoped_client.current_settings(),
    )

    tok = bind_request_context(
        RequestContext(organization_id="o", project_id="p", region_code="r")
    )
    try:
        items_fallback = store_with_dynamic_uri.list_prefix("exports/")
        items_scoped = store_with_scoped_oss.list_prefix("exports/")
    finally:
        reset_request_context(tok)

    assert len(items_fallback) == 1
    assert items_fallback[0].object_key == "exports/ds-1/export.zip"
    assert items_fallback[0].oss_uri == "oss://org-bucket/site/exports/ds-1/export.zip"
    assert len(items_scoped) == 1
    assert items_scoped[0].object_key == "exports/ds-1/export.zip"
    assert items_scoped[0].oss_uri.startswith("oss://org-bucket/site/")



def test_sweep_remote_lists_episode_previews_without_per_row_head_and_caps_at_400(
    tmp_path,
) -> None:
    now = datetime(2026, 11, 10, tzinfo=timezone.utc)
    old_ts = now.timestamp() - 40 * 86400
    old_dt = datetime.fromtimestamp(old_ts, tz=timezone.utc)

    raw_bucket = FakeOssBucket()
    raw_bucket.bucket_name = "org-bucket"
    head_calls: list[str] = []
    list_calls: list[str] = []

    orig_head = raw_bucket.head_object

    def _counting_head(key):
        head_calls.append(key)
        return orig_head(key)

    def _counting_meta(key):
        head_calls.append(key)
        return orig_head(key)

    def _paginated_list(*, prefix="", continuation_token="", max_keys=1000, **kw):
        list_calls.append(f"{prefix}:{continuation_token}")
        matching = [
            SimpleNamespace(key=k, size=len(v[0]), last_modified=old_ts)
            for k, v in sorted(raw_bucket.objects.items())
            if k.startswith(prefix)
        ]
        page_size = min(int(max_keys or 1000), 250)
        start = int(continuation_token or "0")
        chunk = matching[start : start + page_size]
        next_idx = start + len(chunk)
        truncated = next_idx < len(matching)
        return SimpleNamespace(
            object_list=chunk,
            prefix_list=[],
            is_truncated=truncated,
            next_continuation_token=str(next_idx) if truncated else "",
        )

    raw_bucket.head_object = _counting_head
    raw_bucket.get_object_meta = _counting_meta
    raw_bucket.delete_object = lambda key: raw_bucket.objects.pop(key, None)
    raw_bucket.list_objects_v2 = _paginated_list

    rows = []
    for i in range(500):
        logical_key = f"episode-previews/ds-1/dv-{i:04d}/preview.mp4"
        raw_bucket.objects["site/" + logical_key] = (b"mp4bytes", {"etag": f"e{i}"})
        rows.append((logical_key, old_dt))

    cache = LocalCacheBucket(tmp_path / "cache", "secret", clock=lambda: now.timestamp())
    storage = OssObjectStorage(
        CacheRoutingBucket(PrefixedOssBucket(raw_bucket, "site"), cache, remote_only=True)
    )
    policy = SimpleNamespace(
        action=ACTIONS["episode-previews"],
        state=LifecyclePolicyState.ENABLED,
        minimum_age_days=7,
        priority=100,
        policy_id="p-ep",
        version=1,
    )
    events = []
    repo = SimpleNamespace(all_policies=lambda **kw: [policy], append_audit=events.append)

    @contextmanager
    def conns():
        def execute(sql, params=()):
            if "FROM episode_store.media_previews" in sql:
                return SimpleNamespace(fetchall=lambda: rows, fetchone=lambda: None)
            return SimpleNamespace(fetchall=lambda: [], fetchone=lambda: None)

        yield SimpleNamespace(execute=execute)

    collector = CacheLifecycle(conns, storage, repo, clock=lambda: now)
    collector.rebuildable = lambda sc, kind, key: kind == "episode-previews"

    collector._sweep_remote(("o", "p", "r"))
    assert len(head_calls) == 0
    assert len(list_calls) >= 2
    assert len(events) == 400
    assert len(raw_bucket.objects) == 100

    collector._sweep_remote(("o", "p", "r"))
    assert len(head_calls) == 0
    assert len(events) == 500
    assert len(raw_bucket.objects) == 0


def test_available_memoizes_per_data_version_and_suppresses_nosuchkey_error_log(
    tmp_path, caplog, monkeypatch
) -> None:
    import logging

    from hc_data_platform.episode_store.errors import PackageConflict
    from hc_data_platform.episode_store.models import DataVersionRef, EpisodeIdentity

    now = datetime(2026, 11, 10, tzinfo=timezone.utc)
    storage_head_calls: list[str] = []

    class TrackingBucket(FakeOssBucket):
        def list_objects_v2(self, *, prefix="", continuation_token="", max_keys=1000, **kw):
            items = [
                SimpleNamespace(key=k, size=len(v[0]), last_modified=now.timestamp())
                for k, v in sorted(self.objects.items())
                if k.startswith(prefix)
            ]
            return SimpleNamespace(
                object_list=items,
                prefix_list=[],
                is_truncated=False,
                next_continuation_token="",
            )

    bucket = TrackingBucket()
    bucket.objects["site/episodes/ep-1/dv-ok/a.bin"] = (b"0123456789", {"etag": "ea"})
    bucket.objects["site/episodes/ep-1/dv-ok/b.bin"] = (b"01234567890123456789", {"etag": "eb"})
    storage = OssObjectStorage(PrefixedOssBucket(bucket, "site"))

    orig_head = storage.head

    def _tracking_head(key):
        storage_head_calls.append(key)
        return orig_head(key)

    monkeypatch.setattr(storage, "head", _tracking_head)
    monkeypatch.setattr(
        "hc_data_platform.episode_store.native_reference.ready",
        lambda package, st: True,
    )

    ident = EpisodeIdentity(
        organization_id="o",
        project_id="p",
        region_code="r",
        dataset_id="ds-1",
        episode_id="ep-1",
        rollout_id="roll-1",
    )
    data_ok = DataVersionRef(
        identity=ident,
        data_version_id="dv-ok",
        version=1,
        content_hash="a" * 64,
        schema_snapshot_id="snap-1",
        package_prefix="episodes/ep-1/dv-ok",
        frame_count=10,
    )
    fake_pkg = SimpleNamespace(
        receipt=SimpleNamespace(data=data_ok),
        entries={
            "a": SimpleNamespace(path="a.bin", size=10),
            "b": SimpleNamespace(path="b.bin", size=20),
        },
    )
    open_calls: list[str] = []

    def _open(identity, dv_id):
        open_calls.append(dv_id)
        if dv_id == "dv-ok":
            return fake_pkg
        if dv_id == "dv-file":
            raise FileNotFoundError(dv_id)
        if dv_id == "dv-key":
            raise KeyError(dv_id)
        if dv_id == "dv-conflict":
            raise PackageConflict("committed package manifest missing or too large")
        raise CacheError(404, "NoSuchKey")

    packages = SimpleNamespace(files=SimpleNamespace(open=_open))
    collector = CacheLifecycle(None, storage, SimpleNamespace(), clock=lambda: now)

    collector._cycle_episode_available = {}
    for _ in range(10):
        assert collector.available(packages, data_ok) is True
    assert open_calls == ["dv-ok"]
    assert storage_head_calls == []

    caplog.set_level(logging.ERROR)
    for missing_dv in ("dv-file", "dv-key", "dv-conflict", "dv-oss"):
        missing_ref = DataVersionRef(
            identity=ident,
            data_version_id=missing_dv,
            version=1,
            content_hash="b" * 64,
            schema_snapshot_id="snap-1",
            package_prefix=f"episodes/ep-1/{missing_dv}",
            frame_count=10,
        )
        assert collector.available(packages, missing_ref) is False
        assert collector.available(packages, missing_ref) is False
    assert open_calls.count("dv-oss") == 1
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []


def test_lazy_recording_preview_eligibility_only_heads_queried_upload(tmp_path) -> None:
    now = datetime(2026, 11, 10, tzinfo=timezone.utc)
    head_keys: list[str] = []
    scope = RecordingScope(organization_id="o", project_id="p", region_code="r")

    uploads_rows = []
    asset_rows = []
    sizes_by_key: dict[str, int] = {}
    first_preview_key = ""

    cam = CameraRecordingConfigV1(
        camera_id="head",
        topic="/cam/head",
        fps=30,
        width=64,
        height=48,
        codec="h264",
        clock_domain="ros2",
        time_base_denominator=30,
    )

    for i in range(50):
        uid = uuid5(NAMESPACE_URL, f"lazy-upload:{i}")
        cmd = CreateRecordingUploadCommand(
            recording_id=f"rec-{i}",
            rollout_id=f"roll-{i}",
            data_package_id="pkg",
            collection_task_id=f"task-{i}",
            collection_job_id="job-1",
            robot_id="rob",
            device_id="rob",
            capture_started_at=now,
            capture_ended_at=now + timedelta(seconds=1),
            recording_config=RecordingConfigurationV1(
                collection_mode="RGB",
                time_source="RGB_LOG_TIME",
                recorder_version="native-mcap-recording/3",
                primary_clock_domain="ros2",
                cameras=(cam,),
            ),
            assets=(
                {
                    "path": "videos/head.mp4",
                    "role": "RAW_VIDEO",
                    "camera_id": "head",
                    "media_type": "video/mp4",
                    "size": 1024 + i,
                    "sha256": "a" * 64,
                },
                {
                    "path": "sensors/robot.mcap",
                    "role": "SENSOR_DATA",
                    "media_type": "application/mcap",
                    "size": 512,
                    "sha256": "8" * 64,
                },
                {
                    "path": "recording-config.json",
                    "role": "RECORDING_CONFIG",
                    "media_type": "application/json",
                    "size": 64,
                    "sha256": "c" * 64,
                },
            ),
        )
        upload = RecordingUpload(
            scope=scope,
            upload_id=uid,
            command=cmd,
            manifest_sha256="b" * 64,
            status="COMMITTED",
            created_by="t",
            created_at=now,
            updated_at=now,
        )
        obj_key = f"raw/o/p/r/{uid}/videos/head.mp4"
        mcap_key = f"raw/o/p/r/{uid}/sensors/robot.mcap"
        cfg_key = f"raw/o/p/r/{uid}/recording-config.json"
        asset = RecordingAsset(
            scope=scope,
            upload_id=uid,
            asset_id=uuid5(uid, "videos/head.mp4"),
            manifest=cmd.assets[0],
            object_key=obj_key,
            multipart_upload_id="platform-derived",
            status="COMMITTED",
            committed_at=now,
        )
        mcap_asset = RecordingAsset(
            scope=scope,
            upload_id=uid,
            asset_id=uuid5(uid, "sensors/robot.mcap"),
            manifest=cmd.assets[1],
            object_key=mcap_key,
            multipart_upload_id="platform-derived",
            status="COMMITTED",
            committed_at=now,
        )
        cfg_asset = RecordingAsset(
            scope=scope,
            upload_id=uid,
            asset_id=uuid5(uid, "recording-config.json"),
            manifest=cmd.assets[2],
            object_key=cfg_key,
            multipart_upload_id="platform-derived",
            status="COMMITTED",
            committed_at=now,
        )
        uploads_rows.append((str(uid), upload.model_dump(mode="json")))
        asset_rows.append((str(uid), asset.model_dump(mode="json")))
        asset_rows.append((str(uid), mcap_asset.model_dump(mode="json")))
        asset_rows.append((str(uid), cfg_asset.model_dump(mode="json")))
        sizes_by_key[obj_key] = 1024 + i
        sizes_by_key[mcap_key] = 512
        sizes_by_key[cfg_key] = 64
        if i == 0:
            first_preview_key = preview_key(
                upload, asset, [asset, mcap_asset, cfg_asset], selected=True
            )

    storage = SimpleNamespace(
        head=lambda k: (
            head_keys.append(k)
            or (SimpleNamespace(size=sizes_by_key[k]) if k in sizes_by_key else None)
        )
    )

    def execute(sql, params=()):
        if "FROM ingest.recording_uploads" in sql:
            return SimpleNamespace(fetchall=lambda: uploads_rows, fetchone=lambda: None)
        if "FROM ingest.recording_upload_assets" in sql:
            return SimpleNamespace(fetchall=lambda: asset_rows, fetchone=lambda: None)
        return SimpleNamespace(fetchall=lambda: [], fetchone=lambda: None)

    @contextmanager
    def conns():
        yield SimpleNamespace(execute=execute)

    collector = CacheLifecycle(
        conns,
        storage,
        SimpleNamespace(all_policies=lambda **kw: [], append_audit=lambda *a: None),
        clock=lambda: now,
    )
    assert collector.recording_rebuildable(("o", "p", "r"), first_preview_key + ".json") is True
    assert len(head_keys) == 3
    assert all(f"/{uuid5(NAMESPACE_URL, 'lazy-upload:0')}/" in k for k in head_keys)
