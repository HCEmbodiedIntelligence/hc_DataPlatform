from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime, timezone

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from hc_data_platform.core.context import (
    RequestContext,
    bind_request_context,
    reset_request_context,
)
from hc_data_platform.core.errors import ProblemException, problem
from hc_data_platform.publishing.audit import InMemoryExportAuditRecorder
from hc_data_platform.publishing.models import (
    ApprovedAnnotationSnapshotV1,
    CatalogRolloutSnapshotV1,
    DerivedStatus,
    ExportDataStage,
    ExportStepV1,
    PublishDatasetRequestV1,
    PublishedDatasetManifestV1,
    PublishedRolloutV1,
    QualityStatus,
    StepRangeV1,
)
from hc_data_platform.publishing.router import router as publishing_router
from hc_data_platform.publishing.service import DatasetPublisher, ExportCoordinator
from hc_data_platform.security import AuthContext
from hc_data_platform.workflow.models import JobRecord, JobStatus
from hc_data_platform.workflow.router import router as workflow_router
from hc_data_platform.workflow.service import InMemoryWorkflowLauncher
from tests.fakes.publishing_memory import (
    InMemoryAnnotationSnapshot,
    InMemoryArtifactSink,
    InMemoryCatalogSnapshot,
    InMemoryExportSource,
    InMemoryLanceSnapshotExporter,
    InMemoryPublishedManifestRepository,
)

HASH = "a" * 64


class PendingInMemoryWorkflowLauncher(InMemoryWorkflowLauncher):
    """Exercise the API cancellation path without running an export inline."""

    def start(
        self,
        *,
        workflow_id: str,
        job_type: str,
        project_id: str,
        resource_id: str,
        runner: object,
        initial_result: dict | None = None,
    ) -> JobRecord:
        del runner
        with self._lock:
            existing_id = self._by_workflow.get(workflow_id)
            if existing_id is not None:
                return self._jobs[existing_id]
            now = datetime.now(timezone.utc)
            job = JobRecord(
                workflow_id=workflow_id,
                job_type=job_type,
                project_id=project_id,
                resource_id=resource_id,
                result=initial_result,
                status=JobStatus.RUNNING,
                stage="materializing",
                attempt=1,
                created_at=now,
                updated_at=now,
            )
            self._jobs[job.job_id] = job
            self._by_workflow[workflow_id] = job.job_id
            return job


def _manifest() -> PublishedDatasetManifestV1:
    return PublishedDatasetManifestV1(
        project_id="project-a",
        dataset_id="dataset-a",
        dataset_version="v1",
        base_lance_version="lance-v1",
        created_at=datetime(2026, 8, 20, tzinfo=timezone.utc),
        content_hash=HASH,
        annotations_uri="published/project-a/dataset-a/v1/annotations.lance",
        annotations_content_sha256="b" * 64,
        training_manifest_uri="published/project-a/dataset-a/v1/training-manifest.json",
        training_manifest_content_sha256="c" * 64,
        rollouts=(
            PublishedRolloutV1(
                rollout_id="rollout-a",
                source_mcap_sha256="d" * 64,
                base_lance_version="lance-v1",
                annotation_revision=2,
                quality_profile_version="quality-v1",
                alignment_profile_version="alignment-v1",
                alignment_frequency_hz=30,
                converter_version="converter-v1",
                total_steps=1,
                included_step_ranges=(StepRangeV1(start_step=0, end_step=1),),
            ),
        ),
    )


def _step() -> ExportStepV1:
    return ExportStepV1(
        rollout_id="rollout-a",
        step_index=0,
        timestamp_ns=0,
        modalities={"camera.front": "frame-0", "action": [0.0]},
        source_timestamps_ns={"camera.front": (0,), "action": (0,)},
        time_error_ns={"camera.front": 0, "action": 0},
        valid={"camera.front": True, "action": True},
        repeated={"camera.front": False, "action": False},
    )


