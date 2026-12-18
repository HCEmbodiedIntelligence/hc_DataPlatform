from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Protocol
from uuid import uuid4

from hc_data_platform.core.config import get_settings
from hc_data_platform.core.context import current_request_context, select_request_scope
from hc_data_platform.core.errors import problem
from hc_data_platform.core.pagination import CursorCodec, PageInfo
from hc_data_platform.platform_control.maintenance_contract import MaintenanceContractError
from hc_data_platform.platform_ops.maintenance import (
    MaintenanceWriteGate,
    PostgresMaintenanceRepository,
    writer_permit_scope,
)
from hc_data_platform.security.audit import canonical_hash
from hc_data_platform.security.auth import AuthContext
from hc_data_platform.security.idempotency import (
    IdempotencyStore,
    InMemoryIdempotencyStore,
)
from hc_data_platform.security.scope import ScopeGuard
from hc_data_platform.security.versioning import ResourceVersion

from .models import (
    BusinessCapacityCategory,
    CacheCleanupCategoryKey,
    CacheCleanupCategoryPreview,
    CacheCleanupPreview,
    CacheCleanupRunResponse,
    CapacityCategoryTotal,
    CapacityGrowth,
    CapacityHistory,
    CapacityHistoryPoint,
    CapacityInventoryFact,
    CapacityInventoryPage,
    CapacityPortfolio,
    CapacityReconciliation,
    CapacitySnapshot,
    CreateLifecyclePolicy,
    DeletePersistentExportResponse,
    InventoryDisposition,
    LifecycleAuditEvent,
    LifecycleAuditPage,
    LifecyclePolicy,
    LifecyclePolicyAction,
    LifecyclePolicyPage,
    LifecyclePolicyState,
    ObjectRole,
    PersistentExportItem,
    PersistentExportList,
    ProjectCapacitySummary,
    UpdateLifecyclePolicy,
)
from .repository import InMemoryStorageRepository
from .task_usage_models import ProjectTaskStorage, TaskStorageFilePage, UsageCategory

if TYPE_CHECKING:
    from .task_usage import TaskStorageUsageReader

Clock = Callable[[], datetime]

_CAPACITY_READ_CAPABILITY = "storage.overview.read"
_LIFECYCLE_READ_CAPABILITY = "storage.lifecycle.read"
_LIFECYCLE_MANAGE_CAPABILITY = "storage.lifecycle.manage"

logger = logging.getLogger(__name__)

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


@dataclass(frozen=True, slots=True)
class PolicyMutationResult:
    policy: LifecyclePolicy | None
    replayed: bool




def _not_found(resource: str) -> Exception:
    return problem(
        status=404,
        code=f"{resource.upper()}_NOT_FOUND",
        title=f"{resource.replace('_', ' ').title()} not found",
        detail="The requested scoped resource does not exist.",
    )



class StorageRepository(Protocol):
    def replace_inventory_snapshot(
        self,
        *,
        snapshot: CapacitySnapshot,
        facts: Sequence[CapacityInventoryFact],
    ) -> None: ...

    def capacity_summary(self, *, project_id: str, snapshot_id: str) -> CapacitySnapshot | None: ...

    def inventory_details_expired(self, *, project_id: str, snapshot_id: str) -> bool: ...

    def latest_snapshot_id(self, *, project_id: str) -> str | None: ...

    def list_capacity_history(
        self,
        *,
        project_id: str,
        window_start: datetime | None,
        window_end: datetime | None,
        limit: int,
    ) -> tuple[CapacityHistoryPoint, ...]: ...

    def inventory_facts(
        self,
        *,
        project_id: str,
        snapshot_id: str,
    ) -> tuple[CapacityInventoryFact, ...]: ...

    def inventory_duplicate_rows_ignored(
        self,
        *,
        project_id: str,
        snapshot_id: str,
    ) -> int: ...

    def list_inventory(
        self,
        *,
        project_id: str,
        snapshot_id: str,
        anchor_instance_id: str | None,
        before: bool,
        limit: int,
    ) -> tuple[CapacityInventoryFact, ...]: ...

    def get_policy(self, *, project_id: str, policy_id: str) -> LifecyclePolicy | None: ...

    def list_policies(
        self,
        *,
        project_id: str,
        anchor_policy_id: str | None,
        before: bool,
        limit: int,
        q: str | None = None,
        state: LifecyclePolicyState | None = None,
        object_role: ObjectRole | None = None,
    ) -> tuple[LifecyclePolicy, ...]: ...

    def all_policies(self, *, project_id: str) -> tuple[LifecyclePolicy, ...]: ...

    def save_policy(
        self,
        policy: LifecyclePolicy,
        *,
        expected_version: int | None,
        audit_event: LifecycleAuditEvent,
    ) -> LifecyclePolicy: ...

    def delete_policy(
        self,
        *,
        project_id: str,
        policy_id: str,
        expected_version: int,
        audit_event: LifecycleAuditEvent,
    ) -> None: ...

    def append_audit(self, event: LifecycleAuditEvent) -> None: ...

    def list_audit(
        self,
        *,
        project_id: str,
        anchor_audit_id: str | None,
        before: bool,
        limit: int,
    ) -> tuple[LifecycleAuditEvent, ...]: ...


