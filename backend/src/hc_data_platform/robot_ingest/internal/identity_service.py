"""Identity and credential management methods for RobotIngestService."""

import hashlib
import hmac
import re
import secrets
from collections.abc import Callable
from datetime import datetime
from uuid import NAMESPACE_URL, uuid4, uuid5

from hc_data_platform.core.context import select_organization_scope
from hc_data_platform.core.errors import ProblemException, problem
from hc_data_platform.security.auth import AuthContext
from hc_data_platform.security.scope import ScopeGuard

from ..models import (
    CreateRobotIngestIdentity,
    CredentialState,
    IdentityState,
    IssueCredentialCommand,
    IssuedRobotCredential,
    RobotCredentialSummary,
    RobotIdentityEnvelope,
    RobotIdentityList,
    RobotIngestAuthContext,
    RobotIngestIdentity,
    UpdateRobotIngestIdentity,
)
from ..repository import (
    RobotIngestConflict,
    RobotIngestIdentityMissing,
)

Clock = Callable[[], datetime]
_TOKEN_PATTERN = re.compile(r"^hcri_([0-9a-f]{32})\.([A-Za-z0-9_-]{32,256})$")
_UPLOAD_NAMESPACE = uuid5(NAMESPACE_URL, "hc-data-platform/robot-ingest/upload")
_JOB_NAMESPACE = uuid5(NAMESPACE_URL, "hc-data-platform/robot-ingest/collection-job")
_RAW_NAMESPACE = uuid5(NAMESPACE_URL, "hc-data-platform/robot-ingest/raw-source")


