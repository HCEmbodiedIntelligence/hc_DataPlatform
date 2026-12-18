"""Pure payload sanitization, credential summaries, and facet builders for data_sources."""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Callable
from datetime import datetime
from uuid import NAMESPACE_URL, uuid5

from hc_data_platform.core.errors import problem
from hc_data_platform.security.audit import canonical_hash
from hc_data_platform.security.versioning import ResourceVersion

from ..models import (
    BasicCredentialInput,
    CreateDataSourceCommand,
    CredentialInput,
    CredentialSummary,
    DataSourceAsyncJob,
    DataSourceConnectionTestJob,
    DataSourceDetail,
    DataSourceFacet,
    DataSourceFacets,
    DataSourceJobError,
    DataSourceJobProgress,
    DataSourceObservedVersions,
    DataSourceResourceReference,
    DataSourceRobotBinding,
    DataSourceRobotFacet,
    DataSourceScope,
    DeviceCertificateCredentialInput,
    TokenCredentialInput,
    UploadPolicySummary,
)
from ..repository import (
    CredentialMaterial,
)


def _facets(items: tuple[DataSourceDetail, ...]) -> DataSourceFacets:
    def values(selector: Callable[[DataSourceDetail], str]) -> tuple[DataSourceFacet, ...]:
        counts = Counter(selector(item) for item in items)
        return tuple(
            DataSourceFacet(value=value, label=value, count=str(count))
            for value, count in sorted(counts.items())
        )

    robots = Counter(
        (item.binding.robot_id, item.binding.display_name)
        for item in items
        if isinstance(item.binding, DataSourceRobotBinding)
    )
    heartbeat = Counter(item.heartbeat.state for item in items if item.heartbeat is not None)
    return DataSourceFacets(
        source_types=values(lambda item: item.source_type),
        source_formats=values(lambda item: item.source_format),
        robots=tuple(
            DataSourceRobotFacet(
                id=robot_id,
                name=display_name or robot_id,
                count=str(count),
            )
            for (robot_id, display_name), count in sorted(robots.items())
        ),
        upload_policies=values(lambda item: item.upload_policy.code),
        administrative_states=values(lambda item: item.administrative_state),
        connectivity_states=values(lambda item: item.connectivity.state),
        credential_states=values(lambda item: item.credential.state),
        heartbeat_states=tuple(
            DataSourceFacet(value=value, label=value, count=str(count))
            for value, count in sorted(heartbeat.items())
        ),
    )


def _safe_hash(source: DataSourceDetail) -> str:
    return canonical_hash(source.model_dump(mode="json"))


def _version(source: DataSourceDetail) -> int:
    return ResourceVersion.from_etag(source.etag).value


def _require_etag(source: DataSourceDetail, if_match: str) -> int:
    version = ResourceVersion.from_etag(source.etag)
    version.require(if_match)
    return version.value


def _duplicate_source() -> Exception:
    return problem(
        status=409,
        code="DATA_SOURCE_CONFLICT",
        title="Data source already exists",
        detail="A data source with this name already exists in the selected scope.",
    )


def _create_source_id(*, scope: DataSourceScope, idempotency_key: str) -> str:
    seed = "/".join(
        (
            "p02-data-source",
            scope.organization_id,
            scope.project_id,
            scope.region_code,
            idempotency_key,
        )
    )
    return f"source-{uuid5(NAMESPACE_URL, seed)}"


def _credential_material(value: CredentialInput | None) -> CredentialMaterial | None:
    if value is None:
        return None
    if isinstance(value, TokenCredentialInput):
        secret = value.token.get_secret_value()
        return CredentialMaterial(
            kind="TOKEN",
            secret=secret,
            masked_hint=f"token …{_secret_suffix(secret)}",
        )
    if isinstance(value, BasicCredentialInput):
        secret = f"{value.username}\n{value.password.get_secret_value()}"
        return CredentialMaterial(
            kind="BASIC",
            secret=secret,
            masked_hint=f"{value.username} ••••",
        )
    if isinstance(value, DeviceCertificateCredentialInput):
        secret = (
            f"{value.certificate_pem.get_secret_value()}\n"
            f"{value.private_key_pem.get_secret_value()}"
        )
        return CredentialMaterial(
            kind="DEVICE_CERTIFICATE",
            secret=secret,
            masked_hint=f"certificate …{_secret_suffix(secret)}",
        )
    raise TypeError("unsupported credential input")


def _credential_summary(
    *, source_id: str, version: str, material: CredentialMaterial, now: datetime
) -> CredentialSummary:
    return CredentialSummary(
        kind=material.kind,
        state="CONFIGURED",
        credential_ref=f"credential-ref:{source_id}:v{version}",
        masked_hint=material.masked_hint,
        version=version,
        updated_at=now,
        expires_at=None,
        rotation_due_at=None,
    )


def _secret_suffix(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()[-4:].upper()


def _safe_credential_payload(value: CredentialInput) -> dict[str, str]:
    material = _credential_material(value)
    assert material is not None
    return {
        "kind": material.kind,
        "secret_sha256": hashlib.sha256(material.secret.encode()).hexdigest(),
    }


def _safe_create_payload(command: CreateDataSourceCommand) -> dict[str, object]:
    return {
        "name": command.name,
        "source_type": command.source_type,
        "source_format": command.source_format,
        "source_format_version": command.source_format_version,
        "binding": command.binding.model_dump(mode="json"),
        "configuration": command.configuration.model_dump(mode="json"),
        "upload_policy_code": command.upload_policy_code,
        "credential": (
            None
            if command.credential_input is None
            else _safe_credential_payload(command.credential_input)
        ),
    }


def _upload_policy(code: str) -> UploadPolicySummary:
    return UploadPolicySummary(
        code=code,
        label="标准上传" if code == "STANDARD" else code,
        max_object_size_bytes="53687091200",
    )


def _connection_test_jobs(
    *,
    source: DataSourceDetail,
    request_id: str,
    idempotency_key: str,
    usable: bool,
    error: DataSourceJobError | None,
    now: datetime,
) -> tuple[DataSourceConnectionTestJob, DataSourceAsyncJob]:
    seed = f"p02-connection-test/{source.scope.project_id}/{source.id}/{idempotency_key}"
    job_id = f"job-{uuid5(NAMESPACE_URL, seed)}"
    status = "SUCCEEDED" if usable else "FAILED"
    result_ref = {"connection_test": "credential-vault-verified"} if usable else None
    data = DataSourceConnectionTestJob(
        id=job_id,
        status=status,
        stage="CREDENTIAL_VAULT_CHECK",
        progress=DataSourceJobProgress(completed="1", total="1", unit="checks"),
        resource_ref=DataSourceResourceReference(resource_id=source.id),
        observed_versions=DataSourceObservedVersions(
            config_version=source.config_version,
            credential_version=source.credential_version,
        ),
        result_ref=result_ref,
        safe_error=error,
        etag=ResourceVersion(1).etag,
        allowed_actions=(),
        created_at=now,
        updated_at=now,
    )
    job = DataSourceAsyncJob(
        job_id=job_id,
        status=status,
        resource_id=source.id,
        progress={"completed": "1", "total": "1", "unit": "checks"},
        result_ref=result_ref,
        error=error,
        created_at=now,
        updated_at=now,
        resource_version="1",
    )
    return data, job
