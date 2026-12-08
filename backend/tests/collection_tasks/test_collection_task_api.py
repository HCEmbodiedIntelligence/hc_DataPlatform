from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from hc_data_platform.collection_tasks.router import configure_collection_tasks, router
from hc_data_platform.collection_tasks.service import CollectionTaskService
from hc_data_platform.core.errors import ProblemException
from hc_data_platform.security.auth import AuthContext

ORGANIZATION_ID = "org-a"


def auth(
    *capabilities: str,
    projects: tuple[str, ...] = ("project-a",),
    service_identity: bool = False,
) -> AuthContext:
    return AuthContext(
        subject_id="user-1",
        project_ids=frozenset(projects),
        region_codes=frozenset({"cn-test"}),
        capabilities=frozenset(capabilities),
        service_identity=service_identity,
        organization_ids=frozenset({ORGANIZATION_ID}),
        organization_scope_triples=frozenset(
            (ORGANIZATION_ID, project_id, None) for project_id in projects
        )
        | frozenset((ORGANIZATION_ID, project_id, "cn-test") for project_id in projects),
        organization_scoped_capabilities=frozenset(
            (ORGANIZATION_ID, project_id, capability)
            for project_id in projects
            for capability in capabilities
        ),
    )


def payload() -> dict[str, object]:
    return {
        "name": "Bin picking",
        "type": "COLLECTION",
        "scenario": "transparent-parts",
        "description": "Collect representative packages.",
        "target": {"package_count": 20},
        "quality_threshold": None,
    }


@pytest.fixture
def api() -> Iterator[tuple[TestClient, dict[str, AuthContext | None]]]:
    service = CollectionTaskService()
    configure_collection_tasks(service)
    current: dict[str, AuthContext | None] = {
        "auth": auth("collection_task.read", "collection_task.manage")
    }
    app = FastAPI()

    @app.middleware("http")
    async def install_auth(request: Request, call_next: Any) -> Any:
        request.state.auth_context = current["auth"]
        return await call_next(request)

    @app.exception_handler(ProblemException)
    async def handle_problem(_request: Request, exc: ProblemException) -> JSONResponse:
        return JSONResponse(
            status_code=exc.problem.status,
            content=exc.problem.model_dump(mode="json", exclude_none=True),
            media_type="application/problem+json",
        )

    app.include_router(router)
    with TestClient(app, headers={"X-Organization-Id": ORGANIZATION_ID}) as client:
        yield client, current
    configure_collection_tasks(CollectionTaskService())


def create(client: TestClient, *, project_id: str = "project-a") -> Any:
    return client.post(
        f"/api/v1/projects/{project_id}/collection-tasks",
        json=payload(),
        headers={"Idempotency-Key": "create-1"},
    )


@pytest.mark.parametrize("category", [None, ""])
def test_category_can_be_omitted_or_empty_on_creation(api, category):
    client, _ = api
    body = payload()
    if category is None:
        body.pop("type")
    else:
        body["type"] = category
    response = client.post(
        "/api/v1/projects/project-a/collection-tasks",
        json=body,
        headers={"Idempotency-Key": "unclassified-task"},
    )
    assert response.status_code == 201
    assert response.json()["type"] == ""
    task_id = response.json()["collection_task_id"]
    assert client.get(f"/api/v1/projects/project-a/collection-tasks/{task_id}").json()["type"] == ""


def test_category_is_preserved_when_omitted_and_can_be_cleared(api):
    client, _ = api
    created = create(client)
    path = "/api/v1/projects/project-a/collection-tasks/" + created.json()["collection_task_id"]
    unchanged = client.patch(
        path, json={"description": "Updated"}, headers={"If-Match": created.headers["ETag"]}
    )
    assert unchanged.status_code == 200
    assert unchanged.json()["type"] == "COLLECTION"
    cleared = client.patch(path, json={"type": ""}, headers={"If-Match": unchanged.headers["ETag"]})
    assert cleared.status_code == 200
    assert client.get(path).json()["type"] == ""


