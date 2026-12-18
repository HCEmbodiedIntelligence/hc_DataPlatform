"""Register existing OSS objects through the normal native import commit path."""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import threading
import time
import weakref
from collections import OrderedDict
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from hc_data_platform.capture_schemes.ports import unresolved_receipt
from hc_data_platform.core.context import current_request_context
from hc_data_platform.core.errors import ProblemException, problem
from hc_data_platform.ingest.models import Identifier

from .models import (
    CommitLeRobotImportV1,
    CreateLeRobotImportV1,
    LeRobotImportAcceptedV1,
    lerobot_part_plan,
)
from .oss.archive import publish_archive, stage_archive
from .service import _canonical_manifest, read_bounded

logger = logging.getLogger(__name__)

OSS_PROCESSING_MODE_STORE_ONLY: Literal["STORE_ONLY"] = "STORE_ONLY"
OSS_PROCESSING_MODE_PROCESS: Literal["PROCESS"] = "PROCESS"
OSS_PROCESSING_MODES: tuple[str, ...] = (
    OSS_PROCESSING_MODE_STORE_ONLY,
    OSS_PROCESSING_MODE_PROCESS,
)
DEFAULT_OSS_PROCESSING_MODE: Literal["STORE_ONLY"] = OSS_PROCESSING_MODE_STORE_ONLY


class InspectOssImport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_uri: str = Field(min_length=1, max_length=2048)


class CommitOssImport(InspectOssImport):
    recording_path: str | None = Field(default=None, max_length=1024)
    inventory_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    dataset_id: Identifier
    collection_task_id: Identifier
    robot_id: Identifier
    processing_mode: Literal["STORE_ONLY", "PROCESS"] = Field(
        default=DEFAULT_OSS_PROCESSING_MODE,
        description=(
            "STORE_ONLY registers raw OSS object references without dispatching processing; "
            "PROCESS dispatches QC and alignment processing."
        ),
    )
    processing_capability_revision: str | None = None


def failure(code: str, detail: str, status: int = 422):
    return problem(status=status, code=code, title="OSS 导入未完成", detail=detail)


_BATCH_INSPECT_CACHE_MAXSIZE = 32
_BATCH_INSPECT_CACHE_TTL_SECONDS = 120.0
_BATCH_INSPECT_CACHE_LOCK = threading.Lock()
_BATCH_INSPECT_CACHE: OrderedDict[tuple[Any, ...], tuple[float, Any, dict[str, Any]]] = OrderedDict()


def _storage_cache_scope(storage) -> tuple[Any, ...]:
    bucket = getattr(storage, "_bucket", None)
    bucket_name = getattr(bucket, "bucket_name", None)
    key_prefix = getattr(bucket, "key_prefix", "")
    endpoint = getattr(bucket, "endpoint", None) or getattr(
        getattr(bucket, "_bucket", None), "endpoint", None
    )
    return (id(storage), bucket_name, endpoint, key_prefix)


def _storage_ref(storage):
    try:
        return weakref.ref(storage)
    except TypeError:
        return lambda: storage


def _cacheable_inventory(inventory: dict[str, Any]) -> bool:
    return "archive" not in inventory or bool(inventory.get("archive_members"))


def _normalize_cache_scope(
    scope: tuple[str, str, str] | dict[str, Any] | None = None,
) -> tuple[str, str, str] | None:
    if isinstance(scope, tuple) and len(scope) == 3 and all(scope):
        return (str(scope[0]), str(scope[1]), str(scope[2]))
    if isinstance(scope, dict):
        org, proj, region = (
            scope.get("organization_id"),
            scope.get("project_id"),
            scope.get("region_code"),
        )
        if all(isinstance(v, str) and v for v in (org, proj, region)):
            return (org, proj, region)
    try:
        ctx = current_request_context()
    except RuntimeError:
        return None
    if ctx.organization_id and ctx.project_id and ctx.region_code:
        return (ctx.organization_id, ctx.project_id, ctx.region_code)
    return None


