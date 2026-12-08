import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from hc_data_platform.core.app import create_app
from hc_data_platform.core.config import Settings
from hc_data_platform.core.dbapi import psycopg_connection_factory
from hc_data_platform.platform_ops.maintenance import PostgresMaintenanceRepository
from hc_data_platform.robot_ingest.models import CreateRobotIngestIdentity, IssueCredentialCommand
from hc_data_platform.robot_ingest.router import get_robot_ingest_service
from hc_data_platform.robot_ingest.service import RobotIngestService
from hc_data_platform.security.auth import AuthContext
from hc_data_platform.security.http import require_auth_context
from hc_data_platform.teleoperation.store import PresenceStore


@pytest.fixture
def endpoints():
    org = "xr-" + uuid4().hex
    auth = AuthContext(
        subject_id="op",
        project_ids=frozenset({"p"}),
        region_codes=frozenset(),
        organization_ids=frozenset({org}),
        organization_scope_triples=frozenset({(org, "p", None)}),
        organization_scoped_capabilities=frozenset(
            (org, "p", c) for c in ("robot.read", "teleoperation.connect", "ingest_source.manage")
        ),
    )
    service = RobotIngestService.in_memory()
    robot = "r1"
    identity = service.create_identity(
        auth=auth,
        organization_id=org,
        project_id="p",
        command=CreateRobotIngestIdentity(robot_id=robot, allowed_formats=("MCAP",)),
    ).data
    issued = service.issue_credential(
        auth=auth,
        organization_id=org,
        project_id="p",
        ingest_identity_id=identity.ingest_identity_id,
        command=IssueCredentialCommand(),
    ).credential
    dsn = os.getenv("TELEOP_TEST_POSTGRES_DSN")
    app = create_app(
        settings=Settings(environment="test", runtime_backend="memory"),
        maintenance_write_gate=PostgresMaintenanceRepository.from_dsn(dsn) if dsn else None,
    )
    if dsn:
        app.state.teleoperation = PresenceStore(psycopg_connection_factory(dsn))
    app.dependency_overrides[get_robot_ingest_service] = lambda: service
    app.dependency_overrides[require_auth_context] = lambda: auth
    with TestClient(app) as http:
        yield http, org, auth, {"Authorization": "Bearer " + issued.token}


SYNC = "/api/v1/robot-ingest/teleoperation/sync"


def test_robot_exchange_and_concurrent_reservation(endpoints):
    http, org, auth, headers = endpoints
    robots = f"/api/v1/organizations/{org}/teleoperation/robots"
    sessions = robots + "/r1/sessions"
    device = {"instance_id": str(uuid4()), "name": "lab-arm"}

    def robot(**kwargs):
        return http.post(SYNC, headers=headers, json=device | kwargs)

    assert http.get(robots).json() == []
    assert http.post(SYNC, json=device).status_code == 401
    assert robot().status_code == 200
    assert robot(instance_id=str(uuid4())).status_code == 409
    assert http.get(robots).json()[0]["robot_id"] == "r1"
    assert http.get(robots.replace(org, "elsewhere")).status_code == 403
    with ThreadPoolExecutor(2) as pool:
        reservations = list(pool.map(lambda _: http.post(sessions), range(2)))
    assert sorted(r.status_code for r in reservations) == [201, 409]
    sid = next(r for r in reservations if r.status_code == 201).json()["session_id"]
    path = f"{sessions}/{sid}"
    offer, answer = "v=0\r\ns=offer\r\n", "v=0\r\ns=answer\r\n"
    assert http.get(robots).json()[0]["busy"]
    assert http.post(path + "/sync", json={"offer": offer}).status_code == 200
    assert robot().json()["offer"] == offer
    assert robot(session_id=str(uuid4()), answer=answer).status_code == 409
    assert robot(session_id=sid, answer=answer).status_code == 200
    assert http.post(path + "/sync", json={}).json()["answer"] == answer
    http.app.dependency_overrides[require_auth_context] = lambda: replace(auth, subject_id="other")
    assert http.delete(path).status_code == 409
    http.app.dependency_overrides[require_auth_context] = lambda: auth
    assert http.delete(path).status_code == 204
    assert "session_id" not in robot().json()
    assert http.post(path + "/sync", json={}).status_code == 409


