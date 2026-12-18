from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol, cast

from .internal.onboarding_models import OnboardingFacts
from .models import (
    RobotCredentialSummary,
    RobotIngestAttempt,
    RobotIngestAuthContext,
    RobotIngestEpisodeResult,
    RobotIngestIdentity,
    RobotIngestStatistics,
    RobotIngestUpload,
    UploadState,
    UploadTarget,
)


@dataclass(frozen=True, slots=True)
class AuthenticationResult:
    context: RobotIngestAuthContext | None
    failure_code: str | None = None
    secret_missing: bool = False


class RobotIngestConflict(RuntimeError):
    pass


class RobotIngestIdentityMissing(KeyError):
    pass


def _require_writable_upload(current: UploadState, target: UploadState) -> None:
    if current in {UploadState.COMMITTED, UploadState.CANCELLED} and current != target:
        from hc_data_platform.core.errors import problem

        raise problem(
            status=409,
            code="ROBOT_UPLOAD_TERMINAL_STATE",
            title="上传状态已改变",
            detail="上传已提交或已取消，请刷新记录后重试。",
        )


class RobotIngestRepository(Protocol):
    def onboarding_facts(
        self, organization_id: str, *, legacy_scopes: tuple[tuple[str, str], ...] = ()
    ) -> tuple[OnboardingFacts, ...]: ...

    def heartbeat(
        self,
        organization_id: str,
        identity_id: str,
        observed_at: datetime,
        activity_expires_at: datetime | None,
    ) -> None: ...

    def successful_volume(
        self,
        *,
        organization_id: str,
        project_id: str,
        region_code: str,
        start: datetime,
        end: datetime,
        robot_id: str | None,
    ) -> tuple[int, int]: ...

    def create_identity(self, identity: RobotIngestIdentity) -> RobotIngestIdentity: ...

    def save_identity(
        self, identity: RobotIngestIdentity, *, changed_fields: tuple[str, ...] | None = None
    ) -> RobotIngestIdentity: ...

    def get_identity(
        self, organization_id: str, ingest_identity_id: str
    ) -> RobotIngestIdentity | None: ...

    def list_identities(self, organization_id: str) -> tuple[RobotIngestIdentity, ...]: ...

    def find_identity(self, organization_id: str, robot_id: str) -> RobotIngestIdentity | None: ...

    def delete_identity(
        self, organization_id: str, ingest_identity_id: str, now: datetime
    ) -> bool: ...

    def issue_credential(
        self,
        *,
        identity: RobotIngestIdentity,
        summary: RobotCredentialSummary,
        token_digest: str,
        revoke_previous: bool,
        only_if_missing: bool = False,
        request_key: str | None = None,
        expected_policy: str | None = None,
        secret_ciphertext: str | None = None,
    ) -> tuple[RobotIngestIdentity, RobotCredentialSummary | None]: ...

    def revoke_credential(
        self, *, organization_id: str, ingest_identity_id: str, credential_id: str, now: datetime
    ) -> RobotCredentialSummary | None: ...

    def list_credentials(
        self, organization_id: str, ingest_identity_id: str
    ) -> tuple[RobotCredentialSummary, ...]: ...

    def credential_record(
        self, organization_id: str, ingest_identity_id: str, credential_id: str
    ) -> _CredentialRecord | None: ...

    def cache_credential_secret(
        self, auth: RobotIngestAuthContext, token_digest: str, ciphertext: str, now: datetime
    ) -> None: ...

    def delete_credential(
        self, organization_id: str, ingest_identity_id: str, credential_id: str, now: datetime
    ) -> bool: ...

    def authenticate(
        self, *, credential_id: str, token_digest: str, now: datetime
    ) -> AuthenticationResult: ...

    def resolve_upload_target(self, collection_task_id: str) -> UploadTarget | None: ...

    def resolve_collection_job(
        self,
        *,
        target: UploadTarget,
        robot_id: str,
        collection_job_id: str | None,
        generated_collection_job_id: str,
        now: datetime,
    ) -> str: ...

    def create_upload(self, upload: RobotIngestUpload) -> RobotIngestUpload: ...

    def save_upload(self, upload: RobotIngestUpload) -> RobotIngestUpload: ...

    def cancel_upload_locked(
        self,
        scope: tuple[str, str, str],
        upload_id: str,
        cancel: Callable[[RobotIngestUpload], RobotIngestUpload],
    ) -> RobotIngestUpload | None: ...

    def get_upload(
        self, organization_id: str, upload_id: str, ingest_identity_id: str
    ) -> RobotIngestUpload | None: ...

    def find_upload(
        self,
        *,
        organization_id: str,
        ingest_identity_id: str,
        collection_task_id: str,
        client_upload_id: str,
    ) -> RobotIngestUpload | None: ...

    def list_uploads(
        self,
        *,
        organization_id: str,
        project_id: str | None = None,
        region_code: str | None = None,
        robot_id: str | None = None,
        collection_task_id: str | None = None,
        source_format: str | None = None,
        created_from: datetime | None = None,
        created_to: datetime | None = None,
    ) -> tuple[RobotIngestUpload, ...]: ...

    def commit_raw_source(
        self,
        *,
        upload: RobotIngestUpload,
        raw_source_id: str,
        manifest_key: str,
        storage_prefix: str,
        content_hash: str,
        adapter_name: str,
        processing_status: str,
        now: datetime,
    ) -> RobotIngestUpload: ...

    def save_episode_results(
        self,
        *,
        upload: RobotIngestUpload,
        items: tuple[RobotIngestEpisodeResult, ...],
    ) -> tuple[RobotIngestEpisodeResult, ...]: ...

    def list_episode_results(
        self,
        *,
        organization_id: str,
        project_id: str,
        region_code: str,
        upload_id: str,
    ) -> tuple[RobotIngestEpisodeResult, ...]: ...

    def append_attempt(self, attempt: RobotIngestAttempt) -> None: ...

    def list_attempts(
        self,
        *,
        organization_id: str,
        project_id: str | None = None,
        region_code: str | None = None,
        robot_id: str | None = None,
    ) -> tuple[RobotIngestAttempt, ...]: ...

    def statistics(
        self,
        *,
        organization_id: str,
        project_id: str,
        region_code: str,
        robot_id: str,
        collection_task_id: str | None = None,
        source_format: str | None = None,
        created_from: datetime | None = None,
        created_to: datetime | None = None,
    ) -> RobotIngestStatistics: ...


