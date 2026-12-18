"""Rebuildable, append-only catalog for authenticated platform backups."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import datetime

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from hc_backup.contracts import (
    BackupManifestV1,
    Sha256,
    VerificationFactV1,
    VerifiedManifestV1,
    parse_signature_envelope,
    verify_signed_manifest,
)
from hc_backup.repository import BackupManifestRepository
from hc_data_platform.platform_ops.backup_catalog import (
    BackupCatalogAuditContext as BackupCatalogAuditContext,
)
from hc_data_platform.platform_ops.backup_catalog import (
    BackupCatalogAuditEvent as BackupCatalogAuditEvent,
)
from hc_data_platform.platform_ops.backup_catalog import (
    BackupCatalogEntry as BackupCatalogEntry,
)
from hc_data_platform.platform_ops.backup_catalog import (
    BackupCatalogError as BackupCatalogError,
)
from hc_data_platform.platform_ops.backup_catalog import (
    BackupCatalogListItem as BackupCatalogListItem,
)
from hc_data_platform.platform_ops.backup_catalog import (
    BackupCatalogPage as BackupCatalogPage,
)
from hc_data_platform.platform_ops.backup_catalog import (
    BackupCatalogRecord as BackupCatalogRecord,
)
from hc_data_platform.platform_ops.backup_catalog import (
    BackupCatalogRepository as BackupCatalogRepository,
)
from hc_data_platform.platform_ops.backup_catalog import (
    BackupCatalogStatusFact as BackupCatalogStatusFact,
)
from hc_data_platform.platform_ops.backup_catalog import (
    CatalogSourceKind as CatalogSourceKind,
)
from hc_data_platform.platform_ops.backup_catalog import (
    CatalogStatus as CatalogStatus,
)
from hc_data_platform.platform_ops.backup_catalog import (
    DbApiConnection as DbApiConnection,
)
from hc_data_platform.platform_ops.backup_catalog import (
    DbApiCursor as DbApiCursor,
)
from hc_data_platform.platform_ops.backup_catalog import (
    InMemoryBackupCatalogRepository as InMemoryBackupCatalogRepository,
)
from hc_data_platform.platform_ops.backup_catalog import (
    LogicalRepositoryUri as LogicalRepositoryUri,
)
from hc_data_platform.platform_ops.backup_catalog import (
    PostgresBackupCatalogRepository as PostgresBackupCatalogRepository,
)
from hc_data_platform.platform_ops.backup_catalog import (
    SafeActor as SafeActor,
)
from hc_data_platform.platform_ops.backup_catalog import (
    SafeIdentifier as SafeIdentifier,
)
from hc_data_platform.platform_ops.backup_catalog import (
    _SAFE_IDENTIFIER,
    _created_operation_id,
    _decode_cursor,
    _encode_cursor,
    _record,
)


def _verification_fact_for_status(manifest: BackupManifestV1) -> VerificationFactV1:
    expected_kind = "restore" if manifest.status == "RESTORE_VERIFIED" else "integrity"
    candidates = [fact for fact in manifest.verification_facts if fact.kind == expected_kind]
    if not candidates:
        raise BackupCatalogError(
            "BACKUP_CATALOG_VERIFICATION_FACT_MISSING",
            "the authenticated manifest has no fact for its catalog status",
        )
    return max(candidates, key=lambda fact: (fact.verified_at, fact.operation_id))


class BackupCatalogService:
    """Authenticates independent-repository artifacts before catalog import."""

    def __init__(
        self,
        repository: BackupCatalogRepository,
        *,
        trusted_signing_key_sha256: frozenset[str],
        trusted_repository_ids: frozenset[str],
    ) -> None:
        if not trusted_signing_key_sha256:
            raise ValueError("at least one pinned backup signing key is required")
        if not trusted_repository_ids:
            raise ValueError("at least one trusted backup repository is required")
        self._repository = repository
        self._trusted_signing_key_sha256 = trusted_signing_key_sha256
        self._trusted_repository_ids = trusted_repository_ids

    def import_created_manifest(
        self,
        verified: VerifiedManifestV1,
        *,
        creation_operation_id: str,
        audit: BackupCatalogAuditContext,
    ) -> BackupCatalogRecord:
        manifest = verified.manifest
        if manifest.signature.public_key_sha256 not in self._trusted_signing_key_sha256:
            raise BackupCatalogError(
                "BACKUP_CATALOG_SIGNER_UNTRUSTED",
                "the authenticated manifest signer is not pinned for catalog creation",
            )
        if manifest.backup_repository.repository_id not in self._trusted_repository_ids:
            raise BackupCatalogError(
                "BACKUP_CATALOG_REPOSITORY_UNTRUSTED",
                "the authenticated manifest names an untrusted backup repository",
            )
        verification_fact = _verification_fact_for_status(manifest)
        return self._repository.import_created_manifest(
            verified,
            creation_operation_id=creation_operation_id,
            verification_fact=verification_fact,
            audit=audit,
        )

    def rebuild_from_repository_artifacts(
        self,
        manifest_bytes: bytes,
        signature_bytes: bytes,
        *,
        public_key: Ed25519PublicKey,
        audit: BackupCatalogAuditContext,
    ) -> BackupCatalogRecord:
        verified = verify_signed_manifest(
            manifest_bytes,
            signature_bytes,
            public_key=public_key,
        )
        manifest = verified.manifest
        if manifest.signature.public_key_sha256 not in self._trusted_signing_key_sha256:
            raise BackupCatalogError(
                "BACKUP_CATALOG_SIGNER_UNTRUSTED",
                "the authenticated manifest signer is not pinned for catalog rebuild",
            )
        if manifest.backup_repository.repository_id not in self._trusted_repository_ids:
            raise BackupCatalogError(
                "BACKUP_CATALOG_REPOSITORY_UNTRUSTED",
                "the authenticated manifest names an untrusted backup repository",
            )
        return self._repository.import_rebuilt_manifest(
            verified,
            verification_fact=_verification_fact_for_status(manifest),
            audit=audit,
        )

    def get(self, backup_id: str) -> BackupCatalogRecord | None:
        return self._repository.get(backup_id)

    def list_page(
        self,
        *,
        source_environment_id: str,
        status: CatalogStatus | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> BackupCatalogPage:
        if _SAFE_IDENTIFIER.fullmatch(source_environment_id) is None or not 1 <= limit <= 100:
            raise BackupCatalogError(
                "BACKUP_CATALOG_QUERY_INVALID", "the backup catalog query is invalid"
            )
        return self._repository.list_page(
            source_environment_id=source_environment_id,
            status=status,
            cursor=cursor,
            limit=limit,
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
        return self._repository.append_integrity_verification(
            backup_id,
            operation_id=operation_id,
            evidence_uri=evidence_uri,
            evidence_sha256=evidence_sha256,
            verifier_identity=verifier_identity,
            verified_at=verified_at,
            audit=audit,
        )

    def rebuild_repository(
        self,
        manifest_repository: BackupManifestRepository,
        *,
        public_keys_by_sha256: Mapping[str, Ed25519PublicKey],
        audit: BackupCatalogAuditContext,
    ) -> tuple[BackupCatalogRecord, ...]:
        if manifest_repository.repository_id not in self._trusted_repository_ids:
            raise BackupCatalogError(
                "BACKUP_CATALOG_REPOSITORY_UNTRUSTED",
                "the repository is not trusted for catalog rebuild",
            )
        records: list[BackupCatalogRecord] = []
        for artifacts in manifest_repository.list_signed_manifests():
            envelope = parse_signature_envelope(artifacts.signature_bytes)
            public_key = public_keys_by_sha256.get(envelope.public_key_sha256)
            if public_key is None:
                raise BackupCatalogError(
                    "BACKUP_CATALOG_SIGNER_UNTRUSTED",
                    "the repository manifest signer is not pinned for catalog rebuild",
                )
            verified = verify_signed_manifest(
                artifacts.manifest_bytes,
                artifacts.signature_bytes,
                public_key=public_key,
            )
            manifest = verified.manifest
            if manifest.signature.public_key_sha256 not in self._trusted_signing_key_sha256:
                raise BackupCatalogError(
                    "BACKUP_CATALOG_SIGNER_UNTRUSTED",
                    "the authenticated manifest signer is not pinned for catalog rebuild",
                )
            if (
                artifacts.repository_id != manifest.backup_repository.repository_id
                or artifacts.backup_id != manifest.backup_id
            ):
                raise BackupCatalogError(
                    "BACKUP_CATALOG_REPOSITORY_PATH_MISMATCH",
                    "the signed manifest identity does not match its repository path",
                )
            record = self._repository.import_rebuilt_manifest(
                verified,
                verification_fact=_verification_fact_for_status(manifest),
                audit=audit,
            )
            records.append(record)
        return tuple(records)


