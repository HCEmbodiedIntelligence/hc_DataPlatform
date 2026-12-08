from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from hc_data_platform.audit_projection.repository import (
    AuditEventRecord,
    AuditQueryFilters,
    InMemoryAuditProjectionRepository,
    PostgresAuditProjectionRepository,
)
from hc_data_platform.audit_projection.router import configure_audit_projection, router
from hc_data_platform.audit_projection.service import AuditProjectionService
from hc_data_platform.core.errors import ProblemException
from hc_data_platform.security.auth import AuthContext

ORGANIZATION_ID = "org-p19"
OTHER_ORGANIZATION_ID = "org-p19-other"
PROJECT_ID = "project-p19"
FOREIGN_PROJECT_ID = "project-p19-foreign"
REGION_CODE = "region-p19"
NOW = datetime(2026, 8, 20, 12, tzinfo=timezone.utc)


def _events() -> tuple[AuditEventRecord, ...]:
    return (
        AuditEventRecord(
            audit_id="audit-p19-03",
            organization_id=ORGANIZATION_ID,
            project_id=PROJECT_ID,
            region_code=REGION_CODE,
            actor_id="actor-p19",
            action="cleaning.draft.updated",
            resource_type="CLEANING_DRAFT",
            resource_id="draft-p19",
            request_id="request-p19-03",
            before_hash="a" * 64,
            after_hash="b" * 64,
            occurred_at=NOW - timedelta(minutes=1),
        ),
        AuditEventRecord(
            audit_id="audit-p19-02",
            organization_id=ORGANIZATION_ID,
            project_id=PROJECT_ID,
            region_code=REGION_CODE,
            actor_id="actor-p19",
            action="access.grant.revoked",
            resource_type="ACCESS_GRANT",
            resource_id="grant-p19",
            request_id="request-p19-02",
            before_hash=None,
            after_hash=None,
            occurred_at=NOW - timedelta(minutes=2),
        ),
        AuditEventRecord(
            audit_id="audit-p19-01",
            organization_id=ORGANIZATION_ID,
            project_id=PROJECT_ID,
            region_code=REGION_CODE,
            actor_id="actor-p19-other",
            action="manual_issue.created",
            resource_type="MANUAL_ISSUE",
            resource_id="issue-p19",
            request_id="request-p19-01",
            before_hash=None,
            after_hash=None,
            occurred_at=NOW - timedelta(minutes=3),
        ),
        AuditEventRecord(
            audit_id="audit-p19-foreign",
            organization_id=ORGANIZATION_ID,
            project_id=FOREIGN_PROJECT_ID,
            region_code=REGION_CODE,
            actor_id="actor-p19-foreign",
            action="access.grant.created",
            resource_type="ACCESS_GRANT",
            resource_id="grant-p19-foreign",
            request_id="request-p19-foreign",
            before_hash=None,
            after_hash=None,
            occurred_at=NOW - timedelta(minutes=1),
        ),
    )


def _service() -> AuditProjectionService:
    return AuditProjectionService(
        InMemoryAuditProjectionRepository(_events()),
        cursor_secret="p19-api-test-cursor-secret",
        clock=lambda: NOW,
    )


def _auth(*, audit: bool = True, access: bool = False, revision: int = 3) -> AuthContext:
    capabilities = {"audit.read"} if audit else set()
    if access:
        capabilities.add("access.read")
    return AuthContext(
        subject_id="actor-p19-reader",
        organization_ids=frozenset({ORGANIZATION_ID}),
        project_ids=frozenset({PROJECT_ID}),
        region_codes=frozenset({REGION_CODE}),
        capability_revision=revision,
        scope_pairs=frozenset({(PROJECT_ID, REGION_CODE)}),
        scoped_capabilities=frozenset((PROJECT_ID, capability) for capability in capabilities),
        organization_scope_triples=frozenset({(ORGANIZATION_ID, PROJECT_ID, REGION_CODE)}),
        organization_scoped_capabilities=frozenset(
            (ORGANIZATION_ID, PROJECT_ID, capability) for capability in capabilities
        ),
    )


