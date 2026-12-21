from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from httpx import Response as HttpxResponse

from hc_data_platform.annotation import (
    InMemoryAnnotationService,
)
from hc_data_platform.annotation.repository import InMemoryAnnotationRepository
from hc_data_platform.annotation.router import (
    get_annotation_auth,
    get_annotation_service,
    router,
)
from hc_data_platform.core.errors import ProblemException
from hc_data_platform.ingest.models import ManifestDiscoveryV1
from hc_data_platform.annotation.internal.router_state import get_manifest_discovery
from hc_data_platform.security import AuthContext

ANNOTATOR_CAPABILITIES = (
    "annotation_task.read",
    "annotation_task.claim",
    "annotation.edit",
    "annotation.save",
    "annotation.submit",
    "data_schema.read",
)
REVIEWER_CAPABILITIES = ("annotation_task.read", "annotation.review")
PUBLISHER_CAPABILITIES = (
    "annotation_task.read",
    "dataset_version.publish",
    "data_schema.read",
    "data_schema.publish",
)


def auth(
    subject: str,
    *capabilities: str,
    projects: tuple[str, ...] = ("project-a",),
    regions: tuple[str, ...] = ("cn-hz",),
):
    return AuthContext(
        subject_id=subject,
        project_ids=frozenset(projects),
        region_codes=frozenset(regions),
        scope_pairs=frozenset(
            {(project_id, None) for project_id in projects}
            | {(project_id, region) for project_id in projects for region in regions}
        ),
        scoped_capabilities=frozenset(
            (project_id, capability) for project_id in projects for capability in capabilities
        ),
    )


@pytest.fixture
def api() -> Iterator[tuple[TestClient, dict[str, AuthContext], InMemoryAnnotationService]]:
    service = InMemoryAnnotationService()
    service.create_task(
        task_id="task-api",
        project_id="project-a",
        dataset_id="dataset-a",
        dataset_version=8,
        rollout_id="rollout-api",
        region_code="cn-hz",
        base_step_count=2_000,
    )
    app = FastAPI()
    app.include_router(router)

    @app.exception_handler(ProblemException)
    async def problem_handler(_: Request, exc: ProblemException) -> JSONResponse:
        return JSONResponse(
            status_code=exc.problem.status,
            content=exc.problem.model_dump(mode="json", exclude_none=True),
            media_type="application/problem+json",
        )

    current = {"auth": auth("alice", *ANNOTATOR_CAPABILITIES)}
    app.dependency_overrides[get_annotation_service] = lambda: service
    app.dependency_overrides[get_annotation_auth] = lambda: current["auth"]
    with TestClient(app) as client:
        yield client, current, service


def test_api_requires_verified_be02_context() -> None:
    app = FastAPI()
    app.include_router(router)

    @app.exception_handler(ProblemException)
    async def problem_handler(_: Request, exc: ProblemException) -> JSONResponse:
        return JSONResponse(
            status_code=exc.problem.status,
            content=exc.problem.model_dump(mode="json", exclude_none=True),
        )

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/api/v1/annotation-tasks/unknown")
    assert response.status_code == 401
    assert response.json()["code"] == "AUTHENTICATION_REQUIRED"


