"""Read-only Vault KV v2 and Transit HMAC dependency verification client."""

from __future__ import annotations

import base64
import binascii
import hmac
import json
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, build_opener

from hc_backup.contracts import canonical_json_bytes

from .dependency_contracts import (
    _MAX_PROVIDER_RESPONSE_BYTES,
    _MAX_SECRET_VALUE_BYTES,
    _VAULT_HMAC,
    ConfigurationBackupError,
    HelmSecretReference,
    SecretDependencyEvidence,
    SecretsEnvelopeDocument,
    VaultProviderConfig,
    _mapping,
    _preflight_coordinate,
    _RejectRedirects,
)

VaultRequester = Callable[
    [str, str, Mapping[str, Any] | None, Mapping[str, str] | None], Mapping[str, Any]
]


class VaultKvTransitProvider:
    """Real Vault KV v2 + Transit HMAC adapter with redacted failures."""

    def __init__(
        self,
        config: VaultProviderConfig,
        *,
        requester: VaultRequester | None = None,
    ) -> None:
        self.config = config
        self._requester = requester or self._request

    def capture(
        self,
        references: Sequence[HelmSecretReference],
        *,
        source_environment_id: str,
        helm_render_sha256: str,
    ) -> SecretsEnvelopeDocument:
        self._assert_hmac_key_version()
        grouped: dict[str, list[HelmSecretReference]] = {}
        for reference in references:
            grouped.setdefault(reference.kubernetes_secret_name, []).append(reference)
        evidence: list[SecretDependencyEvidence] = []
        for secret_name in sorted(grouped):
            version, created_at, values = self._read_secret(secret_name, version=None)
            for reference in sorted(
                grouped[secret_name], key=lambda item: item.environment_variable
            ):
                value = self._required_value(values, reference.secret_key_name)
                provider_reference = self._provider_secret_reference(secret_name, version)
                fingerprint = self._fingerprint(reference, provider_reference, value)
                evidence.append(
                    SecretDependencyEvidence(
                        environment_variable=reference.environment_variable,
                        kubernetes_secret_name=reference.kubernetes_secret_name,
                        secret_key_name=reference.secret_key_name,
                        workloads=reference.workloads,
                        provider_secret_reference=provider_reference,
                        secret_version=version,
                        version_created_at=created_at,
                        fingerprint_sha256=fingerprint,
                        hmac_key_reference=self.config.hmac_key_reference,
                    )
                )
        return SecretsEnvelopeDocument(
            source_environment_id=source_environment_id,
            helm_render_sha256=helm_render_sha256,
            provider_reference=self.config.provider_reference,
            kv_mount=self.config.kv_mount,
            kv_prefix=self.config.kv_prefix,
            hmac_key_reference=self.config.hmac_key_reference,
            dependencies=tuple(sorted(evidence, key=lambda item: item.environment_variable)),
        )

    def preflight(self, envelope: SecretsEnvelopeDocument) -> str:
        if (
            envelope.provider_reference != self.config.provider_reference
            or envelope.kv_mount != self.config.kv_mount
            or envelope.kv_prefix != self.config.kv_prefix
            or envelope.hmac_key_reference != self.config.hmac_key_reference
        ):
            raise ConfigurationBackupError(
                "RESTORE_SECRET_PROVIDER_MISMATCH",
                "the restore Secret provider does not match the backup envelope",
            )
        self._assert_hmac_key_version()
        grouped: dict[tuple[str, int], list[SecretDependencyEvidence]] = {}
        for dependency in envelope.dependencies:
            grouped.setdefault(
                (dependency.kubernetes_secret_name, dependency.secret_version), []
            ).append(dependency)
        for (secret_name, version), dependencies in sorted(grouped.items()):
            observed_version, _created_at, values = self._read_secret(secret_name, version=version)
            if observed_version != version:
                raise ConfigurationBackupError(
                    "RESTORE_SECRET_VERSION_MISMATCH",
                    "the restore Secret provider returned the wrong immutable version",
                )
            expected_created_at = dependencies[0].version_created_at
            if (
                any(
                    dependency.version_created_at != expected_created_at
                    for dependency in dependencies
                )
                or _created_at != expected_created_at
            ):
                raise ConfigurationBackupError(
                    "RESTORE_SECRET_VERSION_MISMATCH",
                    "the restore Secret version identity differs from the backup envelope",
                )
            for dependency in dependencies:
                value = self._required_value(values, dependency.secret_key_name)
                expected_reference = self._provider_secret_reference(secret_name, version)
                if dependency.provider_secret_reference != expected_reference:
                    raise ConfigurationBackupError(
                        "RESTORE_SECRET_REFERENCE_MISMATCH",
                        "a Secret dependency reference does not match its immutable version",
                    )
                observed = self._fingerprint(
                    HelmSecretReference(
                        environment_variable=dependency.environment_variable,
                        kubernetes_secret_name=dependency.kubernetes_secret_name,
                        secret_key_name=dependency.secret_key_name,
                        workloads=dependency.workloads,
                    ),
                    expected_reference,
                    value,
                )
                if not hmac.compare_digest(observed, dependency.fingerprint_sha256):
                    raise ConfigurationBackupError(
                        "RESTORE_SECRET_FINGERPRINT_MISMATCH",
                        "a required Secret key does not match its backup fingerprint",
                    )
        return _preflight_coordinate(envelope.dependencies)

    def _assert_hmac_key_version(self) -> None:
        try:
            response = self._requester(
                "GET",
                self._api_path(self.config.transit_mount, "keys", self.config.hmac_key_name),
                None,
                None,
            )
        except ConfigurationBackupError as exc:
            if exc.code == "RESTORE_SECRET_VERSION_UNAVAILABLE":
                raise ConfigurationBackupError(
                    "RESTORE_KMS_KEY_VERSION_MISSING",
                    "the required immutable Vault Transit key is unavailable",
                ) from exc
            raise
        data = _mapping(
            response.get("data"),
            code="BACKUP_KMS_RESPONSE_INVALID",
            message="the Vault Transit key response is malformed",
        )
        keys = _mapping(
            data.get("keys"),
            code="BACKUP_KMS_RESPONSE_INVALID",
            message="the Vault Transit key has no version inventory",
        )
        if str(self.config.hmac_key_version) not in keys:
            raise ConfigurationBackupError(
                "RESTORE_KMS_KEY_VERSION_MISSING",
                "the required immutable Vault Transit key version is unavailable",
            )

    def _read_secret(
        self, secret_name: str, *, version: int | None
    ) -> tuple[int, str, Mapping[str, Any]]:
        query = None if version is None else {"version": str(version)}
        response = self._requester(
            "GET",
            self._api_path(
                self.config.kv_mount,
                "data",
                *self.config.kv_prefix.split("/"),
                secret_name,
            ),
            None,
            query,
        )
        outer = _mapping(
            response.get("data"),
            code="BACKUP_SECRET_RESPONSE_INVALID",
            message="the Vault KV v2 response is malformed",
        )
        values = _mapping(
            outer.get("data"),
            code="BACKUP_SECRET_RESPONSE_INVALID",
            message="the Vault KV v2 response has no Secret data",
        )
        metadata = _mapping(
            outer.get("metadata"),
            code="BACKUP_SECRET_RESPONSE_INVALID",
            message="the Vault KV v2 response has no version metadata",
        )
        observed_version = metadata.get("version")
        created_time = metadata.get("created_time")
        destroyed = metadata.get("destroyed")
        deletion_time = metadata.get("deletion_time")
        if (
            not isinstance(observed_version, int)
            or isinstance(observed_version, bool)
            or observed_version < 1
            or not isinstance(created_time, str)
            or destroyed is not False
            or deletion_time not in {"", None}
        ):
            raise ConfigurationBackupError(
                "RESTORE_SECRET_VERSION_UNAVAILABLE",
                "a required Vault Secret version is deleted, destroyed, or malformed",
            )
        if (
            re.fullmatch(
                r"[0-9]{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])"
                r"T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]"
                r"(?:\.[0-9]{1,9})?Z",
                created_time,
            )
            is None
        ):
            raise ConfigurationBackupError(
                "BACKUP_SECRET_RESPONSE_INVALID",
                "the Vault Secret version timestamp is malformed",
            )
        try:
            datetime.strptime(created_time[:19], "%Y-%m-%dT%H:%M:%S")
        except ValueError as exc:
            raise ConfigurationBackupError(
                "BACKUP_SECRET_RESPONSE_INVALID",
                "the Vault Secret version timestamp has an invalid calendar date",
            ) from exc
        return observed_version, created_time, values

    @staticmethod
    def _required_value(values: Mapping[str, Any], key: str) -> str:
        value = values.get(key)
        if (
            not isinstance(value, str)
            or not value
            or len(value.encode("utf-8")) > _MAX_SECRET_VALUE_BYTES
        ):
            raise ConfigurationBackupError(
                "RESTORE_SECRET_KEY_MISSING",
                "a required Secret key is absent or invalid",
            )
        return value

    def _provider_secret_reference(self, secret_name: str, version: int) -> str:
        path = "/".join(
            (
                self.config.provider_reference,
                self.config.kv_mount,
                self.config.kv_prefix,
                secret_name,
            )
        )
        reference = f"vault-kv://{path}/versions/v{version}"
        if len(reference) > 255:
            raise ConfigurationBackupError(
                "BACKUP_SECRET_REFERENCE_INVALID",
                "a versioned Vault Secret reference exceeds the manifest bound",
            )
        return reference

    def _fingerprint(
        self,
        reference: HelmSecretReference,
        provider_secret_reference: str,
        value: str,
    ) -> str:
        message = canonical_json_bytes(
            {
                "environment_variable": reference.environment_variable,
                "kubernetes_secret_name": reference.kubernetes_secret_name,
                "provider_secret_reference": provider_secret_reference,
                "secret_key_name": reference.secret_key_name,
                "value_base64": base64.b64encode(value.encode("utf-8")).decode("ascii"),
            }
        )
        try:
            response = self._requester(
                "POST",
                self._api_path(
                    self.config.transit_mount,
                    "hmac",
                    self.config.hmac_key_name,
                    "sha2-256",
                ),
                {
                    "input": base64.b64encode(message).decode("ascii"),
                    "key_version": self.config.hmac_key_version,
                },
                None,
            )
        except ConfigurationBackupError as exc:
            if exc.code == "RESTORE_SECRET_VERSION_UNAVAILABLE":
                raise ConfigurationBackupError(
                    "RESTORE_KMS_KEY_VERSION_MISMATCH",
                    "the required immutable Vault Transit HMAC key version is unusable",
                ) from exc
            raise
        data = _mapping(
            response.get("data"),
            code="BACKUP_KMS_RESPONSE_INVALID",
            message="the Vault Transit HMAC response is malformed",
        )
        encoded = data.get("hmac")
        if not isinstance(encoded, str):
            raise ConfigurationBackupError(
                "BACKUP_KMS_RESPONSE_INVALID",
                "the Vault Transit HMAC response has no digest",
            )
        match = _VAULT_HMAC.fullmatch(encoded)
        if match is None or int(match.group("version")) != self.config.hmac_key_version:
            raise ConfigurationBackupError(
                "RESTORE_KMS_KEY_VERSION_MISMATCH",
                "Vault Transit used a different HMAC key version",
            )
        try:
            digest = base64.b64decode(match.group("digest"), validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ConfigurationBackupError(
                "BACKUP_KMS_RESPONSE_INVALID",
                "the Vault Transit HMAC digest is malformed",
            ) from exc
        if len(digest) != 32:
            raise ConfigurationBackupError(
                "BACKUP_KMS_RESPONSE_INVALID",
                "the Vault Transit HMAC digest has the wrong length",
            )
        return digest.hex()

    @staticmethod
    def _api_path(*parts: str) -> str:
        return "/v1/" + "/".join(quote(part, safe="") for part in parts)

    def _request(
        self,
        method: str,
        api_path: str,
        body: Mapping[str, Any] | None,
        query: Mapping[str, str] | None,
    ) -> Mapping[str, Any]:
        url = f"{self.config.endpoint_url}{api_path}"
        if query:
            url = f"{url}?{urlencode(query)}"
        payload = None if body is None else canonical_json_bytes(body)
        headers = {
            "Accept": "application/json",
            "X-Vault-Token": self.config.token.get_secret_value(),
        }
        if payload is not None:
            headers["Content-Type"] = "application/json"
        if self.config.namespace is not None:
            headers["X-Vault-Namespace"] = self.config.namespace
        request = Request(url, data=payload, headers=headers, method=method)
        try:
            with build_opener(_RejectRedirects).open(
                request, timeout=self.config.timeout_seconds
            ) as response:  # noqa: S310
                raw = response.read(_MAX_PROVIDER_RESPONSE_BYTES + 1)
        except HTTPError as exc:
            code = (
                "RESTORE_SECRET_VERSION_UNAVAILABLE"
                if exc.code in {400, 404}
                else "BACKUP_SECRET_PROVIDER_REJECTED"
            )
            raise ConfigurationBackupError(
                code, "the Vault provider rejected a Secret/KMS request"
            ) from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise ConfigurationBackupError(
                "BACKUP_SECRET_PROVIDER_UNAVAILABLE",
                "the Vault provider is unavailable",
            ) from exc
        if len(raw) > _MAX_PROVIDER_RESPONSE_BYTES:
            raise ConfigurationBackupError(
                "BACKUP_SECRET_RESPONSE_INVALID",
                "the Vault provider response exceeds its bounded size",
            )
        try:
            document = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ConfigurationBackupError(
                "BACKUP_SECRET_RESPONSE_INVALID",
                "the Vault provider returned malformed JSON",
            ) from exc
        return _mapping(
            document,
            code="BACKUP_SECRET_RESPONSE_INVALID",
            message="the Vault provider response is not an object",
        )