def _app(current: dict[str, AuthContext | None]) -> FastAPI:
    app = FastAPI()

    @app.exception_handler(ProblemException)
    async def handle_problem(_request: Request, exc: ProblemException) -> JSONResponse:
        return JSONResponse(exc.problem.model_dump(mode="json"), status_code=exc.problem.status)

    @app.middleware("http")
    async def install_auth(request: Request, call_next: Any) -> Any:
        request.state.auth_context = current["value"]
        request.state.request_id = "request-p19-router"
        return await call_next(request)

    app.include_router(router)
    return app


def _headers(**extra: str) -> dict[str, str]:
    return {
        "Authorization": "Bearer test",
        "X-Organization-Id": ORGANIZATION_ID,
        "X-Project-Id": PROJECT_ID,
        "X-Region-Code": REGION_CODE,
        **extra,
    }


def _params(**extra: str | int) -> dict[str, str | int]:
    return {
        "occurred_from": (NOW - timedelta(days=1)).isoformat(),
        "occurred_to": NOW.isoformat(),
        **extra,
    }


def test_p19_routes_are_real_read_projection_with_server_redaction_and_stable_cursors() -> None:
    configure_audit_projection(_service())
    current: dict[str, AuthContext | None] = {"value": _auth()}
    client = TestClient(_app(current))
    root = f"/api/v1/projects/{PROJECT_ID}/audit"

    bootstrap = client.get(f"{root}/bootstrap", headers=_headers(), params=_params())
    assert bootstrap.status_code == 200
    assert bootstrap.headers["cache-control"] == "private, no-store"
    assert bootstrap.json()["data"]["metrics"] == {
        "today": "3",
        "high_risk": "1",
        "failed": "0",
        "active_actors": "2",
    }
    assert bootstrap.json()["data"]["integrity"] == "PASSED"

    integrity = client.get(f"{root}/integrity", headers=_headers())
    assert integrity.status_code == 200
    assert integrity.headers["cache-control"] == "private, no-store"
    assert integrity.json()["data"] == {
        "status": "PASSED",
        "version": "core-audit-integrity-chain-v1",
        "checked_at": NOW.isoformat().replace("+00:00", "Z"),
        "checked_event_count": 3,
        "checked_chain_count": 1,
        "verified_through": (NOW - timedelta(minutes=1)).isoformat().replace("+00:00", "Z"),
    }

    facets = client.get(f"{root}/events/facets", headers=_headers(), params=_params())
    assert facets.status_code == 200
    assert facets.json()["data"]["actor_ids"] == []
    assert facets.json()["data"]["event_names"] == [
        "access.grant.revoked",
        "cleaning.draft.updated",
        "manual_issue.created",
    ]

    first = client.get(f"{root}/events", headers=_headers(), params=_params(limit=20))
    assert first.status_code == 200
    payload = first.json()
    assert [item["event_id"] for item in payload["items"]] == [
        "audit-p19-03",
        "audit-p19-02",
        "audit-p19-01",
    ]
    event = payload["items"][0]
    assert event["actor"] == {
        "type": "USER",
        "principal_id": None,
        "display_name": "已脱敏主体",
        "role_ids": [],
        "delegated_by_principal_id": None,
    }
    assert event["change"] is None
    assert event["integrity"]["record_digest"] is None
    assert event["request"]["ip_address"] is None
    assert "aaaaaaaa" not in str(payload)
    assert "bbbbbbbb" not in str(payload)

    detail = client.get(f"{root}/events/audit-p19-03", headers=_headers())
    assert detail.status_code == 200
    assert detail.headers["cache-control"] == "private, no-store"
    assert detail.json()["data"]["event_id"] == "audit-p19-03"

    # List ordering remains deterministic on a shared timestamp and the cursor
    # token is bound to this exact request window.
    limited = client.get(f"{root}/events", headers=_headers(), params=_params(limit=20))
    cursor = limited.json()["page_info"]["end_cursor"]
    mismatched = client.get(
        f"{root}/events",
        headers=_headers(),
        params=_params(after=cursor, event_name="manual_issue.created"),
    )
    assert mismatched.status_code == 400
    assert mismatched.json()["code"] == "INVALID_CURSOR"


