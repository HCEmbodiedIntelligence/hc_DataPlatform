import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest
from temporalio.client import WorkflowHistory
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker

from hc_data_platform.workflow.activities import (
    ALL_ACTIVITIES,
    ActivityDependencies,
    configure_activity_dependencies,
)
from hc_data_platform.workflow.internal.publication_contracts import (
    ExportResultV1,
    PublishedDatasetManifestV1,
    PublishedRolloutV1,
    StepRangeV1,
)
from hc_data_platform.workflow.models import (
    ExportActivityInput,
    ExportPreflightActivityInput,
    ExportWorkflowInput,
    JobStatus,
)
from hc_data_platform.workflow.temporal_workflows import ExportWorkflow


def _manifest() -> PublishedDatasetManifestV1:
    return PublishedDatasetManifestV1(
        project_id="project-a",
        dataset_id="dataset-a",
        dataset_version="v1",
        base_lance_version="lance-v1",
        created_at=datetime(2026, 8, 20, tzinfo=timezone.utc),
        content_hash="a" * 64,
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


class MetadataExporter:
    format = "metadata_json"

    def __init__(self, version: str = "v1") -> None:
        self.version = version
        self.calls = 0

    def preflight(self, *, manifest: PublishedDatasetManifestV1) -> int:
        return len(manifest.rollouts)

    def export(self, *, manifest: PublishedDatasetManifestV1, attempt_id: str) -> ExportResultV1:
        self.calls += 1
        content = json.dumps({"hash": manifest.content_hash, "version": self.version}).encode()
        digest = hashlib.sha256(content).hexdigest()
        uri = (
            f"exports/{manifest.project_id}/{manifest.dataset_id}/{manifest.dataset_version}/"
            f"{self.format}/{self.version}.json"
        )
        return ExportResultV1(
            format=self.format,
            project_id=manifest.project_id,
            dataset_id=manifest.dataset_id,
            dataset_version=manifest.dataset_version,
            manifest_content_hash=manifest.content_hash,
            attempt_id=attempt_id,
            artifact_uri=uri,
            download_uri=f"https://example.invalid/{uri}",
            artifact_content_hash=digest,
            row_count=0,
            media_type="application/json",
        )


class _VersionedExportCoordinator:
    def __init__(self, *, exporters: list[MetadataExporter], read_steps_probe: Mock) -> None:
        self._exporters = {(e.format, e.version): e for e in exporters}
        self._read_steps_probe = read_steps_probe

    def preflight(
        self,
        manifest: PublishedDatasetManifestV1,
        *,
        format: str,
        implementation_version: str | None = None,
    ) -> int:
        exporter = self._resolve(format, implementation_version)
        return exporter.preflight(manifest=manifest)

    def export(
        self,
        manifest: PublishedDatasetManifestV1,
        *,
        format: str,
        implementation_version: str | None = None,
        attempt_id: str,
    ) -> ExportResultV1:
        exporter = self._resolve(format, implementation_version)
        return exporter.export(manifest=manifest, attempt_id=attempt_id)

    def verify_artifact(self, result: ExportResultV1) -> None:
        del result

    def _resolve(self, format: str, implementation_version: str | None) -> MetadataExporter:
        key = (format, implementation_version or "")
        if key not in self._exporters:
            raise KeyError("EXPORTER_UNAVAILABLE")
        return self._exporters[key]


@pytest.mark.asyncio
async def test_history_captured_before_version_freezing_still_replays():
    # Executed against committed 76150bb5 before these model/workflow changes.
    history = WorkflowHistory.from_json(
        "export:v1:project-a:dataset-a%2Fv1%2Flance_snapshot%2Flegacy-attempt",
        Path(__file__).with_name("fixtures").joinpath("export-workflow-legacy-v1.json").read_text(),
    )
    await Replayer(
        workflows=[ExportWorkflow], data_converter=pydantic_data_converter
    ).replay_workflow(history)


@pytest.mark.parametrize(
    "model", [ExportWorkflowInput, ExportPreflightActivityInput, ExportActivityInput]
)
def test_unversioned_history_input_preserves_legacy_wire_shape(model):
    fields = {"manifest": _manifest().model_dump(mode="json"), "format": "lance_snapshot"}
    if model is not ExportPreflightActivityInput:
        fields["attempt_id"] = "legacy-attempt"
    if model is ExportWorkflowInput:
        fields["selection"] = None
    loaded = model.model_validate(fields)
    assert loaded.implementation_version is None
    assert json.loads(loaded.model_dump_json()) == fields


@pytest.mark.asyncio
@pytest.mark.parametrize("retained", [True, False])
async def test_frozen_export_version_executes_and_replays_after_default_upgrade(retained):
    from hc_data_platform.core.errors import problem

    original, upgraded = MetadataExporter("v1"), MetadataExporter("v2")
    read_steps_probe = Mock(side_effect=AssertionError("This format requires only frozen metadata"))

    class _StrictCoordinator(_VersionedExportCoordinator):
        def _resolve(self, format: str, implementation_version: str | None) -> MetadataExporter:
            key = (format, implementation_version or "")
            if key not in self._exporters:
                raise problem(
                    status=409,
                    code="EXPORTER_UNAVAILABLE",
                    title="Exporter unavailable",
                    detail="Requested export implementation is unavailable",
                )
            return self._exporters[key]

    coordinator = _StrictCoordinator(
        exporters=[original, upgraded] if retained else [upgraded],
        read_steps_probe=read_steps_probe,
    )
    configure_activity_dependencies(ActivityDependencies(exporter=coordinator))
    environment = await WorkflowEnvironment.start_time_skipping(
        data_converter=pydantic_data_converter
    )
    try:
        async with Worker(
            environment.client,
            task_queue="export-version-tests",
            workflows=[ExportWorkflow],
            activities=list(ALL_ACTIVITIES),
        ):
            handle = await environment.client.start_workflow(
                ExportWorkflow.run,
                ExportWorkflowInput(
                    manifest=_manifest(),
                    format="metadata_json",
                    attempt_id="frozen-attempt",
                    implementation_version="v1",
                ),
                id=f"frozen-export-{retained}",
                task_queue="export-version-tests",
            )
            result = await handle.result()
            assert result.result["export_implementation"] == {
                "key": "metadata_json",
                "version": "v1",
            }
            if retained:
                assert result.status is JobStatus.SUCCEEDED
                assert original.calls == 1
            else:
                assert result.status is JobStatus.TECHNICAL_FAILED
                assert result.error_code == "EXPORTER_UNAVAILABLE"
                assert original.calls == 0
            assert upgraded.calls == 0
            read_steps_probe.assert_not_called()
            await Replayer(
                workflows=[ExportWorkflow], data_converter=pydantic_data_converter
            ).replay_workflow(await handle.fetch_history())
    finally:
        await environment.shutdown()
        configure_activity_dependencies(ActivityDependencies())