def test_revision_thread_index_is_scoped_paginated_and_audited(
    api: tuple[TestClient, dict[str, AuthContext], InMemoryAnnotationService],
) -> None:
    client, current, service = api
    service.create_task(
        task_id="task-api-2",
        project_id="project-a",
        region_code="cn-hz",
        dataset_id="dataset-b",
        dataset_version=9,
        rollout_id="rollout-api-2",
        base_step_count=2_000,
    )
    service.create_task(
        task_id="task-other-region",
        project_id="project-a",
        region_code="us-east",
        dataset_id="dataset-c",
        dataset_version=10,
        rollout_id="rollout-other-region",
        base_step_count=2_000,
    )
    headers = {
        "X-Project-ID": "project-a",
        "X-Region-Code": "cn-hz",
        "X-Request-ID": "revision-index-request",
    }
    first = client.get("/api/v1/annotations/revisions?limit=1", headers=headers)
    assert first.status_code == 200
    assert first.headers["cache-control"] == "no-store"
    first_body = first.json()
    assert len(first_body["items"]) == 1
    assert first_body["items"][0]["region_code"] == "cn-hz"
    assert first_body["items"][0]["latest_revision"]["origin"] == "ANNOTATION"
    assert first_body["page_info"]["has_next_page"] is True
    assert first_body["page_info"]["end_cursor"]

    second = client.get(
        "/api/v1/annotations/revisions",
        params={"limit": 1, "after": first_body["page_info"]["end_cursor"]},
        headers=headers,
    )
    assert second.status_code == 200
    assert len(second.json()["items"]) == 1
    assert second.json()["items"][0]["task_id"] != first_body["items"][0]["task_id"]
    assert second.json()["page_info"]["has_previous_page"] is True
    assert second.json()["page_info"]["has_next_page"] is False

    repository = service._repository
    assert isinstance(repository, InMemoryAnnotationRepository)
    assert repository.revision_thread_list_audits == [
        {
            "project_id": "project-a",
            "region_code": "cn-hz",
            "actor_id": "alice",
            "request_id": "revision-index-request",
            "action": "annotation.revision_thread.listed",
            "status": None,
            "origin": None,
            "limit": 1,
        },
        {
            "project_id": "project-a",
            "region_code": "cn-hz",
            "actor_id": "alice",
            "request_id": "revision-index-request",
            "action": "annotation.revision_thread.listed",
            "status": None,
            "origin": None,
            "limit": 1,
        },
    ]

    current["auth"] = auth("bob", *ANNOTATOR_CAPABILITIES)
    replayed_by_another_subject = client.get(
        "/api/v1/annotations/revisions",
        params={"after": first_body["page_info"]["end_cursor"]},
        headers=headers,
    )
    assert replayed_by_another_subject.status_code == 400
    assert replayed_by_another_subject.json()["code"] == "INVALID_CURSOR"

    current["auth"] = auth("mallory", *ANNOTATOR_CAPABILITIES, projects=("project-b",))
    denied = client.get("/api/v1/annotations/revisions", headers=headers)
    assert denied.status_code == 403


@pytest.mark.parametrize("reviewer_id", ["alice", "bob"])
def test_claim_save_replay_submit_review_publish_and_invalidate_api(
    api: tuple[TestClient, dict[str, AuthContext], InMemoryAnnotationService],
    reviewer_id: str,
) -> None:
    client, current, service = api
    claimed = client.post("/api/v1/annotation-tasks/task-api/claim")
    assert claimed.status_code == 200
    claimed_etag = claimed.headers["etag"]

    save_body = {
        "expected_revision": 0,
        "client_mutation_id": "browser-save-1",
        "operations": [
            {
                "operation_id": "exclude-1",
                "kind": "EXCLUDE",
                "start_step": 300,
                "end_step": 450,
            }
        ],
    }
    saved = client.post(
        "/api/v1/annotation-tasks/task-api/revisions",
        headers={"If-Match": claimed_etag},
        json=save_body,
    )
    assert saved.status_code == 201
    assert saved.json()["client_mutation_id"] == "browser-save-1"
    saved_etag = saved.headers["etag"]

    replay = client.post(
        "/api/v1/annotation-tasks/task-api/revisions",
        headers={"If-Match": claimed_etag},
        json=save_body,
    )
    assert replay.status_code == 201
    assert replay.json() == saved.json()
    assert len(service.list_revisions("task-api")) == 2

    stale = client.post(
        "/api/v1/annotation-tasks/task-api/revisions",
        headers={"If-Match": claimed_etag},
        json={
            "expected_revision": 0,
            "client_mutation_id": "browser-save-2",
            "operations": [],
        },
    )
    assert stale.status_code == 409
    assert stale.json()["code"] == "ANNOTATION_REVISION_CONFLICT"

    submitted = client.post(
        "/api/v1/annotation-tasks/task-api/submit",
        headers={"If-Match": saved_etag, "Idempotency-Key": "submit-api-1"},
        json={"expected_revision": 1},
    )
    assert submitted.status_code == 201
    assert submitted.json()["revision"] == 1
    assert submitted.json()["task_id"] == "task-api"

    review_without_capability = client.post(
        "/api/v1/annotation-tasks/task-api/reviews",
        headers={"If-Match": submitted.headers["etag"]},
        json={"revision": 1, "decision": "APPROVE"},
    )
    assert review_without_capability.status_code == 403

    current["auth"] = auth(reviewer_id, *REVIEWER_CAPABILITIES)
    reviewed = client.post(
        "/api/v1/annotation-tasks/task-api/reviews",
        headers={"If-Match": submitted.headers["etag"]},
        json={"revision": 1, "decision": "APPROVE", "comment": "ready"},
    )
    if reviewer_id == "alice":
        assert reviewed.status_code == 403
        return
    assert reviewed.status_code == 200
    assert reviewed.json()["approved_revision"] == 1
    assert service.get_task("task-api").submitted_by == "alice"
    assert service.list_reviews("task-api")[0].reviewer_id == reviewer_id
    approved_etag = reviewed.headers["etag"]

    reviewer_read = client.get(
        "/api/v1/projects/project-a/rollouts/rollout-api/approved-annotation"
    )
    assert reviewer_read.status_code == 403
    current["auth"] = auth("pat", *PUBLISHER_CAPABILITIES)
    snapshot = client.get("/api/v1/projects/project-a/rollouts/rollout-api/approved-annotation")
    assert snapshot.status_code == 200
    assert snapshot.json()["annotation_revision"] == 1
    assert snapshot.json()["excluded_ranges"] == [
        {"start_step": 300, "end_step": 450, "modality_scope": "ALL_MODALITIES"}
    ]

    current["auth"] = auth("alice", *ANNOTATOR_CAPABILITIES)
    edited = client.post(
        "/api/v1/annotation-tasks/task-api/revisions",
        headers={"If-Match": approved_etag},
        json={
            "expected_revision": 1,
            "client_mutation_id": "browser-save-3",
            "operations": [
                {
                    "operation_id": "restore-1",
                    "kind": "RESTORE",
                    "start_step": 350,
                    "end_step": 400,
                }
            ],
        },
    )
    assert edited.status_code == 201
    current["auth"] = auth("pat", *PUBLISHER_CAPABILITIES)
    no_longer_approved = client.get(
        "/api/v1/projects/project-a/rollouts/rollout-api/approved-annotation"
    )
    assert no_longer_approved.status_code == 409
    assert len(service.list_reviews("task-api")) == 1


