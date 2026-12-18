from collections import defaultdict
from types import SimpleNamespace

import pytest

from hc_data_platform.core.context import (
    RequestContext,
    bind_request_context,
    reset_request_context,
)
from hc_data_platform.core.errors import ProblemException
from hc_data_platform.storage import task_usage
from hc_data_platform.storage.inventory import InventoryCatalogEntry, ProviderInventoryObject
from hc_data_platform.storage.models import BusinessCapacityCategory, ObjectRole
from hc_data_platform.storage.repository import InMemoryStorageRepository
from hc_data_platform.storage.service import StorageGovernanceService
from hc_data_platform.storage.usage.task_inventory import FileOwner

from .test_inventory_producer import OBSERVED_AT, reader


@pytest.fixture(autouse=True)
def request_scope():
    token = bind_request_context(
        RequestContext(
            organization_id="organization-a",
            project_id="project-inventory",
            region_code="global",
        )
    )
    try:
        yield
    finally:
        reset_request_context(token)


@pytest.fixture
def usage(monkeypatch, tmp_path):
    labels = SimpleNamespace(
        tasks={
            "a": {"name": "抓取水瓶", "task_code": "00000001"},
            "b": {"name": "搬运箱子", "task_code": "00000002"},
        },
        owners={
            "raw": FileOwner(("a",), "RAW", "原始录制", "X1", "原始文件"),
            "reused-preview": FileOwner(("a",), "PROCESSING", "原始录制", "X1"),
            "episode": FileOwner(("a",), "EPISODE", "成片 001", "X1", "已标注"),
            "annotation": FileOwner(("a",), "ANNOTATION", "成片 001", "X1"),
            "export": FileOwner(("a", "b"), "EXPORT", "联合导出", "X1"),
        },
        extra_entries=[],
        raw_counts={"a": 1},
        episodes={"a": {"episode"}},
        completed={"a": {"episode"}},
        database_bytes=12345,
    )
    monkeypatch.setattr(task_usage, "load_task_inventory", lambda *_: labels)

    def entry(identity, key, priority):
        return InventoryCatalogEntry(
            identity,
            key,
            BusinessCapacityCategory.RAW,
            ObjectRole.RAW,
            OBSERVED_AT,
            priority=priority,
        )

    entries = [
        entry("raw", "raw/bottle.mcap", 65),
        entry("reused-preview", "raw/bottle.mcap", 60),
        entry("episode", "episodes/video.mp4", 75),
        entry("annotation", "annotation/labels.json", 80),
        entry("export", "exports/two-tasks.zip", 80),
    ]
    calls = defaultdict(int)
    objects = {
        key: ProviderInventoryObject(key, size, OBSERVED_AT)
        for key, size in (
            ("raw/bottle.mcap", 100),
            ("episodes/video.mp4", 50),
            ("annotation/labels.json", 2),
            ("exports/two-tasks.zip", 80),
        )
    }

    def head(key):
        calls[key] += 1
        return objects.get(key)

    target = task_usage.TaskStorageUsageReader(
        None,
        SimpleNamespace(entries=lambda **_: entries),
        SimpleNamespace(head=head),
        disk_path=str(tmp_path),
    )
    return target, entries, calls


def test_actual_file_categories_shared_export_and_annotation_progress(usage):
    target, _, _ = usage
    result = target.overview("project-inventory")
    assert result.total_bytes == "232"
    assert sum(int(t.total_bytes) for t in result.tasks) == 232
    assert {c.category: c.bytes for c in result.categories} == {
        "RAW": "100",
        "EPISODE": "50",
        "PROCESSING": "0",
        "ANNOTATION": "2",
        "EXPORT": "80",
        "OTHER": "0",
    }
    task = next(t for t in result.tasks if t.group_id == "task:a")
    assert task.total_bytes == "152"
    assert task.shared_bytes == "80"
    assert task.episode_count == task.annotation_complete_count == 1
    assert result.disk is not None
    assert int(result.disk.total_bytes) == sum(
        map(
            int,
            (
                result.disk.used_bytes,
                result.disk.available_bytes,
                result.disk.reserved_bytes,
            ),
        )
    )
    assert result.database_bytes == "12345"
    files = target.files("project-inventory", group_id="task:a", category="ANNOTATION")
    assert files.total_bytes == "2"
    assert [f.name for f in files.items] == ["labels.json"]
    shared = target.files("project-inventory", group_id="task:b", search="two-tasks")
    assert shared.items[0].shared
    assert shared.items[0].related_task_names == ("抓取水瓶", "搬运箱子")


