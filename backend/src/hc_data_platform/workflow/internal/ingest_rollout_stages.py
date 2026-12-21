"""Commit, aligned-media staging, and annotation stages for IngestRolloutWorkflow."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.exceptions import (
    ActivityError,
    ApplicationError,
)
from temporalio.workflow import ActivityCancellationType

with workflow.unsafe.imports_passed_through():
    from hc_data_platform.aligned_media.models import (
        AlignedMediaArtifactV1,
        AlignedMediaGenerationRequestV1,
        AlignmentStagingArtifactV1,
    )

    from ..models import (
        AlignedBundleCommitActivityInput,
        AlignedBundleCommitActivityOutput,
        AlignedMediaActivityInput,
        compact_dataset_version_summary,
        AlignedMediaActivityOutput,
        AlignmentActivityInput,
        AlignmentActivityOutput,
        AutomaticAnnotationActivityInput,
        FrameSelectionManifestRefV1,
        IngestRolloutWorkflowInput,
        JobRecord,
        JobStatus,
        PreparedAlignedMediaV1,
        PreparedBundleCommitActivityInput,
        ProjectionCleanupActivityInput,
        ProjectionCleanupActivityOutput,
        ProjectionMaterializationActivityInput,
        ProjectionMaterializationActivityOutput,
    )
    from ..names import (
        CLEANUP_INGEST_PROJECTION_ACTIVITY,
        COMMIT_ALIGNED_BUNDLE_ACTIVITY,
        COMMIT_PREPARED_BUNDLE_ACTIVITY,
        CREATE_ALIGNED_MEDIA_ACTIVITY,
        MATERIALIZE_INGEST_PROJECTION_ACTIVITY,
        PREPARE_ALIGNED_MEDIA_ACTIVITY,
    )
    from ..temporal_support import (
        LONG_ACTIVITY,
        STANDARD_ACTIVITY,
        _create_optional_annotation,
        _error_code,
        _execute_activity,
    )



class _IngestRolloutStagesMixin:
    async def _commit_and_publish(
        self,
        request: IngestRolloutWorkflowInput,
        *,
        native: bool,
        aligned: AlignmentActivityOutput,
        alignment_request: AlignmentActivityInput,
        alignment_staging: AlignmentStagingArtifactV1,
        manifest: Any,
        frame_selection: FrameSelectionManifestRefV1 | None,
        common_result: dict[str, Any],
        media_artifacts: list[AlignedMediaArtifactV1],
        prepared_media: list[PreparedAlignedMediaV1],
        cleanup_state: dict[str, bool],
    ) -> JobRecord:
        if native:
            self._stage("episode_commit")
            await self._persist_job(request)
            committed = await _execute_activity(
                COMMIT_ALIGNED_BUNDLE_ACTIVITY,
                AlignedBundleCommitActivityInput(
                    alignment=alignment_request,
                    staged_manifest=aligned.staged_manifest,
                    alignment_staging=aligned.alignment_staging,
                    package_plan=aligned.native_package_plan,
                    expected_camera_ids=tuple(camera.topic for camera in manifest.cameras),
                    media_artifacts=(),
                ),
                AlignedBundleCommitActivityOutput,
                LONG_ACTIVITY,
                cancellation_type=ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
            )
        else:
            self._stage("aligned_media")
            await self._persist_job(request)
            if request.organization_id is None:
                raise ApplicationError(
                    "aligned media generation requires an organization scope",
                    type="ORGANIZATION_SCOPE_MISSING",
                    non_retryable=True,
                )
            media_inputs = tuple(
                AlignedMediaActivityInput(
                    organization_id=request.organization_id,
                    region_code=request.region_code,
                    request=AlignedMediaGenerationRequestV1(
                        project_id=request.project_id,
                        dataset_id=request.dataset_id,
                        rollout_id=request.rollout_id,
                        expected_dataset_version=aligned.expected_dataset_version,
                        camera_id=camera.topic,
                        source_sha256=request.verification.source_sha256,
                        alignment=aligned.alignment_staging,
                        profile_id=(
                            "original-video-reference-v1"
                            if camera.topic in aligned.alignment_staging.original_videos
                            else "canonical-depth-mm-hevc-v1"
                            if camera.depth_unit == "mm"
                            else "canonical-h264-crf20-v1"
                        ),
                    ),
                )
                for camera in manifest.cameras
            )
            if request.parallel_preparation:
                for offset in range(0, len(media_inputs), 2):
                    results = await asyncio.gather(
                        *(
                            _execute_activity(
                                PREPARE_ALIGNED_MEDIA_ACTIVITY,
                                item,
                                PreparedAlignedMediaV1,
                                LONG_ACTIVITY,
                                task_queue=request.media_task_queue,
                                cancellation_type=ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
                            )
                            for item in media_inputs[offset : offset + 2]
                        ),
                        return_exceptions=True,
                    )
                    prepared_media.extend(
                        item for item in results if isinstance(item, PreparedAlignedMediaV1)
                    )
                    failure = next(
                        (item for item in results if isinstance(item, BaseException)), None
                    )
                    if failure is not None:
                        raise failure
                self._stage("lance_commit")
                await self._persist_job(request)
                version_conflicts = 0
                while True:
                    try:
                        committed = await _execute_activity(
                            COMMIT_PREPARED_BUNDLE_ACTIVITY,
                            PreparedBundleCommitActivityInput(
                                alignment=alignment_request,
                                staged_manifest=aligned.staged_manifest,
                                alignment_staging=alignment_staging,
                                expected_camera_ids=tuple(
                                    camera.topic for camera in manifest.cameras
                                ),
                                prepared_media=tuple(prepared_media),
                            ),
                            AlignedBundleCommitActivityOutput,
                            LONG_ACTIVITY,
                            cancellation_type=ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
                        )
                        break
                    except ActivityError as exc:
                        code = _error_code(exc)
                        if code == "ALIGNED_MEDIA_VERSION_CONFLICT" and version_conflicts < 3:
                            # An older external writer may still commit independently.
                            # Rebind the staged video; never decode or encode it again.
                            version_conflicts += 1
                        elif code != "INGEST_COMMIT_PENDING":
                            raise
                        await workflow.sleep(timedelta(seconds=2))
            else:
                for offset in range(0, len(media_inputs), 2):
                    batch = media_inputs[offset : offset + 2]
                    results = await asyncio.gather(
                        *(
                            _execute_activity(
                                CREATE_ALIGNED_MEDIA_ACTIVITY,
                                item,
                                AlignedMediaActivityOutput,
                                LONG_ACTIVITY,
                                task_queue=request.media_task_queue,
                            )
                            for item in batch
                        ),
                        return_exceptions=True,
                    )
                    media_artifacts.extend(
                        item.artifact
                        for item in results
                        if isinstance(item, AlignedMediaActivityOutput)
                    )
                    batch_failure = next(
                        (item for item in results if isinstance(item, BaseException)),
                        None,
                    )
                    if batch_failure is not None:
                        raise batch_failure
                expected_camera_ids = tuple(camera.topic for camera in manifest.cameras)
                if (
                    len(expected_camera_ids) != len(set(expected_camera_ids))
                    or {artifact.camera_id for artifact in media_artifacts}
                    != set(expected_camera_ids)
                    or len(media_artifacts) != len(expected_camera_ids)
                    or any(
                        artifact.status.value != "READY"
                        or artifact.frame_count != aligned.staged_manifest.row_count
                        or artifact.fps != 30
                        or artifact.timeline is None
                        or artifact.timeline.frame_count != aligned.staged_manifest.row_count
                        or artifact.timeline.first_step != 0
                        or artifact.timeline.pts_time_base_numerator != 1
                        or artifact.timeline.pts_time_base_denominator != 30
                        or abs(
                            artifact.duration_seconds - aligned.staged_manifest.row_count / 30
                        )
                        > 1 / 30
                        for artifact in media_artifacts
                    )
                ):
                    raise ApplicationError(
                        "all camera MP4 receipts must be READY and timeline-identical",
                        type="ALIGNED_MEDIA_BUNDLE_INCOMPLETE",
                        non_retryable=True,
                    )
                self._stage("lance_commit")
                await self._persist_job(request)
                committed = await _execute_activity(
                    COMMIT_ALIGNED_BUNDLE_ACTIVITY,
                    AlignedBundleCommitActivityInput(
                        alignment=alignment_request,
                        staged_manifest=aligned.staged_manifest,
                        alignment_staging=aligned.alignment_staging,
                        expected_dataset_version=aligned.expected_dataset_version,
                        expected_camera_ids=expected_camera_ids,
                        media_artifacts=tuple(media_artifacts),
                    ),
                    AlignedBundleCommitActivityOutput,
                    LONG_ACTIVITY,
                    cancellation_type=ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
                )
        cleanup_state["bundle_committed"] = True
        derived = committed.derived_ready
        writer_result = {
            "dataset_version": compact_dataset_version_summary(committed.version),
            "derived_ready": derived.model_dump(mode="json"),
            "viewer_target": committed.viewer_target.model_dump(mode="json"),
        }
        if (
            derived.project_id != request.project_id
            or derived.dataset_id != request.dataset_id
            or derived.rollout_id != request.rollout_id
        ):
            raise ApplicationError(
                "DerivedReady lineage does not match ingest workflow input",
                type="VALIDATION_FAILED",
                non_retryable=True,
            )
        self._stage("annotation_task")
        await self._persist_job(request)
        if (
            frame_selection is not None
            and frame_selection.selected_group_count > frame_selection.source_frame_count
        ):
            # Older histories may contain signal timestamps as image groups.
            # Repair only their derived selection; the committed dataset and
            # camera media must not be generated/committed a second time.
            source = request.quality.source
            if source is None or source.lerobot is not None:
                raise ApplicationError(
                    "invalid legacy sampling reference has no MCAP repair source",
                    type="VALIDATION_FAILED",
                    non_retryable=True,
                )
            repaired = await _execute_activity(
                MATERIALIZE_INGEST_PROJECTION_ACTIVITY,
                ProjectionMaterializationActivityInput(
                    source=source.model_copy(update={"materialization": None})
                ),
                ProjectionMaterializationActivityOutput,
                LONG_ACTIVITY,
            )
            if repaired.source.materialization is None:
                raise ApplicationError(
                    "sampling repair produced no materialization",
                    type="VALIDATION_FAILED",
                    non_retryable=True,
                )
            frame_selection = repaired.source.materialization.frame_selection
            await _execute_activity(
                CLEANUP_INGEST_PROJECTION_ACTIVITY,
                ProjectionCleanupActivityInput(source=repaired.source),
                ProjectionCleanupActivityOutput,
                STANDARD_ACTIVITY,
            )
        annotation_input = AutomaticAnnotationActivityInput(
            organization_id=request.organization_id,
            project_id=request.project_id,
            region_code=request.region_code,
            rollout_id=request.rollout_id,
            dataset_id=request.dataset_id,
            dataset_version=derived.dataset_version,
            **(
                {"data_ref": derived.data, "lance_version": None}
                if native
                else {"lance_version": derived.lance_version}
            ),
            dataset_schema_snapshot_id=request.alignment.schema_snapshot_id,
            base_step_count=derived.step_count,
            source_workflow_id=workflow.info().workflow_id,
            frame_selection=(
                None
                if frame_selection is None
                or not frame_selection.camera_set
                or frame_selection.selected_group_count < 1
                or frame_selection.source_frame_count < 1
                else {
                    **frame_selection.model_dump(mode="json"),
                    "source_sha256": request.verification.source_sha256,
                }
            ),
        )
        annotation_task, annotation_state = await _create_optional_annotation(annotation_input)
        return await self._finish_and_persist(
            request,
            JobStatus.SUCCEEDED,
            result={
                **common_result,
                "alignment": aligned.staged_manifest.model_dump(mode="json"),
                "derived": writer_result.get("derived_ready"),
                "dataset_version": writer_result.get("dataset_version"),
                "viewer_target": writer_result.get("viewer_target"),
                "annotation_task": annotation_task.model_dump(mode="json"),
                **annotation_state,
                "aligned_media_count": (
                    len(aligned.native_package_plan.feature_mapping)
                    if native
                    else len(prepared_media)
                    if request.parallel_preparation
                    else len(media_artifacts)
                ),
                "training_eligible": not native if not annotation_state else False,
                **(
                    {"data_readable": True, "model_depth_training_support": "NOT_VALIDATED"}
                    if native
                    else {}
                ),
            },
        )