def test_p19_actor_identity_capability_is_bound_to_the_exact_organization() -> None:
    service = _service()
    auth = AuthContext(
        subject_id="actor-p19-cross-organization-reader",
        organization_ids=frozenset({ORGANIZATION_ID, OTHER_ORGANIZATION_ID}),
        project_ids=frozenset({PROJECT_ID}),
        region_codes=frozenset({REGION_CODE}),
        scope_pairs=frozenset({(PROJECT_ID, REGION_CODE)}),
        scoped_capabilities=frozenset({(PROJECT_ID, "audit.read"), (PROJECT_ID, "access.read")}),
        organization_scope_triples=frozenset(
            {
                (ORGANIZATION_ID, PROJECT_ID, REGION_CODE),
                (OTHER_ORGANIZATION_ID, PROJECT_ID, REGION_CODE),
            }
        ),
        organization_scoped_capabilities=frozenset(
            {
                (ORGANIZATION_ID, PROJECT_ID, "audit.read"),
                (OTHER_ORGANIZATION_ID, PROJECT_ID, "access.read"),
            }
        ),
    )
    filters = AuditQueryFilters(NOW - timedelta(days=1), NOW)

    page = service.list_events(
        auth=auth,
        organization_id=ORGANIZATION_ID,
        project_id=PROJECT_ID,
        region_code=REGION_CODE,
        filters=filters,
        after=None,
        before=None,
        limit=20,
        request_id="request-p19-exact-organization-capability",
    )
    facets = service.facets(
        auth=auth,
        organization_id=ORGANIZATION_ID,
        project_id=PROJECT_ID,
        region_code=REGION_CODE,
        filters=filters,
        request_id="request-p19-exact-organization-capability",
    )

    assert page.items
    assert all(item.actor.principal_id is None for item in page.items)
    assert facets.data.actor_ids == ()


def test_p19_cursor_pagination_authorization_and_scope_fail_closed() -> None:
    configure_audit_projection(_service())
    current: dict[str, AuthContext | None] = {"value": _auth(access=True)}
    client = TestClient(_app(current))
    root = f"/api/v1/projects/{PROJECT_ID}/audit"

    first = client.get(f"{root}/events", headers=_headers(), params=_params(limit=20))
    assert first.status_code == 200
    assert first.json()["items"][0]["actor"]["principal_id"] == "actor-p19"
    cursor = first.json()["page_info"]["end_cursor"]

    current["value"] = _auth(access=True, revision=4)
    authorization_changed = client.get(
        f"{root}/events", headers=_headers(), params=_params(after=cursor)
    )
    assert authorization_changed.status_code == 409
    assert authorization_changed.json()["code"] == "AUDIT_CURSOR_AUTH_CHANGED"

    current["value"] = _auth(audit=False)
    forbidden = client.get(f"{root}/events", headers=_headers(), params=_params())
    assert forbidden.status_code == 403
    assert forbidden.json()["code"] == "CAPABILITY_REQUIRED"

    current["value"] = _auth()
    foreign = client.get(
        f"/api/v1/projects/{FOREIGN_PROJECT_ID}/audit/events",
        headers={**_headers(), "X-Project-Id": FOREIGN_PROJECT_ID},
        params=_params(),
    )
    assert foreign.status_code == 403
    assert foreign.json()["code"] == "ORGANIZATION_SCOPE_DENIED"

    mismatched_region = client.get(
        f"{root}/events",
        headers=_headers(),
        params=[
            ("occurred_from", (NOW - timedelta(days=1)).isoformat()),
            ("occurred_to", NOW.isoformat()),
            ("region_code", "region-other"),
        ],
    )
    assert mismatched_region.status_code == 422
    assert mismatched_region.json()["code"] == "AUDIT_REGION_FILTER_MISMATCH"


