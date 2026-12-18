from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Protocol
from uuid import uuid4

from hc_data_platform.core.context import current_request_context
from hc_data_platform.core.errors import problem
from hc_data_platform.core.pagination import CursorCodec, PageInfo
from hc_data_platform.platform_ops.maintenance import (
    MaintenanceWriteGate,
)
from hc_data_platform.security.audit import canonical_hash
from hc_data_platform.security.auth import AuthContext
from hc_data_platform.security.idempotency import (
    IdempotencyStore,
    InMemoryIdempotencyStore,
)
from hc_data_platform.security.scope import ScopeGuard
from hc_data_platform.security.versioning import ResourceVersion

from .catalog.portfolio import _StoragePortfolioMixin
from .cleanup.governance_cleanup import _StorageCleanupMixin
from .models import (
    CacheCleanupPreview,
    CacheCleanupRunResponse,
    CapacityHistoryPoint,
    CapacityInventoryFact,
    CapacitySnapshot,
    CreateLifecyclePolicy,
    LifecycleAuditEvent,
    LifecycleAuditPage,
    LifecyclePolicy,
    LifecyclePolicyPage,
    LifecyclePolicyState,
    ObjectRole,
    PersistentExportItem,
    UpdateLifecyclePolicy,
)
from .repository import InMemoryStorageRepository, _not_found

if TYPE_CHECKING:
    from .task_usage import TaskStorageUsageReader

Clock = Callable[[], datetime]

_CAPACITY_READ_CAPABILITY = "storage.overview.read"
_LIFECYCLE_READ_CAPABILITY = "storage.lifecycle.read"
_LIFECYCLE_MANAGE_CAPABILITY = "storage.lifecycle.manage"

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PolicyMutationResult:
    policy: LifecyclePolicy | None
    replayed: bool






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





class StorageGovernanceService(_StoragePortfolioMixin, _StorageCleanupMixin):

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

    @classmethod
    def in_memory(cls) -> StorageGovernanceService:
        return cls(InMemoryStorageRepository())

    @property
    def repository(self) -> StorageRepository:
        return self._repository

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
