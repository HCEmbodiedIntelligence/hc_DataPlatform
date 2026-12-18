"""Replay-safe Temporal workflow definitions for the data pipeline."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.exceptions import (
    ActivityError,
    ApplicationError,
    CancelledError,
    ChildWorkflowError,
)
from temporalio.workflow import ActivityCancellationType

with workflow.unsafe.imports_passed_through():
    from hc_data_platform.aligned_media.models import (
        AlignedMediaArtifactV1,
        AlignedMediaGenerationRequestV1,
        AlignmentStagingArtifactV1,
    )
    from hc_data_platform.annotation.models import AnnotationSubmission
    from hc_data_platform.annotation.validation import (
        TagValidationIssue,
        revision_content_hash,
        validate_tag_revision,
    )
    from hc_data_platform.publishing.models import export_format_key
    from hc_data_platform.quality.models import QualityStatus
    from hc_data_platform.verification.models import VerificationStatus

    from .models import (
        AlignedBundleCommitActivityInput,
        AlignedBundleCommitActivityOutput,
        AlignedMediaActivityInput,
        AlignedMediaActivityOutput,
        AlignedMediaCleanupActivityInput,
        AlignedMediaCleanupActivityOutput,
        AlignmentStagingCleanupActivityInput,
        AlignmentStagingCleanupActivityOutput,
        AnnotationReviewPreparationWorkflowInput,
        AutomaticAnnotationActivityInput,
        CatalogCommitActivityOutput,
        CatalogReconciliationActivityInput,
        CatalogReconciliationActivityOutput,
        CatalogReconciliationWorkflowInput,
        DatasetWriterWorkflowInput,
        ExportActivityInput,
        ExportActivityOutput,
        ExportArtifactVerificationActivityInput,
        ExportArtifactVerificationActivityOutput,
        ExportPreflightActivityInput,
        ExportPreflightActivityOutput,
        ExportWorkflowInput,
        FrameSelectionManifestRefV1,
        IngestRolloutWorkflowInput,
        IngestSourceProcessingActivityInput,
        IngestSourceProcessingActivityOutput,
        JobRecord,
        JobStatus,
        ManifestActivityOutput,
        PreparedAlignedMediaV1,
        PreparedBundleCommitActivityInput,
        ProjectionCleanupActivityInput,
        ProjectionCleanupActivityOutput,
        ProjectionMaterializationActivityInput,
        ProjectionMaterializationActivityOutput,
        PublishActivityInput,
        PublishActivityOutput,
        PublishDatasetWorkflowInput,
        PublishReconciliationActivityInput,
        PublishReconciliationActivityOutput,
        PublishReconciliationWorkflowInput,
        WorkflowJobPersistenceActivityInput,
    )
    from .names import (
        ANNOTATION_REVIEW_PREPARATION_WORKFLOW,
        CATALOG_RECONCILIATION_WORKFLOW,
        CLEANUP_ALIGNMENT_STAGING_ACTIVITY,
        CLEANUP_INGEST_PROJECTION_ACTIVITY,
        CLEANUP_UNCOMMITTED_ALIGNED_MEDIA_ACTIVITY,
        COMMIT_ALIGNED_BUNDLE_ACTIVITY,
        COMMIT_FRAGMENT_ACTIVITY,
        COMMIT_PREPARED_BUNDLE_ACTIVITY,
        CREATE_ALIGNED_MEDIA_ACTIVITY,
        DATASET_WRITER_WORKFLOW,
        EXPORT_DATASET_ACTIVITY,
        EXPORT_WORKFLOW,
        INGEST_ROLLOUT_WORKFLOW,
        MATERIALIZE_INGEST_PROJECTION_ACTIVITY,
        PARSE_MANIFEST_ACTIVITY,
        PERSIST_WORKFLOW_JOB_ACTIVITY,
        PREFLIGHT_EXPORT_ACTIVITY,
        PREPARE_ALIGNED_MEDIA_ACTIVITY,
        PROCESS_INGEST_SOURCE_ACTIVITY,
        PUBLISH_DATASET_ACTIVITY,
        PUBLISH_DATASET_WORKFLOW,
        PUBLISH_RECONCILIATION_WORKFLOW,
        RECONCILE_CATALOG_ACTIVITY,
        RECONCILE_PUBLICATION_ACTIVITY,
        RESERVE_INGEST_ACTIVITY,
        VERIFY_EXPORT_ARTIFACT_ACTIVITY,
    )

    from .temporal_support import (
        ACTIVITY_RETRY_POLICY,
        ActivityPolicy,
        COMMIT_ACTIVITY,
        INGEST_RETRYABLE_ERRORS,
        LONG_ACTIVITY,
        NON_RETRYABLE_ERROR_TYPES,
        STANDARD_ACTIVITY,
        _JobLifecycle,
        _create_optional_annotation,
        _datetime_ns,
        _error_code,
        _execute_activity,
        _is_cancellation,
    )
    from .continuous_workflows import (
        ContinuousRecordingEpisodeWorkflow,
        ContinuousRecordingQualityWorkflow,
        RetryEpisodeAnnotationWorkflow,
    )

@workflow.defn(name=INGEST_ROLLOUT_WORKFLOW)
class IngestRolloutWorkflow(_JobLifecycle):
    async def _persist_job(
        self, request: IngestRolloutWorkflowInput, *, terminal: bool = False
    ) -> None:
        if not self._job_persistence_enabled:
            return
        if (
            self._durable_recovery
            and not terminal
            and self._record().status not in {JobStatus.PENDING, JobStatus.RUNNING}
        ):
            # The dispatch guard must keep this Dataset occupied until cleanup
            # finishes and we decide whether another execution is required.
            return
        if request.organization_id is None:
            raise ApplicationError(
                "ingest workflow has no verified organization scope for job persistence",
                type="ORGANIZATION_SCOPE_MISSING",
                non_retryable=True,
            )
        await workflow.execute_local_activity(
            PERSIST_WORKFLOW_JOB_ACTIVITY,
            WorkflowJobPersistenceActivityInput(
                organization_id=request.organization_id,
                region_code=request.region_code,
                job=(
                    self._record().model_copy(
                        update={
                            "result": {
                                **(self._record().result or {}),
                                "parallel_preparation": True,
                            }
                        }
                    )
                    if request.parallel_preparation
                    else self._record()
                ),
            ),
            result_type=JobRecord,
            start_to_close_timeout=COMMIT_ACTIVITY.start_to_close,
            retry_policy=ACTIVITY_RETRY_POLICY,
            cancellation_type=ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
        )

    async def _finish_and_persist(
        self,
        request: IngestRolloutWorkflowInput,
        status: JobStatus,
        *,
        result: dict[str, Any] | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> JobRecord:
        job = self._finish(
            status,
            result=result,
            error_code=error_code,
            error_message=error_message,
        )
        await self._persist_job(request)
        return job

    @workflow.run
    async def run(self, request: IngestRolloutWorkflowInput) -> JobRecord:
        self._durable_recovery = workflow.patched("ingest-durable-recovery-v1")
        try:
            result = await self._run_attempt(request)
            if not self._durable_recovery:
                return result
            if (
                result.status is JobStatus.TECHNICAL_FAILED
                and result.error_code in INGEST_RETRYABLE_ERRORS
                and request.processing_attempt < 3
            ):
                self._job = result.model_copy(
                    update={"status": JobStatus.PENDING, "stage": "retry_wait"}
                )
                await self._persist_job(request)
                await workflow.sleep(timedelta(seconds=30 * request.processing_attempt))
                workflow.continue_as_new(
                    request.model_copy(
                        update={"processing_attempt": request.processing_attempt + 1}
                    )
                )
            await self._persist_job(request, terminal=True)
            return result
        except (asyncio.CancelledError, CancelledError):
            if self._durable_recovery:
                self._cancelled()
                await asyncio.shield(self._persist_job(request, terminal=True))
            raise

    async def _run_attempt(self, request: IngestRolloutWorkflowInput) -> JobRecord:
        self._begin(
            job_type=INGEST_ROLLOUT_WORKFLOW,
            project_id=request.project_id,
            resource_id=request.rollout_id,
        )
        if self._durable_recovery:
            self._job = self._record().model_copy(update={"attempt": request.processing_attempt})
        self._job_persistence_enabled = True
        alignment_staging: AlignmentStagingArtifactV1 | None = None
        frame_selection: FrameSelectionManifestRefV1 | None = None
        media_artifacts: list[AlignedMediaArtifactV1] = []
        prepared_media: list[PreparedAlignedMediaV1] = []
        bundle_committed = False
        try:
            if request.parallel_preparation:
                while True:
                    try:
                        await _execute_activity(
                            RESERVE_INGEST_ACTIVITY, request, type(None), STANDARD_ACTIVITY
                        )
                        break
                    except ActivityError as exc:
                        if _error_code(exc) != "INGEST_DATASET_BUSY":
                            raise
                        await workflow.sleep(timedelta(seconds=2))
            self._stage("manifest")
            await self._persist_job(request)
            parsed = await _execute_activity(
                PARSE_MANIFEST_ACTIVITY,
                request.manifest,
                ManifestActivityOutput,
                STANDARD_ACTIVITY,
            )
            manifest = parsed.preflight.manifest
            verification_request = request.verification.model_copy(
                update={
                    "required_topics": frozenset(manifest.expected_topics),
                    "known_optional_topics": frozenset(
                        set(manifest.actual_topics) - set(manifest.expected_topics)
                    ),
                }
            )
            alignment_request = request.alignment
            self._stage("ingest_processing")
            await self._persist_job(request)
            processed = await _execute_activity(
                PROCESS_INGEST_SOURCE_ACTIVITY,
                IngestSourceProcessingActivityInput(
                    verification=verification_request,
                    quality=request.quality,
                    alignment=request.alignment,
                ),
                IngestSourceProcessingActivityOutput,
                LONG_ACTIVITY,
            )
            verified = processed.verification
            quality = processed.quality
            aligned = processed.alignment
            frame_selection = processed.frame_selection
            if verified.report.status is VerificationStatus.REJECTED:
                return await self._finish_and_persist(
                    request,
                    JobStatus.QUALITY_REJECTED,
                    result={
                        "manifest": parsed.preflight.model_dump(mode="json"),
                        "verification": verified.report.model_dump(mode="json"),
                        "raw_preserved": True,
                        "training_eligible": False,
                    },
                    error_code="RAW_VERIFICATION_REJECTED",
                )
            if quality is None:
                raise ApplicationError(
                    "verified ingest processing did not return a QC report",
                    type="INGEST_PROCESSING_INCOMPLETE",
                    non_retryable=True,
                )
            common_result = {
                "manifest": parsed.preflight.model_dump(mode="json"),
                "verification": verified.report.model_dump(mode="json"),
                "quality": quality.report.model_dump(mode="json"),
                "quality_decision_source": request.quality.decision_source,
                "automatic_qc_run_id": request.automatic_qc_run_id,
                "raw_preserved": True,
                "frame_selection": (
                    None if frame_selection is None else frame_selection.model_dump(mode="json")
                ),
            }
            allow_quality_risk = workflow.patched("ingest-allow-quality-risk-v1")
            if quality.report.status is QualityStatus.REJECT:
                return await self._finish_and_persist(
                    request,
                    JobStatus.QUALITY_REJECTED,
                    result={**common_result, "training_eligible": False},
                    error_code="QUALITY_REJECTED",
                )
            if quality.report.status is QualityStatus.RISK:
                if not allow_quality_risk:
                    return await self._finish_and_persist(
                        request,
                        JobStatus.QUALITY_RISK,
                        result={
                            **common_result,
                            "training_eligible": False,
                            "media_state": "NOT_PRODUCED",
                        },
                    )
                common_result = {
                    **common_result,
                    "quality_risk": True,
                    "warning_codes": sorted(
                        {f.code.value for f in quality.report.findings if f.severity.value == "warning"}
                    ),
                }

            if aligned is None:
                raise ApplicationError(
                    "passing ingest processing did not return alignment staging",
                    type="INGEST_PROCESSING_INCOMPLETE",
                    non_retryable=True,
                )
            native = request.alignment.storage_format == "lerobot_v3"
            if (
                aligned.alignment_staging is None
                or (native and aligned.native_package_plan is None)
                or (not native and aligned.expected_dataset_version is None)
            ):
                raise ApplicationError(
                    "alignment did not publish bounded cross-worker staging",
                    type="ALIGNMENT_STAGING_MISSING",
                    non_retryable=True,
                )
            alignment_staging = aligned.alignment_staging
            if aligned.staged_manifest.row_count < 1:
                raise ApplicationError(
                    "canonical media requires at least one aligned step",
                    type="EMPTY_ALIGNED_ROLLOUT",
                    non_retryable=True,
                )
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
            bundle_committed = True
            derived = committed.derived_ready
            writer_result = {
                "dataset_version": committed.version.model_dump(mode="json"),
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
        except (asyncio.CancelledError, CancelledError):
            self._cancelled()
            await self._persist_job(request)
            raise
        except ActivityError as exc:
            if _is_cancellation(exc) if self._durable_recovery else "cancel" in str(exc).lower():
                self._cancelled()
                await self._persist_job(request)
                if self._durable_recovery:
                    raise asyncio.CancelledError from exc
                raise
            failed_job = self._technical_failure(exc)
            await self._persist_job(request)
            return failed_job
        except (ChildWorkflowError, ApplicationError) as exc:
            failed_job = self._technical_failure(exc)
            await self._persist_job(request)
            return failed_job
        finally:
            if media_artifacts and not bundle_committed:
                with suppress(ActivityError, asyncio.CancelledError, CancelledError):
                    await asyncio.shield(
                        _execute_activity(
                            CLEANUP_UNCOMMITTED_ALIGNED_MEDIA_ACTIVITY,
                            AlignedMediaCleanupActivityInput(
                                organization_id=request.organization_id,
                                project_id=request.project_id,
                                region_code=request.region_code,
                                artifacts=tuple(media_artifacts),
                            ),
                            AlignedMediaCleanupActivityOutput,
                            STANDARD_ACTIVITY,
                            cancellation_type=ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
                        )
                    )
            if alignment_staging is not None:
                with suppress(ActivityError, asyncio.CancelledError, CancelledError):
                    await asyncio.shield(
                        _execute_activity(
                            CLEANUP_ALIGNMENT_STAGING_ACTIVITY,
                            AlignmentStagingCleanupActivityInput(
                                organization_id=request.organization_id,
                                project_id=request.project_id,
                                region_code=request.region_code,
                                staging=alignment_staging,
                                prepared_media=tuple(prepared_media),
                            ),
                            AlignmentStagingCleanupActivityOutput,
                            STANDARD_ACTIVITY,
                            cancellation_type=ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
                        )
                    )

    @workflow.query(name="job")
    def job(self) -> JobRecord:
        return self._record()


@workflow.defn(name=DATASET_WRITER_WORKFLOW)
class DatasetWriterWorkflow(_JobLifecycle):
    @workflow.run
    async def run(self, request: DatasetWriterWorkflowInput) -> JobRecord:
        self._begin(
            job_type=DATASET_WRITER_WORKFLOW,
            project_id=request.project_id,
            resource_id=request.resource_id,
        )
        try:
            # Historical inputs keep their original command sequence. The new
            # shape selects a package commit deterministically from history;
            # no wall clock, environment flag or fabricated Lance ordinal.
            package_commit = isinstance(request.commit, AlignedBundleCommitActivityInput)
            if package_commit:
                self._stage("episode_commit")
                committed = await _execute_activity(
                    COMMIT_ALIGNED_BUNDLE_ACTIVITY,
                    request.commit,
                    AlignedBundleCommitActivityOutput,
                    LONG_ACTIVITY,
                    cancellation_type=ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
                )
            else:
                self._stage("lance_commit")
                committed = await _execute_activity(
                    COMMIT_FRAGMENT_ACTIVITY,
                    request.commit,
                    CatalogCommitActivityOutput,
                    COMMIT_ACTIVITY,
                )
            return self._finish(
                JobStatus.SUCCEEDED,
                result={
                    "dataset_id": request.dataset_id,
                    "dataset_version": committed.version.model_dump(mode="json"),
                    "derived_ready": committed.derived_ready.model_dump(mode="json"),
                    **(
                        {"viewer_target": committed.viewer_target.model_dump(mode="json")}
                        if package_commit
                        else {}
                    ),
                },
            )
        except (asyncio.CancelledError, CancelledError):
            self._cancelled()
            raise
        except ActivityError as exc:
            return self._technical_failure(exc)

    @workflow.query(name="job")
    def job(self) -> JobRecord:
        return self._record()


@workflow.defn(name=PUBLISH_DATASET_WORKFLOW)
class PublishDatasetWorkflow(_JobLifecycle):
    @workflow.run
    async def run(self, request: PublishDatasetWorkflowInput) -> JobRecord:
        publication = request.request
        self._begin(
            job_type=PUBLISH_DATASET_WORKFLOW,
            project_id=publication.project_id,
            resource_id=f"{publication.dataset_id}/{publication.dataset_version}",
        )
        try:
            self._stage("publishing")
            result = await _execute_activity(
                PUBLISH_DATASET_ACTIVITY,
                PublishActivityInput(request=publication),
                PublishActivityOutput,
                STANDARD_ACTIVITY,
            )
            return self._finish(
                JobStatus.SUCCEEDED,
                result={"manifest": result.manifest.model_dump(mode="json")},
            )
        except (asyncio.CancelledError, CancelledError):
            self._cancelled()
            raise
        except ActivityError as exc:
            return self._technical_failure(exc)

    @workflow.query(name="job")
    def job(self) -> JobRecord:
        return self._record()


@workflow.defn(name=EXPORT_WORKFLOW)
class ExportWorkflow(_JobLifecycle):
    @workflow.run
    async def run(self, request: ExportWorkflowInput) -> JobRecord:
        manifest = request.manifest
        self._begin(
            job_type=EXPORT_WORKFLOW,
            project_id=manifest.project_id,
            resource_id=(
                f"{manifest.dataset_id}/{manifest.dataset_version}/"
                f"{export_format_key(request.format)}/{request.attempt_id}"
            ),
        )
        selection = {"export_selection": request.selection} if request.selection else {}
        if request.implementation_version is not None:
            selection["export_implementation"] = {
                "key": export_format_key(request.format),
                "version": request.implementation_version,
            }
        if selection:
            self._job = self._record().model_copy(update={"result": selection})
        try:
            self._stage("preflight")
            await _execute_activity(
                PREFLIGHT_EXPORT_ACTIVITY,
                ExportPreflightActivityInput(
                    manifest=manifest,
                    format=request.format,
                    implementation_version=request.implementation_version,
                ),
                ExportPreflightActivityOutput,
                STANDARD_ACTIVITY,
            )
            self._stage("materializing")
            activity_input = ExportActivityInput(
                manifest=manifest,
                format=request.format,
                attempt_id=request.attempt_id,
                implementation_version=request.implementation_version,
            )
            result = await _execute_activity(
                EXPORT_DATASET_ACTIVITY,
                activity_input,
                ExportActivityOutput,
                LONG_ACTIVITY,
            )
            self._stage("verifying_artifact")
            await _execute_activity(
                VERIFY_EXPORT_ARTIFACT_ACTIVITY,
                ExportArtifactVerificationActivityInput(result=result.result),
                ExportArtifactVerificationActivityOutput,
                STANDARD_ACTIVITY,
            )
            return self._finish(
                JobStatus.SUCCEEDED,
                result={**selection, "export": result.result.model_dump(mode="json")},
            )
        except (asyncio.CancelledError, CancelledError):
            self._cancelled()
            raise
        except ActivityError as exc:
            return self._finish(
                JobStatus.TECHNICAL_FAILED,
                result=selection or None,
                error_code=_error_code(exc),
                error_message=(
                    "The export workflow failed. Retry after resolving the reported code."
                ),
            )

    @workflow.query(name="job")
    def job(self) -> JobRecord:
        return self._record()


@workflow.defn(name=CATALOG_RECONCILIATION_WORKFLOW)
class CatalogReconciliationWorkflow(_JobLifecycle):
    @workflow.run
    async def run(self, request: CatalogReconciliationWorkflowInput) -> JobRecord:
        self._begin(
            job_type=CATALOG_RECONCILIATION_WORKFLOW,
            project_id=request.project_id,
            resource_id=request.dataset_id,
        )
        try:
            self._stage("catalog_reconciliation")
            result = await _execute_activity(
                RECONCILE_CATALOG_ACTIVITY,
                CatalogReconciliationActivityInput(
                    project_id=request.project_id,
                    dataset_id=request.dataset_id,
                ),
                CatalogReconciliationActivityOutput,
                STANDARD_ACTIVITY,
            )
            return self._finish(
                JobStatus.SUCCEEDED,
                result={
                    "repaired_versions": [
                        item.model_dump(mode="json") for item in result.repaired_versions
                    ]
                },
            )
        except (asyncio.CancelledError, CancelledError):
            self._cancelled()
            raise
        except ActivityError as exc:
            return self._technical_failure(exc)

    @workflow.query(name="job")
    def job(self) -> JobRecord:
        return self._record()


@workflow.defn(name=PUBLISH_RECONCILIATION_WORKFLOW)
class PublishReconciliationWorkflow(_JobLifecycle):
    @workflow.run
    async def run(self, request: PublishReconciliationWorkflowInput) -> JobRecord:
        publication = request.request
        self._begin(
            job_type=PUBLISH_RECONCILIATION_WORKFLOW,
            project_id=publication.project_id,
            resource_id=f"{publication.dataset_id}/{publication.dataset_version}",
        )
        try:
            self._stage("publication_reconciliation")
            result = await _execute_activity(
                RECONCILE_PUBLICATION_ACTIVITY,
                PublishReconciliationActivityInput(request=publication),
                PublishReconciliationActivityOutput,
                STANDARD_ACTIVITY,
            )
            return self._finish(
                JobStatus.SUCCEEDED,
                result={"manifest": result.manifest.model_dump(mode="json")},
            )
        except (asyncio.CancelledError, CancelledError):
            self._cancelled()
            raise
        except ActivityError as exc:
            return self._technical_failure(exc)

    @workflow.query(name="job")
    def job(self) -> JobRecord:
        return self._record()


@workflow.defn(name=ANNOTATION_REVIEW_PREPARATION_WORKFLOW)
class AnnotationReviewPreparationWorkflow(_JobLifecycle):
    """Generate an immutable reviewable version from fully pinned annotation input."""

    @workflow.run
    async def run(self, request: AnnotationReviewPreparationWorkflowInput) -> JobRecord:
        revision = request.revision
        self._begin(
            job_type=ANNOTATION_REVIEW_PREPARATION_WORKFLOW,
            project_id=request.project_id,
            resource_id=f"{revision.task_id}/{revision.revision}",
        )
        self._stage("review_checks")
        try:
            checks = validate_tag_revision(
                schema=request.tag_schema,
                base_step_count=request.base_step_count,
                tags=revision.tags,
                operations=request.cumulative_operations,
            )
        except TagValidationIssue as exc:
            raise ApplicationError(
                exc.message,
                type="VALIDATION_FAILED",
                non_retryable=True,
            ) from exc
        expected_hash = revision_content_hash(
            base_lance_version=revision.base_lance_version,
            data_ref=revision.data_ref,
            tag_schema_id=revision.tag_schema_id,
            tag_schema_version=revision.tag_schema_version,
            tags=revision.tags,
            episode_outcome=revision.episode_outcome,
            operations=request.cumulative_operations,
        )
        if revision.content_hash != expected_hash:
            raise ApplicationError(
                "annotation revision content hash does not match the workflow snapshot",
                type="VALIDATION_FAILED",
                non_retryable=True,
            )
        # Normalize at the sandbox module boundary because replay may load the same
        # frozen Pydantic model under distinct module identities.
        submission = AnnotationSubmission.model_validate(
            {
                "submission_id": workflow.info().workflow_id,
                "task_id": revision.task_id,
                "revision": revision.revision,
                "submitted_by": request.submitted_by,
                "base_lance_version": revision.base_lance_version,
                **(
                    {"data_ref": revision.data_ref.model_dump(mode="json")}
                    if revision.data_ref is not None
                    else {}
                ),
                "tag_schema_id": request.tag_schema.schema_id,
                "tag_schema_version": request.tag_schema.version,
                "tag_schema_hash": request.tag_schema.content_hash,
                "revision_content_hash": revision.content_hash,
                "checks": [check.model_dump(mode="json") for check in checks],
                "created_at": workflow.now(),
            }
        )
        return self._finish(
            JobStatus.SUCCEEDED,
            result={
                "submission": submission.model_dump(
                    mode="json", exclude={"data_ref"} if revision.data_ref is None else set()
                )
            },
        )

    @workflow.query(name="job")
    def job(self) -> JobRecord:
        return self._record()



ALL_WORKFLOWS = (
    ContinuousRecordingQualityWorkflow,
    RetryEpisodeAnnotationWorkflow,
    IngestRolloutWorkflow,
    ContinuousRecordingEpisodeWorkflow,
    DatasetWriterWorkflow,
    PublishDatasetWorkflow,
    ExportWorkflow,
    CatalogReconciliationWorkflow,
    PublishReconciliationWorkflow,
    AnnotationReviewPreparationWorkflow,
)

__all__ = [
    "ACTIVITY_RETRY_POLICY",
    "ALL_WORKFLOWS",
    "ActivityPolicy",
    "AnnotationReviewPreparationWorkflow",
    "COMMIT_ACTIVITY",
    "CatalogReconciliationWorkflow",
    "ContinuousRecordingEpisodeWorkflow",
    "ContinuousRecordingQualityWorkflow",
    "DatasetWriterWorkflow",
    "ExportWorkflow",
    "INGEST_RETRYABLE_ERRORS",
    "IngestRolloutWorkflow",
    "LONG_ACTIVITY",
    "NON_RETRYABLE_ERROR_TYPES",
    "PublishDatasetWorkflow",
    "PublishReconciliationWorkflow",
    "RetryEpisodeAnnotationWorkflow",
    "STANDARD_ACTIVITY",
    "_JobLifecycle",
    "_create_optional_annotation",
    "_datetime_ns",
    "_error_code",
    "_execute_activity",
    "_is_cancellation",
]
