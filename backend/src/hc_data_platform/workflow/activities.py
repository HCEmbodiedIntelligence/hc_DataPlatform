"""Temporal activities that adapt orchestration contracts to stage-owned ports."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from contextlib import ExitStack
from threading import Event
from typing import Any

from temporalio import activity
from temporalio.exceptions import ApplicationError

from hc_data_platform.aligned_media.ports import (
    AlignedMediaArtifactStorePort,
    AlignedMediaRepositoryPort,
)
from hc_data_platform.alignment.models import (
    ModalityKind,
    TimedSampleV1,
)
from hc_data_platform.core.observability import (
    LANCE_COMMITS,
    QC_OUTCOMES,
    locator_workflow_id,
)
from hc_data_platform.core.structured_logging import (
    log_event,
)
from hc_data_platform.quality.models import (
    QcReportV1,
    QualityStatus,
    QualityStreamObservationV1,
)
from hc_data_platform.verification.models import RawVerificationReportV1, VerificationStatus
from hc_data_platform.verification.ports import (
    RawStreamVerificationPort,
)

from .activity_ports import (
    ActivityDependencies,
    AlignedMediaGenerationPort,
    AlignmentManifestPersistencePort,
    AutomaticAnnotationTaskPort,
    CatalogFragmentAdapterPort,
    CatalogReconciliationPort,
    ContinuousEpisodeProcessingPort,
    DatasetExportPort,
    DatasetIngestProjectionPort,
    DatasetPublishingPort,
    FragmentWriterFactoryPort,
    IngestProjectionPort,
    LocalIngestProjectionSessionPort,
    PublicationReconciliationPort,
    QualityReportPersistencePort,
    VerificationReportPersistencePort,
    WorkflowJobPersistencePort,
    WorkflowPortNotConfigured,
)
from .activity_runtime import (
    _HEARTBEAT_INTERVAL_SECONDS,
    _MEDIA_ACTIVITY_SLOTS,
    _dependencies,
    _heartbeat,
    _invoke,
    _media_attempt_scope,
    _require,
    _with_heartbeats,
    _worker_scope,
    configure_activity_dependencies,
    configure_activity_maintenance,
    current_activity_dependencies,
)
from .bundle_staging import (
    _commit_aligned_bundle,
    _ingest_dataset_version,
    _publish_alignment_staging,
    _write_alignment_camera_shards,
)
from .models import (
    AlignedBundleCommitActivityInput,
    AlignedBundleCommitActivityOutput,
    AlignmentActivityInput,
    AlignmentActivityOutput,
    CatalogCommitActivityInput,
    CatalogCommitActivityOutput,
    IngestSourceProcessingActivityInput,
    IngestSourceProcessingActivityOutput,
    JobRecord,
    ManifestActivityInput,
    ManifestActivityOutput,
    ProjectionCleanupActivityInput,
    ProjectionCleanupActivityOutput,
    ProjectionMaterializationActivityInput,
    ProjectionMaterializationActivityOutput,
    QualityActivityInput,
    QualityActivityOutput,
    VerificationActivityInput,
    VerificationActivityOutput,
    WorkflowJobPersistenceActivityInput,
)
from .names import (
    ALIGN_FRAGMENT_ACTIVITY,
    CLEANUP_INGEST_PROJECTION_ACTIVITY,
    COMMIT_ALIGNED_BUNDLE_ACTIVITY,
    COMMIT_FRAGMENT_ACTIVITY,
    EVALUATE_QUALITY_ACTIVITY,
    MATERIALIZE_INGEST_PROJECTION_ACTIVITY,
    PARSE_MANIFEST_ACTIVITY,
    PERSIST_WORKFLOW_JOB_ACTIVITY,
    PROCESS_INGEST_SOURCE_ACTIVITY,
    VERIFY_RAW_ACTIVITY,
)


def _require_gen1_catalog(dependency: Any, name: str) -> Any:
    if dependency is None:
        raise ApplicationError(
            f"Gen-1 lance_catalog ({name}) has been retired; use episode_store lerobot_v3 packages.",
            type="GEN1_LANCE_CATALOG_RETIRED",
            non_retryable=True,
        )
    return dependency
from .publication_activities import (
    align_continuous_episode,
    cleanup_alignment_staging,
    cleanup_uncommitted_aligned_media,
    commit_continuous_episode_bundle,
    commit_prepared_bundle,
    create_aligned_media,
    create_annotation_task,
    export_dataset,
    fail_recording_quality,
    preflight_export,
    prepare_aligned_media,
    publish_dataset,
    qc_continuous_episode,
    qc_continuous_recording,
    reconcile_catalog,
    reconcile_publication,
    reserve_ingest,
    update_continuous_episode_state,
    verify_export_artifact,
)

logger = logging.getLogger(__name__)

@activity.defn(name=PERSIST_WORKFLOW_JOB_ACTIVITY)
async def persist_workflow_job(
    request: WorkflowJobPersistenceActivityInput,
) -> JobRecord:
    job = request.job
    with _worker_scope(
        job.project_id,
        request.region_code,
        job.resource_id,
        organization_id=request.organization_id,
    ):
        try:
            await asyncio.to_thread(
                lambda: _require(
                    current_activity_dependencies().workflow_jobs,
                    "workflow.WorkflowJobPersistencePort",
                ).put_job(request)
            )
        except WorkflowPortNotConfigured as exc:
            raise ApplicationError(str(exc), type=exc.code, non_retryable=True) from exc
        except (TypeError, ValueError) as exc:
            raise ApplicationError(
                str(exc),
                type="VALIDATION_FAILED",
                non_retryable=True,
            ) from exc
    return job


@activity.defn(name=PARSE_MANIFEST_ACTIVITY)
async def parse_manifest(request: ManifestActivityInput) -> ManifestActivityOutput:
    def parse_and_validate() -> ManifestActivityOutput:
        result = _require(
            current_activity_dependencies().manifest_parser,
            "ingest.ManifestParserPort",
        ).parse(request.manifest_key)
        manifest = result.manifest
        if (
            manifest.project_id != request.project_id
            or manifest.rollout_id != request.rollout_id
            or manifest.data_package_id != request.data_package_id
            or manifest.sha256 != request.source_sha256
            or result.manifest_fingerprint != request.manifest_fingerprint
        ):
            raise ValueError("Manifest immutable identity does not match workflow input")
        return ManifestActivityOutput(preflight=result)

    with _worker_scope(request.project_id, request.region_code, request.data_package_id, organization_id=getattr(request, "organization_id", None)):
        return await _invoke("manifest", parse_and_validate)


@activity.defn(name=VERIFY_RAW_ACTIVITY)
async def verify_raw(request: VerificationActivityInput) -> VerificationActivityOutput:
    def verify_and_persist() -> RawVerificationReportV1:
        report = _require(current_activity_dependencies().verifier, "verification.RawVerificationPort").verify(
            rollout_id=request.rollout_id,
            object_key=request.object_key,
            source_sha256=request.source_sha256,
            required_topics=set(request.required_topics),
            known_optional_topics=set(request.known_optional_topics),
        )
        if (
            report.rollout_id != request.rollout_id
            or report.object_key != request.object_key
            or report.source_sha256 != request.source_sha256
        ):
            raise ValueError("Raw verification report lineage does not match activity input")
        if current_activity_dependencies().verification_reports is not None:
            current_activity_dependencies().verification_reports.put_report(
                project_id=request.project_id,
                region_code=request.region_code,
                report=report,
            )
        return report

    with _worker_scope(
        request.project_id,
        request.region_code,
        request.rollout_id,
        organization_id=request.organization_id,
    ):
        report = await _invoke("verification", verify_and_persist)
    return VerificationActivityOutput(report=report)


@activity.defn(name=PROCESS_INGEST_SOURCE_ACTIVITY)
async def process_ingest_source(
    request: IngestSourceProcessingActivityInput,
) -> IngestSourceProcessingActivityOutput:
    """Use one OSS Raw download and no object-store Projection Arrow."""

    source = _require(request.quality.source, "workflow.IngestProjectionSourceV1")
    cancel_event = Event()

    def cancelled() -> bool:
        return cancel_event.is_set() or activity.is_cancelled()

    def stop_if_cancelled() -> None:
        # A short event wait closes the race between an accepted Temporal
        # cancellation and completion of the current synchronous callback.
        if cancel_event.wait(0.2) or cancelled():
            raise asyncio.CancelledError

    def process() -> IngestSourceProcessingActivityOutput:
        projection = _require(
            current_activity_dependencies().ingest_projection,
            "workflow.IngestProjectionPort",
        )
        verifier = _require(current_activity_dependencies().verifier, "verification.RawVerificationPort")
        if not isinstance(verifier, RawStreamVerificationPort):
            raise WorkflowPortNotConfigured(
                "combined ingest processing requires verification.RawStreamVerificationPort"
            )
        with ExitStack() as sessions:
            if source.lerobot is not None:
                pipeline = _require(current_activity_dependencies().lerobot_pipeline, "lerobot_pipeline")
                native_session = sessions.enter_context(pipeline.open_session(source))
                verification_report = native_session.verification_report
                session = native_session
            else:
                session = sessions.enter_context(projection.open_local_session(source))
                if request.alignment.storage_format == "lerobot_v3":
                    session.enable_package_images()
                verification_report = verifier.verify_stream(
                    rollout_id=request.verification.rollout_id,
                    object_key=request.verification.object_key,
                    source_sha256=request.verification.source_sha256,
                    required_topics=set(request.verification.required_topics),
                    known_optional_topics=set(request.verification.known_optional_topics),
                    stream=session.open_reader(),
                )
            stop_if_cancelled()
            if (
                verification_report.rollout_id != request.verification.rollout_id
                or verification_report.object_key != request.verification.object_key
                or verification_report.source_sha256 != request.verification.source_sha256
            ):
                raise ValueError("Raw verification report lineage does not match activity input")
            if current_activity_dependencies().verification_reports is not None:
                current_activity_dependencies().verification_reports.put_report(
                    project_id=request.verification.project_id,
                    region_code=request.verification.region_code,
                    report=verification_report,
                )
            verification_output = VerificationActivityOutput(report=verification_report)
            if verification_report.status is VerificationStatus.REJECTED:
                return IngestSourceProcessingActivityOutput(
                    verification=verification_output,
                )

            quality_data = session.quality_data
            if request.quality.numeric_projection_revision is not None:
                if source.lerobot is not None or request.alignment.storage_format != "lerobot_v3":
                    raise ValueError("numeric MCAP quality revision cannot select another source")
                quality_data = sessions.enter_context(
                    session.numeric_quality_input(request.quality.profile)
                )
            evaluator = _require(
                current_activity_dependencies().quality,
                "quality.QualityEvaluationPort",
            )
            quality_evidence = None
            if request.alignment.storage_format == "lerobot_v3":
                evaluation = evaluator.evaluate_with_evidence(
                    quality_data,
                    request.quality.profile,
                    observations=session.quality_observations(),
                )
                quality_report, quality_evidence = evaluation.report, evaluation.evidence
            else:
                quality_report = evaluator.evaluate_stream(
                    quality_data, session.quality_observations(), request.quality.profile
                )
            stop_if_cancelled()
            if (
                quality_report.rollout_id != quality_data.rollout_id
                or quality_report.source_sha256 != quality_data.source_sha256
                or quality_report.profile_id != request.quality.profile.profile_id
                or quality_report.profile_version != request.quality.profile.profile_version
                or quality_report.profile_sha256 != request.quality.profile.content_sha256()
                or quality_report.engine_version != request.quality.profile.engine_version
                or quality_report.start_ns != quality_data.start_ns
                or quality_report.end_ns != quality_data.end_ns
            ):
                raise ValueError("Quality report lineage does not match activity input")
            if quality_evidence is not None:
                _require(
                    current_activity_dependencies().episode_packages, "episode_store.service"
                ).quality_evidence.put(evaluation)
            if current_activity_dependencies().quality_reports is not None:
                if request.quality.project_id is None or request.quality.region_code is None:
                    raise ValueError("quality persistence requires project_id and region_code")
                current_activity_dependencies().quality_reports.put_report(
                    project_id=request.quality.project_id,
                    region_code=request.quality.region_code,
                    report=quality_report,
                )
            quality_output = QualityActivityOutput(report=quality_report)
            if quality_report.status is QualityStatus.REJECT:
                return IngestSourceProcessingActivityOutput(
                    verification=verification_output,
                    quality=quality_output,
                )

            from hc_data_platform.quality.boundaries import conversion_window

            window_start, window_end = conversion_window(
                quality_report, request.alignment.profile.frequency_hz
            )
            alignment_data = session.alignment_data.model_copy(
                update={"start_ns": window_start, "end_ns": window_end}
            )
            effective_request = request.alignment.model_copy(
                update={"data": alignment_data, "source": None}
            )
            alignment = _require(current_activity_dependencies().alignment, "alignment.AlignmentPort")
            writer = _require(
                current_activity_dependencies().fragment_writers,
                "alignment.FragmentWriterFactoryPort",
            ).create(effective_request)
            tolerance = (
                max(
                    request.alignment.profile.default_tolerance_ns,
                    *request.alignment.profile.stream_tolerance_ns.values(),
                )
                if request.alignment.profile.stream_tolerance_ns
                else request.alignment.profile.default_tolerance_ns
            )
            # Consume the entire session for its audit receipt, but do not retain
            # a long normal waiting period in the alignment lookahead buffers.
            samples = (
                (topic, sample)
                for topic, sample in session.alignment_samples()
                if window_start - tolerance <= sample.timestamp_ns < window_end + tolerance
            )
            staged_manifest = alignment.align_stream_to_writer(
                rollout_id=alignment_data.rollout_id,
                source_sha256=alignment_data.source_sha256,
                attempt_id=alignment_data.attempt_id,
                start_ns=alignment_data.start_ns,
                end_ns=alignment_data.end_ns,
                stream_kinds={name: stream.kind for name, stream in alignment_data.streams.items()},
                samples=samples,
                profile=request.alignment.profile,
                writer=writer,
            )
            stop_if_cancelled()
            if (
                staged_manifest.rollout_id != alignment_data.rollout_id
                or staged_manifest.source_sha256 != alignment_data.source_sha256
                or staged_manifest.attempt_id != alignment_data.attempt_id
                or staged_manifest.frequency_hz != request.alignment.profile.frequency_hz
            ):
                raise ValueError("Alignment manifest lineage does not match activity input")
            if current_activity_dependencies().alignment_manifests is not None:
                if request.alignment.region_code is None:
                    raise ValueError("alignment persistence requires region_code")
                current_activity_dependencies().alignment_manifests.put_ready_manifest(
                    project_id=request.alignment.project_id,
                    region_code=request.alignment.region_code,
                    manifest=staged_manifest,
                )
            original_videos = getattr(session, "original_videos", {})
            staging = _publish_alignment_staging(
                request.alignment,
                staged_manifest,
                camera_ids=tuple(
                    name
                    for name, stream in alignment_data.streams.items()
                    if stream.kind is ModalityKind.IMAGE
                    and name not in original_videos
                    and not (
                        request.alignment.storage_format == "lerobot_v3" and source.lerobot is None
                    )
                ),
            )
            if original_videos:
                staging = staging.model_copy(update={"original_videos": original_videos})
            native_plan, expected_version = None, None
            if request.alignment.storage_format == "lerobot_v3":
                if source.lerobot is None:
                    from hc_data_platform.episode_store.mcap_package import freeze_mcap_plan

                    native_plan = freeze_mcap_plan(
                        session,
                        request.alignment,
                        staged_manifest,
                        staging,
                        quality_report,
                        quality_evidence=quality_evidence,
                        numeric_profile=request.quality.profile,
                        schemas=_require(current_activity_dependencies().episode_packages, "episode_store").schemas,
                    )
                else:
                    from hc_data_platform.lerobot_imports.package import freeze_native_plan

                    native_plan = freeze_native_plan(
                        session,
                        request.alignment,
                        staged_manifest,
                        staging,
                        quality_report,
                        quality_evidence=quality_evidence,
                        schemas=_require(current_activity_dependencies().episode_packages, "episode_store").schemas,
                    )
                native_plan = _require(
                    current_activity_dependencies().robot_scenes, "robotics.scene_snapshots"
                ).freeze_package(native_plan)
            else:
                catalog = _require_gen1_catalog(current_activity_dependencies().catalog, "lance_catalog.LanceCatalogPort")
                expected_version = _ingest_dataset_version(
                    catalog,
                    request.alignment.dataset_id,
                    request.alignment.project_id,
                    staged_manifest.rollout_id,
                )
            alignment_output = AlignmentActivityOutput(
                staged_manifest=staged_manifest,
                alignment_staging=staging,
                expected_dataset_version=expected_version,
                native_package_plan=native_plan,
            )
            return IngestSourceProcessingActivityOutput(
                verification=verification_output,
                quality=quality_output,
                alignment=alignment_output,
                frame_selection=session.frame_selection(),
            )

    with _worker_scope(
        source.project_id,
        source.region_code,
        source.rollout_id,
        organization_id=source.organization_id,
    ):
        result = await _invoke(
            "ingest_source_processing",
            process,
            on_cancel=cancel_event.set,
        )
    if result.quality is not None:
        QC_OUTCOMES.labels(
            outcome=result.quality.report.status.value,
            profile_id=result.quality.report.profile_id,
        ).inc()
    return result


@activity.defn(name=MATERIALIZE_INGEST_PROJECTION_ACTIVITY)
async def materialize_ingest_projection(
    request: ProjectionMaterializationActivityInput,
) -> ProjectionMaterializationActivityOutput:
    source = request.source
    with _worker_scope(
        source.project_id,
        source.region_code,
        source.rollout_id,
        organization_id=source.organization_id,
    ):
        materialized = await _invoke(
            "projection_materialization",
            lambda: _require(
                current_activity_dependencies().ingest_projection,
                "workflow.IngestProjectionPort",
            ).materialize(source),
        )
    if (
        materialized.project_id != source.project_id
        or materialized.region_code != source.region_code
        or materialized.rollout_id != source.rollout_id
        or materialized.source_sha256 != source.source_sha256
        or materialized.materialization is None
    ):
        raise ValueError("materialized projection lineage does not match its source")
    return ProjectionMaterializationActivityOutput(source=materialized)


@activity.defn(name=CLEANUP_INGEST_PROJECTION_ACTIVITY)
async def cleanup_ingest_projection(
    request: ProjectionCleanupActivityInput,
) -> ProjectionCleanupActivityOutput:
    source = request.source
    if source.materialization is None:
        return ProjectionCleanupActivityOutput()
    with _worker_scope(
        source.project_id,
        source.region_code,
        source.rollout_id,
        organization_id=source.organization_id,
    ):
        await _invoke(
            "projection_cleanup",
            lambda: _require(
                current_activity_dependencies().ingest_projection,
                "workflow.IngestProjectionPort",
            ).cleanup(source),
        )
    return ProjectionCleanupActivityOutput()


@activity.defn(name=EVALUATE_QUALITY_ACTIVITY)
async def evaluate_quality(request: QualityActivityInput) -> QualityActivityOutput:
    def evaluate_and_persist() -> QcReportV1:
        data = request.data
        observations: Iterable[QualityStreamObservationV1] | None = None
        if data is None:
            source = _require(request.source, "workflow.IngestProjectionSourceV1")
            projection = _require(
                current_activity_dependencies().ingest_projection,
                "workflow.IngestProjectionPort",
            )
            if source.materialization is None:
                data = projection.project_quality(source)
            else:
                data, observations = projection.project_quality_stream(source)
            if data.rollout_id != source.rollout_id or data.source_sha256 != source.source_sha256:
                raise ValueError("projected quality data lineage does not match source")
        evaluator = _require(current_activity_dependencies().quality, "quality.QualityEvaluationPort")
        report = (
            evaluator.evaluate(data, request.profile)
            if observations is None
            else evaluator.evaluate_stream(data, observations, request.profile)
        )
        if (
            report.rollout_id != data.rollout_id
            or report.source_sha256 != data.source_sha256
            or report.profile_id != request.profile.profile_id
            or report.profile_version != request.profile.profile_version
            or report.profile_sha256 != request.profile.content_sha256()
            or report.engine_version != request.profile.engine_version
            or report.start_ns != data.start_ns
            or report.end_ns != data.end_ns
        ):
            raise ValueError("Quality report lineage does not match activity input")
        if current_activity_dependencies().quality_reports is not None:
            current_activity_dependencies().quality_reports.put_report(
                project_id=request.project_id,
                region_code=request.region_code,
                report=report,
            )
        return report

    lineage = request.data or request.source
    if lineage is None:
        raise ValueError("quality activity lineage is missing")
    with _worker_scope(
        request.project_id,
        request.region_code,
        lineage.rollout_id,
        organization_id=request.organization_id,
    ):
        report = await _invoke("quality", evaluate_and_persist)
    workflow_id = locator_workflow_id("ingest-rollout", request.project_id, lineage.rollout_id)
    QC_OUTCOMES.labels(
        outcome=report.status.value,
        profile_id=report.profile_id,
    ).inc()
    log_event(
        logger,
        logging.INFO,
        "ACTIVITY.QUALITY_COMPLETED",
        workflow_id=workflow_id,
    )
    return QualityActivityOutput(report=report)


@activity.defn(name=ALIGN_FRAGMENT_ACTIVITY)
async def align_fragment(request: AlignmentActivityInput) -> AlignmentActivityOutput:
    def align_and_stage() -> AlignmentActivityOutput:
        data = request.data
        effective_request = request
        stream_samples: Iterable[tuple[str, TimedSampleV1]] | None = None
        if data is None:
            source = _require(request.source, "workflow.IngestProjectionSourceV1")
            projection = _require(
                current_activity_dependencies().ingest_projection,
                "workflow.IngestProjectionPort",
            )
            if source.materialization is None:
                data = projection.project_alignment(source)
            else:
                data, stream_samples = projection.project_alignment_stream(source)
            if data.rollout_id != source.rollout_id or data.source_sha256 != source.source_sha256:
                raise ValueError("projected alignment data lineage does not match source")
            effective_request = request.model_copy(update={"data": data, "source": None})
        alignment = _require(current_activity_dependencies().alignment, "alignment.AlignmentPort")
        writers = _require(current_activity_dependencies().fragment_writers, "alignment.FragmentWriterFactoryPort")
        catalog = _require_gen1_catalog(current_activity_dependencies().catalog, "lance_catalog.LanceCatalogPort")
        writer = writers.create(effective_request)
        manifest = (
            alignment.align_to_writer(data, request.profile, writer)
            if stream_samples is None
            else alignment.align_stream_to_writer(
                rollout_id=data.rollout_id,
                source_sha256=data.source_sha256,
                attempt_id=data.attempt_id,
                start_ns=data.start_ns,
                end_ns=data.end_ns,
                stream_kinds={name: stream.kind for name, stream in data.streams.items()},
                samples=stream_samples,
                profile=request.profile,
                writer=writer,
            )
        )
        if (
            manifest.rollout_id != data.rollout_id
            or manifest.source_sha256 != data.source_sha256
            or manifest.attempt_id != data.attempt_id
            or manifest.frequency_hz != request.profile.frequency_hz
        ):
            raise ValueError("Alignment manifest lineage does not match activity input")
        if current_activity_dependencies().alignment_manifests is not None:
            current_activity_dependencies().alignment_manifests.put_ready_manifest(
                project_id=request.project_id,
                region_code=request.region_code,
                manifest=manifest,
            )
        staging = _publish_alignment_staging(
            request,
            manifest,
            camera_ids=tuple(
                name for name, stream in data.streams.items() if stream.kind is ModalityKind.IMAGE
            ),
        )
        expected_dataset_version = _ingest_dataset_version(
            catalog, request.dataset_id, request.project_id, manifest.rollout_id
        )
        return AlignmentActivityOutput(
            staged_manifest=manifest,
            alignment_staging=staging,
            expected_dataset_version=expected_dataset_version,
        )

    lineage = request.data or request.source
    if lineage is None:
        raise ValueError("alignment activity lineage is missing")
    organization_id = request.source.organization_id if request.source is not None else None
    with _worker_scope(
        request.project_id,
        request.region_code,
        lineage.rollout_id,
        organization_id=organization_id,
    ):
        return await _invoke("alignment", align_and_stage)


@activity.defn(name=COMMIT_ALIGNED_BUNDLE_ACTIVITY)
async def commit_aligned_bundle(
    request: AlignedBundleCommitActivityInput,
) -> AlignedBundleCommitActivityOutput:
    source = _require(request.alignment.source, "workflow.IngestProjectionSourceV1")
    with _worker_scope(
        request.alignment.project_id,
        request.alignment.region_code,
        source.rollout_id,
        organization_id=source.organization_id,
    ):
        return await _invoke("aligned_bundle_commit", lambda: _commit_aligned_bundle(request))


@activity.defn(name=COMMIT_FRAGMENT_ACTIVITY)
async def commit_fragment(request: CatalogCommitActivityInput) -> CatalogCommitActivityOutput:
    def commit() -> CatalogCommitActivityOutput:
        catalog = _require_gen1_catalog(current_activity_dependencies().catalog, "lance_catalog.LanceCatalogPort")
        version, ready = catalog.commit_fragment(
            request.fragment.manifest,
            request.fragment.steps,
        )
        LANCE_COMMITS.labels(
            outcome="success",
        ).inc()
        return CatalogCommitActivityOutput(version=version, derived_ready=ready)

    manifest = request.fragment.manifest
    with _worker_scope(manifest.project_id, None, manifest.dataset_id, organization_id=getattr(manifest, "organization_id", None)):
        return await _invoke("lance_commit", commit)



ALL_ACTIVITIES = (
    persist_workflow_job,
    reserve_ingest,
    prepare_aligned_media,
    commit_prepared_bundle,
    update_continuous_episode_state,
    qc_continuous_episode,
    qc_continuous_recording,
    fail_recording_quality,
    align_continuous_episode,
    commit_continuous_episode_bundle,
    parse_manifest,
    verify_raw,
    process_ingest_source,
    materialize_ingest_projection,
    cleanup_ingest_projection,
    evaluate_quality,
    align_fragment,
    commit_fragment,
    commit_aligned_bundle,
    create_annotation_task,
    create_aligned_media,
    cleanup_uncommitted_aligned_media,
    cleanup_alignment_staging,
    publish_dataset,
    preflight_export,
    export_dataset,
    verify_export_artifact,
    reconcile_catalog,
    reconcile_publication,
)

__all__ = [
    "ALL_ACTIVITIES",
    "ActivityDependencies",
    "AlignedMediaArtifactStorePort",
    "AlignedMediaGenerationPort",
    "AlignedMediaRepositoryPort",
    "AlignmentManifestPersistencePort",
    "AutomaticAnnotationTaskPort",
    "CatalogFragmentAdapterPort",
    "CatalogReconciliationPort",
    "ContinuousEpisodeProcessingPort",
    "DatasetExportPort",
    "DatasetIngestProjectionPort",
    "DatasetPublishingPort",
    "FragmentWriterFactoryPort",
    "IngestProjectionPort",
    "LocalIngestProjectionSessionPort",
    "PublicationReconciliationPort",
    "QualityReportPersistencePort",
    "VerificationReportPersistencePort",
    "WorkflowJobPersistencePort",
    "WorkflowPortNotConfigured",
    "_HEARTBEAT_INTERVAL_SECONDS",
    "_MEDIA_ACTIVITY_SLOTS",
    "_dependencies",
    "_commit_aligned_bundle",
    "_heartbeat",
    "_invoke",
    "_media_attempt_scope",
    "_publish_alignment_staging",
    "_require",
    "_with_heartbeats",
    "_worker_scope",
    "_write_alignment_camera_shards",
    "align_continuous_episode",
    "align_fragment",
    "cleanup_alignment_staging",
    "cleanup_ingest_projection",
    "cleanup_uncommitted_aligned_media",
    "commit_aligned_bundle",
    "commit_continuous_episode_bundle",
    "commit_fragment",
    "commit_prepared_bundle",
    "configure_activity_dependencies",
    "configure_activity_maintenance",
    "create_aligned_media",
    "create_annotation_task",
    "current_activity_dependencies",
    "evaluate_quality",
    "export_dataset",
    "fail_recording_quality",
    "materialize_ingest_projection",
    "parse_manifest",
    "persist_workflow_job",
    "preflight_export",
    "prepare_aligned_media",
    "process_ingest_source",
    "publish_dataset",
    "qc_continuous_episode",
    "qc_continuous_recording",
    "reconcile_catalog",
    "reconcile_publication",
    "reserve_ingest",
    "update_continuous_episode_state",
    "verify_export_artifact",
    "verify_raw",
]