def test_device_sync_reports_remaining_operator_lease_without_extending_it(endpoints, monkeypatch):
    from types import SimpleNamespace

    from hc_data_platform.teleoperation import router
    from hc_data_platform.teleoperation.store import LEASE

    now = [1000.0]
    monkeypatch.setattr(router, "time", SimpleNamespace(time=lambda: now[0]))
    http, org, _, headers = endpoints
    device = {"instance_id": str(uuid4()), "name": "lab-arm"}
    path = f"/api/v1/organizations/{org}/teleoperation/robots/r1/sessions"

    def heartbeat():
        response = http.post(SYNC, headers=headers, json=device)
        response.raise_for_status()
        return response.json()

    assert "lease_remaining_ms" not in heartbeat()
    reservation = http.post(path)
    assert reservation.status_code == 201
    sid = reservation.json()["session_id"]
    assert heartbeat()["lease_remaining_ms"] == LEASE * 1000
    now[0] += LEASE - 0.25
    current = heartbeat()
    assert current["session_id"] == sid and current["lease_remaining_ms"] == 250
    now[0] += 0.25
    expired = heartbeat()
    assert "session_id" not in expired and "lease_remaining_ms" not in expired


def test_lease_and_permission(endpoints, monkeypatch):
    from types import SimpleNamespace

    from hc_data_platform.teleoperation import router

    now = [1000.0]
    monkeypatch.setattr(router, "time", SimpleNamespace(time=lambda: now[0]))
    http, org, auth, headers = endpoints
    robots = f"/api/v1/organizations/{org}/teleoperation/robots"
    sessions = robots + "/r1/sessions"
    device = {"instance_id": str(uuid4()), "name": "VR endpoint"}
    assert http.post(SYNC, headers=headers, json=device).is_success
    http.app.dependency_overrides[require_auth_context] = lambda: replace(
        auth, organization_scoped_capabilities=frozenset({(org, "p", "robot.read")})
    )
    assert http.get(robots).status_code == 200
    assert http.post(sessions).status_code == 403

    def grant(robot_id):
        return replace(
            auth,
            organization_scoped_capabilities=frozenset(
                {(org, "p", "robot.read"), (org, "p", f"teleoperation.connect/{robot_id}")}
            ),
        )

    http.app.dependency_overrides[require_auth_context] = lambda: grant("unassigned")
    assert http.post(sessions).status_code == 403
    http.app.dependency_overrides[require_auth_context] = lambda: grant("r1")
    sid = http.post(sessions).json()["session_id"]
    now[0] += 12
    assert http.post(SYNC, headers=headers, json=device).is_success
    now[0] += 9
    assert http.get(robots).json()[0]["busy"] is False
    assert http.post(f"{sessions}/{sid}/sync", json={}).status_code == 409
    now[0] += 21
    assert http.get(robots).json() == []
    assert http.post(sessions).status_code == 409
    assert http.post(SYNC, headers=headers, json=device | {"instance_id": str(uuid4())}).is_success