@pytest.fixture
def export_api(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[TestClient, dict[str, AuthContext | None], InMemoryExportAuditRecorder]]:
    import hc_data_platform.publishing.router as router_module
    import hc_data_platform.workflow.router as workflow_module

    sink = InMemoryArtifactSink()
    manifests = InMemoryPublishedManifestRepository()
    manifests.create_immutable(_manifest())
    publisher = DatasetPublisher(
        catalog=InMemoryCatalogSnapshot(
            (
                CatalogRolloutSnapshotV1(
                    rollout_id="rollout-a",
                    source_mcap_sha256="d" * 64,
                    total_steps=1,
                    quality_status=QualityStatus.PASS,
                    derived_status=DerivedStatus.DERIVED_READY,
                    quality_profile_version="quality-v1",
                    converter_version="converter-v1",
                ),
            )
        ),
        annotations=InMemoryAnnotationSnapshot(
            (
                ApprovedAnnotationSnapshotV1(
                    rollout_id="rollout-a",
                    annotation_revision=2,
                ),
            )
        ),
        repository=manifests,
        artifact_sink=sink,
    )
    coordinator = ExportCoordinator(
        source=InMemoryExportSource([_step()]),
        sink=sink,
        exporters=[InMemoryLanceSnapshotExporter()],
    )
    launcher = InMemoryWorkflowLauncher()
    audit = InMemoryExportAuditRecorder()
    monkeypatch.setattr(router_module, "_publisher", publisher)
    monkeypatch.setattr(router_module, "_export_coordinator", coordinator)
    monkeypatch.setattr(router_module, "_audit_recorder", audit)
    monkeypatch.setattr(router_module, "get_launcher", lambda: launcher)
    monkeypatch.setattr(workflow_module, "get_launcher", lambda: launcher)

    app = FastAPI()
    app.include_router(publishing_router)
    app.include_router(workflow_router)
    current: dict[str, AuthContext | None] = {"auth": None}

    @app.middleware("http")
    async def install_verified_context(request: Request, call_next):  # type: ignore[no-untyped-def]
        request.state.auth_context = current["auth"]
        token = bind_request_context(RequestContext(organization_id="org-a", region_code="region-a"))
        try:
            return await call_next(request)
        finally:
            reset_request_context(token)

    @app.exception_handler(ProblemException)
    async def problem_handler(_: Request, exc: ProblemException) -> JSONResponse:
        return JSONResponse(
            status_code=exc.problem.status,
            content=exc.problem.model_dump(mode="json", exclude_none=True),
            media_type="application/problem+json",
        )

    with TestClient(app) as client:
        yield client, current, audit


def _publisher_auth(project_id: str = "project-a", *, upload_operator: bool = False) -> AuthContext:
    permissions = {"upload.manage"} if upload_operator else {
        "dataset_version.publish", "data_schema.publish", "export.read", "export.create", "export.download"
    }
    return AuthContext(
        subject_id="publisher-a", project_ids=frozenset({project_id}),
        region_codes=frozenset({"region-a"}), organization_ids=frozenset({"org-a"}),
        scope_pairs=frozenset({(project_id, None), (project_id, "region-a")}),
        organization_scope_triples=frozenset({("org-a", project_id, None), ("org-a", project_id, "region-a")}),
        scoped_capabilities=frozenset((project_id, key) for key in permissions),
        organization_scoped_capabilities=frozenset(("org-a", project_id, key) for key in permissions),
    )


def _export_url(job_id: str | None = None) -> str:
    base = "/api/v1/datasets/dataset-a/versions/v1/exports"
    return base if job_id is None else f"{base}/{job_id}"


