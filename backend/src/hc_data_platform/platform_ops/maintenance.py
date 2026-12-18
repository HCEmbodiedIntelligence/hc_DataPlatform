"""PostgreSQL-authoritative platform maintenance leases and writer fences."""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from threading import Condition, RLock, Thread
from typing import Literal
from uuid import UUID, uuid4

from hc_data_platform.core.context import (
    bind_writer_permit,
    bind_writer_permit_retention,
    reset_writer_permit,
    reset_writer_permit_retention,
)
from hc_data_platform.platform_control.maintenance_contract import (
    EnvironmentFenceV1,
    MaintenanceContractError,
    assert_writer_commit_allowed,
)

from .internal.maintenance_models import (
    LEASE_SECONDS as LEASE_SECONDS,
)
from .internal.maintenance_models import (
    EnvironmentFence as EnvironmentFence,
)
from .internal.maintenance_models import (
    EnvironmentId as EnvironmentId,
)
from .internal.maintenance_models import (
    MaintenanceOperation as MaintenanceOperation,
)
from .internal.maintenance_models import (
    MaintenanceWriteGate as MaintenanceWriteGate,
)
from .internal.maintenance_models import (
    OperationId as OperationId,
)
from .internal.maintenance_models import (
    OperationKind as OperationKind,
)
from .internal.maintenance_models import (
    PlanDigest as PlanDigest,
)
from .internal.maintenance_models import (
    PlatformAuditContext as PlatformAuditContext,
)
from .internal.maintenance_models import (
    PlatformAuditEvent as PlatformAuditEvent,
)
from .internal.maintenance_models import (
    PlatformAuditOutcome as PlatformAuditOutcome,
)
from .internal.maintenance_models import (
    SafeActorId as SafeActorId,
)
from .internal.maintenance_models import (
    WriterInventoryItem as WriterInventoryItem,
)
from .internal.maintenance_models import (
    WriterKind as WriterKind,
)
from .internal.maintenance_models import (
    WriterPermit as WriterPermit,
)
from .internal.maintenance_postgres import (
    DbApiConnection as DbApiConnection,
)
from .internal.maintenance_postgres import (
    DbApiCursor as DbApiCursor,
)
from .internal.maintenance_postgres import (
    PostgresMaintenanceRepository as PostgresMaintenanceRepository,
)

RENEWAL_INTERVAL_SECONDS = 10


@dataclass
class _RenewalEntry:
    entry_id: int
    gate: MaintenanceWriteGate
    permit_id: UUID
    interval_seconds: float
    next_due: float
    error: BaseException | None = None
    active: bool = True


class _PermitRenewalHub:
    """Single shared daemon hub renewing all active writer permits without per-request threads."""

    def __init__(self) -> None:
        self._condition = Condition()
        self._entries: dict[int, _RenewalEntry] = {}
        self._next_id = 1
        self._pid = os.getpid()
        self._thread: Thread | None = None

    def _reset_on_fork_locked(self) -> None:
        current_pid = os.getpid()
        if current_pid != self._pid:
            self._entries.clear()
            self._thread = None
            self._pid = current_pid

    def register(
        self,
        gate: MaintenanceWriteGate,
        permit_id: UUID,
        interval_seconds: float,
    ) -> _RenewalEntry:
        interval = max(0.001, float(interval_seconds))
        now = time.monotonic()
        with self._condition:
            self._reset_on_fork_locked()
            earliest_due = min((e.next_due for e in self._entries.values()), default=float("inf"))
            entry_id = self._next_id
            self._next_id += 1
            entry = _RenewalEntry(
                entry_id=entry_id,
                gate=gate,
                permit_id=permit_id,
                interval_seconds=interval,
                next_due=now + interval,
            )
            self._entries[entry_id] = entry
            if self._thread is None or not self._thread.is_alive():
                self._thread = Thread(
                    target=self._run,
                    name="writer-permit-renewer-hub",
                    daemon=True,
                )
                self._thread.start()
            elif entry.next_due < earliest_due:
                self._condition.notify()
            return entry

    def unregister(self, entry: _RenewalEntry | None) -> None:
        if entry is None:
            return
        with self._condition:
            self._reset_on_fork_locked()
            entry.active = False
            self._entries.pop(entry.entry_id, None)

    def _run(self) -> None:
        while True:
            with self._condition:
                while not self._entries:
                    self._condition.wait()
                now = time.monotonic()
                earliest = min(entry.next_due for entry in self._entries.values())
                wait_seconds = earliest - now
                if wait_seconds > 0:
                    self._condition.wait(timeout=wait_seconds)
                    continue
                due = [entry for entry in self._entries.values() if entry.next_due <= now]
            for entry in due:
                if not entry.active:
                    continue
                try:
                    entry.gate.renew_writer_permit(entry.permit_id)
                except BaseException as exc:
                    with self._condition:
                        entry.error = exc
                        entry.active = False
                        self._entries.pop(entry.entry_id, None)
                    continue
                with self._condition:
                    if entry.active and entry.entry_id in self._entries:
                        entry.next_due = time.monotonic() + entry.interval_seconds


