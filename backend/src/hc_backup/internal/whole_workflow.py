"""Whole-platform backup assembly, signed publishing, and offline verification."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from hc_backup.catalog import (
    BackupCatalogAuditContext,
    BackupCatalogRecord,
    BackupCatalogService,
)
from hc_backup.contracts import (
    ArtifactV1,
    BackupManifestV1,
    CompatibilityV1,
    DeploymentConfigurationBackupV1,
    ManifestSigningPort,
    ObjectStoreBackupV1,
    PostgreSQLBackupV1,
    PostgreSQLContentEvidenceV1,
    PostgreSQLTableContentV1,
    SecretsAndKMSBackupV1,
    SignaturePolicyV1,
    TemporalBackupV1,
    VerificationFactV1,
    canonical_json_bytes,
    sign_backup_manifest,
)

from .dependency_contracts import ConfigurationBackupArtifact
from .objects_contracts import ObjectBackupArtifact
from .postgresql_contracts import LogicalDumpArtifact
from .repository_contracts import (
    BackupPayloadRepository,
    RepositoryUploadSource,
)
from .temporal_contracts import TemporalPolicyArtifact
from .whole_contracts import (
    _VERIFICATION_DOMAINS,
    PreparedPostgreSQLArtifact,
    VerificationDomain,
    WholeBackupAssembly,
    WholeBackupChecksumsV1,
    WholeBackupError,
    WholeBackupPlanV1,
    WholeBackupPublishResult,
    WholeChecksumEntry,
    WholeVerificationEvidence,
)
from .whole_support import (
    _domain_artifacts,
    _file_sha256,
    _path_for_artifact,
    _secure_directory,
    _state_domains,
    _validate_receipt_closure,
    _write_or_compare_private_bytes,
    _write_or_compare_private_model,
)


def assemble_whole_backup(
    plan: WholeBackupPlanV1,
    *,
    postgresql_receipt: LogicalDumpArtifact,
    postgresql_upload: PreparedPostgreSQLArtifact,
    object_receipt: ObjectBackupArtifact,
    configuration_receipt: ConfigurationBackupArtifact,
    temporal_receipt: TemporalPolicyArtifact,
    verification: Sequence[WholeVerificationEvidence],
    signer: ManifestSigningPort,
    staging_directory: Path,
) -> WholeBackupAssembly:
    staging = _secure_directory(staging_directory)
    _validate_receipt_closure(
        plan,
        postgresql_receipt=postgresql_receipt,
        postgresql_upload=postgresql_upload,
        object_receipt=object_receipt,
        configuration_receipt=configuration_receipt,
        temporal_receipt=temporal_receipt,
        staging=staging,
    )
    verification_items = tuple(sorted(verification, key=lambda item: item.domain))
    if {item.domain for item in verification_items} != _VERIFICATION_DOMAINS or len(
        verification_items
    ) != len(_VERIFICATION_DOMAINS):
        raise WholeBackupError(
            "BACKUP_WHOLE_VERIFICATION_INCOMPLETE",
            "every state domain requires one verification evidence record",
        )
    if any(
        item.verifier_identity != plan.verifier_identity or item.verified_at != plan.completed_at
        for item in verification_items
    ):
        raise WholeBackupError(
            "BACKUP_WHOLE_VERIFICATION_MISMATCH",
            "verification evidence differs from the immutable backup operation",
        )
    by_domain = {item.domain: item for item in verification_items}
    expected_policy_evidence: dict[VerificationDomain, str] = {
        "release_artifacts": hashlib.sha256(
            canonical_json_bytes(plan.release.model_dump(mode="json"))
        ).hexdigest(),
        "backup_repository": hashlib.sha256(
            canonical_json_bytes(plan.backup_repository.model_dump(mode="json"))
        ).hexdigest(),
        "runtime_logs": plan.external_evidence.runtime_logs_evidence_sha256,
        "external_dependencies": (plan.external_evidence.external_dependencies_evidence_sha256),
    }
    if any(
        by_domain[domain].verification_sha256 != expected
        for domain, expected in expected_policy_evidence.items()
    ):
        raise WholeBackupError(
            "BACKUP_WHOLE_EXTERNAL_EVIDENCE_MISMATCH",
            "external or policy evidence differs from the immutable backup plan",
        )

    artifacts = _domain_artifacts(
        postgresql_upload,
        object_receipt,
        configuration_receipt,
        temporal_receipt,
    )
    checksums = WholeBackupChecksumsV1(
        backup_id=plan.backup_id,
        operation_id=plan.operation_id,
        mode=plan.mode,
        generated_at=plan.completed_at,
        artifacts=tuple(
            WholeChecksumEntry(
                path=item.path,
                role=item.role,
                size_bytes=item.size_bytes,
                sha256=item.sha256,
                client_side_encryption=item.client_side_encryption,
            )
            for item in artifacts
        ),
        verification_evidence=verification_items,
    )
    checksums_path = staging / "checksums.sha256"
    _write_or_compare_private_model(checksums_path, checksums)
    checksums_artifact = ArtifactV1(
        path="checksums.sha256",
        role="checksums",
        media_type="application/vnd.hc.platform-checksums.v1+json",
        size_bytes=checksums_path.stat().st_size,
        sha256=_file_sha256(checksums_path),
        client_side_encryption="public_integrity_metadata",
    )
    all_artifacts = tuple((*artifacts, checksums_artifact))
    public_key_bytes = signer.public_key.public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    public_key_sha256 = hashlib.sha256(public_key_bytes).hexdigest()
    manifest = BackupManifestV1(
        backup_id=plan.backup_id,
        mode=plan.mode,
        status="INTEGRITY_VERIFIED",
        created_at=plan.created_at,
        completed_at=plan.completed_at,
        source_platform_id=plan.source_platform_id,
        source_environment_id=plan.source_environment_id,
        release=plan.release,
        backup_tool=plan.backup_tool,
        postgresql=PostgreSQLBackupV1(
            major_version=postgresql_receipt.server_major,
            server_version=postgresql_receipt.wal_anchor.server_version,
            database_size_bytes=postgresql_receipt.source_evidence.database_size_bytes,
            database_name=postgresql_receipt.wal_anchor.database_name,
            dump_path=postgresql_upload.logical_path,
            dump_sha256=postgresql_upload.sha256,
            migration_count=postgresql_receipt.source_evidence.migration_count,
            migration_manifest_sha256=postgresql_receipt.source_evidence.migration_sha256,
            content_evidence=PostgreSQLContentEvidenceV1(
                schema_object_count=postgresql_receipt.source_evidence.schema_object_count,
                schema_sha256=postgresql_receipt.source_evidence.schema_sha256,
                constraint_count=postgresql_receipt.source_evidence.constraint_count,
                constraint_sha256=postgresql_receipt.source_evidence.constraint_sha256,
                sequence_count=postgresql_receipt.source_evidence.sequence_count,
                sequence_sha256=postgresql_receipt.source_evidence.sequence_sha256,
                tables=tuple(
                    PostgreSQLTableContentV1(**item.model_dump(mode="python"))
                    for item in postgresql_receipt.source_evidence.tables
                ),
                aggregate_sha256=postgresql_receipt.source_evidence.aggregate_sha256,
            ),
            physical_recovery=plan.postgresql.physical_recovery,
            pitr_coordinate=plan.postgresql.pitr_coordinate,
        ),
        object_store=ObjectStoreBackupV1(
            provider=plan.object_store.provider,
            bucket_reference=plan.object_store.bucket_reference,
            prefix=plan.object_store.prefix,
            consistency_coordinate=object_receipt.inventory.consistency_coordinate,
            inventory_path=object_receipt.inventory.logical_path,
            inventory_sha256=object_receipt.inventory.sha256,
            object_count=object_receipt.inventory.object_count,
            total_bytes=object_receipt.inventory.total_bytes,
            portable_part_paths=tuple(item.logical_path for item in object_receipt.parts),
        ),
        temporal=TemporalBackupV1(
            cluster_reference=plan.temporal.cluster_reference,
            namespace=plan.temporal.namespace,
            service_version=plan.temporal.service_version,
            policy_path=temporal_receipt.logical_path,
            policy_sha256=temporal_receipt.sha256,
            schedule_inventory_sha256=temporal_receipt.schedule_inventory_sha256,
            open_workflow_inventory_sha256=temporal_receipt.open_workflow_inventory_sha256,
        ),
        deployment_configuration=DeploymentConfigurationBackupV1(
            gitops_repository_reference=(plan.deployment_configuration.gitops_repository_reference),
            public_config_path=configuration_receipt.public_config.logical_path,
            public_config_sha256=configuration_receipt.public_config.sha256,
        ),
        secrets_and_kms=SecretsAndKMSBackupV1(
            envelope_path=configuration_receipt.secrets_envelope.logical_path,
            envelope_sha256=configuration_receipt.secrets_envelope.sha256,
            dependencies=configuration_receipt.manifest_dependencies,
            repository_key_reference=plan.secrets_and_kms.repository_key_reference,
            portable_recipient_key_references=(
                plan.secrets_and_kms.portable_recipient_key_references
            ),
            signing_key_reference=plan.secrets_and_kms.signing_key_reference,
        ),
        backup_repository=plan.backup_repository,
        state_domains=_state_domains(object_receipt),
        artifacts=all_artifacts,
        verification_facts=(
            VerificationFactV1(
                operation_id=f"{plan.operation_id}:integrity",
                kind="integrity",
                verified_at=plan.completed_at,
                verifier_identity=plan.verifier_identity,
                evidence_artifacts=("checksums.sha256",),
            ),
        ),
        compatibility=CompatibilityV1(
            minimum_backup_tool_version=plan.backup_tool.version,
            maximum_backup_tool_major=max(1, int(plan.backup_tool.version.split(".", 1)[0])),
            postgresql_major=postgresql_receipt.server_major,
        ),
        signature=SignaturePolicyV1(
            key_reference=plan.secrets_and_kms.signing_key_reference,
            public_key_sha256=public_key_sha256,
        ),
    )
    signed = sign_backup_manifest(manifest, signer=signer)
    manifest_path = staging / "manifest.json"
    signature_path = staging / "signature.sig"
    _write_or_compare_private_bytes(manifest_path, signed.manifest_bytes)
    _write_or_compare_private_bytes(signature_path, signed.signature_bytes)
    sources = tuple(
        RepositoryUploadSource(
            logical_path=item.path,
            path=_path_for_artifact(
                item.path,
                postgresql_upload=postgresql_upload,
                object_receipt=object_receipt,
                configuration_receipt=configuration_receipt,
                temporal_receipt=temporal_receipt,
                checksums_path=checksums_path,
            ),
            media_type=item.media_type,
            size_bytes=item.size_bytes,
            sha256=item.sha256,
        )
        for item in all_artifacts
    ) + (
        RepositoryUploadSource(
            logical_path="manifest.json",
            path=manifest_path,
            media_type="application/vnd.hc.platform-backup.v1+json",
            size_bytes=len(signed.manifest_bytes),
            sha256=signed.manifest_sha256,
        ),
        RepositoryUploadSource(
            logical_path="signature.sig",
            path=signature_path,
            media_type="application/vnd.hc.platform-signature.v1+json",
            size_bytes=len(signed.signature_bytes),
            sha256=signed.signature_sha256,
        ),
    )
    return WholeBackupAssembly(
        plan=plan,
        manifest=manifest,
        signed_manifest=signed,
        checksums=checksums,
        upload_sources=sources,
        public_key=signer.public_key,
    )


def publish_whole_backup(
    assembly: WholeBackupAssembly,
    *,
    repository: BackupPayloadRepository,
    catalog: BackupCatalogService,
    audit: BackupCatalogAuditContext,
    repository_checkpoint_path: Path,
    verification_staging_directory: Path,
) -> WholeBackupPublishResult:
    """Upload idempotently, read independently, then append catalog creation facts."""

    repository.preflight()
    stored = tuple(
        repository.upload_file(
            assembly.plan.backup_id,
            source,
            checkpoint_path=repository_checkpoint_path,
        )
        for source in assembly.upload_sources
    )
    signer_fingerprint = assembly.manifest.signature.public_key_sha256
    verified = repository.verify_backup(
        assembly.plan.backup_id,
        public_keys_by_sha256={signer_fingerprint: assembly.public_key},
        staging_directory=verification_staging_directory,
    )
    if (
        verified.verified_manifest.manifest != assembly.manifest
        or verified.verified_manifest.manifest_sha256 != assembly.signed_manifest.manifest_sha256
        or verified.verified_manifest.signature_sha256 != assembly.signed_manifest.signature_sha256
    ):
        raise WholeBackupError(
            "BACKUP_WHOLE_REPOSITORY_VERIFICATION_MISMATCH",
            "the independently read repository backup differs from the created manifest",
        )
    record = catalog.import_created_manifest(
        verified.verified_manifest,
        creation_operation_id=assembly.plan.operation_id,
        audit=audit,
    )
    return WholeBackupPublishResult(
        catalog_record=record,
        stored_objects=stored,
        manifest_version_id=verified.manifest_version_id,
        signature_version_id=verified.signature_version_id,
    )


def verify_published_whole_backup(
    plan: WholeBackupPlanV1,
    *,
    operation_id: str,
    verifier_identity: str,
    public_key: Ed25519PublicKey,
    repository: BackupPayloadRepository,
    catalog: BackupCatalogService,
    audit: BackupCatalogAuditContext,
    verification_staging_directory: Path,
    verified_at: datetime,
) -> BackupCatalogRecord:
    """Re-read a backup and append only another integrity-verification fact."""

    if (
        not operation_id
        or len(operation_id) > 128
        or not verifier_identity
        or len(verifier_identity) > 255
        or verified_at.utcoffset() != timezone.utc.utcoffset(verified_at)
    ):
        raise WholeBackupError(
            "BACKUP_WHOLE_VERIFICATION_INVALID",
            "the repository verification operation identity is invalid",
        )
    public_bytes = public_key.public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    fingerprint = hashlib.sha256(public_bytes).hexdigest()
    verified = repository.verify_backup(
        plan.backup_id,
        public_keys_by_sha256={fingerprint: public_key},
        staging_directory=verification_staging_directory,
    )
    manifest = verified.verified_manifest.manifest
    if (
        manifest.backup_id != plan.backup_id
        or manifest.source_platform_id != plan.source_platform_id
        or manifest.source_environment_id != plan.source_environment_id
        or manifest.backup_repository != plan.backup_repository
        or manifest.status != "INTEGRITY_VERIFIED"
    ):
        raise WholeBackupError(
            "BACKUP_WHOLE_REPOSITORY_VERIFICATION_MISMATCH",
            "the repository backup differs from the immutable verification plan",
        )
    return catalog.append_integrity_verification(
        plan.backup_id,
        operation_id=operation_id,
        evidence_uri=(
            f"backup-repository://{plan.backup_repository.repository_id}/"
            f"{plan.backup_id}/checksums.sha256"
        ),
        evidence_sha256=verified.verified_manifest.manifest_sha256,
        verifier_identity=verifier_identity,
        verified_at=verified_at,
        audit=audit,
    )