class PersistentExportStore(Protocol):
    def list_prefix(self, prefix: str) -> Sequence[PersistentExportItem]: ...

    def head(self, object_key: str) -> PersistentExportItem | None: ...

    def delete(self, object_key: str) -> None: ...


class S3PersistentExportStore:
    def __init__(
        self,
        inventory_provider: Any,
        storage: Any,
        *,
        bucket: str,
        scheme: str = "s3",
        prefix: str = "",
        settings_resolver: Callable[[], Any] | None = None,
    ) -> None:
        self._inventory_provider = inventory_provider
        self._storage = storage
        self._bucket = bucket
        self._scheme = scheme
        cleaned = prefix.strip("/")
        self._prefix = f"{cleaned}/" if cleaned else ""
        self._settings_resolver = settings_resolver

    def _to_item(self, obj: Any) -> PersistentExportItem:
        uri_for = getattr(self._storage, "persistent_oss_uri", None)
        if callable(uri_for):
            oss_uri = uri_for(obj.object_key)
        else:
            if self._settings_resolver is not None:
                active = self._settings_resolver()
                bucket = str(active.object_store_bucket)
                scheme = str(active.object_store_provider)
                cleaned = str(active.object_store_prefix).strip("/")
                prefix = f"{cleaned}/" if cleaned else ""
            else:
                bucket, scheme, prefix = self._bucket, self._scheme, self._prefix
            oss_uri = f"{scheme}://{bucket}/{prefix}{obj.object_key}"
        return PersistentExportItem(
            object_key=obj.object_key,
            filename=obj.object_key.rsplit("/", 1)[-1],
            size_bytes=int(obj.physical_bytes),
            last_modified=obj.observed_at,
            oss_uri=str(oss_uri),
        )

    def list_prefix(self, prefix: str) -> tuple[PersistentExportItem, ...]:
        objects = self._inventory_provider.list_prefix(prefix)
        return tuple(
            self._to_item(obj) for obj in objects if not obj.object_key.endswith("/")
        )

    def head(self, object_key: str) -> PersistentExportItem | None:
        obj = self._inventory_provider.head(object_key)
        return None if obj is None else self._to_item(obj)

    def delete(self, object_key: str) -> None:
        self._storage.delete_object(object_key)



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


