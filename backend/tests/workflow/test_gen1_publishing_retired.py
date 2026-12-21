"""Verify retired Gen-1 publishing/export activities fail non-retryably without Gen-1 ports."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone

import pytest
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from hc_data_platform.workflow.activities import (
    ActivityDependencies,
    configure_activity_dependencies,
    export_dataset,
    publish_dataset,
    reconcile_publication,
)
from hc_data_platform.workflow.activity_runtime import current_activity_dependencies
from hc_data_platform.workflow.internal.publication_contracts import (
    PublishDatasetRequestV1,
    PublishedDatasetManifestV1,
    PublishedRolloutV1,
    StepRangeV1,
)
from hc_data_platform.workflow.models import (
    ExportActivityInput,
    PublishActivityInput,
    PublishReconciliationActivityInput,
)


def _publish_request() -> PublishDatasetRequestV1:
    return PublishDatasetRequestV1(
        project_id="project-a",
        dataset_id="dataset-a",
        dataset_version="v1",
        base_lance_version="lance-v1",
    )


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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("activity_fn", "build_request"),
    [
        pytest.param(
            publish_dataset,
            lambda: PublishActivityInput(request=_publish_request()),
            id="publish_dataset",
        ),
        pytest.param(
            export_dataset,
            lambda: ExportActivityInput(
                manifest=_manifest(),
                format="metadata_json",
                attempt_id="retired-attempt",
            ),
            id="export_dataset",
        ),
        pytest.param(
            reconcile_publication,
            lambda: PublishReconciliationActivityInput(request=_publish_request()),
            id="reconcile_publication",
        ),
    ],
)
async def test_retired_gen1_activities_raise_non_retryable_application_error(
    activity_fn: object,
    build_request: Callable[[], object],
) -> None:
    previous = current_activity_dependencies()
    configure_activity_dependencies(
        ActivityDependencies(
            publisher=None,
            exporter=None,
            publication_reconciler=None,
        )
    )
    try:
        with pytest.raises(ApplicationError) as exc_info:
            await ActivityEnvironment().run(activity_fn, build_request())
    finally:
        configure_activity_dependencies(previous)

    assert exc_info.value.type == "GEN1_PUBLISHING_RETIRED"
    assert exc_info.value.non_retryable is True
