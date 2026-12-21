"""Continuous-recording and episode Temporal workflow definitions."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import (
    ActivityError,
    ApplicationError,
    CancelledError,
)
from temporalio.workflow import ActivityCancellationType

with workflow.unsafe.imports_passed_through():
    from hc_data_platform.aligned_media.models import (
        AlignedMediaArtifactV1,
        AlignedMediaGenerationRequestV1,
        AlignedMediaMp4SourceV1,
        AlignmentStagingArtifactV1,
        OriginalVideoReferenceV1,
    )
    from hc_data_platform.continuous_recordings.asset_models import (
        EpisodeProcessingStatus,
        RecordingAssetRole,
    )
    from hc_data_platform.episode_store.models import DataVersionRef

    from .models import (
        AlignedBundleCommitActivityOutput,
        AlignedMediaActivityInput,
        compact_dataset_version_summary,
        AlignedMediaActivityOutput,
        AlignedMediaCleanupActivityInput,
        AlignedMediaCleanupActivityOutput,
        AlignmentStagingCleanupActivityInput,
        AlignmentStagingCleanupActivityOutput,
        AutomaticAnnotationActivityInput,
        ContinuousEpisodeAlignmentActivityOutput,
        ContinuousEpisodeBundleCommitActivityInput,
        ContinuousEpisodeQcActivityOutput,
        ContinuousEpisodeStateActivityInput,
        ContinuousEpisodeStateActivityOutput,
        ContinuousEpisodeWorkflowInput,
        JobRecord,
        JobStatus,
        WorkflowJobPersistenceActivityInput,
    )
    from .names import (
        ALIGN_CONTINUOUS_EPISODE_ACTIVITY,
        CLEANUP_ALIGNMENT_STAGING_ACTIVITY,
        CLEANUP_UNCOMMITTED_ALIGNED_MEDIA_ACTIVITY,
        COMMIT_CONTINUOUS_EPISODE_BUNDLE_ACTIVITY,
        CONTINUOUS_EPISODE_WORKFLOW,
        CREATE_ALIGNED_MEDIA_ACTIVITY,
        PERSIST_WORKFLOW_JOB_ACTIVITY,
        QC_CONTINUOUS_EPISODE_ACTIVITY,
        UPDATE_CONTINUOUS_EPISODE_STATE_ACTIVITY,
    )

    from .temporal_support import (
        ACTIVITY_RETRY_POLICY,
        COMMIT_ACTIVITY,
        LONG_ACTIVITY,
        STANDARD_ACTIVITY,
        _JobLifecycle,
        _create_optional_annotation,
        _datetime_ns,
        _execute_activity,
    )

@workflow.defn(name=CONTINUOUS_EPISODE_WORKFLOW)
class ContinuousRecordingEpisodeWorkflow(_JobLifecycle):
    """Finalize one immutable soft slice without putting media or samples in history."""

    async def _persist_job(self, request: ContinuousEpisodeWorkflowInput) -> None:
        source = request.projection
        await workflow.execute_local_activity(
            PERSIST_WORKFLOW_JOB_ACTIVITY,
            WorkflowJobPersistenceActivityInput(
                organization_id=source.organization_id,
                region_code=source.region_code,
                job=self._record(),
            ),
            result_type=JobRecord,
            start_to_close_timeout=COMMIT_ACTIVITY.start_to_close,
            retry_policy=ACTIVITY_RETRY_POLICY,
            cancellation_type=ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
        )

    async def _state(
        self,
        request: ContinuousEpisodeWorkflowInput,
        *,
        expected: EpisodeProcessingStatus,
        new: EpisodeProcessingStatus,
        qc_report_id: str | None = None,
        alignment_attempt_id: str | None = None,
        dataset_id: str | None = None,
        dataset_episode_id: str | None = None,
        dataset_version: int | None = None,
        lance_version: int | None = None,
        data_ref: DataVersionRef | None = None,
        collection_version_id: str | None = None,
        annotation_task_id: str | None = None,
        aligned_media_camera_count: int | None = None,
        failure_code: str | None = None,
        failure_stage: str | None = None,
    ) -> None:
        source = request.projection
        await _execute_activity(
            UPDATE_CONTINUOUS_EPISODE_STATE_ACTIVITY,
            ContinuousEpisodeStateActivityInput(
                organization_id=source.organization_id,
                project_id=source.project_id,
                region_code=source.region_code,
                recording_id=source.recording_id,
                episode_id=source.episode_id,
                expected_workflow_id=(
                    workflow.info().workflow_id
                    if workflow.patched("continuous-episode-attempt-fencing-v1")
                    else None
                ),
                expected_status=expected,
                new_status=new,
                qc_report_id=qc_report_id,
                alignment_attempt_id=alignment_attempt_id,
                dataset_id=dataset_id,
                dataset_episode_id=dataset_episode_id,
                dataset_version=dataset_version,
                lance_version=lance_version,
                data_ref=data_ref,
                collection_version_id=collection_version_id,
                annotation_task_id=annotation_task_id,
                aligned_media_camera_count=aligned_media_camera_count,
                failure_code=failure_code,
                failure_stage=failure_stage,
            ),
            ContinuousEpisodeStateActivityOutput,
            COMMIT_ACTIVITY,
            cancellation_type=ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
        )

    @workflow.run
    async def run(self, request: ContinuousEpisodeWorkflowInput) -> JobRecord:
        source = request.projection
        self._begin(
            job_type=CONTINUOUS_EPISODE_WORKFLOW,
            project_id=source.project_id,
            resource_id=f"{source.recording_id}/{source.episode_id}",
        )
        ledger_status = EpisodeProcessingStatus.PENDING_QC
        alignment_staging: AlignmentStagingArtifactV1 | None = None
        media_artifacts: list[AlignedMediaArtifactV1] = []
        bundle_committed = False
        try:
            self._stage("qc")
            await self._persist_job(request)
            await self._state(
                request,
                expected=ledger_status,
                new=EpisodeProcessingStatus.QC_RUNNING,
            )
            ledger_status = EpisodeProcessingStatus.QC_RUNNING
            qc = await _execute_activity(
                QC_CONTINUOUS_EPISODE_ACTIVITY,
                request,
                ContinuousEpisodeQcActivityOutput,
                LONG_ACTIVITY,
            )
            if qc.status == "REJECT":
                await self._state(
                    request,
                    expected=ledger_status,
                    new=EpisodeProcessingStatus.QC_FAILED,
                    qc_report_id=qc.report_id,
                    failure_code="QC_REJECTED",
                    failure_stage="qc",
                )
                ledger_status = EpisodeProcessingStatus.QC_FAILED
                result = self._finish(
                    JobStatus.QUALITY_REJECTED,
                    result={
                        "qc_report_id": qc.report_id,
                        "finding_codes": list(qc.finding_codes),
                        "training_eligible": False,
                        "raw_preserved": True,
                    },
                    error_code="QC_REJECTED",
                )
                await self._persist_job(request)
                return result
            await self._state(
                request,
                expected=ledger_status,
                new=EpisodeProcessingStatus.PENDING_ALIGNMENT,
                qc_report_id=qc.report_id,
            )
            ledger_status = EpisodeProcessingStatus.PENDING_ALIGNMENT

            self._stage("alignment")
            await self._persist_job(request)
            alignment_attempt_id = f"continuous-{source.source_sha256[:24]}"
            await self._state(
                request,
                expected=ledger_status,
                new=EpisodeProcessingStatus.ALIGNING,
                alignment_attempt_id=alignment_attempt_id,
            )
            ledger_status = EpisodeProcessingStatus.ALIGNING
            aligned = await _execute_activity(
                ALIGN_CONTINUOUS_EPISODE_ACTIVITY,
                request,
                ContinuousEpisodeAlignmentActivityOutput,
                LONG_ACTIVITY,
            )
            alignment_staging = aligned.alignment_staging
            if aligned.staged_manifest.row_count < 1:
                raise ApplicationError(
                    "continuous Episode alignment produced no canonical steps",
                    type="EMPTY_ALIGNED_ROLLOUT",
                    non_retryable=True,
                )

            if request.storage_format == "lerobot_v3":
                if aligned.package_plan is None:
                    raise ApplicationError(
                        "continuous Episode has no frozen package plan",
                        type="VALIDATION_FAILED",
                        non_retryable=True,
                    )
                expected_camera_ids = tuple(
                    camera.modality_key for camera in request.recording_config.cameras
                )
            else:
                self._stage("aligned_media")
                await self._persist_job(request)
                video_assets = {
                    asset.camera_id: asset
                    for asset in request.assets
                    if asset.role is RecordingAssetRole.RAW_VIDEO
                }
                raw_capture_start_ns = _datetime_ns(source.started_at) - request.start_offset_ns
                media_inputs: list[AlignedMediaActivityInput] = []
                for camera in request.recording_config.cameras:
                    asset = video_assets.get(camera.camera_id)
                    source_start_ns = request.start_offset_ns - camera.capture_start_offset_ns
                    source_end_ns = request.end_offset_ns - camera.capture_start_offset_ns
                    if asset is None or source_start_ns < 0 or source_end_ns <= source_start_ns:
                        raise ApplicationError(
                            "camera MP4 does not cover the finalized Episode window",
                            type="VIDEO_EPISODE_WINDOW_MISSING",
                            non_retryable=True,
                        )
                    media_staging = aligned.alignment_staging
                    media_profile = "canonical-h264-crf20-v1"
                    if (
                        camera.modality_key.startswith("observation.images.")
                        and camera.modality_key.endswith("_depth")
                        and camera.codec == "hevc"
                    ):
                        # Preserve the original depth codes; the RGB preview encoder is lossy.
                        media_profile = "original-video-reference-v1"
                        original = OriginalVideoReferenceV1(
                            object_key=asset.object_key,
                            size_bytes=asset.size_bytes,
                            content_sha256=asset.content_sha256,
                            start_seconds=source_start_ns / 1e9,
                            end_seconds=source_end_ns / 1e9,
                            width=camera.width,
                            height=camera.height,
                            codec=camera.codec,
                            fps=camera.fps,
                        )
                        media_staging = media_staging.model_copy(
                            update={
                                "original_videos": {
                                    **media_staging.original_videos,
                                    camera.modality_key: original,
                                }
                            }
                        )
                    media_inputs.append(
                        AlignedMediaActivityInput(
                            organization_id=source.organization_id,
                            region_code=source.region_code,
                            request=AlignedMediaGenerationRequestV1(
                                project_id=source.project_id,
                                dataset_id=request.dataset_id,
                                rollout_id=source.rollout_id,
                                expected_dataset_version=aligned.expected_dataset_version,
                                camera_id=camera.modality_key,
                                source_sha256=source.source_sha256,
                                alignment=media_staging,
                                profile_id=media_profile,
                                mp4_source=AlignedMediaMp4SourceV1(
                                    object_key=asset.object_key,
                                    size_bytes=asset.size_bytes,
                                    content_sha256=asset.content_sha256,
                                    start_offset_ns=source_start_ns,
                                    end_offset_ns=source_end_ns,
                                    capture_start_timestamp_ns=(
                                        raw_capture_start_ns + camera.capture_start_offset_ns
                                    ),
                                    configured_fps=camera.fps,
                                    configured_codec=camera.codec,
                                    configured_time_base_numerator=camera.time_base_numerator,
                                    configured_time_base_denominator=camera.time_base_denominator,
                                ),
                            ),
                        )
                    )
                for offset in range(0, len(media_inputs), 2):
                    results = await asyncio.gather(
                        *(
                            _execute_activity(
                                CREATE_ALIGNED_MEDIA_ACTIVITY,
                                item,
                                AlignedMediaActivityOutput,
                                LONG_ACTIVITY,
                                task_queue=request.media_task_queue,
                            )
                            for item in media_inputs[offset : offset + 2]
                        ),
                        return_exceptions=True,
                    )
                    media_artifacts.extend(
                        item.artifact
                        for item in results
                        if isinstance(item, AlignedMediaActivityOutput)
                    )
                    failure = next(
                        (item for item in results if isinstance(item, BaseException)), None
                    )
                    if failure is not None:
                        raise failure
                expected_camera_ids = tuple(
                    camera.modality_key for camera in request.recording_config.cameras
                )
                if (
                    {artifact.camera_id for artifact in media_artifacts} != set(expected_camera_ids)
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
                        or abs(artifact.duration_seconds - aligned.staged_manifest.row_count / 30)
                        > 1 / 30
                        for artifact in media_artifacts
                    )
                ):
                    raise ApplicationError(
                        "all camera MP4 receipts must be READY and timeline-identical",
                        type="ALIGNED_MEDIA_BUNDLE_INCOMPLETE",
                        non_retryable=True,
                    )

            self._stage(
                "episode_commit" if request.storage_format == "lerobot_v3" else "lance_commit"
            )
            await self._persist_job(request)
            committed = await _execute_activity(
                COMMIT_CONTINUOUS_EPISODE_BUNDLE_ACTIVITY,
                ContinuousEpisodeBundleCommitActivityInput(
                    workflow_input=request,
                    alignment=aligned.alignment,
                    staged_manifest=aligned.staged_manifest,
                    alignment_staging=aligned.alignment_staging,
                    expected_dataset_version=aligned.expected_dataset_version,
                    expected_camera_ids=expected_camera_ids,
                    media_artifacts=tuple(media_artifacts),
                    package_plan=aligned.package_plan,
                ),
                AlignedBundleCommitActivityOutput,
                LONG_ACTIVITY,
                cancellation_type=ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
            )
            bundle_committed = True
            derived = committed.derived_ready
            if (
                derived.project_id != source.project_id
                or derived.dataset_id != request.dataset_id
                or derived.rollout_id != source.rollout_id
            ):
                raise ApplicationError(
                    "DerivedReady lineage does not match the continuous Episode",
                    type="VALIDATION_FAILED",
                    non_retryable=True,
                )

            self._stage("annotation_task")
            await self._persist_job(request)
            annotation_input = AutomaticAnnotationActivityInput(
                organization_id=source.organization_id,
                project_id=source.project_id,
                region_code=source.region_code,
                rollout_id=source.rollout_id,
                dataset_id=request.dataset_id,
                dataset_version=derived.dataset_version,
                lance_version=None
                if request.storage_format == "lerobot_v3"
                else derived.lance_version,
                data_ref=derived.data if request.storage_format == "lerobot_v3" else None,
                dataset_schema_snapshot_id=request.schema_snapshot_id,
                base_step_count=derived.step_count,
                source_workflow_id=workflow.info().workflow_id,
                **({"task_labels": request.task_labels} if request.task_labels is not None else {}),
                has_recorded_takeovers=bool(
                    aligned.package_plan
                    and aligned.package_plan.metadata.get("source", {})
                    .get("mcap", {}).get("takeover_intervals_ns")
                ),
            )
            annotation, annotation_state = await _create_optional_annotation(annotation_input)
            await self._state(
                request,
                expected=ledger_status,
                new=EpisodeProcessingStatus.READY,
                dataset_id=request.dataset_id,
                dataset_episode_id=committed.viewer_target.episode_id
                if workflow.patched("continuous-recording-viewer-identity-v2")
                else None,
                dataset_version=derived.dataset_version,
                lance_version=None
                if request.storage_format == "lerobot_v3"
                else derived.lance_version,
                data_ref=derived.data if request.storage_format == "lerobot_v3" else None,
                collection_version_id=(
                    derived.collection_version_id
                    if request.storage_format == "lerobot_v3"
                    else None
                ),
                annotation_task_id=annotation.task_id,
                aligned_media_camera_count=len(request.recording_config.cameras),
            )
            ledger_status = EpisodeProcessingStatus.READY
            result = self._finish(
                JobStatus.SUCCEEDED,
                result={
                    "qc_report_id": qc.report_id,
                    "dataset_version": compact_dataset_version_summary(committed.version),
                    "derived_ready": derived.model_dump(mode="json"),
                    "viewer_target": committed.viewer_target.model_dump(mode="json"),
                    "annotation_task_id": annotation.task_id,
                    **annotation_state,
                    "aligned_media_count": len(request.recording_config.cameras),
                    "training_eligible": False
                    if annotation_state
                    else (None if request.storage_format == "lerobot_v3" else True),
                    **(
                        {"model_depth_training": "NOT_VALIDATED"}
                        if request.storage_format == "lerobot_v3"
                        else {}
                    ),
                },
            )
            await self._persist_job(request)
            return result
        except (asyncio.CancelledError, CancelledError):
            self._cancelled()
            if ledger_status not in {
                EpisodeProcessingStatus.READY,
                EpisodeProcessingStatus.QC_FAILED,
                EpisodeProcessingStatus.FAILED,
            }:
                with suppress(ActivityError, asyncio.CancelledError, CancelledError):
                    await asyncio.shield(
                        self._state(
                            request,
                            expected=ledger_status,
                            new=EpisodeProcessingStatus.FAILED,
                            failure_code="WORKFLOW_CANCELLED",
                            failure_stage=self._record().stage,
                        )
                    )
            await self._persist_job(request)
            raise
        except (ActivityError, ApplicationError) as exc:
            failure_stage = self._record().stage
            failure_code = {
                "qc": "QC_PROCESSING_FAILED",
                "alignment": "ALIGNMENT_FAILED",
                "aligned_media": "ALIGNED_MEDIA_FAILED",
                "episode_commit": "EPISODE_PACKAGE_COMMIT_FAILED",
                "lance_commit": "LANCE_COMMIT_FAILED",
                "annotation_task": "ANNOTATION_TASK_FAILED",
            }.get(failure_stage, "CONTINUOUS_EPISODE_FAILED")
            if ledger_status not in {
                EpisodeProcessingStatus.READY,
                EpisodeProcessingStatus.QC_FAILED,
                EpisodeProcessingStatus.FAILED,
            }:
                with suppress(ActivityError, asyncio.CancelledError, CancelledError):
                    await self._state(
                        request,
                        expected=ledger_status,
                        new=EpisodeProcessingStatus.FAILED,
                        failure_code=failure_code,
                        failure_stage=failure_stage,
                    )
            result = self._technical_failure(exc)
            await self._persist_job(request)
            return result
        finally:
            if media_artifacts and not bundle_committed:
                with suppress(ActivityError, asyncio.CancelledError, CancelledError):
                    await asyncio.shield(
                        _execute_activity(
                            CLEANUP_UNCOMMITTED_ALIGNED_MEDIA_ACTIVITY,
                            AlignedMediaCleanupActivityInput(
                                organization_id=source.organization_id,
                                project_id=source.project_id,
                                region_code=source.region_code,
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
                                organization_id=source.organization_id,
                                project_id=source.project_id,
                                region_code=source.region_code,
                                staging=alignment_staging,
                            ),
                            AlignmentStagingCleanupActivityOutput,
                            STANDARD_ACTIVITY,
                            cancellation_type=ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
                        )
                    )

    @workflow.query(name="job")
    def job(self) -> JobRecord:
        return self._record()


@workflow.defn(name="RetryEpisodeAnnotationWorkflow")
class RetryEpisodeAnnotationWorkflow(_JobLifecycle):
    """Only retry annotation for already committed data; never invoke an ingest commit."""

    @workflow.run
    async def run(self, request: AutomaticAnnotationActivityInput) -> JobRecord:
        self._begin(
            job_type="RetryEpisodeAnnotationWorkflow",
            project_id=request.project_id,
            resource_id=request.rollout_id,
        )
        annotation, state = await _create_optional_annotation(request)
        result = self._finish(
            JobStatus.SUCCEEDED,
            result={**state, "annotation_task": annotation.model_dump(mode="json")},
        )
        await _execute_activity(
            PERSIST_WORKFLOW_JOB_ACTIVITY,
            WorkflowJobPersistenceActivityInput(
                organization_id=request.organization_id,
                project_id=request.project_id,
                region_code=request.region_code,
                job=result,
            ),
            JobRecord,
            STANDARD_ACTIVITY,
        )
        return result


@workflow.defn(name="ContinuousRecordingQualityWorkflow")
class ContinuousRecordingQualityWorkflow(_JobLifecycle):
    @workflow.run
    async def run(self, request: dict) -> JobRecord:
        self._begin(
            job_type="ContinuousRecordingQualityWorkflow", project_id=request["project_id"],
            resource_id=request["recording_id"],
        )
        self._stage("qc")
        try:
            result = await workflow.execute_activity(
                "continuous-recording.quality", request,
                start_to_close_timeout=timedelta(hours=24),
                heartbeat_timeout=timedelta(seconds=60),
                retry_policy=RetryPolicy(maximum_attempts=3,
                                         maximum_interval=timedelta(seconds=30)),
            )
        except ActivityError as exc:
            self._technical_failure(exc)
            cause = exc.cause
            code = getattr(cause, "type", None) or "RECORDING_QUALITY_FAILED"
            await workflow.execute_activity(
                "continuous-recording.quality.failed", {**request, "error_code": code},
                start_to_close_timeout=timedelta(minutes=1),
            )
            raise
        return self._finish(
            JobStatus.SUCCEEDED if result["status"] == "PASS" else JobStatus.QUALITY_REJECTED,
            result=result,
        )

    @workflow.query(name="job")
    def job(self) -> JobRecord:
        return self._record()


