"""Rebuildable, append-only catalog for authenticated platform backups."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from threading import RLock

from .internal.backup_catalog_models import (
    _SAFE_IDENTIFIER,
    _audit_event,
    _create_status_facts,
    _decode_cursor,
    _encode_cursor,
    _entry_from_verified,
    _entry_identity,
    _list_item,
    _record,
    _status_fact_from_verified,
    _utc_now,
    _verification_audit_event,
    _VerificationFactLike,
    _VerifiedManifestLike,
)
from .internal.backup_catalog_models import (
    BackupCatalogAuditContext as BackupCatalogAuditContext,
)
from .internal.backup_catalog_models import (
    BackupCatalogAuditEvent as BackupCatalogAuditEvent,
)
from .internal.backup_catalog_models import (
    BackupCatalogEntry as BackupCatalogEntry,
)
from .internal.backup_catalog_models import (
    BackupCatalogError as BackupCatalogError,
)
from .internal.backup_catalog_models import (
    BackupCatalogListItem as BackupCatalogListItem,
)
from .internal.backup_catalog_models import (
    BackupCatalogPage as BackupCatalogPage,
)
from .internal.backup_catalog_models import (
    BackupCatalogRecord as BackupCatalogRecord,
)
from .internal.backup_catalog_models import (
    BackupCatalogRepository as BackupCatalogRepository,
)
from .internal.backup_catalog_models import (
    BackupCatalogStatusFact as BackupCatalogStatusFact,
)
from .internal.backup_catalog_models import (
    CatalogSourceKind as CatalogSourceKind,
)
from .internal.backup_catalog_models import (
    CatalogStatus as CatalogStatus,
)
from .internal.backup_catalog_models import (
    LogicalRepositoryUri as LogicalRepositoryUri,
)
from .internal.backup_catalog_models import (
    SafeActor as SafeActor,
)
from .internal.backup_catalog_models import (
    SafeIdentifier as SafeIdentifier,
)
from .internal.backup_catalog_models import (
    Sha256 as Sha256,
)
from .internal.backup_catalog_postgres import (
    DbApiConnection as DbApiConnection,
)
from .internal.backup_catalog_postgres import (
    DbApiCursor as DbApiCursor,
)
from .internal.backup_catalog_postgres import (
    PostgresBackupCatalogRepository as PostgresBackupCatalogRepository,
)


class InMemoryBackupCatalogRepository:
    """Deterministic catalog adapter for contract and idempotency tests."""

    def __init__(self, *, clock: Callable[[], datetime] = _utc_now) -> None:
        self._clock = clock
        self._entries: dict[str, BackupCatalogEntry] = {}
        self._facts: dict[str, list[BackupCatalogStatusFact]] = {}
        self._lock = RLock()
        self.platform_audit_events: list[BackupCatalogAuditEvent] = []

    def import_created_manifest(
        self,
        verified: _VerifiedManifestLike,
        *,
        creation_operation_id: str,
        verification_fact: _VerificationFactLike,
        audit: BackupCatalogAuditContext,
    ) -> BackupCatalogRecord:
        with self._lock:
            candidate = _entry_from_verified(verified, cataloged_at=self._clock())
            existing = self._entries.get(candidate.backup_id)
            if existing is not None and _entry_identity(existing) != _entry_identity(candidate):
                raise BackupCatalogError(
                    "BACKUP_CATALOG_IDENTITY_CONFLICT",
                    "the backup ID is already bound to different immutable manifest facts",
                )
            if existing is None:
                self._entries[candidate.backup_id] = candidate
                existing = candidate
            facts = self._facts.setdefault(candidate.backup_id, [])
            expected = _create_status_facts(
                verified,
                verification_fact,
                creation_operation_id=creation_operation_id,
                audit=audit,
                first_status_event_id=1,
            )
            if facts:
                if len(facts) < 3 or facts[:3] != list(expected):
                    raise BackupCatalogError(
                        "BACKUP_CATALOG_OPERATION_CONFLICT",
                        "the backup creation operations are bound to different catalog facts",
                    )
                return _record(existing, facts)
            facts.extend(expected)
            self.platform_audit_events.append(
                _audit_event(
                    verified,
                    audit=audit,
                    action="platform.backup.catalog.created",
                )
            )
            return _record(existing, facts)

    def import_rebuilt_manifest(
        self,
        verified: _VerifiedManifestLike,
        *,
        verification_fact: _VerificationFactLike,
        audit: BackupCatalogAuditContext,
    ) -> BackupCatalogRecord:
        with self._lock:
            candidate = _entry_from_verified(verified, cataloged_at=self._clock())
            existing = self._entries.get(candidate.backup_id)
            if existing is not None and _entry_identity(existing) != _entry_identity(candidate):
                raise BackupCatalogError(
                    "BACKUP_CATALOG_IDENTITY_CONFLICT",
                    "the backup ID is already bound to different immutable manifest facts",
                )
            if existing is None:
                self._entries[candidate.backup_id] = candidate
                existing = candidate

            facts = self._facts.setdefault(candidate.backup_id, [])
            matching = next(
                (fact for fact in facts if fact.operation_id == verification_fact.operation_id),
                None,
            )
            candidate_fact = _status_fact_from_verified(
                verified,
                verification_fact,
                audit=audit,
                status_event_id=len(facts) + 1,
            )
            if matching is not None:
                if matching.model_dump(exclude={"status_event_id"}) != candidate_fact.model_dump(
                    exclude={"status_event_id"}
                ):
                    raise BackupCatalogError(
                        "BACKUP_CATALOG_OPERATION_CONFLICT",
                        "the verification operation is already bound to different catalog facts",
                    )
                return _record(existing, facts)

            if facts and facts[-1].status == candidate_fact.status:
                raise BackupCatalogError(
                    "BACKUP_CATALOG_TRANSITION_INVALID",
                    "the catalog status cannot be appended twice",
                )
            if facts and facts[-1].status == "RESTORE_VERIFIED":
                raise BackupCatalogError(
                    "BACKUP_CATALOG_TRANSITION_INVALID",
                    "a restored manifest cannot replace immutable catalog identity",
                )
            facts.append(candidate_fact)
            self.platform_audit_events.append(_audit_event(verified, audit=audit))
            return _record(existing, facts)

    def get(self, backup_id: str) -> BackupCatalogRecord | None:
        with self._lock:
            entry = self._entries.get(backup_id)
            if entry is None:
                return None
            return _record(entry, self._facts[backup_id])

    def list_page(
        self,
        *,
        source_environment_id: str,
        status: CatalogStatus | None,
        cursor: str | None,
        limit: int,
    ) -> BackupCatalogPage:
        boundary = _decode_cursor(cursor)
        with self._lock:
            items = [
                _list_item(_record(entry, self._facts[backup_id]))
                for backup_id, entry in self._entries.items()
                if entry.source_environment_id == source_environment_id
            ]
        items = [item for item in items if status is None or item.status == status]
        items.sort(key=lambda item: (item.backup_completed_at, item.backup_id), reverse=True)
        if boundary is not None:
            items = [
                item for item in items if (item.backup_completed_at, item.backup_id) < boundary
            ]
        selected = tuple(items[: limit + 1])
        page_items = selected[:limit]
        next_cursor = (
            _encode_cursor(page_items[-1]) if len(selected) > limit and page_items else None
        )
        return BackupCatalogPage(
            observed_at=self._clock(),
            count=len(page_items),
            items=page_items,
            next_cursor=next_cursor,
        )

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
    ) -> BackupCatalogRecord:
        if (
            _SAFE_IDENTIFIER.fullmatch(operation_id) is None
            or not verifier_identity
            or len(verifier_identity) > 255
        ):
            raise BackupCatalogError(
                "BACKUP_CATALOG_VERIFICATION_INVALID",
                "the catalog verification fact is invalid",
            )
        with self._lock:
            entry = self._entries.get(backup_id)
            if entry is None:
                raise BackupCatalogError(
                    "BACKUP_CATALOG_NOT_FOUND", "the backup catalog entry was not found"
                )
            facts = self._facts[backup_id]
            candidate = BackupCatalogStatusFact(
                status_event_id=len(facts) + 1,
                backup_id=backup_id,
                status="INTEGRITY_VERIFIED",
                source_kind="VERIFY",
                operation_id=operation_id,
                evidence_uri=evidence_uri,
                evidence_sha256=evidence_sha256,
                failure_code=None,
                recorded_by=verifier_identity,
                request_id=audit.request_id,
                occurred_at=verified_at,
            )
            matching = next((fact for fact in facts if fact.operation_id == operation_id), None)
            if matching is not None:
                if matching.model_dump(exclude={"status_event_id"}) != candidate.model_dump(
                    exclude={"status_event_id"}
                ):
                    raise BackupCatalogError(
                        "BACKUP_CATALOG_OPERATION_CONFLICT",
                        "the verification operation is bound to different catalog facts",
                    )
                return _record(entry, facts)
            if facts[-1].status not in {"CREATED", "INTEGRITY_VERIFIED"}:
                raise BackupCatalogError(
                    "BACKUP_CATALOG_TRANSITION_INVALID",
                    "the current backup state cannot accept integrity verification",
                )
            facts.append(candidate)
            record = _record(entry, facts)
            self.platform_audit_events.append(_verification_audit_event(record, audit=audit))
            return record
