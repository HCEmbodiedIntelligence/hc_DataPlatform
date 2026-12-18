"""Worker outbox runtime composition helpers."""

from __future__ import annotations

import os
import socket
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from hc_data_platform.annotation.auto_jobs import AutoAnnotationOutboxHandler
from hc_data_platform.annotation.ingest_queries import dataset_schema_targets
from hc_data_platform.annotation.postgres import PostgresAnnotationRepository
from hc_data_platform.annotation.sampling import FrameSelectionSampler
from hc_data_platform.annotation.service import AnnotationService
from hc_data_platform.audit_projection.governance import AuditExportOutboxHandler
from hc_data_platform.collection_tasks.ingest_queries import task_dataset
from hc_data_platform.continuous_recordings.processing import (
    PostgresContinuousEpisodeWorkflowInputResolver,
)
from hc_data_platform.continuous_recordings.registration import PostgresRecordingRegistration
from hc_data_platform.core.config import Settings, get_settings
from hc_data_platform.core.dbapi import psycopg_connection_factory
from hc_data_platform.ingest.projection_metadata import build_alignment_metadata
from hc_data_platform.ingest.raw_sources import PostgresRawSourceRepository
from hc_data_platform.ingest.schema_planning import build_dataset_schema
from hc_data_platform.lance_catalog.adapters import (
    PostgresAdvisoryDatasetLock,
    PostgresCatalogAdapter,
)
from hc_data_platform.lance_catalog.service import LanceCatalogService
from hc_data_platform.platform_ops.maintenance import (
    MaintenanceWriteGate,
    PostgresMaintenanceRepository,
)
from hc_data_platform.robot_ingest.processing_store import ProcessingStore
from hc_data_platform.security.outbox import (
    OutboxDispatcher,
    PostgresOutboxDeliveryRepository,
)
from hc_data_platform.verification.ports import ChunkedObjectStorageReader
from hc_data_platform.workflow.continuous_episode_dispatch import (
    ContinuousEpisodeOutboxHandler,
)
from hc_data_platform.workflow.ingest_dispatch import IngestOutboxHandler
from hc_data_platform.workflow.ingest_plan import PostgresIngestWorkflowInputResolver
from hc_data_platform.workflow.outbox_worker import local_project_scopes
from hc_data_platform.workflow.service import TemporalWorkflowLauncher
from hc_data_platform.workflow.worker import DEFAULT_TASK_QUEUE

from .runtime_builders import (
    _annotation_deliveries,
    _annotation_revision_files,
    build_audit_services,
    build_auto_annotation_jobs,
)
from .runtime_storage import (
    _episode_packages,
    _lance_adapter,
    _object_store_clients,
)


@dataclass(frozen=True)
class WorkerOutboxRuntime:
    dispatcher: OutboxDispatcher
    scopes: tuple[str, ...]
    poll_interval_seconds: float
    batch_size: int
    maintenance_gate: MaintenanceWriteGate
    environment_id: str
    writer_id: str
    scope_provider: Callable[[], tuple[str, ...]] | None = None


