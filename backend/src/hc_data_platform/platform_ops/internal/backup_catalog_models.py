"""Models, protocols, cursor codecs, and helpers for the backup catalog."""

from __future__ import annotations

import base64
import binascii
import json
import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Annotated, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class _RepositoryRefLike(Protocol):
    @property
    def repository_id(self) -> str: ...


class _SignatureLike(Protocol):
    @property
    def public_key_sha256(self) -> str: ...


class _ReleaseLike(Protocol):
    @property
    def release_manifest_sha256(self) -> str: ...
    @property
    def migration_manifest_sha256(self) -> str: ...


class _VerificationFactLike(Protocol):
    @property
    def kind(self) -> str: ...
    @property
    def operation_id(self) -> str: ...
    @property
    def verified_at(self) -> datetime: ...
    @property
    def evidence_artifacts(self) -> Sequence[str]: ...


class _ManifestLike(Protocol):
    @property
    def backup_id(self) -> str: ...
    @property
    def format_version(self) -> Literal["hc-platform-backup/v1"]: ...
    @property
    def mode(self) -> Literal["portable", "snapshot"]: ...
    @property
    def status(self) -> CatalogStatus: ...
    @property
    def source_platform_id(self) -> str: ...
    @property
    def source_environment_id(self) -> str: ...
    @property
    def backup_repository(self) -> _RepositoryRefLike: ...
    @property
    def signature(self) -> _SignatureLike: ...
    @property
    def release(self) -> _ReleaseLike: ...
    @property
    def created_at(self) -> datetime: ...
    @property
    def completed_at(self) -> datetime: ...


class _VerifiedManifestLike(Protocol):
    @property
    def manifest(self) -> _ManifestLike: ...
    @property
    def manifest_sha256(self) -> str: ...
    @property
    def signature_sha256(self) -> str: ...

CatalogStatus = Literal[
    "CREATING",
    "CREATED",
    "INTEGRITY_VERIFIED",
    "RESTORE_VERIFIED",
    "FAILED",
    "CORRUPT",
    "EXPIRED",
]
CatalogSourceKind = Literal["CREATE", "REBUILD", "VERIFY", "RESTORE", "LIFECYCLE"]
SafeIdentifier = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=128,
        pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}$",
    ),
]
SafeActor = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=255),
]
LogicalRepositoryUri = Annotated[
    str,
    StringConstraints(
        pattern=(
            r"^backup-repository://[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}/"
            r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}/[a-zA-Z0-9._/-]+$"
        )
    ),
]


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class BackupCatalogEntry(_StrictModel):
    backup_id: SafeIdentifier
    format_version: Literal["hc-platform-backup/v1"]
    mode: Literal["portable", "snapshot"]
    source_platform_id: SafeIdentifier
    source_environment_id: SafeIdentifier
    repository_id: SafeIdentifier
    manifest_uri: LogicalRepositoryUri
    manifest_sha256: Sha256
    signature_sha256: Sha256
    signer_public_key_sha256: Sha256
    release_manifest_sha256: Sha256
    migration_manifest_sha256: Sha256
    backup_created_at: datetime
    backup_completed_at: datetime
    cataloged_at: datetime


class BackupCatalogStatusFact(_StrictModel):
    status_event_id: int = Field(gt=0)
    backup_id: SafeIdentifier
    status: CatalogStatus
    source_kind: CatalogSourceKind
    operation_id: SafeIdentifier
    evidence_uri: LogicalRepositoryUri | None
    evidence_sha256: Sha256 | None
    failure_code: str | None
    recorded_by: SafeActor
    request_id: SafeActor
    occurred_at: datetime


