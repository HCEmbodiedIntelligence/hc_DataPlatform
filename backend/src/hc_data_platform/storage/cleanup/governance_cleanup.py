"""Persistent export and cache cleanup mixin for StorageGovernanceService."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from hc_data_platform.core.config import get_settings
from hc_data_platform.core.context import current_request_context
from hc_data_platform.core.errors import problem
from hc_data_platform.platform_control.maintenance_contract import MaintenanceContractError
from hc_data_platform.platform_ops.maintenance import (
    MaintenanceWriteGate,
    PostgresMaintenanceRepository,
    writer_permit_scope,
)
from hc_data_platform.security.auth import AuthContext

from ..cache.recording_eligibility import _owner_matches_scope
from ..models import (
    CacheCleanupCategoryKey,
    CacheCleanupCategoryPreview,
    CacheCleanupPreview,
    CacheCleanupRunResponse,
    DeletePersistentExportResponse,
    LifecycleAuditEvent,
    LifecyclePolicy,
    LifecyclePolicyAction,
    LifecyclePolicyState,
    PersistentExportList,
)
from ..repository import _not_found

if TYPE_CHECKING:
    from ..service import StorageRepository

logger = logging.getLogger(__name__)
_CAPACITY_READ_CAPABILITY = "storage.overview.read"
_LIFECYCLE_READ_CAPABILITY = "storage.lifecycle.read"
_LIFECYCLE_MANAGE_CAPABILITY = "storage.lifecycle.manage"

_CATEGORY_SPECS: tuple[tuple[CacheCleanupCategoryKey, str, str], ...] = (
    (
        "qc_failed",
        "质检失败缓存",
        "达到保留期限的质检失败录制派生缓存与预览（保留原始采集文件）。",
    ),
    (
        "retired_episodes",
        "已退役片段",
        "已被新版本替代或质检退役且超过宽限期的物理片段目录。",
    ),
    (
        "preview_and_deliveries",
        "预览与导出交付缓存",
        "可从原始数据或成片重建的录制预览、片段预览及交付打包临时文件。",
    ),
    (
        "processing",
        "处理中间缓存",
        "解析完成并安全落盘后的可重建转码及中间计算缓存。",
    ),
    (
        "superseded_batches",
        "旧解析批次",
        "已被新批次替代且无在用引用的历史 MCAP 处理产物。",
    ),
)


class _AuditCaptureRepository:
    """Forwards repository calls while recording cache-cleanup audit events."""

    def __init__(self, inner: StorageRepository) -> None:
        self._inner = inner
        self.events: list[LifecycleAuditEvent] = []

    def append_audit(self, event: LifecycleAuditEvent) -> None:
        self.events.append(event)
        self._inner.append_audit(event)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _StorageCleanupMixin:
    def list_persistent_exports(
        self,
        *,
        project_id: str,
        actor: AuthContext,
    ) -> PersistentExportList:
        self._authorize(actor, project_id, _CAPACITY_READ_CAPABILITY)
        if self._persistent_export_store is None:
            raise problem(
                status=503,
                code="PERSISTENT_EXPORTS_UNAVAILABLE",
                title="Persistent exports unavailable",
                detail="Persistent export storage is not configured.",
            )
        prefix = self._persistent_export_prefix(project_id)
        items = sorted(
            self._persistent_export_store.list_prefix(prefix),
            key=lambda item: (-item.last_modified.timestamp(), item.object_key),
        )
        return PersistentExportList(project_id=project_id, items=tuple(items))

    def delete_persistent_export(
        self,
        *,
        project_id: str,
        object_key: str,
        actor: AuthContext,
        request_id: str,
    ) -> DeletePersistentExportResponse:
        self._authorize(actor, project_id, _LIFECYCLE_MANAGE_CAPABILITY)
        if self._persistent_export_store is None:
            raise problem(
                status=503,
                code="PERSISTENT_EXPORTS_UNAVAILABLE",
                title="Persistent exports unavailable",
                detail="Persistent export storage is not configured.",
            )
        prefix = self._persistent_export_prefix(project_id)
        if (
            not object_key
            or "\x00" in object_key
            or "\\" in object_key
            or object_key.startswith("/")
            or object_key.endswith("/")
            or any(part in {"", ".", ".."} for part in object_key.split("/"))
        ):
            raise problem(
                status=400,
                code="INVALID_PERSISTENT_EXPORT_KEY",
                title="Invalid persistent export key",
                detail="The persistent export object key is invalid.",
            )
        if not object_key.startswith(prefix):
            raise problem(
                status=403,
                code="PERSISTENT_EXPORT_SCOPE_DENIED",
                title="Persistent export scope denied",
                detail="The requested persistent export belongs to another scope.",
            )
        existing = self._persistent_export_store.head(object_key)
        if existing is None:
            raise _not_found("persistent_export")
        self._persistent_export_store.delete(object_key)
        if self._task_usage_reader is not None:
            self._task_usage_reader.invalidate(project_id)
        self._repository.append_audit(
            LifecycleAuditEvent(
                audit_id=self._id_factory(),
                project_id=project_id,
                policy_id="persistent-export-delete",
                actor_id=actor.subject_id,
                action="storage.persistent_export.deleted",
                request_id=request_id,
                details={
                    "object_key": object_key,
                    "reclaimed_bytes": existing.size_bytes,
                },
                occurred_at=self._clock(),
            )
        )
        return DeletePersistentExportResponse(
            project_id=project_id,
            object_key=object_key,
            reclaimed_bytes=existing.size_bytes,
        )

    def preview_cache_cleanup(
        self,
        *,
        project_id: str,
        actor: AuthContext,
    ) -> CacheCleanupPreview:
        self._authorize(actor, project_id, _LIFECYCLE_READ_CAPABILITY)
        if self._cache_cleanup_previewer is not None:
            return self._cache_cleanup_previewer(project_id)

        now = self._clock()
        scope = self._resolve_scope_tuple(actor=actor, project_id=project_id)
        enabled_by_action = self._enabled_policies_by_action(project_id=project_id)
        connections = self._resolve_connections()
        storage = self._resolve_storage()

        stats: dict[CacheCleanupCategoryKey, tuple[int, int, int]] = {
            key: (0, 0, 0) for key, _, _ in _CATEGORY_SPECS
        }
        policies: dict[CacheCleanupCategoryKey, LifecyclePolicy | None] = {
            "qc_failed": enabled_by_action.get(LifecyclePolicyAction.CLEAN_PROCESSING_CACHE),
            "retired_episodes": enabled_by_action.get(
                LifecyclePolicyAction.CLEAN_PROCESSING_CACHE
            ),
            "preview_and_deliveries": self._pick_policy(
                enabled_by_action,
                LifecyclePolicyAction.CLEAN_RECORDING_PREVIEWS,
                LifecyclePolicyAction.CLEAN_EPISODE_PREVIEWS,
                LifecyclePolicyAction.CLEAN_EXPORT_ARCHIVES,
            ),
            "processing": self._pick_policy(
                enabled_by_action,
                LifecyclePolicyAction.CLEAN_PROCESSING_CACHE,
                LifecyclePolicyAction.CLEAN_PROCESSING_STAGING,
                LifecyclePolicyAction.CLEAN_MEDIA_STAGING,
            ),
            "superseded_batches": enabled_by_action.get(
                LifecyclePolicyAction.CLEAN_SUPERSEDED_MCAP_BATCHES
            ),
        }

        if scope is not None and connections is not None:
            for kind in ("qc_failed", "retired_episodes", "processing", "superseded_batches"):
                stats[kind] = self._estimate_sql_cache(kind, connections, scope, policies[kind], now)

        if scope is not None and storage is not None:
            stats["preview_and_deliveries"] = self._estimate_local_cache_kinds(
                storage,
                scope,
                {
                    "recording-previews": enabled_by_action.get(
                        LifecyclePolicyAction.CLEAN_RECORDING_PREVIEWS
                    ),
                    "episode-previews": enabled_by_action.get(
                        LifecyclePolicyAction.CLEAN_EPISODE_PREVIEWS
                    ),
                    "episode-deliveries": enabled_by_action.get(
                        LifecyclePolicyAction.CLEAN_EXPORT_ARCHIVES
                    ),
                },
                now,
            )

        categories = tuple(
            CacheCleanupCategoryPreview(
                category=key,
                label=label,
                reclaimable_bytes=stats[key][0],
                object_count=stats[key][1],
                item_count=stats[key][2],
                policy_enabled=policies[key] is not None,
                minimum_age_days=None if policies[key] is None else policies[key].minimum_age_days,
                description=description,
            )
            for key, label, description in _CATEGORY_SPECS
        )
        return CacheCleanupPreview(
            project_id=project_id,
            generated_at=now,
            total_reclaimable_bytes=sum(item.reclaimable_bytes for item in categories),
            total_object_count=sum(item.object_count for item in categories),
            categories=categories,
        )

    def run_cache_cleanup(
        self,
        *,
        project_id: str,
        actor: AuthContext,
        request_id: str,
    ) -> CacheCleanupRunResponse:
        self._authorize(actor, project_id, _LIFECYCLE_MANAGE_CAPABILITY)
        gate = self._resolve_maintenance_gate()
        settings = get_settings()

        def execute() -> CacheCleanupRunResponse:
            started = time.monotonic()
            if self._cache_cleanup_runner is not None:
                result = self._cache_cleanup_runner(project_id)
            else:
                result = self._execute_scoped_cleanup(
                    project_id=project_id,
                    actor=actor,
                    started_monotonic=started,
                )

            if self._task_usage_reader is not None:
                self._task_usage_reader.invalidate(project_id)

            self._repository.append_audit(
                LifecycleAuditEvent(
                    audit_id=self._id_factory(),
                    project_id=project_id,
                    policy_id="cache-cleanup-manual",
                    actor_id=actor.subject_id,
                    action="storage.cache_cleanup.manual_run",
                    request_id=request_id,
                    details={
                        "reclaimed_bytes": result.reclaimed_bytes,
                        "deleted_objects": result.deleted_objects,
                        "retired_episodes_cleaned": result.retired_episodes_cleaned,
                        "audit_events_recorded": result.audit_events_recorded,
                        "duration_ms": result.duration_ms,
                    },
                    occurred_at=self._clock(),
                )
            )
            return result

        if gate is None:
            return execute()

        try:
            with writer_permit_scope(
                gate,
                environment_id=settings.platform_environment_id,
                writer_id="storage-cache-cleanup-api",
                writer_kind="maintenance_controller",
            ):
                return execute()
        except MaintenanceContractError as exc:
            raise problem(
                status=503,
                code="PLATFORM_MAINTENANCE",
                title="Platform maintenance in progress",
                detail=str(exc),
            ) from exc

    def _execute_scoped_cleanup(
        self,
        *,
        project_id: str,
        actor: AuthContext,
        started_monotonic: float,
    ) -> CacheCleanupRunResponse:
        from ..cache_lifecycle import CacheLifecycle
        from ..retired_episode_cleanup import RetiredEpisodeCleanup

        scope = self._resolve_scope_tuple(actor=actor, project_id=project_id)
        connections = self._resolve_connections()
        storage = self._resolve_storage()
        captured_repo = _AuditCaptureRepository(self._repository)
        retired_cleaned = 0

        if (
            scope is not None
            and scope[2] is not None
            and connections is not None
            and storage is not None
        ):
            raw_scope = f"{scope[0]}/{scope[1]}/{scope[2]}"
            CacheLifecycle(connections, storage, captured_repo, clock=self._clock)(raw_scope)
            retired_cleaned = int(
                RetiredEpisodeCleanup(
                    connections, storage, captured_repo, clock=self._clock
                )(raw_scope)
                or 0
            )

        reclaimed_bytes = sum(
            int(event.details.get("reclaimed_bytes") or 0) for event in captured_repo.events
        )
        deleted_objects = sum(
            int(event.details.get("object_count") or 1)
            for event in captured_repo.events
            if int(event.details.get("reclaimed_bytes") or 0) > 0
            or event.details.get("object_count") is not None
        )
        audit_events_recorded = len(captured_repo.events)
        duration_ms = max(0, int((time.monotonic() - started_monotonic) * 1000))
        summary = (
            f"已清理 {deleted_objects} 个缓存对象（释放 {reclaimed_bytes} 字节），"
            f"回收 {retired_cleaned} 条退役片段。"
        )
        return CacheCleanupRunResponse(
            project_id=project_id,
            executed_at=self._clock(),
            reclaimed_bytes=reclaimed_bytes,
            deleted_objects=deleted_objects,
            retired_episodes_cleaned=retired_cleaned,
            audit_events_recorded=audit_events_recorded,
            duration_ms=duration_ms,
            summary=summary,
        )

    def _resolve_connections(self) -> Any:
        return getattr(self._task_usage_reader, "connections", None) or getattr(
            self._repository, "_connection_factory", None
        )

    def _resolve_storage(self) -> Any:
        return getattr(self._persistent_export_store, "_storage", None)

    def _resolve_maintenance_gate(self) -> MaintenanceWriteGate | None:
        if self._maintenance_gate is not None:
            return self._maintenance_gate
        settings = get_settings()
        if (
            settings.runtime_backend == "production"
            and settings.postgres_dsn
            and self._resolve_connections() is not None
        ):
            return PostgresMaintenanceRepository.from_dsn(settings.postgres_dsn)
        return None

    def _enabled_policies_by_action(
        self, *, project_id: str
    ) -> dict[LifecyclePolicyAction, LifecyclePolicy]:
        selected: dict[LifecyclePolicyAction, LifecyclePolicy] = {}
        for policy in self._repository.all_policies(project_id=project_id):
            if policy.state is not LifecyclePolicyState.ENABLED:
                continue
            current = selected.get(policy.action)
            if current is None or (
                policy.minimum_age_days,
                policy.priority,
                policy.policy_id,
            ) > (current.minimum_age_days, current.priority, current.policy_id):
                selected[policy.action] = policy
        return selected

    @staticmethod
    def _pick_policy(
        policies: Mapping[LifecyclePolicyAction, LifecyclePolicy],
        *actions: LifecyclePolicyAction,
    ) -> LifecyclePolicy | None:
        for action in actions:
            found = policies.get(action)
            if found is not None:
                return found
        return None

    @staticmethod
    def _resolve_scope_tuple(
        *, actor: AuthContext, project_id: str
    ) -> tuple[str, str, str | None] | None:
        try:
            ctx = current_request_context()
            if ctx.organization_id and ctx.project_id:
                return (ctx.organization_id, ctx.project_id, ctx.region_code)
        except RuntimeError:
            pass
        matches = [
            (org, proj, region)
            for org, proj, region in actor.organization_scope_triples
            if proj == project_id
        ]
        if len(matches) == 1:
            return matches[0]
        return None

    _SQL_CACHE_ESTIMATE_SPECS: dict[str, tuple[str, int, bool]] = {
        "qc_failed": (
            """
                    SELECT COUNT(DISTINCT r.recording_id),
                           COALESCE(
                               SUM(COALESCE((m.source_document ->> 'size')::bigint, 0)),
                               0
                           )
                      FROM ingest.continuous_recordings AS r
                      LEFT JOIN ingest.mcap_processing_files AS m
                        USING (organization_id, project_id, region_code, recording_id)
                     WHERE r.organization_id = %s
                       AND r.project_id = %s
                       AND r.region_code = %s
                       AND r.status = 'QC_FAILED'
                       AND r.updated_at <= %s
                    """,
            0,
            True,
        ),
        "retired_episodes": (
            """
                    SELECT COUNT(*),
                           COALESCE(
                               SUM(
                                   COALESCE(
                                       (v.receipt_document -> 'data' ->> 'total_bytes')::bigint,
                                       0
                                   )
                               ),
                               0
                           )
                      FROM episode_store.qc_retired_versions AS r
                      JOIN episode_store.versions AS v
                        USING (organization_id, project_id, region_code, data_version_id)
                     WHERE r.organization_id = %s
                       AND r.project_id = %s
                       AND r.region_code = %s
                       AND r.retired_at <= %s
                    """,
            1,
            True,
        ),
        "processing": (
            """
                    SELECT COUNT(*),
                           COALESCE(SUM(a.size_bytes), 0)
                      FROM ingest.recording_upload_assets AS a
                      JOIN ingest.continuous_recordings AS r
                        ON r.organization_id = a.organization_id
                       AND r.project_id = a.project_id
                       AND r.region_code = a.region_code
                       AND r.recording_upload_id = a.upload_id
                     WHERE r.organization_id = %s
                       AND r.project_id = %s
                       AND r.region_code = %s
                       AND r.status = 'SLICED'
                       AND r.updated_at <= %s
                       AND a.status = 'COMMITTED'
                       AND a.multipart_upload_id = 'platform-derived'
                       AND NOT EXISTS (
                           SELECT 1
                             FROM ingest.recording_cache_retirements AS c
                            WHERE (c.organization_id, c.project_id, c.region_code, c.object_key)
                                = (a.organization_id, a.project_id, a.region_code, a.object_key)
                       )
                    """,
            0,
            True,
        ),
        "superseded_batches": (
            """
                    WITH members AS (
                        SELECT m.*,
                               first_value(m.processing_id) OVER (
                                   PARTITION BY m.raw_source_id,
                                                m.source_path,
                                                m.source_document ->> 'sha256',
                                                m.collection_task_id,
                                                m.robot_id,
                                                m.dataset_id
                                   ORDER BY m.created_at DESC, m.processing_id
                               ) AS latest_processing_id
                          FROM ingest.mcap_processing_files AS m
                         WHERE m.organization_id = %s
                           AND m.project_id = %s
                           AND m.region_code = %s
                    )
                    SELECT COUNT(*)
                      FROM members
                     WHERE processing_id <> latest_processing_id
                       AND updated_at <= %s
                    """,
            0,
            False,
        ),
    }

    @classmethod
    def _estimate_sql_cache(
        cls,
        kind: str,
        connections: Any,
        scope: tuple[str, str, str | None],
        policy: LifecyclePolicy | None,
        now: datetime,
    ) -> tuple[int, int, int]:
        if policy is None or scope[2] is None:
            return (0, 0, 0)
        sql, min_age, has_bytes = cls._SQL_CACHE_ESTIMATE_SPECS[kind]
        cutoff = now - timedelta(days=max(min_age, int(policy.minimum_age_days)))
        try:
            with connections() as db:
                row = db.execute(sql, (*scope, cutoff)).fetchone()
            if row is None:
                return (0, 0, 0)
            count = int(row[0] or 0)
            total_bytes = max(0, int(row[1] or 0)) if has_bytes else 0
            return (total_bytes, count, count)
        except Exception:
            logger.debug("%s cache estimate skipped", kind, exc_info=True)
            return (0, 0, 0)

    @staticmethod
    def _estimate_local_cache_kinds(
        storage: Any,
        scope: tuple[str, str, str | None],
        kind_policies: Mapping[str, LifecyclePolicy | None],
        now: datetime,
    ) -> tuple[int, int, int]:
        from ..local_cache import cleanup_cache_for

        if scope[2] is None:
            return (0, 0, 0)
        exact_scope = (scope[0], scope[1], scope[2])
        try:
            cache = cleanup_cache_for(storage)
        except Exception:
            logger.debug("cleanup_cache_for unavailable", exc_info=True)
            return (0, 0, 0)
        if cache is None:
            return (0, 0, 0)

        reclaimable_bytes = 0
        object_count = 0
        now_ts = now.timestamp()
        for kind, policy in kind_policies.items():
            if policy is None:
                continue
            cutoff = now_ts - policy.minimum_age_days * 86_400
            for meta_path in (cache.root / kind).glob("*/meta.json"):
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    if not _owner_matches_scope(meta, exact_scope):
                        continue
                    if meta_path.stat().st_mtime > cutoff:
                        continue
                    reclaimable_bytes += max(0, int(meta.get("size") or 0))
                    object_count += 1
                except (OSError, ValueError, TypeError):
                    continue
        return (reclaimable_bytes, object_count, object_count)

    @staticmethod
    def _persistent_export_prefix(project_id: str) -> str:
        context = current_request_context()
        org, region = context.organization_id, context.region_code
        parts = (org, project_id, region)
        if any(
            not part or part in {".", ".."} or "/" in part or "\\" in part
            for part in parts
        ):
            raise problem(
                status=403,
                code="PERSISTENT_EXPORT_SCOPE_REQUIRED",
                title="Persistent export scope required",
                detail="An exact organization, project, and region scope is required.",
            )
        return f"exports/{org}/{project_id}/{region}/"
