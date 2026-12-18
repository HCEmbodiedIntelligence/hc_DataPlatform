"""In-memory scoped repository for robot ingest."""

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from threading import RLock

from ..models import (
    AttemptOutcome,
    CredentialState,
    IdentityState,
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
from .onboarding_models import OnboardingFacts
from .repository_contracts import (
    AuthenticationResult,
    RobotIngestConflict,
    RobotIngestIdentityMissing,
    _CredentialRecord,
    _require_writable_upload,
)


class InMemoryRobotIngestRepository:
    def __init__(self, *, targets: tuple[UploadTarget, ...] = ()) -> None:
        self._credential_commands: set[tuple[str, str, str]] = set()
        self.robot_facts: dict[tuple[str, str], OnboardingFacts] = {}
        self._identities: dict[tuple[str, str], RobotIngestIdentity] = {}
        self._deleted_identities: set[tuple[str, str]] = set()
        self._robot_identity: dict[tuple[str, str], str] = {}
        self._credentials: dict[str, _CredentialRecord] = {}
        self._targets: dict[str, UploadTarget] = {}
        self._jobs: dict[str, tuple[UploadTarget, str]] = {}
        self._uploads: dict[str, RobotIngestUpload] = {}
        self._upload_identity: dict[tuple[str, str, str], str] = {}
        self._attempts: list[RobotIngestAttempt] = []
        self._episode_results: dict[str, tuple[RobotIngestEpisodeResult, ...]] = {}
        self._lock = RLock()
        for target in targets:
            self.add_target(target)

    def onboarding_facts(
        self, organization_id: str, *, legacy_scopes: tuple[tuple[str, str], ...] = ()
    ) -> tuple[OnboardingFacts, ...]:
        with self._lock:
            result = []
            for (org, robot_id), facts in self.robot_facts.items():
                if org != organization_id:
                    continue
                identity = self.find_identity(org, robot_id)
                result.append(
                    facts.model_copy(
                        update={
                            "identity": identity,
                            "legacy_sources": tuple(
                                source
                                for source in facts.legacy_sources
                                if (source.project_id, source.region_code) in legacy_scopes
                            ),
                            "credentials": self.list_credentials(org, identity.ingest_identity_id)
                            if identity
                            else (),
                        }
                    )
                )
            return tuple(result)

    def heartbeat(
        self,
        organization_id: str,
        identity_id: str,
        observed_at: datetime,
        activity_expires_at: datetime | None,
    ) -> None:
        with self._lock:
            identity = self.get_identity(organization_id, identity_id)
            if identity and identity.state is IdentityState.ENABLED:
                self._identities[(organization_id, identity_id)] = identity.model_copy(
                    update={
                        "last_heartbeat_at": observed_at,
                        "activity_expires_at": activity_expires_at,
                    }
                )

    def successful_volume(
        self,
        *,
        organization_id: str,
        project_id: str,
        region_code: str,
        start: datetime,
        end: datetime,
        robot_id: str | None,
    ) -> tuple[int, int]:
        uploads = self.list_uploads(
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            robot_id=robot_id,
        )
        committed = [
            u
            for u in uploads
            if u.state is UploadState.COMMITTED and u.committed_at and start <= u.committed_at < end
        ]
        return sum(u.total_bytes for u in committed), len(committed)

    def add_target(self, target: UploadTarget) -> None:
        with self._lock:
            if target.collection_task_id in self._targets:
                raise RobotIngestConflict("collection_task_id must be globally unique")
            self._targets[target.collection_task_id] = target

    def create_identity(self, identity: RobotIngestIdentity) -> RobotIngestIdentity:
        key = (identity.organization_id, identity.ingest_identity_id)
        robot_key = (identity.organization_id, identity.robot_id)
        with self._lock:
            if key in self._identities or robot_key in self._robot_identity:
                raise RobotIngestConflict("robot ingest identity already exists")
            self._identities[key] = identity
            self._robot_identity[robot_key] = identity.ingest_identity_id
        return identity

    def save_identity(
        self, identity: RobotIngestIdentity, *, changed_fields: tuple[str, ...] | None = None
    ) -> RobotIngestIdentity:
        key = (identity.organization_id, identity.ingest_identity_id)
        with self._lock:
            if key not in self._identities or key in self._deleted_identities:
                raise RobotIngestIdentityMissing(key)
            if changed_fields is not None:
                identity = self._identities[key].model_copy(
                    update={key: getattr(identity, key) for key in changed_fields}
                )
            self._identities[key] = identity
        return identity

    def get_identity(
        self, organization_id: str, ingest_identity_id: str
    ) -> RobotIngestIdentity | None:
        with self._lock:
            if (organization_id, ingest_identity_id) in self._deleted_identities:
                return None
            return self._identities.get((organization_id, ingest_identity_id))

    def find_identity(self, organization_id: str, robot_id: str) -> RobotIngestIdentity | None:
        with self._lock:
            identity_id = self._robot_identity.get((organization_id, robot_id))
            return self._identities.get((organization_id, identity_id)) if identity_id else None

    def delete_identity(self, organization_id: str, ingest_identity_id: str, now: datetime) -> bool:
        key = (organization_id, ingest_identity_id)
        with self._lock:
            identity = self._identities.get(key)
            if identity is None:
                return False
            if key in self._deleted_identities:
                return True
            self._identities[key] = identity.model_copy(
                update={"state": IdentityState.DISABLED, "updated_at": now}
            )
            self._deleted_identities.add(key)
            self._robot_identity.pop((organization_id, identity.robot_id), None)
            for credential_id, record in tuple(self._credentials.items()):
                if (record.organization_id, record.ingest_identity_id) == key:
                    self.revoke_credential(
                        organization_id=organization_id,
                        ingest_identity_id=ingest_identity_id,
                        credential_id=credential_id,
                        now=now,
                    )
            return True

    def list_identities(self, organization_id: str) -> tuple[RobotIngestIdentity, ...]:
        with self._lock:
            return tuple(
                sorted(
                    (
                        identity
                        for key, identity in self._identities.items()
                        if key[0] == organization_id and key not in self._deleted_identities
                    ),
                    key=lambda item: (item.updated_at, item.ingest_identity_id),
                    reverse=True,
                )
            )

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
    ) -> tuple[RobotIngestIdentity, RobotCredentialSummary | None]:
        with self._lock:
            current = self.get_identity(identity.organization_id, identity.ingest_identity_id)
            if current is None:
                raise RobotIngestIdentityMissing(identity.ingest_identity_id)
            if expected_policy is not None:
                from ..connections import policy, reject

                if current.state is not IdentityState.ENABLED or policy(current) != expected_policy:
                    reject("CONNECTION_PERMISSION_CHANGED", "上传权限已变化，请重新生成连接链接")
            receipt = (identity.organization_id, identity.ingest_identity_id, request_key or "")
            if request_key and receipt in self._credential_commands:
                return current, None
            if only_if_missing and (
                current.state is IdentityState.DISABLED
                or any(
                    item.state is CredentialState.ACTIVE
                    and (item.expires_at is None or item.expires_at > summary.issued_at)
                    for item in self.list_credentials(
                        identity.organization_id, identity.ingest_identity_id
                    )
                )
            ):
                if request_key:
                    self._credential_commands.add(receipt)
                return current, None
            summary = summary.model_copy(
                update={
                    "credential_version": current.credential_revision + 1,
                    "reveal_available": secret_ciphertext is not None,
                }
            )
            identity = current.model_copy(
                update={
                    "credential_revision": summary.credential_version,
                    "updated_at": summary.issued_at,
                }
            )
            if summary.credential_id in self._credentials:
                raise RobotIngestConflict("credential already exists")
            if revoke_previous:
                for key, record in tuple(self._credentials.items()):
                    if (
                        record.organization_id == identity.organization_id
                        and record.ingest_identity_id == identity.ingest_identity_id
                        and record.summary.state is CredentialState.ACTIVE
                    ):
                        self._credentials[key] = replace(
                            record,
                            summary=record.summary.model_copy(
                                update={
                                    "state": CredentialState.REVOKED,
                                    "revoked_at": summary.issued_at,
                                }
                            ),
                        )
            self._credentials[summary.credential_id] = _CredentialRecord(
                organization_id=identity.organization_id,
                ingest_identity_id=identity.ingest_identity_id,
                summary=summary,
                token_digest=token_digest,
                secret_ciphertext=secret_ciphertext,
            )
            self._identities[(identity.organization_id, identity.ingest_identity_id)] = identity
            if request_key:
                self._credential_commands.add(receipt)
            return identity, summary

    def revoke_credential(
        self, *, organization_id: str, ingest_identity_id: str, credential_id: str, now: datetime
    ) -> RobotCredentialSummary | None:
        with self._lock:
            record = self._credentials.get(credential_id)
            if record is None or (
                record.organization_id,
                record.ingest_identity_id,
            ) != (organization_id, ingest_identity_id):
                return None
            if record.summary.state is CredentialState.REVOKED:
                return record.summary
            summary = record.summary.model_copy(
                update={"state": CredentialState.REVOKED, "revoked_at": now}
            )
            self._credentials[credential_id] = _CredentialRecord(
                organization_id=record.organization_id,
                ingest_identity_id=record.ingest_identity_id,
                summary=summary,
                token_digest=record.token_digest,
                secret_ciphertext=record.secret_ciphertext,
                deleted_at=record.deleted_at,
            )
            return summary

    def list_credentials(
        self, organization_id: str, ingest_identity_id: str
    ) -> tuple[RobotCredentialSummary, ...]:
        with self._lock:
            return tuple(
                sorted(
                    (
                        record.summary
                        for record in self._credentials.values()
                        if record.organization_id == organization_id
                        and record.ingest_identity_id == ingest_identity_id
                        and record.deleted_at is None
                    ),
                    key=lambda item: item.credential_version,
                    reverse=True,
                )
            )

    def credential_record(
        self, organization_id: str, ingest_identity_id: str, credential_id: str
    ) -> _CredentialRecord | None:
        with self._lock:
            record = self._credentials.get(credential_id)
            if (
                record
                and record.deleted_at is None
                and (record.organization_id, record.ingest_identity_id)
                == (organization_id, ingest_identity_id)
            ):
                return record
            return None

    def cache_credential_secret(
        self, auth: RobotIngestAuthContext, token_digest: str, ciphertext: str, now: datetime
    ) -> None:
        with self._lock:
            record = self.credential_record(
                auth.organization_id, auth.ingest_identity_id, auth.credential_id
            )
            identity = self.get_identity(auth.organization_id, auth.ingest_identity_id)
            if (
                record
                and identity
                and identity.state is IdentityState.ENABLED
                and record.token_digest == token_digest
                and record.secret_ciphertext is None
                and record.summary.state is CredentialState.ACTIVE
                and (record.summary.expires_at is None or record.summary.expires_at > now)
            ):
                self._credentials[auth.credential_id] = replace(
                    record,
                    secret_ciphertext=ciphertext,
                    summary=record.summary.model_copy(update={"reveal_available": True}),
                )

    def delete_credential(
        self, organization_id: str, ingest_identity_id: str, credential_id: str, now: datetime
    ) -> bool:
        with self._lock:
            record = self._credentials.get(credential_id)
            if record is None or (record.organization_id, record.ingest_identity_id) != (
                organization_id,
                ingest_identity_id,
            ):
                return False
            if record.deleted_at is not None:
                return True
            if record.summary.state is CredentialState.ACTIVE and (
                record.summary.expires_at is None or record.summary.expires_at > now
            ):
                raise RobotIngestConflict("revoke credential before deleting")
            self._credentials[credential_id] = replace(
                record,
                secret_ciphertext=None,
                deleted_at=now,
                summary=record.summary.model_copy(
                    update={
                        "state": CredentialState.REVOKED,
                        "revoked_at": record.summary.revoked_at or now,
                        "reveal_available": False,
                    }
                ),
            )
            return True

    def authenticate(
        self, *, credential_id: str, token_digest: str, now: datetime
    ) -> AuthenticationResult:
        import hmac

        with self._lock:
            record = self._credentials.get(credential_id)
            if record is None or not hmac.compare_digest(record.token_digest, token_digest):
                return AuthenticationResult(None, "ROBOT_CREDENTIAL_INVALID")
            summary = record.summary
            key = (record.organization_id, record.ingest_identity_id)
            identity = self._identities.get(key)
            failure = (
                "ROBOT_CREDENTIAL_REVOKED"
                if summary.state is CredentialState.REVOKED
                else "ROBOT_CREDENTIAL_EXPIRED"
                if summary.expires_at and summary.expires_at <= now
                else None
            )
            if failure:
                if identity and identity.state is IdentityState.ENABLED:
                    self._identities[key] = identity.model_copy(
                        update={
                            "last_auth_failure_at": now,
                            "last_auth_failure_code": failure,
                        }
                    )
                return AuthenticationResult(None, failure)
            if identity is None or identity.state is IdentityState.DISABLED:
                return AuthenticationResult(None, "ROBOT_IDENTITY_DISABLED")
            authenticated_summary = summary.model_copy(update={"last_authenticated_at": now})
            self._credentials[credential_id] = _CredentialRecord(
                organization_id=record.organization_id,
                ingest_identity_id=record.ingest_identity_id,
                summary=authenticated_summary,
                token_digest=record.token_digest,
                secret_ciphertext=record.secret_ciphertext,
                deleted_at=record.deleted_at,
            )
            observed = identity.model_copy(
                update={"last_authenticated_at": now, "last_seen_at": now, "updated_at": now}
            )
            self._identities[(identity.organization_id, identity.ingest_identity_id)] = observed
            return AuthenticationResult(
                RobotIngestAuthContext(
                    organization_id=observed.organization_id,
                    authenticated_robot_id=observed.robot_id,
                    ingest_identity_id=observed.ingest_identity_id,
                    credential_id=summary.credential_id,
                    credential_version=summary.credential_version,
                    allowed_transports=observed.allowed_transports,
                    allowed_formats=observed.allowed_formats,
                    upload_policy=observed.upload_policy,
                ),
                secret_missing=record.secret_ciphertext is None,
            )

    def resolve_upload_target(self, collection_task_id: str) -> UploadTarget | None:
        with self._lock:
            return self._targets.get(collection_task_id)

    def resolve_collection_job(
        self,
        *,
        target: UploadTarget,
        robot_id: str,
        collection_job_id: str | None,
        generated_collection_job_id: str,
        now: datetime,
    ) -> str:
        del now
        with self._lock:
            if collection_job_id is not None:
                existing = self._jobs.get(collection_job_id)
                if existing is None or existing != (target, robot_id):
                    raise RobotIngestConflict("collection job does not match task and robot")
                return collection_job_id
            for job_id, value in self._jobs.items():
                if value == (target, robot_id):
                    return job_id
            self._jobs[generated_collection_job_id] = (target, robot_id)
            return generated_collection_job_id

    def create_upload(self, upload: RobotIngestUpload) -> RobotIngestUpload:
        key = (
            upload.ingest_identity_id,
            upload.target.collection_task_id,
            upload.client_upload_id,
        )
        with self._lock:
            if upload.upload_id in self._uploads or key in self._upload_identity:
                raise RobotIngestConflict("upload already exists")
            self._uploads[upload.upload_id] = upload
            self._upload_identity[key] = upload.upload_id
        return upload

    def save_upload(self, upload: RobotIngestUpload) -> RobotIngestUpload:
        with self._lock:
            if upload.upload_id not in self._uploads:
                raise KeyError(upload.upload_id)
            _require_writable_upload(self._uploads[upload.upload_id].state, upload.state)
            self._uploads[upload.upload_id] = upload
        return upload

    def cancel_upload_locked(
        self,
        scope: tuple[str, str, str],
        upload_id: str,
        cancel: Callable[[RobotIngestUpload], RobotIngestUpload],
    ) -> RobotIngestUpload | None:
        with self._lock:
            current = self._uploads.get(upload_id)
            if (
                current is None
                or (
                    current.target.organization_id,
                    current.target.project_id,
                    current.target.region_code,
                )
                != scope
            ):
                return None
            updated = cancel(current)
            self._uploads[upload_id] = updated
            return updated

    def get_upload(
        self, organization_id: str, upload_id: str, ingest_identity_id: str
    ) -> RobotIngestUpload | None:
        with self._lock:
            upload = self._uploads.get(upload_id)
            if (
                upload is None
                or upload.target.organization_id != organization_id
                or upload.ingest_identity_id != ingest_identity_id
            ):
                return None
            return upload

    def find_upload(
        self,
        *,
        organization_id: str,
        ingest_identity_id: str,
        collection_task_id: str,
        client_upload_id: str,
    ) -> RobotIngestUpload | None:
        with self._lock:
            upload_id = self._upload_identity.get(
                (ingest_identity_id, collection_task_id, client_upload_id)
            )
            upload = None if upload_id is None else self._uploads[upload_id]
            return (
                upload
                if upload is not None and upload.target.organization_id == organization_id
                else None
            )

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
    ) -> tuple[RobotIngestUpload, ...]:
        with self._lock:
            return tuple(
                sorted(
                    (
                        upload
                        for upload in self._uploads.values()
                        if upload.target.organization_id == organization_id
                        and (project_id is None or upload.target.project_id == project_id)
                        and (region_code is None or upload.target.region_code == region_code)
                        and (robot_id is None or upload.authenticated_robot_id == robot_id)
                        and (
                            collection_task_id is None
                            or upload.target.collection_task_id == collection_task_id
                        )
                        and (source_format is None or upload.source_format == source_format)
                        and (created_from is None or upload.created_at >= created_from)
                        and (created_to is None or upload.created_at < created_to)
                    ),
                    key=lambda item: (item.created_at, item.upload_id),
                    reverse=True,
                )
            )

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
    ) -> RobotIngestUpload:
        del manifest_key, storage_prefix, content_hash, adapter_name, processing_status
        with self._lock:
            current = self._uploads[upload.upload_id]
            if current.state is UploadState.COMMITTED:
                return current
            _require_writable_upload(current.state, UploadState.COMMITTED)
            committed = upload.model_copy(
                update={
                    "raw_source_id": raw_source_id,
                    "state": UploadState.COMMITTED,
                    "committed_at": now,
                    "updated_at": now,
                }
            )
            self._uploads[upload.upload_id] = committed
            identity = self._identities[(upload.target.organization_id, upload.ingest_identity_id)]
            self._identities[(identity.organization_id, identity.ingest_identity_id)] = (
                identity.model_copy(update={"last_upload_at": now, "updated_at": now})
            )
            return committed

    def append_attempt(self, attempt: RobotIngestAttempt) -> None:
        with self._lock:
            self._attempts.append(attempt)

    def save_episode_results(
        self,
        *,
        upload: RobotIngestUpload,
        items: tuple[RobotIngestEpisodeResult, ...],
    ) -> tuple[RobotIngestEpisodeResult, ...]:
        if upload.raw_source_id is None:
            raise ValueError("Episode results require a committed Raw source")
        with self._lock:
            existing = self._episode_results.get(upload.upload_id, ())
            if existing and {item.episode_id: item.source_episode_index for item in existing} != {
                item.episode_id: item.source_episode_index for item in items
            }:
                raise RobotIngestConflict("Episode identity set is immutable")
            self._episode_results[upload.upload_id] = items
        return items

    def list_episode_results(
        self,
        *,
        organization_id: str,
        project_id: str,
        region_code: str,
        upload_id: str,
    ) -> tuple[RobotIngestEpisodeResult, ...]:
        with self._lock:
            upload = self._uploads.get(upload_id)
            if upload is None or (
                upload.target.organization_id,
                upload.target.project_id,
                upload.target.region_code,
            ) != (organization_id, project_id, region_code):
                return ()
            return self._episode_results.get(upload_id, ())

    def list_attempts(
        self,
        *,
        organization_id: str,
        project_id: str | None = None,
        region_code: str | None = None,
        robot_id: str | None = None,
    ) -> tuple[RobotIngestAttempt, ...]:
        with self._lock:
            return tuple(
                sorted(
                    (
                        item
                        for item in self._attempts
                        if item.organization_id == organization_id
                        and (
                            project_id is None
                            or item.project_id is None
                            or item.project_id == project_id
                        )
                        and (
                            region_code is None
                            or item.region_code is None
                            or item.region_code == region_code
                        )
                        and (
                            robot_id is None
                            or item.authenticated_robot_id == robot_id
                            or item.request_robot_id == robot_id
                        )
                    ),
                    key=lambda item: (item.occurred_at, item.attempt_id),
                    reverse=True,
                )
            )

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
    ) -> RobotIngestStatistics:
        uploads = self.list_uploads(
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            robot_id=robot_id,
            collection_task_id=collection_task_id,
            source_format=source_format,
            created_from=created_from,
            created_to=created_to,
        )
        committed = [item for item in uploads if item.state is UploadState.COMMITTED]
        attempts = tuple(
            item
            for item in self.list_attempts(
                organization_id=organization_id,
                project_id=project_id,
                region_code=region_code,
                robot_id=robot_id,
            )
            if (collection_task_id is None or item.collection_task_id == collection_task_id)
            and (source_format is None or item.source_format == source_format)
            and (created_from is None or item.occurred_at >= created_from)
            and (created_to is None or item.occurred_at < created_to)
        )

        def episode_count(item: RobotIngestUpload) -> int:
            return (
                item.verified_episode_count
                if item.verified_episode_count is not None
                else item.derived_episode_count
            )

        def capture_duration_ns(item: RobotIngestUpload) -> int:
            # Cameras in one Raw capture run concurrently, so their durations must not
            # be summed. Prefer the longest trusted Adapter observation and fall back
            # to the manifest interval only until processing has produced one.
            verified = [
                metric.verified_duration_ns
                for metric in item.camera_verification
                if metric.verified_duration_ns is not None
            ]
            if verified:
                return max(verified)
            return int((item.capture_ended_at - item.capture_started_at).total_seconds() * 1e9)

        def explicit_qc(item: RobotIngestUpload) -> bool:
            return (
                item.qc_pass_episode_count
                + item.qc_risk_episode_count
                + item.qc_reject_episode_count
                > 0
            )

        pass_count = sum(
            item.qc_pass_episode_count if explicit_qc(item) else episode_count(item)
            for item in committed
            if item.quality_status.value == "PASS" or item.qc_pass_episode_count > 0
        )
        risk_count = sum(
            item.qc_risk_episode_count if explicit_qc(item) else episode_count(item)
            for item in committed
            if item.quality_status.value == "RISK" or item.qc_risk_episode_count > 0
        )
        reject_count = sum(
            item.qc_reject_episode_count if explicit_qc(item) else episode_count(item)
            for item in committed
            if item.quality_status.value == "REJECT" or item.qc_reject_episode_count > 0
        )
        evaluated = pass_count + risk_count + reject_count
        frame_count = sum(
            item.verified_frame_count
            or sum(metric.verified_frame_count or 0 for metric in item.camera_verification)
            for item in committed
        )
        return RobotIngestStatistics(
            robot_id=robot_id,
            upload_batch_count=len(uploads),
            committed_raw_count=len(committed),
            episode_count=sum(episode_count(item) for item in committed),
            frame_count=frame_count,
            sample_count=sum(item.verified_sample_count for item in committed),
            capture_duration_ns=sum(capture_duration_ns(item) for item in committed),
            raw_bytes=sum(item.total_bytes for item in committed),
            qc_pass_count=pass_count,
            qc_risk_count=risk_count,
            qc_reject_count=reject_count,
            technical_failure_count=sum(
                item.outcome in {AttemptOutcome.REJECTED, AttemptOutcome.FAILED}
                for item in attempts
            ),
            qualified_rate=None if evaluated == 0 else pass_count / evaluated,
            evaluated_episode_count=evaluated,
        )
