"""In-memory and S3 artifact/governance store adapters for P19 audit governance."""

from __future__ import annotations

import hashlib
import tempfile
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timedelta
from threading import RLock
from typing import Any, cast
from urllib.parse import quote

from hc_data_platform.core.errors import problem
from hc_data_platform.core.events import DomainEventEnvelope

from ..models import (
    AuditExportArtifact,
    AuditExportJob,
    AuditLegalHold,
    AuditRetentionPolicy,
    AuditScope,
)

Clock = Callable[[], datetime]
_EXPORT_WINDOW = timedelta(days=3660)
_DOWNLOAD_TTL = timedelta(minutes=15)
def _region(value: str | None) -> str:
    return value or ""


def _policy_etag(scope: AuditScope, version: int, standard: int, security: int) -> str:
    value = (
        f"{scope.organization_id}:{scope.project_id}:{scope.region_code}:"
        f"{version}:{standard}:{security}"
    )
    return f'"audit-retention:{hashlib.sha256(value.encode()).hexdigest()[:32]}"'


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


class InMemoryAuditArtifactStore:
    def __init__(self) -> None:
        self.artifacts: dict[str, bytes] = {}

    def store(self, job_id: str, chunks: Iterable[bytes]) -> AuditExportArtifact:
        content = b"".join(chunks)
        existing = self.artifacts.get(job_id)
        if existing is not None and existing != content:
            raise problem(
                status=409,
                code="AUDIT_EXPORT_ARTIFACT_IMMUTABLE",
                title="Audit export artifact is immutable",
                detail="The export job already owns different artifact bytes.",
            )
        self.artifacts[job_id] = content
        return AuditExportArtifact(
            sha256=hashlib.sha256(content).hexdigest(),
            size_bytes=str(len(content)),
        )

    def authorize(
        self,
        job_id: str,
        artifact: AuditExportArtifact,
        expires_seconds: int,
    ) -> str:
        content = self.artifacts.get(job_id)
        if content is None or hashlib.sha256(content).hexdigest() != artifact.sha256:
            raise problem(
                status=409,
                code="AUDIT_EXPORT_ARTIFACT_INTEGRITY_FAILED",
                title="Audit export artifact integrity failed",
                detail="The stored export does not match its immutable digest.",
            )
        return f"memory://audit-exports/{quote(job_id, safe='')}?ttl={expires_seconds}"


class S3AuditArtifactStore:
    """Bounded-memory JSONL storage with fresh, browser-safe GET authorization."""

    def __init__(
        self,
        client: Any,
        bucket: str,
        *,
        prefix: str = "audit-exports",
        presign_client: Any | None = None,
    ) -> None:
        self._client = client
        self._presign = presign_client or client
        self._bucket = bucket
        self._prefix = prefix.strip("/")

    def _key(self, job_id: str) -> str:
        return f"{self._prefix}/{quote(job_id, safe='')}/events.jsonl"

    def store(self, job_id: str, chunks: Iterable[bytes]) -> AuditExportArtifact:
        digest = hashlib.sha256()
        size = 0
        with tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024) as stream:
            for chunk in chunks:
                digest.update(chunk)
                size += len(chunk)
                stream.write(chunk)
            stream.seek(0)
            artifact = AuditExportArtifact(sha256=digest.hexdigest(), size_bytes=str(size))
            try:
                self._client.put_object(
                    Bucket=self._bucket,
                    Key=self._key(job_id),
                    Body=stream,
                    ContentType="application/x-ndjson",
                    Metadata={"sha256": artifact.sha256},
                    IfNoneMatch="*",
                )
            except Exception as exc:
                if not _is_precondition_failed(exc):
                    raise
                head = self._client.head_object(Bucket=self._bucket, Key=self._key(job_id))
                metadata = {
                    str(key).lower(): str(value)
                    for key, value in cast(
                        Mapping[object, object], head.get("Metadata", {})
                    ).items()
                }
                if (
                    metadata.get("sha256") != artifact.sha256
                    or str(head.get("ContentLength")) != artifact.size_bytes
                ):
                    raise problem(
                        status=409,
                        code="AUDIT_EXPORT_ARTIFACT_IMMUTABLE",
                        title="Audit export artifact is immutable",
                        detail="The export job already owns different artifact bytes.",
                    ) from exc
        return artifact

    def authorize(
        self,
        job_id: str,
        artifact: AuditExportArtifact,
        expires_seconds: int,
    ) -> str:
        head = self._client.head_object(Bucket=self._bucket, Key=self._key(job_id))
        metadata = {
            str(key).lower(): str(value)
            for key, value in cast(Mapping[object, object], head.get("Metadata", {})).items()
        }
        if (
            metadata.get("sha256") != artifact.sha256
            or str(head.get("ContentLength")) != artifact.size_bytes
        ):
            raise problem(
                status=409,
                code="AUDIT_EXPORT_ARTIFACT_INTEGRITY_FAILED",
                title="Audit export artifact integrity failed",
                detail="The stored export does not match its immutable digest and size.",
            )
        return str(
            self._presign.generate_presigned_url(
                "get_object",
                Params={
                    "Bucket": self._bucket,
                    "Key": self._key(job_id),
                    "ResponseContentType": "application/x-ndjson",
                    "ResponseContentDisposition": f'attachment; filename="audit-{job_id}.jsonl"',
                    "ResponseCacheControl": "no-store",
                },
                ExpiresIn=expires_seconds,
                HttpMethod="GET",
            )
        )


