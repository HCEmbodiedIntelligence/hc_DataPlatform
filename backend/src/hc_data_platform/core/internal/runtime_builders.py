"""Subsystem composition helpers shared by the API, worker, and outbox runtimes."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter

from hc_data_platform.aligned_media.artifact_store import (
    S3AlignedMediaArtifactStore,
    S3AlignedMediaOrphanReconciler,
)
from hc_data_platform.aligned_media.maintenance import (
    PostgresAlignedMediaVersionRetirementCollector,
)
from hc_data_platform.aligned_media.postgres import PostgresAlignedMediaRepository
from hc_data_platform.aligned_media.service import (
    AlignedMediaLifecycleService,
)
from hc_data_platform.annotation.auto_jobs import (
    AutoAnnotationJobService,
    HttpAutoAnnotationProvider,
    PostgresAutoAnnotationJobRepository,
    PostgresAutoAnnotationSamplingRepository,
)
from hc_data_platform.annotation.automation import (
    AutomaticAnnotationTaskService,
    PostgresAutomaticAnnotationRepository,
)
from hc_data_platform.annotation.delivery_queries import PostgresAnnotationDeliveries
from hc_data_platform.annotation.frame_selection_lifecycle import (
    FrameSelectionLifecycleCollector,
    PostgresFrameSelectionLifecycleRepository,
)
from hc_data_platform.annotation.postgres import PostgresAnnotationRepository
from hc_data_platform.annotation.service import AnnotationService
from hc_data_platform.audit_projection.governance import (
    AuditGovernanceService,
    PostgresAuditGovernanceRepository,
    S3AuditArtifactStore,
)
from hc_data_platform.audit_projection.repository import PostgresAuditProjectionRepository
from hc_data_platform.audit_projection.service import AuditProjectionService
from hc_data_platform.capture_schemes.postgres import PostgresRecordingPlans
from hc_data_platform.collection_tasks.deletion import PostgresTaskDeletion, TaskObjectPurger
from hc_data_platform.collection_tasks.models import CollectionTaskRecord
from hc_data_platform.collection_tasks.postgres import PostgresCollectionTaskRepository
from hc_data_platform.collection_tasks.service import CollectionTaskService
from hc_data_platform.continuous_recordings.asset_repository import (
    PostgresRecordingAssetRepository,
)
from hc_data_platform.continuous_recordings.repository import PostgresContinuousRecordingRepository
from hc_data_platform.continuous_recordings.service import ContinuousRecordingService
from hc_data_platform.core.config import Settings, get_settings
from hc_data_platform.core.dbapi import psycopg_connection_factory
from hc_data_platform.dashboard.postgres import PostgresDashboardRepository
from hc_data_platform.dashboard.service import DashboardService
from hc_data_platform.data_sources.models import DataSourceMutationRecord
from hc_data_platform.data_sources.repository import PostgresDataSourceRepository
from hc_data_platform.data_sources.service import DataSourceService
from hc_data_platform.dataset_registry.capacity import (
    PostgresCapacityReferences,
    StoredDatasetCapacityReader,
)
from hc_data_platform.dataset_registry.display_labels import PostgresDisplayLabels
from hc_data_platform.dataset_registry.models import (
    DatasetPageApproveReviewMutationRecord,
    DatasetPageAsyncJobMutationRecord,
    DatasetPageMutationRecord,
    DatasetPageReturnReviewMutationRecord,
)
from hc_data_platform.dataset_registry.projection_writer import DatasetProjectionWriter
from hc_data_platform.dataset_registry.repository import PostgresDatasetPageRepository
from hc_data_platform.dataset_registry.service import DatasetPageService
from hc_data_platform.dataset_registry.tag_projection import PostgresTagProjector
from hc_data_platform.manual_cleaning.models import (
    ManualIssueDraftMutationRecord,
    ManualIssueMutationRecord,
)
from hc_data_platform.manual_cleaning.repository import PostgresManualIssueRepository
from hc_data_platform.manual_cleaning.service import ManualIssueService
from hc_data_platform.object_storage.artifact_adapters import S3ProjectionArtifactStore
from hc_data_platform.registry.binding_queries import published_model_for_binding
from hc_data_platform.registry.filesystem_storage import FilesystemRobotModelStorage
from hc_data_platform.registry.repository import PostgresRegistryRepository
from hc_data_platform.registry.service import RegistryService
from hc_data_platform.registry.snapshot_queries import (
    PublishedModelAssetReader,
)
from hc_data_platform.robot_assets.binding_queries import (
    model_has_binding_history,
)
from hc_data_platform.robot_assets.repository import PostgresOrganizationRobotAssetRepository
from hc_data_platform.robot_assets.resolution import PostgresRobotResolution
from hc_data_platform.robot_assets.service import OrganizationRobotAssetService
from hc_data_platform.robot_ingest.episode_delivery import EpisodeDeliveryProjection
from hc_data_platform.robot_ingest.processing_store import ProcessingStore
from hc_data_platform.robot_ingest.repository import PostgresRobotIngestRepository
from hc_data_platform.robot_ingest.service import RobotIngestService
from hc_data_platform.security.abuse import PostgresAbuseProtection, policy_from_settings
from hc_data_platform.security.access_service import AccessService
from hc_data_platform.security.admin_accounts import AdminAccountService
from hc_data_platform.security.challenge import challenge_verifier_from_settings
from hc_data_platform.security.passwords import PasswordHasher, PasswordPolicy, ScryptParameters
from hc_data_platform.security.psycopg import PsycopgIdempotencyStore
from hc_data_platform.security.recovery import (
    AccountRecoveryService,
    recovery_delivery_from_settings,
)
from hc_data_platform.storage.inventory import S3StorageInventoryProvider
from hc_data_platform.storage.local_cache import remote_inventory_client
from hc_data_platform.storage.organization_storage import ScopedBotoClient, ScopedObjectStore
from hc_data_platform.storage.postgres import (
    PostgresStorageIdempotencyStore,
    PostgresStorageRepository,
    StorageTransactionConnectionFactory,
)
from hc_data_platform.storage.service import S3PersistentExportStore, StorageGovernanceService
from hc_data_platform.verification.ports import DecoderProbe

from .runtime_storage import (
    _build_task_usage_reader,
    _lance_storage_options,
    _object_store_clients,
)

_DATASET_PAGE_IDEMPOTENCY_RESPONSE: TypeAdapter[
    DatasetPageMutationRecord
    | DatasetPageApproveReviewMutationRecord
    | DatasetPageReturnReviewMutationRecord
    | DatasetPageAsyncJobMutationRecord
] = TypeAdapter(
    DatasetPageMutationRecord
    | DatasetPageApproveReviewMutationRecord
    | DatasetPageReturnReviewMutationRecord
    | DatasetPageAsyncJobMutationRecord
)

_MANUAL_ISSUE_IDEMPOTENCY_RESPONSE: TypeAdapter[
    ManualIssueMutationRecord | ManualIssueDraftMutationRecord
] = TypeAdapter(ManualIssueMutationRecord | ManualIssueDraftMutationRecord)



def _annotation_revision_files(annotation, connection_factory, object_storage):
    from hc_data_platform.annotation.revision_files import (
        AnnotationRevisionFileService,
        PostgresRevisionFiles,
    )

    return AnnotationRevisionFileService(
        annotation,
        PostgresRevisionFiles(connection_factory),
        object_storage,
    )


def _annotation_deliveries(annotation, connection_factory, object_storage, packages):
    from hc_data_platform.annotation.delivery import AnnotationDeliveryService
    from hc_data_platform.annotation.delivery_repository import PostgresAnnotationDeliveries
    from hc_data_platform.episode_store.derivation import write_tag_episode
    from hc_data_platform.episode_store.derivation_repository import PostgresTagDerivations
    from hc_data_platform.episode_store.derivation_service import TagDerivationService

    service = AnnotationDeliveryService(
        _annotation_revision_files(annotation, connection_factory, object_storage),
        packages,
        PostgresAnnotationDeliveries(connection_factory),
    )
    packages.deliveries.annotations = service.selections
    packages.tag_derivations = TagDerivationService(
        packages,
        service.selections,
        PostgresTagDerivations(connection_factory),
        projector=PostgresTagProjector(
            connection_factory,
            collections=packages.collections,
            files=packages.files,
            steps=packages.steps,
            projections=DatasetProjectionWriter(files=packages.files, steps=packages.steps),
        ),
        automatic=AutomaticAnnotationTaskService(
            PostgresAutomaticAnnotationRepository(connection_factory)
        ),
        committer=packages.committer,
        quality_evidence=packages.quality_evidence,
        publish=packages.recover_bundle,
        derive=write_tag_episode,
    )
    return service


def build_audit_services(
    resolved: Settings,
    connection_factory: Any,
    s3_client: Any,
    s3_presign_client: Any,
) -> tuple[PostgresAuditGovernanceRepository, AuditProjectionService, AuditGovernanceService]:
    audit_repository = PostgresAuditGovernanceRepository(connection_factory)
    audit_projection = AuditProjectionService(
        PostgresAuditProjectionRepository(connection_factory),
        cursor_secret=resolved.cursor_secret,
        retention_policy_provider=audit_repository.get_policy,
        legal_hold_provider=audit_repository.list_holds,
    )
    audit_governance = AuditGovernanceService(
        audit_repository,
        audit_projection,
        S3AuditArtifactStore(
            s3_client,
            resolved.object_store_bucket,
            prefix=f"{resolved.artifact_prefix}/audit-exports",
            presign_client=s3_presign_client,
        ),
    )
    return audit_repository, audit_projection, audit_governance


def build_auto_annotation_jobs(
    resolved: Settings,
    connection_factory: Any,
    annotation: AnnotationService,
) -> AutoAnnotationJobService:
    auto_providers: tuple[HttpAutoAnnotationProvider, ...] = ()
    if resolved.auto_annotation_provider_endpoint is not None:
        api_key = resolved.auto_annotation_provider_api_key
        auto_providers = (
            HttpAutoAnnotationProvider(
                name=resolved.auto_annotation_provider_name,
                endpoint=resolved.auto_annotation_provider_endpoint,
                models=resolved.auto_annotation_provider_models,
                api_key=None if api_key is None else api_key.get_secret_value(),
                timeout_seconds=resolved.auto_annotation_provider_timeout_seconds,
            ),
        )
    return AutoAnnotationJobService(
        annotation,
        PostgresAutoAnnotationJobRepository(connection_factory),
        auto_providers,
        max_concurrent_jobs_per_project=resolved.auto_annotation_max_concurrent_jobs,
        max_jobs_per_hour=resolved.auto_annotation_max_jobs_per_hour,
        daily_cost_limit_micros=resolved.auto_annotation_daily_cost_limit_micros,
        sampling_repository=PostgresAutoAnnotationSamplingRepository(connection_factory),
        require_sampling_manifest=True,
    )


def build_security_services(
    resolved: Settings,
    access_repository: Any,
) -> tuple[AccessService, AdminAccountService, AccountRecoveryService]:
    hmac_secret = resolved.auth_abuse_hmac_secret
    if resolved.auth_abuse_enabled and hmac_secret is None:
        raise RuntimeError("auth abuse HMAC secret is not configured")
    password_hasher = PasswordHasher(
        ScryptParameters(
            n=resolved.password_scrypt_n,
            r=resolved.password_scrypt_r,
            p=resolved.password_scrypt_p,
        )
    )
    password_policy = PasswordPolicy(
        min_length=resolved.password_min_length,
        max_length=resolved.password_max_length,
    )
    abuse_protection = (
        PostgresAbuseProtection.from_dsn(
            resolved.postgres_dsn,
            hmac_secret=hmac_secret.get_secret_value(),
            policy=policy_from_settings(resolved),
        )
        if resolved.auth_abuse_enabled and hmac_secret is not None
        else None
    )
    challenge_verifier = challenge_verifier_from_settings(resolved)
    access = AccessService(
        access_repository,
        scope_region_resolver=access_repository.available_scope_regions,
        password_hasher=password_hasher,
        password_policy=password_policy,
        abuse_protection=abuse_protection,
        challenge_verifier=challenge_verifier,
    )
    admin_accounts = AdminAccountService(
        access_repository,
        password_hasher=password_hasher,
        password_policy=password_policy,
    )
    recovery = AccountRecoveryService(
        access_repository,
        delivery=recovery_delivery_from_settings(resolved),
        password_hasher=password_hasher,
        password_policy=password_policy,
        abuse_protection=abuse_protection,
        challenge_verifier=challenge_verifier,
        email_verification_ttl_seconds=resolved.auth_recovery_email_verification_ttl_seconds,
        password_recovery_ttl_seconds=resolved.auth_recovery_token_ttl_seconds,
    )
    return access, admin_accounts, recovery


def build_platform_services(
    resolved: Settings,
    connection_factory: Any,
    s3_client: Any,
    object_storage: Any,
    decoder: DecoderProbe,
    ingest: Any,
) -> dict[str, Any]:
    dashboard = DashboardService(
        PostgresDashboardRepository(connection_factory),
        cursor_secret=resolved.cursor_secret,
    )
    continuous_recording_repository = PostgresContinuousRecordingRepository(connection_factory)
    continuous_recordings = ContinuousRecordingService(
        continuous_recording_repository,
        ingest,
        PostgresRecordingAssetRepository(connection_factory),
        object_storage,
        decoder,
    )
    collection_tasks = CollectionTaskService(
        PostgresCollectionTaskRepository(connection_factory),
        PsycopgIdempotencyStore(
            connection_factory,
            response_decoder=CollectionTaskRecord.model_validate,
        ),
        cursor_secret=resolved.cursor_secret,
        deletion=PostgresTaskDeletion(
            connection_factory,
            TaskObjectPurger(
                s3_client,
                resolved.object_store_bucket,
                alignment_staging_root=resolved.alignment_staging_root,
            ),
        ),
    )
    storage_connection_factory = StorageTransactionConnectionFactory(connection_factory)
    storage = StorageGovernanceService(
        PostgresStorageRepository(storage_connection_factory),
        cursor_secret=resolved.cursor_secret,
        idempotency=PostgresStorageIdempotencyStore(
            connection_factory,
            storage_connection_factory,
        ),
        persistent_export_store=S3PersistentExportStore(
            S3StorageInventoryProvider(
                s3_client,
                resolved.object_store_bucket,
                client_transform=remote_inventory_client,
            ),
            object_storage,
            bucket=resolved.object_store_bucket,
            scheme=resolved.object_store_provider,
            prefix=resolved.object_store_prefix,
            settings_resolver=lambda: (
                type(s3_client).current_settings(s3_client)
                if callable(getattr(type(s3_client), "current_settings", None))
                else resolved
            ),
        ),
        task_usage_reader=_build_task_usage_reader(resolved, connection_factory, s3_client),
    )
    registry = RegistryService(
        PostgresRegistryRepository(connection_factory, binding_usage=model_has_binding_history),
        published_assets=PublishedModelAssetReader(connection_factory),
        preview_root=resolved.robot_model_preview_root,
        storage=FilesystemRobotModelStorage(
            resolved.robot_model_asset_root,
            signing_secret=resolved.cursor_secret,
        ),
        cursor_secret=resolved.cursor_secret,
    )
    robot_asset_repository = PostgresOrganizationRobotAssetRepository(
        connection_factory, published_models=published_model_for_binding
    )
    robot_assets = OrganizationRobotAssetService(
        robot_asset_repository,
        resolution=PostgresRobotResolution(connection_factory, collection_tasks.deletion),
    )
    data_sources = DataSourceService(
        PostgresDataSourceRepository(connection_factory),
        cursor_secret=resolved.cursor_secret,
        credential_key=resolved.data_source_credential_key.get_secret_value(),
        idempotency=PsycopgIdempotencyStore(
            connection_factory,
            response_decoder=DataSourceMutationRecord.model_validate,
        ),
    )
    robot_processing = ProcessingStore(connection_factory)
    robot_ingest = RobotIngestService(
        PostgresRobotIngestRepository.from_dsn(
            resolved.postgres_dsn,
            connection_factory,
        ),
        object_storage,
        credential_hmac_key=resolved.data_source_credential_key.get_secret_value(),
        capture_plans=PostgresRecordingPlans(connection_factory),
        episode_deliveries=EpisodeDeliveryProjection(
            robot_processing, PostgresAnnotationDeliveries(connection_factory)
        ),
    )
    dataset_page = DatasetPageService(
        PostgresDatasetPageRepository(connection_factory),
        display_label_reader=PostgresDisplayLabels(connection_factory),
        capacity_reader=(
            ScopedObjectStore(s3_client.directory, 4)
            if isinstance(s3_client, ScopedBotoClient)
            else StoredDatasetCapacityReader(
                PostgresCapacityReferences(connection_factory),
                S3StorageInventoryProvider(s3_client, resolved.object_store_bucket),
                bucket=resolved.object_store_bucket,
                storage_options=_lance_storage_options(resolved),
            )
        ),
        cursor_secret=resolved.cursor_secret,
        idempotency=PsycopgIdempotencyStore(
            connection_factory,
            response_decoder=_DATASET_PAGE_IDEMPOTENCY_RESPONSE.validate_python,
        ),
    )
    manual_issues = ManualIssueService(
        PostgresManualIssueRepository(connection_factory),
        cursor_secret=resolved.cursor_secret,
        idempotency=PsycopgIdempotencyStore(
            connection_factory,
            response_decoder=_MANUAL_ISSUE_IDEMPOTENCY_RESPONSE.validate_python,
        ),
    )
    annotation = AnnotationService(
        PostgresAnnotationRepository(connection_factory),
        cursor_secret=resolved.cursor_secret,
    )
    return {
        "dashboard": dashboard,
        "continuous_recording_repository": continuous_recording_repository,
        "continuous_recordings": continuous_recordings,
        "collection_tasks": collection_tasks,
        "storage": storage,
        "registry": registry,
        "robot_asset_repository": robot_asset_repository,
        "robot_assets": robot_assets,
        "data_sources": data_sources,
        "robot_processing": robot_processing,
        "robot_ingest": robot_ingest,
        "dataset_page": dataset_page,
        "manual_issues": manual_issues,
        "annotation": annotation,
        "auto_annotation_jobs": build_auto_annotation_jobs(resolved, connection_factory, annotation),
        "automatic_annotation": AutomaticAnnotationTaskService(
            PostgresAutomaticAnnotationRepository(connection_factory)
        ),
    }


def build_aligned_media_orphan_reconciler(
    settings: Settings | None = None,
) -> S3AlignedMediaOrphanReconciler:
    resolved = settings or get_settings()
    connection_factory = psycopg_connection_factory(resolved.postgres_dsn)
    repository = PostgresAlignedMediaRepository(connection_factory)
    client, _, _ = _object_store_clients(resolved)
    from hc_data_platform.storage.cache_policy import SharedCachePolicy
    return S3AlignedMediaOrphanReconciler(
        client,
        resolved.object_store_bucket,
        lambda scope, artifact_key, token, now: repository.publication_is_referenced(
            scope, artifact_key, token, now=now
        ),
        orphan_ttl=timedelta(minutes=resolved.aligned_media_publication_orphan_ttl_minutes),
        retention=SharedCachePolicy(resolved, "CLEAN_MEDIA_STAGING"),
    )


def build_aligned_media_version_retirement_collector(
    settings: Settings | None = None,
) -> PostgresAlignedMediaVersionRetirementCollector:
    """Compose the production Dataset-version deletion → exact MP4 cleanup hook."""

    resolved = settings or get_settings()
    connection_factory = psycopg_connection_factory(resolved.postgres_dsn)
    repository = PostgresAlignedMediaRepository(connection_factory)
    client, presign_client, _ = _object_store_clients(resolved)
    lifecycle = AlignedMediaLifecycleService(
        repository=repository,
        store=S3AlignedMediaArtifactStore(
            client,
            resolved.object_store_bucket,
            presign_client=presign_client,
        ),
    )
    return PostgresAlignedMediaVersionRetirementCollector(
        connection_factory,
        lifecycle,
    )


def build_frame_selection_lifecycle_collector(
    settings: Settings | None = None,
) -> FrameSelectionLifecycleCollector:
    """Compose fenced exact-key cleanup for task-bound sampling manifests."""

    resolved = settings or get_settings()
    connection_factory = psycopg_connection_factory(resolved.postgres_dsn)
    s3_client, _, _ = _object_store_clients(resolved)
    return FrameSelectionLifecycleCollector(
        PostgresFrameSelectionLifecycleRepository(connection_factory),
        S3ProjectionArtifactStore(
            s3_client,
            resolved.object_store_bucket,
            Path(resolved.alignment_staging_root) / "projections",
        ),
    )
