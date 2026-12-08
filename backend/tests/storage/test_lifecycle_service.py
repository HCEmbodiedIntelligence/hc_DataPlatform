from __future__ import annotations

from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from hc_data_platform.core.errors import ProblemException
from hc_data_platform.security.auth import AuthContext
from hc_data_platform.storage.models import (
    BusinessCapacityCategory,
    CreateLifecyclePolicy,
    LifecyclePolicyAction,
    LifecyclePolicyState,
    ObjectRole,
    UpdateLifecyclePolicy,
)
from hc_data_platform.storage.repository import InMemoryStorageRepository
from hc_data_platform.storage.service import StorageGovernanceService

NOW = datetime(2026, 8, 17, 3, tzinfo=timezone.utc)


def operator(project_id: str = "project-a") -> AuthContext:
    capabilities = {
        "storage.lifecycle.read",
        "storage.lifecycle.manage",
        "storage.lifecycle.execute",
        "storage.lifecycle.approve",
    }
    return AuthContext(
        subject_id="storage-worker-admin",
        capabilities=frozenset(capabilities),
        project_ids=frozenset({project_id}),
        region_codes=frozenset(),
        service_identity=True,
        scope_pairs=frozenset({(project_id, None)}),
        organization_ids=frozenset({"organization-a"}),
        organization_scope_triples=frozenset({("organization-a", project_id, None)}),
        organization_scoped_capabilities=frozenset(
            ("organization-a", project_id, capability) for capability in capabilities
        ),
    )


def capability_actor(*capabilities: str, project_id: str = "project-a") -> AuthContext:
    return AuthContext(
        subject_id="storage-capability-actor",
        organization_ids=frozenset({"organization-a"}),
        project_ids=frozenset({project_id}),
        region_codes=frozenset(),
        capabilities=frozenset(capabilities),
        scope_pairs=frozenset({(project_id, None)}),
        organization_scope_triples=frozenset({("organization-a", project_id, None)}),
        organization_scoped_capabilities=frozenset(
            ("organization-a", project_id, capability) for capability in capabilities
        ),
    )


def command(
    *,
    name: str = "待标注保留复核",
    category: BusinessCapacityCategory = BusinessCapacityCategory.PENDING_ANNOTATION,
    role: ObjectRole = ObjectRole.OTHER,
    action: LifecyclePolicyAction = LifecyclePolicyAction.REVIEW_EXPIRATION,
    priority: int = 100,
) -> CreateLifecyclePolicy:
    return CreateLifecyclePolicy(
        name=name,
        business_category=category,
        object_role=role,
        action=action,
        minimum_age_days=30,
        priority=priority,
    )


def service() -> StorageGovernanceService:
    ids = iter(f"id-{index:03d}" for index in range(100))
    return StorageGovernanceService(
        InMemoryStorageRepository(),
        cursor_secret="test-secret",
        clock=lambda: NOW,
        id_factory=lambda: next(ids),
    )