class InMemoryAuditGovernanceRepository:
    def __init__(self) -> None:
        self._policies: dict[tuple[str, str, str], AuditRetentionPolicy] = {}
        self._holds: dict[str, AuditLegalHold] = {}
        self._exports: dict[str, AuditExportJob] = {}
        self._receipts: dict[tuple[str, str, str, str], tuple[str, str]] = {}
        self.execution_events: list[DomainEventEnvelope] = []
        self.audit_events: list[dict[str, object]] = []
        self._lock = RLock()

    @staticmethod
    def _scope_key(scope: AuditScope) -> tuple[str, str, str]:
        return scope.organization_id, scope.project_id, _region(scope.region_code)

    def get_policy(self, scope: AuditScope) -> AuditRetentionPolicy | None:
        with self._lock:
            return self._policies.get(self._scope_key(scope))

    def put_policy(self, policy: AuditRetentionPolicy, *, if_match: str) -> AuditRetentionPolicy:
        with self._lock:
            current = self._policies.get(self._scope_key(policy.scope))
            expected = current.etag if current else _policy_etag(policy.scope, 0, 365, 2555)
            if if_match != expected:
                raise _etag_conflict(expected)
            self._policies[self._scope_key(policy.scope)] = policy
            return policy

    def list_holds(self, scope: AuditScope) -> tuple[AuditLegalHold, ...]:
        with self._lock:
            return tuple(
                sorted(
                    (hold for hold in self._holds.values() if hold.scope == scope),
                    key=lambda hold: (hold.created_at, hold.hold_id),
                    reverse=True,
                )
            )

    def create_hold(self, hold: AuditLegalHold) -> AuditLegalHold:
        with self._lock:
            self._holds[hold.hold_id] = hold
            return hold

    def release_hold(
        self,
        scope: AuditScope,
        hold_id: str,
        *,
        actor_id: str,
        released_at: datetime,
    ) -> AuditLegalHold | None:
        with self._lock:
            hold = self._holds.get(hold_id)
            if hold is None or hold.scope != scope:
                return None
            if hold.status == "RELEASED":
                return hold
            released = hold.model_copy(
                update={
                    "status": "RELEASED",
                    "released_by": actor_id,
                    "released_at": released_at,
                }
            )
            self._holds[hold_id] = released
            return released

    def create_export(
        self,
        job: AuditExportJob,
        *,
        idempotency_key: str,
        request_fingerprint: str,
        execution_event: DomainEventEnvelope,
    ) -> tuple[AuditExportJob, bool]:
        receipt_key = (*self._scope_key(job.scope), idempotency_key)
        with self._lock:
            receipt = self._receipts.get(receipt_key)
            if receipt is not None:
                fingerprint, job_id = receipt
                if fingerprint != request_fingerprint:
                    raise _idempotency_conflict()
                return self._exports[job_id], False
            self._exports[job.job_id] = job
            self._receipts[receipt_key] = (request_fingerprint, job.job_id)
            self.execution_events.append(execution_event)
            return job, True

    def get_export(self, scope: AuditScope, job_id: str) -> AuditExportJob | None:
        with self._lock:
            job = self._exports.get(job_id)
            return job if job is not None and job.scope == scope else None

    def save_export(
        self,
        job: AuditExportJob,
        *,
        expected_statuses: frozenset[str],
    ) -> bool:
        with self._lock:
            current = self._exports.get(job.job_id)
            if current is None or current.status not in expected_statuses:
                return False
            self._exports[job.job_id] = job
            return True

    def requeue_export(
        self,
        job: AuditExportJob,
        *,
        expected_statuses: frozenset[str],
        execution_event: DomainEventEnvelope,
    ) -> bool:
        with self._lock:
            current = self._exports.get(job.job_id)
            if current is None or current.status not in expected_statuses:
                return False
            self._exports[job.job_id] = job
            self.execution_events.append(execution_event)
            return True

    def append_audit(self, **event: Any) -> None:
        with self._lock:
            self.audit_events.append(dict(event))