_RENEWAL_HUB = _PermitRenewalHub()


class WriterPermitRenewer:
    """Keep a permit live for long operations and surface any lost fencing epoch."""

    def __init__(self, gate: MaintenanceWriteGate, permit_id: UUID) -> None:
        self._gate = gate
        self._permit_id = permit_id
        self._entry: _RenewalEntry | None = None
        self._error: BaseException | None = None

    def start(self) -> None:
        if self._entry is not None:
            return
        self._entry = _RENEWAL_HUB.register(
            self._gate,
            self._permit_id,
            RENEWAL_INTERVAL_SECONDS,
        )

    def stop(self) -> None:
        entry = self._entry
        _RENEWAL_HUB.unregister(entry)
        self._entry = None
        if entry is not None and entry.error is not None:
            self._error = entry.error

    def raise_if_failed(self) -> None:
        if self._error is not None:
            if isinstance(self._error, MaintenanceContractError):
                raise self._error
            raise MaintenanceContractError(
                "PLATFORM_WRITER_PERMIT_RENEWAL_FAILED",
                "writer permit renewal failed",
            ) from self._error


@contextmanager
def writer_permit_scope(
    gate: MaintenanceWriteGate | None,
    *,
    environment_id: EnvironmentId,
    writer_id: SafeActorId,
    writer_kind: WriterKind,
    operation_id: OperationId | None = None,
) -> Iterator[WriterPermit | None]:
    """Bind one permit across all scoped adapters and revalidate after object-side effects."""

    if gate is None:
        yield None
        return
    permit = gate.issue_writer_permit(
        environment_id=environment_id,
        writer_id=writer_id,
        writer_kind=writer_kind,
        operation_id=operation_id,
    )
    token = bind_writer_permit(permit.permit_id)
    retention_token = bind_writer_permit_retention()
    renewer = WriterPermitRenewer(gate, permit.permit_id)
    renewer.start()
    try:
        yield permit
        renewer.stop()
        renewer.raise_if_failed()
        gate.assert_writer_permit(permit.permit_id)
    finally:
        renewer.stop()
        reset_writer_permit(token)
        reset_writer_permit_retention(retention_token)
        gate.release_writer_permit(permit.permit_id)