def test_restore_api_appends_a_scoped_immutable_data_revision(
    api: tuple[TestClient, dict[str, AuthContext], InMemoryAnnotationService],
) -> None:
    client, current, service = api
    claimed = client.post("/api/v1/annotation-tasks/task-api/claim")
    assert claimed.status_code == 200
    saved = client.post(
        "/api/v1/annotation-tasks/task-api/revisions",
        headers={"If-Match": claimed.headers["etag"]},
        json={
            "expected_revision": 0,
            "client_mutation_id": "restore-source",
            "operations": [
                {
                    "operation_id": "exclude-before-restore",
                    "kind": "EXCLUDE",
                    "start_step": 300,
                    "end_step": 450,
                }
            ],
        },
    )
    assert saved.status_code == 201

    restored = client.post(
        "/api/v1/annotation-tasks/task-api/revisions:restore",
        headers={"If-Match": saved.headers["etag"]},
        json={
            "target_revision": 0,
            "expected_revision": 1,
            "client_mutation_id": "restore-r0",
        },
    )
    assert restored.status_code == 201
    assert restored.headers["cache-control"] == "no-store"
    assert restored.json()["revision"] == 2
    assert restored.json()["parent_revision"] == 1
    assert restored.json()["origin"] == "ANNOTATION_RESTORE"
    assert restored.json()["operations"] == [
        {
            "schema_version": "1",
            "operation_id": "restore:restore-r0:restore:0",
            "kind": "RESTORE",
            "start_step": 300,
            "end_step": 450,
            "reason": "Restore immutable annotation revision 0",
            "modality_scope": "ALL_MODALITIES",
        }
    ]
    assert client.get("/api/v1/annotation-tasks/task-api/exclusions").json() == []

    replay = client.post(
        "/api/v1/annotation-tasks/task-api/revisions:restore",
        headers={"If-Match": saved.headers["etag"]},
        json={
            "target_revision": 0,
            "expected_revision": 1,
            "client_mutation_id": "restore-r0",
        },
    )
    assert replay.status_code == 201
    assert replay.json() == restored.json()

    submitted = client.post(
        "/api/v1/annotation-tasks/task-api/submit",
        headers={
            "If-Match": restored.headers["etag"],
            "Idempotency-Key": "submit-restored-r2",
        },
        json={"expected_revision": 2},
    )
    assert submitted.status_code == 201
    assert submitted.json()["revision"] == 2

    current["auth"] = auth("bob", *ANNOTATOR_CAPABILITIES)
    denied = client.post(
        "/api/v1/annotation-tasks/task-api/revisions:restore",
        headers={"If-Match": restored.headers["etag"]},
        json={
            "target_revision": 0,
            "expected_revision": 2,
            "client_mutation_id": "restore-without-assignment",
        },
    )
    assert denied.status_code == 403
    assert service.get_task("task-api").current_revision == 2