@pytest.mark.parametrize("stage,expected_count", [("annotated", 1), ("dataset", 21)])
def test_eligibility_uses_stage_and_never_publishes(
    export_api, monkeypatch: pytest.MonkeyPatch, stage: str, expected_count: int
) -> None:
    from unittest.mock import Mock

    import hc_data_platform.dataset_registry.router as dataset_router
    import hc_data_platform.publishing.router as router_module

    client, current, _ = export_api
    current["auth"] = _publisher_auth()
    sample = router_module._publisher._catalog.rollouts[0]
    catalog = InMemoryCatalogSnapshot(
        tuple(sample.model_copy(update={"rollout_id": f"rollout-{i}"}) for i in range(21))
    )
    manifests = InMemoryPublishedManifestRepository()
    sink = InMemoryArtifactSink()
    publisher = DatasetPublisher(
        catalog=catalog,
        annotations=InMemoryAnnotationSnapshot(
            [ApprovedAnnotationSnapshotV1(rollout_id="rollout-20", annotation_revision=1)]
        ),
        repository=manifests,
        artifact_sink=sink,
    )
    monkeypatch.setattr(router_module, "_publisher", publisher)
    bindings = {f"episode-{i}": f"rollout-{i}" for i in range(21)}
    monkeypatch.setattr(
        dataset_router,
        "get_dataset_page_service",
        lambda: Mock(export_episode_bindings=Mock(return_value=bindings)),
    )
    response = client.get(
        "/api/v1/datasets/dataset-a/versions/version_lance_1/export-eligibility",
        params={"project_id": "project-a", "data_stage": stage},
    )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    result = response.json()
    assert result["data_stage"] == stage
    assert len(result["eligible_episode_ids"]) == expected_count
    assert "episode-20" in result["eligible_episode_ids"]
    assert not manifests._manifests and not sink.artifacts
    current["auth"] = _publisher_auth("foreign-project")
    assert (
        client.get(
            "/api/v1/datasets/dataset-a/versions/version_lance_1/export-eligibility",
            params={"project_id": "project-a", "data_stage": stage},
        ).status_code
        == 403
    )


def test_dataset_stage_exports_unannotated_rows_without_publishing(export_api, monkeypatch) -> None:
    import hc_data_platform.publishing.router as router_module

    client, current, _ = export_api
    current["auth"] = _publisher_auth()
    publisher = router_module._publisher
    monkeypatch.setattr(publisher, "_annotations", InMemoryAnnotationSnapshot())
    url = "/api/v1/datasets/dataset-a/versions/version_lance_1/exports"
    rejected = client.post(
        url,
        json={"project_id": "project-a", "format": "lance_snapshot"},
        headers={"Idempotency-Key": "requires-approval"},
    )
    assert rejected.status_code == 422
    created = client.post(
        url,
        json={"project_id": "project-a", "format": "lance_snapshot", "data_stage": "dataset"},
        headers={"Idempotency-Key": "dataset-without-approval"},
    )
    assert created.status_code == 202
    assert created.json()["status"] == "SUCCEEDED"
    assert created.json()["result"]["row_count"] == 1
    download = client.get(f"{url}/{created.json()['job_id']}/download", params={"project_id": "project-a"})
    assert download.status_code == 200, download.text
    manifest = publisher.dataset_export_manifest(
        PublishDatasetRequestV1(
            project_id="project-a",
            dataset_id="dataset-a",
            dataset_version="version_lance_1",
            base_lance_version="1",
        )
    )
    assert manifest.data_stage is ExportDataStage.DATASET
    assert manifest.rollouts[0].annotation_revision is None
    assert manifest.annotations_uri == ""
    assert (
        publisher._repository.get(
            project_id="project-a", dataset_id="dataset-a", dataset_version="version_lance_1"
        )
        is None
    )


def test_dataset_export_retry_preserves_stage_and_snapshot(export_api, monkeypatch) -> None:
    import hc_data_platform.publishing.router as router_module

    client, current, _ = export_api
    current["auth"] = _publisher_auth()
    monkeypatch.setattr(router_module._publisher, "_annotations", InMemoryAnnotationSnapshot())
    original_export = router_module._export_coordinator.export
    attempts = []

    def fail_once(manifest, **kwargs):
        attempts.append(manifest)
        if len(attempts) == 1:
            raise RuntimeError("Transient export failure")
        return original_export(manifest, **kwargs)

    monkeypatch.setattr(router_module._export_coordinator, "export", fail_once)
    url = "/api/v1/datasets/dataset-a/versions/version_lance_1/exports"
    created = client.post(
        url,
        json={"project_id": "project-a", "format": "lance_snapshot", "data_stage": "dataset"},
        headers={"Idempotency-Key": "dataset-retry-start"},
    )
    assert created.status_code == 202 and created.json()["status"] == "FAILED"
    retried = client.post(
        f"{url}/{created.json()['job_id']}:retry",
        params={"project_id": "project-a"},
        headers={"Idempotency-Key": "dataset-retry"},
    )
    assert retried.status_code == 202 and retried.json()["status"] == "SUCCEEDED"
    assert attempts[0] == attempts[1]
    assert attempts[1].data_stage is ExportDataStage.DATASET


