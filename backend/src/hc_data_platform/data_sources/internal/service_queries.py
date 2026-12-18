"""Authorization, connector binding, pagination, and audit helpers for DataSourceService."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

from hc_data_platform.core.errors import problem
from hc_data_platform.core.pagination import PageInfo
from hc_data_platform.security.auth import AuthContext
from hc_data_platform.security.scope import ScopeGuard
from hc_data_platform.security.versioning import ResourceVersion

from ..models import (
    CreateDataSourceCommand,
    CredentialSummary,
    DataSourceBlockedReason,
    DataSourceDetail,
    DataSourceEdgeAgentBinding,
    DataSourceEdgeAgentConfiguration,
    DataSourceJobError,
    DataSourceMetrics,
    DataSourceOssImportBinding,
    DataSourceOssImportConfiguration,
    DataSourceRobotBinding,
    DataSourceRobotConfiguration,
    DataSourceScope,
    DataSourceSummary,
    WritableConnectorConfiguration,
    WritableDataSourceBinding,
    WritableEdgeAgentBinding,
    WritableEdgeAgentConfiguration,
    WritableOssImportBinding,
    WritableOssImportConfiguration,
    WritableRobotBinding,
    WritableRobotConfiguration,
)
from ..repository import (
    CredentialMaterial,
    CredentialVaultUnavailable,
    DataSourceAuditEvent,
    DataSourceRepository,
)
from .service_helpers import (
    _credential_summary,
    _safe_hash,
    _upload_policy,
    _version,
)

if TYPE_CHECKING:
    from ..service import Clock, SourceSort


class _DataSourceQueryMixin:
    _repository: DataSourceRepository
    _clock: Clock

    def scope_for(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        manage: bool = False,
    ) -> DataSourceScope:
        return (
            self._authorize_manage(
                auth=auth,
                organization_id=organization_id,
                project_id=project_id,
                region_code=region_code,
            )
            if manage
            else self._authorize_read(
                auth=auth,
                organization_id=organization_id,
                project_id=project_id,
                region_code=region_code,
            )
        )

    def _authorize_read(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
    ) -> DataSourceScope:
        ScopeGuard.require(auth, project_id, region_code, organization_id)
        auth.require_capability("ingest_source.read", project_id, organization_id)
        return self._scope(organization_id, project_id, region_code)

    def _authorize_manage(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
    ) -> DataSourceScope:
        ScopeGuard.require(auth, project_id, region_code, organization_id)
        auth.require_capability("ingest_source.manage", project_id, organization_id)
        return self._scope(organization_id, project_id, region_code)

    def _scope(self, organization_id: str, project_id: str, region_code: str) -> DataSourceScope:
        if not self._repository.has_organization_project(
            organization_id=organization_id,
            project_id=project_id,
        ):
            raise problem(
                status=403,
                code="ORGANIZATION_SCOPE_DENIED",
                title="Organization access denied",
                detail="The selected project is not a member of this organization.",
            )
        return DataSourceScope(
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )

    def _require_source(self, *, scope: DataSourceScope, source_id: str) -> DataSourceDetail:
        source = self._repository.get_source(scope=scope, source_id=source_id)
        if source is None:
            raise problem(
                status=404,
                code="DATA_SOURCE_NOT_FOUND",
                title="Data source not found",
                detail="The requested data source does not exist in this scope.",
            )
        return source

    def _new_source(
        self,
        *,
        scope: DataSourceScope,
        source_id: str,
        command: CreateDataSourceCommand,
        credential: CredentialMaterial | None,
        now: datetime,
    ) -> DataSourceDetail:
        binding, configuration = self._resolve_connector(
            scope=scope,
            binding=command.binding,
            configuration=command.configuration,
        )
        credential_version = "1" if credential is not None else "0"
        credential_summary = (
            _credential_summary(
                source_id=source_id,
                version=credential_version,
                material=credential,
                now=now,
            )
            if credential is not None
            else CredentialSummary(
                kind="UNCONFIGURED",
                state="MISSING",
                credential_ref=None,
                masked_hint=None,
                version="0",
                updated_at=None,
                expires_at=None,
                rotation_due_at=None,
            )
        )
        return DataSourceDetail(
            id=source_id,
            scope=scope,
            name=command.name,
            source_type=command.source_type,
            source_format=command.source_format,
            source_format_version=command.source_format_version,
            adapter_version="p02-connector/v1",
            binding=binding,
            configuration=configuration,
            administrative_state="ENABLED",
            credential=credential_summary,
            connectivity={
                "state": "UNKNOWN",
                "last_check_state": "NOT_RUN",
                "observed_config_version": None,
                "observed_credential_version": None,
                "checked_at": None,
                "safe_error": None,
            },
            heartbeat=None,
            upload_policy=_upload_policy(command.upload_policy_code),
            last_upload=None,
            config_version="1",
            credential_version=credential_version,
            etag=ResourceVersion(1).etag,
            allowed_actions=(),
            blocked_reasons=(),
            created_at=now,
            updated_at=now,
        )

    def _updated_source(
        self,
        *,
        current: DataSourceDetail,
        binding: WritableDataSourceBinding,
        configuration: WritableConnectorConfiguration,
        name: str,
        source_format: str,
        source_format_version: str | None,
        upload_policy_code: str,
        now: datetime,
    ) -> DataSourceDetail:
        resolved_binding, resolved_configuration = self._resolve_connector(
            scope=current.scope,
            binding=binding,
            configuration=configuration,
        )
        expected_version = _version(current)
        return current.model_copy(
            update={
                "name": name,
                "source_format": source_format,
                "source_format_version": source_format_version,
                "binding": resolved_binding,
                "configuration": resolved_configuration,
                "upload_policy": _upload_policy(upload_policy_code),
                "config_version": str(int(current.config_version) + 1),
                "etag": ResourceVersion(expected_version + 1).etag,
                "updated_at": now,
            }
        )

    def _resolve_connector(
        self,
        *,
        scope: DataSourceScope,
        binding: WritableDataSourceBinding,
        configuration: WritableConnectorConfiguration,
    ) -> tuple[
        DataSourceRobotBinding | DataSourceEdgeAgentBinding | DataSourceOssImportBinding,
        DataSourceRobotConfiguration
        | DataSourceEdgeAgentConfiguration
        | DataSourceOssImportConfiguration,
    ]:
        if isinstance(binding, WritableRobotBinding) and isinstance(
            configuration, WritableRobotConfiguration
        ):
            display_name = self._repository.robot_display_name(
                organization_id=scope.organization_id,
                project_id=scope.project_id,
                region_code=scope.region_code,
                robot_id=binding.robot_id,
            )
            if display_name is None:
                raise problem(
                    status=422,
                    code="ROBOT_BINDING_NOT_FOUND",
                    title="Robot binding not found",
                    detail="The selected robot is not an active robot in this organization.",
                )
            return (
                DataSourceRobotBinding(
                    robot_id=binding.robot_id,
                    display_name=display_name,
                ),
                DataSourceRobotConfiguration(
                    transport=configuration.transport,
                    endpoint_ref=f"robot-connector:{binding.robot_id}",
                    safe_endpoint_hint=f"已绑定机器人：{display_name}",
                    tls_profile_id=None,
                ),
            )
        if isinstance(binding, WritableEdgeAgentBinding) and isinstance(
            configuration, WritableEdgeAgentConfiguration
        ):
            if binding.agent_id != configuration.agent_id:
                raise problem(
                    status=422,
                    code="AGENT_BINDING_MISMATCH",
                    title="Agent binding does not match configuration",
                    detail="The edge-agent binding and configuration must name the same agent.",
                )
            return (
                DataSourceEdgeAgentBinding(agent_id=binding.agent_id, display_name=None),
                DataSourceEdgeAgentConfiguration(
                    agent_id=configuration.agent_id,
                    transport=configuration.transport,
                    heartbeat_policy_id=configuration.heartbeat_policy_id,
                ),
            )
        if isinstance(binding, WritableOssImportBinding) and isinstance(
            configuration, WritableOssImportConfiguration
        ):
            return (
                DataSourceOssImportBinding(
                    source_alias=binding.source_alias,
                    display_name=None,
                ),
                DataSourceOssImportConfiguration(
                    oss_account_alias=configuration.oss_account_alias,
                    bucket_alias=configuration.bucket_alias,
                    prefix_hint=configuration.prefix_hint,
                    role_ref=configuration.role_ref,
                    source_region_code=configuration.source_region_code,
                ),
            )
        raise problem(
            status=422,
            code="CONNECTOR_BINDING_MISMATCH",
            title="Connector binding does not match configuration",
            detail="Binding and configuration must use the same supported connector kind.",
        )

    def _credential_probe(
        self,
        *,
        scope: DataSourceScope,
        source_id: str,
        credential_version: str,
        request_id: str,
    ) -> tuple[bool, DataSourceJobError | None]:
        if credential_version == "0":
            return (
                False,
                DataSourceJobError(
                    code="CREDENTIAL_MISSING",
                    message="A credential must be configured before testing this connector.",
                    retryable=False,
                    request_id=request_id,
                ),
            )
        try:
            usable = self._repository.credential_is_usable(
                scope=scope,
                source_id=source_id,
                credential_version=credential_version,
                credential_key=self._credential_key,
            )
        except CredentialVaultUnavailable:
            return (
                False,
                DataSourceJobError(
                    code="CREDENTIAL_VAULT_UNAVAILABLE",
                    message="The credential vault could not complete the connection check.",
                    retryable=True,
                    request_id=request_id,
                ),
            )
        if usable:
            return True, None
        return (
            False,
            DataSourceJobError(
                code="CREDENTIAL_MISSING",
                message="A credential must be configured before testing this connector.",
                retryable=False,
                request_id=request_id,
            ),
        )

    def _decorate(self, source: DataSourceDetail, auth: AuthContext) -> DataSourceDetail:
        actions: list[str] = ["VIEW", "OPEN_UPLOADS"]
        if auth.has_capability(
            "ingest_source.manage", source.scope.project_id
        ) and source.source_type in {"ROBOT", "EDGE_AGENT", "OSS_IMPORT"}:
            actions.extend(["EDIT_CONFIGURATION", "ROTATE_CREDENTIAL", "TEST_CONNECTION"])
            actions.append("DISABLE" if source.administrative_state == "ENABLED" else "ENABLE")
        blocked = list(source.blocked_reasons)
        if source.credential.state == "MISSING" and not any(
            item.code == "CREDENTIAL_MISSING" for item in blocked
        ):
            blocked.append(
                DataSourceBlockedReason(
                    code="CREDENTIAL_MISSING",
                    message="Configure a credential before a successful connection test.",
                )
            )
        return source.model_copy(
            update={"allowed_actions": tuple(actions), "blocked_reasons": tuple(blocked)}
        )

    @staticmethod
    def _summary(source: DataSourceDetail) -> DataSourceSummary:
        return DataSourceSummary.model_validate(source.model_dump(exclude={"configuration"}))

    def _sort_sources(
        self, items: tuple[DataSourceDetail, ...], sort: SourceSort
    ) -> tuple[DataSourceDetail, ...]:
        if sort == "name:asc,id:asc":
            return tuple(sorted(items, key=lambda item: (item.name.casefold(), item.id)))
        if sort == "last_test_at:desc,id:desc":
            return tuple(
                sorted(
                    items,
                    key=lambda item: (
                        item.connectivity.checked_at or datetime.min.replace(tzinfo=timezone.utc),
                        item.id,
                    ),
                    reverse=True,
                )
            )
        return tuple(sorted(items, key=lambda item: (item.updated_at, item.id), reverse=True))

    def _page_sources(
        self,
        items: tuple[DataSourceDetail, ...],
        *,
        scope: DataSourceScope,
        query: str | None,
        source_types: tuple[str, ...],
        administrative_states: tuple[str, ...],
        connectivity_states: tuple[str, ...],
        credential_states: tuple[str, ...],
        sort: SourceSort,
        after: str | None,
        before: str | None,
        limit: int,
    ) -> tuple[tuple[DataSourceDetail, ...], PageInfo]:
        if limit not in {10, 20, 50}:
            raise problem(
                status=422,
                code="PAGE_LIMIT_INVALID",
                title="Invalid page size",
                detail="Page size must be one of 10, 20, or 50.",
            )
        cursor = after or before
        index = self._cursor_index(
            items,
            scope=scope,
            query=query,
            source_types=source_types,
            administrative_states=administrative_states,
            connectivity_states=connectivity_states,
            credential_states=credential_states,
            sort=sort,
            cursor=cursor,
        )
        if not items:
            return (), PageInfo(
                has_next_page=False,
                has_previous_page=False,
                start_cursor=None,
                end_cursor=None,
            )
        if after is not None:
            start = index + 1
            visible = items[start : start + limit]
            has_previous = start > 0
            has_next = start + len(visible) < len(items)
        elif before is not None:
            end = index
            start = max(0, end - limit)
            visible = items[start:end]
            has_previous = start > 0
            has_next = end < len(items)
        else:
            visible = items[:limit]
            has_previous = False
            has_next = len(visible) < len(items)
        if not visible:
            return (), PageInfo(
                has_next_page=False,
                has_previous_page=bool(after),
                start_cursor=None,
                end_cursor=None,
            )
        return (
            visible,
            PageInfo(
                has_next_page=has_next,
                has_previous_page=has_previous,
                start_cursor=self._encode_cursor(
                    scope=scope,
                    query=query,
                    source_types=source_types,
                    administrative_states=administrative_states,
                    connectivity_states=connectivity_states,
                    credential_states=credential_states,
                    sort=sort,
                    source_id=visible[0].id,
                ),
                end_cursor=self._encode_cursor(
                    scope=scope,
                    query=query,
                    source_types=source_types,
                    administrative_states=administrative_states,
                    connectivity_states=connectivity_states,
                    credential_states=credential_states,
                    sort=sort,
                    source_id=visible[-1].id,
                ),
            ),
        )

    def _cursor_index(
        self,
        items: tuple[DataSourceDetail, ...],
        *,
        scope: DataSourceScope,
        query: str | None,
        source_types: tuple[str, ...],
        administrative_states: tuple[str, ...],
        connectivity_states: tuple[str, ...],
        credential_states: tuple[str, ...],
        sort: SourceSort,
        cursor: str | None,
    ) -> int:
        if cursor is None:
            return -1
        payload = self._cursor.decode(cursor)
        expected = {
            "kind": "p02-data-sources",
            "organization_id": scope.organization_id,
            "project_id": scope.project_id,
            "region_code": scope.region_code,
            "query": query,
            "source_types": list(source_types),
            "administrative_states": list(administrative_states),
            "connectivity_states": list(connectivity_states),
            "credential_states": list(credential_states),
            "sort": sort,
        }
        if any(payload.get(key) != value for key, value in expected.items()):
            raise problem(
                status=400,
                code="INVALID_CURSOR",
                title="Invalid pagination cursor",
                detail="The cursor belongs to a different data-source query.",
            )
        source_id = payload.get("source_id")
        if not isinstance(source_id, str):
            raise problem(
                status=400,
                code="INVALID_CURSOR",
                title="Invalid pagination cursor",
                detail="The cursor does not contain a valid source boundary.",
            )
        for index, source in enumerate(items):
            if source.id == source_id:
                return index
        raise problem(
            status=400,
            code="INVALID_CURSOR",
            title="Invalid pagination cursor",
            detail="The cursor boundary is no longer available.",
        )

    def _encode_cursor(
        self,
        *,
        scope: DataSourceScope,
        query: str | None,
        source_types: tuple[str, ...],
        administrative_states: tuple[str, ...],
        connectivity_states: tuple[str, ...],
        credential_states: tuple[str, ...],
        sort: SourceSort,
        source_id: str,
    ) -> str:
        return self._cursor.encode(
            {
                "kind": "p02-data-sources",
                "organization_id": scope.organization_id,
                "project_id": scope.project_id,
                "region_code": scope.region_code,
                "query": query,
                "source_types": list(source_types),
                "administrative_states": list(administrative_states),
                "connectivity_states": list(connectivity_states),
                "credential_states": list(credential_states),
                "sort": sort,
                "source_id": source_id,
            }
        )

    def _metrics(
        self, items: tuple[DataSourceDetail, ...], now: datetime, scope: DataSourceScope
    ) -> DataSourceMetrics:
        start = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        size = self._repository.committed_bytes(scope, start, start + timedelta(days=1))
        return DataSourceMetrics(
            total_count=str(len(items)),
            online_count=str(sum(item.connectivity.state == "ONLINE" for item in items)),
            verified_bytes_today=str(size) if size is not None else None,
            abnormal_count=str(
                sum(item.connectivity.state not in {"ONLINE", "UNKNOWN"} for item in items)
            ),
            as_of=now,
        )

    def _append_audit(
        self,
        *,
        auth: AuthContext,
        scope: DataSourceScope,
        action: str,
        resource_id: str,
        request_id: str,
        outcome: str,
    ) -> None:
        self._repository.append_audit(
            DataSourceAuditEvent(
                project_id=scope.project_id,
                region_code=scope.region_code,
                actor_id=auth.subject_id,
                action=action,
                resource_id=resource_id,
                request_id=request_id,
                outcome=outcome,
                occurred_at=self._clock(),
            )
        )

    def _audit_event(
        self,
        *,
        auth: AuthContext,
        scope: DataSourceScope,
        action: str,
        resource_id: str,
        request_id: str,
        before: DataSourceDetail | None,
        after: DataSourceDetail,
        outcome: str = "SUCCEEDED",
        details: dict[str, object] | None = None,
    ) -> DataSourceAuditEvent:
        return DataSourceAuditEvent(
            project_id=scope.project_id,
            region_code=scope.region_code,
            actor_id=auth.subject_id,
            action=action,
            resource_id=resource_id,
            request_id=request_id,
            outcome=outcome,
            occurred_at=self._clock(),
            before_hash=None if before is None else _safe_hash(before),
            after_hash=_safe_hash(after),
            details=details,
        )