class _RobotIdentityServiceMixin:
    def create_identity(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        command: CreateRobotIngestIdentity,
    ) -> RobotIdentityEnvelope:
        self._authorize_admin(auth, organization_id, project_id)
        now = self._clock()
        existing = self.repository.find_identity(organization_id, command.robot_id)
        if existing is not None:
            return RobotIdentityEnvelope(data=existing)
        identity = RobotIngestIdentity(
            ingest_identity_id=f"rii-{uuid4().hex}",
            organization_id=organization_id,
            robot_id=command.robot_id,
            display_name=command.display_name,
            allowed_transports=tuple(sorted(set(command.allowed_transports))),
            allowed_formats=tuple(sorted(set(command.allowed_formats))),
            upload_policy=command.upload_policy,
            created_at=now,
            updated_at=now,
            observation_started_at=now,
        )
        try:
            saved = self.repository.create_identity(identity)
        except RobotIngestConflict as exc:
            existing = self.repository.find_identity(organization_id, command.robot_id)
            if existing is not None:
                return RobotIdentityEnvelope(data=existing)
            raise problem(
                status=409,
                code="ROBOT_INGEST_IDENTITY_CONFLICT",
                title="Robot upload identity already exists",
                detail="This robot already has a platform upload identity.",
            ) from exc
        return RobotIdentityEnvelope(data=saved)

    def list_identities(
        self, *, auth: AuthContext, organization_id: str, project_id: str
    ) -> RobotIdentityList:
        self._authorize_admin(auth, organization_id, project_id, manage=False)
        return RobotIdentityList(items=self.repository.list_identities(organization_id))

    def get_identity(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        ingest_identity_id: str,
    ) -> RobotIdentityEnvelope:
        self._authorize_admin(auth, organization_id, project_id, manage=False)
        return RobotIdentityEnvelope(
            data=self._require_identity(organization_id, ingest_identity_id)
        )

    def update_identity(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        ingest_identity_id: str,
        command: UpdateRobotIngestIdentity,
    ) -> RobotIdentityEnvelope:
        self._authorize_admin(auth, organization_id, project_id)
        if not command.allowed_formats or not command.allowed_transports:
            raise problem(
                status=422,
                code="ROBOT_INGEST_PERMISSIONS_EMPTY",
                title="Robot upload permissions are empty",
                detail="Keep at least one approved format and transport.",
            )
        current = self._require_identity(organization_id, ingest_identity_id)
        updated = current.model_copy(
            update={
                "allowed_transports": tuple(sorted(set(command.allowed_transports))),
                "allowed_formats": tuple(sorted(set(command.allowed_formats))),
                "upload_policy": command.upload_policy,
                "updated_at": self._clock(),
            }
        )
        return RobotIdentityEnvelope(
            data=self._save_identity(
                updated,
                changed_fields=(
                    "allowed_transports",
                    "allowed_formats",
                    "upload_policy",
                    "updated_at",
                ),
            )
        )

    def set_identity_state(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        ingest_identity_id: str,
        state: IdentityState,
    ) -> RobotIdentityEnvelope:
        self._authorize_admin(auth, organization_id, project_id)
        current = self._require_identity(organization_id, ingest_identity_id)
        if current.state is state:
            return RobotIdentityEnvelope(data=current)
        updated = current.model_copy(update={"state": state, "updated_at": self._clock()})
        return RobotIdentityEnvelope(
            data=self._save_identity(updated, changed_fields=("state", "updated_at"))
        )

    def delete_identity(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        ingest_identity_id: str,
    ) -> None:
        self._authorize_admin(auth, organization_id, project_id)
        if not self.repository.delete_identity(organization_id, ingest_identity_id, self._clock()):
            raise self._identity_not_found()

    def issue_credential(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        ingest_identity_id: str,
        command: IssueCredentialCommand,
        only_if_missing: bool = False,
    ) -> RobotIdentityEnvelope:
        self._authorize_admin(auth, organization_id, project_id)
        current = self._require_identity(organization_id, ingest_identity_id)
        now = self._clock()
        if command.expires_at is not None and command.expires_at <= now:
            raise problem(
                status=422,
                code="ROBOT_CREDENTIAL_EXPIRY_INVALID",
                title="Credential expiry is invalid",
                detail="Choose an expiry time in the future.",
            )
        credential_uuid = uuid4().hex
        credential_id = f"ric-{credential_uuid}"
        secret = secrets.token_urlsafe(48)
        token = f"hcri_{credential_uuid}.{secret}"
        token_prefix = f"hcri_{credential_uuid}.{secret[:8]}"
        revision = current.credential_revision + 1
        summary = RobotCredentialSummary(
            credential_id=credential_id,
            credential_version=revision,
            state=CredentialState.ACTIVE,
            token_prefix=token_prefix,
            issued_at=now,
            expires_at=command.expires_at,
        )
        updated = current.model_copy(update={"credential_revision": revision, "updated_at": now})
        try:
            updated, saved_summary = self.repository.issue_credential(
                identity=updated,
                summary=summary,
                token_digest=self._token_digest(token),
                revoke_previous=command.revoke_previous,
                only_if_missing=only_if_missing,
                request_key=command.idempotency_key,
                secret_ciphertext=self._credential_vault.seal(
                    organization_id, ingest_identity_id, credential_id, token
                ),
            )
        except RobotIngestIdentityMissing as exc:
            raise self._identity_not_found() from exc
        if saved_summary is None:
            return RobotIdentityEnvelope(data=updated)
        return RobotIdentityEnvelope(
            data=updated,
            credential=IssuedRobotCredential(
                credential_id=credential_id,
                credential_version=saved_summary.credential_version,
                token=token,
                token_prefix=token_prefix,
                issued_at=now,
                expires_at=command.expires_at,
            ),
        )

    def revoke_credential(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        ingest_identity_id: str,
        credential_id: str,
    ) -> RobotCredentialSummary:
        self._authorize_admin(auth, organization_id, project_id)
        self._require_identity(organization_id, ingest_identity_id)
        summary = self.repository.revoke_credential(
            organization_id=organization_id,
            ingest_identity_id=ingest_identity_id,
            credential_id=credential_id,
            now=self._clock(),
        )
        if summary is None:
            raise problem(
                status=404,
                code="ROBOT_CREDENTIAL_NOT_FOUND",
                title="Robot credential not found",
                detail="The requested credential does not exist for this identity.",
            )
        return summary

    def list_credentials(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        ingest_identity_id: str,
    ) -> tuple[RobotCredentialSummary, ...]:
        self._authorize_admin(auth, organization_id, project_id, manage=False)
        self._require_identity(organization_id, ingest_identity_id)
        now = self._clock()
        return tuple(
            summary.model_copy(update={"state": CredentialState.EXPIRED})
            if summary.state is CredentialState.ACTIVE
            and summary.expires_at is not None
            and summary.expires_at <= now
            else summary
            for summary in self.repository.list_credentials(organization_id, ingest_identity_id)
        )

    def reveal_credential(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        ingest_identity_id: str,
        credential_id: str,
    ) -> IssuedRobotCredential:
        self._authorize_admin(auth, organization_id, project_id)
        self._require_identity(organization_id, ingest_identity_id)
        record = self.repository.credential_record(
            organization_id, ingest_identity_id, credential_id
        )
        if record is None:
            raise problem(
                status=404,
                code="ROBOT_CREDENTIAL_NOT_FOUND",
                title="凭据不存在",
                detail="该凭据不存在或已经删除。",
            )
        summary = record.summary
        if summary.state is not CredentialState.ACTIVE or (
            summary.expires_at is not None and summary.expires_at <= self._clock()
        ):
            raise problem(
                status=409,
                code="ROBOT_CREDENTIAL_INACTIVE",
                title="凭据已失效",
                detail="已撤销或已过期的凭据可直接删除。",
            )
        if record.secret_ciphertext is None:
            raise problem(
                status=409,
                code="ROBOT_CREDENTIAL_LEGACY_SECRET_UNAVAILABLE",
                title="旧凭据尚未保存可查看内容",
                detail="旧版只保存摘要。设备下次成功连接后可再次查看；也可主动生成新凭据，旧凭据不会自动更换。",
            )
        token = self._credential_vault.reveal(
            organization_id, ingest_identity_id, credential_id, record.secret_ciphertext
        )
        if not hmac.compare_digest(self._token_digest(token), record.token_digest):
            raise problem(
                status=503,
                code="ROBOT_CREDENTIAL_VAULT_UNAVAILABLE",
                title="凭据暂时无法读取",
                detail="请检查服务端凭据加密配置后重试。",
            )
        return IssuedRobotCredential(
            credential_id=credential_id,
            credential_version=summary.credential_version,
            token=token,
            token_prefix=summary.token_prefix,
            issued_at=summary.issued_at,
            expires_at=summary.expires_at,
        )

    def delete_credential(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        ingest_identity_id: str,
        credential_id: str,
    ) -> None:
        self._authorize_admin(auth, organization_id, project_id)
        self._require_identity(organization_id, ingest_identity_id)
        try:
            found = self.repository.delete_credential(
                organization_id, ingest_identity_id, credential_id, self._clock()
            )
        except RobotIngestConflict as exc:
            raise problem(
                status=409,
                code="ROBOT_CREDENTIAL_STILL_ACTIVE",
                title="凭据仍然有效",
                detail="请先撤销该凭据，再执行删除。",
            ) from exc
        if not found:
            raise problem(
                status=404,
                code="ROBOT_CREDENTIAL_NOT_FOUND",
                title="凭据不存在",
                detail="当前身份下没有该凭据。",
            )

    def authenticate(self, token: str) -> RobotIngestAuthContext:
        parsed = _TOKEN_PATTERN.fullmatch(token)
        if parsed is None:
            raise self._authentication_problem()
        credential_id = f"ric-{parsed.group(1)}"
        result = self.repository.authenticate(
            credential_id=credential_id,
            token_digest=self._token_digest(token),
            now=self._clock(),
        )
        if result.context is None:
            raise self._authentication_problem(result.failure_code)
        if result.secret_missing:
            auth = result.context
            self.repository.cache_credential_secret(
                auth,
                self._token_digest(token),
                self._credential_vault.seal(
                    auth.organization_id, auth.ingest_identity_id, credential_id, token
                ),
                self._clock(),
            )
        return result.context

    def _authorize_admin(
        self,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        *,
        manage: bool = True,
    ) -> None:
        if auth.is_platform_admin:
            ScopeGuard.require(auth, project_id, organization_id=organization_id)
        elif not any(
            scoped_org == organization_id and scoped_project == project_id
            for scoped_org, scoped_project, _ in auth.organization_scope_triples
        ):
            raise problem(
                status=403,
                code="ORGANIZATION_SCOPE_DENIED",
                title="Organization access denied",
                detail="The selected project is outside the authenticated organization scope.",
            )
        auth.require_organization_capability(
            organization_id,
            "ingest_source.manage" if manage else "ingest_source.read",
        )
        select_organization_scope(organization_id)

    def _require_identity(
        self, organization_id: str, ingest_identity_id: str
    ) -> RobotIngestIdentity:
        identity = self.repository.get_identity(organization_id, ingest_identity_id)
        if identity is None:
            raise self._identity_not_found()
        return identity

    def _save_identity(
        self, identity: RobotIngestIdentity, *, changed_fields: tuple[str, ...]
    ) -> RobotIngestIdentity:
        try:
            return self.repository.save_identity(identity, changed_fields=changed_fields)
        except RobotIngestIdentityMissing as exc:
            raise self._identity_not_found() from exc

    @staticmethod
    def _identity_not_found() -> ProblemException:
        return problem(
            status=404,
            code="ROBOT_INGEST_IDENTITY_NOT_FOUND",
            title="Robot upload identity not found",
            detail="The requested robot upload identity does not exist.",
        )

    def _token_digest(self, token: str) -> str:
        return hmac.new(self._credential_key, token.encode("utf-8"), hashlib.sha256).hexdigest()

    @staticmethod
    def _authentication_problem(failure_code: str | None = None) -> ProblemException:
        safe_code = (
            failure_code
            if failure_code
            in {
                "ROBOT_CREDENTIAL_INVALID",
                "ROBOT_CREDENTIAL_REVOKED",
                "ROBOT_CREDENTIAL_EXPIRED",
                "ROBOT_IDENTITY_DISABLED",
            }
            else "ROBOT_CREDENTIAL_INVALID"
        )
        return problem(
            status=401,
            code=safe_code,
            title="Robot authentication failed",
            detail="The robot upload credential is not valid for inbound uploads.",
        )
