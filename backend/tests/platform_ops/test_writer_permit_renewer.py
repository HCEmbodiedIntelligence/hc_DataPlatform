from __future__ import annotations

import threading
from threading import Event
from uuid import UUID

import pytest

from hc_data_platform.platform_control.maintenance_contract import MaintenanceContractError
from hc_data_platform.platform_ops import maintenance
from hc_data_platform.platform_ops.maintenance import (
    InMemoryMaintenanceWriteGate,
    WriterPermit,
    WriterPermitRenewer,
)


class _RecordingGate(InMemoryMaintenanceWriteGate):
    def __init__(self, *, fail_after: int | None = None) -> None:
        super().__init__()
        self.renew_calls = 0
        self.renewed = Event()
        self.fail_after = fail_after

    def renew_writer_permit(self, permit_id: UUID) -> WriterPermit:
        self.renew_calls += 1
        if self.fail_after is not None and self.renew_calls >= self.fail_after:
            raise MaintenanceContractError("PLATFORM_MAINTENANCE", "fenced")
        result = super().renew_writer_permit(permit_id)
        self.renewed.set()
        return result


def test_writer_permit_renewer_shares_single_hub_thread_across_many_permits() -> None:
    gate = _RecordingGate()
    permits = [
        gate.issue_writer_permit(
            environment_id="hub-test",
            writer_id=f"req-{idx}",
            writer_kind="api_command",
        )
        for idx in range(50)
    ]
    renewers = [WriterPermitRenewer(gate, permit.permit_id) for permit in permits]
    for renewer in renewers:
        renewer.start()
    try:
        hub_threads = [
            t for t in threading.enumerate() if t.name == "writer-permit-renewer-hub"
        ]
        assert len(hub_threads) == 1
    finally:
        for renewer in renewers:
            renewer.stop()


def test_writer_permit_renewer_surfaces_renewal_failure_via_hub(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(maintenance, "RENEWAL_INTERVAL_SECONDS", 0.01)
    gate = _RecordingGate(fail_after=1)
    permit = gate.issue_writer_permit(
        environment_id="hub-fail-test",
        writer_id="req-fail",
        writer_kind="api_command",
    )
    renewer = WriterPermitRenewer(gate, permit.permit_id)
    renewer.start()
    deadline = threading.Event()
    for _ in range(100):
        if renewer._entry is not None and renewer._entry.error is not None:
            break
        deadline.wait(0.01)
    renewer.stop()
    with pytest.raises(MaintenanceContractError, match="fenced"):
        renewer.raise_if_failed()
