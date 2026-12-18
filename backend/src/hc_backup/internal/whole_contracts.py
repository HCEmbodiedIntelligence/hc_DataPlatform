"""Whole-platform backup plan, checksums, and assembly DTO contracts."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timezone
from pathlib import Path
from typing import Literal

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from hc_backup.catalog import BackupCatalogRecord
from hc_backup.contracts import (
    BackupManifestV1,
    BackupRepositoryV1,
    BackupToolIdentityV1,
    ReleaseIdentityV1,
    SignedManifestV1,
)

from .repository_contracts import RepositoryStoredObject, RepositoryUploadSource

_MAX_PLAN_BYTES = 4 * 1024 * 1024
_MAX_RECEIPT_BYTES = 32 * 1024 * 1024
_IDENTIFIER = r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$"
_VERIFICATION_DOMAINS = frozenset(
    {
        "postgresql_business",
        "object_store",
        "temporal_workflows",
        "deployment_configuration",
        "secrets_and_kms",
        "release_artifacts",
        "backup_repository",
        "runtime_logs",
        "external_dependencies",
    }
)


class WholeBackupError(RuntimeError):
    """Stable, redacted whole-backup orchestration failure."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class WholePostgreSQLPolicy(_StrictModel):
    physical_recovery: Literal["baseline_plus_wal_pitr", "provider_managed_pitr"]
    pitr_coordinate: str = Field(min_length=1, max_length=255)


class WholeObjectStorePolicy(_StrictModel):
    provider: Literal["s3_compatible", "aws_s3", "aliyun_oss"]
    bucket_reference: str = Field(min_length=1, max_length=255)
    prefix: str = Field(max_length=512)


class WholeTemporalPolicy(_StrictModel):
    cluster_reference: str = Field(min_length=1, max_length=255)
    namespace: str = Field(pattern=_IDENTIFIER)
    service_version: str = Field(min_length=1, max_length=63)


class WholeDeploymentPolicy(_StrictModel):
    gitops_repository_reference: str = Field(min_length=1, max_length=255)


class WholeSecretsPolicy(_StrictModel):
    repository_key_reference: str = Field(
        pattern=r"^kms://[A-Za-z0-9][A-Za-z0-9_.:/-]*/versions/v[1-9][0-9]*$"
    )
    signing_key_reference: str = Field(
        pattern=r"^kms://[A-Za-z0-9][A-Za-z0-9_.:/-]*/versions/v[1-9][0-9]*$"
    )
    portable_recipient_key_references: tuple[str, ...] = ()

    @model_validator(mode="after")
    def require_sorted_recipients(self) -> WholeSecretsPolicy:
        if self.portable_recipient_key_references != tuple(
            sorted(set(self.portable_recipient_key_references))
        ):
            raise ValueError("portable recipient key references must be sorted and unique")
        return self


