"""Object storage, Lance, MCAP decoder, and storage inventory composition helpers."""

from __future__ import annotations

import importlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from hc_data_platform.core.config import Settings, get_settings
from hc_data_platform.core.dbapi import psycopg_connection_factory
from hc_data_platform.dataset_registry.capacity import (
    PostgresCapacityReferences,
    StoredDatasetCapacityReader,
)
from hc_data_platform.storage.inventory import (
    PostgresStorageInventoryCatalog,
    S3StorageInventoryProvider,
    StorageInventorySnapshotProducer,
)
from hc_data_platform.storage.inventory_worker import (
    StorageInventoryRuntime,
    local_inventory_scopes,
)
from hc_data_platform.storage.local_cache import remote_inventory_client
from hc_data_platform.storage.location_usage import saved_oss_location
from hc_data_platform.storage.postgres import PostgresStorageRepository
from hc_data_platform.storage.retired_episode_cleanup import RetiredEpisodeCleanup
from hc_data_platform.storage.service import StorageGovernanceService
from hc_data_platform.storage.task_usage import TaskStorageUsageReader
from hc_data_platform.storage.usage_objects import oss_usage_objects
from hc_data_platform.verification.ports import (
    CompositeDecoderProbe,
    DecoderProbe,
    McapRos2DecoderProbe,
    RegisteredDecoderProbe,
)


def _object_store_clients(
    settings: Settings,
    *,
    physical_clients: Callable[[Settings], tuple[Any, Any, Any]] | None = None,
) -> tuple[Any, Any, Any]:
    if physical_clients is None:
        from hc_data_platform.runtime import (
            _physical_object_store_clients as physical_clients,
        )

    if not settings.object_store_owner_organization_id:
        return physical_clients(settings)
    from hc_data_platform.platform_ops.object_store_config import (
        PostgresObjectStoreConfigurationRepository,
    )
    from hc_data_platform.storage.organization_storage import (
        OrganizationStorage,
        ScopedBotoClient,
        ScopedObjectStore,
    )

    factory=psycopg_connection_factory(settings.postgres_dsn)
    repository=PostgresObjectStoreConfigurationRepository.from_dsn(settings.postgres_dsn,
        encryption_key=settings.data_source_credential_key.get_secret_value())

    def resolve_project(project):
        with factory() as db, db.cursor() as cursor:
            cursor.execute("SELECT set_config('app.platform_admin','true',true)")
            cursor.execute("SELECT organization_id FROM registry.organization_projects WHERE project_id=%s ORDER BY organization_id LIMIT 2",(project,))
            rows=cursor.fetchall()
            if len(rows)!=1: return None
            row=rows[0]
            return str(row["organization_id"] if isinstance(row,dict) else row[0])

    def build(config):
        client,presign,storage=physical_clients(config)
        capacity=StoredDatasetCapacityReader(PostgresCapacityReferences(factory),
            S3StorageInventoryProvider(client,config.object_store_bucket),bucket=config.object_store_bucket,storage_options=_lance_storage_options(config))
        return client,presign,storage,None,capacity

    directory=OrganizationStorage(settings,repository,resolve_project,build)
    return ScopedBotoClient(directory,0),ScopedBotoClient(directory,1),ScopedObjectStore(directory,2)


def _lance_storage_options(settings: Settings) -> dict[str, str]:
    if settings.object_store_provider == "oss":
        return {
            "oss_endpoint": settings.object_store_endpoint,
            "oss_access_key_id": settings.object_store_access_key,
            "oss_secret_access_key": settings.object_store_secret_key,
            "oss_region": settings.object_store_region,
        }
    return {
        "aws_endpoint": settings.object_store_endpoint,
        "aws_access_key_id": settings.object_store_access_key,
        "aws_secret_access_key": settings.object_store_secret_key,
        "aws_region": settings.object_store_region,
        "allow_http": str(settings.object_store_endpoint.startswith("http://")).lower(),
    }