def test_p19_service_rejects_expired_cursor_and_invalid_window() -> None:
    service = _service()
    auth = _auth()
    filters = AuditQueryFilters(NOW - timedelta(days=1), NOW)
    page = service.list_events(
        auth=auth,
        organization_id=ORGANIZATION_ID,
        project_id=PROJECT_ID,
        region_code=REGION_CODE,
        filters=filters,
        after=None,
        before=None,
        limit=20,
        request_id="request-p19-service",
    )
    cursor = page.page_info.end_cursor
    assert cursor is not None
    later = AuditProjectionService(
        InMemoryAuditProjectionRepository(_events()),
        cursor_secret="p19-api-test-cursor-secret",
        clock=lambda: NOW + timedelta(minutes=16),
    )
    with pytest.raises(ProblemException) as expired:
        later.list_events(
            auth=auth,
            organization_id=ORGANIZATION_ID,
            project_id=PROJECT_ID,
            region_code=REGION_CODE,
            filters=filters,
            after=cursor,
            before=None,
            limit=20,
            request_id="request-p19-service",
        )
    assert expired.value.problem.status == 410
    assert expired.value.problem.code == "AUDIT_CURSOR_EXPIRED"

    with pytest.raises(ProblemException) as too_large:
        service.list_events(
            auth=auth,
            organization_id=ORGANIZATION_ID,
            project_id=PROJECT_ID,
            region_code=REGION_CODE,
            filters=AuditQueryFilters(NOW - timedelta(days=32), NOW),
            after=None,
            before=None,
            limit=20,
            request_id="request-p19-service",
        )
    assert too_large.value.problem.code == "AUDIT_TIME_RANGE_TOO_LARGE"


def test_p19_integrity_failure_is_visible_only_as_safe_aggregate() -> None:
    service = AuditProjectionService(
        InMemoryAuditProjectionRepository(_events(), integrity_status="FAILED"),
        cursor_secret="p19-api-test-cursor-secret",
        clock=lambda: NOW,
    )
    result = service.integrity(
        auth=_auth(),
        organization_id=ORGANIZATION_ID,
        project_id=PROJECT_ID,
        region_code=REGION_CODE,
        request_id="request-p19-integrity-failure",
    )

    assert result.data.status == "FAILED"
    assert result.data.checked_event_count == 3
    assert result.data.checked_chain_count == 1
    assert result.data.verified_through == NOW - timedelta(minutes=1)


class _RecordingCursor:
    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.description: list[tuple[str]] | None = None
        self._rows: list[tuple[object, ...]] = []
        self.closed = False

    def execute(self, query: str, params: Any = None) -> None:
        columns, rows = self._handler(query, params)
        self.description = None if columns is None else [(col,) for col in columns]
        self._rows = list(rows)

    def fetchone(self) -> object | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[tuple[object, ...]]:
        return list(self._rows)

    def close(self) -> None:
        self.closed = True


class _RecordingConnection:
    def __init__(self, handler: Any, *, autocommit: bool = False) -> None:
        self._handler = handler
        self.autocommit = autocommit
        self.rolled_back = False
        self.closed = False

    def cursor(self) -> _RecordingCursor:
        return _RecordingCursor(self._handler)

    def rollback(self) -> None:
        self.rolled_back = True

    def close(self) -> None:
        self.closed = True