def test_capture_round_trip_keeps_machine_receipt_and_rejects_stale_commands(endpoints):
    from dataclasses import replace
    from types import SimpleNamespace
    from unittest.mock import Mock

    from hc_data_platform.collection_tasks.router import get_collection_task_service

    http, org, auth, headers = endpoints
    base = f"/api/v1/organizations/{org}/teleoperation/robots/r1"
    device = {
        "instance_id": str(uuid4()),
        "name": "capture",
        "capture_project": "p",
        "capture_tasks": ["t1"],
    }
    assert http.post(SYNC, headers=headers, json=device).status_code == 200
    sid = http.post(base + "/sessions").json()["session_id"]
    cap = base + "/capture"
    command = {
        "session_id": sid,
        "request_id": str(uuid4()),
        "project_id": "p",
        "task_id": "t1",
        "action": "start",
        "revision": 0,
    }
    assert http.post(cap, json=command).status_code == 403
    grants = auth.organization_scoped_capabilities | {
        (org, "p", "collection_task.read"),
        (org, "p", "ingest.import"),
    }
    http.app.dependency_overrides[require_auth_context] = lambda: replace(
        auth, organization_scoped_capabilities=grants
    )
    tasks = Mock()
    tasks.detail.return_value.public.return_value = SimpleNamespace(
        status=SimpleNamespace(value="ACTIVE")
    )
    http.app.dependency_overrides[get_collection_task_service] = lambda: tasks

    def report(body):
        return http.post(SYNC, headers=headers, json=device | {"session_id": sid} | body)

    for action in ("start", "mark", "stop"):
        state = http.get(cap, params={"project_id": "p"})
        assert state.status_code == 200, state.text
        command.update(action=action, request_id=str(uuid4()), revision=state.json()["revision"])
        pending = http.post(cap, json=command)
        assert pending.status_code == 200, pending.text
        assert pending.json()["state"] == "pending"
        assert http.post(cap, json=command).json() == pending.json()
        receipt = {
            "request_id": command["request_id"],
            "state": "saved" if action == "stop" else "recording",
            "record_id": "episode-qa",
        }
        assert report({"capture_result": receipt}).status_code == 409
        assert report({}).json()["capture_command"] == command
        assert report({}).json()["capture_command"] == command
        assert report({"capture_result": receipt}).status_code == 200
        assert "capture_command" not in report({"capture_result": receipt}).json()
        stale = command | {"request_id": str(uuid4())}
        assert http.post(cap, json=stale).status_code == 409
    assert http.delete(base + "/sessions/" + sid).status_code == 204
    final = http.get(cap, params={"project_id": "p"}).json()
    assert (final["state"], final["record_id"]) == ("saved", "episode-qa")
    assert http.post(cap, json=command).status_code == 409


def test_presence_store_throttles_idle_heartbeats_but_persists_state_changes() -> None:
    import json
    from contextlib import contextmanager

    from hc_data_platform.teleoperation.models import Endpoint

    stored: dict[str, object] = {}
    statements: list[str] = []

    class _FakeCursor:
        def __init__(self) -> None:
            self._rows: list[tuple[object, ...]] = []

        def __enter__(self) -> object:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def execute(self, sql: str, params: tuple[object, ...] = ()) -> None:
            statements.append(" ".join(sql.split()))
            if sql.lstrip().startswith("SELECT document"):
                self._rows = [(stored["doc"],)] if "doc" in stored else []
            elif sql.lstrip().startswith("INSERT INTO"):
                if "doc" not in stored:
                    stored["doc"] = json.loads(str(params[2]))
                    self._rows = [(stored["doc"],)]
                else:
                    self._rows = []
            elif sql.lstrip().startswith("UPDATE ingest.teleoperation_endpoints"):
                stored["doc"] = json.loads(str(params[0]))
                self._rows = []

        def fetchone(self) -> tuple[object, ...] | None:
            return self._rows[0] if self._rows else None

    @contextmanager
    def _fake_connect():
        yield type("_FakeDB", (), {"cursor": lambda self: _FakeCursor()})()

    ps = PresenceStore(_fake_connect)
    instance_id = str(uuid4())
    # 1. First heartbeat inserts row.
    with ps.edit(
        "o",
        "r1",
        initial=Endpoint(instance_id=instance_id, name="arm", seen=100.0),
        heartbeat_persist_interval=5.0,
    ) as row:
        assert row is not None
        row.seen = 100.0
    assert any(s.startswith("INSERT INTO") for s in statements)
    assert not any(s.startswith("UPDATE ") for s in statements)

    # 2. Idle heartbeat 1.1s later hits in-memory fast-path with zero DB queries.
    statements.clear()
    with ps.edit(
        "o",
        "r1",
        initial=Endpoint(instance_id=instance_id, name="arm", seen=101.1),
        heartbeat_persist_interval=5.0,
    ) as row:
        assert row is not None
        row.seen = 101.1
    assert statements == []
    assert ps._cache["o", "r1"][0].seen == 101.1

    # 3. Idle heartbeat >= 5.0s later persists UPDATE.
    statements.clear()
    with ps.edit(
        "o",
        "r1",
        initial=Endpoint(instance_id=instance_id, name="arm", seen=105.1),
        heartbeat_persist_interval=5.0,
    ) as row:
        assert row is not None
        row.seen = 105.1
    assert any(s.startswith("UPDATE ") for s in statements)

    # 4. State change within 5.0s persists UPDATE immediately.
    statements.clear()
    with ps.edit(
        "o",
        "r1",
        initial=Endpoint(instance_id=instance_id, name="arm", seen=106.0),
        heartbeat_persist_interval=5.0,
    ) as row:
        assert row is not None
        row.seen = 106.0
        row.name = "arm-renamed"
    assert any(s.startswith("UPDATE ") for s in statements)

    # 5. Concurrent DB session update is preserved via FOR UPDATE merge when fast-path persists.
    from hc_data_platform.teleoperation.models import Session

    conc_session = Session(id=uuid4(), owner="op", expires=130.0)
    stored["doc"] = Endpoint(
        instance_id=instance_id, name="arm-renamed", seen=106.0, session=conc_session
    ).model_dump(mode="json")
    statements.clear()
    with ps.edit(
        "o",
        "r1",
        initial=Endpoint(instance_id=instance_id, name="arm-renamed", seen=107.0),
        heartbeat_persist_interval=5.0,
    ) as row:
        assert row is not None
        row.seen = 107.0
        row.capture_project = "proj-x"
    assert statements[0].startswith("SELECT document") and "FOR UPDATE" in statements[0]
    assert any(s.startswith("UPDATE ") for s in statements)
    persisted = Endpoint.model_validate(stored["doc"])
    assert persisted.session is not None and persisted.session.id == conc_session.id
    assert persisted.capture_project == "proj-x"

    # 6. Restarted robot with a new instance_id within 5s window bypasses fast-path.
    statements.clear()
    new_instance_id = str(uuid4())
    with ps.edit(
        "o",
        "r1",
        initial=Endpoint(instance_id=new_instance_id, name="arm-renamed", seen=108.0),
        heartbeat_persist_interval=5.0,
    ) as row:
        assert row is not None
        assert str(row.instance_id) == instance_id
    assert statements[0].startswith("SELECT document") and "FOR UPDATE" in statements[0]