def test_api_denies_cross_project_and_reports_unconfigured_provider(
    api: tuple[TestClient, dict[str, AuthContext], InMemoryAnnotationService],
) -> None:
    client, current, _ = api
    current["auth"] = auth("mallory", *REVIEWER_CAPABILITIES, projects=("project-b",))
    cross_project = client.get("/api/v1/annotation-tasks/task-api")
    assert cross_project.status_code == 403

    current["auth"] = auth("uploader", "upload.read", "upload.manage")
    assert client.get("/api/v1/annotation-tasks/task-api").status_code == 403

    current["auth"] = auth("reader", "upload.read")
    wrong_role = client.get("/api/v1/annotation-tasks/task-api")
    assert wrong_role.status_code == 403

    capability = client.get("/api/v1/capabilities/auto-annotation")
    assert capability.status_code == 200
    assert capability.json() == {
        "enabled": False,
        "code": "PROVIDER_UNAVAILABLE",
        "providers": [],
        "max_concurrent_jobs_per_project": 0,
        "max_jobs_per_hour": 0,
        "daily_cost_limit_micros": 0,
    }

    current["auth"] = auth("alice", *ANNOTATOR_CAPABILITIES)
    disabled = client.post(
        "/api/v1/annotation-tasks/task-api/auto-annotation",
        json={"revision": 0},
        headers={"Idempotency-Key": "provider-unavailable"},
    )
    assert disabled.status_code == 503
    assert disabled.json()["code"] == "AUTO_ANNOTATION_PROVIDER_UNAVAILABLE"


def test_task_manifest_discovery_is_task_bound_and_sanitized(
    api: tuple[TestClient, dict[str, AuthContext], InMemoryAnnotationService],
) -> None:
    client, _, _ = api

    class TaskBoundManifestReader:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, str]] = []

        def find(
            self,
            *,
            project_id: str,
            region_code: str,
            rollout_id: str,
        ) -> ManifestDiscoveryV1:
            self.calls.append((project_id, region_code, rollout_id))
            return ManifestDiscoveryV1(cameras=(), topics=())

    reader = TaskBoundManifestReader()
    client.app.dependency_overrides[get_manifest_discovery] = lambda: reader
    path = "/api/v1/projects/project-a/regions/cn-hz/annotation-tasks/task-api/manifest-discovery"

    response = client.get(path)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "source": "MANIFEST",
        "read_only": True,
        "robot_id": None,
        "cameras": [],
        "topics": [],
        "missing_expected_topics": [],
    }
    assert reader.calls == [("project-a", "cn-hz", "rollout-api")]

    mismatched_path = path.replace("projects/project-a", "projects/project-b")
    mismatched = client.get(mismatched_path)
    assert mismatched.status_code == 404
    assert mismatched.json()["code"] == "ANNOTATION_TASK_NOT_FOUND"
    assert reader.calls == [("project-a", "cn-hz", "rollout-api")]