@dataclass(frozen=True, slots=True, repr=False)
class _CredentialRecord:
    organization_id: str
    ingest_identity_id: str
    summary: RobotCredentialSummary
    token_digest: str
    secret_ciphertext: str | None = None
    deleted_at: datetime | None = None


class DbApiCursor(Protocol):
    description: Sequence[Sequence[Any]] | None

    def execute(self, query: str, params: Sequence[object] = ()) -> object: ...

    def fetchone(self) -> object | None: ...

    def fetchall(self) -> Sequence[object]: ...

    def close(self) -> None: ...


class DbApiConnection(Protocol):
    def cursor(self) -> DbApiCursor: ...

    def commit(self) -> None: ...

    def rollback(self) -> None: ...

    def close(self) -> None: ...


def _row(cursor: DbApiCursor, raw: object) -> dict[str, object]:
    if isinstance(raw, Mapping):
        return {str(key): value for key, value in raw.items()}
    if cursor.description is None:
        raise RuntimeError("database cursor did not describe its result")
    return dict(
        zip(
            (str(column[0]) for column in cursor.description),
            cast(Sequence[object], raw),
            strict=True,
        )
    )


def _json(value: object) -> object:
    return json.loads(value) if isinstance(value, str) else value


def _document(model: BaseException | Any) -> str:
    if hasattr(model, "model_dump"):
        model = model.model_dump(mode="json")
    return json.dumps(model, sort_keys=True, separators=(",", ":"), default=str)


from .internal.repository_memory import (
    InMemoryRobotIngestRepository as InMemoryRobotIngestRepository,
)
from .internal.repository_postgres import (
    PostgresRobotIngestRepository as PostgresRobotIngestRepository,
)
