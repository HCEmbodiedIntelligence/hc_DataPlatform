"""Read-only provider accounting with task ownership and a short scoped cache."""

from __future__ import annotations

import hashlib
import os
import shutil
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from contextvars import copy_context
from datetime import datetime, timezone
from pathlib import PurePosixPath
from threading import Lock

from hc_data_platform.core.context import current_request_context
from hc_data_platform.core.errors import problem

from .inventory import (
    InventoryCatalogEntry,
    PostgresStorageInventoryCatalog,
    ProviderInventoryObject,
    StorageInventoryProvider,
)
from .location_usage import storage_locations
from .models import BusinessCapacityCategory, ObjectRole
from .usage.models import (
    USAGE_CATEGORIES,
    ProjectTaskStorage,
    StorageDiskUsage,
    TaskStorageCategory,
    TaskStorageFile,
    TaskStorageFilePage,
    TaskStorageSummary,
    UsageCategory,
)
from .usage.task_inventory import FileOwner, load_task_inventory


def category_totals(files):
    sizes = defaultdict(int)
    counts = defaultdict(int)
    for file in files:
        sizes[file.category] += int(file.bytes)
        counts[file.category] += 1
    return tuple(
        TaskStorageCategory(
            category=category, bytes=str(sizes[category]), file_count=counts[category]
        )
        for category in USAGE_CATEGORIES
    )


def local_disk_usage(disk_path, local_roots):
    if not disk_path:
        return None, {}
    labels = {
        "workspace": "平台工作盘",
        "system": "系统盘（/）",
        "alignment": "对齐缓存盘",
        "media": "媒体暂存盘",
        "models": "模型数据盘",
        "oss_cache": "预览与导出缓存盘",
        "minio": "本地对象存储盘",
        "legacy_alignment": "历史对齐缓存盘",
        "legacy_media": "历史媒体暂存盘",
    }
    root_device = os.stat("/").st_dev
    disks = {}
    devices = set()
    primary = None
    paths = [("workspace", disk_path), ("system", "/"), *local_roots.items()]
    for name, path in paths:
        if name not in labels:
            continue
        try:
            device = os.stat(path).st_dev
            if device in devices:
                continue
            usage = shutil.disk_usage(path)
        except OSError:
            continue
        measurement = StorageDiskUsage(
            total_bytes=str(usage.total),
            used_bytes=str(usage.used),
            available_bytes=str(usage.free),
            reserved_bytes=str(max(0, usage.total - usage.used - usage.free)),
        )
        devices.add(device)
        disks[labels["system" if device == root_device else name]] = measurement
        if name == "workspace":
            primary = measurement
    return primary, disks


