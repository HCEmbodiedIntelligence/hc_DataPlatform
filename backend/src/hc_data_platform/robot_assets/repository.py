"""Repository protocol and adapter re-exports for organization robot assets."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from hc_data_platform.robotics.models import (
    CreateRobotRequest,
    RobotBootstrap,
    RobotLifecycleTransitionRequest,
    UpdateRobotRequest,
)

from .models import OrganizationRobotListItem, OrganizationRobotModelBinding


class OrganizationRobotAssetRepository(Protocol):
    def deletion_check(self, organization_id, robot_id, auth, kind, offset, limit): ...

    def camera_calibration(self, organization_id, robot_id): ...
    def save_camera_calibration(self, organization_id, robot_id, configuration, expected): ...

    def organization_exists(self, organization_id: str) -> bool: ...

    def list_robots(
        self,
        *,
        organization_id: str,
        query: str | None,
        lifecycle_status: str | None,
        connectivity_state: str | None,
        configured_only: bool,
    ) -> tuple[OrganizationRobotListItem, ...]: ...

    def get_robot(self, *, organization_id: str, robot_id: str) -> RobotBootstrap | None: ...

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
    ) -> RobotBootstrap: ...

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
    ) -> RobotBootstrap: ...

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
    ) -> RobotBootstrap: ...

    def delete_robot(
        self,
        *,
        organization_id: str,
        robot_id: str,
        actor_id: str,
        request_id: str,
        occurred_at: datetime,
    ) -> bool: ...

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
    ) -> OrganizationRobotModelBinding: ...

    def list_model_bindings(
        self, *, organization_id: str, version_id: str
    ) -> tuple[OrganizationRobotModelBinding, ...]: ...


from .internal.repository_memory import (
    InMemoryOrganizationRobotAssetRepository as InMemoryOrganizationRobotAssetRepository,
)
from .internal.repository_memory import (
    _bootstrap_from_mapping as _bootstrap_from_mapping,
)
from .internal.repository_memory import (
    _effective_model_binding_from_mapping as _effective_model_binding_from_mapping,
)
from .internal.repository_memory import (
    _robot_from_mapping as _robot_from_mapping,
)
from .internal.repository_memory import (
    _robot_list_item_from_mapping as _robot_list_item_from_mapping,
)
from .internal.repository_postgres import (
    PostgresOrganizationRobotAssetRepository as PostgresOrganizationRobotAssetRepository,
)
