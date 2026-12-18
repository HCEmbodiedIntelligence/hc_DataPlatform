"""In-memory repository adapter and row mappers for organization robot assets."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from threading import RLock
from typing import Any, cast
from uuid import uuid4

from hc_data_platform.robotics.models import (
    COMPONENT_LIFECYCLE_TRANSITIONS,
    Connectivity,
    CreateRobotRequest,
    EffectiveModelBinding,
    RobotBootstrap,
    RobotLifecycleTransitionRequest,
    RobotRecord,
    UpdateRobotRequest,
)

from ..deletion import RobotDeletionCheck
from ..models import OrganizationRobotListItem, OrganizationRobotModelBinding


def _robot_from_mapping(row: Mapping[str, Any]) -> RobotRecord:
    return RobotRecord(
        id=str(row["robot_id"]),
        display_name=str(row["display_name"]),
        serial_no=str(row["serial_no"]),
        lifecycle_status=str(row["lifecycle_status"]),
        connectivity=Connectivity(
            state=str(row["connectivity_state"]),
            observed_at=cast(datetime | None, row.get("connectivity_observed_at")),
            source=cast(str | None, row.get("connectivity_source")),
            reason_code=cast(str | None, row.get("connectivity_reason_code")),
        ),
    )


def _effective_model_binding_from_mapping(row: Mapping[str, Any]) -> EffectiveModelBinding | None:
    binding_id = row.get("binding_id")
    if binding_id is None:
        return None
    return EffectiveModelBinding(
        id=str(binding_id),
        scope_type="ROBOT_INSTANCE",
        scope_id=str(row["robot_id"]),
        robot_model_version_id=str(row["robot_model_version_id"]),
        valid_from=cast(datetime, row["binding_valid_from"]),
        valid_to=cast(datetime | None, row.get("binding_valid_to")),
        etag=str(row["binding_etag"]),
    )


def _robot_list_item_from_mapping(row: Mapping[str, Any]) -> OrganizationRobotListItem:
    robot = _robot_from_mapping(row)
    return OrganizationRobotListItem(
        id=robot.id,
        display_name=robot.display_name,
        serial_no=robot.serial_no,
        lifecycle_status=robot.lifecycle_status,
        connectivity=robot.connectivity,
        effective_model_binding=_effective_model_binding_from_mapping(row),
    )


def _bootstrap_from_mapping(row: Mapping[str, Any]) -> RobotBootstrap:
    return RobotBootstrap(
        robot=_robot_from_mapping(row),
        etag=str(row["etag"]),
        topology_revision=str(row["topology_revision"]),
        effective_model_binding=_effective_model_binding_from_mapping(row),
        allowed_actions=tuple(cast(list[str], row.get("allowed_actions") or [])),
    )


class InMemoryOrganizationRobotAssetRepository:
    def camera_calibration(self, organization_id, robot_id):
        with self._lock:
            return self._camera_calibrations.get((organization_id, robot_id))

    def save_camera_calibration(self, organization_id, robot_id, configuration, expected):
        from hc_data_platform.core.errors import problem

        with self._lock:
            previous = self._camera_calibrations.get((organization_id, robot_id))
            if expected != (previous.content_sha256 if previous else "unconfigured"):
                raise problem(
                    status=412,
                    code="CAMERA_CALIBRATION_CHANGED",
                    title="相机参数已更新",
                    detail="请重新读取后再保存。",
                )
            self._camera_calibrations[organization_id, robot_id] = configuration

    def __init__(self, organizations: tuple[str, ...] = ()) -> None:
        self._organizations = set(organizations)
        self._robots: dict[tuple[str, str], RobotBootstrap] = {}
        self._receipts: dict[tuple[str, str, str], tuple[str, Any]] = {}
        self._bindings: dict[tuple[str, str], OrganizationRobotModelBinding] = {}
        self._published_versions: set[tuple[str, str]] = set()
        self._camera_calibrations = {}
        self._lock = RLock()

    def add_published_version(self, organization_id: str, version_id: str) -> None:
        self._organizations.add(organization_id)
        self._published_versions.add((organization_id, version_id))

    def organization_exists(self, organization_id: str) -> bool:
        return organization_id in self._organizations

    def list_robots(
        self,
        *,
        organization_id: str,
        query: str | None,
        lifecycle_status: str | None,
        connectivity_state: str | None,
        configured_only: bool,
    ) -> tuple[OrganizationRobotListItem, ...]:
        needle = query.casefold().strip() if query else ""
        with self._lock:
            items = [
                OrganizationRobotListItem(
                    id=bootstrap.robot.id,
                    display_name=bootstrap.robot.display_name,
                    serial_no=bootstrap.robot.serial_no,
                    lifecycle_status=bootstrap.robot.lifecycle_status,
                    connectivity=bootstrap.robot.connectivity,
                    effective_model_binding=bootstrap.effective_model_binding,
                )
                for (organization, _), bootstrap in self._robots.items()
                if organization == organization_id
                and (not configured_only or bootstrap.effective_model_binding is not None)
                and (not lifecycle_status or bootstrap.robot.lifecycle_status == lifecycle_status)
                and (
                    not connectivity_state
                    or bootstrap.robot.connectivity.state == connectivity_state
                )
                and (
                    not needle
                    or needle in bootstrap.robot.display_name.casefold()
                    or needle in bootstrap.robot.serial_no.casefold()
                )
            ]
        return tuple(sorted(items, key=lambda item: (item.display_name.casefold(), item.id)))

    def get_robot(self, *, organization_id: str, robot_id: str) -> RobotBootstrap | None:
        with self._lock:
            return self._robots.get((organization_id, robot_id))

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
        del actor_id, request_id
        receipt_key = (organization_id, "CREATE", idempotency_key)
        with self._lock:
            receipt = self._receipts.get(receipt_key)
            if receipt is not None:
                if receipt[0] != request_fingerprint:
                    raise ValueError("idempotency key was reused")
                return cast(RobotBootstrap, receipt[1])
            provisional = next(
                (
                    item
                    for (organization, _), item in self._robots.items()
                    if organization == organization_id
                    and item.robot.serial_no == command.serial_no
                    and item.robot.lifecycle_status == "DRAFT"
                    and item.effective_model_binding is None
                ),
                None,
            )
            if provisional is not None:
                self._receipts[receipt_key] = (request_fingerprint, provisional)
                return provisional
            if any(
                item.robot.serial_no == command.serial_no
                for (organization, _), item in self._robots.items()
                if organization == organization_id
            ):
                raise ValueError("serial number already exists")
            result = RobotBootstrap(
                robot=RobotRecord(
                    id=robot_id,
                    display_name=command.display_name,
                    serial_no=command.serial_no,
                    lifecycle_status=command.lifecycle_status,
                    connectivity=Connectivity(
                        state=command.connectivity_state,
                        observed_at=occurred_at,
                        source=command.connectivity_source,
                        reason_code=command.connectivity_reason_code,
                    ),
                ),
                etag=f'"robot-asset:{robot_id}:1"',
                topology_revision=f"robot-asset:{robot_id}:1",
                allowed_actions=("VIEW", "EDIT", "TRANSITION", "BIND_MODEL"),
            )
            self._organizations.add(organization_id)
            self._robots[(organization_id, robot_id)] = result
            self._receipts[receipt_key] = (request_fingerprint, result)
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
        del actor_id, request_id
        with self._lock:
            current = self._robots.get((organization_id, robot_id))
            if current is None:
                raise KeyError(robot_id)
            if current.etag != expected_etag:
                raise ValueError("robot etag does not match")
            robot_updates: dict[str, Any] = {}
            if command.display_name is not None:
                robot_updates["display_name"] = command.display_name
            if command.connectivity_state is not None:
                robot_updates["connectivity"] = current.robot.connectivity.model_copy(
                    update={
                        "state": command.connectivity_state,
                        "observed_at": occurred_at,
                        "source": command.connectivity_source,
                        "reason_code": command.connectivity_reason_code,
                    }
                )
            revision = uuid4().hex
            updated = current.model_copy(
                update={
                    "robot": current.robot.model_copy(update=robot_updates),
                    "etag": f'"robot-asset:{robot_id}:{revision}"',
                    "topology_revision": f"robot-asset:{robot_id}:{revision}",
                }
            )
            self._robots[(organization_id, robot_id)] = updated
            return updated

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
        del actor_id, request_id, occurred_at
        with self._lock:
            current = self._robots.get((organization_id, robot_id))
            if current is None:
                raise KeyError(robot_id)
            if current.etag != expected_etag:
                raise ValueError("robot etag does not match")
            if command.lifecycle_status not in COMPONENT_LIFECYCLE_TRANSITIONS.get(
                current.robot.lifecycle_status, frozenset()
            ):
                raise ValueError("invalid robot lifecycle transition")
            revision = uuid4().hex
            updated = current.model_copy(
                update={
                    "robot": current.robot.model_copy(
                        update={"lifecycle_status": command.lifecycle_status}
                    ),
                    "etag": f'"robot-asset:{robot_id}:{revision}"',
                    "topology_revision": f"robot-asset:{robot_id}:{revision}",
                }
            )
            self._robots[(organization_id, robot_id)] = updated
            return updated

    def deletion_check(self, organization_id, robot_id, auth, kind, offset, limit):
        return RobotDeletionCheck(
            organization_id=organization_id,
            robot_id=robot_id,
            can_delete=True,
            offset=offset,
            limit=limit,
        )

    def delete_robot(
        self,
        *,
        organization_id: str,
        robot_id: str,
        actor_id: str,
        request_id: str,
        occurred_at: datetime,
    ) -> bool:
        del actor_id, request_id, occurred_at
        with self._lock:
            robot = self._robots.get((organization_id, robot_id))
            if robot is None:
                return False
            for binding_key, binding in tuple(self._bindings.items()):
                if binding_key[0] == organization_id and binding.robot_id == robot_id:
                    del self._bindings[binding_key]
            del self._robots[(organization_id, robot_id)]
            for receipt_key, (_fingerprint, response) in tuple(self._receipts.items()):
                response_robot_id = (
                    response.robot.id if isinstance(response, RobotBootstrap) else None
                )
                if receipt_key[0] == organization_id and (
                    receipt_key[1] == robot_id or response_robot_id == robot_id
                ):
                    del self._receipts[receipt_key]
            return True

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
        del actor_id, request_id
        receipt_key = (organization_id, "BIND_MODEL", idempotency_key)
        with self._lock:
            receipt = self._receipts.get(receipt_key)
            if receipt is not None:
                if receipt[0] != request_fingerprint:
                    raise ValueError("idempotency key was reused")
                return cast(OrganizationRobotModelBinding, receipt[1])
            robot = self._robots.get((organization_id, robot_id))
            if robot is None:
                raise KeyError(robot_id)
            if (organization_id, version_id) not in self._published_versions:
                raise KeyError(version_id)
            if robot.etag != expected_robot_etag:
                raise ValueError("robot etag does not match")
            previous_entry = next(
                (
                    (key, binding)
                    for key, binding in self._bindings.items()
                    if key[0] == organization_id
                    and binding.robot_id == robot_id
                    and binding.status == "ACTIVE"
                ),
                None,
            )
            if previous_entry is not None:
                previous_key, previous = previous_entry
                self._bindings[previous_key] = previous.model_copy(
                    update={"status": "SUPERSEDED", "unbound_at": occurred_at}
                )
            binding_id = str(uuid4())
            binding = OrganizationRobotModelBinding(
                binding_id=binding_id,
                robot_id=robot_id,
                version_id=version_id,
                status="ACTIVE",
                bound_at=occurred_at,
            )
            updated = robot.model_copy(
                update={
                    "etag": f'"robot-asset:{robot_id}:binding:{binding_id}"',
                    "topology_revision": f"robot-asset:{robot_id}:binding:{binding_id}",
                    "effective_model_binding": EffectiveModelBinding(
                        id=binding_id,
                        scope_type="ROBOT_INSTANCE",
                        scope_id=robot_id,
                        robot_model_version_id=version_id,
                        valid_from=occurred_at,
                        etag=f'"robot-asset-binding:{binding_id}"',
                    ),
                }
            )
            self._robots[(organization_id, robot_id)] = updated
            self._bindings[(organization_id, binding_id)] = binding
            self._receipts[receipt_key] = (request_fingerprint, binding)
            return binding

    def list_model_bindings(
        self, *, organization_id: str, version_id: str
    ) -> tuple[OrganizationRobotModelBinding, ...]:
        with self._lock:
            items = [
                binding
                for (organization, _), binding in self._bindings.items()
                if organization == organization_id and binding.version_id == version_id
            ]
        return tuple(sorted(items, key=lambda item: (item.bound_at, item.binding_id), reverse=True))
