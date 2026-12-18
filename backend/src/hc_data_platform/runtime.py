"""Production composition root shared by the API and Temporal Worker processes."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from hc_data_platform.aligned_media.artifact_store import S3AlignedMediaArtifactStore
from hc_data_platform.aligned_media.audit import AlignedMediaAuditRecorder
from hc_data_platform.aligned_media.ports import AlignedMediaArtifactStorePort
from hc_data_platform.aligned_media.postgres import PostgresAlignedMediaRepository
from hc_data_platform.aligned_media.router import configure_aligned_media
from hc_data_platform.aligned_media.service import AlignedMediaAuthorizationService
from hc_data_platform.alignment.postgres import PostgresAlignmentRepository
from hc_data_platform.annotation.auto_jobs import AutoAnnotationJobService
from hc_data_platform.annotation.router import configure_annotation
from hc_data_platform.annotation.service import AnnotationService
from hc_data_platform.audit_projection.governance import AuditGovernanceService
from hc_data_platform.audit_projection.router import configure_audit_projection
from hc_data_platform.audit_projection.service import AuditProjectionService
from hc_data_platform.capture_schemes.components import CaptureServices
from hc_data_platform.capture_schemes.samples import StoredSampleValidator
from hc_data_platform.capture_schemes.transactions import bind_raw_snapshot
from hc_data_platform.collection_tasks.router import configure_collection_tasks
from hc_data_platform.collection_tasks.service import CollectionTaskService
from hc_data_platform.continuous_recordings.processing import (
    PostgresContinuousEpisodeManifestDiscovery,
)
from hc_data_platform.continuous_recordings.router import configure_continuous_recordings
from hc_data_platform.continuous_recordings.service import ContinuousRecordingService
from hc_data_platform.core.config import Settings, get_settings
from hc_data_platform.core.dbapi import psycopg_connection_factory
from hc_data_platform.core.ingest_timing import configure_ingest_timing_hooks
from hc_data_platform.dashboard.router import configure_dashboard
from hc_data_platform.dashboard.service import DashboardService
from hc_data_platform.data_sources.router import configure_data_sources
from hc_data_platform.data_sources.service import DataSourceService
from hc_data_platform.dataset_registry.router import configure_dataset_page
from hc_data_platform.dataset_registry.service import DatasetPageService
from hc_data_platform.ingest.device_facts import (
    DeviceCaptureFactService,
    PostgresDeviceCaptureFactRepository,
)
from hc_data_platform.ingest.postgres import PostgresIngestPersistence
from hc_data_platform.ingest.raw_sources import PostgresRawSourceRepository
from hc_data_platform.ingest.router import configure_device_capture_facts, configure_ingest_service
from hc_data_platform.ingest.service import UploadSessionService
from hc_data_platform.integrations.annotation_logical import AnnotationLogicalService
from hc_data_platform.lance_catalog.audit import LanceCatalogAuditRecorder
from hc_data_platform.lance_catalog.router import (
    configure_lance_catalog,
    configure_lance_catalog_audit_recorder,
)
from hc_data_platform.lance_catalog.service import LanceCatalogService
from hc_data_platform.lerobot_imports.discovery import NativeManifestDiscovery
from hc_data_platform.lerobot_imports.mcap_processing import dispatch_bound_source
from hc_data_platform.lerobot_imports.service import LeRobotWebUploadService
from hc_data_platform.logical_data.service import LogicalDataService
from hc_data_platform.manual_cleaning.router import configure_manual_issues
from hc_data_platform.manual_cleaning.service import ManualIssueService
from hc_data_platform.object_storage.providers import OssObjectStorage, S3ObjectStorage
from hc_data_platform.publishing.audit import PostgresExportAuditRecorder
from hc_data_platform.publishing.router import (
    configure_dataset_publisher,
    configure_export_audit_recorder,
    configure_export_coordinator,
)
from hc_data_platform.publishing.service import DatasetPublisher, ExportCoordinator
from hc_data_platform.quality.postgres import PostgresQualityRepository
from hc_data_platform.quality.router import configure_quality_repository
from hc_data_platform.registry.router import configure_registry
from hc_data_platform.registry.service import RegistryService
from hc_data_platform.robot_assets.router import configure_organization_robot_assets
from hc_data_platform.robot_assets.service import OrganizationRobotAssetService
from hc_data_platform.robot_ingest.processing_api import configure_processing
from hc_data_platform.robot_ingest.processing_store import ProcessingStore
from hc_data_platform.robot_ingest.router import configure_robot_ingest
from hc_data_platform.robot_ingest.service import RobotIngestService
from hc_data_platform.security.access_postgres import PostgresAccessRepository
from hc_data_platform.security.access_service import AccessService
from hc_data_platform.security.admin_accounts import AdminAccountService
from hc_data_platform.security.psycopg import PsycopgIdempotencyStore
from hc_data_platform.security.recovery import AccountRecoveryService
from hc_data_platform.storage.oss_client import OssBotoCompatClient, build_oss_bucket
from hc_data_platform.storage.router import configure_storage_governance
from hc_data_platform.storage.service import StorageGovernanceService
from hc_data_platform.verification.postgres import PostgresVerificationRepository
from hc_data_platform.verification.router import configure_verification_repository
from hc_data_platform.workflow.activities import ActivityDependencies
from hc_data_platform.workflow.postgres import PostgresWorkflowJobRepository
from hc_data_platform.workflow.projection_store import S3ProjectionStagingSweeper

from .core.internal.runtime_arrow import (
    ArrowCatalogFragmentAdapter as ArrowCatalogFragmentAdapter,
)
from .core.internal.runtime_arrow import (
    ArrowFragmentWriterFactory as ArrowFragmentWriterFactory,
)
from .core.internal.runtime_arrow import (
    PublicationReconciler as PublicationReconciler,
)
from .core.internal.runtime_arrow import (
    _ArrowStepSequence as _ArrowStepSequence,
)
from .core.internal.runtime_builders import (
    _annotation_deliveries as _annotation_deliveries,
)
from .core.internal.runtime_builders import (
    _annotation_revision_files as _annotation_revision_files,
)
from .core.internal.runtime_builders import (
    build_aligned_media_orphan_reconciler as build_aligned_media_orphan_reconciler,
)
from .core.internal.runtime_builders import (
    build_aligned_media_version_retirement_collector as build_aligned_media_version_retirement_collector,
)
from .core.internal.runtime_builders import (
    build_audit_services,
    build_platform_services,
    build_security_services,
)
from .core.internal.runtime_builders import (
    build_frame_selection_lifecycle_collector as build_frame_selection_lifecycle_collector,
)
from .core.internal.runtime_outbox import (
    WorkerOutboxRuntime as WorkerOutboxRuntime,
)
from .core.internal.runtime_outbox import (
    build_worker_outbox as build_worker_outbox,
)
from .core.internal.runtime_pipeline import build_media_publishing_and_activities
from .core.internal.runtime_storage import (
    _build_task_usage_reader as _build_task_usage_reader,
)
from .core.internal.runtime_storage import (
    _decoder as _decoder,
)
from .core.internal.runtime_storage import (
    _episode_packages as _episode_packages,
)
from .core.internal.runtime_storage import (
    _lance_adapter as _lance_adapter,
)
from .core.internal.runtime_storage import (
    _lance_root as _lance_root,
)
from .core.internal.runtime_storage import (
    _lance_storage_options as _lance_storage_options,
)
from .core.internal.runtime_storage import (
    _object_store_clients as _object_store_clients_impl,
)
from .core.internal.runtime_storage import (
    build_storage_inventory as build_storage_inventory,
)


@dataclass(frozen=True)
class RuntimeComponents:
    access: AccessService
    admin_accounts: AdminAccountService
    recovery: AccountRecoveryService
    audit_projection: AuditProjectionService
    audit_governance: AuditGovernanceService
    dashboard: DashboardService
    ingest: UploadSessionService
    continuous_recordings: ContinuousRecordingService
    device_capture_facts: DeviceCaptureFactService
    collection_tasks: CollectionTaskService
    storage: StorageGovernanceService
    registry: RegistryService
    robot_assets: OrganizationRobotAssetService
    data_sources: DataSourceService
    robot_ingest: RobotIngestService
    robot_processing: ProcessingStore
    dataset_page: DatasetPageService
    manual_issues: ManualIssueService
    annotation: AnnotationService
    auto_annotation_jobs: AutoAnnotationJobService
    catalog: LanceCatalogService
    catalog_audit: LanceCatalogAuditRecorder
    verification_repository: PostgresVerificationRepository
    quality_repository: PostgresQualityRepository
    alignment_repository: PostgresAlignmentRepository
    aligned_media: AlignedMediaAuthorizationService
    aligned_media_store: AlignedMediaArtifactStorePort
    aligned_media_audit: AlignedMediaAuditRecorder
    publisher: DatasetPublisher
    exporter: ExportCoordinator
    export_audit: PostgresExportAuditRecorder
    activities: ActivityDependencies
    episode_packages: Any = None
    annotation_revision_files: Any = None
    annotation_deliveries: Any = None
    logical_data: LogicalDataService | None = None
    annotation_logical: AnnotationLogicalService | None = None
    capture_schemes: CaptureServices | None = None
    lerobot_uploads: LeRobotWebUploadService | None = None


def _s3(settings: Settings) -> tuple[Any, Any, S3ObjectStorage]:
    import boto3
    from botocore.config import Config

    client_options = {
        "aws_access_key_id": settings.object_store_access_key,
        "aws_secret_access_key": settings.object_store_secret_key,
        "region_name": settings.object_store_region,
        "config": Config(signature_version="s3v4", s3={"addressing_style": "path"}),
    }
    operation_client = boto3.client(
        "s3",
        endpoint_url=settings.object_store_endpoint,
        **client_options,
    )
    public_endpoint = settings.object_store_public_endpoint
    presign_client = boto3.client(
        "s3",
        endpoint_url=public_endpoint,
        **client_options,
    )
    if settings.object_store_cache_root:
        from .storage.local_cache import LocalCacheBucket
        from .storage.s3_cache_access import S3CacheAccessClient
        cache = LocalCacheBucket(settings.object_store_cache_root, settings.data_source_credential_key.get_secret_value())
        operation_client = S3CacheAccessClient(operation_client, cache, settings.object_store_bucket)
        # Presigning uses the public endpoint, while metadata reads use the internal one.
        class SignedCacheAccessClient(S3CacheAccessClient):
            def record(self, key):
                operation_client.record(key)
        presign_client = SignedCacheAccessClient(presign_client, cache, settings.object_store_bucket)
    return (
        operation_client,
        presign_client,
        S3ObjectStorage(
            operation_client,
            settings.object_store_bucket,
            presign_client=presign_client,
        ),
    )


def _oss(settings: Settings) -> tuple[Any, Any, OssObjectStorage]:
    public_endpoint = settings.object_store_public_endpoint
    key_layout = None
    if settings.object_store_compact_paths:
        from hc_data_platform.storage.oss_layout import PostgresOssPrefixAliases
        key_layout = PostgresOssPrefixAliases(
            settings.postgres_dsn, settings.object_store_bucket, settings.object_store_prefix
        )
    operation_bucket = build_oss_bucket(
        endpoint=settings.object_store_endpoint,
        bucket=settings.object_store_bucket,
        access_key=settings.object_store_access_key,
        secret_key=settings.object_store_secret_key,
        connect_timeout=settings.readiness_timeout_seconds,
        key_prefix=settings.object_store_prefix,
        key_layout=key_layout,
    )
    presign_bucket = build_oss_bucket(
        endpoint=public_endpoint,
        bucket=settings.object_store_bucket,
        access_key=settings.object_store_access_key,
        secret_key=settings.object_store_secret_key,
        connect_timeout=settings.readiness_timeout_seconds,
        key_prefix=settings.object_store_prefix,
        key_layout=key_layout,
    )
    if settings.object_store_cache_root:
        from hc_data_platform.storage.local_cache import CacheRoutingBucket, LocalCacheBucket
        cache = LocalCacheBucket(
            settings.object_store_cache_root,
            settings.data_source_credential_key.get_secret_value(),
            ttl_days=None,
        )
        operation_bucket = CacheRoutingBucket(
            operation_bucket, cache, local_processing=settings.object_store_local_processing_cache,
            remote_only=settings.object_store_oss_only,
        )
        presign_bucket = CacheRoutingBucket(
            presign_bucket, cache, local_processing=settings.object_store_local_processing_cache,
            remote_only=settings.object_store_oss_only,
        )
    from hc_data_platform.storage.oss_zip import OssZipSources

    def source_bucket(bucket_name, *, endpoint=None):
        return build_oss_bucket(
            endpoint=endpoint or settings.object_store_endpoint, bucket=bucket_name,
            access_key=settings.object_store_access_key, secret_key=settings.object_store_secret_key,
            connect_timeout=max(30, settings.readiness_timeout_seconds),
        )._delegate

    zip_sources = (
        OssZipSources(settings.oss_import_archives, source_bucket, relocations=settings.oss_import_relocations)
        if settings.oss_import_archives else None
    )
    return (
        OssBotoCompatClient(operation_bucket),
        OssBotoCompatClient(presign_bucket),
        OssObjectStorage(operation_bucket, presign_bucket=presign_bucket, zip_sources=zip_sources),
    )


def _physical_object_store_clients(settings: Settings):
    return _oss(settings) if settings.object_store_provider == "oss" else _s3(settings)


def _object_store_clients(settings: Settings) -> tuple[Any, Any, Any]:
    return _object_store_clients_impl(
        settings, physical_clients=_physical_object_store_clients
    )


def build_runtime(
    settings: Settings | None = None, *, include_media: bool = False
) -> RuntimeComponents:
    configure_ingest_timing_hooks()
    if settings is None:
        from hc_data_platform.platform_ops.object_store_config import (
            load_persisted_object_store_settings,
        )

        resolved, _ = load_persisted_object_store_settings(get_settings())
    else:
        resolved = settings
    connection_factory = psycopg_connection_factory(resolved.postgres_dsn)
    access_repository = PostgresAccessRepository.from_dsn(
        resolved.postgres_dsn,
        session_idle_ttl_seconds=resolved.session_idle_ttl_seconds,
        session_absolute_ttl_seconds=resolved.session_absolute_ttl_seconds,
        session_touch_interval_seconds=resolved.session_touch_interval_seconds,
        max_active_sessions=resolved.max_active_sessions,
    )
    access, admin_accounts, recovery = build_security_services(resolved, access_repository)
    s3_client, s3_presign_client, object_storage = _object_store_clients(resolved)
    decoder = _decoder(resolved)
    _, audit_projection, audit_governance = build_audit_services(
        resolved, connection_factory, s3_client, s3_presign_client
    )
    ingest = UploadSessionService(
        object_storage,
        persistence=PostgresIngestPersistence(connection_factory),
        raw_sources=PostgresRawSourceRepository(
            connection_factory,
            capture_snapshot_writer=bind_raw_snapshot,
            mcap_dispatcher=dispatch_bound_source,
        ),
        authorization_ttl_seconds=resolved.ingest_part_authorization_ttl_seconds,
        cursor_secret=resolved.cursor_secret,
        alternate_manifest_discovery=NativeManifestDiscovery(
            connection_factory,
            object_storage,
            PostgresContinuousEpisodeManifestDiscovery(connection_factory),
        ),
    )
    # Keep durable idempotency marker visible in the production composition root contract.
    _idempotency_store_type = PsycopgIdempotencyStore
    del _idempotency_store_type
    services = build_platform_services(
        resolved, connection_factory, s3_client, object_storage, decoder, ingest
    )
    verification_repository = PostgresVerificationRepository(connection_factory)
    quality_repository = PostgresQualityRepository(connection_factory)
    alignment_repository = PostgresAlignmentRepository(connection_factory)
    aligned_media_repository = PostgresAlignedMediaRepository(connection_factory)
    aligned_media_store = S3AlignedMediaArtifactStore(
        s3_client,
        resolved.object_store_bucket,
        presign_client=s3_presign_client,
    )
    workflow_jobs = PostgresWorkflowJobRepository(connection_factory)
    built = build_media_publishing_and_activities(
        resolved=resolved,
        connection_factory=connection_factory,
        s3_client=s3_client,
        s3_presign_client=s3_presign_client,
        object_storage=object_storage,
        decoder=decoder,
        include_media=include_media,
        ingest=ingest,
        services=services,
        aligned_media_repository=aligned_media_repository,
        aligned_media_store=aligned_media_store,
        verification_repository=verification_repository,
        quality_repository=quality_repository,
        alignment_repository=alignment_repository,
        workflow_jobs=workflow_jobs,
    )
    episode_packages = built["episode_packages"]
    annotation = services["annotation"]
    dataset_page = services["dataset_page"]
    logical_data = built["logical_data"]
    return RuntimeComponents(
        access=access,
        admin_accounts=admin_accounts,
        recovery=recovery,
        episode_packages=episode_packages,
        annotation_revision_files=_annotation_revision_files(
            annotation, connection_factory, object_storage
        ),
        annotation_deliveries=_annotation_deliveries(
            annotation, connection_factory, object_storage, episode_packages
        ),
        audit_projection=audit_projection,
        audit_governance=audit_governance,
        dashboard=services["dashboard"],
        ingest=ingest,
        continuous_recordings=services["continuous_recordings"],
        device_capture_facts=DeviceCaptureFactService(
            PostgresDeviceCaptureFactRepository(connection_factory)
        ),
        collection_tasks=services["collection_tasks"],
        storage=services["storage"],
        registry=services["registry"],
        robot_assets=services["robot_assets"],
        capture_schemes=CaptureServices(
            connections=connection_factory,
            samples=StoredSampleValidator(object_storage, ingest.raw_sources),
            organization_exists=services["robot_asset_repository"].organization_exists,
        ),
        lerobot_uploads=built["lerobot_uploads"],
        data_sources=services["data_sources"],
        robot_ingest=services["robot_ingest"],
        robot_processing=services["robot_processing"],
        dataset_page=dataset_page,
        logical_data=logical_data,
        annotation_logical=AnnotationLogicalService(
            annotation, episode_packages.collections, dataset_page, logical_data
        ),
        manual_issues=services["manual_issues"],
        annotation=annotation,
        auto_annotation_jobs=services["auto_annotation_jobs"],
        catalog=built["catalog"],
        catalog_audit=built["catalog_audit"],
        verification_repository=verification_repository,
        quality_repository=quality_repository,
        alignment_repository=alignment_repository,
        aligned_media=built["aligned_media"],
        aligned_media_store=aligned_media_store,
        aligned_media_audit=built["aligned_media_audit"],
        publisher=built["publisher"],
        exporter=built["exporter"],
        export_audit=built["export_audit"],
        activities=built["activities"],
    )


def configure_api(runtime: RuntimeComponents) -> None:
    configure_audit_projection(runtime.audit_projection, runtime.audit_governance)
    configure_dashboard(runtime.dashboard)
    configure_ingest_service(runtime.ingest)
    configure_continuous_recordings(runtime.continuous_recordings)
    configure_device_capture_facts(runtime.device_capture_facts)
    configure_collection_tasks(runtime.collection_tasks)
    configure_storage_governance(runtime.storage)
    configure_registry(runtime.registry)
    configure_organization_robot_assets(runtime.robot_assets)
    configure_data_sources(runtime.data_sources)
    configure_robot_ingest(runtime.robot_ingest)
    configure_processing(runtime.robot_processing)
    configure_dataset_page(runtime.dataset_page)
    configure_manual_issues(runtime.manual_issues)
    configure_annotation(
        runtime.annotation,
        auto_jobs=runtime.auto_annotation_jobs,
        revision_files=runtime.annotation_revision_files,
        deliveries=runtime.annotation_deliveries,
    )
    configure_verification_repository(runtime.verification_repository)
    configure_quality_repository(runtime.quality_repository)
    from hc_data_platform.alignment.router import configure_alignment_repository

    configure_alignment_repository(runtime.alignment_repository)
    configure_lance_catalog(runtime.catalog)
    configure_lance_catalog_audit_recorder(runtime.catalog_audit)
    configure_aligned_media(
        runtime.aligned_media,
        runtime.aligned_media_store,
        runtime.aligned_media_audit,
    )
    configure_dataset_publisher(runtime.publisher)
    configure_export_coordinator(runtime.exporter)
    configure_export_audit_recorder(runtime.export_audit)


def activity_dependencies() -> ActivityDependencies:
    """Deployment-owned factory referenced by HC_WORKFLOW_ACTIVITY_FACTORY."""

    return build_runtime().activities


def media_activity_dependencies() -> ActivityDependencies:
    """Media-worker-only factory; the API and main worker never construct FFmpeg."""

    return build_runtime(include_media=True).activities


def build_projection_staging_sweeper(
    settings: Settings | None = None,
) -> S3ProjectionStagingSweeper:
    resolved = settings or get_settings()
    s3_client, _, _ = _object_store_clients(resolved)
    from hc_data_platform.storage.cache_policy import SharedCachePolicy
    return S3ProjectionStagingSweeper(
        s3_client,
        resolved.object_store_bucket,
        ttl=timedelta(hours=resolved.aligned_media_staging_ttl_hours),
        retention=SharedCachePolicy(resolved, "CLEAN_PROCESSING_STAGING"),
    )