def test_delete_requires_management_scope_and_version_headers(api):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from hc_data_platform.collection_tasks.deletion import TaskDeletionResult

    client, current = api
    deleted = Mock(
        return_value=TaskDeletionResult(
            collection_task_id="task-delete",
            task_code="00000001",
            deleted_rows=4,
            deleted_objects=2,
            deleted_bytes=100,
        )
    )
    configure_collection_tasks(CollectionTaskService(deletion=SimpleNamespace(delete=deleted)))
    path = "/api/v1/projects/project-a/collection-tasks/task-delete"
    headers = {"X-Region-Code": "cn-test", "If-Match": '"v1"', "Idempotency-Key": "delete-1"}
    current["auth"] = auth("collection_task.read")
    assert client.delete(path, headers=headers).status_code == 403
    deleted.assert_not_called()
    current["auth"] = auth("collection_task.manage")
    assert client.delete(path, headers=headers).status_code == 403
    current["auth"] = auth("collection_task.delete/task-delete")
    assert client.delete(path).status_code == 422
    response = client.delete(path, headers=headers)
    assert response.status_code == 200
    assert response.json()["status"] == "DELETED"
    assert response.headers["Cache-Control"] == "no-store"
    deleted.assert_called_once_with(
        (ORGANIZATION_ID, "project-a", "cn-test"), "task-delete", '"v1"', "delete-1"
    )


def test_capture_dataset_filter_applies_before_pagination_and_counts(api):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from hc_data_platform.collection_tasks.captures import CaptureProgress

    client, current = api
    captures = tuple(
        CaptureProgress(
            upload_id=f"upload-{index}",
            capture_mode="CONTINUOUS",
            rollout_id=f"rollout-{index}",
            data_package_id=f"package-{index}",
            collection_task_id="task-a",
            robot_id="robot-a",
            dataset_id=dataset,
            upload_state="COMMITTED",
            stage="RECEIVED",
            received=True,
            episode_count=0,
            ready_episode_count=0,
            failed_episode_count=0,
            created_at="2026-10-16T05:00:00Z",
        )
        for index, dataset in enumerate(("dataset_other", "dataset_target", "dataset_target"))
    )
    repository = SimpleNamespace(captures=Mock(return_value=captures))
    configure_collection_tasks(CollectionTaskService(repository=repository))
    path = "/api/v1/projects/project-a/capture-progress"
    response = client.get(
        path,
        headers={"X-Region-Code": "cn-test"},
        params={
            "dataset_id": "dataset_target",
            "limit": 1,
            "offset": 1,
        },
    )
    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 2
    assert data["counts"]["received_count"] == 2
    assert data["counts"]["episode_count"] == 0
    assert [item["upload_id"] for item in data["items"]] == ["upload-2"]
    repository.captures.assert_called_once_with(ORGANIZATION_ID, "project-a", "cn-test", None)
    current["auth"] = auth("dataset.read")
    assert client.get(path, headers={"X-Region-Code": "cn-test"}).status_code == 403