def _batch_inspect_cache_key(
    storage,
    source_uri: str,
    *,
    scope: tuple[str, str, str] | dict[str, Any] | None = None,
) -> tuple[Any, ...]:
    return (*_storage_cache_scope(storage), _normalize_cache_scope(scope), source_uri.strip())


def _prune_expired_cache(now: float) -> None:
    expired = [k for k, (expires_at, _, _) in _BATCH_INSPECT_CACHE.items() if expires_at <= now]
    for k in expired:
        _BATCH_INSPECT_CACHE.pop(k, None)


def _get_cached_inspect(
    storage,
    source_uri: str,
    *,
    expected_sha256: str | None = None,
    scope: tuple[str, str, str] | dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    key = _batch_inspect_cache_key(storage, source_uri, scope=scope)
    now = time.monotonic()
    with _BATCH_INSPECT_CACHE_LOCK:
        _prune_expired_cache(now)
        entry = _BATCH_INSPECT_CACHE.get(key)
        if entry is None:
            return None
        expires_at, ref, cached_inventory = entry
        if expires_at <= now or ref() is not storage:
            _BATCH_INSPECT_CACHE.pop(key, None)
            return None
        if expected_sha256 is not None and cached_inventory.get("inventory_sha256") != expected_sha256:
            return None
        _BATCH_INSPECT_CACHE.move_to_end(key)
        return copy.deepcopy(cached_inventory)


def _put_cached_inspect(
    storage,
    source_uri: str,
    inventory: dict[str, Any],
    *,
    scope: tuple[str, str, str] | dict[str, Any] | None = None,
) -> None:
    if not _cacheable_inventory(inventory):
        return
    key = _batch_inspect_cache_key(storage, source_uri, scope=scope)
    now = time.monotonic()
    snapshot = copy.deepcopy(inventory)
    with _BATCH_INSPECT_CACHE_LOCK:
        _prune_expired_cache(now)
        _BATCH_INSPECT_CACHE[key] = (
            now + _BATCH_INSPECT_CACHE_TTL_SECONDS,
            _storage_ref(storage),
            snapshot,
        )
        _BATCH_INSPECT_CACHE.move_to_end(key)
        while len(_BATCH_INSPECT_CACHE) > _BATCH_INSPECT_CACHE_MAXSIZE:
            _BATCH_INSPECT_CACHE.popitem(last=False)


def _clear_batch_inspect_cache() -> None:
    with _BATCH_INSPECT_CACHE_LOCK:
        _BATCH_INSPECT_CACHE.clear()


def inspect_source(
    storage,
    source_uri: str,
    *,
    scope: tuple[str, str, str] | dict[str, Any] | None = None,
) -> dict[str, Any]:
    with TemporaryDirectory(prefix="oss-inspect-") as directory:
        inventory = _inspect_source(storage, source_uri, Path(directory))
        _put_cached_inspect(storage, source_uri, inventory, scope=scope)
        return inventory


def _inspect_source(storage, source_uri: str, directory: Path, *, mcap_references_only=False):
    inspect = getattr(storage, "inspect_reference", None)
    if inspect is None:
        raise failure("OSS_IMPORT_UNAVAILABLE", "请先在平台运维中配置 OSS 存储连接。", 503)
    try:
        inventory = inspect(source_uri.strip())
        files = inventory["files"]
        if mcap_references_only:
            names = [f["path"].lower() for f in files]
            if not any(n.endswith(".mcap") for n in names) or any(
                n.endswith((".bag", "metadata.yaml", "meta/info.json")) for n in names
            ):
                return None
        if not inventory.get("archive_members") and len(files) == 1 and files[0]["path"].lower().endswith(".zip"):
            inventory = stage_archive(storage, inventory, directory)
            files = inventory["files"]
        paths = {item["path"] for item in files}
        info = inventory.get("info", {})
        if "meta/info.json" in paths:
            if "archive" not in inventory:
                descriptor = next(f for f in files if f["path"] == "meta/info.json")
                info = json.loads(read_bounded(storage, descriptor["object_key"], 1024**2))
            source_format = "LEROBOT_V3"
        elif any(p.lower().endswith(".bag") for p in paths) or (
            any(p.endswith("metadata.yaml") for p in paths)
            and any(p.lower().endswith((".db3", ".mcap")) for p in paths)
        ):
            source_format = "ROSBAG"
        elif any(p.lower().endswith(".mcap") for p in paths):
            source_format = "MCAP"
        else:
            raise ValueError(
                "未识别到可导入的数据。请选择 MCAP、ROS bag 或 LeRobot v3 根目录。"
                "LeRobot 目录需包含 meta/info.json；压缩包请直接选择单个 ZIP 文件地址。"
            )
        CreateLeRobotImportV1(
            dataset_id="inspection",
            source_format=source_format,
            info=info,
            files=[
                dict(path=f["path"], size=f["size"], part_count=lerobot_part_plan(f["size"])[1])
                for f in files
            ],
        )
        inventory.update(source_format=source_format, info=info)
        inventory["inventory_sha256"] = hashlib.sha256(
            json.dumps(inventory, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        inventory["total_bytes"] = sum(f["size"] for f in files)
        return inventory
    except ProblemException:
        raise
    except (ValueError, UnicodeError) as exc:
        raise failure("OSS_IMPORT_SOURCE_INVALID", str(exc)) from exc
    except Exception as exc:
        if getattr(exc, "status", None) == 403:
            raise failure("OSS_IMPORT_READ_DENIED", "OSS 拒绝读取，请检查当前凭据对源对象的读取权限和 Bucket 所在地域。", 403) from exc
        if getattr(exc, "status", None) == 404:
            raise failure("OSS_IMPORT_SOURCE_NOT_FOUND", "OSS 找不到该 Bucket 或对象，请核对完整地址。", 404) from exc
        raise failure(
            "OSS_IMPORT_READ_FAILED",
            "无法读取 OSS，请检查连接、Bucket、目录以及 List/Get 权限后重试。",
            503,
        ) from exc


def commit_source(
    service,
    *,
    auth,
    organization_id,
    project_id,
    region_code,
    command: CommitOssImport,
    reuse_inspected: bool = False,
):
    scope = dict(organization_id=organization_id, project_id=project_id, region_code=region_code)
    service._authorize(auth, **scope, task_id=command.collection_task_id)
    with TemporaryDirectory(prefix="oss-import-") as directory:
        return _commit_source(
            service, auth, scope, command, Path(directory), reuse_inspected=reuse_inspected
        )


def _commit_source(
    service, auth, scope, command, directory, *, inspected=None, reuse_inspected: bool = False
):
    organization_id, project_id, region_code = (
        scope["organization_id"],
        scope["project_id"],
        scope["region_code"],
    )
    if inspected is not None:
        inventory = copy.deepcopy(inspected)
    elif reuse_inspected:
        inventory = _get_cached_inspect(
            service.storage,
            command.source_uri,
            expected_sha256=command.inventory_sha256,
            scope=scope,
        )
        if inventory is None:
            inventory = _inspect_source(service.storage, command.source_uri, directory)
            _put_cached_inspect(service.storage, command.source_uri, inventory, scope=scope)
    else:
        inventory = _inspect_source(service.storage, command.source_uri, directory)
    if inventory["inventory_sha256"] != command.inventory_sha256:
        raise failure(
            "OSS_IMPORT_SOURCE_CHANGED", "OSS 文件在检查后发生变化，请重新检查并确认。", 409
        )
    if inventory.get("archive_members"):
        selected = command.recording_path
        if not selected or not any(f["path"] == selected and selected.lower().endswith(".mcap") for f in inventory["files"]):
            raise failure("OSS_IMPORT_SELECT_RECORDING", "请选择压缩包中的一条录制。")
        from .topic_video_source import bundle_members

        paths = {selected, str(Path(selected).with_suffix(".takeovers.json"))}
        paths.update(bundle_members(selected, (f["path"] for f in inventory["files"])).values())
        inventory["files"] = [f for f in inventory["files"] if f["path"] in paths]
        inventory["total_bytes"] = sum(f["size"] for f in inventory["files"])
    elif command.recording_path is not None:
        raise failure("OSS_IMPORT_SELECT_RECORDING", "该数据源不支持选择录制。")
    manifest = CreateLeRobotImportV1(
        dataset_id=command.dataset_id,
        collection_task_id=command.collection_task_id,
        robot_id=command.robot_id,
        processing_mode=command.processing_mode,
        processing_capability_revision=command.processing_capability_revision,
        source_format=inventory["source_format"],
        info=inventory["info"],
        files=[
            dict(path=f["path"], size=f["size"], part_count=lerobot_part_plan(f["size"])[1])
            for f in inventory["files"]
        ],
    )
    if service._target_validator is not None:
        service._target_validator(organization_id, project_id, region_code, manifest)
    canonical = _canonical_manifest(manifest)
    import_id = hashlib.sha256(
        json.dumps(
            dict(
                scope=scope,
                manifest=canonical,
                inventory=command.inventory_sha256,
                kind="oss-reference-v1",
            ),
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()[:32]
    existing = service.raw_sources.get_source(
        organization_id=organization_id, project_id=project_id, region_code=region_code,
        raw_source_id=import_id,
    )
    if existing is not None:
        return LeRobotImportAcceptedV1(import_id=import_id, episode_count=manifest.episode_count,
                                      source_file_count=len(manifest.files))
    root = service._root(organization_id, manifest.dataset_id, import_id)
    session_key = f"{root}/upload-session.json"
    if "archive" in inventory and not inventory.get("archive_members"):
        publish_archive(service.storage, inventory, directory, root)
    if service.storage.head(session_key) is None:
        snapshot = None
        if manifest.source_format in {"MCAP", "LEROBOT_V3"}:
            snapshot = (
                service._capture_plans.prepare(
                    (organization_id, project_id, region_code),
                    import_id,
                    dataset_id=manifest.dataset_id,
                    task_id=manifest.collection_task_id,
                    robot_id=manifest.robot_id,
                    source_format=manifest.source_format,
                    actor=auth.subject_id,
                )
                if service._capture_plans
                else unresolved_receipt("CAPTURE_STORE_UNAVAILABLE", "采集方案服务未配置。")
            )
        session = dict(
            schema_version="lerobot-web-upload-session/v1",
            **scope,
            processing_mode=manifest.processing_mode,
            manifest=canonical,
            capture_snapshot=snapshot,
            assets=[],
        )
        if "archive" in inventory:
            session["oss_archive"] = dict(
                source_uri=inventory["source_uri"], **inventory["archive"]
            )
        if "archive" not in inventory or inventory.get("archive_members"):
            session["oss_reference"] = inventory
        try:
            service.storage.put_json(session_key, session, if_none_match=True)
        except Exception:
            if service.storage.head(session_key) is None:
                raise
    logger.info(
        "oss_import.commit",
        extra={
            "organization_id": organization_id,
            "project_id": project_id,
            "region_code": region_code,
            "import_id": import_id,
            "source_format": manifest.source_format,
            "processing_mode": manifest.processing_mode,
            "reuse_inspected": reuse_inspected,
        },
    )
    return service.commit(
        auth=auth, **scope, import_id=import_id, command=CommitLeRobotImportV1(manifest=manifest),
        inspected_files={item["path"]: item for item in inventory["files"]},
    )
