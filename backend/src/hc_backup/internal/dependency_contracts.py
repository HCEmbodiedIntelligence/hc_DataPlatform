"""Contracts, strict schemas, and provider configs for configuration backups."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from http.client import HTTPMessage
from pathlib import Path
from typing import IO, Annotated, Any, Literal, cast
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    TypeAdapter,
    field_validator,
    model_validator,
)

from hc_backup.contracts import (
    ArtifactPath,
    KmsKeyReference,
    SecretDependencyV1,
    Sha256,
    canonical_json_bytes,
)

EnvironmentVariable = Annotated[str, StringConstraints(pattern=r"^[A-Z][A-Z0-9_]{0,127}$")]
SecretEnvironmentVariable = Annotated[str, StringConstraints(pattern=r"^HC_[A-Z0-9_]{1,124}$")]
WorkloadReference = Annotated[
    str,
    StringConstraints(
        max_length=1024,
        pattern=(
            r"^(?:Deployment|StatefulSet|DaemonSet|Job|CronJob)/"
            r"[a-z0-9][a-z0-9.-]{0,252}/[a-z0-9][a-z0-9.-]{0,252}$"
        ),
    ),
]
WorkloadConsumer = Annotated[
    str,
    StringConstraints(
        max_length=1280,
        pattern=(
            r"^(?:Deployment|StatefulSet|DaemonSet|Job|CronJob)/"
            r"[a-z0-9][a-z0-9.-]{0,252}/[a-z0-9][a-z0-9.-]{0,252}:"
            r"[a-z0-9][a-z0-9.-]{0,252}$"
        ),
    ),
]
KubernetesName = Annotated[
    str,
    StringConstraints(
        min_length=1,
        max_length=253,
        pattern=r"^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$",
    ),
]
KubernetesSecretKey = Annotated[
    str,
    StringConstraints(
        min_length=1,
        max_length=127,
        pattern=r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,125}[A-Za-z0-9])?$",
    ),
]
VaultPath = Annotated[
    str,
    StringConstraints(
        min_length=1,
        max_length=512,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*(?:/[A-Za-z0-9][A-Za-z0-9_.-]*)*$",
    ),
]
VaultMount = Annotated[
    str,
    StringConstraints(
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$",
    ),
]
VaultTimestamp = Annotated[
    str,
    StringConstraints(
        pattern=(
            r"^[0-9]{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])"
            r"T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]"
            r"(?:\.[0-9]{1,9})?Z$"
        )
    ),
]

_KUBERNETES_NAME_ADAPTER = TypeAdapter(KubernetesName)

_MAX_RENDERED_HELM_BYTES = 32 * 1024 * 1024
_MAX_PROVIDER_RESPONSE_BYTES = 8 * 1024 * 1024
_MAX_SECRET_VALUE_BYTES = 4 * 1024 * 1024
_MAX_ENVELOPE_BYTES = 64 * 1024 * 1024
_STREAM_CHUNK_BYTES = 1024 * 1024
_REQUIRED_SECRET_ENVIRONMENT = frozenset(
    {
        "HC_POSTGRES_DSN",
        "HC_OBJECT_STORE_ACCESS_KEY",
        "HC_OBJECT_STORE_SECRET_KEY",
        "HC_CURSOR_SECRET",
        "HC_DATA_SOURCE_CREDENTIAL_KEY",
        "HC_AUTH_ABUSE_HMAC_SECRET",
        "HC_AUTH_TURNSTILE_SECRET",
    }
)
_SECRET_NAME_SUFFIXES = (
    "_PASSWORD",
    "_PASSWORD_VALUE",
    "_SECRET",
    "_SECRET_KEY",
    "_TOKEN",
    "_CREDENTIAL",
    "_CREDENTIAL_KEY",
    "_PRIVATE_KEY",
    "_ACCESS_KEY",
    "_API_KEY",
    "_POSTGRES_DSN",
)
_PUBLIC_KEY_SUFFIXES = ("SITE_KEY", "PUBLIC_KEY", "KEY_REFERENCE")
_VAULT_HMAC = re.compile(r"^vault:v(?P<version>[1-9][0-9]*):(?P<digest>[A-Za-z0-9+/=]+)$")


class _RejectRedirects(HTTPRedirectHandler):
    def redirect_request(
        self,
        req: Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> Request | None:
        del req, fp, code, msg, headers, newurl
        return None


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ConfigurationBackupError(RuntimeError):
    """Stable, redacted configuration-backup failure."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")


class PublicConfigEntry(_StrictModel):
    name: EnvironmentVariable
    value: str = Field(max_length=1_048_576)


class PublicConfigMapRecord(_StrictModel):
    namespace: KubernetesName
    name: KubernetesName
    entries: tuple[PublicConfigEntry, ...]

    @model_validator(mode="after")
    def require_sorted_entries(self) -> PublicConfigMapRecord:
        names = [entry.name for entry in self.entries]
        if names != sorted(names) or len(names) != len(set(names)):
            raise ValueError("public ConfigMap entries must be sorted and unique")
        return self