@pytest.mark.parametrize("upload_operator", [False, True])
def test_first_export_materializes_missing_ready_lance_manifest(
    export_api: tuple[TestClient, dict[str, AuthContext | None], InMemoryExportAuditRecorder],
    upload_operator: bool,
) -> None:
    client, current, _audit = export_api
    current["auth"] = _publisher_auth(upload_operator=upload_operator)

    created = client.post(
        "/api/v1/datasets/dataset-a/versions/version_lance_1/exports",
        json={"project_id": "project-a", "format": "lance_snapshot"},
        headers={"Idempotency-Key": "first-ready-export"},
    )

    if upload_operator:
        assert created.status_code == 403
        assert created.json()["code"] == "CAPABILITY_REQUIRED"
        return
    assert created.status_code == 202
    assert created.json()["status"] == "SUCCEEDED"
    assert created.json()["dataset_version"] == "version_lance_1"
    assert created.json()["result"]["media_type"] == "application/zip"


def test_missing_non_lance_publication_is_not_inferred(
    export_api: tuple[TestClient, dict[str, AuthContext | None], InMemoryExportAuditRecorder],
) -> None:
    client, current, _audit = export_api
    current["auth"] = _publisher_auth()

    response = client.post(
        "/api/v1/datasets/dataset-a/versions/custom-version/exports",
        json={"project_id": "project-a", "format": "lance_snapshot"},
        headers={"Idempotency-Key": "unknown-version-export"},
    )

    assert response.status_code == 404
    assert response.json()["code"] == "DATASET_VERSION_NOT_FOUND"


@pytest.mark.parametrize("upload_operator", [False, True])
def test_export_job_is_idempotent_redacts_worker_locators_and_reauthorizes_download(
    export_api: tuple[TestClient, dict[str, AuthContext | None], InMemoryExportAuditRecorder],
    upload_operator: bool,
) -> None:
    client, current, audit = export_api
    anonymous = client.post(
        _export_url(),
        json={"project_id": "project-a", "format": "lance_snapshot"},
        headers={"Idempotency-Key": "export-1"},
    )
    assert anonymous.status_code == 401

    current["auth"] = _publisher_auth(upload_operator=upload_operator)
    created = client.post(
        _export_url(),
        json={"project_id": "project-a", "format": "lance_snapshot"},
        headers={"Idempotency-Key": "export-1"},
    )
    if upload_operator:
        assert created.status_code == 403
        assert created.json()["code"] == "CAPABILITY_REQUIRED"
        return
    assert created.status_code == 202
    assert created.headers["cache-control"] == "no-store"
    assert created.headers["location"].endswith(created.json()["job_id"])
    assert created.json()["status"] == "SUCCEEDED"
    assert created.json()["progress"] == {
        "phase": "completed",
        "completed_phases": 3,
        "total_phases": 3,
    }
    assert "artifact_uri" not in created.text
    assert "download_uri" not in created.text
    job_id = created.json()["job_id"]

    replay = client.post(
        _export_url(),
        json={"project_id": "project-a", "format": "lance_snapshot"},
        headers={"Idempotency-Key": "export-1"},
    )
    assert replay.status_code == 202
    assert replay.json()["job_id"] == job_id

    status = client.get(_export_url(job_id), params={"project_id": "project-a"})
    assert status.status_code == 200
    assert status.json()["result"]["row_count"] == 1
    assert "artifact_uri" not in status.text
    assert "download_uri" not in status.text

    generic = client.get(f"/api/v1/jobs/{job_id}")
    assert generic.status_code == 200
    assert "artifact_uri" not in generic.text
    assert "download_uri" not in generic.text

    download = client.get(f"{_export_url(job_id)}/download", params={"project_id": "project-a"})
    assert download.status_code == 200
    assert download.headers["cache-control"] == "no-store"
    assert download.json()["download_url"].startswith("memory://download/")
    assert download.json()["media_type"] == "application/zip"
    assert ".zip" in download.json()["download_url"]
    assert len(audit.events) == 1
    event = audit.events[0]
    assert event.job_id == job_id
    assert event.actor_id == "publisher-a"
    assert event.artifact_content_hash == download.json()["artifact_content_hash"]
    assert "memory://" not in repr(event)

    repeated_download = client.get(
        f"{_export_url(job_id)}/download", params={"project_id": "project-a"}
    )
    assert repeated_download.status_code == 200
    assert len(audit.events) == 2
    assert all(item.job_id == job_id for item in audit.events)

    current["auth"] = _publisher_auth("project-b", upload_operator=upload_operator)
    denied = client.get(f"{_export_url(job_id)}/download", params={"project_id": "project-a"})
    assert denied.status_code == 403
    assert len(audit.events) == 2


