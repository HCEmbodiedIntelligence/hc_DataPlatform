"""Media, catalog, publishing, pipeline, and activity composition helpers."""

from __future__ import annotations

from datetime import timedelta
from functools import partial
from pathlib import Path
from typing import Any

from hc_data_platform.aligned_media.artifact_store import (
    S3AlignedMediaArtifactStore,
)
from hc_data_platform.aligned_media.audit import (
    AlignedMediaAuditRecorder,
    PostgresAlignedMediaAuditRecorder,
)
from hc_data_platform.aligned_media.capacity import PostgresMediaCapacityGate
from hc_data_platform.aligned_media.encoder import FFmpegMp4Encoder
from hc_data_platform.aligned_media.postgres import PostgresAlignedMediaRepository
from hc_data_platform.aligned_media.profiles import AlignedMediaProfileCatalog
from hc_data_platform.aligned_media.service import (
    AlignedMediaAuthorizationService,
    AlignedMediaGenerationService,
)
from hc_data_platform.aligned_media.staging import ArrowAlignedFrameReader
from hc_data_platform.alignment.engine import AlignmentEngine
from hc_data_platform.annotation.delivery_queries import PostgresAnnotationDeliveries
from hc_data_platform.annotation.ingest_queries import dataset_schema_targets
from hc_data_platform.annotation.sampling import FrameSelectionSampler
from hc_data_platform.capture_schemes.web_uploads import PostgresWebUploadPlans
from hc_data_platform.collection_tasks.ingest_queries import task_dataset
from hc_data_platform.continuous_recordings.processing import (
    ContinuousEpisodeProcessingService,
    PostgresContinuousEpisodeWorkflowInputResolver,
)
from hc_data_platform.continuous_recordings.quality import RecordingQualityService
from hc_data_platform.continuous_recordings.registration import PostgresRecordingRegistration
from hc_data_platform.core.config import Settings
from hc_data_platform.dataset_registry.ingest_projection import PostgresDatasetIngestProjector
from hc_data_platform.dataset_registry.revision_proof import revision_row_hash
from hc_data_platform.episode_store.legacy_previews import LegacyConversionPreviews
from hc_data_platform.episode_store.publication_receipts import EpisodePublicationReceipts
from hc_data_platform.ingest.manifest import ObjectStorageManifestParser
from hc_data_platform.ingest.postgres import PostgresIngestPersistence
from hc_data_platform.ingest.projection_metadata import build_alignment_metadata
from hc_data_platform.ingest.raw_sources import PostgresRawSourceRepository
from hc_data_platform.ingest.schema_planning import build_dataset_schema
from hc_data_platform.integrations.logical_samples import (
    EpisodeSampleAdapter,
    LanceSampleAdapter,
    SampleAdapters,
)
from hc_data_platform.integrations.logical_scene import LogicalSceneReader
from hc_data_platform.integrations.publication import postgres_publication_effects
from hc_data_platform.lance_catalog.adapters import (
    PostgresAdvisoryDatasetLock,
    PostgresCatalogAdapter,
)
from hc_data_platform.lance_catalog.audit import PostgresLanceCatalogAuditRecorder
from hc_data_platform.lance_catalog.service import LanceCatalogService
from hc_data_platform.lerobot_imports.configuration import validate_target
from hc_data_platform.lerobot_imports.delivery import NativeDeliveryProjection
from hc_data_platform.lerobot_imports.pipeline import LeRobotPipeline
from hc_data_platform.lerobot_imports.planning_queries import PostgresNativePlanningQuery
from hc_data_platform.lerobot_imports.service import LeRobotWebUploadService
from hc_data_platform.lerobot_imports.state_store import PostgresNativeProcessingState
from hc_data_platform.logical_data.service import LogicalDataService
from hc_data_platform.object_storage.artifact_adapters import S3ProjectionArtifactStore
from hc_data_platform.publishing.adapters import (
    ApprovedAnnotationSnapshotAdapter,
    CatalogSnapshotAdapter,
    StepReaderAdapter,
)
from hc_data_platform.publishing.audit import PostgresExportAuditRecorder
from hc_data_platform.publishing.contracts import (
    LEGACY_LEROBOT_EXPORT_REVISION,
    LEROBOT_EXPORT_REVISION,
)
from hc_data_platform.publishing.export_assets import PostgresExportAssets
from hc_data_platform.publishing.exporters import LanceSnapshotExporter, LeRobotV3Exporter
from hc_data_platform.publishing.postgres import (
    PostgresCatalogRolloutState,
    PostgresPublishedManifestRepository,
)
from hc_data_platform.publishing.s3 import S3ArtifactSink
from hc_data_platform.publishing.service import DatasetPublisher, ExportCoordinator
from hc_data_platform.quality.engine import QualityEngine
from hc_data_platform.registry.snapshot_queries import (
    published_model_inputs,
)
from hc_data_platform.robot_assets.binding_queries import (
    locked_model_binding,
)
from hc_data_platform.robot_ingest.lerobot_processor import NativeLeRobotProcessor
from hc_data_platform.robot_ingest.recording_bridge import RecordingOutboxHandler
from hc_data_platform.robot_ingest.worker_components import RobotWorkerComponents
from hc_data_platform.robotics.scene_snapshots import RobotSceneSnapshots
from hc_data_platform.storage.cache_policy import SharedCachePolicy
from hc_data_platform.verification.engine import McapVerifier
from hc_data_platform.verification.ports import ChunkedObjectStorageReader, DecoderProbe
from hc_data_platform.workflow.activities import ActivityDependencies
from hc_data_platform.workflow.ingest_guard import (
    PostgresIngestCommitGuard,
    PostgresIngestDispatchGuard,
)
from hc_data_platform.workflow.ingest_plan import PostgresIngestWorkflowInputResolver
from hc_data_platform.workflow.result_queries import PostgresTerminalWorkflowResults