def test_missing_files_are_flagged_and_cache_is_scoped_and_refreshable(usage):
    target, entries, calls = usage
    first = target.overview("project-inventory")
    before = sum(calls.values())
    assert target.overview("project-inventory") == first
    assert sum(calls.values()) == before
    token = bind_request_context(
        RequestContext(
            organization_id="another-org",
            project_id="project-inventory",
            region_code="global",
        )
    )
    try:
        target.overview("project-inventory")
    finally:
        reset_request_context(token)
    assert sum(calls.values()) > before
    entries.append(
        InventoryCatalogEntry(
            "missing",
            "raw/missing.mcap",
            BusinessCapacityCategory.RAW,
            ObjectRole.RAW,
            OBSERVED_AT,
            expected_bytes=999999,
        )
    )
    result = target.overview("project-inventory", refresh=True)
    assert result.total_bytes == "232"
    assert len(result.warnings) == 1
    with pytest.raises(ProblemException):
        target.files("project-inventory", group_id="task:outside-scope")


def test_task_usage_requires_storage_capability_and_exact_project(usage):
    target, _, calls = usage
    service = StorageGovernanceService(InMemoryStorageRepository(), task_usage_reader=target)
    with pytest.raises(ProblemException):
        service.task_storage_overview(project_id="project-inventory", actor=reader("other"))
    assert not calls


def test_disk_usage_counts_each_device_once(monkeypatch):
    from types import SimpleNamespace

    from hc_data_platform.storage import task_usage

    devices = {"/": 1, "/workspace": 2, "/cache": 1, "/alignment": 2}
    monkeypatch.setattr(
        task_usage, "os", SimpleNamespace(stat=lambda path: SimpleNamespace(st_dev=devices[path]))
    )
    measured = []

    def usage(path):
        measured.append(path)
        return SimpleNamespace(total=100, used=25, free=70)

    monkeypatch.setattr(task_usage.shutil, "disk_usage", usage)
    primary, disks = task_usage.local_disk_usage(
        "/workspace", {"oss_cache": "/cache", "alignment": "/alignment"}
    )
    assert measured == ["/workspace", "/"]
    assert list(disks) == ["平台工作盘", "系统盘（/）"]
    assert disks["平台工作盘"] == primary
    assert disks["系统盘（/）"].reserved_bytes == "5"