def test_export_read_create_and_scoped_download_are_independent(export_api):
    client, current, audit = export_api
    base = _publisher_auth()

    def grant(*keys):
        current["auth"] = replace(
            base, scoped_capabilities=frozenset(),
            organization_scoped_capabilities=frozenset(("org-a", "project-a", key) for key in keys),
        )

    command = {"project_id": "project-a", "format": "lance_snapshot"}
    headers = {"Idempotency-Key": "export-independent"}
    params = {"project_id": "project-a"}
    grant("dataset_version.publish")
    assert client.post(_export_url(), json=command, headers=headers).status_code == 403
    grant("export.create")
    new_version = "/api/v1/datasets/dataset-a/versions/version_lance_1/exports"
    assert client.post(new_version, json=command, headers=headers).status_code == 403
    created = client.post(_export_url(), json=command, headers=headers)
    assert created.status_code == 202
    job_id = created.json()["job_id"]
    status_url = _export_url(job_id)
    download_url = f"{status_url}/download"
    grant("dataset.read")
    assert client.get(f"/api/v1/jobs/{job_id}").status_code == 403
    listing = client.get("/api/v1/jobs", params=params)
    assert listing.status_code == 200 and listing.json()["items"] == []
    manifest_url = _export_url().removesuffix("/exports")
    grant("role.observer")
    assert client.post(_export_url(), json=command, headers=headers).status_code == 403
    assert client.get(manifest_url, params=params).status_code == 403
    assert client.get(f"/api/v1/jobs/{job_id}").status_code == 200
    listing = client.get("/api/v1/jobs", params=params)
    assert listing.json()["total"] == 1
    assert all(key not in listing.text for key in ("artifact_uri", "download_uri", "frozen_manifest"))
    assert client.post(f"/api/v1/jobs/{job_id}:cancel").status_code == 403
    assert client.get(status_url, params=params).status_code == 200
    assert client.get(download_url, params=params).status_code == 403
    grant(f"export.download/version:other:{created.json()['dataset_version']}")
    assert client.get(download_url, params=params).status_code == 403
    grant("export.download/dataset:dataset-a")
    assert client.get(download_url, params=params).status_code == 200
    grant(f"export.download/version:dataset-a:{created.json()['dataset_version']}")
    assert client.get(download_url, params=params).status_code == 200
    grant("export.read")
    assert client.get(download_url, params=params).status_code == 403
    grant("dataset_version.download_manifest/dataset:dataset-a")
    assert client.get(manifest_url, params=params).status_code == 200
    assert client.get(download_url, params=params).status_code == 403
    assert len(audit.events) == 2