def test_create_list_detail_update_close_progress(api: tuple[TestClient, dict[str, Any]]) -> None:
    client, _ = api
    created = create(client)
    assert created.status_code == 201
    assert created.headers["Cache-Control"] == "no-store"
    assert created.headers["Idempotency-Replayed"] == "false"
    assert created.headers["ETag"] == '"v1"'
    task_id = created.json()["collection_task_id"]
    assert created.json()["task_code"] == "00000001"
    assert created.json()["status"] == "ACTIVE"

    replay = create(client)
    assert replay.status_code == 201
    assert replay.headers["Cache-Control"] == "no-store"
    assert replay.json() == created.json()
    assert replay.headers["Idempotency-Replayed"] == "true"

    listed = client.get("/api/v1/projects/project-a/collection-tasks")
    assert listed.status_code == 200
    assert listed.headers["Cache-Control"] == "no-store"
    assert [item["collection_task_id"] for item in listed.json()["items"]] == [task_id]

    # Browsers advertise compression; proxies must preserve the strong If-Match token.
    detail = client.get(
        f"/api/v1/projects/project-a/collection-tasks/{task_id}",
        headers={"Accept-Encoding": "gzip, br"},
    )
    assert detail.status_code == 200
    assert detail.headers["Cache-Control"] == "no-store"
    assert detail.headers["ETag"] == '"v1"'

    updated = client.patch(
        f"/api/v1/projects/project-a/collection-tasks/{task_id}",
        json={"description": "Updated"},
        headers={"If-Match": detail.headers["ETag"]},
    )
    assert updated.status_code == 200
    assert updated.headers["Cache-Control"] == "no-store"
    assert updated.json()["description"] == "Updated"
    assert updated.headers["ETag"] == '"v2"'

    progress = client.get(
        f"/api/v1/projects/project-a/collection-tasks/{task_id}/progress",
        headers={"X-Region-Code": "cn-test"},
    )
    assert progress.status_code == 200
    assert progress.headers["Cache-Control"] == "no-store"
    assert progress.json()["received_package_count"] == 0
    assert progress.json()["qc"]["pass_rate"] == {
        "numerator": 0,
        "denominator": 0,
        "value": None,
    }

    packages = client.get(
        f"/api/v1/projects/project-a/collection-tasks/{task_id}/packages",
        headers={"X-Region-Code": "cn-test"},
    )
    assert packages.status_code == 200
    assert packages.headers["Cache-Control"] == "no-store"
    assert packages.json()["items"] == []

    closed = client.post(
        f"/api/v1/projects/project-a/collection-tasks/{task_id}:close",
        headers={"If-Match": updated.headers["ETag"], "Idempotency-Key": "close-1"},
    )
    assert closed.status_code == 200
    assert closed.headers["Cache-Control"] == "no-store"
    assert closed.json()["status"] == "CLOSED"
    assert closed.headers["ETag"] == '"v3"'

    rejected = client.patch(
        f"/api/v1/projects/project-a/collection-tasks/{task_id}",
        json={"description": "Too late"},
        headers={"If-Match": closed.headers["ETag"]},
    )
    assert rejected.status_code == 409
    assert rejected.json()["code"] == "COLLECTION_TASK_CLOSED"


def test_cancel_and_reopen_are_explicit_cas_idempotent_lifecycle_operations(
    api: tuple[TestClient, dict[str, Any]],
) -> None:
    client, _ = api
    created = create(client)
    task_id = created.json()["collection_task_id"]

    cancelled = client.post(
        f"/api/v1/projects/project-a/collection-tasks/{task_id}:cancel",
        headers={"If-Match": created.headers["ETag"], "Idempotency-Key": "cancel-1"},
    )
    assert cancelled.status_code == 200
    assert cancelled.headers["Cache-Control"] == "no-store"
    assert cancelled.headers["Idempotency-Replayed"] == "false"
    assert cancelled.headers["ETag"] == '"v2"'
    assert cancelled.json()["status"] == "CANCELLED"

    cancel_replay = client.post(
        f"/api/v1/projects/project-a/collection-tasks/{task_id}:cancel",
        headers={"If-Match": created.headers["ETag"], "Idempotency-Key": "cancel-1"},
    )
    assert cancel_replay.status_code == 200
    assert cancel_replay.headers["Idempotency-Replayed"] == "true"
    assert cancel_replay.json() == cancelled.json()

    reopened = client.post(
        f"/api/v1/projects/project-a/collection-tasks/{task_id}:reopen",
        headers={"If-Match": cancelled.headers["ETag"], "Idempotency-Key": "reopen-1"},
    )
    assert reopened.status_code == 200
    assert reopened.headers["Cache-Control"] == "no-store"
    assert reopened.headers["ETag"] == '"v3"'
    assert reopened.json()["status"] == "ACTIVE"


