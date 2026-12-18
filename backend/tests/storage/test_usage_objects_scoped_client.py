import sys
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from hc_data_platform.core.config import Settings
from hc_data_platform.core.context import (
    RequestContext,
    bind_request_context,
    reset_request_context,
)
from hc_data_platform.core.errors import ProblemException
from hc_data_platform.platform_ops.object_store_config import organization_storage_key
from hc_data_platform.storage import task_usage, usage_objects
from hc_data_platform.storage.inventory import (
    PostgresStorageInventoryCatalog,
    S3StorageInventoryProvider,
)
from hc_data_platform.storage.organization_storage import OrganizationStorage, ScopedBotoClient
from hc_data_platform.storage.usage.task_inventory import TaskInventoryLabels


def _item(key: str, *, size: int = 1):
    return SimpleNamespace(key=key, size=size, last_modified=1700000000, is_prefix=lambda: False)


class _FakeConfigRepo:
    def __init__(self, records: dict[str, object]) -> None:
        self._records = records

    def current(self, key: str):
        return self._records.get(key)


def _stored_oss(*, bucket: str, prefix: str, revision: int = 1):
    return SimpleNamespace(
        revision=revision,
        settings_updates=lambda: {
            "object_store_provider": "oss",
            "object_store_bucket": bucket,
            "object_store_prefix": prefix,
            "object_store_cache_root": None,
        },
    )


def test_scoped_client_unwrap_and_oss_usage_objects_isolation(monkeypatch) -> None:
    boot = Settings(
        environment="local",
        object_store_provider="oss",
        object_store_endpoint="https://oss-cn-beijing.aliyuncs.com",
        object_store_bucket="",
        object_store_prefix="",
        object_store_owner_organization_id="01",
    )
    assert boot.object_store_bucket == "hc-unconfigured"

    repo = _FakeConfigRepo(
        {
            organization_storage_key(boot.platform_environment_id, "01"): _stored_oss(
                bucket="oss-hc-agi-beijing-sim", prefix="hc_datdaplaform", revision=3
            ),
            organization_storage_key(boot.platform_environment_id, "02"): _stored_oss(
                bucket="oss-org-02", prefix="ignored", revision=1
            ),
        }
    )

    def _build(cfg: Settings):
        prefix = f"{cfg.object_store_prefix}/" if cfg.object_store_prefix else ""
        remote = SimpleNamespace(
            bucket_name=cfg.object_store_bucket,
            key_prefix=prefix,
            key_layout=None,
            _delegate=SimpleNamespace(bucket_name=cfg.object_store_bucket),
        )
        raw_client = SimpleNamespace(_bucket=remote, calls=[])
        return (raw_client,)

    directory = OrganizationStorage(boot, repo, lambda _p: None, _build)
    scoped = ScopedBotoClient(directory, 0)

    def fake_listing(bucket, prefix, delimiter="", **_kwargs):
        assert bucket.bucket_name in {"oss-hc-agi-beijing-sim", "oss-org-02"}
        if bucket.bucket_name == "oss-hc-agi-beijing-sim":
            return iter([_item(f"{prefix}raw/clip.mcap", size=42)])
        return iter([_item(f"{prefix}exports/out.zip", size=99)])

    monkeypatch.setitem(sys.modules, "oss2", SimpleNamespace(ObjectIteratorV2=fake_listing))

    # Missing organization context fails closed.
    with pytest.raises(ProblemException) as missing_org:
        scoped.unwrap_client()
    assert missing_org.value.problem.code == "STORAGE_ORGANIZATION_REQUIRED"

    # Org 01 resolves page-configured OSS bucket & prefix without AttributeError: _bucket.
    t1 = bind_request_context(
        RequestContext(organization_id="01", project_id="p1", region_code="cn")
    )
    try:
        assert scoped.current_settings().object_store_bucket == "oss-hc-agi-beijing-sim"
        assert scoped.current_settings().object_store_prefix == "hc_datdaplaform"
        index, cloud = usage_objects.oss_usage_objects(scoped)
        assert index.head("raw/clip.mcap").physical_bytes == 42
        assert [obj.object_key for obj in cloud] == ["raw/clip.mcap"]
    finally:
        reset_request_context(t1)

    # Org 02 stays isolated to its own bucket and stripped non-owner prefix.
    t2 = bind_request_context(
        RequestContext(organization_id="02", project_id="p2", region_code="cn")
    )
    try:
        assert scoped.current_settings().object_store_bucket == "oss-org-02"
        assert scoped.current_settings().object_store_prefix == ""
        index2, _ = usage_objects.oss_usage_objects(scoped)
        assert index2.head("raw/clip.mcap") is None
        assert index2.head("exports/out.zip").physical_bytes == 99
    finally:
        reset_request_context(t2)