def test_policy_crud_enable_pause_audit_and_idempotency() -> None:
    target = service()
    actor = operator()
    created = target.create_policy(
        project_id="project-a",
        command=command(),
        actor=actor,
        idempotency_key="create-1",
        request_id="request-create",
    )
    replay = target.create_policy(
        project_id="project-a",
        command=command(),
        actor=actor,
        idempotency_key="create-1",
        request_id="request-create-retry",
    )
    assert replay.replayed is True
    assert replay.policy == created.policy
    assert created.policy is not None

    updated = target.update_policy(
        project_id="project-a",
        policy_id=created.policy.policy_id,
        command=UpdateLifecyclePolicy(
            **{
                **command().model_dump(),
                "name": "待标注保留复核（更新）",
                "minimum_age_days": 45,
            }
        ),
        actor=actor,
        if_match=created.policy.etag,
        idempotency_key="update-1",
        request_id="request-update",
    )
    assert updated.policy is not None
    assert updated.policy.version == 2

    enabled = target.enable_policy(
        project_id="project-a",
        policy_id=created.policy.policy_id,
        actor=actor,
        if_match=updated.policy.etag,
        idempotency_key="enable-1",
        request_id="request-enable",
    )
    assert enabled.policy is not None
    assert enabled.policy.state is LifecyclePolicyState.ENABLED

    with pytest.raises(ProblemException) as cannot_delete:
        target.delete_policy(
            project_id="project-a",
            policy_id=created.policy.policy_id,
            actor=actor,
            if_match=enabled.policy.etag,
            idempotency_key="delete-enabled",
            request_id="request-delete",
        )
    assert cannot_delete.value.problem.code == "LIFECYCLE_POLICY_ENABLED"

    paused = target.pause_policy(
        project_id="project-a",
        policy_id=created.policy.policy_id,
        actor=actor,
        if_match=enabled.policy.etag,
        idempotency_key="pause-1",
        request_id="request-pause",
    )
    assert paused.policy is not None
    assert paused.policy.state is LifecyclePolicyState.PAUSED
    target.delete_policy(
        project_id="project-a",
        policy_id=created.policy.policy_id,
        actor=actor,
        if_match=paused.policy.etag,
        idempotency_key="delete-paused",
        request_id="request-delete",
    )

    audit = target.list_audit(project_id="project-a", actor=actor, limit=2)
    assert len(audit.items) == 2
    assert audit.page_info.has_next_page is True
    next_audit = target.list_audit(
        project_id="project-a",
        actor=actor,
        cursor=audit.page_info.end_cursor,
        limit=10,
    )
    assert len(next_audit.items) == 3
    assert [item.action for item in (*audit.items, *next_audit.items)] == [
        "storage.lifecycle_policy.created",
        "storage.lifecycle_policy.updated",
        "storage.lifecycle_policy.enabled",
        "storage.lifecycle_policy.paused",
        "storage.lifecycle_policy.deleted",
    ]
    previous_audit = target.list_audit(
        project_id="project-a",
        actor=actor,
        cursor=next_audit.page_info.start_cursor,
        limit=2,
    )
    assert previous_audit.items == audit.items


def test_policy_conflict_etag_scope_and_protected_target_negative_cases() -> None:
    target = service()
    actor = operator()
    first = target.create_policy(
        project_id="project-a",
        command=command(name="策略一"),
        actor=actor,
        idempotency_key="create-first",
        request_id="request-first",
    ).policy
    second = target.create_policy(
        project_id="project-a",
        command=command(name="策略二"),
        actor=actor,
        idempotency_key="create-second",
        request_id="request-second",
    ).policy
    assert first is not None and second is not None
    target.enable_policy(
        project_id="project-a",
        policy_id=first.policy_id,
        actor=actor,
        if_match=first.etag,
        idempotency_key="enable-first",
        request_id="request-enable-first",
    )
    with pytest.raises(ProblemException) as conflict:
        target.enable_policy(
            project_id="project-a",
            policy_id=second.policy_id,
            actor=actor,
            if_match=second.etag,
            idempotency_key="enable-second",
            request_id="request-enable-second",
        )
    assert conflict.value.problem.code == "LIFECYCLE_POLICY_CONFLICT"

    with pytest.raises(ProblemException) as stale:
        target.update_policy(
            project_id="project-a",
            policy_id=first.policy_id,
            command=UpdateLifecyclePolicy(**command(name="旧更新").model_dump()),
            actor=actor,
            if_match=first.etag,
            idempotency_key="stale-update",
            request_id="request-stale",
        )
    assert stale.value.problem.code == "ETAG_MISMATCH"

    with pytest.raises(ProblemException) as scope_denied:
        target.list_policies(project_id="project-a", actor=operator("project-b"))
    assert scope_denied.value.problem.code == "ORGANIZATION_SCOPE_REQUIRED"

    with pytest.raises(ValidationError):
        command(
            name="非法 Raw 清理",
            category=BusinessCapacityCategory.RAW,
            role=ObjectRole.RAW,
            action=LifecyclePolicyAction.CLEAN_REBUILDABLE_CACHE,
        )


