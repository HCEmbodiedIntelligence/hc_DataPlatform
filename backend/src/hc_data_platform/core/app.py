from __future__ import annotations

import logging
from collections.abc import Mapping
from types import ModuleType
from typing import Any

from fastapi import FastAPI

import hc_data_platform
from hc_data_platform.platform_control.release_identity import release_identity_from_settings
from hc_data_platform.platform_ops.audit import (
    InMemoryPlatformAuditRepository,
    PlatformAuditRepository,
    PlatformAuditService,
    PostgresPlatformAuditRepository,
)
from hc_data_platform.platform_ops.backup_catalog import (
    BackupCatalogRepository,
    InMemoryBackupCatalogRepository,
    PostgresBackupCatalogRepository,
)
from hc_data_platform.platform_ops.instances import (
    InMemoryPlatformInstanceRepository,
    InstanceReadinessSummary,
    PlatformInstanceHeartbeater,
    PlatformInstanceService,
    PostgresPlatformInstanceRepository,
    platform_instance_identity,
)
from hc_data_platform.platform_ops.logs import (
    LokiPlatformLogRepository,
    PlatformLogRepository,
    PlatformLogService,
    UnavailablePlatformLogRepository,
)
from hc_data_platform.platform_ops.maintenance import (
    InMemoryMaintenanceWriteGate,
    MaintenanceWriteGate,
    PostgresMaintenanceRepository,
)
from hc_data_platform.platform_ops.object_store_config import (
    InMemoryObjectStoreConfigurationRepository,
    ObjectStoreConfigurationRepository,
    ObjectStoreConfigurationService,
    PostgresObjectStoreConfigurationRepository,
    load_persisted_object_store_settings,
)
from hc_data_platform.platform_ops.overview import PlatformOperationsOverviewService
from hc_data_platform.platform_ops.projects import (
    InMemoryPlatformProjectRepository,
    PlatformProjectRepository,
    PlatformProjectService,
    PostgresPlatformProjectRepository,
)
from hc_data_platform.platform_ops.releases import (
    InMemoryReleaseRepository,
    PostgresReleaseRepository,
    ReleaseRepository,
    ReleaseService,
    release_feed_verifier_from_encoded_keys,
)
from hc_data_platform.platform_ops.runtime_config import (
    InMemoryRuntimeConfigRepository,
    PollingRuntimeConfigSubscriber,
    PostgresRuntimeConfigRepository,
    PostgresRuntimeConfigSubscriber,
    RuntimeConfigRepository,
    RuntimeConfigService,
    RuntimeConfigState,
    RuntimeConfigSynchronizer,
    runtime_config_boot_values,
)
from hc_data_platform.security.abuse import InMemoryAbuseProtection, policy_from_settings
from hc_data_platform.security.access_repository import InMemoryAccessRepository
from hc_data_platform.security.access_service import AccessService
from hc_data_platform.security.admin_accounts import AdminAccountService
from hc_data_platform.security.auth import JwtVerifier
from hc_data_platform.security.challenge import challenge_verifier_from_settings
from hc_data_platform.security.passwords import PasswordHasher, PasswordPolicy, ScryptParameters
from hc_data_platform.security.recovery import (
    AccountRecoveryService,
    recovery_delivery_from_settings,
)
from hc_data_platform.teleoperation.store import PresenceStore

from .config import Settings, get_settings, require_durable_runtime
from .dbapi import psycopg_connection_factory
from .discovery import discover_module_routers
from .health import (
    ReadinessProbe,
    check_readiness,
    default_readiness_probes,
    validate_readiness_probes,
)
from .internal.app_auth import (
    _authenticate_request as _authenticate_request,
)
from .internal.app_auth import (
    _jwt_verifier_from_settings as _jwt_verifier_from_settings,
)
from .internal.app_auth import (
    _request_context as _request_context,
)
from .internal.app_auth import (
    _request_context_from_state as _request_context_from_state,
)
from .internal.app_http import register_http_handlers
from .internal.app_openapi import (
    _normalize_operation_contracts as _normalize_operation_contracts,
)
from .internal.app_openapi import (
    _normalize_runtime_openapi as _normalize_runtime_openapi,
)
from .internal.app_problems import (
    PublicReadinessReport as PublicReadinessReport,
)
from .internal.app_problems import (
    _problem_response as _problem_response,
)
from .internal.app_problems import (
    _request_id as _request_id,
)
from .structured_logging import (
    StructuredLogIdentity,
    configure_structured_logging,
    log_event,
)

