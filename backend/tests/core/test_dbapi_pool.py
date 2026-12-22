from __future__ import annotations

import sys
from enum import Enum
from types import SimpleNamespace
from uuid import uuid4

import pytest

from hc_data_platform.core import dbapi as dbapi_module
from hc_data_platform.core.context import (
    bind_writer_permit,
    reset_writer_permit,
)
from hc_data_platform.core.dbapi import (
    _PsycopgConnectionPool,
    close_all_connection_pools,
    fence_connection_if_bound,
    pooled_psycopg_connect,
)


class _FakeTxStatus(Enum):
    IDLE = 0
    INTRANS = 1


class _FakeConnection:
    def __init__(self, *, broken: bool = False) -> None:
        self.closed = False
        self.broken = broken
        self.autocommit = False
        self.prepare_threshold: int | None = 5
        self.tx_status = _FakeTxStatus.IDLE
        self.info = SimpleNamespace(transaction_status=_FakeTxStatus.IDLE)
        self.executed: list[tuple[str, object]] = []
        self.commits = 0
        self.rollbacks = 0
        self.close_calls = 0
        self.autocommit_history: list[bool] = []

    def _set_status(self, status: _FakeTxStatus) -> None:
        self.tx_status = status
        self.info.transaction_status = status

    def execute(self, sql: str, params: object = None) -> SimpleNamespace:
        self.executed.append((sql, params))
        if sql == "DISCARD ALL":
            assert self.autocommit is True, "DISCARD ALL must run with autocommit=True"
        self.autocommit_history.append(self.autocommit)
        return SimpleNamespace(fetchone=lambda: None)

    def commit(self) -> None:
        self.commits += 1
        self._set_status(_FakeTxStatus.IDLE)

    def rollback(self) -> None:
        self.rollbacks += 1
        self._set_status(_FakeTxStatus.IDLE)

    def close(self) -> None:
        self.close_calls += 1
        self.closed = True


@pytest.fixture(autouse=True)
def _clean_pools():
    close_all_connection_pools()
    yield
    close_all_connection_pools()


def _install_fake_psycopg(monkeypatch: pytest.MonkeyPatch):
    created: list[_FakeConnection] = []

    def connect(dsn: str, **kwargs: object) -> _FakeConnection:
        conn = _FakeConnection()
        created.append(conn)
        return conn

    fake_mod = SimpleNamespace(
        Connection=_FakeConnection,
        connect=connect,
        pq=SimpleNamespace(TransactionStatus=_FakeTxStatus),
    )
    monkeypatch.setitem(sys.modules, "psycopg", fake_mod)
    return created


def test_pool_reuses_connection_across_context_manager_and_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created = _install_fake_psycopg(monkeypatch)

    with pooled_psycopg_connect("postgresql+asyncpg://localhost/app") as c1:
        c1.execute("SELECT 1")
    assert len(created) == 1
    assert created[0].commits == 1
    assert created[0].prepare_threshold is None
    assert created[0].closed is False
    assert ("DISCARD ALL", None) in created[0].executed
    assert created[0].autocommit is False

    c2 = pooled_psycopg_connect("postgresql://localhost/app")
    c2.execute("SELECT 2")
    c2.close()
    assert len(created) == 1
    assert created[0].executed.count(("DISCARD ALL", None)) == 2


def test_pool_rolls_back_dirty_transaction_before_discard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created = _install_fake_psycopg(monkeypatch)

    conn = pooled_psycopg_connect("postgresql://localhost/dirty")
    created[0]._set_status(_FakeTxStatus.INTRANS)
    conn.close()

    assert created[0].rollbacks == 1
    assert ("DISCARD ALL", None) in created[0].executed
    assert created[0].autocommit is False


def test_pool_evicts_broken_or_closed_connections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created = _install_fake_psycopg(monkeypatch)

    c1 = pooled_psycopg_connect("postgresql://localhost/broken")
    c1.close()
    assert len(created) == 1

    created[0].broken = True
    c2 = pooled_psycopg_connect("postgresql://localhost/broken")
    c2.close()
    assert len(created) == 2
    assert created[0].closed is True