def test_annotation_success_responses_are_not_cacheable(
    api: tuple[TestClient, dict[str, AuthContext], InMemoryAnnotationService],
) -> None:
    client, current, _ = api

    def assert_no_store(response: HttpxResponse) -> None:
        assert response.headers["cache-control"] == "no-store"

    claimed = client.post("/api/v1/annotation-tasks/task-api/claim")
    assert claimed.status_code == 200
    assert_no_store(claimed)

    for path in (
        "/api/v1/capabilities/auto-annotation",
        "/api/v1/projects/project-a/tag-schemas/default-flat/versions",
        "/api/v1/projects/project-a/tag-schemas/default-flat/versions/1",
        "/api/v1/projects/project-a/annotation-tasks",
        "/api/v1/annotation-tasks/task-api",
        "/api/v1/annotation-tasks/task-api/draft",
        "/api/v1/annotation-tasks/task-api/current",
        "/api/v1/annotation-tasks/task-api/revisions",
        "/api/v1/annotation-tasks/task-api/revisions/0",
        "/api/v1/annotation-tasks/task-api/submissions",
        "/api/v1/annotation-tasks/task-api/reviews",
        "/api/v1/annotation-tasks/task-api/history",
        "/api/v1/annotation-tasks/task-api/exclusions",
    ):
        response = client.get(path)
        assert response.status_code == 200, path
        assert_no_store(response)

    saved = client.post(
        "/api/v1/annotation-tasks/task-api/revisions",
        headers={"If-Match": claimed.headers["etag"]},
        json={
            "expected_revision": 0,
            "client_mutation_id": "cache-save-1",
            "operations": [],
        },
    )
    assert saved.status_code == 201
    assert_no_store(saved)

    submitted = client.post(
        "/api/v1/annotation-tasks/task-api/submit",
        headers={
            "If-Match": saved.headers["etag"],
            "Idempotency-Key": "cache-submit-1",
        },
        json={"expected_revision": 1},
    )
    assert submitted.status_code == 201
    assert_no_store(submitted)
    submission_id = submitted.json()["submission_id"]

    submission = client.get(f"/api/v1/annotation-tasks/task-api/submissions/{submission_id}")
    assert submission.status_code == 200
    assert_no_store(submission)

    current["auth"] = auth("bob", *REVIEWER_CAPABILITIES)
    reviewed = client.post(
        "/api/v1/annotation-tasks/task-api/reviews",
        headers={"If-Match": submitted.headers["etag"]},
        json={
            "revision": 1,
            "submission_id": submission_id,
            "decision": "APPROVE",
        },
    )
    assert reviewed.status_code == 200
    assert_no_store(reviewed)

    current["auth"] = auth("publisher", *PUBLISHER_CAPABILITIES)
    approved = client.get("/api/v1/projects/project-a/rollouts/rollout-api/approved-annotation")
    assert approved.status_code == 200
    assert_no_store(approved)

    created = client.post(
        "/api/v1/projects/project-a/tag-schemas",
        json={
            "schema_id": "cache-schema",
            "version": 1,
            "name": "Cache header schema",
            "document": {
                "nodes": [],
                "mutual_exclusions": [],
                "object_relations": [],
            },
        },
    )
    assert created.status_code == 201
    assert_no_store(created)
    published = client.post(
        "/api/v1/projects/project-a/tag-schemas/cache-schema/versions/1/publish"
    )
    assert published.status_code == 200
    assert_no_store(published)


@pytest.mark.parametrize("outcome", ["success", "fail"])
def test_episode_outcome_api_roundtrip_without_a_tag(api, outcome):
    client, _, _ = api
    claimed = client.post("/api/v1/annotation-tasks/task-api/claim")
    saved = client.post(
        "/api/v1/annotation-tasks/task-api/revisions",
        headers={"If-Match": claimed.headers["etag"]},
        json={"expected_revision": 0, "client_mutation_id": "outcome-api",
              "operations": [], "episode_outcome": outcome},
    )
    assert saved.status_code == 201
    assert saved.json()["episode_outcome"] == outcome
    assert saved.json()["tags"] == []
    draft = client.get("/api/v1/annotation-tasks/task-api/draft")
    assert draft.status_code == 200
    assert draft.json()["episode_outcome"] == outcome


def test_episode_outcome_api_rejects_unknown_values(api):
    client, _, _ = api
    claimed = client.post("/api/v1/annotation-tasks/task-api/claim")
    response = client.post(
        "/api/v1/annotation-tasks/task-api/revisions",
        headers={"If-Match": claimed.headers["etag"]},
        json={"expected_revision": 0, "client_mutation_id": "bad-outcome",
              "operations": [], "episode_outcome": "MAYBE"},
    )
    assert response.status_code == 422