def test_failed_export_can_be_retried_but_success_cannot(
    export_api: tuple[TestClient, dict[str, AuthContext | None], InMemoryExportAuditRecorder],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, current, _ = export_api
    import hc_data_platform.publishing.router as router_module

    current["auth"] = _publisher_auth()

    class UnavailableWorker(InMemoryLanceSnapshotExporter):
        def export(self, **kwargs):
            raise problem(
                status=503,
                code="EXPORTER_UNAVAILABLE",
                title="Export worker is unavailable",
                detail="Worker temporarily offline",
            )

    unavailable = ExportCoordinator(
        source=InMemoryExportSource([_step()]),
        sink=InMemoryArtifactSink(),
        exporters=[UnavailableWorker()],
    )
    monkeypatch.setattr(router_module, "_export_coordinator", unavailable)
    failed = client.post(
        _export_url(),
        json={"project_id": "project-a", "format": "lance_snapshot"},
        headers={"Idempotency-Key": "initial-failure"},
    )
    assert failed.status_code == 202
    assert failed.json()["status"] == "FAILED"
    assert failed.json()["error_code"] == "EXPORTER_UNAVAILABLE"
    assert failed.json()["error_message"] == "Export worker is unavailable"

    sink = InMemoryArtifactSink()
    monkeypatch.setattr(
        router_module,
        "_export_coordinator",
        ExportCoordinator(
            source=InMemoryExportSource([_step()]),
            sink=sink,
            exporters=[InMemoryLanceSnapshotExporter()],
        ),
    )
    retry = client.post(
        f"{_export_url(failed.json()['job_id'])}:retry",
        params={"project_id": "project-a"},
        headers={"Idempotency-Key": "retry-1"},
    )
    assert retry.status_code == 202
    assert retry.json()["status"] == "SUCCEEDED"
    assert retry.json()["job_id"] != failed.json()["job_id"]

    rejected = client.post(
        f"{_export_url(retry.json()['job_id'])}:retry",
        params={"project_id": "project-a"},
        headers={"Idempotency-Key": "retry-2"},
    )
    assert rejected.status_code == 409
    assert rejected.json()["code"] == "EXPORT_RETRY_NOT_ALLOWED"


def test_running_export_cancel_is_idempotent_and_cancelled_job_can_retry(
    export_api: tuple[TestClient, dict[str, AuthContext | None], InMemoryExportAuditRecorder],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, current, _ = export_api
    import hc_data_platform.publishing.router as router_module
    import hc_data_platform.workflow.router as workflow_module

    launcher = PendingInMemoryWorkflowLauncher()
    monkeypatch.setattr(router_module, "get_launcher", lambda: launcher)
    monkeypatch.setattr(workflow_module, "get_launcher", lambda: launcher)
    current["auth"] = _publisher_auth()
    created = client.post(
        _export_url(),
        json={"project_id": "project-a", "format": "lance_snapshot"},
        headers={"Idempotency-Key": "cancel-1"},
    )
    assert created.status_code == 202
    assert created.json()["status"] == "RUNNING"
    assert created.json()["progress"] == {
        "phase": "materializing",
        "completed_phases": 1,
        "total_phases": 3,
    }
    job_id = created.json()["job_id"]

    cancelled = client.post(
        f"{_export_url(job_id)}:cancel",
        params={"project_id": "project-a"},
    )
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "CANCELLED"
    assert cancelled.json()["cancellation_requested"] is True
    assert cancelled.headers["cache-control"] == "no-store"

    repeated_cancel = client.post(
        f"{_export_url(job_id)}:cancel",
        params={"project_id": "project-a"},
    )
    assert repeated_cancel.status_code == 200
    assert repeated_cancel.json() == cancelled.json()

    retry = client.post(
        f"{_export_url(job_id)}:retry",
        params={"project_id": "project-a"},
        headers={"Idempotency-Key": "cancel-retry-1"},
    )
    assert retry.status_code == 202
    assert retry.json()["status"] == "RUNNING"
    assert retry.json()["job_id"] != job_id


def test_episode_export_reads_only_selection_and_retry_preserves_it(export_api, monkeypatch):
    import io
    import json
    import zipfile
    from types import SimpleNamespace

    import hc_data_platform.dataset_registry.router as datasets
    import hc_data_platform.publishing.router as exports
    from hc_data_platform.core.context import RequestContext
    from hc_data_platform.publishing.exporters import LanceSnapshotExporter

    client, current, _ = export_api
    current["auth"] = _publisher_auth()
    parent = _manifest()
    parent = parent.model_copy(
        update={
            "rollouts": (
                *parent.rollouts,
                parent.rollouts[0].model_copy(update={"rollout_id": "rollout-b"}),
            )
        }
    )
    monkeypatch.setattr(exports._publisher, "get", lambda **_: parent)
    monkeypatch.setattr(
        exports,
        "current_request_context",
        lambda: RequestContext(
            organization_id="org-a", project_id="project-a", region_code="region-a"
        ),
    )
    monkeypatch.setattr(
        datasets,
        "get_dataset_page_service",
        lambda: SimpleNamespace(
            export_rollout_ids=lambda **kwargs: tuple(
                "rollout-" + value.removeprefix("episode-") for value in kwargs["episode_ids"]
            )
        ),
    )
    sink = InMemoryArtifactSink()
    source = InMemoryExportSource([_step(), _step().model_copy(update={"rollout_id": "rollout-b"})])
    coordinator = ExportCoordinator(source=source, sink=sink, exporters=[LanceSnapshotExporter()])
    monkeypatch.setattr(exports, "_export_coordinator", coordinator)
    selected = {"project_id": "project-a", "format": "lance_snapshot", "episode_ids": ["episode-b"]}
    first = client.post(_export_url(), json=selected, headers={"Idempotency-Key": "same-key"})
    assert first.status_code == 202, first.text
    assert first.json()["status"] == "SUCCEEDED", first.text
    assert first.json()["result"]["row_count"] == 1
    first_id = first.json()["job_id"]
    record = exports.get_launcher().get(first_id)
    assert record.result["export_selection"]["rollout_ids"] == ["rollout-b"]
    artifact = sink.get_published(record.result["export"]["artifact_uri"])
    with zipfile.ZipFile(io.BytesIO(artifact)) as archive:
        metadata = json.loads(archive.read("snapshot-manifest.json"))
        assert metadata["row_count"] == 1
    # A different selection must neither deduplicate to the first job nor reuse its artifact.
    second = client.post(
        _export_url(),
        json={**selected, "episode_ids": ["episode-a"]},
        headers={"Idempotency-Key": "same-key"},
    )
    assert second.json()["job_id"] != first_id
    assert (
        second.json()["result"]["artifact_content_hash"]
        != first.json()["result"]["artifact_content_hash"]
    )
    launcher = exports.get_launcher()
    launcher._jobs[first_id] = record.model_copy(update={"status": JobStatus.TECHNICAL_FAILED})
    retried = client.post(
        f"{_export_url(first_id)}:retry",
        params={"project_id": "project-a"},
        headers={"Idempotency-Key": "retry-selected"},
    )
    assert retried.json()["status"] == "SUCCEEDED", retried.text
    assert retried.json()["result"]["row_count"] == 1
    assert (
        retried.json()["result"]["artifact_content_hash"]
        == first.json()["result"]["artifact_content_hash"]
    )
    for ids in ([], ["episode-missing"]):
        invalid = client.post(
            _export_url(),
            json={**selected, "episode_ids": ids},
            headers={"Idempotency-Key": "invalid"},
        )
        assert invalid.status_code == 422
    launcher._jobs[first_id] = record.model_copy(
        update={"status": JobStatus.CANCELLED, "result": None}
    )
    unsafe_retry = client.post(
        f"{_export_url(first_id)}:retry",
        params={"project_id": "project-a"},
        headers={"Idempotency-Key": "missing-selection"},
    )
    assert unsafe_retry.status_code == 409
    assert unsafe_retry.json()["code"] == "EXPORT_SELECTION_UNAVAILABLE"
