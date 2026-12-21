"""Continuous-episode, media-preparation, publishing, export, and reconciliation activities."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from threading import Event
from typing import Any, TypeVar

from temporalio import activity
from temporalio.exceptions import ApplicationError

from hc_data_platform.aligned_media.models import (
    AlignedMediaScopeV1,
)
from hc_data_platform.annotation.automation import (
    AutomaticAnnotationBlocked,
    AutomaticAnnotationRequest,
)
from hc_data_platform.workflow.internal.publication_contracts import (
    LEGACY_EXPORT_VERSIONS,
    ExportFormatKey,
    export_format_key,
)

from .activity_runtime import (
    _MEDIA_ACTIVITY_SLOTS,
    _heartbeat,
    _invoke,
    _media_attempt_scope,
    _require,
    _worker_scope,
    current_activity_dependencies,
)
from .bundle_staging import _commit_aligned_bundle, _ingest_dataset_version
from .ingest_guard import (
    IngestCommitPending,
    IngestDatasetBusy,
)
from .media_preparation import media_scope, prepare_media, publish_prepared_media
from .models import (
    AlignedBundleCommitActivityInput,
    AlignedBundleCommitActivityOutput,
    AlignedMediaActivityInput,
    AlignedMediaActivityOutput,
    AlignedMediaCleanupActivityInput,
    AlignedMediaCleanupActivityOutput,
    AlignmentStagingCleanupActivityInput,
    AlignmentStagingCleanupActivityOutput,
    AutomaticAnnotationActivityInput,
    AutomaticAnnotationActivityOutput,
    CatalogReconciliationActivityInput,
    CatalogReconciliationActivityOutput,
    ContinuousEpisodeAlignmentActivityOutput,
    ContinuousEpisodeBundleCommitActivityInput,
    ContinuousEpisodeQcActivityOutput,
    ContinuousEpisodeStateActivityInput,
    ContinuousEpisodeStateActivityOutput,
    ContinuousEpisodeWorkflowInput,
    ExportActivityInput,
    ExportActivityOutput,
    ExportArtifactVerificationActivityInput,
    ExportArtifactVerificationActivityOutput,
    ExportPreflightActivityInput,
    ExportPreflightActivityOutput,
    IngestRolloutWorkflowInput,
    PreparedAlignedMediaV1,
    PreparedBundleCommitActivityInput,
    PublishActivityInput,
    PublishActivityOutput,
    PublishReconciliationActivityInput,
    PublishReconciliationActivityOutput,
)
from .names import (
    ALIGN_CONTINUOUS_EPISODE_ACTIVITY,
    CLEANUP_ALIGNMENT_STAGING_ACTIVITY,
    CLEANUP_UNCOMMITTED_ALIGNED_MEDIA_ACTIVITY,
    COMMIT_CONTINUOUS_EPISODE_BUNDLE_ACTIVITY,
    COMMIT_PREPARED_BUNDLE_ACTIVITY,
    CREATE_ALIGNED_MEDIA_ACTIVITY,
    CREATE_ANNOTATION_TASK_ACTIVITY,
    EXPORT_DATASET_ACTIVITY,
    PREFLIGHT_EXPORT_ACTIVITY,
    PREPARE_ALIGNED_MEDIA_ACTIVITY,
    PUBLISH_DATASET_ACTIVITY,
    QC_CONTINUOUS_EPISODE_ACTIVITY,
    RECONCILE_CATALOG_ACTIVITY,
    RECONCILE_PUBLICATION_ACTIVITY,
    RESERVE_INGEST_ACTIVITY,
    UPDATE_CONTINUOUS_EPISODE_STATE_ACTIVITY,
    VERIFY_EXPORT_ARTIFACT_ACTIVITY,
)


@activity.defn(name=UPDATE_CONTINUOUS_EPISODE_STATE_ACTIVITY)
async def update_continuous_episode_state(
    request: ContinuousEpisodeStateActivityInput,
) -> ContinuousEpisodeStateActivityOutput:
    with _worker_scope(
        request.project_id,
        request.region_code,
        f"{request.recording_id}/{request.episode_id}",
        organization_id=request.organization_id,
    ):
        return await _invoke(
            "continuous_episode_state",
            lambda: _require(
                current_activity_dependencies().continuous_episode_processing,
                "continuous_recordings.ContinuousEpisodeProcessingService",
            ).update_state(request),
        )


@activity.defn(name="continuous-recording.quality")
async def qc_continuous_recording(request: dict) -> dict:
    with _worker_scope(request["project_id"], request["region_code"], request["recording_id"],
                       organization_id=request["organization_id"]):
        return await _invoke("recording_quality", lambda: _require(
            current_activity_dependencies().recording_quality, "RecordingQualityService").run(request))


@activity.defn(name="continuous-recording.quality.failed")
async def fail_recording_quality(request: dict) -> None:
    with _worker_scope(request["project_id"], request["region_code"], request["recording_id"],
                       organization_id=request["organization_id"]):
        await _invoke("recording_quality_failure", lambda: _require(
            current_activity_dependencies().recording_quality, "RecordingQualityService").failed(request))


@activity.defn(name=QC_CONTINUOUS_EPISODE_ACTIVITY)
async def qc_continuous_episode(
    request: ContinuousEpisodeWorkflowInput,
) -> ContinuousEpisodeQcActivityOutput:
    source = request.projection
    with _worker_scope(
        source.project_id,
        source.region_code,
        source.rollout_id,
        organization_id=source.organization_id,
    ):
        return await _invoke(
            "continuous_episode_qc",
            lambda: _require(
                current_activity_dependencies().continuous_episode_processing,
                "continuous_recordings.ContinuousEpisodeProcessingService",
            ).qc(request),
        )


@activity.defn(name=ALIGN_CONTINUOUS_EPISODE_ACTIVITY)
async def align_continuous_episode(
    request: ContinuousEpisodeWorkflowInput,
) -> ContinuousEpisodeAlignmentActivityOutput:
    source = request.projection
    with _worker_scope(
        source.project_id,
        source.region_code,
        source.rollout_id,
        organization_id=source.organization_id,
    ):
        return await _invoke(
            "continuous_episode_alignment",
            lambda: _require(
                current_activity_dependencies().continuous_episode_processing,
                "continuous_recordings.ContinuousEpisodeProcessingService",
            ).align(request),
        )


@activity.defn(name=COMMIT_CONTINUOUS_EPISODE_BUNDLE_ACTIVITY)
async def commit_continuous_episode_bundle(
    request: ContinuousEpisodeBundleCommitActivityInput,
) -> AlignedBundleCommitActivityOutput:
    source = request.workflow_input.projection
    with _worker_scope(
        source.project_id,
        source.region_code,
        source.rollout_id,
        organization_id=source.organization_id,
    ):
        return await _invoke(
            "continuous_episode_commit",
            lambda: _require(
                current_activity_dependencies().continuous_episode_processing,
                "continuous_recordings.ContinuousEpisodeProcessingService",
            ).commit_bundle(
                workflow_input=request.workflow_input,
                alignment=request.alignment,
                staged_manifest=request.staged_manifest,
                alignment_staging=request.alignment_staging,
                expected_dataset_version=request.expected_dataset_version,
                expected_camera_ids=request.expected_camera_ids,
                media_artifacts=request.media_artifacts,
                package_plan=request.package_plan,
            ),
        )


@activity.defn(name=CREATE_ANNOTATION_TASK_ACTIVITY)
async def create_annotation_task(
    request: AutomaticAnnotationActivityInput,
) -> AutomaticAnnotationActivityOutput:
    if request.organization_id is None:
        raise ApplicationError(
            "automatic annotation activity requires an organization scope",
            type="ORGANIZATION_SCOPE_MISSING",
            non_retryable=True,
        )

    def create() -> AutomaticAnnotationActivityOutput:
        takeover_steps = ()
        if request.has_recorded_takeovers:
            from hc_data_platform.continuous_recordings.takeovers import committed_takeover_steps

            if request.data_ref is None:
                raise ValueError("MCAP takeover annotation requires a committed Episode")
            packages = _require(current_activity_dependencies().episode_packages, "episode_store.service")
            package = packages.files.open(
                request.data_ref.identity, request.data_ref.data_version_id
            )
            takeover_steps = committed_takeover_steps(package)
        task = _require(
            current_activity_dependencies().annotation_tasks,
            "annotation.AutomaticAnnotationTaskService",
        ).ensure_task(
            AutomaticAnnotationRequest(
                project_id=request.project_id,
                region_code=request.region_code,
                rollout_id=request.rollout_id,
                dataset_id=request.dataset_id,
                dataset_version=request.dataset_version,
                lance_version=request.lance_version,
                data_ref=request.data_ref,
                dataset_schema_snapshot_id=request.dataset_schema_snapshot_id,
                base_step_count=request.base_step_count,
                source_workflow_id=request.source_workflow_id,
                task_kind=request.task_kind,
                frame_selection=request.frame_selection,
                task_labels=request.task_labels,
                takeover_steps=takeover_steps,
            )
        )
        return AutomaticAnnotationActivityOutput(task_id=task.task_id)

    with _worker_scope(
        request.project_id,
        request.region_code,
        request.rollout_id,
        organization_id=request.organization_id,
    ):

        def optional_create() -> AutomaticAnnotationActivityOutput:
            try:
                return create()
            except AutomaticAnnotationBlocked:
                if not request.allow_unconfigured:
                    raise
                return AutomaticAnnotationActivityOutput(status="PENDING_CONFIGURATION")

        return await _invoke("annotation_task", optional_create)


@activity.defn(name=CREATE_ALIGNED_MEDIA_ACTIVITY)
async def create_aligned_media(
    request: AlignedMediaActivityInput,
) -> AlignedMediaActivityOutput:
    media_request = request.request
    with _worker_scope(
        media_request.project_id,
        request.region_code,
        f"{media_request.dataset_id}/{media_request.rollout_id}/{media_request.camera_id}",
        organization_id=request.organization_id,
    ):
        while True:
            try:
                await asyncio.wait_for(_MEDIA_ACTIVITY_SLOTS.acquire(), timeout=10)
                break
            except TimeoutError:
                _heartbeat("aligned_media", "queued")
        try:
            cancel_event = Event()
            with _media_attempt_scope(
                f"{media_request.dataset_id}/{media_request.rollout_id}/{media_request.camera_id}"
            ):
                artifact = await _invoke(
                    "aligned_media",
                    lambda: _require(
                        current_activity_dependencies().aligned_media,
                        "aligned_media.AlignedMediaGenerationService",
                    ).generate(
                        AlignedMediaScopeV1(
                            organization_id=request.organization_id,
                            project_id=media_request.project_id,
                            region_code=request.region_code,
                        ),
                        media_request,
                        cancelled=cancel_event.is_set,
                    ),
                    on_cancel=cancel_event.set,
                )
        finally:
            _MEDIA_ACTIVITY_SLOTS.release()
    return AlignedMediaActivityOutput(artifact=artifact)


@activity.defn(name=RESERVE_INGEST_ACTIVITY)
async def reserve_ingest(request: IngestRolloutWorkflowInput) -> None:
    with _worker_scope(
        request.project_id,
        request.region_code,
        request.rollout_id,
        organization_id=request.organization_id,
    ):
        try:
            await _invoke(
                "ingest_reservation",
                lambda: _require(
                    current_activity_dependencies().ingest_dispatch_guard, "ingest_dispatch_guard"
                ).reserve(request, activity.info().workflow_id),
            )
        except IngestDatasetBusy as exc:
            raise ApplicationError(str(exc), type=exc.code, non_retryable=True) from exc


@activity.defn(name=PREPARE_ALIGNED_MEDIA_ACTIVITY)
async def prepare_aligned_media(request: AlignedMediaActivityInput) -> PreparedAlignedMediaV1:
    with _worker_scope(
        request.request.project_id,
        request.region_code,
        request.request.rollout_id,
        organization_id=request.organization_id,
    ):
        cancel = Event()
        with _media_attempt_scope(
            f"prepare/{request.request.rollout_id}/{request.request.camera_id}"
        ):
            return await _invoke(
                "media_preparation",
                lambda: prepare_media(
                    request,
                    _require(current_activity_dependencies().aligned_media, "aligned_media"),
                    _require(current_activity_dependencies().alignment_staging, "alignment_staging"),
                    cancelled=cancel.is_set,
                ),
                on_cancel=cancel.set,
            )


@activity.defn(name=COMMIT_PREPARED_BUNDLE_ACTIVITY)
async def commit_prepared_bundle(
    request: PreparedBundleCommitActivityInput,
) -> AlignedBundleCommitActivityOutput:
    source = _require(request.alignment.source, "alignment.source")
    scope = AlignedMediaScopeV1(
        organization_id=_require(source.organization_id, "source.organization_id"),
        project_id=request.alignment.project_id,
        region_code=_require(request.alignment.region_code, "alignment.region_code"),
    )

    def commit() -> AlignedBundleCommitActivityOutput:
        cameras = [item.input.request.camera_id for item in request.prepared_media]
        if len(cameras) != len(set(cameras)) or set(cameras) != set(request.expected_camera_ids):
            raise ValueError("prepared bundle must cover every camera exactly once")
        for item in request.prepared_media:
            media = item.input.request
            if (
                media_scope(item.input) != scope
                or media.dataset_id != request.alignment.dataset_id
                or media.rollout_id != source.rollout_id
                or media.source_sha256 != source.source_sha256
                or media.alignment != request.alignment_staging
                or item.encoded.frame_count != request.staged_manifest.row_count
                or abs(item.encoded.duration_seconds - request.staged_manifest.row_count / 30)
                > 1 / 30
                or item.encoded.original_source
                != media.alignment.original_videos.get(media.camera_id)
            ):
                raise ValueError("prepared media lineage does not match its commit")
        guard = _require(current_activity_dependencies().ingest_commit_guard, "ingest_commit_guard")
        with guard.acquire(scope, request.alignment.dataset_id, source.rollout_id):
            version = _ingest_dataset_version(
                _require(current_activity_dependencies().catalog, "catalog"),
                request.alignment.dataset_id,
                scope.project_id,
                source.rollout_id,
            )
            artifacts = tuple(
                publish_prepared_media(
                    item,
                    version,
                    _require(current_activity_dependencies().aligned_media, "aligned_media"),
                    _require(current_activity_dependencies().alignment_staging, "alignment_staging"),
                )
                for item in request.prepared_media
            )
            return _commit_aligned_bundle(
                AlignedBundleCommitActivityInput(
                    alignment=request.alignment,
                    staged_manifest=request.staged_manifest,
                    alignment_staging=request.alignment_staging,
                    expected_dataset_version=version,
                    expected_camera_ids=request.expected_camera_ids,
                    media_artifacts=artifacts,
                )
            )

    with _worker_scope(
        scope.project_id,
        scope.region_code,
        source.rollout_id,
        organization_id=scope.organization_id,
    ):
        try:
            return await _invoke("prepared_bundle_commit", commit)
        except IngestCommitPending as exc:
            # Durable workflow timers wait without occupying an activity slot.
            raise ApplicationError(str(exc), type=exc.code, non_retryable=True) from exc


@activity.defn(name=CLEANUP_UNCOMMITTED_ALIGNED_MEDIA_ACTIVITY)
async def cleanup_uncommitted_aligned_media(
    request: AlignedMediaCleanupActivityInput,
) -> AlignedMediaCleanupActivityOutput:
    scope = AlignedMediaScopeV1(
        organization_id=request.organization_id,
        project_id=request.project_id,
        region_code=request.region_code,
    )
    artifact_ids = tuple(artifact.artifact_id for artifact in request.artifacts)

    def cleanup() -> AlignedMediaCleanupActivityOutput:
        repository = _require(
            current_activity_dependencies().aligned_media_repository,
            "aligned_media.AlignedMediaRepositoryPort",
        )
        store = _require(
            current_activity_dependencies().aligned_media_store,
            "aligned_media.AlignedMediaArtifactStorePort",
        )
        identities = {
            (artifact.dataset_id, artifact.dataset_version, artifact.rollout_id)
            for artifact in request.artifacts
        }
        if len(identities) != 1:
            raise ValueError("aligned media cleanup requires one Dataset-version rollout")
        dataset_id, dataset_version, rollout_id = identities.pop()
        if current_activity_dependencies().catalog is None:
            raise ApplicationError(
                "Gen-1 lance_catalog cleanup has been retired; use episode_store packages.",
                type="GEN1_LANCE_CATALOG_RETIRED",
                non_retryable=True,
            )
        current = current_activity_dependencies().catalog.current_version(
            dataset_id, project_id=request.project_id
        )
        if (
            current is not None
            and current.version >= dataset_version
            and rollout_id in current.committed_rollouts
        ):
            # The cross-system commit won the race. Repair the PostgreSQL marker
            # instead of deleting MP4s already referenced by the visible Lance version.
            repository.mark_dataset_committed(
                scope=scope,
                artifact_ids=artifact_ids,
                now=datetime.now(timezone.utc),
            )
            return AlignedMediaCleanupActivityOutput(deleted_bytes=0)
        objects = repository.begin_abandon_uncommitted(
            scope=scope,
            artifact_ids=artifact_ids,
            error_code="ALIGNED_MEDIA_BUNDLE_ABORTED",
            now=datetime.now(timezone.utc),
        )
        deleted = store.delete_exact(objects)
        repository.complete_abandon_uncommitted(
            scope=scope,
            artifact_ids=artifact_ids,
            now=datetime.now(timezone.utc),
        )
        return AlignedMediaCleanupActivityOutput(deleted_bytes=deleted)

    with _worker_scope(
        request.project_id,
        request.region_code,
        "aligned-media-bundle-cleanup",
        organization_id=request.organization_id,
    ):
        return await _invoke("aligned_media_bundle_cleanup", cleanup)


@activity.defn(name=CLEANUP_ALIGNMENT_STAGING_ACTIVITY)
async def cleanup_alignment_staging(
    request: AlignmentStagingCleanupActivityInput,
) -> AlignmentStagingCleanupActivityOutput:
    def cleanup() -> AlignmentStagingCleanupActivityOutput:
        store = _require(
            current_activity_dependencies().alignment_staging,
            "object_storage.StagedArtifactStore",
        )
        for prepared in request.prepared_media:
            if prepared.object_key is not None:
                if (
                    prepared.input.organization_id,
                    prepared.input.request.project_id,
                    prepared.input.region_code,
                ) != (request.organization_id, request.project_id, request.region_code):
                    raise ValueError("prepared media cleanup scope mismatch")
                store.delete(prepared.object_key)
        for shard in request.staging.camera_shards.values():
            store.delete(shard.object_key)
        store.delete(request.staging.object_key)
        return AlignmentStagingCleanupActivityOutput()

    with _worker_scope(
        request.project_id,
        request.region_code,
        request.staging.object_key,
        organization_id=request.organization_id,
    ):
        return await _invoke("alignment_staging_cleanup", cleanup)


_T = TypeVar("_T")


def _require_gen1_catalog_reconciler(reconciler: Any) -> Any:
    if reconciler is None:
        raise ApplicationError(
            "Gen-1 lance_catalog reconciliation has been retired; use episode_store packages.",
            type="GEN1_LANCE_CATALOG_RETIRED",
            non_retryable=True,
        )
    return reconciler


def _require_gen1_port(dependency: _T | None, name: str) -> _T:
    if dependency is None:
        raise ApplicationError(
            f"Gen-1 publishing/export ({name}) has been retired; use episode_store collection deliveries.",
            type="GEN1_PUBLISHING_RETIRED",
            non_retryable=True,
        )
    return dependency


@activity.defn(name=PUBLISH_DATASET_ACTIVITY)
async def publish_dataset(request: PublishActivityInput) -> PublishActivityOutput:
    publish_request = request.request
    with _worker_scope(
        publish_request.project_id,
        None,
        f"{publish_request.dataset_id}/{publish_request.dataset_version}",
    organization_id=getattr(publish_request, "organization_id", None),):
        manifest = await _invoke(
            "publishing",
            lambda: _require_gen1_port(current_activity_dependencies().publisher, "publishing.DatasetPublisher").publish(
                publish_request
            ),
        )
    return PublishActivityOutput(manifest=manifest)


def _export_implementation_version(format: ExportFormatKey, version: str | None) -> str:
    frozen = version or LEGACY_EXPORT_VERSIONS.get(export_format_key(format))
    if frozen is None:
        raise ApplicationError(
            "export implementation version is missing",
            type="EXPORT_IMPLEMENTATION_UNAVAILABLE",
            non_retryable=True,
        )
    return frozen


@activity.defn(name=EXPORT_DATASET_ACTIVITY)
async def export_dataset(request: ExportActivityInput) -> ExportActivityOutput:
    manifest = request.manifest
    with _worker_scope(
        manifest.project_id,
        None,
        f"{manifest.dataset_id}/{manifest.dataset_version}",
    organization_id=getattr(manifest, "organization_id", None),):
        result = await _invoke(
            "export",
            lambda: _require_gen1_port(current_activity_dependencies().exporter, "publishing.ExportCoordinator").export(
                manifest,
                format=request.format,
                attempt_id=request.attempt_id,
                implementation_version=_export_implementation_version(
                    request.format, request.implementation_version
                ),
            ),
        )
    return ExportActivityOutput(result=result)


@activity.defn(name=PREFLIGHT_EXPORT_ACTIVITY)
async def preflight_export(
    request: ExportPreflightActivityInput,
) -> ExportPreflightActivityOutput:
    manifest = request.manifest
    with _worker_scope(
        manifest.project_id,
        None,
        f"{manifest.dataset_id}/{manifest.dataset_version}",
    organization_id=getattr(manifest, "organization_id", None),):
        row_count = await _invoke(
            "export_preflight",
            lambda: _require_gen1_port(current_activity_dependencies().exporter, "publishing.ExportCoordinator").preflight(
                manifest,
                format=request.format,
                implementation_version=_export_implementation_version(
                    request.format, request.implementation_version
                ),
            ),
        )
    return ExportPreflightActivityOutput(row_count=row_count)


@activity.defn(name=VERIFY_EXPORT_ARTIFACT_ACTIVITY)
async def verify_export_artifact(
    request: ExportArtifactVerificationActivityInput,
) -> ExportArtifactVerificationActivityOutput:
    result = request.result
    with _worker_scope(
        result.project_id,
        None,
        f"{result.dataset_id}/{result.dataset_version}",
    organization_id=getattr(result, "organization_id", None),):
        await _invoke(
            "export_artifact_verification",
            lambda: _require_gen1_port(
                current_activity_dependencies().exporter, "publishing.ExportCoordinator"
            ).verify_artifact(result),
        )
    return ExportArtifactVerificationActivityOutput()


@activity.defn(name=RECONCILE_CATALOG_ACTIVITY)
async def reconcile_catalog(
    request: CatalogReconciliationActivityInput,
) -> CatalogReconciliationActivityOutput:
    with _worker_scope(request.project_id, None, request.dataset_id, organization_id=getattr(request, "organization_id", None)):
        versions = await _invoke(
            "catalog_reconciliation",
            lambda: _require_gen1_catalog_reconciler(current_activity_dependencies().catalog_reconciler).reconcile(
                request.dataset_id, project_id=request.project_id
            ),
        )
    return CatalogReconciliationActivityOutput(
        repaired_versions=tuple(versions),
    )


@activity.defn(name=RECONCILE_PUBLICATION_ACTIVITY)
async def reconcile_publication(
    request: PublishReconciliationActivityInput,
) -> PublishReconciliationActivityOutput:
    reconciler = current_activity_dependencies().publication_reconciler
    publisher = current_activity_dependencies().publisher
    if reconciler is None and publisher is None:
        raise ApplicationError(
            "Gen-1 publishing reconciliation has been retired; use episode_store collection deliveries.",
            type="GEN1_PUBLISHING_RETIRED",
            non_retryable=True,
        )
    publish_request = request.request
    with _worker_scope(
        publish_request.project_id,
        None,
        f"{publish_request.dataset_id}/{publish_request.dataset_version}",
    organization_id=getattr(publish_request, "organization_id", None),):
        manifest = await _invoke(
            "publication_reconciliation",
            lambda: (
                reconciler.reconcile(publish_request)
                if reconciler is not None
                else _require_gen1_port(publisher, "publishing.DatasetPublisher").publish(publish_request)
            ),
        )
    return PublishReconciliationActivityOutput(manifest=manifest)