def test_list_annotation_tasks_filters_and_pagination(api):
    from datetime import datetime, timedelta, timezone

    from hc_data_platform.annotation.models import AnnotationStatus

    client, current, service = api
    base = datetime(2026, 6, 1, tzinfo=timezone.utc)
    service.create_task(
        task_id="task-filter-1",
        project_id="project-a",
        dataset_id="dataset-a",
        dataset_version=1,
        rollout_id="rollout-filter-1",
        base_step_count=100,
    )
    service.create_task(
        task_id="task-filter-2",
        project_id="project-a",
        dataset_id="dataset-a",
        dataset_version=1,
        rollout_id="rollout-filter-2",
        base_step_count=100,
    )
    service.create_task(
        task_id="task-filter-3",
        project_id="project-a",
        dataset_id="dataset-a",
        dataset_version=1,
        rollout_id="rollout-filter-3",
        base_step_count=100,
    )
    repo = service._repository
    for idx, (tid, status, assignee, ctid) in enumerate(
        (
            ("task-filter-1", AnnotationStatus.DRAFT, "alice", "ct-1"),
            ("task-filter-2", AnnotationStatus.SUBMITTED, "bob", "ct-1"),
            ("task-filter-3", AnnotationStatus.DRAFT, "alice", "ct-2"),
        )
    ):
        agg = repo.get(tid)
        assert agg is not None
        repo._aggregates[tid] = type(agg)(
            task=agg.task.model_copy(
                update={
                    "status": status,
                    "assignee_id": assignee,
                    "collection_task_id": ctid,
                    "updated_at": base + timedelta(minutes=idx + 1),
                }
            ),
            revisions=agg.revisions,
            reviews=agg.reviews,
            mutations=agg.mutations,
            submissions=agg.submissions,
        )

    # Default (no limit) returns all 4 tasks
    all_resp = client.get("/api/v1/projects/project-a/annotation-tasks")
    assert all_resp.status_code == 200
    assert len(all_resp.json()) == 4

    # Filter by status + assignee_id + collection_task_id
    filtered = client.get(
        "/api/v1/projects/project-a/annotation-tasks",
        params={"status": "DRAFT", "assignee_id": "alice", "collection_task_id": "ct-1"},
    )
    assert filtered.status_code == 200
    assert [item["task_id"] for item in filtered.json()] == ["task-filter-1"]

    # Pagination with limit and offset
    page1 = client.get(
        "/api/v1/projects/project-a/annotation-tasks",
        params={"assignee_id": "alice", "limit": 1, "offset": 0},
    )
    page2 = client.get(
        "/api/v1/projects/project-a/annotation-tasks",
        params={"assignee_id": "alice", "limit": 1, "offset": 1},
    )
    assert page1.status_code == 200 and page2.status_code == 200
    assert [item["task_id"] for item in page1.json()] == ["task-filter-3"]
    assert [item["task_id"] for item in page2.json()] == ["task-filter-1"]

    # Reject invalid limit/offset
    assert client.get(
        "/api/v1/projects/project-a/annotation-tasks", params={"limit": 0}
    ).status_code == 422
    assert client.get(
        "/api/v1/projects/project-a/annotation-tasks", params={"offset": -1}
    ).status_code == 422


def test_configure_api_mounts_runtime_manifest_discovery(monkeypatch) -> None:
    from types import SimpleNamespace

    import hc_data_platform.alignment.router as alignment_router
    import hc_data_platform.runtime as runtime_mod
    from hc_data_platform.annotation.router import configure_manifest_discovery, get_manifest_discovery

    for hook in (
        "configure_audit_projection",
        "configure_dashboard",
        "configure_continuous_recordings",
        "configure_device_capture_facts",
        "configure_collection_tasks",
        "configure_storage_governance",
        "configure_registry",
        "configure_organization_robot_assets",
        "configure_data_sources",
        "configure_robot_ingest",
        "configure_processing",
        "configure_dataset_page",
        "configure_manual_issues",
        "configure_annotation",
        "configure_verification_repository",
        "configure_quality_repository",
        "configure_aligned_media",
    ):
        monkeypatch.setattr(runtime_mod, hook, lambda *args, **kwargs: None)
    monkeypatch.setattr(alignment_router, "configure_alignment_repository", lambda *args, **kwargs: None)

    sentinel = object()
    fake_runtime = SimpleNamespace(
        audit_projection=None,
        audit_governance=None,
        dashboard=None,
        continuous_recordings=None,
        device_capture_facts=None,
        collection_tasks=None,
        storage=None,
        registry=None,
        robot_assets=None,
        data_sources=None,
        robot_ingest=None,
        robot_processing=None,
        dataset_page=None,
        manual_issues=None,
        annotation=None,
        auto_annotation_jobs=None,
        annotation_revision_files=None,
        annotation_deliveries=None,
        manifest_discovery=sentinel,
        verification_repository=None,
        quality_repository=None,
        alignment_repository=None,
        aligned_media=None,
        aligned_media_store=None,
        aligned_media_audit=None,
    )
    configure_manifest_discovery(None)
    try:
        assert get_manifest_discovery() is not sentinel
        runtime_mod.configure_api(fake_runtime)  # type: ignore[arg-type]
        assert get_manifest_discovery() is sentinel
    finally:
        configure_manifest_discovery(None)
