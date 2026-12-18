"""P19 retention, legal-hold, and streaming redacted-export workflows."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timedelta, timezone
from typing import Protocol
from uuid import uuid4

from hc_data_platform.core.context import select_request_scope
from hc_data_platform.core.errors import problem
from hc_data_platform.core.events import DomainEventEnvelope
from hc_data_platform.security.auth import AuthContext
from hc_data_platform.security.scope import ScopeGuard

from .models import (
    AuditExportArtifact,
    AuditExportDownloadAuthorization,
    AuditExportJob,
    AuditExportProgress,
    AuditLegalHold,
    AuditRetentionPolicy,
    AuditScope,
)
from .service import AuditProjectionService

Clock = Callable[[], datetime]
_EXPORT_WINDOW = timedelta(days=3660)
_DOWNLOAD_TTL = timedelta(minutes=15)


def _now(clock: Clock) -> datetime:
    value = clock()
    if value.tzinfo is None:
        raise RuntimeError("audit governance clock must be timezone-aware")
    return value.astimezone(timezone.utc)


def _region(value: str | None) -> str:
    return value or ""


def _policy_etag(scope: AuditScope, version: int, standard: int, security: int) -> str:
    value = (
        f"{scope.organization_id}:{scope.project_id}:{scope.region_code}:"
        f"{version}:{standard}:{security}"
    )
    return f'"audit-retention:{hashlib.sha256(value.encode()).hexdigest()[:32]}"'


def _authorize(
    auth: AuthContext,
    scope: AuditScope,
    capability: str,
) -> None:
    ScopeGuard.require(
        auth,
        scope.project_id,
        scope.region_code,
        scope.organization_id,
    )
    auth.require_capability(capability, scope.project_id, scope.organization_id)
    select_request_scope(
        scope.project_id,
        scope.region_code,
        organization_id=scope.organization_id,
    )


class AuditGovernanceRepository(Protocol):
    def get_policy(self, scope: AuditScope) -> AuditRetentionPolicy | None: ...

    def put_policy(
        self,
        policy: AuditRetentionPolicy,
        *,
        if_match: str,
    ) -> AuditRetentionPolicy: ...

    def list_holds(self, scope: AuditScope) -> tuple[AuditLegalHold, ...]: ...

    def create_hold(self, hold: AuditLegalHold) -> AuditLegalHold: ...

    def release_hold(
        self,
        scope: AuditScope,
        hold_id: str,
        *,
        actor_id: str,
        released_at: datetime,
    ) -> AuditLegalHold | None: ...

    def create_export(
        self,
        job: AuditExportJob,
        *,
        idempotency_key: str,
        request_fingerprint: str,
        execution_event: DomainEventEnvelope,
    ) -> tuple[AuditExportJob, bool]: ...

    def get_export(self, scope: AuditScope, job_id: str) -> AuditExportJob | None: ...

    def save_export(
        self,
        job: AuditExportJob,
        *,
        expected_statuses: frozenset[str],
    ) -> bool: ...

    def requeue_export(
        self,
        job: AuditExportJob,
        *,
        expected_statuses: frozenset[str],
        execution_event: DomainEventEnvelope,
    ) -> bool: ...

    def append_audit(
        self,
        *,
        scope: AuditScope,
        actor_id: str,
        request_id: str,
        action: str,
        resource_type: str,
        resource_id: str,
        details: Mapping[str, object],
        occurred_at: datetime,
    ) -> None: ...


class AuditArtifactStore(Protocol):
    def store(self, job_id: str, chunks: Iterable[bytes]) -> AuditExportArtifact: ...

    def authorize(
        self,
        job_id: str,
        artifact: AuditExportArtifact,
        expires_seconds: int,
    ) -> str: ...


class AuditGovernanceService:
    def __init__(
        self,
        repository: AuditGovernanceRepository,
        projection: AuditProjectionService,
        artifact_store: AuditArtifactStore,
        *,
        clock: Clock = lambda: datetime.now(timezone.utc),
    ) -> None:
        self._repository = repository
        self._projection = projection
        self._artifacts = artifact_store
        self._clock = clock

    @classmethod
    def in_memory(cls, projection: AuditProjectionService) -> AuditGovernanceService:
        return cls(
            InMemoryAuditGovernanceRepository(),
            projection,
            InMemoryAuditArtifactStore(),
        )

    def get_policy(self, *, auth: AuthContext, scope: AuditScope) -> AuditRetentionPolicy:
        _authorize(auth, scope, "audit.read")
        return self._repository.get_policy(scope) or self._default_policy(scope)

    def put_policy(
        self,
        *,
        auth: AuthContext,
        scope: AuditScope,
        standard_days: int,
        security_days: int,
        if_match: str,
        request_id: str,
    ) -> AuditRetentionPolicy:
        _authorize(auth, scope, "audit.export")
        current = self._repository.get_policy(scope) or self._default_policy(scope)
        now = _now(self._clock)
        policy = AuditRetentionPolicy(
            scope=scope,
            policy_version=current.policy_version + 1,
            standard_days=standard_days,
            security_days=security_days,
            etag=_policy_etag(
                scope,
                current.policy_version + 1,
                standard_days,
                security_days,
            ),
            updated_by=auth.subject_id,
            updated_at=now,
        )
        saved = self._repository.put_policy(policy, if_match=if_match)
        self._audit(
            scope,
            auth.subject_id,
            request_id,
            "audit.retention.updated",
            "AUDIT_RETENTION_POLICY",
            scope.project_id,
            {"policy_version": saved.policy_version},
            now,
        )
        return saved

    def list_holds(self, *, auth: AuthContext, scope: AuditScope) -> tuple[AuditLegalHold, ...]:
        _authorize(auth, scope, "audit.read")
        return self._repository.list_holds(scope)

    def create_hold(
        self,
        *,
        auth: AuthContext,
        scope: AuditScope,
        reason: str,
        occurred_from: datetime,
        occurred_to: datetime,
        request_id: str,
    ) -> AuditLegalHold:
        _authorize(auth, scope, "audit.export")
        start, end = _time_window(occurred_from, occurred_to)
        now = _now(self._clock)
        hold = self._repository.create_hold(
            AuditLegalHold(
                hold_id=str(uuid4()),
                scope=scope,
                reason=reason,
                occurred_from=start,
                occurred_to=end,
                status="ACTIVE",
                created_by=auth.subject_id,
                created_at=now,
            )
        )
        self._audit(
            scope,
            auth.subject_id,
            request_id,
            "audit.legal_hold.created",
            "AUDIT_LEGAL_HOLD",
            hold.hold_id,
            {"occurred_from": start.isoformat(), "occurred_to": end.isoformat()},
            now,
        )
        return hold

    def release_hold(
        self,
        *,
        auth: AuthContext,
        scope: AuditScope,
        hold_id: str,
        request_id: str,
    ) -> AuditLegalHold:
        _authorize(auth, scope, "audit.export")
        now = _now(self._clock)
        hold = self._repository.release_hold(
            scope,
            hold_id,
            actor_id=auth.subject_id,
            released_at=now,
        )
        if hold is None:
            raise _not_found("AUDIT_LEGAL_HOLD_NOT_FOUND", "Audit legal hold not found")
        self._audit(
            scope,
            auth.subject_id,
            request_id,
            "audit.legal_hold.released",
            "AUDIT_LEGAL_HOLD",
            hold_id,
            {},
            now,
        )
        return hold

    def create_export(
        self,
        *,
        auth: AuthContext,
        scope: AuditScope,
        occurred_from: datetime,
        occurred_to: datetime,
        idempotency_key: str,
        request_id: str,
    ) -> AuditExportJob:
        _authorize(auth, scope, "audit.export")
        start, end = _time_window(occurred_from, occurred_to)
        if end - start > _EXPORT_WINDOW:
            raise problem(
                status=422,
                code="AUDIT_EXPORT_RANGE_TOO_LARGE",
                title="Audit export range too large",
                detail="An audit export may cover at most ten years.",
            )
        fingerprint = hashlib.sha256(
            json.dumps(
                {
                    "organization_id": scope.organization_id,
                    "project_id": scope.project_id,
                    "region_code": scope.region_code,
                    "occurred_from": start.isoformat(),
                    "occurred_to": end.isoformat(),
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        now = _now(self._clock)
        candidate = AuditExportJob(
            job_id=str(uuid4()),
            scope=scope,
            status="QUEUED",
            progress=AuditExportProgress(exported_event_count=0, scanned_page_count=0),
            occurred_from=start,
            occurred_to=end,
            created_by=auth.subject_id,
            created_at=now,
            updated_at=now,
        )
        execution_event = DomainEventEnvelope(
            event_type=AuditExportOutboxHandler.EVENT_TYPE,
            aggregate_type="AUDIT_EXPORT",
            aggregate_id=candidate.job_id,
            organization_id=scope.organization_id,
            project_id=scope.project_id,
            region_code=scope.region_code,
            occurred_at=now,
            trace_id=request_id,
            payload={"organization_id": scope.organization_id, "job_id": candidate.job_id},
        )
        job, was_created = self._repository.create_export(
            candidate,
            idempotency_key=idempotency_key,
            request_fingerprint=fingerprint,
            execution_event=execution_event,
        )
        if was_created:
            self._audit(
                scope,
                auth.subject_id,
                request_id,
                "audit.export.queued",
                "AUDIT_EXPORT",
                job.job_id,
                {},
                now,
            )
        return job

    def get_export(self, *, auth: AuthContext, scope: AuditScope, job_id: str) -> AuditExportJob:
        _authorize(auth, scope, "audit.export")
        job = self._repository.get_export(scope, job_id)
        if job is None:
            raise _not_found("AUDIT_EXPORT_NOT_FOUND", "Audit export not found")
        return job

    def run_export(
        self,
        *,
        auth: AuthContext,
        scope: AuditScope,
        job_id: str,
        request_id: str,
    ) -> None:
        _authorize(auth, scope, "audit.export")
        job = self.get_export(auth=auth, scope=scope, job_id=job_id)
        # A process can die after persisting RUNNING but before acknowledging
        # its core outbox claim. A reclaimed envelope therefore resumes the
        # same job. The artifact store uses an immutable job-id key, making
        # repeated materialization safe and conflict-detecting.
        if job.status not in {"QUEUED", "RUNNING"}:
            return
        if job.status == "QUEUED":
            running = job.model_copy(update={"status": "RUNNING", "updated_at": _now(self._clock)})
            if not self._repository.save_export(running, expected_statuses=frozenset({"QUEUED"})):
                return
        else:
            running = job
        try:
            integrity = self._projection.integrity(
                auth=auth,
                organization_id=scope.organization_id,
                project_id=scope.project_id,
                region_code=scope.region_code,
                request_id=request_id,
            ).data
            if integrity.status != "PASSED":
                raise _ExportFailure(
                    "AUDIT_INTEGRITY_FAILED",
                    "The audit chain failed verification; no export was materialized.",
                )
            exported = 0
            pages = 0

            def chunks() -> Iterable[bytes]:
                nonlocal exported, pages, running
                for page in self._projection.iter_redacted_export_pages(
                    auth=auth,
                    organization_id=scope.organization_id,
                    project_id=scope.project_id,
                    region_code=scope.region_code,
                    occurred_from=job.occurred_from,
                    occurred_to=job.occurred_to,
                ):
                    latest = self._repository.get_export(scope, job_id)
                    if latest is None or latest.status == "CANCELLED":
                        raise _ExportCancelled
                    pages += 1
                    for event in page:
                        exported += 1
                        yield (
                            event.model_dump_json(by_alias=True, exclude_none=False) + "\n"
                        ).encode()
                    running = running.model_copy(
                        update={
                            "progress": AuditExportProgress(
                                exported_event_count=exported,
                                scanned_page_count=pages,
                            ),
                            "updated_at": _now(self._clock),
                        }
                    )
                    if not self._repository.save_export(
                        running, expected_statuses=frozenset({"RUNNING"})
                    ):
                        raise _ExportCancelled

            artifact = self._artifacts.store(job_id, chunks())
            completed = running.model_copy(
                update={
                    "status": "SUCCEEDED",
                    "progress": AuditExportProgress(
                        exported_event_count=exported,
                        scanned_page_count=pages,
                    ),
                    "artifact": artifact,
                    "updated_at": _now(self._clock),
                }
            )
            if self._repository.save_export(completed, expected_statuses=frozenset({"RUNNING"})):
                self._audit(
                    scope,
                    auth.subject_id,
                    request_id,
                    "audit.export.completed",
                    "AUDIT_EXPORT",
                    job_id,
                    {"event_count": exported, "artifact_sha256": artifact.sha256},
                    completed.updated_at,
                )
        except _ExportCancelled:
            return
        except Exception as exc:
            code = exc.code if isinstance(exc, _ExportFailure) else "AUDIT_EXPORT_FAILED"
            message = str(exc)[:512] if isinstance(exc, _ExportFailure) else "Audit export failed."
            failed = running.model_copy(
                update={
                    "status": "FAILED",
                    "error_code": code,
                    "error_message": message,
                    "updated_at": _now(self._clock),
                }
            )
            self._repository.save_export(failed, expected_statuses=frozenset({"RUNNING"}))

    def cancel_export(
        self, *, auth: AuthContext, scope: AuditScope, job_id: str, request_id: str
    ) -> AuditExportJob:
        job = self.get_export(auth=auth, scope=scope, job_id=job_id)
        if job.status not in {"QUEUED", "RUNNING"}:
            raise problem(
                status=409,
                code="AUDIT_EXPORT_CANCEL_NOT_ALLOWED",
                title="Audit export cannot be cancelled",
                detail="Only queued or running exports can be cancelled.",
            )
        now = _now(self._clock)
        cancelled = job.model_copy(update={"status": "CANCELLED", "updated_at": now})
        if not self._repository.save_export(
            cancelled, expected_statuses=frozenset({"QUEUED", "RUNNING"})
        ):
            raise problem(
                status=409,
                code="AUDIT_EXPORT_STATE_CHANGED",
                title="Audit export state changed",
                detail="Refresh the export before trying again.",
            )
        self._audit(
            scope,
            auth.subject_id,
            request_id,
            "audit.export.cancelled",
            "AUDIT_EXPORT",
            job_id,
            {},
            now,
        )
        return cancelled

    def retry_export(
        self, *, auth: AuthContext, scope: AuditScope, job_id: str, request_id: str
    ) -> AuditExportJob:
        job = self.get_export(auth=auth, scope=scope, job_id=job_id)
        if job.status not in {"FAILED", "CANCELLED"}:
            raise problem(
                status=409,
                code="AUDIT_EXPORT_RETRY_NOT_ALLOWED",
                title="Audit export cannot be retried",
                detail="Only failed or cancelled exports can be retried.",
            )
        now = _now(self._clock)
        queued = job.model_copy(
            update={
                "status": "QUEUED",
                "progress": AuditExportProgress(exported_event_count=0, scanned_page_count=0),
                "artifact": None,
                "error_code": None,
                "error_message": None,
                "updated_at": now,
            }
        )
        execution_event = DomainEventEnvelope(
            event_type=AuditExportOutboxHandler.EVENT_TYPE,
            aggregate_type="AUDIT_EXPORT",
            aggregate_id=queued.job_id,
            organization_id=scope.organization_id,
            project_id=scope.project_id,
            region_code=scope.region_code,
            occurred_at=now,
            trace_id=request_id,
            payload={"organization_id": scope.organization_id, "job_id": queued.job_id},
        )
        if not self._repository.requeue_export(
            queued,
            expected_statuses=frozenset({"FAILED", "CANCELLED"}),
            execution_event=execution_event,
        ):
            raise problem(
                status=409,
                code="AUDIT_EXPORT_STATE_CHANGED",
                title="Audit export state changed",
                detail="Refresh the export before trying again.",
            )
        self._audit(
            scope,
            auth.subject_id,
            request_id,
            "audit.export.retried",
            "AUDIT_EXPORT",
            job_id,
            {},
            now,
        )
        return queued

    def authorize_download(
        self,
        *,
        auth: AuthContext,
        scope: AuditScope,
        job_id: str,
        request_id: str,
    ) -> AuditExportDownloadAuthorization:
        job = self.get_export(auth=auth, scope=scope, job_id=job_id)
        if job.status != "SUCCEEDED" or job.artifact is None:
            raise problem(
                status=409,
                code="AUDIT_EXPORT_NOT_READY",
                title="Audit export is not ready",
                detail="Only a successful export can receive a download authorization.",
            )
        now = _now(self._clock)
        seconds = int(_DOWNLOAD_TTL.total_seconds())
        url = self._artifacts.authorize(job_id, job.artifact, seconds)
        self._audit(
            scope,
            auth.subject_id,
            request_id,
            "audit.export.download_authorized",
            "AUDIT_EXPORT",
            job_id,
            {"artifact_sha256": job.artifact.sha256},
            now,
        )
        return AuditExportDownloadAuthorization(
            job_id=job_id,
            download_url=url,
            expires_at=now + _DOWNLOAD_TTL,
            artifact=job.artifact,
        )

    def _default_policy(self, scope: AuditScope) -> AuditRetentionPolicy:
        return AuditRetentionPolicy(
            scope=scope,
            policy_version=0 + 1,
            standard_days=365,
            security_days=2555,
            etag=_policy_etag(scope, 0, 365, 2555),
            updated_by="system",
            updated_at=datetime(1970, 1, 1, tzinfo=timezone.utc),
        )

    def _audit(
        self,
        scope: AuditScope,
        actor_id: str,
        request_id: str,
        action: str,
        resource_type: str,
        resource_id: str,
        details: Mapping[str, object],
        occurred_at: datetime,
    ) -> None:
        self._repository.append_audit(
            scope=scope,
            actor_id=actor_id,
            request_id=request_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            details=details,
            occurred_at=occurred_at,
        )


class _ExportFailure(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class _ExportCancelled(RuntimeError):
    pass


def _time_window(start: datetime, end: datetime) -> tuple[datetime, datetime]:
    if start.tzinfo is None or end.tzinfo is None:
        raise problem(
            status=422,
            code="AUDIT_TIMEZONE_REQUIRED",
            title="Timezone-aware range required",
            detail="Audit governance times must include a UTC offset.",
        )
    normalized = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
    if normalized[0] >= normalized[1]:
        raise problem(
            status=422,
            code="AUDIT_TIME_RANGE_INVALID",
            title="Invalid audit time range",
            detail="The start time must be earlier than the end time.",
        )
    return normalized


def _etag_conflict(current: str) -> Exception:
    return problem(
        status=409,
        code="AUDIT_RETENTION_ETAG_MISMATCH",
        title="Audit retention policy changed",
        detail="Refresh the policy before updating it.",
        details={"current_etag": current},
    )


def _idempotency_conflict() -> Exception:
    return problem(
        status=409,
        code="IDEMPOTENCY_KEY_REUSED",
        title="Idempotency key reused",
        detail="The Idempotency-Key was already used for a different audit export.",
    )


def _is_precondition_failed(error: BaseException) -> bool:
    """Recognize S3 conditional-put failure without coupling to boto3 types."""
    response = getattr(error, "response", None)
    if not isinstance(response, Mapping):
        return False
    details = response.get("Error")
    if not isinstance(details, Mapping):
        return False
    return str(details.get("Code", "")) in {"PreconditionFailed", "412"}


def _not_found(code: str, title: str) -> Exception:
    return problem(
        status=404,
        code=code,
        title=title,
        detail="The resource is not visible in the selected scope.",
    )


class AuditExportOutboxHandler:
    """Durable worker entry point for a single exact-scope audit export."""

    EVENT_TYPE = "audit.export.requested.v1"

    def __init__(self, service: AuditGovernanceService) -> None:
        self._service = service

    def __call__(self, event: DomainEventEnvelope) -> None:
        if event.event_type != self.EVENT_TYPE or event.region_code is None:
            raise ValueError("audit export outbox event has an invalid scope")
        region_code = event.region_code
        organization_id = _required_outbox_payload(event, "organization_id")
        job_id = _required_outbox_payload(event, "job_id")
        if event.aggregate_id != job_id:
            raise ValueError("audit export outbox aggregate does not match job")
        scope = AuditScope(
            organization_id=organization_id,
            project_id=event.project_id,
            region_code=region_code,
        )
        worker = AuthContext(
            subject_id="audit-export-dispatcher",
            project_ids=frozenset({scope.project_id}),
            region_codes=frozenset({region_code}),
            service_identity=True,
            capabilities=frozenset({"audit.read", "audit.export"}),
            scope_pairs=frozenset({(scope.project_id, region_code)}),
            organization_ids=frozenset({scope.organization_id}),
            organization_scope_triples=frozenset(
                {(scope.organization_id, scope.project_id, region_code)}
            ),
            organization_scoped_capabilities=frozenset(
                {
                    (scope.organization_id, scope.project_id, "audit.read"),
                    (scope.organization_id, scope.project_id, "audit.export"),
                }
            ),
        )
        self._service.run_export(
            auth=worker,
            scope=scope,
            job_id=job_id,
            request_id=event.trace_id or event.event_id,
        )


def _required_outbox_payload(event: DomainEventEnvelope, name: str) -> str:
    value = event.payload.get(name)
    if not isinstance(value, str) or not value:
        raise ValueError(f"audit export outbox event is missing {name}")
    return value


from .internal.governance_postgres import (
    PostgresAuditGovernanceRepository as PostgresAuditGovernanceRepository,
)
from .internal.governance_stores import (
    InMemoryAuditArtifactStore as InMemoryAuditArtifactStore,
)
from .internal.governance_stores import (
    InMemoryAuditGovernanceRepository as InMemoryAuditGovernanceRepository,
)
from .internal.governance_stores import (
    S3AuditArtifactStore as S3AuditArtifactStore,
)