class BackupCatalogRecord(_StrictModel):
    entry: BackupCatalogEntry
    current_status: CatalogStatus
    status_facts: tuple[BackupCatalogStatusFact, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def current_status_matches_latest_fact(self) -> BackupCatalogRecord:
        if self.current_status != self.status_facts[-1].status:
            raise ValueError("current catalog status must match the latest append-only fact")
        if any(fact.backup_id != self.entry.backup_id for fact in self.status_facts):
            raise ValueError("catalog status facts must belong to the entry")
        return self


class BackupCatalogListItem(_StrictModel):
    """Redacted immutable catalog projection safe for the online API."""

    backup_id: SafeIdentifier
    format_version: Literal["hc-platform-backup/v1"]
    mode: Literal["portable", "snapshot"]
    status: CatalogStatus
    source_environment_id: SafeIdentifier
    repository_id: SafeIdentifier
    release_manifest_sha256: Sha256
    backup_created_at: datetime
    backup_completed_at: datetime
    status_occurred_at: datetime


class BackupCatalogPage(_StrictModel):
    format_version: Literal["hc-platform-backup-catalog-page/v1"] = (
        "hc-platform-backup-catalog-page/v1"
    )
    observed_at: datetime
    count: int = Field(ge=0)
    items: tuple[BackupCatalogListItem, ...]
    next_cursor: str | None = Field(default=None, max_length=1024)

    @model_validator(mode="after")
    def require_page_count(self) -> BackupCatalogPage:
        if self.count != len(self.items):
            raise ValueError("backup catalog page count differs from its item count")
        return self


class BackupCatalogAuditContext(_StrictModel):
    actor_id: SafeActor
    request_id: SafeActor


class BackupCatalogAuditEvent(_StrictModel):
    actor_id: SafeActor
    request_id: SafeActor
    action: Literal[
        "platform.backup.catalog.created",
        "platform.backup.catalog.rebuilt",
        "platform.backup.catalog.verified",
    ]
    resource_type: Literal["platform_backup"] = "platform_backup"
    resource_id: SafeIdentifier
    outcome: Literal["SUCCEEDED"] = "SUCCEEDED"
    safe_details: Mapping[str, object]


class BackupCatalogError(ValueError):
    """Stable fail-closed catalog error without repository or key details."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")


class BackupCatalogRepository(Protocol):
    def import_created_manifest(
        self,
        verified: _VerifiedManifestLike,
        *,
        creation_operation_id: str,
        verification_fact: _VerificationFactLike,
        audit: BackupCatalogAuditContext,
    ) -> BackupCatalogRecord: ...

    def import_rebuilt_manifest(
        self,
        verified: _VerifiedManifestLike,
        *,
        verification_fact: _VerificationFactLike,
        audit: BackupCatalogAuditContext,
    ) -> BackupCatalogRecord: ...

    def get(self, backup_id: str) -> BackupCatalogRecord | None: ...

    def list_page(
        self,
        *,
        source_environment_id: str,
        status: CatalogStatus | None,
        cursor: str | None,
        limit: int,
    ) -> BackupCatalogPage: ...

    def append_integrity_verification(
        self,
        backup_id: str,
        *,
        operation_id: str,
        evidence_uri: str,
        evidence_sha256: str,
        verifier_identity: str,
        verified_at: datetime,
        audit: BackupCatalogAuditContext,
    ) -> BackupCatalogRecord: ...


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


_SAFE_IDENTIFIER = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}$")


def _created_operation_id(operation_id: str) -> str:
    candidate = f"{operation_id}:created"
    if _SAFE_IDENTIFIER.fullmatch(operation_id) is None or len(candidate) > 128:
        raise BackupCatalogError(
            "BACKUP_CATALOG_OPERATION_INVALID",
            "the backup creation operation identifier is invalid",
        )
    return candidate


def _encode_cursor(item: BackupCatalogListItem) -> str:
    payload = json.dumps(
        {
            "backup_completed_at": item.backup_completed_at.isoformat(),
            "backup_id": item.backup_id,
        },
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("ascii")
    return base64.urlsafe_b64encode(payload).rstrip(b"=").decode("ascii")


def _decode_cursor(cursor: str | None) -> tuple[datetime, str] | None:
    if cursor is None:
        return None
    if not cursor or len(cursor) > 1024 or re.fullmatch(r"[A-Za-z0-9_-]+", cursor) is None:
        raise BackupCatalogError("BACKUP_CATALOG_CURSOR_INVALID", "the catalog cursor is invalid")
    try:
        padding = "=" * (-len(cursor) % 4)
        raw = base64.b64decode(cursor + padding, altchars=b"-_", validate=True)
        value = json.loads(raw)
        if not isinstance(value, dict) or set(value) != {"backup_completed_at", "backup_id"}:
            raise ValueError("cursor shape differs")
        completed_at = datetime.fromisoformat(value["backup_completed_at"])
        backup_id = value["backup_id"]
    except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
        raise BackupCatalogError(
            "BACKUP_CATALOG_CURSOR_INVALID", "the catalog cursor is invalid"
        ) from exc
    if (
        completed_at.tzinfo is None
        or completed_at.utcoffset() != timezone.utc.utcoffset(completed_at)
        or not isinstance(backup_id, str)
        or _SAFE_IDENTIFIER.fullmatch(backup_id) is None
    ):
        raise BackupCatalogError("BACKUP_CATALOG_CURSOR_INVALID", "the catalog cursor is invalid")
    return completed_at, backup_id


def _manifest_uri(manifest: _ManifestLike) -> str:
    return (
        f"backup-repository://{manifest.backup_repository.repository_id}/"
        f"{manifest.backup_id}/manifest.json"
    )


def _evidence_uri(manifest: _ManifestLike, fact: _VerificationFactLike) -> str:
    evidence_path = sorted(fact.evidence_artifacts)[0]
    return (
        f"backup-repository://{manifest.backup_repository.repository_id}/"
        f"{manifest.backup_id}/{evidence_path}"
    )


def _entry_identity(entry: BackupCatalogEntry) -> dict[str, object]:
    return entry.model_dump(exclude={"cataloged_at"})


def _record(
    entry: BackupCatalogEntry, facts: Sequence[BackupCatalogStatusFact]
) -> BackupCatalogRecord:
    ordered = tuple(sorted(facts, key=lambda fact: fact.status_event_id))
    return BackupCatalogRecord(
        entry=entry,
        current_status=ordered[-1].status,
        status_facts=ordered,
    )


def _entry_from_verified(
    verified: _VerifiedManifestLike,
    *,
    cataloged_at: datetime,
) -> BackupCatalogEntry:
    manifest = verified.manifest
    return BackupCatalogEntry(
        backup_id=manifest.backup_id,
        format_version=manifest.format_version,
        mode=manifest.mode,
        source_platform_id=manifest.source_platform_id,
        source_environment_id=manifest.source_environment_id,
        repository_id=manifest.backup_repository.repository_id,
        manifest_uri=_manifest_uri(manifest),
        manifest_sha256=verified.manifest_sha256,
        signature_sha256=verified.signature_sha256,
        signer_public_key_sha256=manifest.signature.public_key_sha256,
        release_manifest_sha256=manifest.release.release_manifest_sha256,
        migration_manifest_sha256=manifest.release.migration_manifest_sha256,
        backup_created_at=manifest.created_at,
        backup_completed_at=manifest.completed_at,
        cataloged_at=cataloged_at,
    )


def _status_fact_from_verified(
    verified: _VerifiedManifestLike,
    verification_fact: _VerificationFactLike,
    *,
    audit: BackupCatalogAuditContext,
    status_event_id: int,
) -> BackupCatalogStatusFact:
    manifest = verified.manifest
    return BackupCatalogStatusFact(
        status_event_id=status_event_id,
        backup_id=manifest.backup_id,
        status=manifest.status,
        source_kind="REBUILD",
        operation_id=verification_fact.operation_id,
        evidence_uri=_evidence_uri(manifest, verification_fact),
        evidence_sha256=verified.manifest_sha256,
        failure_code=None,
        recorded_by=audit.actor_id,
        request_id=audit.request_id,
        occurred_at=verification_fact.verified_at,
    )


def _create_status_facts(
    verified: _VerifiedManifestLike,
    verification_fact: _VerificationFactLike,
    *,
    creation_operation_id: str,
    audit: BackupCatalogAuditContext,
    first_status_event_id: int,
) -> tuple[BackupCatalogStatusFact, BackupCatalogStatusFact, BackupCatalogStatusFact]:
    manifest = verified.manifest
    if manifest.status != "INTEGRITY_VERIFIED" or verification_fact.kind != "integrity":
        raise BackupCatalogError(
            "BACKUP_CATALOG_CREATE_STATUS_INVALID",
            "a create flow may import only an integrity-verified manifest",
        )
    created_operation_id = _created_operation_id(creation_operation_id)
    evidence_uri = _evidence_uri(manifest, verification_fact)
    common = {
        "backup_id": manifest.backup_id,
        "recorded_by": audit.actor_id,
        "request_id": audit.request_id,
    }
    return (
        BackupCatalogStatusFact(
            status_event_id=first_status_event_id,
            status="CREATING",
            source_kind="CREATE",
            operation_id=creation_operation_id,
            evidence_uri=None,
            evidence_sha256=None,
            failure_code=None,
            occurred_at=manifest.created_at,
            **common,
        ),
        BackupCatalogStatusFact(
            status_event_id=first_status_event_id + 1,
            status="CREATED",
            source_kind="CREATE",
            operation_id=created_operation_id,
            evidence_uri=None,
            evidence_sha256=None,
            failure_code=None,
            occurred_at=manifest.completed_at,
            **common,
        ),
        BackupCatalogStatusFact(
            status_event_id=first_status_event_id + 2,
            status="INTEGRITY_VERIFIED",
            source_kind="VERIFY",
            operation_id=verification_fact.operation_id,
            evidence_uri=evidence_uri,
            evidence_sha256=verified.manifest_sha256,
            failure_code=None,
            occurred_at=verification_fact.verified_at,
            **common,
        ),
    )


def _list_item(record: BackupCatalogRecord) -> BackupCatalogListItem:
    entry = record.entry
    latest = record.status_facts[-1]
    return BackupCatalogListItem(
        backup_id=entry.backup_id,
        format_version=entry.format_version,
        mode=entry.mode,
        status=record.current_status,
        source_environment_id=entry.source_environment_id,
        repository_id=entry.repository_id,
        release_manifest_sha256=entry.release_manifest_sha256,
        backup_created_at=entry.backup_created_at,
        backup_completed_at=entry.backup_completed_at,
        status_occurred_at=latest.occurred_at,
    )


def _audit_event(
    verified: _VerifiedManifestLike,
    *,
    audit: BackupCatalogAuditContext,
    action: Literal[
        "platform.backup.catalog.created",
        "platform.backup.catalog.rebuilt",
        "platform.backup.catalog.verified",
    ] = "platform.backup.catalog.rebuilt",
) -> BackupCatalogAuditEvent:
    manifest = verified.manifest
    return BackupCatalogAuditEvent(
        actor_id=audit.actor_id,
        request_id=audit.request_id,
        action=action,
        resource_id=manifest.backup_id,
        safe_details={
            "format_version": manifest.format_version,
            "repository_id": manifest.backup_repository.repository_id,
            "source_environment_id": manifest.source_environment_id,
            "status": manifest.status,
        },
    )


def _verification_audit_event(
    record: BackupCatalogRecord,
    *,
    audit: BackupCatalogAuditContext,
) -> BackupCatalogAuditEvent:
    return BackupCatalogAuditEvent(
        actor_id=audit.actor_id,
        request_id=audit.request_id,
        action="platform.backup.catalog.verified",
        resource_id=record.entry.backup_id,
        safe_details={
            "format_version": record.entry.format_version,
            "repository_id": record.entry.repository_id,
            "source_environment_id": record.entry.source_environment_id,
            "status": "INTEGRITY_VERIFIED",
        },
    )