class StorageGovernanceService:
    def __init__(
        self,
        repository: StorageRepository,
        *,
        cursor_secret: str = "storage-cursor-development-secret",
        idempotency: IdempotencyStore | None = None,
        clock: Clock = lambda: datetime.now(timezone.utc),
        id_factory: Callable[[], str] = lambda: str(uuid4()),
        task_usage_reader: TaskStorageUsageReader | None = None,
        persistent_export_store: PersistentExportStore | None = None,
        cache_cleanup_previewer: Callable[[str], CacheCleanupPreview] | None = None,
        cache_cleanup_runner: Callable[[str], CacheCleanupRunResponse] | None = None,
        maintenance_gate: MaintenanceWriteGate | None = None,
    ) -> None:
        self._repository = repository
        self._cursor = CursorCodec(cursor_secret)
        self._idempotency = idempotency or InMemoryIdempotencyStore()
        self._clock = clock
        self._id_factory = id_factory
        self._task_usage_reader = task_usage_reader
        self._persistent_export_store = persistent_export_store
        self._cache_cleanup_previewer = cache_cleanup_previewer
        self._cache_cleanup_runner = cache_cleanup_runner
        self._maintenance_gate = maintenance_gate

    def task_storage_overview(
        self,
        *,
        project_id: str,
        actor: AuthContext,
        refresh: bool = False,
    ) -> ProjectTaskStorage:
        self._authorize(actor, project_id, _CAPACITY_READ_CAPABILITY)
        if self._task_usage_reader is None:
            raise problem(
                status=503,
                code="STORAGE_USAGE_UNAVAILABLE",
                title="Storage usage unavailable",
                detail="Storage is not configured.",
            )
        return self._task_usage_reader.overview(project_id, refresh=refresh)

    def task_storage_files(
        self,
        *,
        project_id: str,
        actor: AuthContext,
        group_id: str,
        category: UsageCategory | None = None,
        search: str = "",
        offset: int = 0,
        limit: int = 50,
    ) -> TaskStorageFilePage:
        self._authorize(actor, project_id, _CAPACITY_READ_CAPABILITY)
        if self._task_usage_reader is None:
            raise problem(
                status=503,
                code="STORAGE_USAGE_UNAVAILABLE",
                title="Storage usage unavailable",
                detail="Storage is not configured.",
            )
        return self._task_usage_reader.files(
            project_id,
            group_id=group_id,
            category=category,
            search=search,
            offset=offset,
            limit=limit,
        )

    @classmethod
    def in_memory(cls) -> StorageGovernanceService:
        return cls(InMemoryStorageRepository())

    @property
    def repository(self) -> StorageRepository:
        return self._repository

    def record_inventory_snapshot(
        self,
        *,
        project_id: str,
        snapshot_id: str,
        facts: Sequence[CapacityInventoryFact],
    ) -> CapacitySnapshot:
        """Worker-facing ingestion that validates reconciliation before publication."""

        snapshot = self._reconcile(project_id=project_id, snapshot_id=snapshot_id, facts=facts)
        self._repository.replace_inventory_snapshot(
            snapshot=snapshot,
            facts=facts,
        )
        return snapshot

    def capacity_snapshot(
        self,
        *,
        project_id: str,
        actor: AuthContext,
        snapshot_id: str | None = None,
    ) -> CapacitySnapshot:
        self._authorize(actor, project_id, _CAPACITY_READ_CAPABILITY)
        resolved = snapshot_id or self._repository.latest_snapshot_id(project_id=project_id)
        if resolved is None:
            raise _not_found("capacity_snapshot")
        summary = self._repository.capacity_summary(project_id=project_id, snapshot_id=resolved)
        if summary is not None:
            return summary
        facts = self._repository.inventory_facts(project_id=project_id, snapshot_id=resolved)
        if not facts:
            raise _not_found("capacity_snapshot")
        return self._reconcile(
            project_id=project_id,
            snapshot_id=resolved,
            facts=facts,
            duplicate_rows_ignored=self._repository.inventory_duplicate_rows_ignored(
                project_id=project_id,
                snapshot_id=resolved,
            ),
        )

    def capacity_history(
        self,
        *,
        project_id: str,
        actor: AuthContext,
        window_start: datetime | None = None,
        window_end: datetime | None = None,
    ) -> CapacityHistory:
        """Return one latest immutable capacity fact per UTC day.

        The 31-day ceiling is an interactive API boundary. It keeps trend reads
        bounded; longer reporting belongs to a later export/aggregation workflow.
        """

        self._authorize(actor, project_id, _CAPACITY_READ_CAPABILITY)
        now = self._clock().astimezone(timezone.utc)
        end = (window_end or now).astimezone(timezone.utc)
        start = (window_start or end - timedelta(days=30)).astimezone(timezone.utc)
        if start > end or end - start > timedelta(days=31):
            raise problem(
                status=422,
                code="CAPACITY_HISTORY_RANGE_INVALID",
                title="Capacity history range is invalid",
                detail="Select a chronological capacity window no longer than 31 days.",
            )
        items = self._repository.list_capacity_history(
            project_id=project_id,
            window_start=start,
            window_end=end,
            limit=31,
        )
        if not items:
            raise _not_found("capacity_snapshot")
        return CapacityHistory(
            project_id=project_id,
            window_start=start,
            window_end=end,
            items=items,
            growth=self._growth(items),
        )

    def inventory_page(
        self,
        *,
        project_id: str,
        actor: AuthContext,
        snapshot_id: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> CapacityInventoryPage:
        self._authorize(actor, project_id, _CAPACITY_READ_CAPABILITY)
        self._validate_limit(limit)
        resolved = snapshot_id or self._repository.latest_snapshot_id(project_id=project_id)
        if resolved is None:
            raise _not_found("capacity_snapshot")
        anchor, direction = self._decode_cursor(
            cursor,
            kind="inventory",
            project_id=project_id,
            snapshot_id=resolved,
        )
        items = self._repository.list_inventory(
            project_id=project_id,
            snapshot_id=resolved,
            anchor_physical_instance_id=anchor,
            before=direction == "before",
            limit=limit + 1,
        )
        if not items and self._repository.inventory_details_expired(
            project_id=project_id, snapshot_id=resolved
        ):
            raise problem(
                status=410,
                code="CAPACITY_INVENTORY_DETAILS_EXPIRED",
                title="Inventory details have expired",
                detail=(
                    "Historical capacity summary is retained; "
                    "refresh to view the latest inventory."
                ),
            )
        has_more = len(items) > limit
        visible = items[:limit]
        if direction == "before":
            visible = tuple(reversed(visible))
        return CapacityInventoryPage(
            snapshot_id=resolved,
            project_id=project_id,
            items=visible,
            page_info=self._page_info(
                visible,
                has_next=cursor is not None if direction == "before" else has_more,
                has_previous=has_more if direction == "before" else cursor is not None,
                start_cursor_for=lambda item: self._encode_cursor(
                    kind="inventory",
                    project_id=project_id,
                    snapshot_id=resolved,
                    value=item.physical_instance_id,
                    direction="before",
                ),
                end_cursor_for=lambda item: self._encode_cursor(
                    kind="inventory",
                    project_id=project_id,
                    snapshot_id=resolved,
                    value=item.physical_instance_id,
                    direction="after",
                ),
            ),
        )

    def create_policy(
        self,
        *,
        project_id: str,
        command: CreateLifecyclePolicy,
        actor: AuthContext,
        idempotency_key: str,
        request_id: str,
    ) -> PolicyMutationResult:
        self._authorize(actor, project_id, _LIFECYCLE_MANAGE_CAPABILITY)

        def create() -> LifecyclePolicy:
            now = self._clock()
            policy = LifecyclePolicy(
                policy_id=self._id_factory(),
                project_id=project_id,
                state=LifecyclePolicyState.DRAFT,
                version=1,
                etag=ResourceVersion(1).etag,
                created_at=now,
                updated_at=now,
                **command.model_dump(),
            )
            self._require_unique_name(policy)
            audit_event = self._audit_event(
                policy=policy,
                actor=actor,
                action="storage.lifecycle_policy.created",
                request_id=request_id,
                before=None,
                after=policy,
            )
            saved = self._repository.save_policy(
                policy,
                expected_version=None,
                audit_event=audit_event,
            )
            return saved

        outcome = self._idempotency.execute(
            scope=f"storage.lifecycle.policy.create:{project_id}",
            key=idempotency_key,
            payload=command.model_dump(mode="json"),
            action=create,
        )
        return PolicyMutationResult(outcome.value, outcome.replayed)

    def get_policy(
        self,
        *,
        project_id: str,
        policy_id: str,
        actor: AuthContext,
    ) -> LifecyclePolicy:
        self._authorize(actor, project_id, _LIFECYCLE_READ_CAPABILITY)
        policy = self._repository.get_policy(project_id=project_id, policy_id=policy_id)
        if policy is None:
            raise _not_found("lifecycle_policy")
        return policy

    def list_policies(
        self,
        *,
        project_id: str,
        actor: AuthContext,
        cursor: str | None = None,
        limit: int = 50,
        q: str | None = None,
        state: LifecyclePolicyState | None = None,
        object_role: ObjectRole | None = None,
    ) -> LifecyclePolicyPage:
        self._authorize(actor, project_id, _LIFECYCLE_READ_CAPABILITY)
        self._validate_limit(limit)
        normalized_q = q.strip() if q and q.strip() else None
        cursor_filters: dict[str, str | None] = {
            "q": normalized_q,
            "state": None if state is None else state.value,
            "object_role": None if object_role is None else object_role.value,
        }
        anchor, direction = self._decode_cursor(
            cursor,
            kind="policies",
            project_id=project_id,
            filters=cursor_filters,
        )
        items = self._repository.list_policies(
            project_id=project_id,
            anchor_policy_id=anchor,
            before=direction == "before",
            limit=limit + 1,
            q=normalized_q,
            state=state,
            object_role=object_role,
        )
        has_more = len(items) > limit
        visible = items[:limit]
        if direction == "before":
            visible = tuple(reversed(visible))
        return LifecyclePolicyPage(
            project_id=project_id,
            items=visible,
            page_info=self._page_info(
                visible,
                has_next=cursor is not None if direction == "before" else has_more,
                has_previous=has_more if direction == "before" else cursor is not None,
                start_cursor_for=lambda item: self._encode_cursor(
                    kind="policies",
                    project_id=project_id,
                    value=item.policy_id,
                    direction="before",
                    filters=cursor_filters,
                ),
                end_cursor_for=lambda item: self._encode_cursor(
                    kind="policies",
                    project_id=project_id,
                    value=item.policy_id,
                    direction="after",
                    filters=cursor_filters,
                ),
            ),
        )

    def update_policy(
        self,
        *,
        project_id: str,
        policy_id: str,
        command: UpdateLifecyclePolicy,
        actor: AuthContext,
        if_match: str,
        idempotency_key: str,
        request_id: str,
    ) -> PolicyMutationResult:
        return self._change_policy(
            project_id=project_id,
            policy_id=policy_id,
            actor=actor,
            idempotency_key=idempotency_key,
            request_id=request_id,
            action_name="storage.lifecycle_policy.updated",
            payload={"command": command.model_dump(mode="json"), "if_match": if_match},
            if_match=if_match,
            transform=lambda current, next_version: LifecyclePolicy.model_validate(
                {
                    **current.model_dump(),
                    **command.model_dump(),
                    "version": next_version.value,
                    "etag": next_version.etag,
                    "updated_at": self._clock(),
                }
            ),
        )

    def _set_policy_state(
        self,
        *,
        project_id: str,
        policy_id: str,
        actor: AuthContext,
        if_match: str,
        idempotency_key: str,
        request_id: str,
        target_state: LifecyclePolicyState,
        action_name: str,
        check_conflict: bool = False,
    ) -> PolicyMutationResult:
        def transition(current: LifecyclePolicy, version: ResourceVersion) -> LifecyclePolicy:
            if current.state is target_state:
                return current
            candidate = LifecyclePolicy.model_validate(
                {
                    **current.model_dump(),
                    "state": target_state,
                    "version": version.value,
                    "etag": version.etag,
                    "updated_at": self._clock(),
                }
            )
            if check_conflict:
                self._require_no_enabled_conflict(candidate)
            return candidate

        return self._change_policy(
            project_id=project_id,
            policy_id=policy_id,
            actor=actor,
            idempotency_key=idempotency_key,
            request_id=request_id,
            action_name=action_name,
            payload={"if_match": if_match},
            if_match=if_match,
            transform=transition,
        )

    def enable_policy(
        self,
        *,
        project_id: str,
        policy_id: str,
        actor: AuthContext,
        if_match: str,
        idempotency_key: str,
        request_id: str,
    ) -> PolicyMutationResult:
        return self._set_policy_state(
            project_id=project_id,
            policy_id=policy_id,
            actor=actor,
            if_match=if_match,
            idempotency_key=idempotency_key,
            request_id=request_id,
            target_state=LifecyclePolicyState.ENABLED,
            action_name="storage.lifecycle_policy.enabled",
            check_conflict=True,
        )

    def pause_policy(
        self,
        *,
        project_id: str,
        policy_id: str,
        actor: AuthContext,
        if_match: str,
        idempotency_key: str,
        request_id: str,
    ) -> PolicyMutationResult:
        return self._set_policy_state(
            project_id=project_id,
            policy_id=policy_id,
            actor=actor,
            if_match=if_match,
            idempotency_key=idempotency_key,
            request_id=request_id,
            target_state=LifecyclePolicyState.PAUSED,
            action_name="storage.lifecycle_policy.paused",
        )

    def delete_policy(
        self,
        *,
        project_id: str,
        policy_id: str,
        actor: AuthContext,
        if_match: str,
        idempotency_key: str,
        request_id: str,
    ) -> PolicyMutationResult:
        self._authorize(actor, project_id, _LIFECYCLE_MANAGE_CAPABILITY)

        def delete() -> None:
            current = self.get_policy(project_id=project_id, policy_id=policy_id, actor=actor)
            version = ResourceVersion(current.version)
            version.require(if_match)
            if current.state is LifecyclePolicyState.ENABLED:
                raise problem(
                    status=409,
                    code="LIFECYCLE_POLICY_ENABLED",
                    title="Enabled policy cannot be deleted",
                    detail="Pause the lifecycle policy before deleting it.",
                )
            self._repository.delete_policy(
                project_id=project_id,
                policy_id=policy_id,
                expected_version=current.version,
                audit_event=self._audit_event(
                    policy=current,
                    actor=actor,
                    action="storage.lifecycle_policy.deleted",
                    request_id=request_id,
                    before=current,
                    after=None,
                ),
            )

        outcome = self._idempotency.execute(
            scope=f"storage.lifecycle.policy.delete:{project_id}:{policy_id}",
            key=idempotency_key,
            payload={"if_match": if_match},
            action=delete,
        )
        return PolicyMutationResult(None, outcome.replayed)

    def list_audit(
        self,
        *,
        project_id: str,
        actor: AuthContext,
        cursor: str | None = None,
        limit: int = 50,
    ) -> LifecycleAuditPage:
        self._authorize(actor, project_id, _LIFECYCLE_READ_CAPABILITY)
        self._validate_limit(limit)
        anchor, direction = self._decode_cursor(cursor, kind="audit", project_id=project_id)
        items = self._repository.list_audit(
            project_id=project_id,
            anchor_audit_id=anchor,
            before=direction == "before",
            limit=limit + 1,
        )
        has_more = len(items) > limit
        visible = items[:limit]
        if direction == "before":
            visible = tuple(reversed(visible))
        return LifecycleAuditPage(
            project_id=project_id,
            items=visible,
            page_info=self._page_info(
                visible,
                has_next=cursor is not None if direction == "before" else has_more,
                has_previous=has_more if direction == "before" else cursor is not None,
                start_cursor_for=lambda item: self._encode_cursor(
                    kind="audit",
                    project_id=project_id,
                    value=item.audit_id,
                    direction="before",
                ),
                end_cursor_for=lambda item: self._encode_cursor(
                    kind="audit",
                    project_id=project_id,
                    value=item.audit_id,
                    direction="after",
                ),
            ),
        )

    def capacity_portfolio(
        self,
        *,
        project_ids: Sequence[str],
        actor: AuthContext,
    ) -> CapacityPortfolio:
        normalized = tuple(dict.fromkeys(project_id.strip() for project_id in project_ids))
        if (
            not normalized
            or len(normalized) > 100
            or any(not project_id for project_id in normalized)
        ):
            raise problem(
                status=422,
                code="CAPACITY_PROJECT_FILTER_INVALID",
                title="Capacity project filter is invalid",
                detail="Select between one and one hundred distinct projects.",
            )
        for project_id in normalized:
            self._authorize(actor, project_id, _CAPACITY_READ_CAPABILITY)

        try:
            original_context = current_request_context()
        except RuntimeError:
            original_context = None
        snapshots: list[CapacitySnapshot] = []
        try:
            for project_id in normalized:
                if original_context is not None:
                    select_request_scope(
                        project_id,
                        original_context.region_code,
                        organization_id=original_context.organization_id,
                    )
                snapshot_id = self._repository.latest_snapshot_id(project_id=project_id)
                if snapshot_id is None:
                    continue
                summary = self._repository.capacity_summary(
                    project_id=project_id, snapshot_id=snapshot_id
                )
                if summary is not None:
                    snapshots.append(summary)
                    continue
                facts = self._repository.inventory_facts(
                    project_id=project_id,
                    snapshot_id=snapshot_id,
                )
                if facts:
                    snapshots.append(
                        self._reconcile(
                            project_id=project_id,
                            snapshot_id=snapshot_id,
                            facts=facts,
                            duplicate_rows_ignored=(
                                self._repository.inventory_duplicate_rows_ignored(
                                    project_id=project_id,
                                    snapshot_id=snapshot_id,
                                )
                            ),
                        )
                    )
        finally:
            if original_context is not None and original_context.project_id is not None:
                select_request_scope(
                    original_context.project_id,
                    original_context.region_code,
                    organization_id=original_context.organization_id,
                )

        category_bytes = {category: 0 for category in BusinessCapacityCategory}
        category_objects = {category: 0 for category in BusinessCapacityCategory}
        items: list[ProjectCapacitySummary] = []
        for snapshot in snapshots:
            for category in snapshot.categories:
                category_bytes[category.category] += int(category.candidate_bytes)
                category_objects[category.category] += category.logical_object_count
            items.append(
                ProjectCapacitySummary(
                    project_id=snapshot.project_id,
                    snapshot_id=snapshot.snapshot_id,
                    observed_at=snapshot.observed_at,
                    physical_total_bytes=snapshot.physical_total_bytes,
                    candidate_business_total_bytes=snapshot.candidate_business_total_bytes,
                    categories=snapshot.categories,
                    balanced=snapshot.reconciliation.balanced,
                )
            )
        categories = tuple(
            CapacityCategoryTotal(
                category=category,
                candidate_bytes=str(category_bytes[category]),
                logical_object_count=category_objects[category],
            )
            for category in BusinessCapacityCategory
        )
        return CapacityPortfolio(
            project_ids=normalized,
            physical_total_bytes=str(sum(int(item.physical_total_bytes) for item in items)),
            candidate_business_total_bytes=str(
                sum(int(item.candidate_business_total_bytes) for item in items)
            ),
            categories=categories,
            items=tuple(items),
        )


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
        from .cache_lifecycle import CacheLifecycle
        from .retired_episode_cleanup import RetiredEpisodeCleanup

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
        from .cache_lifecycle import _owner_matches_scope
        from .local_cache import cleanup_cache_for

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

    @staticmethod
    def _growth(items: tuple[CapacityHistoryPoint, ...]) -> CapacityGrowth | None:
        if len(items) < 2:
            return None
        first, last = items[0], items[-1]
        elapsed_seconds = int((last.observed_at - first.observed_at).total_seconds())
        if elapsed_seconds <= 0:
            return None
        change = int(last.candidate_business_total_bytes) - int(
            first.candidate_business_total_bytes
        )
        magnitude = (abs(change) * 86_400) // elapsed_seconds
        per_day = magnitude if change >= 0 else -magnitude
        return CapacityGrowth(
            from_snapshot_id=first.snapshot_id,
            from_observed_at=first.observed_at,
            to_snapshot_id=last.snapshot_id,
            to_observed_at=last.observed_at,
            candidate_change_bytes=str(change),
            elapsed_seconds=elapsed_seconds,
            candidate_bytes_per_day=str(per_day),
        )

    def _change_policy(
        self,
        *,
        project_id: str,
        policy_id: str,
        actor: AuthContext,
        idempotency_key: str,
        request_id: str,
        action_name: str,
        payload: Any,
        if_match: str,
        transform: Callable[[LifecyclePolicy, ResourceVersion], LifecyclePolicy],
    ) -> PolicyMutationResult:
        self._authorize(actor, project_id, _LIFECYCLE_MANAGE_CAPABILITY)

        def change() -> LifecyclePolicy:
            current = self.get_policy(project_id=project_id, policy_id=policy_id, actor=actor)
            next_version = ResourceVersion(current.version).next(if_match)
            candidate = transform(current, next_version)
            if candidate is current:
                return current
            self._require_unique_name(candidate)
            if candidate.state is LifecyclePolicyState.ENABLED:
                self._require_no_enabled_conflict(candidate)
            audit_event = self._audit_event(
                policy=candidate,
                actor=actor,
                action=action_name,
                request_id=request_id,
                before=current,
                after=candidate,
            )
            saved = self._repository.save_policy(
                candidate,
                expected_version=current.version,
                audit_event=audit_event,
            )
            return saved

        outcome = self._idempotency.execute(
            scope=f"{action_name}:{project_id}:{policy_id}",
            key=idempotency_key,
            payload=payload,
            action=change,
        )
        return PolicyMutationResult(outcome.value, outcome.replayed)

    def _require_unique_name(self, candidate: LifecyclePolicy) -> None:
        if any(
            policy.policy_id != candidate.policy_id
            and policy.name.casefold() == candidate.name.casefold()
            for policy in self._repository.all_policies(project_id=candidate.project_id)
        ):
            raise problem(
                status=409,
                code="LIFECYCLE_POLICY_NAME_CONFLICT",
                title="Lifecycle policy name conflict",
                detail="Policy names must be unique within one project.",
            )

    def _require_no_enabled_conflict(self, candidate: LifecyclePolicy) -> None:
        conflict = next(
            (
                policy
                for policy in self._repository.all_policies(project_id=candidate.project_id)
                if policy.policy_id != candidate.policy_id
                and policy.state is LifecyclePolicyState.ENABLED
                and policy.business_category is candidate.business_category
                and policy.object_role is candidate.object_role
                and policy.priority == candidate.priority
                and (policy.action if policy.action.automatic_cache else None)
                == (candidate.action if candidate.action.automatic_cache else None)
            ),
            None,
        )
        if conflict is not None:
            raise problem(
                status=409,
                code="LIFECYCLE_POLICY_CONFLICT",
                title="Lifecycle policy conflict",
                detail="Another enabled policy has the same target and priority.",
                details={"conflicting_policy_id": conflict.policy_id},
            )

    def _audit_event(
        self,
        *,
        policy: LifecyclePolicy,
        actor: AuthContext,
        action: str,
        request_id: str,
        before: LifecyclePolicy | None,
        after: LifecyclePolicy | None,
    ) -> LifecycleAuditEvent:
        return LifecycleAuditEvent(
            audit_id=self._id_factory(),
            project_id=policy.project_id,
            policy_id=policy.policy_id,
            actor_id=actor.subject_id,
            action=action,
            before_digest=None
            if before is None
            else canonical_hash(before.model_dump(mode="json")),
            after_digest=None if after is None else canonical_hash(after.model_dump(mode="json")),
            request_id=request_id,
            details={
                "state": None if after is None else after.state.value,
                "version": None if after is None else after.version,
            },
            occurred_at=self._clock(),
        )

    @staticmethod
    def _authorize(
        actor: AuthContext,
        project_id: str,
        capability: str,
    ) -> None:
        organization_id: str
        region_code: str | None
        try:
            request_scope = current_request_context()
        except RuntimeError:
            matching_scopes = {
                (organization_id, region_code)
                for organization_id, scoped_project_id, region_code in (
                    actor.organization_scope_triples
                )
                if scoped_project_id == project_id
            }
            if len(matching_scopes) != 1:
                raise problem(
                    status=403,
                    code="ORGANIZATION_SCOPE_REQUIRED",
                    title="Organization scope required",
                    detail="Storage operations require one exact organization/project scope.",
                ) from None
            organization_id, region_code = next(iter(matching_scopes))
        else:
            if request_scope.project_id not in (None, project_id):
                raise problem(
                    status=403,
                    code="PROJECT_SCOPE_DENIED",
                    title="Project access denied",
                    detail="The selected request scope does not match this project.",
                )
            scoped_organization_id = request_scope.organization_id
            region_code = request_scope.region_code
            if scoped_organization_id is None:
                raise problem(
                    status=403,
                    code="ORGANIZATION_SCOPE_REQUIRED",
                    title="Organization scope required",
                    detail="Storage operations require an organization scope.",
                )
            organization_id = scoped_organization_id

        ScopeGuard.require(actor, project_id, region_code, organization_id)
        actor.require_capability(capability, project_id, organization_id)

    @staticmethod
    def _validate_limit(limit: int) -> None:
        if limit < 1 or limit > 100:
            raise problem(
                status=422,
                code="PAGE_LIMIT_INVALID",
                title="Page limit invalid",
                detail="limit must be between 1 and 100.",
            )

    def _encode_cursor(
        self,
        *,
        kind: str,
        project_id: str,
        value: str,
        direction: str,
        snapshot_id: str | None = None,
        filters: Mapping[str, str | None] | None = None,
    ) -> str:
        payload: dict[str, Any] = {
            "kind": kind,
            "project_id": project_id,
            "snapshot_id": snapshot_id,
            "value": value,
            "direction": direction,
        }
        if filters:
            active_filters = {k: v for k, v in filters.items() if v is not None}
            if active_filters:
                payload["filters"] = active_filters
        return self._cursor.encode(payload)

    def _decode_cursor(
        self,
        cursor: str | None,
        *,
        kind: str,
        project_id: str,
        snapshot_id: str | None = None,
        filters: Mapping[str, str | None] | None = None,
    ) -> tuple[str | None, str]:
        if cursor is None:
            return None, "after"
        payload = self._cursor.decode(cursor)
        expected_filters = {k: v for k, v in (filters or {}).items() if v is not None}
        actual_filters = payload.get("filters") or {}
        if (
            payload.get("kind") != kind
            or payload.get("project_id") != project_id
            or payload.get("snapshot_id") != snapshot_id
            or not isinstance(payload.get("value"), str)
            or payload.get("direction") not in {"after", "before"}
            or not isinstance(actual_filters, dict)
            or actual_filters != expected_filters
        ):
            raise problem(
                status=400,
                code="CURSOR_SCOPE_MISMATCH",
                title="Pagination cursor scope mismatch",
                detail="The cursor belongs to another resource or project scope.",
            )
        return str(payload["value"]), str(payload["direction"])

    @staticmethod
    def _page_info(
        items: Sequence[Any],
        *,
        has_next: bool,
        has_previous: bool,
        start_cursor_for: Callable[[Any], str],
        end_cursor_for: Callable[[Any], str],
    ) -> PageInfo:
        return PageInfo(
            has_next_page=has_next,
            has_previous_page=has_previous,
            start_cursor=None if not items else start_cursor_for(items[0]),
            end_cursor=None if not items else end_cursor_for(items[-1]),
        )

    @staticmethod
    def _reconcile(
        *,
        project_id: str,
        snapshot_id: str,
        facts: Sequence[CapacityInventoryFact],
        duplicate_rows_ignored: int | None = None,
    ) -> CapacitySnapshot:
        if not facts:
            raise problem(
                status=422,
                code="CAPACITY_SNAPSHOT_EMPTY",
                title="Capacity snapshot is empty",
                detail="At least one physical inventory fact is required.",
            )
        if any(fact.project_id != project_id or fact.snapshot_id != snapshot_id for fact in facts):
            raise problem(
                status=409,
                code="CAPACITY_SNAPSHOT_SCOPE_CONFLICT",
                title="Capacity snapshot scope conflict",
                detail="Every inventory fact must belong to the selected project and snapshot.",
            )

        unique_physical: dict[str, CapacityInventoryFact] = {}
        duplicate_rows = 0
        for fact in facts:
            existing = unique_physical.get(fact.physical_instance_id)
            if existing is None:
                unique_physical[fact.physical_instance_id] = fact
                continue
            if existing != fact:
                raise problem(
                    status=409,
                    code="CAPACITY_PHYSICAL_ID_CONFLICT",
                    title="Physical inventory identity conflict",
                    detail="One physical instance ID has inconsistent inventory facts.",
                    details={"physical_instance_id": fact.physical_instance_id},
                )
            duplicate_rows += 1

        if duplicate_rows_ignored is not None:
            duplicate_rows = duplicate_rows_ignored

        temporary = [
            fact
            for fact in unique_physical.values()
            if fact.disposition is InventoryDisposition.TEMPORARY
        ]
        business = [
            fact
            for fact in unique_physical.values()
            if fact.disposition is not InventoryDisposition.TEMPORARY
        ]
        logical_groups: dict[str, list[CapacityInventoryFact]] = {}
        for fact in business:
            assert fact.logical_object_id is not None
            logical_groups.setdefault(fact.logical_object_id, []).append(fact)

        canonical: list[CapacityInventoryFact] = []
        replica_instance_count = 0
        replica_overhead = 0
        for logical_id, group in logical_groups.items():
            categories = {fact.business_category for fact in group}
            sizes = {fact.physical_bytes for fact in group}
            if len(categories) != 1 or len(sizes) != 1:
                raise problem(
                    status=409,
                    code="CAPACITY_LOGICAL_OBJECT_CONFLICT",
                    title="Logical capacity identity conflict",
                    detail="Replicas of one logical object must agree on size and category.",
                    details={"logical_object_id": logical_id},
                )
            selected = min(
                group,
                key=lambda fact: (
                    fact.disposition is not InventoryDisposition.PRIMARY,
                    fact.physical_instance_id,
                ),
            )
            canonical.append(selected)
            extras = len(group) - 1
            replica_instance_count += extras
            replica_overhead += extras * int(selected.physical_bytes)

        category_totals = tuple(
            CapacityCategoryTotal(
                category=category,
                candidate_bytes=str(
                    sum(
                        int(fact.physical_bytes)
                        for fact in canonical
                        if fact.business_category is category
                    )
                ),
                logical_object_count=sum(
                    1 for fact in canonical if fact.business_category is category
                ),
            )
            for category in BusinessCapacityCategory
        )
        candidate_total = sum(int(fact.physical_bytes) for fact in canonical)
        temporary_bytes = sum(int(fact.physical_bytes) for fact in temporary)
        physical_total = sum(int(fact.physical_bytes) for fact in unique_physical.values())
        balanced = physical_total == candidate_total + replica_overhead + temporary_bytes
        observed_at = max(fact.observed_at for fact in unique_physical.values())
        return CapacitySnapshot(
            snapshot_id=snapshot_id,
            project_id=project_id,
            observed_at=observed_at,
            physical_total_bytes=str(physical_total),
            physical_instance_count=len(unique_physical),
            candidate_business_total_bytes=str(candidate_total),
            candidate_logical_object_count=len(canonical),
            categories=category_totals,
            reconciliation=CapacityReconciliation(
                replica_overhead_bytes=str(replica_overhead),
                replica_instance_count=replica_instance_count,
                temporary_bytes=str(temporary_bytes),
                temporary_instance_count=len(temporary),
                duplicate_inventory_rows_ignored=duplicate_rows,
                balanced=balanced,
            ),
        )