def _decoder(settings: Settings) -> DecoderProbe:
    if settings.mcap_decoder_factory:
        module_name, separator, attribute = settings.mcap_decoder_factory.partition(":")
        if not separator:
            raise RuntimeError("HC_MCAP_DECODER_FACTORY must use package.module:factory")
        factory = getattr(importlib.import_module(module_name), attribute)
        return cast(DecoderProbe, factory())

    def decode_json(_schema: bytes, message: bytes) -> object:
        return json.loads(message)

    return CompositeDecoderProbe(
        (
            RegisteredDecoderProbe({("json", "jsonschema"): decode_json}),
            McapRos2DecoderProbe(),
        )
    )


def _episode_packages(
    connection_factory,
    object_storage,
    settings,
    legacy_catalog,
    media_repository,
    *,
    preview_signer=None,
):
    from hc_data_platform.episode_store.service import EpisodePackageService

    return EpisodePackageService(
        connection_factory,
        object_storage,
        Path(settings.alignment_staging_root) / "episode-packages",
        cache_bytes=0 if settings.object_store_oss_only else settings.episode_package_cache_bytes,
        max_object_bytes=settings.episode_package_max_object_bytes,
        legacy_catalog=legacy_catalog,
        media_repository=media_repository,
        preview_signer=preview_signer,
    )


def _build_task_usage_reader(
    resolved: Settings,
    connection_factory: Any,
    s3_client: Any,
) -> TaskStorageUsageReader:
    report_namespace = (
        resolved.postgres_dsn,
        resolved.object_store_endpoint,
        resolved.object_store_bucket,
        resolved.object_store_prefix,
        resolved.object_store_provider,
        resolved.object_store_cache_root,
    )
    prefix = resolved.object_store_prefix.strip("/")
    return TaskStorageUsageReader(
        connection_factory,
        PostgresStorageInventoryCatalog(
            connection_factory,
            object_store_bucket=resolved.object_store_bucket,
            object_store_scheme=resolved.object_store_provider,
            artifact_prefix=resolved.artifact_prefix,
        ),
        S3StorageInventoryProvider(s3_client, resolved.object_store_bucket),
        disk_path=resolved.storage_disk_usage_path,
        report_root=resolved.storage_usage_report_root,
        report_namespace=report_namespace,
        inventory_snapshot=(
            lambda: oss_usage_objects(
                s3_client, overflow_uri=resolved.storage_usage_overflow_uri
            )
        )
        if resolved.environment == "local" and resolved.object_store_provider == "oss"
        else None,
        object_store_provider=resolved.object_store_provider,
        object_scope=f"oss://{resolved.object_store_bucket}/{prefix}/",
        local_usage_roots=resolved.storage_local_usage_roots,
        extra_location_provider=(
            lambda: saved_oss_location(resolved, _object_store_clients)
        )
        if resolved.environment == "local"
        and resolved.object_store_provider == "s3"
        and resolved.storage_oss_usage_prefix
        else None,
        bucket_usage_provider=(
            lambda: S3StorageInventoryProvider(
                remote_inventory_client(s3_client),
                s3_client.current_settings().object_store_bucket
                if hasattr(s3_client, "current_settings")
                else resolved.object_store_bucket,
            ).list_prefix("")
        )
        if resolved.environment == "local"
        else None,
        client=s3_client,
        remote_inventory_client_fn=remote_inventory_client,
        full_bucket_scan=resolved.environment == "local",
    )