def test_task_usage_reader_uses_resolved_org_bucket_for_scan_and_reports(
    tmp_path, monkeypatch
) -> None:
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
            organization_storage_key(boot.platform_environment_id, "01"): _stored_oss(
                bucket="oss-hc-agi-beijing-sim", prefix="hc_datdaplaform", revision=2
            ),
        }
    )
    seen_heads: list[tuple[str, str]] = []

    class _RawOssClient:
        def __init__(self, bucket_name: str, key_prefix: str) -> None:
            self._bucket = SimpleNamespace(
                bucket_name=bucket_name,
                key_prefix=f"{key_prefix}/" if key_prefix else "",
                key_layout=None,
                _delegate=SimpleNamespace(bucket_name=bucket_name),
            )

        def head_object(self, *, Bucket: str, Key: str):
            seen_heads.append((Bucket, Key))
            return {
                "ContentLength": 7,
                "LastModified": datetime(2026, 12, 1, tzinfo=timezone.utc),
            }

    def _build(cfg: Settings):
        return (_RawOssClient(cfg.object_store_bucket, cfg.object_store_prefix),)

    directory = OrganizationStorage(boot, repo, lambda _p: None, _build)
    scoped = ScopedBotoClient(directory, 0)

    def fake_listing(_bucket, prefix, **_kwargs):
        assert prefix == "hc_datdaplaform/"
        return iter([_item("hc_datdaplaform/untracked/extra.bin", size=15)])

    monkeypatch.setitem(sys.modules, "oss2", SimpleNamespace(ObjectIteratorV2=fake_listing))



    class _FakeCursor:
        description = [("count",)]

        def execute(self, *_args, **_kwargs) -> None:
            return None

        def fetchall(self):
            return []

        def close(self) -> None:
            return None

    def _connect():
        return SimpleNamespace(cursor=lambda: _FakeCursor(), close=lambda: None)

    captured_catalog_buckets: list[tuple[str, str]] = []
    orig_entries = PostgresStorageInventoryCatalog.entries

    def _spy_entries(self, *, project_id: str):
        captured_catalog_buckets.append((self._bucket, self._scheme))
        return orig_entries(self, project_id=project_id)

    empty_tuple = lambda *_a: ()  # noqa: E731
    empty_static = staticmethod(empty_tuple)
    monkeypatch.setattr(PostgresStorageInventoryCatalog, "entries", _spy_entries)
    monkeypatch.setattr(PostgresStorageInventoryCatalog, "_managed_entries", empty_static)
    monkeypatch.setattr(PostgresStorageInventoryCatalog, "_ingest_entries", empty_static)
    monkeypatch.setattr(PostgresStorageInventoryCatalog, "_package_entries", empty_static)
    monkeypatch.setattr(PostgresStorageInventoryCatalog, "_collection_entries", empty_static)
    monkeypatch.setattr(PostgresStorageInventoryCatalog, "_publication_entries", empty_tuple)
    monkeypatch.setattr(PostgresStorageInventoryCatalog, "_published_export_entries", empty_tuple)
    monkeypatch.setattr(PostgresStorageInventoryCatalog, "_aligned_media_entries", empty_static)
    monkeypatch.setattr(PostgresStorageInventoryCatalog, "_lance_entries", empty_tuple)

    tok = bind_request_context(
        RequestContext(organization_id="01", project_id="p1", region_code="cn")
    )
    try:
        labels = TaskInventoryLabels(
            {
                "tasks": [
                    {"collection_task_id": "t1", "dataset_id": "ds1", "task_code": "1", "name": "T"}
                ],
                "raw": [],
                "recordings": [],
                "uploads": [],
                "assets": [],
                "processing": [],
                "versions": [],
                "retired_versions": [],
                "bindings": [],
                "previews": [],
                "collections": [],
                "annotations": [],
                "annotation_files": [],
                "exports": [],
                "annotation_exports": [],
                "robots": [],
            }
        )
        labels.database_bytes = 50
        monkeypatch.setattr(task_usage, "load_task_inventory", lambda *_: labels)
        provider = S3StorageInventoryProvider(scoped, boot.object_store_bucket)
        assert provider.head("k").physical_bytes == 7
        assert seen_heads == [("oss-hc-agi-beijing-sim", "k")]

        reader = task_usage.TaskStorageUsageReader(
            _connect,
            PostgresStorageInventoryCatalog(
                _connect,
                object_store_bucket=boot.object_store_bucket,
                object_store_scheme=boot.object_store_provider,
                artifact_prefix=boot.artifact_prefix,
            ),
            provider,
            report_root=tmp_path / "reports",
            report_namespace="test-ns",
            object_store_provider=boot.object_store_provider,
            object_scope=f"oss://{boot.object_store_bucket}//",
            inventory_snapshot=lambda: usage_objects.oss_usage_objects(scoped),
            client=scoped,
            full_bucket_scan=True,
        )
        overview = reader.overview("p1", refresh=True)
        assert captured_catalog_buckets == [("oss-hc-agi-beijing-sim", "oss")]
        assert overview.object_store_bytes == "15"
        assert overview.object_store_file_count == 1
        oss_loc = next(loc for loc in overview.storage_locations if loc.location == "OSS")
        assert oss_loc.scope == "oss://oss-hc-agi-beijing-sim/hc_datdaplaform/"
    finally:
        reset_request_context(tok)