def test_scope_idor_and_read_write_permissions(api: tuple[TestClient, dict[str, Any]]) -> None:
    client, current = api
    created = create(client)
    task_id = created.json()["collection_task_id"]

    current["auth"] = auth(
        "collection_task.read", "collection_task.manage", projects=("project-b",)
    )
    denied_scope = client.get(f"/api/v1/projects/project-a/collection-tasks/{task_id}")
    assert denied_scope.status_code == 403
    assert denied_scope.json()["code"] == "ORGANIZATION_SCOPE_DENIED"

    hidden_identity = client.get(f"/api/v1/projects/project-b/collection-tasks/{task_id}")
    assert hidden_identity.status_code == 404
    assert hidden_identity.json()["code"] == "COLLECTION_TASK_NOT_FOUND"

    current["auth"] = auth("collection_task.read", "collection_task.manage")
    wrong_organization = client.get(
        f"/api/v1/projects/project-a/collection-tasks/{task_id}",
        headers={"X-Organization-Id": "org-b"},
    )
    assert wrong_organization.status_code == 403
    assert wrong_organization.json()["code"] == "ORGANIZATION_SCOPE_DENIED"

    current["auth"] = auth("collection_task.read", "collection_task.manage", service_identity=True)
    denied_region = client.get(
        f"/api/v1/projects/project-a/collection-tasks/{task_id}/progress",
        headers={"X-Region-Code": "cn-other"},
    )
    assert denied_region.status_code == 403
    assert denied_region.json()["code"] == "ORGANIZATION_SCOPE_DENIED"

    current["auth"] = auth("collection_task.read")
    readable = client.get("/api/v1/projects/project-a/collection-tasks")
    assert readable.status_code == 200
    forbidden_write = client.post(
        "/api/v1/projects/project-a/collection-tasks",
        json=payload(),
        headers={"Idempotency-Key": "read-only"},
    )
    assert forbidden_write.status_code == 403
    assert forbidden_write.json()["code"] == "CAPABILITY_REQUIRED"


@pytest.mark.parametrize(
    "forbidden_field",
    [
        "assignment",
        "assignee",
        "person",
        "pico",
        "robot",
        "device",
        "start_at",
        "end_at",
        "effective_period",
        "pause",
        "resume",
        "continue",
        "required_modalities",
        "required_topics",
        "topics",
    ],
)
def test_create_schema_rejects_disabled_fields(
    api: tuple[TestClient, dict[str, Any]],
    forbidden_field: str,
) -> None:
    client, _ = api
    body = payload()
    body[forbidden_field] = "forbidden"
    response = client.post(
        "/api/v1/projects/project-a/collection-tasks",
        json=body,
        headers={"Idempotency-Key": f"forbidden-{forbidden_field}"},
    )
    assert response.status_code == 422


def test_required_precondition_and_idempotency_headers(
    api: tuple[TestClient, dict[str, Any]],
) -> None:
    client, _ = api
    assert (
        client.post(
            "/api/v1/projects/project-a/collection-tasks",
            json=payload(),
        ).status_code
        == 422
    )

    created = create(client)
    task_id = created.json()["collection_task_id"]
    assert (
        client.get(f"/api/v1/projects/project-a/collection-tasks/{task_id}/progress").status_code
        == 422
    )
    assert (
        client.patch(
            f"/api/v1/projects/project-a/collection-tasks/{task_id}",
            json={"name": "new"},
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"/api/v1/projects/project-a/collection-tasks/{task_id}:close",
            headers={"If-Match": created.headers["ETag"]},
        ).status_code
        == 422
    )


def test_anonymous_request_is_rejected(api: tuple[TestClient, dict[str, Any]]) -> None:
    client, current = api
    current["auth"] = None
    response = client.get("/api/v1/projects/project-a/collection-tasks")
    assert response.status_code == 401
    assert response.json()["code"] == "AUTHENTICATION_REQUIRED"