def build_storage_inventory(
    settings: Settings | None = None,
    *,
    scopes: tuple[str, ...] | None = None,
) -> StorageInventoryRuntime:
    """Compose the project catalog, S3 evidence reader, and sealed snapshot service."""

    resolved = settings or get_settings()
    configured_scopes = resolved.storage_inventory_scopes if scopes is None else scopes
    if not configured_scopes and not resolved.local_scope_discovery:
        raise ValueError("at least one exact storage inventory scope is required")
    connection_factory = psycopg_connection_factory(resolved.postgres_dsn)
    s3_client, _, object_storage = _object_store_clients(resolved)
    from hc_data_platform.storage.cache_lifecycle import CacheLifecycle
    from hc_data_platform.dataset_registry.version_compaction import DatasetVersionCompactor
    from hc_data_platform.storage.inventory_retention import InventoryRetention

    def _active_settings() -> Settings:
        cls_settings = getattr(type(s3_client), "current_settings", None)
        if callable(cls_settings):
            return cls_settings(s3_client)
        return resolved

    usage_report_refresh = None
    if resolved.storage_usage_report_root:
        usage_reader = _build_task_usage_reader(resolved, connection_factory, s3_client)

        def _refresh_usage_report(raw_scope: str) -> None:
            if usage_reader.reports is None:
                return
            project_id = raw_scope.split("/")[1]
            report_path = usage_reader.reports.path(project_id)
            usage_reader.reports.refresh(project_id, report_path).result()

        usage_report_refresh = _refresh_usage_report

    service = StorageGovernanceService(
        PostgresStorageRepository(connection_factory),
        cursor_secret=resolved.cursor_secret,
    )
    storage_repository = PostgresStorageRepository(connection_factory)
    version_compactor = DatasetVersionCompactor(connection_factory)

    def _compact_dataset_versions(raw_scope: str) -> None:
        import json
        from uuid import uuid4

        org_id, project_id, region_code = raw_scope.split("/")
        report = version_compactor.compact(
            dry_run=False,
            organization_id=org_id,
            project_id=project_id,
            region_code=region_code,
        )
        if report.total_deleted_rows > 0:
            details = {
                "deleted_rows": report.total_deleted_rows,
                "candidate_versions": report.candidate_versions,
                "protected_versions": report.protected_versions,
                "keep_latest_versions": report.keep_latest_versions,
                "reclaimed_bytes": report.estimated_reclaimable_bytes,
            }
            with connection_factory() as conn, conn.cursor() as cur:
                cur.execute(
                    "SELECT set_config('app.organization_id', %s, true), "
                    "set_config('app.project_id', %s, true)",
                    (org_id, project_id),
                )
                cur.execute(
                    """INSERT INTO storage.lifecycle_audit_events
                        (organization_id, project_id, audit_id, policy_id, actor_id, action, request_id, details, occurred_at)
                        VALUES (%s, %s, %s, 'system:dataset-version-compaction', 'storage-inventory-worker',
                                'storage.dataset_version.compacted', %s, %s::jsonb, now())""",
                    (org_id, project_id, str(uuid4()), f"compact-{uuid4().hex[:12]}", json.dumps(details)),
                )
                conn.commit()

    return StorageInventoryRuntime(
        inventory_retention=InventoryRetention(connection_factory),
        dataset_version_compaction=_compact_dataset_versions,
        cache_retention=CacheLifecycle(
            connection_factory, object_storage, storage_repository
        ),
        retired_episode_cleanup=RetiredEpisodeCleanup(
            connection_factory, object_storage, storage_repository
        ),
        usage_report_refresh=usage_report_refresh,
        producer=StorageInventorySnapshotProducer(
            PostgresStorageInventoryCatalog(
                connection_factory,
                object_store_bucket=resolved.object_store_bucket,
                object_store_scheme=resolved.object_store_provider,
                artifact_prefix=resolved.artifact_prefix,
                settings_resolver=_active_settings,
            ),
            S3StorageInventoryProvider(
                s3_client,
                resolved.object_store_bucket,
                bucket_resolver=lambda: _active_settings().object_store_bucket,
            ),
            service,
            provider_name=resolved.object_store_provider,
            provider_name_resolver=lambda: _active_settings().object_store_provider,
            observation_interval_seconds=max(
                int(resolved.storage_inventory_interval_seconds), 1
            ),
        ),
        scopes=configured_scopes,
        interval_seconds=resolved.storage_inventory_interval_seconds,
        scope_provider=(lambda: local_inventory_scopes(resolved.postgres_dsn))
        if resolved.local_scope_discovery
        else None,
    )