class WorkloadPublicEnvironment(_StrictModel):
    workload: WorkloadReference
    container: KubernetesName
    name: EnvironmentVariable
    value: str = Field(max_length=1_048_576)


class RuntimeFieldDependency(_StrictModel):
    workload: WorkloadReference
    container: KubernetesName
    name: EnvironmentVariable
    field_path: str = Field(min_length=1, max_length=255)


class HelmSecretReference(_StrictModel):
    environment_variable: SecretEnvironmentVariable
    kubernetes_secret_name: KubernetesName
    secret_key_name: KubernetesSecretKey
    workloads: tuple[WorkloadConsumer, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def require_sorted_workloads(self) -> HelmSecretReference:
        if self.workloads != tuple(sorted(set(self.workloads))):
            raise ValueError("Secret dependency workloads must be sorted and unique")
        return self


class DeploymentPublicConfigDocument(_StrictModel):
    format_version: Literal["hc-deployment-public-config/v1"] = "hc-deployment-public-config/v1"
    helm_render_sha256: Sha256
    config_maps: tuple[PublicConfigMapRecord, ...]
    workload_environment: tuple[WorkloadPublicEnvironment, ...]
    runtime_fields: tuple[RuntimeFieldDependency, ...]

    @model_validator(mode="after")
    def require_sorted_records(self) -> DeploymentPublicConfigDocument:
        if self.config_maps != tuple(
            sorted(self.config_maps, key=lambda item: (item.namespace, item.name))
        ):
            raise ValueError("public ConfigMap records must be sorted")
        if self.workload_environment != tuple(
            sorted(
                self.workload_environment,
                key=lambda item: (item.workload, item.container, item.name),
            )
        ):
            raise ValueError("public workload environment records must be sorted")
        if self.runtime_fields != tuple(
            sorted(
                self.runtime_fields,
                key=lambda item: (item.workload, item.container, item.name),
            )
        ):
            raise ValueError("runtime field dependencies must be sorted")
        return self


class VaultProviderConfig(_StrictModel):
    endpoint_url: str = Field(min_length=1, max_length=2048)
    token: SecretStr = Field(repr=False)
    provider_reference: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
    kv_mount: VaultMount = "secret"
    kv_prefix: VaultPath = "hc-data-platform"
    transit_mount: VaultMount = "transit"
    hmac_key_name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
    hmac_key_version: int = Field(gt=0)
    hmac_key_reference: KmsKeyReference
    namespace: str | None = Field(default=None, min_length=1, max_length=255)
    timeout_seconds: float = Field(default=10, gt=0, le=120)

    @field_validator("endpoint_url")
    @classmethod
    def require_safe_endpoint(cls, value: str) -> str:
        try:
            parsed = urlsplit(value)
            _port = parsed.port
        except ValueError as exc:
            raise ValueError("Vault endpoint has an invalid port") from exc
        del _port
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/"}
        ):
            raise ValueError("Vault endpoint must be an origin URL without credentials")
        if parsed.scheme != "https" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError("non-loopback Vault endpoints must use HTTPS")
        return value.rstrip("/")

    @field_validator("token")
    @classmethod
    def require_token(cls, value: SecretStr) -> SecretStr:
        token = value.get_secret_value()
        if not token or any(char in token for char in ("\x00", "\r", "\n")):
            raise ValueError("Vault token is invalid")
        return value

    @model_validator(mode="after")
    def bind_hmac_reference(self) -> VaultProviderConfig:
        expected = (
            f"kms://vault/{self.provider_reference}/{self.transit_mount}/"
            f"{self.hmac_key_name}/versions/v{self.hmac_key_version}"
        )
        if self.hmac_key_reference != expected:
            raise ValueError("Vault Transit key reference does not match its exact key version")
        return self


class SecretDependencyEvidence(_StrictModel):
    environment_variable: SecretEnvironmentVariable
    kubernetes_secret_name: KubernetesName
    secret_key_name: KubernetesSecretKey
    workloads: tuple[WorkloadConsumer, ...] = Field(min_length=1)
    provider_secret_reference: str = Field(
        min_length=1,
        max_length=255,
        pattern=(r"^vault-kv://[A-Za-z0-9][A-Za-z0-9_.:/-]*/versions/v[1-9][0-9]*$"),
    )
    secret_version: int = Field(gt=0)
    version_created_at: VaultTimestamp
    fingerprint_algorithm: Literal["vault_transit_hmac_sha2_256"] = "vault_transit_hmac_sha2_256"
    fingerprint_sha256: Sha256
    hmac_key_reference: KmsKeyReference