class InMemoryMaintenanceWriteGate:
    """Deterministic middleware adapter; production always uses PostgreSQL."""

    def __init__(
        self,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self._clock = clock
        self._fences: dict[str, EnvironmentFence] = {}
        self._permits: dict[UUID, WriterPermit] = {}
        self.platform_audit_events: list[PlatformAuditEvent] = []
        self._lock = RLock()

    def ensure_environment(self, environment_id: EnvironmentId) -> EnvironmentFence:
        with self._lock:
            current = self._fences.get(environment_id)
            if current is not None:
                return current
            now = self._clock()
            created = EnvironmentFence(
                environment_id=environment_id,
                mode="READ_WRITE",
                fencing_token=1,
                mode_changed_at=now,
                write_enabled_at=now,
            )
            self._fences[environment_id] = created
            return created

    def set_mode(
        self,
        environment_id: EnvironmentId,
        mode: Literal["READ_WRITE", "READ_ONLY_MAINTENANCE"],
    ) -> EnvironmentFence:
        with self._lock:
            current = self.ensure_environment(environment_id)
            now = self._clock()
            updated = current.model_copy(
                update={
                    "mode": mode,
                    "fencing_token": current.fencing_token + 1,
                    "mode_changed_at": now,
                    "write_enabled_at": (now if mode == "READ_WRITE" else current.write_enabled_at),
                }
            )
            self._fences[environment_id] = updated
            return updated

    def issue_writer_permit(
        self,
        *,
        environment_id: EnvironmentId,
        writer_id: SafeActorId,
        writer_kind: WriterKind,
        operation_id: OperationId | None = None,
    ) -> WriterPermit:
        with self._lock:
            fence = self.ensure_environment(environment_id)
            if fence.mode != "READ_WRITE":
                raise MaintenanceContractError(
                    "PLATFORM_MAINTENANCE",
                    "the environment is read-only for maintenance",
                )
            now = self._clock()
            permit = WriterPermit(
                permit_id=uuid4(),
                environment_id=environment_id,
                operation_id=operation_id,
                writer_id=writer_id,
                writer_kind=writer_kind,
                fencing_token=fence.fencing_token,
                lease_until=now + timedelta(seconds=LEASE_SECONDS),
                created_at=now,
                released_at=None,
            )
            self._permits[permit.permit_id] = permit
            return permit

    def assert_writer_permit(self, permit_id: UUID) -> None:
        with self._lock:
            permit = self._permits.get(permit_id)
            if permit is None or permit.released_at is not None:
                raise MaintenanceContractError(
                    "PLATFORM_WRITER_PERMIT_NOT_FOUND",
                    "writer permit validation failed",
                )
            fence = self._fences[permit.environment_id]
            assert_writer_commit_allowed(
                permit.contract(),
                EnvironmentFenceV1(
                    environment_id=fence.environment_id,
                    mode=fence.mode,
                    fencing_token=fence.fencing_token,
                ),
                database_now=self._clock(),
            )

    def renew_writer_permit(self, permit_id: UUID) -> WriterPermit:
        with self._lock:
            self.assert_writer_permit(permit_id)
            permit = self._permits[permit_id]
            renewed = permit.model_copy(
                update={"lease_until": self._clock() + timedelta(seconds=LEASE_SECONDS)}
            )
            self._permits[permit_id] = renewed
            return renewed

    def retain_writer_permit(self, permit_id: UUID, *, lease_seconds: int) -> WriterPermit:
        if lease_seconds < 1:
            raise ValueError("lease_seconds must be positive")
        with self._lock:
            self.assert_writer_permit(permit_id)
            permit = self._permits[permit_id]
            retained = permit.model_copy(
                update={
                    "writer_kind": "presigned_upload_grant",
                    "lease_until": max(
                        permit.lease_until,
                        self._clock() + timedelta(seconds=lease_seconds),
                    ),
                }
            )
            self._permits[permit_id] = retained
            return retained

    def release_writer_permit(self, permit_id: UUID) -> None:
        with self._lock:
            permit = self._permits.get(permit_id)
            if permit is not None and permit.released_at is None:
                self._permits[permit_id] = permit.model_copy(update={"released_at": self._clock()})

    def writer_inventory(self, environment_id: EnvironmentId) -> tuple[WriterInventoryItem, ...]:
        with self._lock:
            counts: dict[WriterKind, int] = {}
            now = self._clock()
            for permit in self._permits.values():
                if (
                    permit.environment_id == environment_id
                    and permit.released_at is None
                    and permit.lease_until > now
                ):
                    counts[permit.writer_kind] = counts.get(permit.writer_kind, 0) + 1
            return tuple(
                WriterInventoryItem(writer_kind=kind, active_count=count)
                for kind, count in sorted(counts.items())
            )

    def append_platform_audit(self, event: PlatformAuditEvent) -> None:
        with self._lock:
            self.platform_audit_events.append(event)
