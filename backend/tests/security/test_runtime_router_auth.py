from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from hc_data_platform.aligned_media.router import router as aligned_media_router
from hc_data_platform.core.errors import ProblemException
from hc_data_platform.security import AuthContext
from hc_data_platform.workflow.router import router as workflow_router


def _auth(*capabilities: str, projects: tuple[str, ...] = ("project-a",)) -> AuthContext:
    return AuthContext(
        subject_id="router-test",
        project_ids=frozenset(projects),
        region_codes=frozenset({"cn-test"}),
        scope_pairs=frozenset(
            {(project_id, None) for project_id in projects}
            | {(project_id, "cn-test") for project_id in projects}
        ),
        scoped_capabilities=frozenset(
            (project_id, capability) for project_id in projects for capability in capabilities
        ),
        organization_ids=frozenset({"organization-a"}),
        organization_scope_triples=frozenset(
            ("organization-a", project_id, "cn-test") for project_id in projects
        ),
        organization_scoped_capabilities=frozenset(
            ("organization-a", project_id, capability)
            for project_id in projects
            for capability in capabilities
        ),
    )


@pytest.fixture
def protected_api() -> Iterator[tuple[TestClient, dict[str, AuthContext | None]]]:
    app = FastAPI()
    app.include_router(aligned_media_router)
    app.include_router(workflow_router)
    current: dict[str, AuthContext | None] = {"auth": None}

    @app.middleware("http")
    async def install_verified_context(request: Request, call_next):  # type: ignore[no-untyped-def]
        request.state.auth_context = current["auth"]
        return await call_next(request)

    @app.exception_handler(ProblemException)
    async def problem_handler(_: Request, exc: ProblemException) -> JSONResponse:
        return JSONResponse(
            status_code=exc.problem.status,
            content=exc.problem.model_dump(mode="json", exclude_none=True),
            media_type="application/problem+json",
        )

    with TestClient(app) as client:
        yield client, current


def _aligned_media_request(project_id: str = "project-a") -> dict[str, object]:
    return {
        "project_id": project_id,
        "dataset_id": "dataset-a",
        "rollout_id": "rollout-a",
        "dataset_version": 1,
        "camera_id": "front",
    }


def test_aligned_media_rejects_anonymous_and_cross_project_requests(
    protected_api: tuple[TestClient, dict[str, AuthContext | None]],
) -> None:
    client, current = protected_api
    anonymous = client.post("/api/v1/aligned-media/authorize", json=_aligned_media_request())
    assert anonymous.status_code == 401
    assert anonymous.json()["code"] == "AUTHENTICATION_REQUIRED"

    current["auth"] = _auth("episode.read", projects=("project-b",))
    denied = client.post(
        "/api/v1/aligned-media/authorize",
        json=_aligned_media_request(),
        headers={
            "X-Organization-Id": "organization-a",
            "X-Region-Code": "cn-test",
        },
    )
    assert denied.status_code == 403
    assert denied.json()["code"] == "ORGANIZATION_SCOPE_DENIED"


def test_job_listing_requires_an_unambiguous_project_scope(
    protected_api: tuple[TestClient, dict[str, AuthContext | None]],
) -> None:
    client, current = protected_api
    current["auth"] = _auth("upload.read", projects=("project-a", "project-b"))
    response = client.get("/api/v1/jobs")
    assert response.status_code == 400
    assert response.json()["code"] == "PROJECT_SCOPE_REQUIRED"