class SecretsEnvelopeDocument(_StrictModel):
    format_version: Literal["hc-secret-dependencies/v1"] = "hc-secret-dependencies/v1"
    source_environment_id: str = Field(
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9](?:[A-Za-z0-9._:/-]{0,126}[A-Za-z0-9])?$",
    )
    helm_render_sha256: Sha256
    provider: Literal["hashicorp_vault_kv_v2"] = "hashicorp_vault_kv_v2"
    provider_reference: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
    kv_mount: VaultMount
    kv_prefix: VaultPath
    hmac_key_reference: KmsKeyReference
    dependencies: tuple[SecretDependencyEvidence, ...] = Field(min_length=1)
    plaintext_export_allowed: Literal[False] = False

    @model_validator(mode="after")
    def require_unique_dependencies(self) -> SecretsEnvelopeDocument:
        variables = [item.environment_variable for item in self.dependencies]
        if variables != sorted(variables) or len(variables) != len(set(variables)):
            raise ValueError(
                "Secret dependencies must be sorted and unique by environment variable"
            )
        if any(item.hmac_key_reference != self.hmac_key_reference for item in self.dependencies):
            raise ValueError("Secret dependency HMAC references must match the envelope")
        if not _REQUIRED_SECRET_ENVIRONMENT.issubset(variables):
            raise ValueError("Secret envelope omits a required runtime dependency")
        return self


class PublicConfigArtifact(_StrictModel):
    path: Path
    logical_path: Literal["config/public.yaml"] = "config/public.yaml"
    media_type: Literal["application/vnd.hc.deployment-public-config.v1+yaml"] = (
        "application/vnd.hc.deployment-public-config.v1+yaml"
    )
    client_side_encryption: Literal["public_integrity_metadata"] = "public_integrity_metadata"
    size_bytes: int = Field(gt=0, le=_MAX_RENDERED_HELM_BYTES)
    sha256: Sha256
    helm_render_sha256: Sha256


class SecretsEnvelopeArtifact(_StrictModel):
    path: Path
    logical_path: ArtifactPath
    mode: Literal["snapshot", "portable"]
    media_type: Literal[
        "application/vnd.hc.secret-dependencies.v1+json",
        "application/vnd.hc.secret-dependencies.v1+json+age",
    ]
    client_side_encryption: Literal["repository_kms_only", "age_x25519_v1"]
    size_bytes: int = Field(gt=0, le=_MAX_ENVELOPE_BYTES)
    sha256: Sha256
    dependency_count: int = Field(gt=0)
    provider_reference: str = Field(min_length=1, max_length=128)
    hmac_key_reference: KmsKeyReference

    @model_validator(mode="after")
    def require_mode_contract(self) -> SecretsEnvelopeArtifact:
        if self.mode == "portable":
            expected = (
                "application/vnd.hc.secret-dependencies.v1+json+age",
                "age_x25519_v1",
                "secrets/envelope.json.age",
            )
        else:
            expected = (
                "application/vnd.hc.secret-dependencies.v1+json",
                "repository_kms_only",
                "secrets/envelope.json",
            )
        if (self.media_type, self.client_side_encryption, self.logical_path) != expected:
            raise ValueError("Secret envelope media/encryption/path does not match its mode")
        return self


class ConfigurationBackupArtifact(_StrictModel):
    format_version: Literal["hc-configuration-backup-artifact/v1"] = (
        "hc-configuration-backup-artifact/v1"
    )
    public_config: PublicConfigArtifact
    secrets_envelope: SecretsEnvelopeArtifact
    manifest_dependencies: tuple[SecretDependencyV1, ...] = Field(min_length=1)
    preflight_coordinate: str = Field(pattern=r"^secret-dependency-set/v1:sha256:[0-9a-f]{64}$")

    @model_validator(mode="after")
    def require_dependency_count(self) -> ConfigurationBackupArtifact:
        variables = [item.environment_variable for item in self.manifest_dependencies]
        if variables != sorted(variables) or len(variables) != len(set(variables)):
            raise ValueError("manifest Secret dependencies must be sorted and unique")
        if len(variables) != self.secrets_envelope.dependency_count:
            raise ValueError("Secret envelope dependency count differs from its manifest summary")
        return self


class ConfigurationVerificationReport(_StrictModel):
    public_config_sha256: Sha256
    secrets_envelope_sha256: Sha256
    dependency_count: int = Field(gt=0)
    preflight_coordinate: str = Field(pattern=r"^secret-dependency-set/v1:sha256:[0-9a-f]{64}$")


def _preflight_coordinate(dependencies: Sequence[SecretDependencyEvidence]) -> str:
    evidence = [item.model_dump(mode="json") for item in dependencies]
    digest = hashlib.sha256(canonical_json_bytes(evidence)).hexdigest()
    return f"secret-dependency-set/v1:sha256:{digest}"


def _mapping(value: object, *, code: str, message: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping) or any(not isinstance(key, str) for key in value):
        raise ConfigurationBackupError(code, message)
    return cast(Mapping[str, Any], value)
