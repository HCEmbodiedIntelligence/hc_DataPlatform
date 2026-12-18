"""Temporal gRPC SDK visibility and cluster metadata adapter."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from datetime import datetime, timezone
from typing import Any, Literal, cast

from pydantic import Field, SecretBytes, ValidationError

from hc_backup.contracts import Sha256

from .temporal_contracts import (
    T,
    TemporalBackupError,
    TemporalConnectionConfig,
    TemporalDevelopmentProbeReport,
    TemporalInventorySnapshot,
    TemporalNamespace,
    TemporalOpenWorkflowInventoryRecord,
    TemporalPolicyDocument,
    TemporalScheduleInventoryRecord,
    TemporalVersion,
    TemporalVersionAdapter,
    _inventory_hash,
    _sha256_bytes,
    _sha256_json,
    _sha256_text,
    _StrictModel,
    _utc,
    _validate_recovery_contract,
)


class _TemporalProviderState(_StrictModel):
    namespace: TemporalNamespace
    namespace_identity_sha256: Sha256
    cluster_identity_sha256: Sha256
    service_version: TemporalVersion
    namespace_retention_seconds: int = Field(gt=0, le=10 * 365 * 24 * 60 * 60)
    schedules_supported: Literal[True] = True
    schedules: tuple[TemporalScheduleInventoryRecord, ...]
    open_workflows: tuple[TemporalOpenWorkflowInventoryRecord, ...]


class TemporalSdkAdminAdapter:
    """Read-only Temporal SDK adapter over supported admin/visibility APIs."""

    def __init__(
        self,
        config: TemporalConnectionConfig,
        *,
        client: Any | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.config = config
        self._client = client
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    async def connect(self) -> Any:
        if self._client is not None:
            return self._client
        try:
            from temporalio.client import Client, TLSConfig

            tls: bool | TLSConfig
            if self.config.tls_enabled:
                tls = TLSConfig(
                    server_root_ca_cert=_secret_bytes(self.config.server_root_ca_cert),
                    client_cert=_secret_bytes(self.config.client_certificate),
                    client_private_key=_secret_bytes(self.config.client_private_key),
                    verification_server_name=self.config.verification_server_name,
                )
            else:
                tls = False
            self._client = await Client.connect(
                self.config.target,
                namespace=self.config.namespace,
                api_key=(
                    self.config.api_key.get_secret_value()
                    if self.config.api_key is not None
                    else None
                ),
                tls=tls,
                identity="hc-temporal-backup",
            )
        except Exception as exc:
            raise _map_provider_error(exc) from exc
        return self._client

    async def capture_inventory(self) -> TemporalInventorySnapshot:
        if self.config.deployment_mode == "external_self_hosted":
            raise TemporalBackupError(
                "BACKUP_TEMPORAL_SELF_HOSTED_NOT_AUTHORIZED",
                "self-hosted Temporal has no approved cold-snapshot recovery contract",
            )
        if self.config.deployment_mode == "development_only":
            raise TemporalBackupError(
                "BACKUP_TEMPORAL_DEVELOPMENT_ONLY",
                "a development Temporal service cannot produce backup evidence",
            )
        state = await self._stable_state(require_paused=True)
        return TemporalInventorySnapshot(
            **state.model_dump(mode="python"),
            captured_at=_timestamp(self._clock()),
        )

    async def preflight(self, policy: TemporalPolicyDocument) -> str:
        if self.config.deployment_mode not in {"external_managed", "compose_functional"}:
            code = (
                "BACKUP_TEMPORAL_SELF_HOSTED_NOT_AUTHORIZED"
                if self.config.deployment_mode == "external_self_hosted"
                else "BACKUP_TEMPORAL_DEVELOPMENT_ONLY"
            )
            raise TemporalBackupError(
                code,
                "the configured Temporal mode cannot satisfy production recovery preflight",
            )
        if (
            policy.cluster_reference != self.config.cluster_reference
            or policy.namespace != self.config.namespace
        ):
            raise TemporalBackupError(
                "RESTORE_TEMPORAL_TARGET_MISMATCH",
                "the Temporal target differs from the recorded recovery policy",
            )
        _validate_recovery_contract(policy.provider_recovery, self._clock())
        state = await self._stable_state(require_paused=True)
        if (
            state.cluster_identity_sha256 != policy.cluster_identity_sha256
            or state.namespace_identity_sha256 != policy.namespace_identity_sha256
            or state.service_version != policy.service_version
        ):
            raise TemporalBackupError(
                "RESTORE_TEMPORAL_SERVICE_IDENTITY_MISMATCH",
                "the Temporal service identity differs from the recorded policy",
            )
        material = {
            "cluster_reference": policy.cluster_reference,
            "namespace": policy.namespace,
            "cluster_identity_sha256": state.cluster_identity_sha256,
            "namespace_identity_sha256": state.namespace_identity_sha256,
            "service_version": state.service_version,
            "provider_evidence_sha256": policy.provider_recovery.evidence_sha256,
            "protection_reference": policy.provider_recovery.protection_reference,
        }
        return "temporal-provider-preflight/v1:sha256:" + _sha256_json(material)

    async def development_probe(self) -> TemporalDevelopmentProbeReport:
        if self.config.deployment_mode == "external_self_hosted":
            raise TemporalBackupError(
                "BACKUP_TEMPORAL_SELF_HOSTED_NOT_AUTHORIZED",
                "self-hosted Temporal has no approved cold-snapshot recovery contract",
            )
        if self.config.deployment_mode != "development_only":
            raise TemporalBackupError(
                "BACKUP_TEMPORAL_PROBE_MODE_INVALID",
                "the development probe is only available for development Temporal",
            )
        state = await self._stable_state(require_paused=False)
        return TemporalDevelopmentProbeReport(
            namespace=state.namespace,
            service_version=state.service_version,
            schedule_count=len(state.schedules),
            open_workflow_count=len(state.open_workflows),
            schedule_inventory_sha256=_inventory_hash(state.schedules),
            open_workflow_inventory_sha256=_inventory_hash(state.open_workflows),
        )

    async def _stable_state(self, *, require_paused: bool) -> _TemporalProviderState:
        previous = await self._read_state(require_paused=require_paused)
        for _ in range(1, self.config.stability_attempts):
            await asyncio.sleep(self.config.stability_interval_milliseconds / 1000)
            current = await self._read_state(require_paused=require_paused)
            if current == previous:
                return current
            previous = current
        raise TemporalBackupError(
            "BACKUP_TEMPORAL_INVENTORY_CHANGED",
            "the Temporal namespace changed during the fenced inventory window",
        )

    async def _read_state(self, *, require_paused: bool) -> _TemporalProviderState:
        client = await self.connect()
        (
            namespace,
            namespace_id,
            cluster_id,
            service_version,
            retention,
            supports,
        ) = await self._service_identity(client)
        schedules = await self._schedules(client, require_paused=require_paused)
        workflows = await self._open_workflows(client)
        return _TemporalProviderState(
            namespace=namespace,
            namespace_identity_sha256=_sha256_text(namespace_id),
            cluster_identity_sha256=_sha256_text(cluster_id),
            service_version=service_version,
            namespace_retention_seconds=retention,
            schedules_supported=supports,
            schedules=schedules,
            open_workflows=workflows,
        )

    async def _service_identity(self, client: Any) -> tuple[str, str, str, str, int, Literal[True]]:
        try:
            from temporalio.api.enums.v1 import NamespaceState
            from temporalio.api.workflowservice.v1 import (
                DescribeNamespaceRequest,
                GetClusterInfoRequest,
                GetSystemInfoRequest,
            )

            service = client.service_client.workflow_service
            namespace_response = await service.describe_namespace(
                DescribeNamespaceRequest(namespace=self.config.namespace),
                timeout=_seconds(self.config.rpc_timeout_seconds),
            )
            cluster_response = await service.get_cluster_info(
                GetClusterInfoRequest(), timeout=_seconds(self.config.rpc_timeout_seconds)
            )
            system_response = await service.get_system_info(
                GetSystemInfoRequest(), timeout=_seconds(self.config.rpc_timeout_seconds)
            )
        except Exception as exc:
            raise _map_provider_error(exc) from exc
        info = namespace_response.namespace_info
        state_name = NamespaceState.Name(info.state)
        retention_value = namespace_response.config.workflow_execution_retention_ttl
        retention = int(retention_value.seconds)
        server_version = str(cluster_response.server_version)
        if (
            str(info.name) != self.config.namespace
            or state_name != "NAMESPACE_STATE_REGISTERED"
            or not bool(info.id)
            or not bool(cluster_response.cluster_id)
            or not server_version
            or server_version != str(system_response.server_version)
            or retention < 1
            or retention_value.nanos != 0
            or not bool(info.supports_schedules)
            or not bool(system_response.capabilities.supports_schedules)
        ):
            raise TemporalBackupError(
                "BACKUP_TEMPORAL_SERVICE_IDENTITY_INVALID",
                "the Temporal namespace or cluster identity violates the recovery contract",
            )
        try:
            TemporalVersionAdapter.validate_python(server_version)
        except ValidationError as exc:
            raise TemporalBackupError(
                "BACKUP_TEMPORAL_SERVICE_IDENTITY_INVALID",
                "the Temporal service version is not a bounded immutable value",
            ) from exc
        return (
            str(info.name),
            str(info.id),
            str(cluster_response.cluster_id),
            server_version,
            retention,
            True,
        )

    async def _schedule_ids(self, client: Any) -> tuple[str, ...]:
        try:
            iterator_value = client.list_schedules(
                page_size=min(1000, self.config.maximum_schedules + 1),
                rpc_timeout=_seconds(self.config.rpc_timeout_seconds),
            )
            iterator = await _maybe_await(iterator_value)
            identifiers: list[str] = []
            async for item in cast(AsyncIterator[Any], iterator):
                identifiers.append(str(item.id))
                if len(identifiers) > self.config.maximum_schedules:
                    raise TemporalBackupError(
                        "BACKUP_TEMPORAL_INVENTORY_LIMIT_EXCEEDED",
                        "the Temporal schedule inventory exceeds its configured bound",
                    )
        except TemporalBackupError:
            raise
        except Exception as exc:
            raise _map_provider_error(exc) from exc
        if len(identifiers) != len(set(identifiers)) or any(not value for value in identifiers):
            raise TemporalBackupError(
                "BACKUP_TEMPORAL_PROVIDER_RESPONSE_INVALID",
                "the Temporal schedule listing contains invalid identities",
            )
        return tuple(sorted(identifiers))

    async def _schedules(
        self, client: Any, *, require_paused: bool
    ) -> tuple[TemporalScheduleInventoryRecord, ...]:
        try:
            from temporalio.api.workflowservice.v1 import DescribeScheduleRequest

            service = client.service_client.workflow_service
            records: list[TemporalScheduleInventoryRecord] = []
            for schedule_id in await self._schedule_ids(client):
                response = await service.describe_schedule(
                    DescribeScheduleRequest(
                        namespace=self.config.namespace,
                        schedule_id=schedule_id,
                    ),
                    timeout=_seconds(self.config.rpc_timeout_seconds),
                )
                records.append(
                    _schedule_record(
                        schedule_id,
                        response,
                        require_paused=require_paused,
                    )
                )
        except TemporalBackupError:
            raise
        except Exception as exc:
            raise _map_provider_error(exc) from exc
        return tuple(sorted(records, key=lambda item: item.schedule_id))

    async def _open_workflows(self, client: Any) -> tuple[TemporalOpenWorkflowInventoryRecord, ...]:
        try:
            iterator_value = client.list_workflows(
                query='ExecutionStatus = "Running"',
                limit=self.config.maximum_open_workflows + 1,
                page_size=min(1000, self.config.maximum_open_workflows + 1),
                rpc_timeout=_seconds(self.config.rpc_timeout_seconds),
            )
            iterator = await _maybe_await(iterator_value)
            records: list[TemporalOpenWorkflowInventoryRecord] = []
            async for execution in cast(AsyncIterator[Any], iterator):
                records.append(_workflow_record(execution, namespace=self.config.namespace))
                if len(records) > self.config.maximum_open_workflows:
                    raise TemporalBackupError(
                        "BACKUP_TEMPORAL_INVENTORY_LIMIT_EXCEEDED",
                        "the Temporal open-workflow inventory exceeds its configured bound",
                    )
        except TemporalBackupError:
            raise
        except Exception as exc:
            raise _map_provider_error(exc) from exc
        records.sort(key=lambda item: (item.workflow_id, item.run_id))
        identities = [(item.workflow_id, item.run_id) for item in records]
        if len(identities) != len(set(identities)):
            raise TemporalBackupError(
                "BACKUP_TEMPORAL_PROVIDER_RESPONSE_INVALID",
                "the Temporal visibility response contains duplicate workflow runs",
            )
        return tuple(records)


def _schedule_record(
    schedule_id: str,
    response: Any,
    *,
    require_paused: bool,
) -> TemporalScheduleInventoryRecord:
    schedule = response.schedule
    action = schedule.action
    if action.WhichOneof("action") != "start_workflow":
        raise TemporalBackupError(
            "BACKUP_TEMPORAL_PROVIDER_RESPONSE_INVALID",
            "a Temporal schedule has an unsupported action",
        )
    workflow = action.start_workflow
    paused = bool(schedule.state.paused)
    if require_paused and not paused:
        raise TemporalBackupError(
            "BACKUP_TEMPORAL_SCHEDULE_NOT_PAUSED",
            "every Temporal schedule must be paused before backup inventory",
        )
    safe_definition = {
        "workflow_type": str(workflow.workflow_type.name),
        "workflow_id": str(workflow.workflow_id),
        "task_queue": str(workflow.task_queue.name),
        "spec_sha256": _sha256_bytes(schedule.spec.SerializeToString(deterministic=True)),
        "policies": {
            "overlap_policy": int(schedule.policies.overlap_policy),
            "catchup_window_seconds": int(schedule.policies.catchup_window.seconds),
            "catchup_window_nanos": int(schedule.policies.catchup_window.nanos),
            "pause_on_failure": bool(schedule.policies.pause_on_failure),
        },
        "timeouts": {
            "execution": _duration_pair(workflow.workflow_execution_timeout),
            "run": _duration_pair(workflow.workflow_run_timeout),
            "task": _duration_pair(workflow.workflow_task_timeout),
        },
        "retry": _retry_policy(workflow.retry_policy),
    }
    info = response.info
    running = tuple(
        sorted(
            {
                str(item.workflow_execution.workflow_id)
                for item in info.running_workflows
                if item.workflow_execution.workflow_id
            }
        )
    )
    next_times = tuple(
        sorted({_proto_timestamp(item.ToDatetime()) for item in info.future_action_times})
    )
    created = _proto_timestamp(info.create_time.ToDatetime())
    updated = (
        _proto_timestamp(info.update_time.ToDatetime()) if info.HasField("update_time") else None
    )
    try:
        return TemporalScheduleInventoryRecord(
            schedule_id=schedule_id,
            workflow_type=str(workflow.workflow_type.name),
            workflow_id=str(workflow.workflow_id),
            task_queue=str(workflow.task_queue.name),
            definition_sha256=_sha256_json(safe_definition),
            paused=paused,
            limited_actions=bool(schedule.state.limited_actions),
            remaining_actions=int(schedule.state.remaining_actions),
            running_action_workflow_ids=running,
            next_action_times=next_times,
            action_count=int(info.action_count),
            missed_catchup_count=int(info.missed_catchup_window),
            skipped_overlap_count=int(info.overlap_skipped),
            created_at=created,
            updated_at=updated,
        )
    except (ValueError, ValidationError) as exc:
        raise TemporalBackupError(
            "BACKUP_TEMPORAL_PROVIDER_RESPONSE_INVALID",
            "a Temporal schedule response violates the bounded inventory contract",
        ) from exc


def _workflow_record(execution: Any, *, namespace: str) -> TemporalOpenWorkflowInventoryRecord:
    status = execution.status
    status_name = str(getattr(status, "name", status)).upper()
    if str(execution.namespace) != namespace or status_name != "RUNNING":
        raise TemporalBackupError(
            "BACKUP_TEMPORAL_PROVIDER_RESPONSE_INVALID",
            "the Temporal visibility response includes an unexpected workflow",
        )
    try:
        return TemporalOpenWorkflowInventoryRecord(
            workflow_id=str(execution.id),
            run_id=str(execution.run_id),
            workflow_type=str(execution.workflow_type),
            task_queue=str(execution.task_queue),
            start_time=_timestamp(execution.start_time),
            execution_time=(
                _timestamp(execution.execution_time)
                if execution.execution_time is not None
                else None
            ),
            history_length=int(execution.history_length),
            parent_workflow_id=(str(execution.parent_id) if execution.parent_id else None),
            parent_run_id=(str(execution.parent_run_id) if execution.parent_run_id else None),
            root_workflow_id=(str(execution.root_id) if execution.root_id else None),
            root_run_id=(str(execution.root_run_id) if execution.root_run_id else None),
        )
    except (ValueError, ValidationError) as exc:
        raise TemporalBackupError(
            "BACKUP_TEMPORAL_PROVIDER_RESPONSE_INVALID",
            "a Temporal workflow response violates the bounded inventory contract",
        ) from exc












def _duration_pair(value: Any) -> Mapping[str, int]:
    return {"seconds": int(value.seconds), "nanos": int(value.nanos)}


def _retry_policy(value: Any) -> Mapping[str, Any]:
    return {
        "initial_interval": _duration_pair(value.initial_interval),
        "backoff_coefficient": float(value.backoff_coefficient),
        "maximum_interval": _duration_pair(value.maximum_interval),
        "maximum_attempts": int(value.maximum_attempts),
        "non_retryable_error_types": sorted(str(item) for item in value.non_retryable_error_types),
    }










def _secret_bytes(value: SecretBytes | None) -> bytes | None:
    return value.get_secret_value() if value is not None else None


async def _maybe_await(value: T | Awaitable[T]) -> T:
    if inspect.isawaitable(value):
        return await cast(Awaitable[T], value)
    return value


def _seconds(value: int) -> Any:
    from datetime import timedelta

    return timedelta(seconds=value)


def _map_provider_error(error: BaseException) -> TemporalBackupError:
    try:
        from temporalio.service import RPCError, RPCStatusCode

        if isinstance(error, RPCError):
            if error.status in {
                RPCStatusCode.PERMISSION_DENIED,
                RPCStatusCode.UNAUTHENTICATED,
            }:
                return TemporalBackupError(
                    "BACKUP_TEMPORAL_PROVIDER_REJECTED",
                    "the Temporal provider rejected the read-only inventory request",
                )
            if error.status is RPCStatusCode.NOT_FOUND:
                return TemporalBackupError(
                    "BACKUP_TEMPORAL_NAMESPACE_UNAVAILABLE",
                    "the configured Temporal namespace is unavailable",
                )
    except ImportError:
        pass
    return TemporalBackupError(
        "BACKUP_TEMPORAL_PROVIDER_UNAVAILABLE",
        "the Temporal provider is unavailable",
    )


def _timestamp(value: datetime) -> str:
    current = _utc(value)
    if current.microsecond:
        return current.isoformat(timespec="microseconds").replace("+00:00", "Z")
    return current.isoformat(timespec="seconds").replace("+00:00", "Z")


def _proto_timestamp(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return _timestamp(value)