def test_lifecycle_requires_precise_read_and_manage_capabilities() -> None:
    target = service()
    manager = capability_actor("storage.lifecycle.manage")
    created = target.create_policy(
        project_id="project-a",
        command=command(),
        actor=manager,
        idempotency_key="capability-create",
        request_id="capability-create",
    )
    assert created.policy is not None

    readable = target.list_policies(
        project_id="project-a",
        actor=capability_actor("storage.lifecycle.read"),
    )
    assert [item.policy_id for item in readable.items] == [created.policy.policy_id]

    with pytest.raises(ProblemException) as read_denied:
        target.list_policies(
            project_id="project-a",
            actor=capability_actor("storage.overview.read"),
        )
    assert read_denied.value.problem.code == "CAPABILITY_REQUIRED"

    with pytest.raises(ProblemException) as manage_denied:
        target.create_policy(
            project_id="project-a",
            command=command(name="只读不能新建"),
            actor=capability_actor("storage.lifecycle.read"),
            idempotency_key="capability-read-only",
            request_id="capability-read-only",
        )
    assert manage_denied.value.problem.code == "CAPABILITY_REQUIRED"


def test_list_policies_supports_server_side_filters_and_cursor_binding() -> None:
    target = service()
    actor = operator()
    first = target.create_policy(
        project_id="project-a",
        command=command(
            name="Alpha Cache Cleanup",
            category=BusinessCapacityCategory.PENDING_ANNOTATION,
            role=ObjectRole.REBUILDABLE_DERIVATIVE,
            action=LifecyclePolicyAction.CLEAN_REBUILDABLE_CACHE,
            priority=10,
        ),
        actor=actor,
        idempotency_key="filter-create-1",
        request_id="filter-create-1",
    ).policy
    second = target.create_policy(
        project_id="project-a",
        command=command(
            name="Beta Raw Review",
            category=BusinessCapacityCategory.RAW,
            role=ObjectRole.RAW,
            action=LifecyclePolicyAction.REVIEW_EXPIRATION,
            priority=20,
        ),
        actor=actor,
        idempotency_key="filter-create-2",
        request_id="filter-create-2",
    ).policy
    third = target.create_policy(
        project_id="project-a",
        command=command(
            name="Alpha Derivative Review",
            category=BusinessCapacityCategory.PENDING_ANNOTATION,
            role=ObjectRole.REBUILDABLE_DERIVATIVE,
            action=LifecyclePolicyAction.REVIEW_EXPIRATION,
            priority=30,
        ),
        actor=actor,
        idempotency_key="filter-create-3",
        request_id="filter-create-3",
    ).policy
    assert first is not None and second is not None and third is not None
    target.enable_policy(
        project_id="project-a",
        policy_id=first.policy_id,
        actor=actor,
        if_match=first.etag,
        idempotency_key="filter-enable-1",
        request_id="filter-enable-1",
    )

    by_name = target.list_policies(project_id="project-a", actor=actor, q="alpha")
    assert {item.policy_id for item in by_name.items} == {first.policy_id, third.policy_id}

    by_id = target.list_policies(project_id="project-a", actor=actor, q=second.policy_id.upper())
    assert [item.policy_id for item in by_id.items] == [second.policy_id]

    by_state_and_role = target.list_policies(
        project_id="project-a",
        actor=actor,
        state=LifecyclePolicyState.DRAFT,
        object_role=ObjectRole.REBUILDABLE_DERIVATIVE,
    )
    assert [item.policy_id for item in by_state_and_role.items] == [third.policy_id]

    page_1 = target.list_policies(project_id="project-a", actor=actor, q="alpha", limit=1)
    assert len(page_1.items) == 1
    assert page_1.page_info.has_next_page is True
    assert page_1.page_info.end_cursor is not None

    page_2 = target.list_policies(
        project_id="project-a",
        actor=actor,
        q="alpha",
        limit=1,
        cursor=page_1.page_info.end_cursor,
    )
    assert len(page_2.items) == 1
    assert {page_1.items[0].policy_id, page_2.items[0].policy_id} == {
        first.policy_id,
        third.policy_id,
    }

    with pytest.raises(ProblemException) as mismatch:
        target.list_policies(
            project_id="project-a",
            actor=actor,
            q="beta",
            limit=1,
            cursor=page_1.page_info.end_cursor,
        )
    assert mismatch.value.problem.code == "CURSOR_SCOPE_MISMATCH"