def test_list_collection_tasks_pushes_q_and_notes_search_beyond_first_page(
    api: tuple[TestClient, dict[str, Any]],
) -> None:
    client, _ = api
    base = "/api/v1/projects/project-a/collection-tasks"
    older_body = {
        "name": "Target Alpha Pick",
        "type": "COLLECTION",
        "scenario": "transparent-parts",
        "description": "Special glass occlusion protocol",
        "target": {"package_count": 10},
        "quality_threshold": None,
    }
    older = client.post(base, json=older_body, headers={"Idempotency-Key": "search-older"})
    assert older.status_code == 201
    older_task = older.json()

    for idx in range(2):
        newer = client.post(
            base,
            json={
                "name": f"Filler Task {idx}",
                "type": "COLLECTION",
                "scenario": "general",
                "description": "Routine pick",
                "target": {"package_count": 5},
                "quality_threshold": None,
            },
            headers={"Idempotency-Key": f"search-filler-{idx}"},
        )
        assert newer.status_code == 201

    page1 = client.get(base, params={"limit": 2})
    assert page1.status_code == 200
    assert older_task["collection_task_id"] not in [
        item["collection_task_id"] for item in page1.json()["items"]
    ]

    by_name = client.get(base, params={"q": "alpha", "limit": 2})
    assert by_name.status_code == 200
    assert [item["collection_task_id"] for item in by_name.json()["items"]] == [
        older_task["collection_task_id"]
    ]

    by_code = client.get(base, params={"q": older_task["task_code"], "limit": 2})
    assert by_code.status_code == 200
    assert [item["collection_task_id"] for item in by_code.json()["items"]] == [
        older_task["collection_task_id"]
    ]

    by_notes = client.get(base, params={"notes": "GLASS OCCLUSION", "limit": 2})
    assert by_notes.status_code == 200
    assert [item["collection_task_id"] for item in by_notes.json()["items"]] == [
        older_task["collection_task_id"]
    ]


def test_batch_progress_returns_requested_tasks_and_validates_limit(
    api: tuple[TestClient, dict[str, Any]],
) -> None:
    client, context = api
    base = "/api/v1/projects/project-a/collection-tasks"
    first = client.post(
        base,
        json={
            "name": "Batch Task A",
            "type": "COLLECTION",
            "scenario": "kitchen",
            "description": "",
            "target": {"package_count": 10},
            "quality_threshold": None,
        },
        headers={"Idempotency-Key": "batch-progress-a"},
    ).json()
    second = client.post(
        base,
        json={
            "name": "Batch Task B",
            "type": "COLLECTION",
            "scenario": "warehouse",
            "description": "",
            "target": {"package_count": 20},
            "quality_threshold": None,
        },
        headers={"Idempotency-Key": "batch-progress-b"},
    ).json()

    resp = client.post(
        "/api/v1/projects/project-a/regions/cn-hz/collection-tasks:batch-progress",
        json={
            "collection_task_ids": [
                first["collection_task_id"],
                first["collection_task_id"],
                second["collection_task_id"],
                "non-existent-task",
            ]
        },
    )
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    payload = resp.json()
    assert payload["schema_version"] == "1"
    assert set(payload["items"]) == {first["collection_task_id"], second["collection_task_id"]}
    assert payload["items"][first["collection_task_id"]]["status"] == "ACTIVE"
    second_item = payload["items"][second["collection_task_id"]]
    assert second_item["attainment"]["package_count"]["target"] == 20.0

    too_many = client.post(
        "/api/v1/projects/project-a/regions/cn-hz/collection-tasks:batch-progress",
        json={"collection_task_ids": [f"task-{i}" for i in range(101)]},
    )
    assert too_many.status_code == 422

    context["auth"] = None
    assert (
        client.post(
            "/api/v1/projects/project-a/regions/cn-hz/collection-tasks:batch-progress",
            json={"collection_task_ids": [first["collection_task_id"]]},
        ).status_code
        == 401
    )