class TaskStorageUsageReader:
    def __init__(
        self,
        connections,
        catalog: PostgresStorageInventoryCatalog,
        provider: StorageInventoryProvider,
        *,
        disk_path: str | None = None,
        bucket_usage_provider=None,
        inventory_snapshot=None,
        report_root=None,
        report_namespace=None,
        object_store_provider="s3",
        object_scope="",
        local_usage_roots=None,
        extra_location_provider=None,
        clock=time.monotonic,
        client=None,
        remote_inventory_client_fn=None,
        full_bucket_scan: bool = False,
    ):
        self.connections, self.catalog, self.provider = connections, catalog, provider
        self.clock = clock
        self.disk_path = disk_path
        self.bucket_usage_provider = bucket_usage_provider
        self.object_store_provider = object_store_provider
        self.object_scope = object_scope
        self.extra_location_provider = extra_location_provider
        self.local_usage_roots = local_usage_roots or {}
        self.inventory_snapshot = inventory_snapshot
        self._client = client
        self._remote_inventory_client = remote_inventory_client_fn or (lambda c: c)
        self._full_bucket_scan = full_bucket_scan
        self.reports = None
        if report_root:
            from .usage.reports import UsageReports
            self.reports = UsageReports(report_root, report_namespace, self._scan)
        self.cache = {}
        self.lock = Lock()

    def load(self, project_id: str, *, refresh=False):
        scope = current_request_context()
        key = (scope.organization_id, project_id, scope.region_code)
        with self.lock:
            cached = self.cache.get(key)
            if not refresh and cached and self.clock() - cached[0] < 60:
                return cached[1]
            value = self._scan(project_id)
            if len(self.cache) >= 16:
                self.cache.pop(next(iter(self.cache)))
            self.cache[key] = (self.clock(), value)
            return value

    def _resolve_scan_target(self):
        client = self._client
        if client is None or not (
            hasattr(client, "unwrap_client") and hasattr(client, "current_settings")
        ):
            return (
                self.catalog,
                self.provider,
                self.inventory_snapshot,
                self.bucket_usage_provider,
                self.object_store_provider,
                self.object_scope,
            )
        from .inventory import S3StorageInventoryProvider
        from .usage_objects import oss_usage_objects

        raw_client = client.unwrap_client()
        settings = client.current_settings()
        bucket = settings.object_store_bucket
        scheme = settings.object_store_provider
        prefix = settings.object_store_prefix.strip("/")
        catalog = (
            PostgresStorageInventoryCatalog(
                self.connections,
                object_store_bucket=bucket,
                object_store_scheme=scheme,
                artifact_prefix=settings.artifact_prefix,
            )
            if isinstance(self.catalog, PostgresStorageInventoryCatalog)
            else self.catalog
        )
        base_provider = (
            S3StorageInventoryProvider(raw_client, bucket)
            if isinstance(self.provider, S3StorageInventoryProvider)
            else self.provider
        )
        if self._full_bucket_scan and scheme == "oss":

            def snapshot_fn():
                return oss_usage_objects(
                    raw_client, overflow_uri=settings.storage_usage_overflow_uri
                )
        else:
            snapshot_fn = None if self._full_bucket_scan else self.inventory_snapshot
        if self._full_bucket_scan:

            def bucket_fn():
                return S3StorageInventoryProvider(
                    self._remote_inventory_client(raw_client), bucket
                ).list_prefix("")
        else:
            bucket_fn = self.bucket_usage_provider
        scope_prefix = f"{prefix}/" if prefix else ""
        object_scope = f"{scheme}://{bucket}/{scope_prefix}"
        return catalog, base_provider, snapshot_fn, bucket_fn, scheme, object_scope

    def _scan(self, project_id):
        (
            catalog,
            base_provider,
            snapshot_fn,
            bucket_fn,
            object_store_provider,
            object_scope,
        ) = self._resolve_scan_target()
        provider, bucket_objects = base_provider, None
        with ThreadPoolExecutor(max_workers=1) as pool:
            snapshot = (
                pool.submit(copy_context().run, snapshot_fn)
                if snapshot_fn
                else None
            )
            labels = load_task_inventory(self.connections, project_id)
            entries = catalog.entries(project_id=project_id)
            if snapshot is not None:
                provider, bucket_objects = snapshot.result()
        entries = (*entries, *labels.extra_entries)
        selected = {}
        missing = Counter()
        unknown_owner = FileOwner()
        for entry in entries:
            lookup = base_provider if "://" in entry.object_key else provider
            objects = (
                lookup.list_prefix(entry.object_key)
                if entry.prefix
                else (tuple(filter(None, (lookup.head(entry.object_key),))))
            )
            owner = labels.owners.get(entry.identity, unknown_owner)
            if not objects and entry.required:
                kind = {
                    "episode": "成片目录",
                    "episode-preview": "成片预览",
                    "annotation-file": "标注文件",
                    "episode-delivery": "导出包",
                }.get(entry.identity.split(":")[0], "登记文件或目录")
                task = "、".join(
                    labels.tasks[t]["task_code"].strip().lstrip("0") or "0" for t in owner.task_ids
                )
                missing[(task, kind)] += 1
            for obj in objects:
                previous = selected.get(obj.object_key)
                if previous is None:
                    selected[obj.object_key] = (entry, obj, owner, owner.task_ids)
                    continue
                prev_entry, prev_obj, prev_owner, task_ids = previous
                if owner.task_ids and owner.task_ids != task_ids:
                    task_ids = tuple(sorted(set(task_ids).union(owner.task_ids)))
                if entry.priority > prev_entry.priority:
                    selected[obj.object_key] = (entry, obj, owner, task_ids)
                elif task_ids != previous[3]:
                    selected[obj.object_key] = (prev_entry, prev_obj, prev_owner, task_ids)
        for ext in getattr(labels, "oss_raw_files", ()):
            if (
                object_scope
                and ext.object_key.startswith(object_scope)
                and "#zip=" not in ext.object_key
                and "#source=" not in ext.object_key
                and ext.object_key[len(object_scope) :] in selected
            ):
                continue
            ext_entry = InventoryCatalogEntry(
                identity=f"oss-raw:{ext.object_key}",
                object_key=ext.object_key,
                business_category=BusinessCapacityCategory.RAW,
                object_role=ObjectRole.RAW,
                observed_at=ext.observed_at,
                prefix=False,
                required=False,
                priority=64,
            )
            ext_obj = ProviderInventoryObject(ext.object_key, ext.bytes, ext.observed_at)
            previous = selected.get(ext.object_key)
            if previous is None:
                selected[ext.object_key] = (ext_entry, ext_obj, ext.owner, ext.owner.task_ids)
                continue
            prev_entry, prev_obj, prev_owner, task_ids = previous
            if ext.owner.task_ids and ext.owner.task_ids != task_ids:
                task_ids = tuple(sorted(set(task_ids).union(ext.owner.task_ids)))
            if ext_entry.priority > prev_entry.priority:
                selected[ext.object_key] = (ext_entry, ext_obj, ext.owner, task_ids)
            elif task_ids != previous[3]:
                selected[ext.object_key] = (prev_entry, prev_obj, prev_owner, task_ids)
        if bucket_objects is None and bucket_fn:
            bucket_objects = bucket_fn()
        bucket_keys = {obj.object_key for obj in (bucket_objects or ())}
        external_oss_raw_bytes = sum(
            obj.physical_bytes
            for key, (entry, obj, _, _) in selected.items()
            if key not in bucket_keys
            and (key.startswith("oss://") or entry.identity.startswith("oss-raw:"))
        )
        grouped, related = defaultdict(list), defaultdict(list)
        for key, (entry, obj, owner, task_ids) in selected.items():
            group = (
                "shared"
                if len(task_ids) > 1
                else (f"task:{task_ids[0]}" if task_ids else "unassigned")
            )
            basename = key.rpartition("/")[2]
            if basename in ("", "."):
                basename = PurePosixPath(key).name
            relative = (
                key
                if key.startswith("oss://")
                else (key.removeprefix(entry.object_key) if entry.prefix else basename)
            )
            file = TaskStorageFile(
                file_id=hashlib.sha256(key.encode()).hexdigest(),
                category=owner.category,
                name=owner.display_name or basename,
                relative_path=relative,
                record_name=owner.record_name,
                robot_name=owner.robot_name,
                status=owner.status,
                bytes=str(obj.physical_bytes),
                updated_at=obj.observed_at,
                shared=len(task_ids) > 1,
                related_task_names=tuple(labels.tasks[t]["name"] for t in task_ids),
            )
            grouped[group].append(file)
            for task in task_ids:
                related[f"task:{task}"].append(file)
        for obj in bucket_objects or ():
            if obj.object_key in selected or obj.object_key.startswith("runtime-cache-overflow/"):
                continue
            basename = obj.object_key.rpartition("/")[2]
            if basename in ("", "."):
                basename = PurePosixPath(obj.object_key).name
            grouped["unassigned"].append(
                TaskStorageFile(
                    file_id=hashlib.sha256(obj.object_key.encode()).hexdigest(),
                    category="OTHER",
                    name=basename,
                    relative_path=obj.object_key,
                    record_name="未登记对象",
                    robot_name="—",
                    status="未归属",
                    bytes=str(obj.physical_bytes),
                    updated_at=obj.observed_at,
                    shared=False,
                    related_task_names=(),
                )
            )
        for group in ("unassigned", "shared"):
            related[group] = grouped[group]
        tasks = []
        groups = [
            (f"task:{task_id}", row["name"], row["task_code"].strip(), task_id)
            for task_id, row in labels.tasks.items()
        ]
        groups += [
            (group, name, None, None)
            for group, name in (
                ("shared", "跨任务共享文件"),
                ("unassigned", "未关联任务的文件"),
            )
            if grouped[group]
        ]
        for group, name, code, task_id in groups:
            files = grouped[group]
            tasks.append(
                TaskStorageSummary(
                    group_id=group,
                    task_code=code,
                    task_name=name,
                    total_bytes=str(sum(int(f.bytes) for f in files)),
                    file_count=len(files),
                    categories=category_totals(files),
                    raw_count=labels.raw_counts.get(task_id, 0),
                    episode_count=len(labels.episodes.get(task_id, ())),
                    annotation_complete_count=len(labels.completed.get(task_id, ())),
                    export_count=sum(f.category == "EXPORT" for f in files),
                    shared_bytes=str(sum(int(f.bytes) for f in related[group] if f.shared))
                    if task_id
                    else "0",
                )
            )
        tasks.sort(key=lambda t: (-int(t.total_bytes), t.task_code or "", t.task_name))
        files = [file for group in grouped.values() for file in group]
        observed = datetime.now(timezone.utc)
        disk, disks = local_disk_usage(self.disk_path, self.local_usage_roots)
        overview = ProjectTaskStorage(
            project_id=project_id,
            observed_at=observed,
            total_bytes=str(sum(int(f.bytes) for f in files)),
            file_count=len(files),
            categories=category_totals(files),
            tasks=tuple(tasks),
            disk=disk,
            disks=disks,
            database_bytes=str(labels.database_bytes)
            if hasattr(labels, "database_bytes")
            else None,
            object_store_bytes=str(sum(o.physical_bytes for o in bucket_objects))
            if bucket_objects is not None
            else None,
            object_store_file_count=len(bucket_objects) if bucket_objects is not None else None,
            storage_locations=storage_locations(
                objects=bucket_objects,
                provider=object_store_provider,
                object_scope=object_scope,
                local_roots=self.local_usage_roots,
                database_bytes=getattr(labels, "database_bytes", None),
                external_oss_raw_bytes=external_oss_raw_bytes,
            )
            + (self.extra_location_provider() if self.extra_location_provider else ()),
            warnings=tuple(
                f"{'任务 ' + task if task else '项目'}有 {count} 项{kind}在登记路径未找到。"
                for (task, kind), count in sorted(missing.items())
            ),
        )
        return overview, related

    def invalidate(self, project_id: str) -> None:
        with self.lock:
            try:
                scope = current_request_context()
                self.cache.pop((scope.organization_id, project_id, scope.region_code), None)
            except RuntimeError:
                for key in [k for k in self.cache if k[1] == project_id]:
                    self.cache.pop(key, None)
        if self.reports is not None:
            with suppress(OSError):
                self.reports.path(project_id).unlink(missing_ok=True)

    def overview(self, project_id, *, refresh=False):
        if self.reports:
            return self.reports.overview(project_id, refresh=refresh)
        return self.load(project_id, refresh=refresh)[0]

    def files(
        self,
        project_id: str,
        *,
        group_id: str,
        category: UsageCategory | None = None,
        search: str = "",
        offset: int = 0,
        limit: int = 50,
    ) -> TaskStorageFilePage:
        if self.reports:
            return self.reports.files(
                project_id,
                group_id=group_id,
                category=category,
                search=search,
                offset=offset,
                limit=limit,
            )
        overview, grouped = self.load(project_id)
        if group_id not in {t.group_id for t in overview.tasks}:
            raise problem(
                status=404,
                code="STORAGE_TASK_NOT_FOUND",
                title="Task not found",
                detail="The selected task does not exist in this project.",
            )
        needle = search.strip().casefold()
        files = [
            f
            for f in grouped.get(group_id, ())
            if (category is None or f.category == category)
            and (
                not needle
                or needle
                in " ".join(
                    (f.name, f.relative_path, f.record_name, f.robot_name, f.status)
                ).casefold()
            )
        ]
        files.sort(key=lambda f: (-int(f.bytes), f.name, f.file_id))
        return TaskStorageFilePage(
            project_id=project_id,
            group_id=group_id,
            observed_at=overview.observed_at,
            items=tuple(files[offset : offset + limit]),
            total_count=len(files),
            total_bytes=str(sum(int(f.bytes) for f in files)),
            offset=offset,
            limit=limit,
        )
