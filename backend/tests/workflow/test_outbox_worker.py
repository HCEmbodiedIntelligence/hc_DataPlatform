from __future__ import annotations

import pytest

from hc_data_platform.core.context import current_request_context
from hc_data_platform.platform_ops.maintenance import InMemoryMaintenanceWriteGate
from hc_data_platform.workflow import outbox_worker


class _StopOutboxLoop(Exception):
    pass


class _RecordingDispatcher:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str | None, bool]] = []

    async def dispatch_one(
        self, *, organization_id: str, project_id: str, region_code: str
    ) -> bool:
        context = current_request_context()
        assert organization_id == context.organization_id
        self.calls.append(
            (
                project_id,
                region_code,
                context.organization_id,
                context.service_identity,
            )
        )
        return False


def test_parse_scope_fails_closed_for_legacy_or_ambiguous_values() -> None:
    assert outbox_worker._parse_scope(" organization-a/project-a/cn-east ") == (
        "organization-a",
        "project-a",
        "cn-east",
    )
    for invalid in (
        "project-a/cn-east",
        "organization-a/project-a/cn-east/extra",
        "organization-a//cn-east",
    ):
        with pytest.raises(ValueError, match="organization_id/project_id/region_code"):
            outbox_worker._parse_scope(invalid)


@pytest.mark.asyncio
@pytest.mark.parametrize("discover_local", [False, True])
async def test_worker_binds_exact_organization_scope_and_resets_context(
    monkeypatch: pytest.MonkeyPatch,
    discover_local: bool,
) -> None:
    dispatcher = _RecordingDispatcher()

    async def stop_after_empty_poll(_seconds: float) -> None:
        raise _StopOutboxLoop

    monkeypatch.setattr(outbox_worker.asyncio, "sleep", stop_after_empty_poll)

    with pytest.raises(_StopOutboxLoop):
        await outbox_worker.serve_outbox(
            dispatcher,  # type: ignore[arg-type]
            scopes=() if discover_local else ("organization-a/project-a/cn-east",),
            scope_provider=(lambda: ("organization-a/project-a/cn-east",))
            if discover_local
            else None,
            poll_interval_seconds=0.01,
            batch_size=2,
        )

    assert dispatcher.calls == [("project-a", "cn-east", "organization-a", True)]
    with pytest.raises(RuntimeError, match="no RequestContext"):
        current_request_context()


@pytest.mark.asyncio
async def test_worker_does_not_claim_outbox_while_environment_is_read_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dispatcher = _RecordingDispatcher()
    gate = InMemoryMaintenanceWriteGate()
    gate.set_mode("maintenance-test", "READ_ONLY_MAINTENANCE")

    async def stop_after_empty_poll(_seconds: float) -> None:
        raise _StopOutboxLoop

    monkeypatch.setattr(outbox_worker.asyncio, "sleep", stop_after_empty_poll)

    with pytest.raises(_StopOutboxLoop):
        await outbox_worker.serve_outbox(
            dispatcher,  # type: ignore[arg-type]
            scopes=("organization-a/project-a/cn-east",),
            poll_interval_seconds=0.01,
            batch_size=2,
            maintenance_gate=gate,
            environment_id="maintenance-test",
            writer_id="outbox-test-worker",
        )

    assert dispatcher.calls == []


@pytest.mark.asyncio
async def test_worker_backs_off_when_idle_and_resets_on_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _ToggleDispatcher:
        def __init__(self) -> None:
            self.step = 0

        async def dispatch_one(
            self, *, organization_id: str, project_id: str, region_code: str
        ) -> bool:
            del organization_id, project_id, region_code
            self.step += 1
            return self.step == 5

    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) >= 6:
            raise _StopOutboxLoop

    monkeypatch.setattr(outbox_worker.asyncio, "sleep", fake_sleep)

    with pytest.raises(_StopOutboxLoop):
        await outbox_worker.serve_outbox(
            _ToggleDispatcher(),  # type: ignore[arg-type]
            scopes=("organization-a/project-a/cn-east",),
            poll_interval_seconds=0.5,
            batch_size=1,
        )

    # Polls 1-4 idle (0.5, 1.0, 2.0, 4.0), poll 5 dispatches (no sleep, resets),
    # poll 6-7 idle (0.5, 1.0).
    assert sleeps == [0.5, 1.0, 2.0, 4.0, 0.5, 1.0]