logger = logging.getLogger(__name__)


def create_app(
    *,
    settings: Settings | None = None,
    readiness_probes: Mapping[str, ReadinessProbe] | None = None,
    module_package: ModuleType = hc_data_platform,
    jwt_verifier: JwtVerifier | None = None,
    access_service: AccessService | None = None,
    admin_account_service: AdminAccountService | None = None,
    account_recovery_service: AccountRecoveryService | None = None,
    maintenance_write_gate: MaintenanceWriteGate | None = None,
    backup_catalog_repository: BackupCatalogRepository | None = None,
    runtime_config_repository: RuntimeConfigRepository | None = None,
    object_store_config_repository: ObjectStoreConfigurationRepository | None = None,
    platform_project_repository: PlatformProjectRepository | None = None,
    platform_audit_repository: PlatformAuditRepository | None = None,
    platform_log_repository: PlatformLogRepository | None = None,
    release_repository: ReleaseRepository | None = None,
) -> FastAPI:
    """Create an independently testable API application with injectable dependency probes."""

    resolved_settings = settings if settings is not None else get_settings()
    active_object_store_config_revision = 0
    if module_package is hc_data_platform:
        resolved_settings, active_object_store_config_revision = (
            load_persisted_object_store_settings(resolved_settings)
        )
        require_durable_runtime(resolved_settings)
    probes = (
        dict(readiness_probes)
        if readiness_probes is not None
        else default_readiness_probes(resolved_settings)
    )
    validate_readiness_probes(probes)
    docs_enabled = resolved_settings.api_docs_enabled
    app = FastAPI(
        title="HC Data Platform Backend",
        version=hc_data_platform.__version__,
        openapi_url="/openapi.json" if docs_enabled else None,
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
    )
    app.state.teleoperation = PresenceStore(
        psycopg_connection_factory(resolved_settings.postgres_dsn)
        if resolved_settings.runtime_backend == "production"
        else None
    )
    app.state.settings = resolved_settings
    release_identity = release_identity_from_settings(resolved_settings)
    if release_identity.component != "api":
        raise ValueError("the HTTP API process requires HC_COMPONENT_ROLE=api")
    app.state.release_identity = release_identity
    instance_identity = platform_instance_identity(resolved_settings, release_identity)
    app.state.instance_identity = instance_identity
    configure_structured_logging(
        StructuredLogIdentity(
            service="hc-data-platform-api",
            instance_id=str(instance_identity.instance_id),
            node_name=instance_identity.node_name,
            role="api",
            release_id=release_identity.release_id,
        )
    )
    persistent_instance_directory = (
        resolved_settings.runtime_backend == "production"
        and resolved_settings.environment in {"staging", "production"}
    )
    persistent_runtime_config = (
        resolved_settings.runtime_backend == "production"
        and resolved_settings.environment in {"staging", "production"}
    )
    boot_runtime_config = runtime_config_boot_values(
        media_maintenance_interval_seconds=resolved_settings.media_maintenance_interval_seconds,
        storage_inventory_interval_seconds=(resolved_settings.storage_inventory_interval_seconds),
    )
    runtime_config_state = RuntimeConfigState(
        resolved_settings.platform_environment_id,
        baseline_values=boot_runtime_config,
    )
    resolved_runtime_config_repository = runtime_config_repository or (
        PostgresRuntimeConfigRepository.from_dsn(
            resolved_settings.postgres_dsn,
            baseline_values=boot_runtime_config,
        )
        if persistent_runtime_config
        else InMemoryRuntimeConfigRepository(baseline_values=boot_runtime_config)
    )
    runtime_config_service = RuntimeConfigService(
        resolved_runtime_config_repository,
        runtime_config_state,
        resolved_settings.platform_environment_id,
    )
    runtime_config_subscriber = (
        PostgresRuntimeConfigSubscriber(
            resolved_settings.postgres_dsn,
            resolved_settings.platform_environment_id,
        )
        if persistent_runtime_config
        else PollingRuntimeConfigSubscriber()
    )
    runtime_config_synchronizer = RuntimeConfigSynchronizer(
        runtime_config_service,
        runtime_config_subscriber,
    )
    app.state.runtime_config_service = runtime_config_service
    app.state.runtime_config_state = runtime_config_state
    app.state.runtime_config_synchronizer = runtime_config_synchronizer
    resolved_object_store_config_repository = object_store_config_repository or (
        PostgresObjectStoreConfigurationRepository.from_dsn(
            resolved_settings.postgres_dsn,
            encryption_key=(resolved_settings.data_source_credential_key.get_secret_value()),
        )
        if resolved_settings.runtime_backend == "production"
        else InMemoryObjectStoreConfigurationRepository()
    )
    app.state.object_store_config_service = ObjectStoreConfigurationService(
        resolved_object_store_config_repository,
        resolved_settings,
        active_revision=active_object_store_config_revision,
    )
    resolved_platform_project_repository = platform_project_repository or (
        PostgresPlatformProjectRepository.from_dsn(resolved_settings.postgres_dsn)
        if resolved_settings.runtime_backend == "production"
        else InMemoryPlatformProjectRepository()
    )
    app.state.platform_project_service = PlatformProjectService(
        resolved_platform_project_repository
    )
    instance_repository = (
        PostgresPlatformInstanceRepository.from_dsn(
            resolved_settings.postgres_dsn,
            supports_runtime_config_revision=persistent_runtime_config,
        )
        if persistent_instance_directory
        else InMemoryPlatformInstanceRepository()
    )
    platform_instance_service = PlatformInstanceService(
        instance_repository,
        instance_identity,
        applied_config_revision_provider=lambda: runtime_config_state.revision,
    )
    platform_instance_heartbeater = PlatformInstanceHeartbeater(platform_instance_service)
    app.state.platform_instance_service = platform_instance_service
    app.state.platform_instance_heartbeater = platform_instance_heartbeater
    resolved_maintenance_write_gate = maintenance_write_gate or (
        PostgresMaintenanceRepository.from_dsn(resolved_settings.postgres_dsn)
        if persistent_instance_directory
        else InMemoryMaintenanceWriteGate()
    )
    maintenance_fencing_enabled = (
        maintenance_write_gate is not None
        or resolved_settings.runtime_backend == "memory"
        or persistent_instance_directory
    )
    if isinstance(
        resolved_maintenance_write_gate,
        (PostgresMaintenanceRepository, InMemoryMaintenanceWriteGate),
    ):
        resolved_maintenance_write_gate.ensure_environment(
            resolved_settings.platform_environment_id
        )
    app.state.maintenance_write_gate = resolved_maintenance_write_gate
    resolved_backup_catalog_repository = backup_catalog_repository or (
        PostgresBackupCatalogRepository.from_dsn(resolved_settings.postgres_dsn)
        if persistent_instance_directory
        else InMemoryBackupCatalogRepository()
    )
    app.state.backup_catalog_repository = resolved_backup_catalog_repository
    resolved_platform_audit_repository = platform_audit_repository or (
        PostgresPlatformAuditRepository.from_dsn(resolved_settings.postgres_dsn)
        if persistent_instance_directory
        else InMemoryPlatformAuditRepository()
    )
    app.state.platform_audit_service = PlatformAuditService(
        resolved_platform_audit_repository,
        cursor_secret=resolved_settings.cursor_secret,
    )
    resolved_platform_log_repository = platform_log_repository or (
        LokiPlatformLogRepository(
            resolved_settings.observability_log_query_url,
            bearer_token=resolved_settings.observability_log_query_bearer_token,
        )
        if resolved_settings.observability_log_query_url is not None
        else UnavailablePlatformLogRepository()
    )
    app.state.platform_log_service = PlatformLogService(resolved_platform_log_repository)
    app.state.platform_operations_overview_service = PlatformOperationsOverviewService(
        instance_service=platform_instance_service,
        backup_repository=resolved_backup_catalog_repository,
        release_identity=release_identity,
        environment_id=resolved_settings.platform_environment_id,
        reference_secret=resolved_settings.cursor_secret,
        central_log_search_configured=not isinstance(
            resolved_platform_log_repository, UnavailablePlatformLogRepository
        ),
    )
    resolved_release_repository = release_repository or (
        PostgresReleaseRepository.from_dsn(resolved_settings.postgres_dsn)
        if persistent_instance_directory
        else InMemoryReleaseRepository()
    )
    app.state.release_service = ReleaseService(
        resolved_release_repository,
        environment_id=resolved_settings.platform_environment_id,
        current_version=resolved_settings.platform_version,
        instance_service=platform_instance_service,
        overview_service=app.state.platform_operations_overview_service,
        reference_secret=resolved_settings.cursor_secret,
        verifier=release_feed_verifier_from_encoded_keys(
            resolved_settings.release_feed_trusted_public_keys
        ),
    )

    async def instance_readiness() -> InstanceReadinessSummary:
        report = await check_readiness(
            probes,
            timeout_seconds=resolved_settings.readiness_timeout_seconds,
        )
        failed_checks = tuple(
            sorted(
                name
                for name, dependency in report.dependencies.items()
                if dependency.status != "ready"
            )
        )
        return InstanceReadinessSummary(
            status=report.status,
            failed_checks=failed_checks,
        )

    async def start_platform_instance_heartbeat() -> None:
        await runtime_config_synchronizer.start()
        await platform_instance_heartbeater.start(
            instance_readiness,
            initial_readiness=InstanceReadinessSummary(status="starting"),
        )

    async def stop_platform_instance_heartbeat() -> None:
        await platform_instance_heartbeater.stop()
        await runtime_config_synchronizer.stop()

    async def close_shared_http_clients() -> None:
        from hc_data_platform.model_training.router import close_training_http_client

        await close_training_http_client(app)

    app.router.add_event_handler("startup", start_platform_instance_heartbeat)
    app.router.add_event_handler("shutdown", stop_platform_instance_heartbeat)
    app.router.add_event_handler("shutdown", close_shared_http_clients)
    log_event(
        logging.getLogger("uvicorn.error"),
        logging.INFO,
        "PROCESS.RELEASE_IDENTITY_INITIALIZED",
    )
    app.state.readiness_probes = probes
    verifier = jwt_verifier or _jwt_verifier_from_settings(resolved_settings)
    app.state.jwt_verifier = verifier
    resolved_access_service = access_service
    resolved_admin_account_service = admin_account_service
    resolved_recovery_service = account_recovery_service
    if resolved_settings.runtime_backend == "production" and module_package is hc_data_platform:
        from hc_data_platform.runtime import build_runtime, configure_api

        runtime = build_runtime(resolved_settings)
        configure_api(runtime)
        app.state.runtime = runtime
        app.state.episode_packages = runtime.episode_packages
        app.state.capture_schemes = runtime.capture_schemes
        app.state.lerobot_uploads = runtime.lerobot_uploads
        app.state.logical_data = runtime.logical_data
        app.state.annotation_logical = runtime.annotation_logical
        if runtime.episode_packages is not None:

            async def recover_model_annotation_jobs() -> None:
                try:
                    from hc_data_platform.annotation.model_router import (
                        recover_unfinished_model_annotation_jobs,
                    )

                    recover_unfinished_model_annotation_jobs(
                        runtime.episode_packages,
                        runtime.annotation,
                        resolved_settings.data_source_credential_key.get_secret_value(),
                    )
                except Exception:
                    logging.getLogger("uvicorn.error").exception(
                        "Failed to recover unfinished model annotation jobs on startup"
                    )

            app.router.add_event_handler("startup", recover_model_annotation_jobs)
            app.router.add_event_handler("shutdown", runtime.episode_packages.close)
            if resolved_settings.episode_export_processes:
                from hc_data_platform.episode_store.part_processes import EpisodePartProcesses

                processes = EpisodePartProcesses(resolved_settings)
                runtime.episode_packages.deliveries.part_processes = processes
                app.router.add_event_handler("shutdown", processes.close)
        resolved_access_service = resolved_access_service or runtime.access
        resolved_admin_account_service = resolved_admin_account_service or runtime.admin_accounts
        resolved_recovery_service = resolved_recovery_service or runtime.recovery
    composed_password_hasher = PasswordHasher(
        ScryptParameters(
            n=resolved_settings.password_scrypt_n,
            r=resolved_settings.password_scrypt_r,
            p=resolved_settings.password_scrypt_p,
        )
    )
    composed_password_policy = PasswordPolicy(
        min_length=resolved_settings.password_min_length,
        max_length=resolved_settings.password_max_length,
    )
    composed_abuse_protection = None
    if resolved_settings.auth_abuse_enabled:
        hmac_secret = resolved_settings.auth_abuse_hmac_secret
        if hmac_secret is None:  # Settings validates this invariant before composition.
            raise RuntimeError("auth abuse HMAC secret is not configured")
        composed_abuse_protection = InMemoryAbuseProtection(
            hmac_secret=hmac_secret.get_secret_value(),
            policy=policy_from_settings(resolved_settings),
        )
    composed_challenge_verifier = challenge_verifier_from_settings(resolved_settings)
    if resolved_access_service is None:
        resolved_access_service = AccessService(
            InMemoryAccessRepository(
                session_idle_ttl_seconds=resolved_settings.session_idle_ttl_seconds,
                session_absolute_ttl_seconds=resolved_settings.session_absolute_ttl_seconds,
                session_touch_interval_seconds=resolved_settings.session_touch_interval_seconds,
                max_active_sessions=resolved_settings.max_active_sessions,
            ),
            password_hasher=composed_password_hasher,
            password_policy=composed_password_policy,
            abuse_protection=composed_abuse_protection,
            challenge_verifier=composed_challenge_verifier,
        )
    if resolved_recovery_service is None:
        resolved_recovery_service = AccountRecoveryService(
            resolved_access_service.repository,
            delivery=recovery_delivery_from_settings(resolved_settings),
            password_hasher=composed_password_hasher,
            password_policy=composed_password_policy,
            abuse_protection=composed_abuse_protection,
            challenge_verifier=composed_challenge_verifier,
            email_verification_ttl_seconds=(
                resolved_settings.auth_recovery_email_verification_ttl_seconds
            ),
            password_recovery_ttl_seconds=resolved_settings.auth_recovery_token_ttl_seconds,
        )
    if resolved_admin_account_service is None:
        resolved_admin_account_service = AdminAccountService(
            resolved_access_service.repository,
            password_hasher=composed_password_hasher,
            password_policy=composed_password_policy,
        )
    app.state.access_service = resolved_access_service
    app.state.admin_account_service = resolved_admin_account_service
    app.state.account_recovery_service = resolved_recovery_service
    register_http_handlers(
        app,
        resolved_settings=resolved_settings,
        probes=probes,
        verifier=verifier,
        resolved_access_service=resolved_access_service,
        resolved_maintenance_write_gate=resolved_maintenance_write_gate,
        maintenance_fencing_enabled=maintenance_fencing_enabled,
    )
    for module in discover_module_routers(module_package):
        app.include_router(module.router)
        if module.module_name == "robot_ingest":
            from hc_data_platform.robot_ingest.onboarding_api import router as onboarding_router
            from hc_data_platform.robot_ingest.processing_api import router as processing_router

            app.include_router(processing_router)
            app.include_router(onboarding_router)
            from hc_data_platform.robot_ingest.connection_api import router as connection_router
            app.include_router(connection_router)
    from hc_data_platform.storage.local_cache_http import router as local_cache_router
    app.include_router(local_cache_router)
    original_openapi = app.openapi

    def normalized_openapi() -> dict[str, Any]:
        return _normalize_runtime_openapi(original_openapi())

    app.openapi = normalized_openapi  # type: ignore[method-assign]
    return app


def run() -> None:
    import uvicorn

    settings = get_settings()
    uvicorn.run(create_app(settings=settings), host=settings.api_host, port=settings.api_port)