from .runtime_arrow import (
    ArrowCatalogFragmentAdapter,
    ArrowFragmentWriterFactory,
    PublicationReconciler,
)
from .runtime_storage import (
    _episode_packages,
    _lance_adapter,
)


def build_media_publishing_and_activities(
    *,
    resolved: Settings,
    connection_factory: Any,
    s3_client: Any,
    s3_presign_client: Any,
    object_storage: Any,
    decoder: DecoderProbe,
    include_media: bool,
    ingest: Any,
    services: dict[str, Any],
    aligned_media_repository: PostgresAlignedMediaRepository,
    aligned_media_store: S3AlignedMediaArtifactStore,
    verification_repository: Any,
    quality_repository: Any,
    alignment_repository: Any,
    workflow_jobs: Any,
) -> dict[str, Any]:
    annotation = services["annotation"]
    continuous_recording_repository = services["continuous_recording_repository"]
    robot_processing = services["robot_processing"]
    registry = services["registry"]
    dataset_page = services["dataset_page"]

    catalog_repository = PostgresCatalogAdapter(connection_factory)
    catalog = LanceCatalogService(
        _lance_adapter(resolved, s3_client),
        catalog_repository,
        PostgresAdvisoryDatasetLock(connection_factory),
    )
    episode_packages = _episode_packages(
        connection_factory,
        object_storage,
        resolved,
        catalog,
        aligned_media_repository,
        preview_signer=aligned_media_store.authorize_object,
    )
    aligned_media_profiles = AlignedMediaProfileCatalog(resolved.aligned_media_allowed_profiles)
    aligned_media = AlignedMediaAuthorizationService(
        repository=aligned_media_repository,
        store=aligned_media_store,
        profiles=aligned_media_profiles,
    )
    shared_staging_store = S3ProjectionArtifactStore(
        s3_client,
        resolved.object_store_bucket,
        Path(resolved.alignment_staging_root) / "shared",
    )
    aligned_media_generation = (
        AlignedMediaGenerationService(
            frame_reader=ArrowAlignedFrameReader(shared_staging_store),
            encoder=FFmpegMp4Encoder(
                Path(resolved.aligned_media_staging_root),
                profiles=aligned_media_profiles,
                ffmpeg_threads=resolved.media_ffmpeg_threads,
                raw_storage=object_storage,
            ),
            repository=aligned_media_repository,
            store=aligned_media_store,
            profiles=aligned_media_profiles,
            capacity_gate=PostgresMediaCapacityGate(
                connection_factory,
                limit=resolved.media_global_max_concurrent_generations,
            ),
        )
        if include_media
        else None
    )
    aligned_media_audit: AlignedMediaAuditRecorder = PostgresAlignedMediaAuditRecorder(
        connection_factory
    )
    catalog_audit = PostgresLanceCatalogAuditRecorder(connection_factory)

    artifact_sink = S3ArtifactSink(
        s3_client,
        resolved.object_store_bucket,
        prefix=resolved.artifact_prefix,
        presign_client=s3_presign_client,
    )
    publisher = DatasetPublisher(
        catalog=CatalogSnapshotAdapter(
            catalog=catalog,
            rollout_states=PostgresCatalogRolloutState(connection_factory),
        ),
        annotations=ApprovedAnnotationSnapshotAdapter(
            annotations=annotation,
            catalog=catalog,
        ),
        repository=PostgresPublishedManifestRepository(
            connection_factory, side_effects=postgres_publication_effects
        ),
        artifact_sink=artifact_sink,
    )
    exporter = ExportCoordinator(
        source=StepReaderAdapter(catalog),
        sink=artifact_sink,
        exporters=(
            LanceSnapshotExporter(),
            LeRobotV3Exporter(PostgresExportAssets(connection_factory, object_storage)),
            LeRobotV3Exporter(
                PostgresExportAssets(connection_factory, object_storage),
                implementation_version=LEGACY_LEROBOT_EXPORT_REVISION,
            ),
        ),
        defaults={"lerobot_v3": LEROBOT_EXPORT_REVISION},
    )
    export_audit = PostgresExportAuditRecorder(connection_factory)
    robot_scenes = RobotSceneSnapshots(
        connection_factory, binding_query=locked_model_binding, model_query=published_model_inputs
    )
    dataset_ingest_projection = PostgresDatasetIngestProjector(
        connection_factory,
        native_manifest_parser=ObjectStorageManifestParser(object_storage),
        episode_packages=episode_packages,
    )
    native_raw_sources = PostgresRawSourceRepository(connection_factory)
    lerobot_pipeline = LeRobotPipeline(
        object_storage,
        catalog,
        shared_staging_store,
        Path(resolved.alignment_staging_root) / "lerobot-cache",
        raw_sources=native_raw_sources,
        state=PostgresNativeProcessingState(connection_factory),
        registrations=PostgresIngestPersistence(connection_factory),
        planning=PostgresNativePlanningQuery(
            connection_factory,
            task_datasets=task_dataset,
            schema_targets=dataset_schema_targets,
        ),
        quality_profiles=quality_repository,
        schema_builder=build_dataset_schema,
        sampler_factory=FrameSelectionSampler,
        metadata_builder=build_alignment_metadata,
        retain_source_cache=not resolved.object_store_oss_only,
        cache_max_bytes=resolved.lerobot_cache_max_bytes,
        cache_ttl_hours=resolved.lerobot_cache_ttl_hours,
        cache_retention=SharedCachePolicy(resolved, "CLEAN_PROCESSING_STAGING"),
        native_schemas=episode_packages.schemas,
        native_catalog=episode_packages.catalog,
    )
    continuous_episode_processing = ContinuousEpisodeProcessingService(
        connection_factory=connection_factory,
        repository=continuous_recording_repository,
        storage=object_storage,
        decoder=decoder,
        quality=QualityEngine(),
        alignment=AlignmentEngine(),
        fragment_writers=ArrowFragmentWriterFactory(Path(resolved.alignment_staging_root)),
        staging=shared_staging_store,
        staging_ttl=timedelta(hours=resolved.aligned_media_staging_ttl_hours),
        catalog_fragments=ArrowCatalogFragmentAdapter(catalog_repository),
        catalog=catalog,
        media_repository=aligned_media_repository,
        dataset_projection=dataset_ingest_projection,
        episode_packages=episode_packages,
        robot_scenes=robot_scenes,
    )
    recording_quality = RecordingQualityService(
        connection_factory,
        PostgresContinuousEpisodeWorkflowInputResolver(
            connection_factory,
            catalog,
            package_schemas=episode_packages.schemas,
        ),
        continuous_episode_processing,
        storage=object_storage,
    )
    lerobot_uploads = LeRobotWebUploadService(
        object_storage,
        raw_sources=ingest.raw_sources,
        authorization_ttl_seconds=resolved.ingest_part_authorization_ttl_seconds,
        target_validator=partial(validate_target, connection_factory=connection_factory),
        capture_plans=PostgresWebUploadPlans(connection_factory),
        delivery=NativeDeliveryProjection(
            ingest.raw_sources,
            PostgresTerminalWorkflowResults(connection_factory),
            PostgresAnnotationDeliveries(connection_factory),
            errors=robot_processing,
        ),
    )
    activities = ActivityDependencies(
        oss_uploads=lerobot_uploads,
        manifest_parser=ObjectStorageManifestParser(object_storage),
        verifier=McapVerifier(
            ChunkedObjectStorageReader(object_storage),
            decoder=decoder,
        ),
        quality=QualityEngine(),
        alignment=AlignmentEngine(),
        ingest_projection=PostgresIngestWorkflowInputResolver(
            connection_factory,
            ChunkedObjectStorageReader(object_storage),
            catalog,
            decoder=decoder,
            projection_store=shared_staging_store,
            projection_staging_root=(Path(resolved.alignment_staging_root) / "raw-localization"),
            projection_ttl=timedelta(hours=resolved.aligned_media_staging_ttl_hours),
            task_datasets=task_dataset,
            schema_targets=dataset_schema_targets,
            schema_builder=build_dataset_schema,
            sampler_factory=FrameSelectionSampler,
            metadata_builder=build_alignment_metadata,
            package_schemas=episode_packages.schemas,
        ),
        dataset_ingest_projection=dataset_ingest_projection,
        fragment_writers=ArrowFragmentWriterFactory(Path(resolved.alignment_staging_root)),
        alignment_staging=shared_staging_store,
        alignment_staging_ttl=timedelta(hours=resolved.aligned_media_staging_ttl_hours),
        catalog_fragments=ArrowCatalogFragmentAdapter(catalog_repository),
        catalog=catalog,
        aligned_media=aligned_media_generation,
        ingest_dispatch_guard=PostgresIngestDispatchGuard(
            connection_factory, max_active=resolved.ingest_max_active_per_dataset
        ),
        ingest_commit_guard=PostgresIngestCommitGuard(connection_factory),
        aligned_media_repository=aligned_media_repository,
        aligned_media_store=aligned_media_store,
        publisher=publisher,
        exporter=exporter,
        catalog_reconciler=catalog,
        publication_reconciler=PublicationReconciler(publisher),
        verification_reports=verification_repository,
        quality_reports=quality_repository,
        alignment_manifests=alignment_repository,
        annotation_tasks=services["automatic_annotation"],
        workflow_jobs=workflow_jobs,
        continuous_episode_processing=continuous_episode_processing,
        recording_quality=recording_quality,
        lerobot_pipeline=lerobot_pipeline,
        robot_worker=RobotWorkerComponents(
            processing=robot_processing,
            storage=object_storage,
            native_processor=partial(
                NativeLeRobotProcessor,
                lerobot_pipeline,
                raw_sources=native_raw_sources,
                quality_reports=quality_repository,
                workflow_results=PostgresTerminalWorkflowResults(connection_factory),
                publication_receipts=EpisodePublicationReceipts(
                    episode_packages.repository, episode_packages.catalog
                ),
            ),
            recording_activity=partial(
                RecordingOutboxHandler,
                connection_factory,
                object_storage,
                registrations=PostgresRecordingRegistration(),
            ),
        ),
        episode_packages=episode_packages,
        robot_scenes=robot_scenes,
    )
    logical_data = LogicalDataService(
        dataset_page,
        SampleAdapters(
            (
                EpisodeSampleAdapter(episode_packages.steps, episode_packages.previews),
                LanceSampleAdapter(
                    catalog,
                    aligned_media,
                    aligned_media_audit,
                    depth_previews=LegacyConversionPreviews(
                        episode_packages.repository,
                        episode_packages.files,
                        episode_packages.previews,
                        revision_row_hash,
                    ),
                ),
            )
        ),
        scenes=LogicalSceneReader(episode_packages.files, registry, robot_scenes),
    )
    return {
        "episode_packages": episode_packages,
        "lerobot_uploads": lerobot_uploads,
        "logical_data": logical_data,
        "catalog": catalog,
        "catalog_audit": catalog_audit,
        "aligned_media": aligned_media,
        "aligned_media_audit": aligned_media_audit,
        "publisher": publisher,
        "exporter": exporter,
        "export_audit": export_audit,
        "activities": activities,
    }