@pytest.mark.parametrize(
    ("initial_tz", "mismatch_by_tz", "expected_switches", "expected_status"),
    [
        (
            "Asia/Shanghai",
            {
                "Asia/Shanghai": ["00000000-0000-4000-8000-000000000001"],
                "UTC": [],
            },
            ["SET LOCAL TIME ZONE 'UTC'"],
            "PASSED",
        ),
        (
            "UTC",
            {
                "UTC": ["00000000-0000-4000-8000-000000000002"],
                "Asia/Shanghai": [],
            },
            ["SET LOCAL TIME ZONE 'Asia/Shanghai'"],
            "PASSED",
        ),
        (
            "Asia/Shanghai",
            {
                "Asia/Shanghai": ["00000000-0000-4000-8000-000000000003"],
                "UTC": ["00000000-0000-4000-8000-000000000003"],
            },
            ["SET LOCAL TIME ZONE 'UTC'"],
            "FAILED",
        ),
    ],
)
def test_p19_postgres_integrity_verifies_cross_timezone_hashes_and_rejects_tampering(
    initial_tz: str,
    mismatch_by_tz: dict[str, list[str]],
    expected_switches: list[str],
    expected_status: str,
) -> None:
    executed: list[tuple[str, Any]] = []
    state = {"tz": initial_tz}
    connections: list[_RecordingConnection] = []

    def handler(query: str, params: Any) -> tuple[list[str] | None, list[tuple[object, ...]]]:
        normalized = " ".join(query.split())
        executed.append((normalized, params))
        if normalized == "SET LOCAL TIME ZONE 'UTC'":
            state["tz"] = "UTC"
            return None, []
        if normalized == "SET LOCAL TIME ZONE 'Asia/Shanghai'":
            state["tz"] = "Asia/Shanghai"
            return None, []
        if normalized.startswith("SELECT set_config('TimeZone'"):
            state["tz"] = str(params[0])
            return None, []
        if "FROM event_check" in normalized:
            return (
                [
                    "checked_event_count",
                    "checked_chain_count",
                    "verified_through",
                    "structure_verified",
                    "mismatch_ids",
                    "session_timezone",
                ],
                [(10, 1, NOW, True, mismatch_by_tz[state["tz"]], initial_tz)],
            )
        assert "audit.audit_id = ANY(%s::uuid[])" in normalized
        failing = [(audit_id,) for audit_id in mismatch_by_tz[state["tz"]]]
        return (["audit_id"], failing)

    def factory() -> _RecordingConnection:
        conn = _RecordingConnection(handler)
        connections.append(conn)
        return conn

    summary = PostgresAuditProjectionRepository(factory).integrity(
        organization_id=ORGANIZATION_ID,
        project_id=PROJECT_ID,
        region_code=REGION_CODE,
    )

    assert summary.status == expected_status
    assert summary.checked_event_count == 10
    assert summary.checked_chain_count == 1
    assert summary.verified_through == NOW
    switches = [q for q, _ in executed if q.startswith("SET LOCAL TIME ZONE")]
    assert switches == expected_switches
    assert any(q.startswith("SELECT set_config('TimeZone'") for q, _ in executed)
    assert state["tz"] == initial_tz
    assert connections[0].rolled_back is True
    assert connections[0].closed is True


def test_p19_postgres_integrity_fails_fast_when_structure_or_head_is_broken() -> None:
    queries: list[str] = []

    def handler(query: str, _params: Any) -> tuple[list[str], list[tuple[object, ...]]]:
        queries.append(" ".join(query.split()))
        return (
            [
                "checked_event_count",
                "checked_chain_count",
                "verified_through",
                "structure_verified",
                "mismatch_ids",
                "session_timezone",
            ],
            [(5, 1, NOW, False, ["00000000-0000-4000-8000-000000000099"], "Asia/Shanghai")],
        )

    summary = PostgresAuditProjectionRepository(
        lambda: _RecordingConnection(handler)
    ).integrity(
        organization_id=ORGANIZATION_ID,
        project_id=PROJECT_ID,
        region_code=REGION_CODE,
    )

    assert summary.status == "FAILED"
    assert len(queries) == 1