def test_parts_retired_episodes_and_unassigned_bucket_objects_are_accounted(monkeypatch, tmp_path):
    from hc_data_platform.episode_store.models import digest
    from hc_data_platform.storage.usage.task_inventory import TaskInventoryLabels

    rows = {
        "tasks": [
            {
                "collection_task_id": "t1",
                "dataset_id": "ds1",
                "task_code": "00000001",
                "name": "采集任务",
            }
        ],
        "raw": [],
        "recordings": [],
        "uploads": [],
        "assets": [],
        "processing": [],
        "versions": [],
        "retired_versions": [
            {
                "data_version_id": "dv_retired_1",
                "version": 1,
                "package_prefix": "episodes/org/project-inventory/global/dv_retired_1/",
                "input_document": {
                    "task_id": "t1",
                    "robot_id": "r1",
                    "identity": {
                        "organization_id": "organization-a",
                        "project_id": "project-inventory",
                        "region_code": "global",
                        "dataset_id": "ds1",
                        "episode_id": "ep1",
                    },
                },
            }
        ],
        "bindings": [],
        "previews": [],
        "collections": [],
        "annotations": [],
        "annotation_files": [],
        "exports": [],
        "annotation_exports": [],
        "robots": [{"robot_id": "r1", "display_name": "R1"}],
    }
    labels = TaskInventoryLabels(rows)
    labels.database_bytes = 100
    monkeypatch.setattr(task_usage, "load_task_inventory", lambda *_: labels)

    scope_digest = digest(("organization-a", "project-inventory", "global"))
    parts_key = f"episode-deliveries/{scope_digest}/parts/part-1.zip"
    retired_pkg_key = "episodes/org/project-inventory/global/dv_retired_1/data.parquet"
    orphan_key = "exports/acceptance/orphan.zip"
    overflow_alias_key = "runtime-cache-overflow/abc123"

    prefix_objects = {
        parts_key: ProviderInventoryObject(parts_key, 300, OBSERVED_AT),
        retired_pkg_key: ProviderInventoryObject(retired_pkg_key, 400, OBSERVED_AT),
    }
    bucket_objects = (
        prefix_objects[parts_key],
        prefix_objects[retired_pkg_key],
        ProviderInventoryObject(orphan_key, 500, OBSERVED_AT),
        ProviderInventoryObject(overflow_alias_key, 999, OBSERVED_AT),
    )
    provider = SimpleNamespace(
        head=lambda key: prefix_objects.get(key),
        list_prefix=lambda prefix: tuple(
            obj for key, obj in prefix_objects.items() if key.startswith(prefix)
        ),
    )
    reader_obj = task_usage.TaskStorageUsageReader(
        None,
        SimpleNamespace(entries=lambda **_: ()),
        provider,
        bucket_usage_provider=lambda: bucket_objects,
        report_root=tmp_path / "reports",
        report_namespace="test",
    )
    overview = reader_obj.overview("project-inventory")
    assert overview.total_bytes == "1200"
    task_row = next(t for t in overview.tasks if t.group_id == "task:t1")
    assert task_row.total_bytes == "400"
    assert task_row.episode_count == 0
    assert task_row.annotation_complete_count == 0

    task_files = reader_obj.files("project-inventory", group_id="task:t1")
    assert [f.status for f in task_files.items] == ["已丢弃待回收"]

    unassigned_files = reader_obj.files("project-inventory", group_id="unassigned")
    statuses = {f.relative_path: (f.category, f.status, f.bytes) for f in unassigned_files.items}
    assert statuses["part-1.zip"] == ("EXPORT", "导出分片缓存", "300")
    assert statuses[orphan_key] == ("OTHER", "未归属", "500")
    assert overflow_alias_key not in str(unassigned_files.items)

    report_file = reader_obj.reports.path("project-inventory")
    assert report_file.is_file()
    reader_obj.invalidate("project-inventory")
    assert not report_file.exists()