def test_preview_and_run_cache_cleanup_records_audit_and_invalidates_usage() -> None:
    from hc_data_platform.platform_ops.maintenance import InMemoryMaintenanceWriteGate
    from hc_data_platform.storage.models import CacheCleanupRunResponse

    class DummyUsageReader:
        def __init__(self) -> None:
            self.invalidated: list[str] = []

        def invalidate(self, project_id: str) -> None:
            self.invalidated.append(project_id)

    repo = InMemoryStorageRepository()
    usage_reader = DummyUsageReader()
    gate = InMemoryMaintenanceWriteGate()
    called_runner: list[str] = []

    def fake_runner(project_id: str) -> CacheCleanupRunResponse:
        called_runner.append(project_id)
        return CacheCleanupRunResponse(
            project_id=project_id,
            executed_at=NOW,
            reclaimed_bytes=4096,
            deleted_objects=3,
            retired_episodes_cleaned=2,
            audit_events_recorded=2,
            duration_ms=12,
            summary="已清理 3 个缓存对象（释放 4096 字节），回收 2 条退役片段。",
        )

    target = StorageGovernanceService(
        repo,
        cursor_secret="test-secret",
        clock=lambda: NOW,
        task_usage_reader=usage_reader,  # type: ignore[arg-type]
        cache_cleanup_runner=fake_runner,
        maintenance_gate=gate,
    )
    actor = operator()

    preview = target.preview_cache_cleanup(project_id="project-a", actor=actor)
    assert preview.project_id == "project-a"
    assert [item.category for item in preview.categories] == [
        "qc_failed",
        "retired_episodes",
        "preview_and_deliveries",
        "processing",
        "superseded_batches",
    ]

    result = target.run_cache_cleanup(
        project_id="project-a",
        actor=actor,
        request_id="req-cleanup-1",
    )
    assert result.reclaimed_bytes == 4096
    assert result.deleted_objects == 3
    assert result.retired_episodes_cleaned == 2
    assert called_runner == ["project-a"]
    assert usage_reader.invalidated == ["project-a"]

    audit = target.list_audit(project_id="project-a", actor=actor)
    assert any(event.action == "storage.cache_cleanup.manual_run" for event in audit.items)


def test_run_cache_cleanup_blocked_during_platform_maintenance() -> None:
    from hc_data_platform.core.config import get_settings
    from hc_data_platform.platform_ops.maintenance import InMemoryMaintenanceWriteGate

    gate = InMemoryMaintenanceWriteGate()
    gate.set_mode(get_settings().platform_environment_id, "READ_ONLY_MAINTENANCE")
    runner_called = False

    def fake_runner(_project_id: str):  # type: ignore[no-untyped-def]
        nonlocal runner_called
        runner_called = True
        raise AssertionError("runner must not be called during maintenance")

    target = StorageGovernanceService(
        InMemoryStorageRepository(),
        cursor_secret="test-secret",
        clock=lambda: NOW,
        cache_cleanup_runner=fake_runner,
        maintenance_gate=gate,
    )
    with pytest.raises(ProblemException) as exc:
        target.run_cache_cleanup(
            project_id="project-a",
            actor=operator(),
            request_id="req-cleanup-maint",
        )
    assert exc.value.problem.status == 503
    assert exc.value.problem.code == "PLATFORM_MAINTENANCE"
    assert runner_called is False