def test_p19_postgres_redacts_details_and_isolates_lookup_errors_with_savepoints() -> None:
    def list_handler(query: str, _params: Any) -> tuple[list[str], list[tuple[object, ...]]]:
        assert "audit.details" in query
        return (
            [
                "audit_id",
                "organization_id",
                "project_id",
                "region_code",
                "actor_id",
                "action",
                "resource_type",
                "resource_id",
                "request_id",
                "before_hash",
                "after_hash",
                "details",
                "occurred_at",
            ],
            [
                (
                    "audit-safe-1",
                    ORGANIZATION_ID,
                    PROJECT_ID,
                    REGION_CODE,
                    "actor-1",
                    "dashboard.query",
                    "dashboard",
                    "analytics",
                    "req-1",
                    None,
                    None,
                    {
                        "endpoint": "analytics",
                        "dataset_name": "抓取基线集",
                        "secret": "top-secret-should-not-leak",
                        "token": "bearer-xyz",
                        "email": "user@example.com",
                        "nested": {"bad": True},
                    },
                    NOW,
                )
            ],
        )

    repo = PostgresAuditProjectionRepository(lambda: _RecordingConnection(list_handler))
    records = repo.list_events(
        organization_id=ORGANIZATION_ID,
        project_id=PROJECT_ID,
        region_code=REGION_CODE,
        filters=AuditQueryFilters(NOW - timedelta(days=1), NOW + timedelta(minutes=1)),
        snapshot_at=NOW,
        anchor=None,
        direction="after",
        limit=10,
    )
    assert len(records) == 1
    assert records[0].detail_hints == (("dataset_name", "抓取基线集"), ("endpoint", "analytics"))

    savepoint_log: list[str] = []

    def lookup_handler(
        query: str, _params: Any
    ) -> tuple[list[str] | None, list[tuple[object, ...]]]:
        normalized = " ".join(query.split())
        if "SAVEPOINT" in normalized:
            savepoint_log.append(normalized)
            return None, []
        if "FROM dataset_registry.datasets" in normalized:
            raise RuntimeError("permission denied for relation datasets")
        if "FROM collection_tasks.collection_tasks" in normalized:
            return ["collection_task_id", "name", "task_code"], [("task-1", "双臂抓取", "00000012")]
        return [], []

    lookup_repo = PostgresAuditProjectionRepository(lambda: _RecordingConnection(lookup_handler))
    resolved = lookup_repo.resolve_resource_display_names(
        organization_id=ORGANIZATION_ID,
        project_id=PROJECT_ID,
        region_code=REGION_CODE,
        resources=[("dataset", "ds-1"), ("collection_task", "task-1")],
    )
    assert resolved == {("collection_task", "task-1"): "采集任务 · 双臂抓取 (00000012)"}
    assert "ROLLBACK TO SAVEPOINT audit_label_lookup" in savepoint_log