def test_task_inventory_and_usage_include_oss_raw_imports_with_locations(monkeypatch, tmp_path):
    from datetime import datetime, timezone

    from hc_data_platform.storage.usage.task_inventory import TaskInventoryLabels

    committed_at = datetime(2026, 11, 18, 8, 30, tzinfo=timezone.utc)
    rows = {
        "tasks": [
            {
                "collection_task_id": "task-1",
                "dataset_id": "ds-1",
                "task_code": "00000030",
                "name": "料框物品抓取",
            },
            {
                "collection_task_id": "task-2",
                "dataset_id": "ds-2",
                "task_code": "00000031",
                "name": "新姿态抓取",
            },
        ],
        "robots": [{"robot_id": "robot-1", "display_name": "X1L-01"}],
        "raw": [
            {
                "raw_source_id": "raw-oss-mcap",
                "collection_task_id": "task-1",
                "dataset_id": "ds-1",
                "source_format": "MCAP",
                "committed_at": committed_at,
                "robot_id": "robot-1",
                "storage_prefix": "oss://hc-x1-dataset/batch.zip",
                "file_count": 2,
                "total_bytes": 1500,
            },
            {
                "raw_source_id": "raw-oss-shared",
                "collection_task_id": "task-2",
                "dataset_id": "ds-2",
                "source_format": "MCAP",
                "committed_at": committed_at,
                "robot_id": "robot-1",
                "storage_prefix": "oss://hc-x1-dataset/batch.zip",
                "file_count": 1,
                "total_bytes": 1000,
            },
            {
                "raw_source_id": "raw-oss-lerobot",
                "collection_task_id": "task-2",
                "dataset_id": "ds-2",
                "source_format": "LEROBOT_V3",
                "committed_at": committed_at,
                "robot_id": "robot-1",
                "storage_prefix": "oss://hc-x1-dataset/lerobot/run-01",
                "file_count": 3,
                "total_bytes": 2000,
            },
            {
                "raw_source_id": "raw-oss-in-managed",
                "collection_task_id": "task-1",
                "dataset_id": "ds-1",
                "source_format": "LEROBOT_V3",
                "committed_at": committed_at,
                "robot_id": "robot-1",
                "storage_prefix": "oss://managed-bucket/hc/raw/01/task-1/demo.mcap",
                "file_count": 1,
                "total_bytes": 999,
            },
        ],
        "oss_mcap_files": [
            {
                "raw_source_id": "raw-oss-mcap",
                "source_path": "mcap/ep_01.mcap",
                "object_key": "oss://hc-x1-dataset/batch.zip#zip=mcap%2Fep_01.mcap&etag=ABC",
                "size_bytes": 1000,
                "takeover_key": "oss://hc-x1-dataset/batch.zip#zip=mcap%2Fep_01.takeovers.json&etag=ABC",
                "takeover_size": 500,
            },
            {
                "raw_source_id": "raw-oss-shared",
                "source_path": "mcap/ep_01.mcap",
                "object_key": "oss://hc-x1-dataset/batch.zip#zip=mcap%2Fep_01.mcap&etag=ABC",
                "size_bytes": 1000,
                "takeover_key": None,
                "takeover_size": None,
            },
        ],
        "recordings": [],
        "uploads": [],
        "assets": [],
        "processing": [],
        "versions": [],
        "bindings": [],
        "previews": [],
        "collections": [],
        "annotations": [],
        "annotation_files": [],
        "exports": [],
        "annotation_exports": [],
    }
    labels = TaskInventoryLabels(rows)
    labels.database_bytes = 0
    assert len(labels.oss_raw_files) == 5

    monkeypatch.setattr(task_usage, "load_task_inventory", lambda *_: labels)
    managed_entry = InventoryCatalogEntry(
        "raw-managed",
        "raw/01/task-1/demo.mcap",
        BusinessCapacityCategory.RAW,
        ObjectRole.RAW,
        committed_at,
        priority=65,
    )
    labels.owners["raw-managed"] = FileOwner(("task-1",), "RAW", "上传文件", "X1L-01", "原始文件")
    objects = {
        "raw/01/task-1/demo.mcap": ProviderInventoryObject(
            "raw/01/task-1/demo.mcap", 999, committed_at
        ),
    }
    target = task_usage.TaskStorageUsageReader(
        None,
        SimpleNamespace(entries=lambda **_: (managed_entry,)),
        SimpleNamespace(head=lambda k: objects.get(k), list_prefix=lambda _p: ()),
        object_scope="oss://managed-bucket/hc/",
        disk_path=str(tmp_path),
    )
    overview = target.overview("project-inventory")
    raw_cat = next(c for c in overview.categories if c.category == "RAW")
    # 999 (managed) + 1000 (shared zip member ep_01.mcap counted once) + 500 (takeover) + 2000 (lerobot) = 4499
    assert raw_cat.bytes == "4499"
    assert raw_cat.file_count == 4
    assert overview.total_bytes == "4499"

    task1_row = next(t for t in overview.tasks if t.group_id == "task:task-1")
    assert task1_row.total_bytes == "1499"
    assert task1_row.shared_bytes == "1000"

    task1_files = target.files("project-inventory", group_id="task:task-1")
    assert {f.relative_path for f in task1_files.items} == {
        "demo.mcap",
        "oss://hc-x1-dataset/batch.zip#zip=mcap/ep_01.takeovers.json",
        "oss://hc-x1-dataset/batch.zip#zip=mcap/ep_01.mcap",
    }
    takeover_file = next(f for f in task1_files.items if f.name == "ep_01.takeovers.json")
    assert takeover_file.status == "OSS 导入"

    shared_files = target.files("project-inventory", group_id="shared")
    assert [f.relative_path for f in shared_files.items] == [
        "oss://hc-x1-dataset/batch.zip#zip=mcap/ep_01.mcap"
    ]
    assert shared_files.items[0].status == "OSS 导入"
    assert shared_files.items[0].related_task_names == ("料框物品抓取", "新姿态抓取")