def test_pool_enforces_max_size_and_closes_overflow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created = _install_fake_psycopg(monkeypatch)
    pool = _PsycopgConnectionPool("postgresql://localhost/max", max_size=1)

    c1 = pool.acquire()
    c2 = pool.acquire()
    assert len(created) == 2

    c1.close()
    c2.close()
    assert created[0].closed is False
    assert created[1].closed is True
    pool.close_all()


def test_pool_resets_idle_queue_on_fork_without_closing_parent_fds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created = _install_fake_psycopg(monkeypatch)
    pid = [100]
    monkeypatch.setattr(dbapi_module.os, "getpid", lambda: pid[0])

    c1 = pooled_psycopg_connect("postgresql://localhost/fork")
    c1.close()
    assert len(created) == 1

    pid[0] = 200
    c2 = pooled_psycopg_connect("postgresql://localhost/fork")
    assert len(created) == 2
    assert created[0].closed is False
    c2.close()


def test_fenced_connection_works_with_pooled_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created = _install_fake_psycopg(monkeypatch)
    token = bind_writer_permit(uuid4())
    try:
        raw = pooled_psycopg_connect("postgresql://localhost/fenced")
        with fence_connection_if_bound(raw) as conn:
            conn.execute("INSERT INTO t VALUES (1)")
    finally:
        reset_writer_permit(token)

    assert len(created) == 1
    assert any("platform.assert_writer_permit" in sql for sql, _ in created[0].executed)
    assert created[0].commits == 1
    assert ("DISCARD ALL", None) in created[0].executed


def test_psycopg_connection_factory_uses_single_checkout_roundtrip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hc_data_platform.core.context import (
        RequestContext,
        bind_request_context,
        reset_request_context,
    )
    from hc_data_platform.core.dbapi import psycopg_connection_factory
    from hc_data_platform.core.errors import ProblemException

    created = _install_fake_psycopg(monkeypatch)
    token = bind_request_context(
        RequestContext(
            organization_id="org-1",
            project_id="proj-1",
            region_code="cn",
            subject_id="user-1",
            request_id=str(uuid4()),
            platform_admin=False,
        )
    )
    try:
        conn = psycopg_connection_factory("postgresql://localhost/checkout")()
        assert len(created[0].executed) == 1
        sql, _ = created[0].executed[0]
        assert "directory_retired" in sql and "set_config('app.organization_id'" in sql
        conn.close()
    finally:
        reset_request_context(token)

    class _RetiredConn(_FakeConnection):
        def execute(self, sql: str, params: object = None) -> SimpleNamespace:
            super().execute(sql, params)
            return SimpleNamespace(fetchone=lambda: (True,))

    retired_created: list[_RetiredConn] = []
    monkeypatch.setitem(
        sys.modules,
        "psycopg",
        SimpleNamespace(
            Connection=_RetiredConn,
            connect=lambda _dsn, **_kw: (
                retired_created.append(_RetiredConn()) or retired_created[-1]
            ),
            pq=SimpleNamespace(TransactionStatus=_FakeTxStatus),
        ),
    )
    close_all_connection_pools()
    token = bind_request_context(
        RequestContext(
            organization_id="org-retired",
            project_id="proj-1",
            request_id=str(uuid4()),
        )
    )
    try:
        with pytest.raises(ProblemException):
            psycopg_connection_factory("postgresql://localhost/retired")()
        assert len(retired_created[0].executed) == 2  # 1 checkout + 1 DISCARD ALL on release
    finally:
        reset_request_context(token)
def test_pooled_connection_rejects_operations_after_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created = _install_fake_psycopg(monkeypatch)

    conn = pooled_psycopg_connect("postgresql://localhost/returned")
    conn.close()
    conn.close()  # idempotent

    for action in (
        conn.commit,
        conn.rollback,
        conn.cursor,
        lambda: conn.execute("SELECT 1"),
    ):
        with pytest.raises(RuntimeError, match="already been returned"):
            action()

    assert created[0].commits == 0
    assert created[0].rollbacks == 0
