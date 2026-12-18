"""Encrypted configuration backup writer and independent verifier."""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, suppress
from pathlib import Path
from typing import BinaryIO, Literal

import yaml

from hc_backup.contracts import (
    SecretDependencyV1,
    canonical_json_bytes,
    find_plaintext_secret_material,
)
from hc_backup.internal.objects_contracts import AgeDecryptedReader, AgeEncryptedWriter
from hc_backup.internal.postgresql_contracts import MaintenanceBackupLease

from .dependency_contracts import (
    _MAX_ENVELOPE_BYTES,
    _STREAM_CHUNK_BYTES,
    ConfigurationBackupArtifact,
    ConfigurationBackupError,
    ConfigurationVerificationReport,
    DeploymentPublicConfigDocument,
    PublicConfigArtifact,
    SecretsEnvelopeArtifact,
    SecretsEnvelopeDocument,
)
from .dependency_helm import HelmRenderedDependencyAdapter, _UniqueSafeLoader
from .dependency_vault import VaultKvTransitProvider
from .io_helpers import fsync_directory, sha256_file


def _sha256_file(path: Path) -> tuple[int, str]:
    return sha256_file(path, chunk_bytes=_STREAM_CHUNK_BYTES)


def _secure_staging(path: Path) -> Path:
    resolved = path.resolve(strict=True)
    info = resolved.stat()
    if (
        path.is_symlink()
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) & 0o077
    ):
        raise ConfigurationBackupError(
            "BACKUP_CONFIGURATION_STAGING_UNSAFE",
            "the configuration-backup staging directory must be owner-only",
        )
    return resolved


def _private_directory(parent: Path, name: str) -> Path:
    path = parent / name
    with suppress(FileExistsError):
        path.mkdir(mode=0o700)
    resolved = path.resolve(strict=True)
    info = resolved.stat()
    if (
        path.is_symlink()
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) & 0o077
    ):
        raise ConfigurationBackupError(
            "BACKUP_CONFIGURATION_STAGING_UNSAFE",
            "a configuration artifact directory is unsafe",
        )
    return resolved


def _private_writer(path: Path) -> AbstractContextManager[BinaryIO]:
    @contextmanager
    def writer() -> Iterator[BinaryIO]:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb", buffering=0) as stream:
            yield stream
            stream.flush()
            os.fsync(stream.fileno())

    return writer()


def _publish_no_replace(temporary: Path, destination: Path) -> None:
    try:
        os.link(temporary, destination, follow_symlinks=False)
    except FileExistsError as exc:
        raise ConfigurationBackupError(
            "BACKUP_CONFIGURATION_ARTIFACT_EXISTS",
            "a configuration-backup artifact already exists",
        ) from exc
    temporary.unlink()


def _fsync_directory(path: Path) -> None:
    fsync_directory(path)


def _public_yaml(document: DeploymentPublicConfigDocument) -> bytes:
    rendered = yaml.safe_dump(
        document.model_dump(mode="json"),
        allow_unicode=True,
        default_flow_style=False,
        sort_keys=True,
        width=100,
    )
    return rendered.encode("utf-8")