class WholeExternalEvidence(_StrictModel):
    runtime_logs_evidence_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    external_dependencies_evidence_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class WholeBackupPlanV1(_StrictModel):
    """Immutable, non-secret controller input for one retryable backup operation."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        title="hc-whole-backup-plan/v1",
        json_schema_extra={
            "$id": (
                "https://hc-data-platform.invalid/contracts/hc-whole-backup-plan-v1.schema.json"
            ),
            "$schema": "https://json-schema.org/draft/2020-12/schema",
        },
    )

    format_version: Literal["hc-whole-backup-plan/v1"] = "hc-whole-backup-plan/v1"
    operation_id: str = Field(pattern=_IDENTIFIER)
    backup_id: str = Field(pattern=_IDENTIFIER)
    mode: Literal["snapshot", "portable"]
    created_at: AwareDatetime
    completed_at: AwareDatetime
    source_platform_id: str = Field(pattern=_IDENTIFIER)
    source_environment_id: str = Field(pattern=_IDENTIFIER)
    verifier_identity: str = Field(min_length=1, max_length=255)
    release: ReleaseIdentityV1
    backup_tool: BackupToolIdentityV1
    postgresql: WholePostgreSQLPolicy
    object_store: WholeObjectStorePolicy
    temporal: WholeTemporalPolicy
    deployment_configuration: WholeDeploymentPolicy
    secrets_and_kms: WholeSecretsPolicy
    backup_repository: BackupRepositoryV1
    external_evidence: WholeExternalEvidence

    @model_validator(mode="after")
    def bind_immutable_policy(self) -> WholeBackupPlanV1:
        if len(self.operation_id) > 118:
            raise ValueError("whole-backup operation ID leaves no room for fact suffixes")
        if self.created_at.utcoffset() != timezone.utc.utcoffset(self.created_at) or (
            self.completed_at.utcoffset() != timezone.utc.utcoffset(self.completed_at)
        ):
            raise ValueError("whole-backup timestamps must be UTC")
        if self.completed_at < self.created_at:
            raise ValueError("whole-backup completion cannot precede creation")
        if self.backup_repository.retention_until <= self.completed_at:
            raise ValueError("repository retention must extend beyond completion")
        if self.backup_repository.retention_until.microsecond != 0:
            raise ValueError("repository retention must use whole-second precision")
        if (
            self.backup_repository.kms_key_reference
            != self.secrets_and_kms.repository_key_reference
        ):
            raise ValueError("repository KMS references differ")
        if self.mode == "portable" and not self.secrets_and_kms.portable_recipient_key_references:
            raise ValueError("portable whole backup requires an external recipient key")
        if self.mode == "snapshot" and self.secrets_and_kms.portable_recipient_key_references:
            raise ValueError("snapshot whole backup cannot name a portable recipient key")
        return self


class PreparedPostgreSQLArtifact(_StrictModel):
    format_version: Literal["hc-prepared-postgresql-backup/v1"] = "hc-prepared-postgresql-backup/v1"
    mode: Literal["snapshot", "portable"]
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    path: Path
    logical_path: str = Field(pattern=r"^db/[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
    media_type: Literal[
        "application/vnd.postgresql.custom",
        "application/vnd.postgresql.custom+age",
    ]
    client_side_encryption: Literal["repository_kms_only", "age_x25519_v1"]
    size_bytes: int = Field(gt=0)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def bind_mode(self) -> PreparedPostgreSQLArtifact:
        expected = (
            (
                "db/platform.dump.age",
                "application/vnd.postgresql.custom+age",
                "age_x25519_v1",
            )
            if self.mode == "portable"
            else (
                "db/platform.dump",
                "application/vnd.postgresql.custom",
                "repository_kms_only",
            )
        )
        if (self.logical_path, self.media_type, self.client_side_encryption) != expected:
            raise ValueError("prepared PostgreSQL metadata differs from its mode")
        return self


VerificationDomain = Literal[
    "postgresql_business",
    "object_store",
    "temporal_workflows",
    "deployment_configuration",
    "secrets_and_kms",
    "release_artifacts",
    "backup_repository",
    "runtime_logs",
    "external_dependencies",
]


class WholeVerificationEvidence(_StrictModel):
    domain: VerificationDomain
    receipt_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    verification_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    verifier_identity: str = Field(min_length=1, max_length=255)
    verified_at: AwareDatetime
    result: Literal["passed"] = "passed"


class WholeChecksumEntry(_StrictModel):
    path: str = Field(min_length=1, max_length=1024)
    role: str = Field(min_length=1, max_length=64)
    size_bytes: int = Field(ge=0)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    client_side_encryption: Literal[
        "age_x25519_v1",
        "repository_kms_only",
        "public_integrity_metadata",
    ]


class WholeBackupChecksumsV1(_StrictModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        title="hc-platform-checksums/v1",
        json_schema_extra={
            "$id": (
                "https://hc-data-platform.invalid/contracts/hc-platform-checksums-v1.schema.json"
            ),
            "$schema": "https://json-schema.org/draft/2020-12/schema",
        },
    )

    format_version: Literal["hc-platform-checksums/v1"] = "hc-platform-checksums/v1"
    backup_id: str = Field(pattern=_IDENTIFIER)
    operation_id: str = Field(pattern=_IDENTIFIER)
    mode: Literal["snapshot", "portable"]
    generated_at: AwareDatetime
    artifacts: tuple[WholeChecksumEntry, ...] = Field(min_length=1)
    verification_evidence: tuple[WholeVerificationEvidence, ...] = Field(min_length=9)

    @model_validator(mode="after")
    def require_closed_evidence(self) -> WholeBackupChecksumsV1:
        paths = [item.path for item in self.artifacts]
        if paths != sorted(paths) or len(paths) != len(set(paths)):
            raise ValueError("checksum artifact paths must be sorted and unique")
        domains = [item.domain for item in self.verification_evidence]
        if domains != sorted(domains) or set(domains) != _VERIFICATION_DOMAINS:
            raise ValueError("whole-backup verification domains do not close")
        return self


@dataclass(frozen=True)
class WholeBackupAssembly:
    plan: WholeBackupPlanV1
    manifest: BackupManifestV1
    signed_manifest: SignedManifestV1
    checksums: WholeBackupChecksumsV1
    upload_sources: tuple[RepositoryUploadSource, ...]
    public_key: Ed25519PublicKey


@dataclass(frozen=True)
class WholeBackupPublishResult:
    catalog_record: BackupCatalogRecord
    stored_objects: tuple[RepositoryStoredObject, ...]
    manifest_version_id: str
    signature_version_id: str
