from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from hc_data_platform.core.context import (
    RequestContext,
    bind_request_context,
    reset_request_context,
)
from hc_data_platform.core.errors import ProblemException
from hc_data_platform.ingest.device_facts import (
    DeviceCaptureFactService,
    InMemoryDeviceCaptureFactRepository,
)
from hc_data_platform.ingest.router import (
    configure_device_capture_facts,
    router,
)
from hc_data_platform.security.auth import AuthContext


def app_with_auth(auth: AuthContext | None) -> FastAPI:
    app = FastAPI()

    @app.exception_handler(ProblemException)
    async def handle_problem(_request: Request, exc: ProblemException) -> JSONResponse:
        return JSONResponse(exc.problem.model_dump(mode="json"), status_code=exc.problem.status)

    if auth is not None:

        @app.middleware("http")
        async def install_auth(request: Request, call_next: Any) -> Any:
            request.state.auth_context = auth
            token = bind_request_context(
                RequestContext(
                    organization_id=(
                        next(iter(auth.organization_ids))
                        if len(auth.organization_ids) == 1
                        else None
                    ),
                    subject_id=auth.subject_id,
                    request_id="test-request-id",
                    service_identity=auth.service_identity,
                )
            )
            try:
                return await call_next(request)
            finally:
                reset_request_context(token)

    app.include_router(router)
    return app


def device_fact_payload() -> dict[str, Any]:
    start = datetime(2026, 8, 24, 8, tzinfo=timezone.utc)
    return {
        "schema_version": "device-capture-fact/v1",
        "source_event_id": "device-event-1",
        "event_type": "CAPTURED",
        "collection_task_id": "t1",
        "collection_job_id": "j1",
        "recording_request_id": "request1",
        "data_package_id": "package1",
        "robot_id": "robot1",
        "device_id": "pico1",
        "device_sequence_no": 1,
        "capture_started_at": start.isoformat(),
        "capture_ended_at": (start + timedelta(seconds=30)).isoformat(),
        "saved_at": None,
        "local_artifact_size": None,
        "local_artifact_sha256": None,
        "recorder_version": "recorder-1.2.3",
        "occurred_at": (start + timedelta(seconds=30)).isoformat(),
    }


def test_device_capture_facts_require_service_identity_and_are_immutable() -> None:
    configure_device_capture_facts(DeviceCaptureFactService(InMemoryDeviceCaptureFactRepository()))
    path = "/api/v1/projects/p1/regions/cn-hz/device-capture-facts"
    scope = {
        "project_ids": frozenset({"p1"}),
        "region_codes": frozenset({"cn-hz"}),
        "capabilities": frozenset({"upload.read", "upload.manage"}),
        "scope_pairs": frozenset({("p1", "cn-hz")}),
        "organization_ids": frozenset({"org-a"}),
        "organization_scope_triples": frozenset({("org-a", "p1", "cn-hz")}),
    }

    human = TestClient(app_with_auth(AuthContext(subject_id="human-uploader", **scope))).post(
        path, json=device_fact_payload()
    )
    assert human.status_code == 403
    assert human.json()["code"] == "DEVICE_SERVICE_IDENTITY_REQUIRED"

    client = TestClient(
        app_with_auth(AuthContext(subject_id="device-agent:pico1", service_identity=True, **scope))
    )
    first = client.post(path, json=device_fact_payload())
    retried = client.post(path, json=device_fact_payload())
    assert first.status_code == retried.status_code == 200
    assert first.headers["Cache-Control"] == "no-store"
    assert first.json() == retried.json()
    assert first.json()["event_type"] == "CAPTURED"
    assert first.json()["producer_subject_id"] == "device-agent:pico1"

    changed = client.post(
        path,
        json={**device_fact_payload(), "recorder_version": "recorder-1.2.4"},
    )
    assert changed.status_code == 409
    assert changed.json()["code"] == "DEVICE_CAPTURE_FACT_IMMUTABLE"

    invalid_saved = client.post(
        path,
        json={**device_fact_payload(), "source_event_id": "device-event-2", "event_type": "SAVED"},
    )
    assert invalid_saved.status_code == 422