class ConfigurationBackupAdapter:
    """Create fenced public-config and Secret dependency artifacts."""

    def __init__(
        self,
        provider: VaultKvTransitProvider,
        *,
        helm_adapter: HelmRenderedDependencyAdapter | None = None,
    ) -> None:
        self._provider = provider
        self._helm = helm_adapter or HelmRenderedDependencyAdapter()

    def create(
        self,
        rendered_helm: bytes,
        *,
        lease: MaintenanceBackupLease,
        lease_verifier: Callable[[MaintenanceBackupLease], None],
        staging_directory: Path,
        mode: Literal["snapshot", "portable"],
        encryptor: AgeEncryptedWriter | None = None,
    ) -> ConfigurationBackupArtifact:
        if (mode == "portable") != (encryptor is not None):
            raise ConfigurationBackupError(
                "BACKUP_CONFIGURATION_ENCRYPTION_INVALID",
                "portable configuration backup requires exactly one age encryptor",
            )
        public_document, references = self._helm.inspect(rendered_helm)
        self._verify_lease(lease, lease_verifier)
        envelope = self._provider.capture(
            references,
            source_environment_id=lease.environment_id,
            helm_render_sha256=public_document.helm_render_sha256,
        )
        coordinate = self._provider.preflight(envelope)
        self._verify_lease(lease, lease_verifier)

        staging = _secure_staging(staging_directory)
        config_directory = _private_directory(staging, "config")
        secret_directory = _private_directory(staging, "secrets")
        public_path = config_directory / "public.yaml"
        envelope_name = "envelope.json.age" if mode == "portable" else "envelope.json"
        envelope_path = secret_directory / envelope_name
        if any(path.exists() or path.is_symlink() for path in (public_path, envelope_path)):
            raise ConfigurationBackupError(
                "BACKUP_CONFIGURATION_ARTIFACT_EXISTS",
                "a configuration-backup artifact already exists",
            )
        public_temporary = public_path.with_name(f".{public_path.name}.{os.getpid()}.partial")
        envelope_temporary = envelope_path.with_name(f".{envelope_path.name}.{os.getpid()}.partial")
        if any(
            path.exists() or path.is_symlink() for path in (public_temporary, envelope_temporary)
        ):
            raise ConfigurationBackupError(
                "BACKUP_CONFIGURATION_STAGING_CONFLICT",
                "a configuration-backup partial artifact already exists",
            )
        published: list[Path] = []
        try:
            with _private_writer(public_temporary) as stream:
                stream.write(_public_yaml(public_document))
            envelope_writer = (
                encryptor.open(envelope_temporary, cwd=envelope_temporary.parent)
                if encryptor is not None
                else _private_writer(envelope_temporary)
            )
            with envelope_writer as stream:
                stream.write(canonical_json_bytes(envelope.model_dump(mode="json")))
                stream.write(b"\n")
            _publish_no_replace(public_temporary, public_path)
            published.append(public_path)
            _publish_no_replace(envelope_temporary, envelope_path)
            published.append(envelope_path)
            _fsync_directory(config_directory)
            _fsync_directory(secret_directory)
            _fsync_directory(staging)
        except BaseException:
            for path in (public_temporary, envelope_temporary):
                with suppress(FileNotFoundError):
                    path.unlink()
            for path in reversed(published):
                with suppress(FileNotFoundError):
                    path.unlink()
            raise

        public_size, public_sha = _sha256_file(public_path)
        envelope_size, envelope_sha = _sha256_file(envelope_path)
        dependencies = tuple(
            SecretDependencyV1(
                environment_variable=item.environment_variable,
                secret_reference=item.provider_secret_reference,
                secret_key_name=item.secret_key_name,
                version=f"v{item.secret_version}",
                fingerprint_sha256=item.fingerprint_sha256,
            )
            for item in envelope.dependencies
        )
        return ConfigurationBackupArtifact(
            public_config=PublicConfigArtifact(
                path=public_path,
                size_bytes=public_size,
                sha256=public_sha,
                helm_render_sha256=public_document.helm_render_sha256,
            ),
            secrets_envelope=SecretsEnvelopeArtifact(
                path=envelope_path,
                logical_path=f"secrets/{envelope_name}",
                mode=mode,
                media_type=(
                    "application/vnd.hc.secret-dependencies.v1+json+age"
                    if mode == "portable"
                    else "application/vnd.hc.secret-dependencies.v1+json"
                ),
                client_side_encryption=(
                    "age_x25519_v1" if mode == "portable" else "repository_kms_only"
                ),
                size_bytes=envelope_size,
                sha256=envelope_sha,
                dependency_count=len(dependencies),
                provider_reference=envelope.provider_reference,
                hmac_key_reference=envelope.hmac_key_reference,
            ),
            manifest_dependencies=dependencies,
            preflight_coordinate=coordinate,
        )

    @staticmethod
    def _verify_lease(
        lease: MaintenanceBackupLease,
        verifier: Callable[[MaintenanceBackupLease], None],
    ) -> None:
        try:
            verifier(lease)
        except ConfigurationBackupError:
            raise
        except Exception as exc:
            raise ConfigurationBackupError(
                "BACKUP_CONFIGURATION_FENCE_REJECTED",
                "the configuration-backup Job does not own the maintenance fence",
            ) from exc


