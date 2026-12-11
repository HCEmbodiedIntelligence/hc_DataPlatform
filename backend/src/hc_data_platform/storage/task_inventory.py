"""Resolve scoped business labels and ownership for every inventoried file."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo

from hc_data_platform.core.context import current_request_context
from hc_data_platform.episode_store.models import digest

from .inventory import InventoryCatalogEntry
from .models import BusinessCapacityCategory, ObjectRole
from .task_usage_models import UsageCategory


@dataclass(frozen=True)
class FileOwner:
    task_ids: tuple[str, ...] = ()
    category: UsageCategory = "OTHER"
    record_name: str = "历史文件"
    robot_name: str = "—"
    status: str = "已保存"
    display_name: str | None = None


@dataclass(frozen=True)
class ExternalRawFile:
    object_key: str
    name: str
    bytes: int
    observed_at: datetime
    owner: FileOwner


def _aware_datetime(value: Any) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc)


def _clean_oss_uri(uri: str) -> str:
    if "#zip=" in uri:
        base, frag = uri.split("#zip=", 1)
        member = unquote(frag.split("&", 1)[0])
        return f"{base}#zip={member}"
    return uri.rstrip("/")


def _oss_display_name(uri: str, source_path: str | None = None) -> str:
    if source_path:
        return PurePosixPath(source_path).name
    if "#zip=" in uri:
        member = unquote(uri.split("#zip=", 1)[1].split("&", 1)[0])
        return PurePosixPath(member).name or uri
    path = unquote(urlsplit(uri).path)
    return PurePosixPath(path).name or uri


def _stamp(value: Any) -> str:
    if not value:
        return ""
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return value.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%m-%d %H:%M:%S")


class TaskInventoryLabels:
    def __init__(self, rows: dict[str, list[dict[str, Any]]]):
        self.rows = rows
        self.tasks = {r["collection_task_id"]: r for r in rows["tasks"]}
        self.robots = {r["robot_id"]: r["display_name"] for r in rows["robots"]}
        self.by_dataset: dict[str, set[str]] = defaultdict(set)
        for task_id, row in self.tasks.items():
            if row.get("dataset_id"):
                self.by_dataset[row["dataset_id"]].add(task_id)
        self.owners: dict[str, FileOwner] = {}
        self.extra_entries: list[InventoryCatalogEntry] = []
        self.oss_raw_files: list[ExternalRawFile] = []
        self.raw_counts: dict[str, int] = defaultdict(int)
        self.episodes: dict[str, set[str]] = defaultdict(set)
        self.completed: dict[str, set[str]] = defaultdict(set)
        self._build()

    def task_ids(self, row: dict[str, Any]) -> tuple[str, ...]:
        task_id = row.get("collection_task_id") or row.get("task_id")
        if task_id in self.tasks:
            return (task_id,)
        return tuple(sorted(self.by_dataset.get(row.get("dataset_id", ""), ())))

    def _extra(self, identity: str, prefix: str, owner: FileOwner) -> None:
        self.owners[identity] = owner
        self.extra_entries.append(
            InventoryCatalogEntry(
                identity=identity,
                object_key=prefix.rstrip("/") + "/",
                business_category=BusinessCapacityCategory.PENDING_ANNOTATION,
                object_role=ObjectRole.REBUILDABLE_DERIVATIVE,
                observed_at=datetime.now(timezone.utc),
                prefix=True,
                required=False,
                priority=20,
            )
        )

    def _build(self) -> None:
        context = current_request_context()
        org, project, region = context.organization_id, context.project_id, context.region_code
        if org and project and region:
            self._extra("persistent-exports", f"exports/{org}/{project}/{region}/",
                        FileOwner(category="EXPORT", record_name="持久化 OSS 导出", status="已导出"))
            self._extra(
                "episode-delivery-parts",
                f"episode-deliveries/{digest((org, project, region))}/parts/",
                FileOwner(category="EXPORT", record_name="导出分片缓存", status="导出分片缓存"),
            )
        for task_id in self.tasks:
            self._extra(
                f"task-upload:{task_id}",
                f"raw/{org}/{project}/{task_id}/",
                FileOwner((task_id,), "RAW", "上传文件", status="原始文件"),
            )
        oss_mcap_by_source: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for item in self.rows.get("oss_mcap_files", ()):
            oss_mcap_by_source[item["raw_source_id"]].append(item)
        raw_owners = {}
        for raw in self.rows["raw"]:
            owner = FileOwner(
                self.task_ids(raw),
                "RAW",
                f"{raw['source_format']} 原始录制 · {_stamp(raw['committed_at'])}",
                self.robots.get(raw.get("robot_id"), "未登记机器人"),
                "原始文件",
            )
            raw_owners[raw["raw_source_id"]] = owner
            self.owners[f"raw-source:{raw['raw_source_id']}"] = owner
            self.owners[f"raw-manifest:{raw['raw_source_id']}"] = owner
            for task in owner.task_ids:
                self.raw_counts[task] += 1
            storage_prefix = str(raw.get("storage_prefix") or "")
            if storage_prefix.startswith("oss://"):
                observed_at = _aware_datetime(raw.get("committed_at"))
                oss_owner = replace(owner, status="OSS 导入")
                mcap_rows = oss_mcap_by_source.get(raw["raw_source_id"], ())
                if mcap_rows:
                    for m in mcap_rows:
                        obj_key = m.get("object_key")
                        size_bytes = m.get("size_bytes")
                        if obj_key and size_bytes is not None:
                            clean_uri = _clean_oss_uri(str(obj_key))
                            name = _oss_display_name(clean_uri, m.get("source_path"))
                            self.oss_raw_files.append(
                                ExternalRawFile(
                                    clean_uri,
                                    name,
                                    int(size_bytes),
                                    observed_at,
                                    replace(oss_owner, display_name=name),
                                )
                            )
                        takeover_key = m.get("takeover_key")
                        takeover_size = m.get("takeover_size")
                        if takeover_key and takeover_size is not None:
                            clean_takeover = _clean_oss_uri(str(takeover_key))
                            takeover_name = _oss_display_name(clean_takeover)
                            self.oss_raw_files.append(
                                ExternalRawFile(
                                    clean_takeover,
                                    takeover_name,
                                    int(takeover_size),
                                    observed_at,
                                    replace(oss_owner, display_name=takeover_name),
                                )
                            )
                elif raw.get("total_bytes"):
                    clean_prefix = _clean_oss_uri(storage_prefix)
                    object_key = (
                        f"{clean_prefix}#source={raw['raw_source_id']}"
                        if clean_prefix.lower().endswith(".zip")
                        else clean_prefix
                    )
                    name = _oss_display_name(clean_prefix)
                    self.oss_raw_files.append(
                        ExternalRawFile(
                            object_key,
                            name,
                            int(raw["total_bytes"]),
                            observed_at,
                            replace(oss_owner, display_name=name),
                        )
                    )
            self._extra(
                f"derived-recording:{raw['raw_source_id']}",
                f"derived-recordings/{org}/{project}/{region}/{raw['raw_source_id']}/",
                FileOwner(
                    owner.task_ids, "PROCESSING", owner.record_name, owner.robot_name, "处理文件"
                ),
            )
        recordings = {r.get("recording_upload_id"): r for r in self.rows["recordings"]}
        from hc_data_platform.continuous_recordings.models import RecordingScope
        from hc_data_platform.continuous_recordings.previews import preview_key_from_inputs

        assets_by_upload = defaultdict(list)
        for asset in self.rows["assets"]:
            assets_by_upload[asset["upload_id"]].append(asset)
        for row in self.rows["uploads"]:
            recording = recordings.get(row["upload_id"], {})
            scope = RecordingScope.model_validate(row["preview_scope"])
            assets = assets_by_upload[row["upload_id"]]
            inputs = sorted((a["preview_path"], a["preview_sha"]) for a in assets)
            owner = FileOwner(
                self.task_ids(recording),
                "PROCESSING",
                f"录制 · {_stamp(recording.get('capture_started_at'))}",
                self.robots.get(recording.get("robot_id"), "未登记机器人"),
                "预览文件",
            )
            for asset in assets:
                if asset["preview_role"] != "RAW_VIDEO":
                    continue
                for selected in (True, False):
                    key = preview_key_from_inputs(row["preview_upload_id"], scope, row["manifest_sha"],
                                                  asset["preview_asset_id"], inputs, selected=selected)
                    self._extra(f"recording-preview:{key}", key.rsplit("/", 1)[0], owner)
        for asset in self.rows["assets"]:
            recording = recordings.get(asset["upload_id"], {})
            derived = asset.get("multipart_upload_id") == "platform-derived"
            self.owners[f"recording-asset:{asset['asset_id']}"] = FileOwner(
                self.task_ids(recording),
                "PROCESSING" if derived else "RAW",
                f"录制 · {_stamp(recording.get('capture_started_at', asset['committed_at']))}",
                self.robots.get(recording.get("robot_id"), "未登记机器人"),
                "处理文件" if derived else "原始文件",
            )
        for processing in self.rows["processing"]:
            owner = raw_owners.get(processing["raw_source_id"], FileOwner())
            self._extra(
                f"mcap-processing:{processing['processing_id']}",
                f"derived-mcap/{org}/{project}/{region}/{processing['processing_id']}/",
                FileOwner(
                    owner.task_ids, "PROCESSING", owner.record_name, owner.robot_name, "处理文件"
                ),
            )
        bindings = {r["current_data_version_id"] for r in self.rows["bindings"]}
        approved = {
            r["data_ref"]["data_version_id"]
            for r in self.rows["annotations"]
            if r.get("data_ref") and r["status"] == "APPROVED" and r.get("task_kind") == "TAGGING"
        }
        versions = {}
        for index, version in enumerate(self.rows["versions"], 1):
            source = version["input_document"]
            identity = source["identity"]
            task_ids = self.task_ids({**identity, "task_id": source.get("task_id")})
            current = version["data_version_id"] in bindings
            complete = version["data_version_id"] in approved
            name = f"成片 {index:03d} · 版本 {version['version']}"
            owner = FileOwner(
                task_ids,
                "EPISODE",
                name,
                self.robots.get(source.get("robot_id"), "未登记机器人"),
                "历史版本" if not current else ("已标注" if complete else "待标注"),
            )
            versions[version["data_version_id"]] = owner
            self.owners[f"episode:{version['data_version_id']}"] = owner
            for task in task_ids:
                if current:
                    self.episodes[task].add(version["data_version_id"])
                    if complete:
                        self.completed[task].add(version["data_version_id"])
            key = tuple(
                identity[k]
                for k in (
                    "organization_id",
                    "project_id",
                    "region_code",
                    "dataset_id",
                    "episode_id",
                )
            )
            self._extra(
                f"episode-preview-cache:{version['data_version_id']}",
                f"episode-previews/{digest(key)}/{version['data_version_id']}/",
                FileOwner(task_ids, "PROCESSING", name, owner.robot_name, "预览文件"),
            )
        for version in self.rows.get("retired_versions", ()):
            source = version["input_document"]
            identity = source["identity"]
            task_ids = self.task_ids({**identity, "task_id": source.get("task_id")})
            name = f"已丢弃成片 · 版本 {version['version']}"
            robot_name = self.robots.get(source.get("robot_id"), "未登记机器人")
            owner = FileOwner(task_ids, "EPISODE", name, robot_name, "已丢弃待回收")
            self.owners[f"retired-episode:{version['data_version_id']}"] = owner
            if version.get("package_prefix"):
                self._extra(
                    f"retired-episode-package:{version['data_version_id']}",
                    version["package_prefix"],
                    owner,
                )
            key = tuple(
                identity[k]
                for k in (
                    "organization_id",
                    "project_id",
                    "region_code",
                    "dataset_id",
                    "episode_id",
                )
            )
            self._extra(
                f"retired-episode-preview-cache:{version['data_version_id']}",
                f"episode-previews/{digest(key)}/{version['data_version_id']}/",
                FileOwner(task_ids, "PROCESSING", name, robot_name, "已丢弃待回收"),
            )
        for preview in self.rows["previews"]:
            owner = versions.get(preview["data_version_id"], FileOwner())
            identity = (
                f"episode-preview:{preview['data_version_id']}:"
                f"{preview['feature']}:{preview['profile_id']}"
            )
            self.owners[identity] = FileOwner(
                owner.task_ids,
                "PROCESSING",
                owner.record_name,
                owner.robot_name,
                "预览文件",
            )
        for collection in self.rows["collections"]:
            self.owners[
                f"collection:{collection['dataset_id']}:{collection['collection_version_id']}"
            ] = FileOwner(
                self.task_ids(collection),
                "EPISODE",
                f"数据集目录 · 版本 {collection.get('version') or '—'}",
                status="入库目录",
            )
        annotations = {r["task_id"]: r for r in self.rows["annotations"]}
        for file in self.rows["annotation_files"]:
            task = annotations.get(file["task_id"], {})
            owner = versions.get((task.get("data_ref") or {}).get("data_version_id"), FileOwner())
            self.owners[
                f"annotation-file:{file['task_id']}:{file['revision']}:{file['format_version']}"
            ] = FileOwner(
                owner.task_ids or self.task_ids(task),
                "ANNOTATION",
                owner.record_name,
                owner.robot_name,
                "标注文件",
                f"标注结果 · 第 {file['revision']} 版.json",
            )
        for table, prefix in (
            ("exports", "episode-delivery"),
            ("annotation_exports", "annotation-delivery"),
        ):
            for job in self.rows[table]:
                plan = job["plan"]
                data = [m["data"] for m in plan.get("members", ())]
                if plan.get("binding"):
                    data.append(plan["binding"]["data"])
                owners = [versions.get(d["data_version_id"], FileOwner()) for d in data]
                tasks = tuple(sorted({t for o in owners for t in o.task_ids}))
                archive = plan.get("archive_format", "annotation_zip")
                label = (
                    "HoloBrain"
                    if "holobrain" in archive
                    else ("原始数据" if "original" in archive else "LeRobot")
                )
                modality = (
                    "RGB-D"
                    if plan.get("modalities") == "rgbd"
                    else "RGB"
                    if plan.get("modalities") == "rgb"
                    else ""
                )
                name = f"{label} {modality} · {len(data)} 条成片 · {_stamp(job['created_at'])}.zip"
                self.owners[f"{prefix}:{job['job_id']}"] = FileOwner(
                    tasks,
                    "EXPORT",
                    "导出包",
                    "、".join(sorted({o.robot_name for o in owners})) or "—",
                    "已生成",
                    name,
                )


def load_task_inventory(connection_factory, project_id: str) -> TaskInventoryLabels:
    queries = {
        "tasks": "SELECT collection_task_id, dataset_id, task_code, name FROM collection_tasks.collection_tasks t "
        "WHERE project_id=%s ORDER BY task_code",
        "raw": "SELECT raw_source_id, collection_task_id, dataset_id, source_format, committed_at, robot_id, "
        "storage_prefix, file_count, total_bytes FROM ingest.raw_sources t "
        "WHERE project_id=%s AND raw_status='COMMITTED' ORDER BY committed_at,raw_source_id",
        "oss_mcap_files": "SELECT DISTINCT ON (m.raw_source_id, m.source_path) m.raw_source_id, m.source_path, "
        "m.source_document->>'object_key' AS object_key, NULLIF(m.source_document->>'size', '')::bigint AS size_bytes, "
        "m.source_document->'takeover_file'->>'object_key' AS takeover_key, "
        "NULLIF(m.source_document->'takeover_file'->>'size', '')::bigint AS takeover_size "
        "FROM ingest.mcap_processing_files m JOIN ingest.raw_sources r "
        "USING (organization_id, project_id, region_code, raw_source_id) "
        "WHERE r.project_id=%s AND r.raw_status='COMMITTED' AND starts_with(r.storage_prefix, 'oss://') "
        "ORDER BY m.raw_source_id, m.source_path, m.created_at DESC, m.processing_id",
        "recordings": "SELECT recording_upload_id, collection_task_id, capture_started_at, robot_id FROM ingest.continuous_recordings t WHERE project_id=%s",
        "uploads": "SELECT upload_id, (upload_document->>'upload_id')::uuid AS preview_upload_id, "
        "upload_document->'scope' AS preview_scope, upload_document->>'manifest_sha256' AS manifest_sha "
        "FROM ingest.recording_uploads t "
        "WHERE project_id=%s AND status='COMMITTED'",
        "assets": "SELECT asset_id, upload_id, multipart_upload_id, committed_at, "
        "(asset_document->>'asset_id')::uuid AS preview_asset_id, asset_document#>>'{manifest,path}' AS preview_path, "
        "asset_document#>>'{manifest,sha256}' AS preview_sha, asset_document#>>'{manifest,role}' AS preview_role "
        "FROM ingest.recording_upload_assets t "
        "WHERE project_id=%s AND status='COMMITTED'",
        "processing": "SELECT processing_id, raw_source_id FROM ingest.mcap_processing_files t WHERE project_id=%s",
        "versions": "SELECT data_version_id, version, input_document FROM episode_store.versions t "
        "WHERE project_id=%s AND status='COMMITTED' AND NOT EXISTS ("
        "SELECT FROM episode_store.qc_retired_versions r WHERE "
        "(r.organization_id,r.project_id,r.region_code,r.data_version_id)="
        "(t.organization_id,t.project_id,t.region_code,t.data_version_id)) ORDER BY dataset_id,episode_id,version",
        "retired_versions": "SELECT v.data_version_id, v.version, v.input_document, "
        "rtrim(v.receipt_document->'data'->>'package_prefix', '/') || '/' AS package_prefix "
        "FROM episode_store.versions v JOIN episode_store.qc_retired_versions r "
        "USING (organization_id, project_id, region_code, data_version_id) "
        "WHERE v.project_id=%s AND v.status='COMMITTED' ORDER BY v.dataset_id, v.episode_id, v.version",
        "bindings": "SELECT current_data_version_id FROM episode_store.bindings t WHERE project_id=%s",
        "previews": "SELECT data_version_id, feature, profile_id FROM episode_store.media_previews t "
        "WHERE project_id=%s AND status='READY'",
        "collections": "SELECT dataset_id, collection_version_id, version FROM episode_store.collections t WHERE project_id=%s",
        "annotations": "SELECT task_id, dataset_id, data_ref, status, task_kind FROM annotation.annotation_tasks t WHERE project_id=%s",
        "annotation_files": "SELECT task_id, revision, format_version FROM annotation.revision_files t "
        "WHERE project_id=%s AND (object_key IS NOT NULL OR current_object_key IS NOT NULL)",
        "exports": "SELECT job_id, plan, created_at FROM episode_store.delivery_jobs t "
        "WHERE project_id=%s AND status='READY'",
        "annotation_exports": "SELECT job_id, plan, created_at FROM annotation.delivery_jobs t "
        "WHERE project_id=%s AND status='READY'",
    }
    connection = connection_factory()
    try:
        cursor = connection.cursor()
        rows = {}
        for name, query in queries.items():
            cursor.execute(query, (project_id,))
            columns = [column.name for column in cursor.description]
            rows[name] = [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]
        cursor.execute(
            "SELECT robot_id, display_name FROM robotics.robot_assets r WHERE organization_id=%s",
            (current_request_context().organization_id,),
        )
        rows["robots"] = [{"robot_id": robot, "display_name": name} for robot, name in cursor.fetchall()]
        labels = TaskInventoryLabels(rows)
        cursor.execute("SELECT pg_database_size(current_database())")
        labels.database_bytes = cursor.fetchone()[0]
        return labels
    finally:
        connection.close()
