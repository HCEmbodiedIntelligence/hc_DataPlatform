"""Read-query and receipt/audit helper mixin for PostgresOrganizationRobotAssetRepository."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from datetime import datetime
from typing import Any, cast

from hc_data_platform.robotics.models import (
    RobotBootstrap,
)

from ..deletion import read_deletion_check
from ..models import OrganizationRobotListItem, OrganizationRobotModelBinding
from .repository_memory import (
    _bootstrap_from_mapping,
    _robot_list_item_from_mapping,
)


class _PostgresRobotAssetReadMixin:
    _connection_factory: Callable[[], Any]

    def _db(self) -> AbstractContextManager[tuple[Any, Any]]:
        raise NotImplementedError

    def camera_calibration(self, organization_id, robot_id):
        from hc_data_platform.robotics.camera_calibration import load_camera_calibration

        return load_camera_calibration(self._connection_factory, organization_id, robot_id)

    def save_camera_calibration(self, organization_id, robot_id, configuration, expected):
        from hc_data_platform.robotics.camera_calibration import save_camera_calibration

        save_camera_calibration(
            self._connection_factory, organization_id, robot_id, configuration, expected
        )

    @staticmethod
    def _row(cursor: Any, raw: Any) -> Mapping[str, Any]:
        return dict(zip((item.name for item in cursor.description), raw, strict=True))

    def organization_exists(self, organization_id: str) -> bool:
        with self._db() as (connection, cursor):
            cursor.execute(
                """
                SELECT EXISTS(
                    SELECT 1 FROM registry.organization_projects
                    WHERE organization_id = %s
                    UNION ALL
                    SELECT 1 FROM access_control.organization_join_codes
                    WHERE organization_id = %s
                ) AS present
                """,
                (organization_id, organization_id),
            )
            raw = cursor.fetchone()
            return raw is not None and bool(self._row(cursor, raw)["present"])
    def list_robots(
        self,
        *,
        organization_id: str,
        query: str | None,
        lifecycle_status: str | None,
        connectivity_state: str | None,
        configured_only: bool,
    ) -> tuple[OrganizationRobotListItem, ...]:
        with self._db() as (connection, cursor):
            cursor.execute(
                """
                SELECT robot_id, display_name, serial_no, lifecycle_status,
                       connectivity_state, connectivity_observed_at,
                       connectivity_source, connectivity_reason_code,
                       binding_id, robot_model_version_id,
                       binding_valid_from, binding_valid_to, binding_etag
                  FROM robotics.robot_assets
                 WHERE organization_id = %s
                   AND (
                       NOT %s
                       OR EXISTS (
                           SELECT 1
                             FROM registry.organization_robot_model_bindings AS binding
                            WHERE binding.organization_id = robotics.robot_assets.organization_id
                              AND binding.robot_id = robotics.robot_assets.robot_id
                              AND binding.status = 'ACTIVE'
                       )
                   )
                   AND (%s::text IS NULL OR lifecycle_status = %s)
                   AND (%s::text IS NULL OR connectivity_state = %s)
                   AND (
                       %s::text IS NULL
                       OR display_name ILIKE '%%' || %s || '%%'
                       OR serial_no ILIKE '%%' || %s || '%%'
                   )
                 ORDER BY lower(display_name), robot_id
                """,
                (
                    organization_id,
                    configured_only,
                    lifecycle_status,
                    lifecycle_status,
                    connectivity_state,
                    connectivity_state,
                    query,
                    query,
                    query,
                ),
            )
            return tuple(_robot_list_item_from_mapping(self._row(cursor, raw)) for raw in cursor.fetchall())
    def list_model_bindings(
        self, *, organization_id: str, version_id: str
    ) -> tuple[OrganizationRobotModelBinding, ...]:
        with self._db() as (connection, cursor):
            cursor.execute(
                """
                SELECT binding_id, robot_id, version_id, status, bound_at, unbound_at
                  FROM registry.organization_robot_model_bindings
                 WHERE organization_id = %s AND version_id = %s
                 ORDER BY bound_at DESC, binding_id DESC
                """,
                (organization_id, version_id),
            )
            return tuple(
                OrganizationRobotModelBinding.model_validate(self._row(cursor, raw))
                for raw in cursor.fetchall()
            )
    def get_robot(self, *, organization_id: str, robot_id: str) -> RobotBootstrap | None:
        with self._db() as (connection, cursor):
            cursor.execute(
                """
                SELECT robot_id, display_name, serial_no, lifecycle_status,
                       connectivity_state, connectivity_observed_at,
                       connectivity_source, connectivity_reason_code, etag,
                       topology_revision, binding_id, robot_model_version_id,
                       binding_valid_from, binding_valid_to, binding_etag,
                       allowed_actions
                  FROM robotics.robot_assets
                 WHERE organization_id = %s AND robot_id = %s
                """,
                (organization_id, robot_id),
            )
            raw = cursor.fetchone()
            return None if raw is None else _bootstrap_from_mapping(self._row(cursor, raw))
    @staticmethod
    def _read_receipt(
        cursor: Any,
        *,
        organization_id: str,
        resource_id: str,
        operation: str,
        idempotency_key: str,
        request_fingerprint: str,
    ) -> Mapping[str, Any] | None:
        cursor.execute(
            """
            SELECT request_fingerprint, response
              FROM robotics.robot_asset_command_receipts
             WHERE organization_id = %s AND resource_id = %s
               AND operation = %s AND idempotency_key = %s
             FOR UPDATE
            """,
            (organization_id, resource_id, operation, idempotency_key),
        )
        raw = cursor.fetchone()
        if raw is None:
            return None
        row = _PostgresRobotAssetReadMixin._row(cursor, raw)
        if str(row["request_fingerprint"]) != request_fingerprint:
            raise ValueError("idempotency key was reused")
        response = row["response"]
        return cast(
            Mapping[str, Any],
            json.loads(response) if isinstance(response, str) else response,
        )

    @staticmethod
    def _store_receipt(
        cursor: Any,
        *,
        organization_id: str,
        resource_id: str,
        operation: str,
        idempotency_key: str,
        request_fingerprint: str,
        response: Mapping[str, Any],
        occurred_at: datetime,
    ) -> None:
        cursor.execute(
            """
            INSERT INTO robotics.robot_asset_command_receipts (
                organization_id, resource_id, operation, idempotency_key,
                request_fingerprint, response, created_at
            ) VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s)
            """,
            (
                organization_id,
                resource_id,
                operation,
                idempotency_key,
                request_fingerprint,
                json.dumps(response),
                occurred_at,
            ),
        )

    @staticmethod
    def _append_audit(
        cursor: Any,
        *,
        organization_id: str,
        actor_id: str,
        action: str,
        resource_id: str,
        request_id: str,
        occurred_at: datetime,
    ) -> None:
        cursor.execute(
            """
            INSERT INTO robotics.robot_asset_audit_events (
                organization_id, actor_id, action, resource_id, request_id,
                occurred_at, details
            ) VALUES (%s, %s, %s, %s, %s, %s, '{}'::jsonb)
            """,
            (organization_id, actor_id, action, resource_id, request_id, occurred_at),
        )

    def _get_locked(self, cursor: Any, organization_id: str, robot_id: str) -> RobotBootstrap:
        cursor.execute(
            """
            SELECT robot_id, display_name, serial_no, lifecycle_status,
                   connectivity_state, connectivity_observed_at,
                   connectivity_source, connectivity_reason_code, etag,
                   topology_revision, binding_id, robot_model_version_id,
                   binding_valid_from, binding_valid_to, binding_etag,
                   allowed_actions
              FROM robotics.robot_assets
             WHERE organization_id = %s AND robot_id = %s
             FOR UPDATE
            """,
            (organization_id, robot_id),
        )
        raw = cursor.fetchone()
        if raw is None:
            raise KeyError(robot_id)
        return _bootstrap_from_mapping(self._row(cursor, raw))

    def deletion_check(self, organization_id, robot_id, auth, kind, offset, limit):
        connection = self._connection_factory()
        try:
            # The factory initializes session-level RLS settings in a transaction.
            connection.commit()
            with connection.cursor() as cursor:
                # One snapshot keeps counts, accessible totals and pages consistent.
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                return read_deletion_check(
                    cursor,
                    organization_id,
                    robot_id,
                    auth,
                    kind,
                    offset,
                    limit,
                )
        finally:
            connection.rollback()
            connection.close()