class ConfigurationBackupVerifier:
    """Verify artifact hashes, strict documents, and exact provider dependencies."""

    def verify(
        self,
        artifact: ConfigurationBackupArtifact,
        *,
        provider: VaultKvTransitProvider,
        decryptor: AgeDecryptedReader | None = None,
    ) -> ConfigurationVerificationReport:
        self._verify_file(
            artifact.public_config.path,
            artifact.public_config.size_bytes,
            artifact.public_config.sha256,
        )
        self._verify_file(
            artifact.secrets_envelope.path,
            artifact.secrets_envelope.size_bytes,
            artifact.secrets_envelope.sha256,
        )
        try:
            public_raw = artifact.public_config.path.read_bytes()
            public_value = yaml.load(public_raw.decode("utf-8"), Loader=_UniqueSafeLoader)
            public_document = DeploymentPublicConfigDocument.model_validate(public_value)
        except ConfigurationBackupError:
            raise
        except Exception as exc:
            raise ConfigurationBackupError(
                "BACKUP_CONFIGURATION_PUBLIC_CONFIG_INVALID",
                "the public configuration artifact violates its strict contract",
            ) from exc
        if public_document.helm_render_sha256 != artifact.public_config.helm_render_sha256:
            raise ConfigurationBackupError(
                "BACKUP_CONFIGURATION_PUBLIC_CONFIG_INVALID",
                "the public configuration render identity differs from its receipt",
            )
        findings = find_plaintext_secret_material(public_document.model_dump(mode="json"))
        if findings:
            raise ConfigurationBackupError(
                "BACKUP_CONFIGURATION_PLAINTEXT_SECRET",
                "the public configuration artifact contains Secret-shaped material",
            )

        source_context: AbstractContextManager[BinaryIO]
        if artifact.secrets_envelope.mode == "portable":
            if decryptor is None:
                raise ConfigurationBackupError(
                    "BACKUP_CONFIGURATION_AGE_IDENTITY_REQUIRED",
                    "portable Secret envelope verification requires an age identity",
                )
            source_context = decryptor.open(
                artifact.secrets_envelope.path,
                cwd=artifact.secrets_envelope.path.parent,
            )
        else:
            source_context = _binary_reader(artifact.secrets_envelope.path)
        try:
            with source_context as stream:
                envelope_raw = stream.read(_MAX_ENVELOPE_BYTES + 1)
            if len(envelope_raw) > _MAX_ENVELOPE_BYTES:
                raise ConfigurationBackupError(
                    "BACKUP_CONFIGURATION_ENVELOPE_INVALID",
                    "the Secret envelope exceeds its bounded size",
                )
            envelope_value = _strict_json(envelope_raw)
            envelope = SecretsEnvelopeDocument.model_validate(envelope_value)
        except ConfigurationBackupError:
            raise
        except Exception as exc:
            raise ConfigurationBackupError(
                "BACKUP_CONFIGURATION_ENVELOPE_INVALID",
                "the Secret envelope violates its strict contract",
            ) from exc
        if (
            envelope.provider_reference != artifact.secrets_envelope.provider_reference
            or envelope.hmac_key_reference != artifact.secrets_envelope.hmac_key_reference
            or len(envelope.dependencies) != artifact.secrets_envelope.dependency_count
            or envelope.helm_render_sha256 != public_document.helm_render_sha256
        ):
            raise ConfigurationBackupError(
                "BACKUP_CONFIGURATION_ENVELOPE_INVALID",
                "the Secret envelope differs from its receipt summary",
            )
        manifest_dependencies = tuple(
            SecretDependencyV1(
                environment_variable=item.environment_variable,
                secret_reference=item.provider_secret_reference,
                secret_key_name=item.secret_key_name,
                version=f"v{item.secret_version}",
                fingerprint_sha256=item.fingerprint_sha256,
            )
            for item in envelope.dependencies
        )
        if manifest_dependencies != artifact.manifest_dependencies:
            raise ConfigurationBackupError(
                "BACKUP_CONFIGURATION_ENVELOPE_INVALID",
                "the Secret envelope dependencies differ from the manifest summary",
            )
        coordinate = provider.preflight(envelope)
        if coordinate != artifact.preflight_coordinate:
            raise ConfigurationBackupError(
                "RESTORE_SECRET_PREFLIGHT_MISMATCH",
                "the Secret restore preflight coordinate differs from the backup receipt",
            )
        return ConfigurationVerificationReport(
            public_config_sha256=artifact.public_config.sha256,
            secrets_envelope_sha256=artifact.secrets_envelope.sha256,
            dependency_count=len(envelope.dependencies),
            preflight_coordinate=coordinate,
        )

    @staticmethod
    def _verify_file(path: Path, expected_size: int, expected_sha: str) -> None:
        try:
            resolved = path.resolve(strict=True)
            info = resolved.stat()
        except FileNotFoundError as exc:
            raise ConfigurationBackupError(
                "BACKUP_CONFIGURATION_ARTIFACT_MISSING",
                "a configuration-backup artifact is missing",
            ) from exc
        if (
            not path.is_absolute()
            or resolved != path
            or path.is_symlink()
            or not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & 0o077
        ):
            raise ConfigurationBackupError(
                "BACKUP_CONFIGURATION_ARTIFACT_INVALID",
                "a configuration-backup artifact path is unsafe",
            )
        size, digest = _sha256_file(path)
        if size != expected_size or digest != expected_sha:
            raise ConfigurationBackupError(
                "BACKUP_CONFIGURATION_ARTIFACT_HASH_MISMATCH",
                "a configuration-backup artifact differs from its receipt hash",
            )


def _strict_json(payload: bytes) -> object:
    def pairs(items: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in items:
            if key in result:
                raise ConfigurationBackupError(
                    "BACKUP_CONFIGURATION_ENVELOPE_INVALID",
                    "the Secret envelope contains duplicate JSON member names",
                )
            result[key] = value
        return result

    try:
        return json.loads(payload, object_pairs_hook=pairs)
    except ConfigurationBackupError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ConfigurationBackupError(
            "BACKUP_CONFIGURATION_ENVELOPE_INVALID",
            "the Secret envelope is malformed JSON",
        ) from exc


@contextmanager
def _binary_reader(path: Path) -> Iterator[BinaryIO]:
    with path.open("rb") as stream:
        yield stream
