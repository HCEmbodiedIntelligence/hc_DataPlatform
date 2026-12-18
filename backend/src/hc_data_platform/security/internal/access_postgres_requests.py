"""PostgreSQL organization, membership, capability request, and audit methods."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime
from typing import Any, cast
from uuid import uuid4

from hc_data_platform.core.errors import problem

from ..access_models import (
    AccessAuditEvent,
    AccessRequestStatus,
    AccountAccessOverview,
    AccountAccessRequest,
    AccountNotificationKind,
    AccountNotificationResourceType,
    AccountOrganizationMembership,
    AccountProjectMembership,
    CapabilityRequest,
    MembershipRequest,
)
from ..access_repository import (
    DELIVERY_GRANTS,
    _account_principal_required,
    _not_found,
    _transition_conflict,
    can_approve_delivery,
    can_manage_project,
    check_grant_decision,
    require_independent_approval,
    require_project_manager,
    validate_transfer,
)
from ..auth import AuthContext
from ..governance import denied
from .access_postgres_support import (
    _CAPABILITY_COLUMNS,
    _MEMBERSHIP_COLUMNS,
    _ORGANIZATION_REQUEST_COLUMNS,
    _capability,
    _foreign_key_constraint_name,
    _membership,
    _organization_project_not_found,
    _organization_request,
    _PostgresAccessBase,
    _principal_uuid,
    _require_active_organization,
    _row,
)
from .governance_postgres import lock_project_enrollment, manages_org


class _PostgresRequestsMixin(_PostgresAccessBase):
    def list_organization_memberships(
        self, *, principal_id: str
    ) -> tuple[AccountOrganizationMembership, ...]:
        account_id = _principal_uuid(principal_id)
        if account_id is None:
            return ()
        with self._db() as (_, cursor):
            cursor.execute(
                """
                SELECT membership.organization_id,
                       COALESCE(directory.display_name, membership.organization_id)
                           AS organization_name
                FROM access_control.organization_memberships membership
                LEFT JOIN access_control.organization_join_codes directory
                  ON directory.organization_id = membership.organization_id
                WHERE membership.principal_id = %s::uuid AND membership.active
                ORDER BY membership.organization_id
                """,
                (account_id,),
            )
            return tuple(
                AccountOrganizationMembership(
                    organization_id=str(values["organization_id"]),
                    organization_name=str(values["organization_name"]),
                )
                for values in (_row(cursor, raw) for raw in cursor.fetchall())
            )

    def account_access_overview(self, *, principal_id: str) -> AccountAccessOverview:
        account_id = _principal_uuid(principal_id)
        if account_id is None:
            raise _not_found("account")
        with self._db() as (_, cursor):
            cursor.execute(
                """
                SELECT membership.organization_id,
                       COALESCE(directory.display_name, membership.organization_id)
                           AS organization_name
                FROM access_control.organization_memberships membership
                LEFT JOIN access_control.organization_join_codes directory
                  ON directory.organization_id = membership.organization_id
                WHERE membership.principal_id = %s::uuid AND membership.active
                ORDER BY membership.organization_id
                """,
                (account_id,),
            )
            organizations = tuple(
                AccountOrganizationMembership(
                    organization_id=str(values["organization_id"]),
                    organization_name=str(values["organization_name"]),
                )
                for values in (_row(cursor, raw) for raw in cursor.fetchall())
            )
            cursor.execute(
                """
                SELECT membership.organization_id,
                       COALESCE(directory.display_name, membership.organization_id)
                           AS organization_name,
                       membership.project_id
                FROM access_control.memberships membership
                LEFT JOIN access_control.organization_join_codes directory
                  ON directory.organization_id = membership.organization_id
                WHERE membership.principal_id = %s::uuid AND membership.active
                ORDER BY membership.organization_id, membership.project_id
                """,
                (account_id,),
            )
            projects = tuple(
                AccountProjectMembership(
                    organization_id=str(values["organization_id"]),
                    organization_name=str(values["organization_name"]),
                    project_id=str(values["project_id"]),
                    project_name=str(values["project_id"]),
                )
                for values in (_row(cursor, raw) for raw in cursor.fetchall())
            )
            cursor.execute(
                f"""
                SELECT {_ORGANIZATION_REQUEST_COLUMNS}
                FROM access_control.organization_membership_requests
                WHERE requester_id = %s::uuid
                """,
                (account_id,),
            )
            requests: list[AccountAccessRequest] = [
                _organization_request(cursor, raw) for raw in cursor.fetchall()
            ]
            cursor.execute(
                """
                SELECT request_id::text AS request_id, 'PROJECT' AS kind,
                       organization_id, project_id, ARRAY[]::text[] AS capability_keys,
                       status, reason, created_at, updated_at, revision
                FROM access_control.membership_requests
                WHERE requester_id = %s::uuid
                """,
                (account_id,),
            )
            requests.extend(_organization_request(cursor, raw) for raw in cursor.fetchall())
            cursor.execute(
                """
                SELECT request_id::text AS request_id, 'CAPABILITY' AS kind,
                       organization_id, project_id, capability_keys, expires_at, resource_id, replaces_request_id::text,
                       status, reason, created_at, updated_at, revision
                FROM access_control.capability_requests
                WHERE requester_id = %s::uuid
                """,
                (account_id,),
            )
            requests.extend(_organization_request(cursor, raw) for raw in cursor.fetchall())
            ordered = tuple(
                sorted(requests, key=lambda item: (item.created_at, item.request_id), reverse=True)
            )
            return AccountAccessOverview(
                organizations=organizations,
                projects=projects,
                requests=ordered,
                pending_request_count=sum(
                    item.status is AccessRequestStatus.PENDING for item in ordered
                ),
            )

    def create_organization_membership_request(
        self,
        *,
        auth: AuthContext,
        organization_id_or_join_code: str,
        reason: str,
        idempotency_key: str,
        request_id: str,
    ) -> AccountAccessRequest:
        principal_id = _principal_uuid(auth.subject_id)
        if principal_id is None:
            raise _account_principal_required()
        payload = {
            "organization_id_or_join_code": organization_id_or_join_code,
            "reason": reason,
        }
        with self._db() as (connection, cursor):
            repeated = self._begin_idempotency(
                cursor,
                principal_id,
                "organization-membership.create",
                idempotency_key,
                payload,
            )
            if repeated is not None:
                cursor.execute(
                    f"""
                    SELECT {_ORGANIZATION_REQUEST_COLUMNS}
                    FROM access_control.organization_membership_requests
                    WHERE request_id = %s::uuid AND requester_id = %s::uuid
                    """,
                    (repeated, principal_id),
                )
                raw = cursor.fetchone()
                if raw is None:
                    raise _not_found("organization_membership_request")
                connection.commit()
                return _organization_request(cursor, raw)
            cursor.execute(
                """
                SELECT organization_id
                FROM access_control.organization_join_codes
                WHERE (organization_id = %s AND allow_id_application) OR join_code = %s
                UNION
                SELECT organization_id
                FROM access_control.active_projects p
                WHERE organization_id = %s AND NOT EXISTS (SELECT 1 FROM access_control.organization_join_codes o WHERE o.organization_id=p.organization_id)
                LIMIT 1
                """,
                (
                    organization_id_or_join_code,
                    organization_id_or_join_code,
                    organization_id_or_join_code,
                ),
            )
            raw_organization = cursor.fetchone()
            if raw_organization is None:
                raise _not_found("organization")
            organization_id = str(_row(cursor, raw_organization)["organization_id"])
            cursor.execute(
                """
                SELECT 1
                FROM access_control.organization_memberships
                WHERE principal_id = %s::uuid AND organization_id = %s AND active
                """,
                (principal_id, organization_id),
            )
            if cursor.fetchone() is not None:
                raise problem(
                    status=409,
                    code="ORGANIZATION_MEMBERSHIP_ALREADY_ACTIVE",
                    title="Organization membership already active",
                    detail="The principal is already a member of this organization.",
                )
            cursor.execute(
                """
                SELECT 1
                FROM access_control.organization_membership_requests
                WHERE requester_id = %s::uuid AND organization_id = %s AND status = 'PENDING'
                """,
                (principal_id, organization_id),
            )
            if cursor.fetchone() is not None:
                raise problem(
                    status=409,
                    code="ORGANIZATION_MEMBERSHIP_REQUEST_ALREADY_PENDING",
                    title="Organization membership request already pending",
                    detail="A pending membership request already exists for this organization.",
                )
            access_request_id = str(uuid4())
            cursor.execute(
                f"""
                INSERT INTO access_control.organization_membership_requests (
                    request_id, organization_id, requester_id, status, reason
                ) VALUES (%s::uuid, %s, %s::uuid, 'PENDING', %s)
                RETURNING {_ORGANIZATION_REQUEST_COLUMNS}
                """,
                (access_request_id, organization_id, principal_id, reason),
            )
            raw = cursor.fetchone()
            if raw is None:
                raise RuntimeError("PostgreSQL did not return the organization request")
            item = _organization_request(cursor, raw)
            self._finish_idempotency(
                cursor,
                principal_id,
                "organization-membership.create",
                idempotency_key,
                item.request_id,
            )
            self._audit(
                cursor,
                scope_kind="PLATFORM",
                organization_id=organization_id,
                project_id=None,
                actor_id=principal_id,
                action="access.organization-membership.requested",
                resource_type="organization_membership_request",
                resource_id=item.request_id,
                request_id=request_id,
                outcome="SUCCEEDED",
                safe_details={"status": item.status.value, "requester_id": principal_id},
            )
            connection.commit()
            return item

    def decide_organization_membership_request(
        self,
        *,
        auth: AuthContext,
        access_request_id: str,
        target_status: AccessRequestStatus,
        reason: str | None,
        idempotency_key: str,
        request_id: str,
    ) -> AccountAccessRequest:
        if target_status not in {
            AccessRequestStatus.APPROVED,
            AccessRequestStatus.REJECTED,
            AccessRequestStatus.REVOKED,
        }:
            raise ValueError("unsupported organization membership transition")
        payload = {
            "request_id": access_request_id,
            "status": target_status.value,
            "reason": reason,
        }
        with self._db() as (connection, cursor):
            repeated = self._begin_idempotency(
                cursor,
                auth.subject_id,
                "organization-membership.decide",
                idempotency_key,
                payload,
            )
            request_key = repeated or access_request_id
            cursor.execute(
                f"""
                SELECT {_ORGANIZATION_REQUEST_COLUMNS}, requester_id::text AS requester_id
                FROM access_control.organization_membership_requests
                WHERE request_id = %s::uuid
                FOR UPDATE
                """,
                (request_key,),
            )
            raw = cursor.fetchone()
            if raw is None:
                raise _not_found("organization_membership_request")
            values = _row(cursor, raw)
            if not manages_org(cursor,auth,str(values["organization_id"]),lock=True):
                raise denied()
            requester_id = str(values.pop("requester_id"))
            if target_status is AccessRequestStatus.REVOKED and not auth.is_platform_admin:
                cursor.execute("""SELECT 1 FROM access_control.organization_memberships WHERE
                    principal_id=%s::uuid AND organization_id=%s AND active AND is_administrator FOR SHARE""",
                    (requester_id,values["organization_id"]))
                if cursor.fetchone(): raise denied()
            values["capability_keys"] = tuple(cast(Sequence[str], values["capability_keys"]))
            item = AccountAccessRequest.model_validate(values)
            require_independent_approval(auth, requester_id, target_status)
            if repeated is not None or item.status is target_status:
                self._finish_idempotency(
                    cursor,
                    auth.subject_id,
                    "organization-membership.decide",
                    idempotency_key,
                    item.request_id,
                )
                connection.commit()
                return item
            expected = (
                AccessRequestStatus.APPROVED
                if target_status is AccessRequestStatus.REVOKED
                else AccessRequestStatus.PENDING
            )
            if item.status is not expected:
                raise _transition_conflict(item.status)
            cursor.execute(
                f"""
                UPDATE access_control.organization_membership_requests
                SET status = %s, decided_by = %s, decision_reason = %s,
                    updated_at = now(), revision = revision + 1
                WHERE request_id = %s::uuid AND revision = %s
                RETURNING {_ORGANIZATION_REQUEST_COLUMNS}
                """,
                (
                    target_status.value,
                    auth.subject_id,
                    reason,
                    item.request_id,
                    item.revision,
                ),
            )
            raw_updated = cursor.fetchone()
            if raw_updated is None:
                raise _transition_conflict(item.status)
            updated = _organization_request(cursor, raw_updated)
            if target_status is AccessRequestStatus.APPROVED:
                cursor.execute(
                    """
                    INSERT INTO access_control.organization_memberships (
                        principal_id, organization_id, source_request_id, active, activated_by
                    ) VALUES (%s::uuid, %s, %s::uuid, true, %s)
                    ON CONFLICT (principal_id, organization_id) DO UPDATE SET
                        source_request_id = EXCLUDED.source_request_id,
                        active = true,
                        activated_at = now(),
                        activated_by = EXCLUDED.activated_by,
                        revoked_at = NULL,
                        revoked_by = NULL
                    """,
                    (requester_id, item.organization_id, item.request_id, auth.subject_id),
                )
                self._bump_revision(cursor, requester_id)
            elif target_status is AccessRequestStatus.REVOKED:
                cursor.execute(
                    """
                    UPDATE access_control.organization_memberships
                    SET active = false, revoked_at = now(), revoked_by = %s
                    WHERE principal_id = %s::uuid AND organization_id = %s AND active
                    """,
                    (auth.subject_id, requester_id, item.organization_id),
                )
                cursor.execute(
                    """
                    UPDATE access_control.memberships
                    SET active = false, revoked_at = now(), revoked_by = %s
                    WHERE principal_id = %s::uuid AND organization_id = %s AND active
                    """,
                    (auth.subject_id, requester_id, item.organization_id),
                )
                cursor.execute(
                    """
                    UPDATE access_control.capability_grants
                    SET active = false, revoked_at = now(), revoked_by = %s
                    WHERE principal_id = %s::uuid AND organization_id = %s AND active
                    """,
                    (auth.subject_id, requester_id, item.organization_id),
                )
                self._bump_revision(cursor, requester_id)
            self._finish_idempotency(
                cursor,
                auth.subject_id,
                "organization-membership.decide",
                idempotency_key,
                item.request_id,
            )
            connection.commit()
            return updated

    def withdraw_organization_membership_request(
        self,
        *,
        auth: AuthContext,
        access_request_id: str,
        idempotency_key: str,
        request_id: str,
    ) -> AccountAccessRequest:
        payload = {"request_id": access_request_id}
        with self._db() as (connection, cursor):
            repeated = self._begin_idempotency(
                cursor,
                auth.subject_id,
                "organization-membership.withdraw",
                idempotency_key,
                payload,
            )
            request_key = repeated or access_request_id
            cursor.execute(
                f"""
                SELECT {_ORGANIZATION_REQUEST_COLUMNS}
                FROM access_control.organization_membership_requests
                WHERE request_id = %s::uuid AND requester_id = %s::uuid
                FOR UPDATE
                """,
                (request_key, auth.subject_id),
            )
            raw = cursor.fetchone()
            if raw is None:
                raise _not_found("organization_membership_request")
            item = _organization_request(cursor, raw)
            if repeated is not None:
                connection.commit()
                return item
            if item.status is not AccessRequestStatus.PENDING:
                raise _transition_conflict(item.status)
            cursor.execute(
                f"""
                UPDATE access_control.organization_membership_requests
                SET status = 'WITHDRAWN', updated_at = now(), revision = revision + 1
                WHERE request_id = %s::uuid AND revision = %s
                RETURNING {_ORGANIZATION_REQUEST_COLUMNS}
                """,
                (item.request_id, item.revision),
            )
            raw_updated = cursor.fetchone()
            if raw_updated is None:
                raise _transition_conflict(item.status)
            updated = _organization_request(cursor, raw_updated)
            self._finish_idempotency(
                cursor,
                auth.subject_id,
                "organization-membership.withdraw",
                idempotency_key,
                item.request_id,
            )
            self._audit(
                cursor,
                scope_kind="PLATFORM",
                organization_id=item.organization_id,
                project_id=None,
                actor_id=auth.subject_id,
                action="access.organization-membership.withdrawn",
                resource_type="organization_membership_request",
                resource_id=item.request_id,
                request_id=request_id,
                outcome="SUCCEEDED",
                safe_details={"status": updated.status.value},
            )
            connection.commit()
            return updated

    def create_membership_request(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        reason: str | None,
        idempotency_key: str,
        request_id: str,
    ) -> MembershipRequest:
        principal_id = _principal_uuid(auth.subject_id)
        if principal_id is None:
            raise _account_principal_required()
        payload = {
            "organization_id": organization_id,
            "project_id": project_id,
            "reason": reason,
        }
        with self._db() as (connection, cursor):
            try:
                repeated = self._begin_idempotency(
                    cursor, auth.subject_id, "membership.create", idempotency_key, payload
                )
                if repeated is not None:
                    result = self._get_project_request(cursor, "membership_request", organization_id, project_id, repeated)
                    connection.commit()
                    return result
                lock_project_enrollment(cursor, organization_id, project_id, principal_id)
                _require_active_organization(cursor, principal_id, organization_id)
                cursor.execute(
                    """
                    SELECT 1 FROM access_control.memberships
                    WHERE principal_id = %s::uuid
                      AND organization_id = %s
                      AND project_id = %s
                      AND active
                    """,
                    (principal_id, organization_id, project_id),
                )
                if cursor.fetchone() is not None:
                    raise problem(
                        status=409,
                        code="MEMBERSHIP_ALREADY_ACTIVE",
                        title="Membership already active",
                        detail="The principal is already a member of this project.",
                    )
                access_request_id = str(uuid4())
                cursor.execute(
                    f"""
                    INSERT INTO access_control.membership_requests (
                        request_id, organization_id, project_id, requester_id, status, reason
                    ) VALUES (%s::uuid, %s, %s, %s::uuid, 'PENDING', %s)
                    RETURNING {_MEMBERSHIP_COLUMNS}
                    """,
                    (access_request_id, organization_id, project_id, principal_id, reason),
                )
                raw = cursor.fetchone()
                if raw is None:
                    raise RuntimeError("PostgreSQL did not return the membership request")
                item = _membership(cursor, raw)
                self._finish_idempotency(
                    cursor, auth.subject_id, "membership.create", idempotency_key, item.request_id
                )
                self._audit_membership(
                    cursor, item, auth.subject_id, "access.membership.requested", request_id
                )
                connection.commit()
                return item
            except Exception as exc:
                connection.rollback()
                constraint_name = _foreign_key_constraint_name(exc)
                if constraint_name == "membership_requests_requester_id_fkey":
                    raise _account_principal_required() from exc
                if constraint_name == "membership_requests_organization_project_fk":
                    raise _organization_project_not_found() from exc
                if getattr(exc, "sqlstate", None) == "23505":
                    raise problem(
                        status=409,
                        code="MEMBERSHIP_REQUEST_ALREADY_PENDING",
                        title="Membership request already pending",
                        detail="A pending membership request already exists for this project.",
                    ) from exc
                raise

    def list_membership_requests(
        self, *, auth: AuthContext, organization_id: str, project_id: str
    ) -> tuple[MembershipRequest, ...]:
        manager = can_manage_project(auth, project_id, organization_id)
        principal_id = _principal_uuid(auth.subject_id)
        if not manager and principal_id is None:
            return ()
        with self._db() as (_, cursor):
            if manager:
                cursor.execute(
                    f"""
                    SELECT {_MEMBERSHIP_COLUMNS}
                    FROM access_control.membership_requests
                    WHERE organization_id = %s AND project_id = %s
                    ORDER BY created_at DESC, request_id DESC
                    """,
                    (organization_id, project_id),
                )
            else:
                cursor.execute(
                    f"""
                    SELECT {_MEMBERSHIP_COLUMNS}
                    FROM access_control.membership_requests
                    WHERE organization_id = %s AND project_id = %s AND requester_id = %s::uuid
                    ORDER BY created_at DESC, request_id DESC
                    """,
                    (organization_id, project_id, principal_id),
                )
            return tuple(_membership(cursor, raw) for raw in cursor.fetchall())

    def get_membership_request(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        access_request_id: str,
    ) -> MembershipRequest:
        manager = can_manage_project(auth, project_id, organization_id)
        principal_id = _principal_uuid(auth.subject_id)
        if not manager and principal_id is None:
            raise _not_found("membership_request")
        with self._db() as (_, cursor):
            if manager:
                cursor.execute(
                    f"""
                    SELECT {_MEMBERSHIP_COLUMNS}
                    FROM access_control.membership_requests
                    WHERE request_id = %s::uuid AND organization_id = %s AND project_id = %s
                    """,
                    (access_request_id, organization_id, project_id),
                )
            else:
                cursor.execute(
                    f"""
                    SELECT {_MEMBERSHIP_COLUMNS}
                    FROM access_control.membership_requests
                    WHERE request_id = %s::uuid AND organization_id = %s AND project_id = %s
                      AND requester_id = %s::uuid
                    """,
                    (access_request_id, organization_id, project_id, principal_id),
                )
            raw = cursor.fetchone()
            if raw is None:
                raise _not_found("membership_request")
            return _membership(cursor, raw)

    def decide_membership_request(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        access_request_id: str,
        target_status: AccessRequestStatus,
        reason: str | None,
        idempotency_key: str,
        request_id: str,
    ) -> MembershipRequest:
        require_project_manager(auth, project_id, organization_id)
        payload = {
            "organization_id": organization_id,
            "request_id": access_request_id,
            "status": target_status.value,
            "reason": reason,
        }
        with self._db() as (connection, cursor):
            repeated = self._begin_idempotency(
                cursor, auth.subject_id, "membership.decide", idempotency_key, payload
            )
            if repeated is not None:
                item = self._get_project_request(cursor, "membership_request", organization_id, project_id, repeated)
                connection.commit()
                return item
            item = self._get_project_request(
                cursor, "membership_request", organization_id, project_id, access_request_id, lock=True
            )
            if target_status is AccessRequestStatus.REVOKED and not manages_org(cursor, auth, organization_id, lock=True):
                cursor.execute("""SELECT is_administrator FROM access_control.memberships WHERE
                    principal_id=%s::uuid AND organization_id=%s AND project_id=%s AND active FOR UPDATE""",
                    (item.requester_id, organization_id, project_id))
                row = cursor.fetchone()
                if row and _row(cursor, row)["is_administrator"]:
                    raise denied()
            require_independent_approval(auth, item.requester_id, target_status, project_organization=organization_id)
            if item.status is target_status:
                self._finish_idempotency(
                    cursor, auth.subject_id, "membership.decide", idempotency_key, item.request_id
                )
                connection.commit()
                return item
            expected = (
                AccessRequestStatus.APPROVED
                if target_status is AccessRequestStatus.REVOKED
                else AccessRequestStatus.PENDING
            )
            if item.status is not expected:
                raise _transition_conflict(item.status)
            cursor.execute(
                f"""
                UPDATE access_control.membership_requests
                SET status = %s, decided_by = %s, decision_reason = %s,
                    updated_at = now(), revision = revision + 1
                WHERE request_id = %s::uuid AND revision = %s
                RETURNING {_MEMBERSHIP_COLUMNS}
                """,
                (target_status.value, auth.subject_id, reason, item.request_id, item.revision),
            )
            raw = cursor.fetchone()
            if raw is None:
                raise problem(
                    status=409,
                    code="ACCESS_REQUEST_CONCURRENT_UPDATE",
                    title="Access request changed concurrently",
                    detail="Reload the request before deciding it again.",
                )
            updated = _membership(cursor, raw)
            if target_status is AccessRequestStatus.APPROVED:
                _require_active_organization(cursor, item.requester_id, organization_id)
                cursor.execute(
                    """
                    INSERT INTO access_control.memberships (
                        principal_id, organization_id, project_id, source_request_id, active,
                        activated_by, revoked_at, revoked_by
                    ) VALUES (%s::uuid, %s, %s, %s::uuid, true, %s, NULL, NULL)
                    ON CONFLICT (principal_id, organization_id, project_id) DO UPDATE SET
                        source_request_id = EXCLUDED.source_request_id,
                        active = true,
                        activated_at = now(),
                        activated_by = EXCLUDED.activated_by,
                        revoked_at = NULL,
                        revoked_by = NULL
                    """,
                    (
                        item.requester_id,
                        organization_id,
                        project_id,
                        item.request_id,
                        auth.subject_id,
                    ),
                )
                self._bump_revision(cursor, item.requester_id)
            elif target_status is AccessRequestStatus.REVOKED:
                cursor.execute(
                    """
                    UPDATE access_control.memberships
                    SET active = false, revoked_at = now(), revoked_by = %s
                    WHERE principal_id = %s::uuid
                      AND organization_id = %s
                      AND project_id = %s
                      AND active
                    """,
                    (auth.subject_id, item.requester_id, organization_id, project_id),
                )
                cursor.execute(
                    """
                    UPDATE access_control.capability_grants
                    SET active = false, revoked_at = now(), revoked_by = %s
                    WHERE principal_id = %s::uuid
                      AND organization_id = %s
                      AND project_id = %s
                      AND active
                    """,
                    (auth.subject_id, item.requester_id, organization_id, project_id),
                )
                cursor.execute(
                    """
                    UPDATE access_control.capability_requests
                    SET status = 'REVOKED', decided_by = %s,
                        updated_at = now(), revision = revision + 1
                    WHERE requester_id = %s::uuid
                      AND organization_id = %s
                      AND project_id = %s
                      AND status = 'APPROVED'
                    """,
                    (auth.subject_id, item.requester_id, organization_id, project_id),
                )
                self._bump_revision(cursor, item.requester_id)
            self._finish_idempotency(
                cursor, auth.subject_id, "membership.decide", idempotency_key, item.request_id
            )
            action = {
                AccessRequestStatus.APPROVED: "access.membership.approved",
                AccessRequestStatus.REJECTED: "access.membership.rejected",
                AccessRequestStatus.REVOKED: "access.membership.revoked",
            }[target_status]
            self._audit_project_request(cursor, "membership_request", updated, auth.subject_id, action, request_id)
            self._insert_notification(
                cursor,
                recipient_id=updated.requester_id,
                organization_id=updated.organization_id,
                project_id=updated.project_id,
                resource_type=AccountNotificationResourceType.ACCESS_REQUEST,
                resource_id=updated.request_id,
                event_key=f"access-request:MEMBERSHIP_{target_status.value}:{updated.request_id}",
                kind=AccountNotificationKind[f"MEMBERSHIP_{target_status.value}"],
            )
            connection.commit()
            return updated

    def _withdraw_project_request(
        self,
        kind: str,
        operation: str,
        audit_action: str,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        access_request_id: str,
        reason: str | None,
        idempotency_key: str,
        request_id: str,
    ) -> Any:
        payload = {
            "organization_id": organization_id,
            "request_id": access_request_id,
            "reason": reason,
        }
        with self._db() as (connection, cursor):
            repeated = self._begin_idempotency(
                cursor, auth.subject_id, operation, idempotency_key, payload
            )
            if repeated is not None:
                item = self._get_project_request(cursor, kind, organization_id, project_id, repeated)
                connection.commit()
                return item
            item = self._get_project_request(
                cursor, kind, organization_id, project_id, access_request_id, lock=True
            )
            if item.requester_id != auth.subject_id:
                raise _not_found(kind)
            if item.status is not AccessRequestStatus.PENDING:
                if item.status is AccessRequestStatus.WITHDRAWN:
                    self._finish_idempotency(
                        cursor, auth.subject_id, operation, idempotency_key, item.request_id
                    )
                    connection.commit()
                    return item
                raise _transition_conflict(item.status)
            updated = self._update_project_request_status(
                cursor,
                kind,
                item,
                AccessRequestStatus.WITHDRAWN,
                actor_id=None,
                reason=reason,
            )
            self._finish_idempotency(
                cursor, auth.subject_id, operation, idempotency_key, item.request_id
            )
            self._audit_project_request(
                cursor, kind, updated, auth.subject_id, audit_action, request_id
            )
            connection.commit()
            return updated

    def withdraw_membership_request(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        access_request_id: str,
        reason: str | None,
        idempotency_key: str,
        request_id: str,
    ) -> MembershipRequest:
        return cast(
            MembershipRequest,
            self._withdraw_project_request(
                "membership_request",
                "membership.withdraw",
                "access.membership.withdrawn",
                auth=auth,
                organization_id=organization_id,
                project_id=project_id,
                access_request_id=access_request_id,
                reason=reason,
                idempotency_key=idempotency_key,
                request_id=request_id,
            ),
        )

    def create_capability_request(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        capability_keys: tuple[str, ...],
        expires_at: datetime | None = None,
        resource_id: str | None = None,
        replaces_request_id: str | None = None,
        reason: str | None,
        idempotency_key: str,
        request_id: str,
    ) -> CapabilityRequest:
        principal_id = _principal_uuid(auth.subject_id)
        if principal_id is None:
            raise _account_principal_required()
        payload = {
            "organization_id": organization_id,
            "project_id": project_id,
            "capability_keys": list(capability_keys),
            "expires_at": expires_at.isoformat() if expires_at else None,
            "resource_id": resource_id,
            "replaces_request_id": replaces_request_id,
            "reason": reason,
        }
        with self._db() as (connection, cursor):
            try:
                repeated = self._begin_idempotency(
                    cursor, auth.subject_id, "capability.create", idempotency_key, payload
                )
                if repeated is not None:
                    item = self._get_project_request(cursor, "capability_request", organization_id, project_id, repeated)
                    connection.commit()
                    return item
                access_request_id = str(uuid4())
                cursor.execute(
                    f"""
                    INSERT INTO access_control.capability_requests (
                        request_id, organization_id, project_id, requester_id,
                        capability_keys, status, reason, expires_at, resource_id, replaces_request_id
                    ) VALUES (%s::uuid, %s, %s, %s::uuid, %s, 'PENDING', %s, %s, %s, %s::uuid)
                    RETURNING {_CAPABILITY_COLUMNS}
                    """,
                    (
                        access_request_id,
                        organization_id,
                        project_id,
                        principal_id,
                        list(capability_keys),
                        reason, expires_at, resource_id, replaces_request_id,
                    ),
                )
                raw = cursor.fetchone()
                if raw is None:
                    raise RuntimeError("PostgreSQL did not return the capability request")
                item = _capability(cursor, raw)
                self._finish_idempotency(
                    cursor, auth.subject_id, "capability.create", idempotency_key, item.request_id
                )
                self._audit_capability(
                    cursor, item, auth.subject_id, "access.capability.requested", request_id
                )
                connection.commit()
                return item
            except Exception as exc:
                connection.rollback()
                constraint_name = _foreign_key_constraint_name(exc)
                if constraint_name == "capability_requests_requester_id_fkey":
                    raise _account_principal_required() from exc
                if constraint_name == "capability_requests_organization_project_fk":
                    raise _organization_project_not_found() from exc
                raise

    def list_capability_requests(
        self, *, auth: AuthContext, organization_id: str, project_id: str
    ) -> tuple[CapabilityRequest, ...]:
        manager = can_manage_project(auth, project_id, organization_id)
        delegate = can_approve_delivery(auth, project_id, organization_id)
        principal_id = _principal_uuid(auth.subject_id)
        if not (manager or delegate) and principal_id is None:
            return ()
        with self._db() as (_, cursor):
            if manager:
                cursor.execute(
                    f"""
                    SELECT {_CAPABILITY_COLUMNS}
                    FROM access_control.capability_requests
                    WHERE organization_id = %s AND project_id = %s
                    ORDER BY created_at DESC, request_id DESC
                    """,
                    (organization_id, project_id),
                )
            else:
                cursor.execute(
                    f"""
                    SELECT {_CAPABILITY_COLUMNS}
                    FROM access_control.capability_requests
                    WHERE organization_id = %s AND project_id = %s AND (requester_id = %s::uuid OR (%s AND capability_keys <@ %s::text[]))
                    ORDER BY created_at DESC, request_id DESC
                    """,
                    (organization_id, project_id, principal_id, delegate, list(DELIVERY_GRANTS)),
                )
            return tuple(_capability(cursor, raw) for raw in cursor.fetchall())

    def get_capability_request(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        access_request_id: str,
    ) -> CapabilityRequest:
        manager = can_manage_project(auth, project_id, organization_id)
        delegate = can_approve_delivery(auth, project_id, organization_id)
        principal_id = _principal_uuid(auth.subject_id)
        if not (manager or delegate) and principal_id is None:
            raise _not_found("capability_request")
        with self._db() as (_, cursor):
            if manager:
                cursor.execute(
                    f"""
                    SELECT {_CAPABILITY_COLUMNS}
                    FROM access_control.capability_requests
                    WHERE request_id = %s::uuid AND organization_id = %s AND project_id = %s
                    """,
                    (access_request_id, organization_id, project_id),
                )
            else:
                cursor.execute(
                    f"""
                    SELECT {_CAPABILITY_COLUMNS}
                    FROM access_control.capability_requests
                    WHERE request_id = %s::uuid AND organization_id = %s AND project_id = %s
                      AND (requester_id = %s::uuid OR (%s AND capability_keys <@ %s::text[]))
                    """,
                    (access_request_id, organization_id, project_id, principal_id, delegate, list(DELIVERY_GRANTS)),
                )
            raw = cursor.fetchone()
            if raw is None:
                raise _not_found("capability_request")
            return _capability(cursor, raw)

    def decide_capability_request(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        access_request_id: str,
        target_status: AccessRequestStatus,
        reason: str | None,
        idempotency_key: str,
        request_id: str,
    ) -> CapabilityRequest:
        if not can_approve_delivery(auth, project_id, organization_id):
            require_project_manager(auth, project_id, organization_id)
        payload = {
            "organization_id": organization_id,
            "request_id": access_request_id,
            "status": target_status.value,
            "reason": reason,
        }
        with self._db() as (connection, cursor):
            repeated = self._begin_idempotency(
                cursor, auth.subject_id, "capability.decide", idempotency_key, payload
            )
            if repeated is not None:
                item = self._get_project_request(cursor, "capability_request", organization_id, project_id, repeated)
                connection.commit()
                return item
            item = self._get_project_request(
                cursor, "capability_request", organization_id, project_id, access_request_id, lock=True
            )
            check_grant_decision(auth, item, target_status)
            if item.status is target_status:
                self._finish_idempotency(
                    cursor, auth.subject_id, "capability.decide", idempotency_key, item.request_id
                )
                connection.commit()
                return item
            expected = (
                AccessRequestStatus.APPROVED
                if target_status is AccessRequestStatus.REVOKED
                else AccessRequestStatus.PENDING
            )
            if item.status is not expected:
                raise _transition_conflict(item.status)
            if target_status is AccessRequestStatus.APPROVED and item.replaces_request_id:
                previous = self._get_project_request(cursor, "capability_request", organization_id, project_id, item.replaces_request_id, lock=True)
                validate_transfer(auth, item, previous)
                revoked = self._update_project_request_status(cursor, "capability_request", previous, AccessRequestStatus.REVOKED,
                    actor_id=auth.subject_id, reason=f"Role transfer {item.request_id}")
                cursor.execute("""UPDATE access_control.capability_grants SET active=false,
                    revoked_at=now(), revoked_by=%s WHERE source_request_id=%s::uuid AND active""",
                    (auth.subject_id, previous.request_id))
                self._audit_project_request(cursor, "capability_request", revoked, auth.subject_id, "access.capability.revoked", request_id)
            updated = self._update_project_request_status(
                cursor, "capability_request",
                item,
                target_status,
                actor_id=auth.subject_id,
                reason=reason,
            )
            if target_status is AccessRequestStatus.APPROVED:
                for capability_key in item.effective_grant_keys:
                    cursor.execute(
                        """
                        INSERT INTO access_control.capability_grants (
                            grant_id, source_request_id, principal_id, organization_id, project_id,
                            capability_key, active, activated_by, expires_at
                        ) VALUES (%s::uuid, %s::uuid, %s::uuid, %s, %s, %s, true, %s, %s)
                        ON CONFLICT (source_request_id, capability_key) DO UPDATE SET
                            active = true, activated_at = now(),
                            activated_by = EXCLUDED.activated_by,
                            revoked_at = NULL, revoked_by = NULL
                        """,
                        (
                            str(uuid4()),
                            item.request_id,
                            item.requester_id,
                            organization_id,
                            project_id,
                            capability_key,
                            auth.subject_id, item.expires_at,
                        ),
                    )
                self._bump_revision(cursor, item.requester_id)
            elif target_status is AccessRequestStatus.REVOKED:
                cursor.execute(
                    """
                    UPDATE access_control.capability_grants
                    SET active = false, revoked_at = now(), revoked_by = %s
                    WHERE source_request_id = %s::uuid AND active
                    """,
                    (auth.subject_id, item.request_id),
                )
                self._bump_revision(cursor, item.requester_id)
            self._finish_idempotency(
                cursor, auth.subject_id, "capability.decide", idempotency_key, item.request_id
            )
            action = {
                AccessRequestStatus.APPROVED: "access.capability.approved",
                AccessRequestStatus.REJECTED: "access.capability.rejected",
                AccessRequestStatus.REVOKED: "access.capability.revoked",
            }[target_status]
            self._audit_project_request(cursor, "capability_request", updated, auth.subject_id, action, request_id)
            self._insert_notification(
                cursor,
                recipient_id=updated.requester_id,
                organization_id=updated.organization_id,
                project_id=updated.project_id,
                resource_type=AccountNotificationResourceType.ACCESS_REQUEST,
                resource_id=updated.request_id,
                event_key=f"access-request:CAPABILITY_{target_status.value}:{updated.request_id}",
                kind=AccountNotificationKind[f"CAPABILITY_{target_status.value}"],
            )
            connection.commit()
            return updated

    def withdraw_capability_request(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        access_request_id: str,
        reason: str | None,
        idempotency_key: str,
        request_id: str,
    ) -> CapabilityRequest:
        return cast(
            CapabilityRequest,
            self._withdraw_project_request(
                "capability_request",
                "capability.withdraw",
                "access.capability.withdrawn",
                auth=auth,
                organization_id=organization_id,
                project_id=project_id,
                access_request_id=access_request_id,
                reason=reason,
                idempotency_key=idempotency_key,
                request_id=request_id,
            ),
        )

    def list_audit_events(
        self, *, auth: AuthContext, organization_id: str, project_id: str
    ) -> tuple[AccessAuditEvent, ...]:
        require_project_manager(auth, project_id, organization_id)
        with self._db() as (_, cursor):
            cursor.execute(
                """
                SELECT event_id::text AS event_id, scope_kind, organization_id,
                       project_id, actor_id,
                       action, resource_type, resource_id, request_id, outcome,
                       safe_details, occurred_at
                FROM access_control.audit_events
                WHERE scope_kind = 'PROJECT' AND organization_id = %s AND project_id = %s
                ORDER BY occurred_at DESC, event_id DESC
                """,
                (organization_id, project_id),
            )
            items: list[AccessAuditEvent] = []
            for raw in cursor.fetchall():
                values = _row(cursor, raw)
                if isinstance(values["safe_details"], str):
                    values["safe_details"] = json.loads(values["safe_details"])
                items.append(AccessAuditEvent.model_validate(values))
            return tuple(items)