def test_presence_store_fast_path_interleaving_and_subfield_merge(monkeypatch) -> None:
    import json
    from contextlib import contextmanager
    from threading import Event, Lock, Thread

    from hc_data_platform.teleoperation.models import (
        CaptureCommand,
        CaptureReceipt,
        CaptureSlot,
        Endpoint,
        Session,
    )

    stored: dict[str, dict[str, object]] = {}
    db_lock = Lock()

    class _FakeCursor:
        def __init__(self) -> None:
            self._rows: list[tuple[object, ...]] = []

        def __enter__(self) -> object:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def execute(self, sql: str, params: tuple[object, ...] = ()) -> None:
            normalized = " ".join(sql.split())
            if normalized.startswith("SELECT document"):
                doc = stored.get("doc")
                self._rows = [(doc,)] if doc is not None else []
            elif normalized.startswith("SELECT robot_id"):
                doc = stored.get("doc")
                if doc is None:
                    self._rows = []
                else:
                    now, _org, min_seen = params
                    seen = float(doc["seen"])  # type: ignore[arg-type]
                    sess = doc.get("session")
                    busy = bool(isinstance(sess, dict) and float(sess["expires"]) > float(now))
                    if seen > float(min_seen):
                        self._rows = [("r1", doc["name"], seen, busy)]
                    else:
                        self._rows = []
            elif normalized.startswith("INSERT INTO"):
                if "doc" not in stored:
                    stored["doc"] = json.loads(str(params[2]))
                    self._rows = [(stored["doc"],)]
                else:
                    self._rows = []
            elif normalized.startswith("UPDATE ingest.teleoperation_endpoints"):
                stored["doc"] = json.loads(str(params[0]))
                self._rows = []

        def fetchone(self) -> tuple[object, ...] | None:
            return self._rows[0] if self._rows else None

        def fetchall(self) -> list[tuple[object, ...]]:
            return list(self._rows)

    @contextmanager
    def _fake_connect():
        with db_lock:
            yield type("_FakeDB", (), {"cursor": lambda self: _FakeCursor()})()

    ps = PresenceStore(_fake_connect, cache_enabled=True)
    instance_id = uuid4()
    with ps.edit(
        "o",
        "r1",
        initial=Endpoint(instance_id=instance_id, name="arm", seen=100.0),
        heartbeat_persist_interval=5.0,
    ) as row:
        assert row is not None

    # 1. Heartbeat paused at yield while slow-path connect + issue_capture run concurrently.
    entered_yield = Event()
    release_yield = Event()
    sess_id = uuid4()
    req_id = uuid4()
    capture_cmd = CaptureCommand(
        request_id=req_id,
        session_id=sess_id,
        project_id="proj-1",
        task_id="task-1",
        action="start",
        revision=0,
    )

    def _heartbeat() -> None:
        with ps.edit(
            "o",
            "r1",
            initial=Endpoint(instance_id=instance_id, name="arm", seen=101.0),
            heartbeat_persist_interval=5.0,
        ) as row:
            assert row is not None
            row.seen = 101.0
            entered_yield.set()
            assert release_yield.wait(timeout=5.0)

    hb = Thread(target=_heartbeat)
    hb.start()
    assert entered_yield.wait(timeout=5.0)

    # Concurrent slow-path edits (heartbeat_persist_interval=0.0): connect + issue_capture.
    with ps.edit("o", "r1") as row:
        assert row is not None
        row.session = Session(id=sess_id, owner="op-1", expires=125.0)
        row.capture_project = "proj-1"
        row.capture_tasks = ["task-1"]
        row.capture_revision = 1
        row.capture = CaptureSlot(
            owner="op-1",
            instance_id=instance_id,
            command=capture_cmd,
            expires=115.0,
        )

    release_yield.set()
    hb.join(timeout=5.0)

    cached_ep, _ = ps._cache["o", "r1"]
    assert cached_ep.seen == 101.0
    assert cached_ep.session is not None and cached_ep.session.id == sess_id
    assert cached_ep.capture is not None and cached_ep.capture.command.request_id == req_id
    assert cached_ep.capture_revision == 1
    presences = ps.online("o", 102.0)
    assert len(presences) == 1 and presences[0].busy is True and presences[0].last_seen == 101.0

    # 2. Fast-path DB flush preserves concurrent operator session sub-fields (offer/expires)
    #    while applying robot session.answer and capture delivered/receipt updates.
    entered_flush = Event()
    release_flush = Event()
    receipt = CaptureReceipt(
        request_id=req_id,
        state="recording",
        record_id="rec-1",
    )

    def _robot_answer_and_ack() -> None:
        with ps.edit(
            "o",
            "r1",
            initial=Endpoint(instance_id=instance_id, name="arm", seen=102.0),
            heartbeat_persist_interval=5.0,
        ) as row:
            assert row is not None
            entered_flush.set()
            assert release_flush.wait(timeout=5.0)
            row.seen = 106.0
            assert row.session is not None
            row.session.answer = "v=0\r\ns=ans\r\n"
            assert row.capture is not None
            row.capture.delivered = True
            row.capture.receipt = receipt
            row.capture_revision += 1

    robot_thread = Thread(target=_robot_answer_and_ack)
    robot_thread.start()
    assert entered_flush.wait(timeout=5.0)

    # Concurrent sync_operator updates offer & extends session.expires in DB.
    with ps.edit("o", "r1") as row:
        assert row is not None and row.session is not None
        row.session.offer = "v=0\r\ns=offer\r\n"
        row.session.expires = 135.0

    release_flush.set()
    robot_thread.join(timeout=5.0)

    merged = Endpoint.model_validate(stored["doc"])
    assert merged.session is not None
    assert merged.session.offer == "v=0\r\ns=offer\r\n"
    assert merged.session.answer == "v=0\r\ns=ans\r\n"
    assert merged.session.expires == 135.0
    assert merged.capture is not None
    assert merged.capture.delivered is True
    assert merged.capture.receipt == receipt
    assert merged.capture_revision == 2

    # 3. Multi-worker env var disables in-memory cache automatically.
    monkeypatch.setenv("WEB_CONCURRENCY", "2")
    multi_worker_store = PresenceStore(_fake_connect)
    assert multi_worker_store.cache_enabled is False
    with multi_worker_store.edit(
        "o",
        "r1",
        initial=Endpoint(instance_id=instance_id, name="arm", seen=107.0),
        heartbeat_persist_interval=5.0,
    ) as row:
        assert row is not None
    assert multi_worker_store._cache == {}