def build_worker_outbox(
    settings: Settings | None = None,
    *,
    temporal_client: Any | None = None,
    worker_instance_id: str | None = None,
) -> WorkerOutboxRuntime | None:
    """Compose durable upload-event delivery for explicitly authorized scopes."""

    resolved = settings or get_settings()
    if not resolved.outbox_scopes and not resolved.local_scope_discovery:
        return None
    connection_factory = psycopg_connection_factory(resolved.postgres_dsn)
    s3_client, s3_presign_client, object_storage = _object_store_clients(resolved)
    catalog_repository = PostgresCatalogAdapter(connection_factory)
    catalog = LanceCatalogService(
        _lance_adapter(resolved,s3_client),
        catalog_repository,
        PostgresAdvisoryDatasetLock(connection_factory),
    )
    launcher = TemporalWorkflowLauncher(
        resolved.temporal_target,
        namespace=os.getenv("HC_TEMPORAL_NAMESPACE", "default"),
        task_queue=os.getenv("HC_TEMPORAL_TASK_QUEUE", DEFAULT_TASK_QUEUE),
        client=temporal_client,
    )
    from hc_data_platform.episode_store.postgres import PostgresEpisodeStore
    from hc_data_platform.episode_store.schemas import EpisodeSchemas

    resolver = PostgresIngestWorkflowInputResolver(
        connection_factory,
        ChunkedObjectStorageReader(object_storage),
        catalog,
        task_datasets=task_dataset,
        schema_targets=dataset_schema_targets,
        schema_builder=build_dataset_schema,
        sampler_factory=FrameSelectionSampler,
        metadata_builder=build_alignment_metadata,
        package_schemas=EpisodeSchemas(PostgresEpisodeStore(connection_factory)),
    )
    from hc_data_platform.workflow.ingest_guard import PostgresIngestDispatchGuard

    handler = IngestOutboxHandler(
        launcher,
        resolver,
        PostgresIngestDispatchGuard(
            connection_factory, max_active=resolved.ingest_max_active_per_dataset
        ),
    )

    continuous_episode_resolver = PostgresContinuousEpisodeWorkflowInputResolver(
        connection_factory,
        catalog,
        media_task_queue=os.getenv("HC_MEDIA_TEMPORAL_TASK_QUEUE", "hc-media-pipeline"),
        package_schemas=EpisodeSchemas(PostgresEpisodeStore(connection_factory)),
    )
    continuous_episode_handler = ContinuousEpisodeOutboxHandler(
        launcher,
        continuous_episode_resolver,
    )
    from hc_data_platform.continuous_recordings.quality import RecordingQualityOutboxHandler

    recording_quality_handler = RecordingQualityOutboxHandler(launcher)
    _, _, audit_governance = build_audit_services(
        resolved, connection_factory, s3_client, s3_presign_client
    )
    annotation = AnnotationService(PostgresAnnotationRepository(connection_factory))
    auto_annotation_jobs = build_auto_annotation_jobs(
        resolved, connection_factory, annotation
    )
    from hc_data_platform.annotation.delivery import AnnotationDeliveryOutboxHandler
    from hc_data_platform.annotation.revision_files import AnnotationRevisionFileOutboxHandler
    from hc_data_platform.episode_store.delivery import EpisodeDeliveryOutboxHandler
    from hc_data_platform.episode_store.derivation_service import TagDerivationOutboxHandler
    from hc_data_platform.lerobot_imports.dispatch import LeRobotImportOutboxHandler
    from hc_data_platform.robot_ingest.lerobot_processor import robot_task_queue
    from hc_data_platform.robot_ingest.processing_store import EVENT_TYPE
    from hc_data_platform.robot_ingest.processing_worker import RobotProcessingOutboxHandler
    from hc_data_platform.robot_ingest.recording_bridge import RecordingOutboxHandler

    delivery_packages = _episode_packages(
        connection_factory, object_storage, resolved, catalog, None
    )
    annotation_deliveries = _annotation_deliveries(
        annotation, connection_factory, object_storage, delivery_packages
    )
    dispatcher = OutboxDispatcher(
        PostgresOutboxDeliveryRepository(connection_factory),
        {
            RecordingOutboxHandler.EVENT_TYPE: RecordingOutboxHandler(
                connection_factory,
                object_storage,
                temporal_client,
                robot_task_queue(os.getenv("HC_TEMPORAL_TASK_QUEUE", DEFAULT_TASK_QUEUE)),
                registrations=PostgresRecordingRegistration(),
            ),
            EVENT_TYPE: RobotProcessingOutboxHandler(
                temporal_client,
                ProcessingStore(connection_factory),
                task_queue=robot_task_queue(
                    os.getenv("HC_TEMPORAL_TASK_QUEUE", DEFAULT_TASK_QUEUE)
                ),
            ),
            LeRobotImportOutboxHandler.EVENT_TYPE: LeRobotImportOutboxHandler(
                launcher, PostgresRawSourceRepository(connection_factory)
            ),
            handler.EVENT_TYPE: handler,
            continuous_episode_handler.EVENT_TYPE: continuous_episode_handler,
            recording_quality_handler.EVENT_TYPE: recording_quality_handler,
            AuditExportOutboxHandler.EVENT_TYPE: AuditExportOutboxHandler(audit_governance),
            AutoAnnotationOutboxHandler.EVENT_TYPE: AutoAnnotationOutboxHandler(
                auto_annotation_jobs
            ),
            AnnotationRevisionFileOutboxHandler.EVENT_TYPE: AnnotationRevisionFileOutboxHandler(
                _annotation_revision_files(annotation, connection_factory, object_storage)
            ),
            AnnotationDeliveryOutboxHandler.EVENT_TYPE: AnnotationDeliveryOutboxHandler(
                annotation_deliveries
            ),
            EpisodeDeliveryOutboxHandler.EVENT_TYPE: EpisodeDeliveryOutboxHandler(
                delivery_packages.deliveries
            ),
            TagDerivationOutboxHandler.EVENT_TYPE: TagDerivationOutboxHandler(
                delivery_packages.tag_derivations
            ),
        },
        worker_id=f"hc-outbox-{socket.gethostname()}",
    )
    return WorkerOutboxRuntime(
        dispatcher=dispatcher,
        scopes=resolved.outbox_scopes,
        poll_interval_seconds=resolved.outbox_poll_interval_seconds,
        batch_size=resolved.outbox_batch_size,
        maintenance_gate=PostgresMaintenanceRepository.from_dsn(resolved.postgres_dsn),
        environment_id=resolved.platform_environment_id,
        writer_id=f"outbox:{worker_instance_id or resolved.instance_id or socket.gethostname()}",
        scope_provider=(lambda: local_project_scopes(resolved.postgres_dsn))
        if resolved.local_scope_discovery
        else None,
    )
