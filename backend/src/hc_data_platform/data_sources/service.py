"""P02 data-source application service with scoped CAS and safe credential handling."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

from hc_data_platform.core.errors import problem
from hc_data_platform.core.pagination import CursorCodec
from hc_data_platform.security.auth import AuthContext
from hc_data_platform.security.idempotency import IdempotencyStore, InMemoryIdempotencyStore
from hc_data_platform.security.scope import ScopeGuard
from hc_data_platform.security.versioning import ResourceVersion, etag_mismatch

from .internal.service_helpers import (
    _connection_test_jobs,
    _create_source_id,
    _credential_material,
    _credential_summary,
    _duplicate_source,
    _facets,
    _require_etag,
    _safe_create_payload,
    _safe_credential_payload,
)
from .internal.service_queries import _DataSourceQueryMixin
from .models import (
    ConnectionTestJobEnvelope,
    CreateDataSourceCommand,
    DataSourceAsyncJob,
    DataSourceEnvelope,
    DataSourceMutationRecord,
    DataSourcePage,
    DataSourceSafeError,
    DataSourceScope,
    RotateCredentialCommand,
    SourceStateCommand,
    TestConnectionCommand,
    UpdateDataSourceCommand,
)
from .repository import (
    DataSourceDuplicateError,
    DataSourceRepository,
    DataSourceVersionConflict,
    InMemoryDataSourceRepository,
)

Clock = Callable[[], datetime]
SourceSort = Literal[
    "updated_at:desc,id:desc",
    "name:asc,id:asc",
    "last_test_at:desc,id:desc",
]


@dataclass(frozen=True, slots=True)
class DataSourceMutationOutcome:
    record: DataSourceMutationRecord
    replayed: bool


class DataSourceService(_DataSourceQueryMixin):
    """Application service for P02 data sources, credentials, and connectivity tests."""

    def __init__(
        self,
        repository: DataSourceRepository,
        *,
        cursor_secret: str = "data-source-local-cursor-secret",
        credential_key: str = "data-source-local-credential-key",
        idempotency: IdempotencyStore | None = None,
        clock: Clock = lambda: datetime.now(timezone.utc),
    ) -> None:
        self._repository = repository
        self._cursor = CursorCodec(cursor_secret)
        self._credential_key = credential_key
        self._idempotency = idempotency or InMemoryIdempotencyStore()
        self._clock = clock

    @classmethod
    def in_memory(cls) -> DataSourceService:
        return cls(InMemoryDataSourceRepository())

    def list_sources(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        query: str | None,
        source_types: tuple[str, ...],
        administrative_states: tuple[str, ...],
        connectivity_states: tuple[str, ...],
        credential_states: tuple[str, ...],
        sort: SourceSort,
        after: str | None,
        before: str | None,
        limit: int,
        request_id: str,
    ) -> DataSourcePage:
        scope = self._authorize_read(
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )
        if after is not None and before is not None:
            raise problem(
                status=422,
                code="CURSOR_DIRECTION_CONFLICT",
                title="Invalid pagination request",
                detail="Use either after or before, not both.",
            )
        normalized_query = query.casefold().strip() if query else None
        normalized_source_types = tuple(sorted(set(source_types)))
        normalized_administrative_states = tuple(sorted(set(administrative_states)))
        normalized_connectivity_states = tuple(sorted(set(connectivity_states)))
        normalized_credential_states = tuple(sorted(set(credential_states)))
        all_items = self._sort_sources(
            self._repository.list_sources(
                scope=scope,
                query=normalized_query,
                source_types=normalized_source_types,
                administrative_states=normalized_administrative_states,
                connectivity_states=normalized_connectivity_states,
                credential_states=normalized_credential_states,
            ),
            sort,
        )
        visible, page_info = self._page_sources(
            all_items,
            scope=scope,
            query=normalized_query,
            source_types=normalized_source_types,
            administrative_states=normalized_administrative_states,
            connectivity_states=normalized_connectivity_states,
            credential_states=normalized_credential_states,
            sort=sort,
            after=after,
            before=before,
            limit=limit,
        )
        now = self._clock()
        self._append_audit(
            auth=auth,
            scope=scope,
            action="data_source.listed",
            resource_id=project_id,
            request_id=request_id,
            outcome="SUCCEEDED",
        )
        return DataSourcePage(
            summary=self._metrics(all_items, now, scope),
            facets=_facets(all_items),
            items=tuple(self._summary(self._decorate(source, auth)) for source in visible),
            page_info=page_info,
            snapshot_at=now,
            allowed_actions=(
                ("CREATE",) if auth.has_capability("ingest_source.manage", project_id) else ()
            ),
            component_errors=(),
            scope=scope,
            request_id=request_id,
        )

    def get_source(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        source_id: str,
        request_id: str,
    ) -> DataSourceEnvelope:
        scope = self._authorize_read(
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )
        source = self._require_source(scope=scope, source_id=source_id)
        self._append_audit(
            auth=auth,
            scope=scope,
            action="data_source.read",
            resource_id=source_id,
            request_id=request_id,
            outcome="SUCCEEDED",
        )
        return DataSourceEnvelope(
            data=self._decorate(source, auth),
            scope=scope,
            request_id=request_id,
        )

    def create_source(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        command: CreateDataSourceCommand,
        idempotency_key: str,
        request_id: str,
    ) -> DataSourceMutationOutcome:
        scope = self._authorize_manage(
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )
        payload = _safe_create_payload(command)

        def action() -> DataSourceMutationRecord:
            now = self._clock()
            source_id = _create_source_id(scope=scope, idempotency_key=idempotency_key)
            material = _credential_material(command.credential_input)
            source = self._new_source(
                scope=scope,
                source_id=source_id,
                command=command,
                credential=material,
                now=now,
            )
            audit = self._audit_event(
                auth=auth,
                scope=scope,
                action="data_source.created",
                resource_id=source_id,
                request_id=request_id,
                before=None,
                after=source,
                details={"credential_supplied": material is not None},
            )
            try:
                saved = self._repository.create_source(
                    source=source,
                    credential=material,
                    credential_key=self._credential_key,
                    audit_event=audit,
                )
            except DataSourceDuplicateError as exc:
                raise _duplicate_source() from exc
            return DataSourceMutationRecord(source=saved)

        result = self._idempotency.execute(
            scope=project_id,
            key=f"data-source:create:{idempotency_key}",
            payload=payload,
            action=action,
        )
        return DataSourceMutationOutcome(record=result.value, replayed=result.replayed)

    def update_source(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        source_id: str,
        command: UpdateDataSourceCommand,
        if_match: str,
        idempotency_key: str,
        request_id: str,
    ) -> DataSourceMutationOutcome:
        scope = self._authorize_manage(
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )
        current = self._require_source(scope=scope, source_id=source_id)
        expected_version = _require_etag(current, if_match)
        if current.source_type != command.binding.kind:
            raise problem(
                status=422,
                code="SOURCE_TYPE_IMMUTABLE",
                title="Data source type is immutable",
                detail="Changing a connector type requires a new data source.",
            )
        payload = {
            "command": command.model_dump(mode="json"),
            "if_match": if_match,
        }

        def action() -> DataSourceMutationRecord:
            now = self._clock()
            candidate = self._updated_source(
                current=current,
                binding=command.binding,
                configuration=command.configuration,
                name=command.name,
                source_format=command.source_format,
                source_format_version=command.source_format_version,
                upload_policy_code=command.upload_policy_code,
                now=now,
            )
            audit = self._audit_event(
                auth=auth,
                scope=scope,
                action="data_source.updated",
                resource_id=source_id,
                request_id=request_id,
                before=current,
                after=candidate,
                details={"reason_present": True},
            )
            try:
                saved = self._repository.save_source(
                    source=candidate,
                    expected_version=expected_version,
                    audit_event=audit,
                )
            except DataSourceDuplicateError as exc:
                raise _duplicate_source() from exc
            except DataSourceVersionConflict as exc:
                raise etag_mismatch(current.etag) from exc
            return DataSourceMutationRecord(source=saved)

        result = self._idempotency.execute(
            scope=project_id,
            key=f"data-source:update:{source_id}:{idempotency_key}",
            payload=payload,
            action=action,
        )
        return DataSourceMutationOutcome(record=result.value, replayed=result.replayed)

    def rotate_credential(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        source_id: str,
        command: RotateCredentialCommand,
        if_match: str,
        idempotency_key: str,
        request_id: str,
    ) -> DataSourceMutationOutcome:
        scope = self._authorize_manage(
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )
        current = self._require_source(scope=scope, source_id=source_id)
        expected_version = _require_etag(current, if_match)
        material = _credential_material(command.credential_input)
        assert material is not None
        payload = {
            "credential": _safe_credential_payload(command.credential_input),
            "if_match": if_match,
            "reason_present": True,
        }

        def action() -> DataSourceMutationRecord:
            now = self._clock()
            credential_version = str(int(current.credential_version) + 1)
            candidate = current.model_copy(
                update={
                    "credential": _credential_summary(
                        source_id=source_id,
                        version=credential_version,
                        material=material,
                        now=now,
                    ),
                    "credential_version": credential_version,
                    "etag": ResourceVersion(expected_version + 1).etag,
                    "updated_at": now,
                }
            )
            audit = self._audit_event(
                auth=auth,
                scope=scope,
                action="data_source.credential_rotated",
                resource_id=source_id,
                request_id=request_id,
                before=current,
                after=candidate,
                details={"credential_kind": material.kind, "reason_present": True},
            )
            try:
                saved = self._repository.rotate_credential(
                    source=candidate,
                    expected_version=expected_version,
                    credential=material,
                    credential_key=self._credential_key,
                    audit_event=audit,
                )
            except DataSourceVersionConflict as exc:
                raise etag_mismatch(current.etag) from exc
            return DataSourceMutationRecord(source=saved)

        result = self._idempotency.execute(
            scope=project_id,
            key=f"data-source:rotate-credential:{source_id}:{idempotency_key}",
            payload=payload,
            action=action,
        )
        return DataSourceMutationOutcome(record=result.value, replayed=result.replayed)

    def test_connection(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        source_id: str,
        command: TestConnectionCommand,
        if_match: str,
        idempotency_key: str,
        request_id: str,
    ) -> DataSourceMutationOutcome:
        scope = self._authorize_manage(
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )
        current = self._require_source(scope=scope, source_id=source_id)
        expected_version = _require_etag(current, if_match)
        if (
            command.observed_config_version != current.config_version
            or command.observed_credential_version != current.credential_version
        ):
            raise problem(
                status=409,
                code="OBSERVED_VERSION_MISMATCH",
                title="Observed configuration is stale",
                detail="Reload the data source before testing its connection.",
            )
        payload = {
            "observed_config_version": command.observed_config_version,
            "observed_credential_version": command.observed_credential_version,
            "if_match": if_match,
        }

        def action() -> DataSourceMutationRecord:
            now = self._clock()
            usable, error = self._credential_probe(
                scope=scope,
                source_id=source_id,
                credential_version=current.credential_version,
                request_id=request_id,
            )
            connection_test, async_job = _connection_test_jobs(
                source=current,
                request_id=request_id,
                idempotency_key=idempotency_key,
                usable=usable,
                error=error,
                now=now,
            )
            connectivity = current.connectivity.model_copy(
                update={
                    "state": "UNKNOWN" if usable else "AUTH_FAILED",
                    "last_check_state": "SUCCEEDED" if usable else "FAILED",
                    "observed_config_version": current.config_version,
                    "observed_credential_version": current.credential_version,
                    "checked_at": now,
                    "safe_error": None
                    if error is None
                    else DataSourceSafeError(code=error.code, message=error.message),
                }
            )
            candidate = current.model_copy(
                update={
                    "connectivity": connectivity,
                    "etag": ResourceVersion(expected_version + 1).etag,
                    "updated_at": now,
                }
            )
            audit = self._audit_event(
                auth=auth,
                scope=scope,
                action="data_source.connection_tested",
                resource_id=source_id,
                request_id=request_id,
                before=current,
                after=candidate,
                outcome="SUCCEEDED" if usable else "FAILED",
                details={"job_id": async_job.job_id, "status": async_job.status},
            )
            try:
                saved = self._repository.save_connection_test(
                    source=candidate,
                    expected_version=expected_version,
                    connection_test=connection_test,
                    async_job=async_job,
                    audit_event=audit,
                )
            except DataSourceVersionConflict as exc:
                raise etag_mismatch(current.etag) from exc
            return DataSourceMutationRecord(
                source=saved,
                connection_test=connection_test,
                async_job=async_job,
            )

        result = self._idempotency.execute(
            scope=project_id,
            key=f"data-source:test-connection:{source_id}:{idempotency_key}",
            payload=payload,
            action=action,
        )
        return DataSourceMutationOutcome(record=result.value, replayed=result.replayed)

    def set_administrative_state(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        source_id: str,
        desired_state: Literal["ENABLED", "DISABLED"],
        command: SourceStateCommand,
        if_match: str,
        idempotency_key: str,
        request_id: str,
    ) -> DataSourceMutationOutcome:
        scope = self._authorize_manage(
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )
        current = self._require_source(scope=scope, source_id=source_id)
        expected_version = _require_etag(current, if_match)
        if command.expected_administrative_state != current.administrative_state:
            raise problem(
                status=409,
                code="ADMINISTRATIVE_STATE_MISMATCH",
                title="Data source state is stale",
                detail="Reload the data source before changing its state.",
            )
        if current.administrative_state == desired_state:
            raise problem(
                status=409,
                code="ADMINISTRATIVE_STATE_UNCHANGED",
                title="Data source is already in that state",
                detail="The requested state transition has already been applied.",
            )
        payload = {
            "desired_state": desired_state,
            "expected_administrative_state": command.expected_administrative_state,
            "if_match": if_match,
            "reason_present": True,
        }

        def action() -> DataSourceMutationRecord:
            now = self._clock()
            candidate = current.model_copy(
                update={
                    "administrative_state": desired_state,
                    "etag": ResourceVersion(expected_version + 1).etag,
                    "updated_at": now,
                }
            )
            audit = self._audit_event(
                auth=auth,
                scope=scope,
                action=(
                    "data_source.enabled" if desired_state == "ENABLED" else "data_source.disabled"
                ),
                resource_id=source_id,
                request_id=request_id,
                before=current,
                after=candidate,
                details={"reason_present": True},
            )
            try:
                saved = self._repository.save_source(
                    source=candidate,
                    expected_version=expected_version,
                    audit_event=audit,
                )
            except DataSourceVersionConflict as exc:
                raise etag_mismatch(current.etag) from exc
            return DataSourceMutationRecord(source=saved)

        result = self._idempotency.execute(
            scope=project_id,
            key=f"data-source:{desired_state.casefold()}:{source_id}:{idempotency_key}",
            payload=payload,
            action=action,
        )
        return DataSourceMutationOutcome(record=result.value, replayed=result.replayed)

    def get_connection_test_async_job(
        self,
        *,
        auth: AuthContext,
        organization_id: str | None,
        project_id: str | None,
        region_code: str | None,
        job_id: str,
    ) -> DataSourceAsyncJob | None:
        """Return a P02 job if it exists; leave other platform job families untouched."""

        if not organization_id or not project_id or not region_code:
            return None
        ScopeGuard.require(auth, project_id, region_code)
        scope = DataSourceScope(
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )
        found = self._repository.get_connection_test_job(scope=scope, job_id=job_id)
        if found is None:
            return None
        self._authorize_read(
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )
        return found[1]

    def envelope(
        self,
        *,
        outcome: DataSourceMutationOutcome,
        auth: AuthContext,
        scope: DataSourceScope,
        request_id: str,
    ) -> DataSourceEnvelope:
        source = outcome.record.source
        if source is None:
            raise RuntimeError("data-source mutation did not produce a source")
        return DataSourceEnvelope(
            data=self._decorate(source, auth),
            scope=scope,
            request_id=request_id,
        )

    def connection_test_envelope(
        self,
        *,
        outcome: DataSourceMutationOutcome,
        scope: DataSourceScope,
        request_id: str,
    ) -> ConnectionTestJobEnvelope:
        if outcome.record.connection_test is None or outcome.record.async_job is None:
            raise RuntimeError("connection test mutation did not produce a job")
        return ConnectionTestJobEnvelope(
            data=outcome.record.connection_test,
            job=outcome.record.async_job,
            scope=scope,
            request_id=request_id,
        )