def test_p19_actor_and_resource_display_names_resolve_and_respect_redaction() -> None:
    uuid_dataset = "00000000-0000-4000-8000-000000000555"
    delivery_id = "ed_" + ("a" * 64)
    events = (
        AuditEventRecord(
            audit_id="ev-dash",
            organization_id=ORGANIZATION_ID,
            project_id=PROJECT_ID,
            region_code=REGION_CODE,
            actor_id="system:scheduler",
            action="dashboard.query",
            resource_type="dashboard",
            resource_id="coverage",
            request_id="req-dash",
            before_hash=None,
            after_hash=None,
            occurred_at=NOW - timedelta(seconds=1),
            detail_hints=(("endpoint", "coverage"),),
        ),
        AuditEventRecord(
            audit_id="ev-dataset",
            organization_id=ORGANIZATION_ID,
            project_id=PROJECT_ID,
            region_code=REGION_CODE,
            actor_id="user-admin-1",
            action="dataset.updated",
            resource_type="DATASET",
            resource_id=uuid_dataset,
            request_id="req-ds",
            before_hash=None,
            after_hash=None,
            occurred_at=NOW - timedelta(seconds=2),
        ),
        AuditEventRecord(
            audit_id="ev-task",
            organization_id=ORGANIZATION_ID,
            project_id=PROJECT_ID,
            region_code=REGION_CODE,
            actor_id="robot-x1-001",
            action="collection_task.created",
            resource_type="collection_task",
            resource_id="ct-1",
            request_id="req-ct",
            before_hash=None,
            after_hash=None,
            occurred_at=NOW - timedelta(seconds=3),
        ),
        AuditEventRecord(
            audit_id="ev-delivery",
            organization_id=ORGANIZATION_ID,
            project_id=PROJECT_ID,
            region_code=REGION_CODE,
            actor_id="user-admin-1",
            action="episode.delivery.requested",
            resource_type="episode_delivery",
            resource_id=delivery_id,
            request_id="req-ed",
            before_hash=None,
            after_hash=None,
            occurred_at=NOW - timedelta(seconds=4),
        ),
        AuditEventRecord(
            audit_id="ev-ann-rev",
            organization_id=ORGANIZATION_ID,
            project_id=PROJECT_ID,
            region_code=REGION_CODE,
            actor_id="user-admin-1",
            action="annotation.revision.saved",
            resource_type="annotation_revision",
            resource_id="ann-task-01",
            request_id="req-ann",
            before_hash=None,
            after_hash=None,
            occurred_at=NOW - timedelta(seconds=5),
            detail_hints=(("revision", "3"),),
        ),
    )

    class _TrackingRepository(InMemoryAuditProjectionRepository):
        def __init__(self) -> None:
            super().__init__(
                events,
                actor_names={
                    "user-admin-1": "hc_admin",
                    "robot-x1-001": "机器人 · X1-001",
                },
                resource_names={
                    ("dataset", uuid_dataset): "数据集 · X1L 双臂桌面操作",
                    ("collection_task", "ct-1"): "采集任务 · 桌面积木分类 (00000008)",
                    ("episode_delivery", delivery_id): (
                        f"数据导出包 · 4 条成片 ({delivery_id[:12]})"
                    ),
                },
            )
            self.actor_lookup_calls = 0

        def resolve_actor_display_names(
            self,
            *,
            organization_id: str,
            project_id: str,
            region_code: str | None,
            actor_ids: Any,
        ) -> dict[str, str]:
            self.actor_lookup_calls += 1
            return super().resolve_actor_display_names(
                organization_id=organization_id,
                project_id=project_id,
                region_code=region_code,
                actor_ids=actor_ids,
            )

    repo = _TrackingRepository()
    service = AuditProjectionService(
        repo,
        cursor_secret="p19-display-test-secret",
        clock=lambda: NOW,
    )
    filters = AuditQueryFilters(NOW - timedelta(days=1), NOW)

    redacted = service.list_events(
        auth=_auth(access=False),
        organization_id=ORGANIZATION_ID,
        project_id=PROJECT_ID,
        region_code=REGION_CODE,
        filters=filters,
        after=None,
        before=None,
        limit=20,
        request_id="req-redacted",
    )
    assert repo.actor_lookup_calls == 0
    assert all(item.actor.display_name == "已脱敏主体" for item in redacted.items)
    assert all(item.actor.principal_id is None for item in redacted.items)

    authorized = service.list_events(
        auth=_auth(access=True),
        organization_id=ORGANIZATION_ID,
        project_id=PROJECT_ID,
        region_code=REGION_CODE,
        filters=filters,
        after=None,
        before=None,
        limit=20,
        request_id="req-authorized",
    )
    assert repo.actor_lookup_calls == 1
    by_id = {item.event_id: item for item in authorized.items}
    assert by_id["ev-dash"].actor.display_name == "系统自动任务"
    assert by_id["ev-dash"].resource.display_name == "工作台 · 信号轨道"
    assert by_id["ev-dataset"].actor.display_name == "hc_admin"
    assert by_id["ev-dataset"].resource.display_name == "数据集 · X1L 双臂桌面操作"
    assert by_id["ev-task"].actor.display_name == "机器人 · X1-001"
    assert by_id["ev-task"].resource.display_name == "采集任务 · 桌面积木分类 (00000008)"
    assert by_id["ev-delivery"].resource.display_name == (
        f"数据导出包 · 4 条成片 ({delivery_id[:12]})"
    )
    assert by_id["ev-ann-rev"].resource.display_name == "标注修订 · v3 (ann-task-01)"
