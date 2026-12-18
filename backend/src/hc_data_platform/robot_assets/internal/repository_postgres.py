"""PostgreSQL repository mutations for organization robot assets."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any
from uuid import uuid4

from hc_data_platform.registry.binding_contract import PublishedModelForBinding
from hc_data_platform.robotics.models import (
    COMPONENT_LIFECYCLE_TRANSITIONS,
    CreateRobotRequest,
    RobotBootstrap,
    RobotLifecycleTransitionRequest,
    UpdateRobotRequest,
)

from ..deletion import deletion_blockers, pending_cleanup
from ..models import OrganizationRobotModelBinding
from .repository_postgres_reads import _PostgresRobotAssetReadMixin


class PostgresOrganizationRobotAssetRepository(_PostgresRobotAssetReadMixin):
    """Scoped PostgreSQL repository for organization robot assets and model bindings."""

    def __init__(
        self,
        connection_factory: Callable[[], Any],
        *,
        published_models: PublishedModelForBinding,
    ) -> None:
        self._connection_factory = connection_factory
        self._published_models = published_models

    @contextmanager
    def _db(self) -> Iterator[tuple[Any, Any]]:
        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
            yield connection, cursor
        except Exception:
            rollback = getattr(connection, "rollback", None)
            if callable(rollback):
                rollback()
            raise
        finally:
            cursor.close()
            connection.close()

    def create_robot(
        self,
        *,
        organization_id: str,
        robot_id: str,
        command: CreateRobotRequest,
        idempotency_key: str,
        request_fingerprint: str,
        actor_id: str,
        request_id: str,
        occurred_at: datetime,
    ) -> RobotBootstrap:
        with self._db() as (connection, cursor):
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (f"organization-robot:create:{organization_id}:{idempotency_key}",),
            )
            replay = self._read_receipt(
                cursor,
                organization_id=organization_id,
                resource_id=robot_id,
                operation="CREATE",
                idempotency_key=idempotency_key,
                request_fingerprint=request_fingerprint,
            )
            if replay is not None:
                connection.commit()
                return RobotBootstrap.model_validate(replay)
            cursor.execute(
                """
                SELECT robot_id
                  FROM robotics.robot_assets
                 WHERE organization_id = %s
                   AND serial_no = %s
                   AND lifecycle_status = 'DRAFT'
                   AND binding_id IS NULL
                 FOR UPDATE
                """,
                (organization_id, command.serial_no),
            )
            provisional_row = cursor.fetchone()
            if provisional_row is not None:
                provisional_id = str(self._row(cursor, provisional_row)["robot_id"])
                result = self._get_locked(cursor, organization_id, provisional_id)
                self._store_receipt(
                    cursor,
                    organization_id=organization_id,
                    resource_id=robot_id,
                    operation="CREATE",
                    idempotency_key=idempotency_key,
                    request_fingerprint=request_fingerprint,
                    response=result.model_dump(mode="json"),
                    occurred_at=occurred_at,
                )
                self._append_audit(
                    cursor,
                    organization_id=organization_id,
                    actor_id=actor_id,
                    action="robot.asset.provisional_resumed",
                    resource_id=provisional_id,
                    request_id=request_id,
                    occurred_at=occurred_at,
                )
                connection.commit()
                return result
            cursor.execute(
                """
                INSERT INTO robotics.robot_assets (
                    organization_id, robot_id, display_name, serial_no,
                    lifecycle_status, connectivity_state,
                    connectivity_observed_at, connectivity_source,
                    connectivity_reason_code, etag, topology_revision,
                    allowed_actions, revision, created_at, updated_at
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    '"robot-asset:' || %s || ':1"',
                    'robot-asset:' || %s || ':1',
                    '["VIEW", "EDIT", "TRANSITION", "BIND_MODEL"]'::jsonb,
                    1, %s, %s
                )
                ON CONFLICT (organization_id, serial_no) DO NOTHING
                RETURNING robot_id
                """,
                (
                    organization_id,
                    robot_id,
                    command.display_name,
                    command.serial_no,
                    command.lifecycle_status,
                    command.connectivity_state,
                    occurred_at,
                    command.connectivity_source,
                    command.connectivity_reason_code,
                    robot_id,
                    robot_id,
                    occurred_at,
                    occurred_at,
                ),
            )
            if cursor.fetchone() is None:
                raise ValueError("serial number already exists")
            result = self._get_locked(cursor, organization_id, robot_id)
            self._store_receipt(
                cursor,
                organization_id=organization_id,
                resource_id=robot_id,
                operation="CREATE",
                idempotency_key=idempotency_key,
                request_fingerprint=request_fingerprint,
                response=result.model_dump(mode="json"),
                occurred_at=occurred_at,
            )
            self._append_audit(
                cursor,
                organization_id=organization_id,
                actor_id=actor_id,
                action="robot.asset.created",
                resource_id=robot_id,
                request_id=request_id,
                occurred_at=occurred_at,
            )
            connection.commit()
            return result
    def update_robot(
        self,
        *,
        organization_id: str,
        robot_id: str,
        command: UpdateRobotRequest,
        expected_etag: str,
        actor_id: str,
        request_id: str,
        occurred_at: datetime,
    ) -> RobotBootstrap:
        with self._db() as (connection, cursor):
            current = self._get_locked(cursor, organization_id, robot_id)
            if current.etag != expected_etag:
                raise ValueError("robot etag does not match")
            cursor.execute(
                """
                UPDATE robotics.robot_assets
                   SET display_name = COALESCE(%s, display_name),
                       connectivity_state = COALESCE(%s, connectivity_state),
                       connectivity_observed_at = CASE
                           WHEN %s IS NULL THEN connectivity_observed_at ELSE %s
                       END,
                       connectivity_source = CASE
                           WHEN %s IS NULL THEN connectivity_source ELSE %s
                       END,
                       connectivity_reason_code = CASE
                           WHEN %s IS NULL THEN connectivity_reason_code ELSE %s
                       END,
                       revision = revision + 1,
                       etag = '"robot-asset:' || robot_id || ':' || (revision + 1)::text || '"',
                       topology_revision =
                           'robot-asset:' || robot_id || ':' || (revision + 1)::text,
                       updated_at = %s
                 WHERE organization_id = %s AND robot_id = %s
                """,
                (
                    command.display_name,
                    command.connectivity_state,
                    command.connectivity_state,
                    occurred_at,
                    command.connectivity_state,
                    command.connectivity_source,
                    command.connectivity_state,
                    command.connectivity_reason_code,
                    occurred_at,
                    organization_id,
                    robot_id,
                ),
            )
            result = self._get_locked(cursor, organization_id, robot_id)
            self._append_audit(
                cursor,
                organization_id=organization_id,
                actor_id=actor_id,
                action="robot.asset.updated",
                resource_id=robot_id,
                request_id=request_id,
                occurred_at=occurred_at,
            )
            connection.commit()
            return result
    def transition_robot(
        self,
        *,
        organization_id: str,
        robot_id: str,
        command: RobotLifecycleTransitionRequest,
        expected_etag: str,
        actor_id: str,
        request_id: str,
        occurred_at: datetime,
    ) -> RobotBootstrap:
        with self._db() as (connection, cursor):
            current = self._get_locked(cursor, organization_id, robot_id)
            if current.etag != expected_etag:
                raise ValueError("robot etag does not match")
            if command.lifecycle_status not in COMPONENT_LIFECYCLE_TRANSITIONS.get(
                current.robot.lifecycle_status, frozenset()
            ):
                raise ValueError("invalid robot lifecycle transition")
            cursor.execute(
                """
                UPDATE robotics.robot_assets
                   SET lifecycle_status = %s,
                       revision = revision + 1,
                       etag = '"robot-asset:' || robot_id || ':' || (revision + 1)::text || '"',
                       topology_revision =
                           'robot-asset:' || robot_id || ':' || (revision + 1)::text,
                       updated_at = %s
                 WHERE organization_id = %s AND robot_id = %s
                """,
                (command.lifecycle_status, occurred_at, organization_id, robot_id),
            )
            result = self._get_locked(cursor, organization_id, robot_id)
            self._append_audit(
                cursor,
                organization_id=organization_id,
                actor_id=actor_id,
                action=f"robot.asset.lifecycle.{command.lifecycle_status.lower()}",
                resource_id=robot_id,
                request_id=request_id,
                occurred_at=occurred_at,
            )
            connection.commit()
            return result
    def delete_robot(
        self,
        *,
        organization_id: str,
        robot_id: str,
        actor_id: str,
        request_id: str,
        occurred_at: datetime,
    ) -> bool:
        connection = self._connection_factory()
        cursor = connection.cursor()
        scope = (organization_id, robot_id)
        try:
            # Same lock/order as processing.save/publish: a new draft or published
            # version cannot appear between the usage check and physical deletion.
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                (json.dumps(["robot-processing", organization_id, robot_id]),),
            )
            # Freeze file registrations and transfers during the final dependency check.
            cursor.execute("""LOCK TABLE ingest.collection_jobs, ingest.data_sources,
                ingest.raw_sources, ingest.recording_uploads, ingest.robot_ingest_uploads,
                ingest.rollouts, ingest.upload_sessions, robotics.robot_reference_links
                IN SHARE ROW EXCLUSIVE MODE""")
            cursor.execute(
                """SELECT robot_id FROM robotics.robot_assets
                WHERE organization_id=%s AND robot_id=%s FOR UPDATE""",
                scope,
            )
            if cursor.fetchone() is None:
                connection.commit()
                return False
            # Authentication, credential issuance and upload FK inserts serialize
            # against these locks, including disabled/deleted identity remnants.
            cursor.execute(
                """SELECT ingest_identity_id FROM ingest.robot_ingest_identities
                WHERE organization_id=%s AND robot_id=%s
                ORDER BY ingest_identity_id FOR UPDATE""",
                scope,
            )
            cursor.fetchall()
            blockers = deletion_blockers(cursor, organization_id, robot_id)
            if pending_cleanup(cursor, organization_id, robot_id):
                raise ValueError("数据清理尚未完成，请在处理操作中重试。")
            if blockers:
                capture = next((b for b in blockers if b.kind == "capture_scheme"), None)
                raise ValueError(
                    "无法删除："
                    + "；".join(f"{b.label} {b.count} 条" for b in blockers)
                    + (
                        "。" + capture.resolution
                        if capture
                        else "。请在删除弹窗中转移关联或清理数据后重试。"
                    )
                )
            # Archive the last draft. Published snapshots whose active associations
            # were resolved remain attached to the durable historical identity.
            cursor.execute(
                """INSERT INTO ingest.robot_processing_audit
                (organization_id,robot_id,scheme_id,actor,action,document)
                SELECT organization_id,robot_id,scheme_id,%s,'ROBOT_DELETED',
                jsonb_build_object('last_draft',draft,'revision',revision)
                FROM ingest.robot_processing_schemes
                WHERE organization_id=%s AND robot_id=%s""",
                (actor_id, *scope),
            )
            cursor.execute(
                """DELETE FROM ingest.robot_processing_schemes s
                WHERE organization_id=%s AND robot_id=%s AND NOT EXISTS(
                    SELECT 1 FROM ingest.robot_processing_versions v WHERE
                    (v.organization_id,v.robot_id,v.scheme_id)=
                    (s.organization_id,s.robot_id,s.scheme_id))""",
                scope,
            )
            for table in (
                "ingest.robot_connection_locals",
                "ingest.robot_credential_requests",
            ):
                cursor.execute(
                    f"DELETE FROM {table} WHERE organization_id=%s AND ingest_identity_id IN "
                    "(SELECT ingest_identity_id FROM ingest.robot_ingest_identities "
                    "WHERE organization_id=%s AND robot_id=%s)",
                    (organization_id, *scope),
                )
            cursor.execute(
                """DELETE FROM ingest.robot_connection_tickets
                WHERE organization_id=%s AND document->>'robot_id'=%s""",
                scope,
            )
            cursor.execute(
                """UPDATE ingest.robot_ingest_credentials SET state='REVOKED',
                revoked_at=COALESCE(revoked_at,now())
                WHERE organization_id=%s AND ingest_identity_id
                IN (SELECT ingest_identity_id FROM ingest.robot_ingest_identities
                    WHERE organization_id=%s AND robot_id=%s)""",
                (organization_id, *scope),
            )
            cursor.execute(
                """UPDATE ingest.robot_ingest_identities SET state='DISABLED',
                deleted_at=COALESCE(deleted_at,now()),updated_at=now(),
                identity_document=identity_document||jsonb_build_object(
                    'state','DISABLED','deleted_at',now())
                WHERE organization_id=%s AND robot_id=%s""",
                scope,
            )
            cursor.execute(
                """DELETE FROM ingest.robot_ingest_credentials c WHERE organization_id=%s
                AND ingest_identity_id IN (SELECT ingest_identity_id
                FROM ingest.robot_ingest_identities WHERE organization_id=%s AND robot_id=%s)
                AND NOT EXISTS(SELECT 1 FROM ingest.robot_ingest_uploads u
                               WHERE u.credential_id=c.credential_id)
                AND NOT EXISTS(SELECT 1 FROM ingest.raw_sources r
                               WHERE r.credential_id=c.credential_id)""",
                (organization_id, *scope),
            )
            cursor.execute(
                """DELETE FROM ingest.robot_ingest_identities i
                WHERE organization_id=%s AND robot_id=%s
                AND NOT EXISTS(SELECT 1 FROM ingest.robot_ingest_uploads u
                    WHERE (u.organization_id,u.ingest_identity_id)=
                          (i.organization_id,i.ingest_identity_id))
                AND NOT EXISTS(SELECT 1 FROM ingest.raw_sources r
                    WHERE (r.organization_id,r.ingest_identity_id)=
                          (i.organization_id,i.ingest_identity_id))""",
                scope,
            )
            for table in (
                "robotics.project_robot_assignments",
                "registry.organization_robot_model_bindings",
            ):
                cursor.execute(
                    f"DELETE FROM {table} WHERE organization_id=%s AND robot_id=%s", scope
                )
            cursor.execute(
                """DELETE FROM robotics.robot_asset_command_receipts
                WHERE organization_id=%s
                AND (resource_id=%s OR response #>> '{robot,id}'=%s)""",
                (organization_id, robot_id, robot_id),
            )
            self._append_audit(
                cursor,
                organization_id=organization_id,
                actor_id=actor_id,
                action="robot.asset.deleted",
                resource_id=robot_id,
                request_id=request_id,
                occurred_at=occurred_at,
            )
            cursor.execute(
                "DELETE FROM robotics.robot_assets WHERE organization_id=%s AND robot_id=%s",
                scope,
            )
            connection.commit()
            return True
        except Exception as exc:
            connection.rollback()
            if getattr(exc, "sqlstate", None) == "23503":
                if (
                    getattr(getattr(exc, "diag", None), "constraint_name", None)
                    == "capture_scheme_links_active_robot_fk"
                ):
                    raise ValueError("请先在机器人实例的「采集方案」中移除关联。") from exc
                raise ValueError("仍有记录引用此机器人，请重新检查关联。") from exc
            raise
        finally:
            cursor.close()
            connection.close()

    def bind_model(
        self,
        *,
        organization_id: str,
        robot_id: str,
        version_id: str,
        expected_robot_etag: str,
        idempotency_key: str,
        request_fingerprint: str,
        actor_id: str,
        request_id: str,
        occurred_at: datetime,
    ) -> OrganizationRobotModelBinding:
        with self._db() as (connection, cursor):
            current = self._get_locked(cursor, organization_id, robot_id)
            replay = self._read_receipt(
                cursor,
                organization_id=organization_id,
                resource_id=robot_id,
                operation="BIND_MODEL",
                idempotency_key=idempotency_key,
                request_fingerprint=request_fingerprint,
            )
            if replay is not None:
                connection.commit()
                return OrganizationRobotModelBinding.model_validate(replay)
            if current.etag != expected_robot_etag:
                raise ValueError("robot etag does not match")
            model = self._published_models(cursor, organization_id, version_id)
            if (model.organization_id, model.version_id) != (organization_id, version_id):
                raise ValueError("published model provider returned another scope or version")
            cursor.execute(
                """
                UPDATE registry.organization_robot_model_bindings
                   SET status = 'SUPERSEDED', unbound_at = %s
                 WHERE organization_id = %s AND robot_id = %s AND status = 'ACTIVE'
                """,
                (occurred_at, organization_id, robot_id),
            )
            binding_id = str(uuid4())
            binding_etag = f'"robot-asset-binding:{binding_id}"'
            cursor.execute(
                """
                INSERT INTO registry.organization_robot_model_bindings (
                    organization_id, binding_id, robot_id, version_id,
                    idempotency_key, request_fingerprint, expected_robot_etag,
                    status, bound_at, unbound_at
                ) VALUES (%s, %s::uuid, %s, %s, %s, %s, %s, 'ACTIVE', %s, NULL)
                """,
                (
                    organization_id,
                    binding_id,
                    robot_id,
                    version_id,
                    idempotency_key,
                    request_fingerprint,
                    expected_robot_etag,
                    occurred_at,
                ),
            )
            cursor.execute(
                """
                UPDATE robotics.robot_assets
                   SET binding_id = %s::uuid,
                       robot_model_version_id = %s,
                       binding_valid_from = %s,
                       binding_valid_to = NULL,
                       binding_etag = %s,
                       revision = revision + 1,
                       etag = '"robot-asset:' || robot_id || ':' || (revision + 1)::text || '"',
                       topology_revision =
                           'robot-asset:' || robot_id || ':' || (revision + 1)::text,
                       updated_at = %s
                 WHERE organization_id = %s AND robot_id = %s
                """,
                (
                    binding_id,
                    version_id,
                    occurred_at,
                    binding_etag,
                    occurred_at,
                    organization_id,
                    robot_id,
                ),
            )
            binding = OrganizationRobotModelBinding(
                binding_id=binding_id,
                robot_id=robot_id,
                version_id=version_id,
                status="ACTIVE",
                bound_at=occurred_at,
            )
            self._store_receipt(
                cursor,
                organization_id=organization_id,
                resource_id=robot_id,
                operation="BIND_MODEL",
                idempotency_key=idempotency_key,
                request_fingerprint=request_fingerprint,
                response=binding.model_dump(mode="json"),
                occurred_at=occurred_at,
            )
            self._append_audit(
                cursor,
                organization_id=organization_id,
                actor_id=actor_id,
                action="robot.asset.model_bound",
                resource_id=robot_id,
                request_id=request_id,
                occurred_at=occurred_at,
            )
            connection.commit()
            return binding
