from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from hc_data_platform.collection_tasks import postgres as pg_module
from hc_data_platform.collection_tasks.models import (
    CollectionTarget,
    CollectionTaskRecord,
    CollectionTaskStatus,
)
from hc_data_platform.collection_tasks.postgres import PostgresCollectionTaskRepository


def _make_record(
    status: CollectionTaskStatus = CollectionTaskStatus.ACTIVE,
) -> CollectionTaskRecord:
    now = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    return CollectionTaskRecord(
        collection_task_id="task-1",
        organization_id="org-1",
        project_id="proj-1",
        dataset_id="dataset_0001",
        created_by="user-1",
        name="demo task",
        type="lerobot",
        scenario="tabletop",
        description="",
        target=CollectionTarget(package_count=10),
        quality_threshold=0.8,
        status=status,
        version=1,
        create_fingerprint="0" * 64,
        created_at=now,
        updated_at=now,
    )


class _RecordingCursor:
    def __init__(self, rowcount: int = 1) -> None:
        self.rowcount = rowcount

    def __enter__(self) -> _RecordingCursor:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        return None

    def fetchone(self) -> tuple[str]:
        return ("row",)


class _RecordingConnection:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.closed = False

    def cursor(self) -> _RecordingCursor:
        return _RecordingCursor()

    def commit(self) -> None:
        if self.closed:
            raise RuntimeError("commit called after close")
        self.events.append("commit")

    def rollback(self) -> None:
        self.events.append("rollback")

    def close(self) -> None:
        self.closed = True
        self.events.append("close")


def _build_repo(
    monkeypatch: pytest.MonkeyPatch,
    *,
    current_status: CollectionTaskStatus,
    next_status: CollectionTaskStatus,
) -> tuple[PostgresCollectionTaskRepository, list[str]]:
    events: list[str] = []
    current_record = _make_record(current_status)
    next_record = _make_record(next_status)

    monkeypatch.setattr(pg_module, "task_upload_region", lambda *_a, **_kw: "global")
    monkeypatch.setattr(pg_module, "ensure_task_dataset", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        pg_module,
        "current_request_context",
        lambda: SimpleNamespace(region_code="global", subject_id="user-1"),
    )

    repo = PostgresCollectionTaskRepository(lambda: _RecordingConnection(events))
    monkeypatch.setattr(repo, "_select_task", lambda *_a, **_kw: current_record)
    monkeypatch.setattr(repo, "_record", lambda _row: next_record)
    monkeypatch.setattr(repo, "_audit", lambda *_a, **_kw: None)
    monkeypatch.setattr(repo, "_notify_lifecycle_transition", lambda *_a, **_kw: None)
    return repo, events


def test_create_commits_before_closing_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    repo, events = _build_repo(
        monkeypatch,
        current_status=CollectionTaskStatus.ACTIVE,
        next_status=CollectionTaskStatus.ACTIVE,
    )

    repo.create(_make_record(CollectionTaskStatus.ACTIVE))

    assert events == ["commit", "close"]


def test_close_commits_before_closing_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    repo, events = _build_repo(
        monkeypatch,
        current_status=CollectionTaskStatus.ACTIVE,
        next_status=CollectionTaskStatus.CLOSED,
    )

    repo.close(
        organization_id="org-1",
        project_id="proj-1",
        collection_task_id="task-1",
        expected_version=1,
    )

    assert events == ["commit", "close"]


def test_cancel_commits_before_closing_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    repo, events = _build_repo(
        monkeypatch,
        current_status=CollectionTaskStatus.ACTIVE,
        next_status=CollectionTaskStatus.CANCELLED,
    )

    repo.cancel(
        organization_id="org-1",
        project_id="proj-1",
        collection_task_id="task-1",
        expected_version=1,
    )

    assert events == ["commit", "close"]


def test_reopen_commits_before_closing_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    repo, events = _build_repo(
        monkeypatch,
        current_status=CollectionTaskStatus.CLOSED,
        next_status=CollectionTaskStatus.ACTIVE,
    )

    repo.reopen(
        organization_id="org-1",
        project_id="proj-1",
        collection_task_id="task-1",
        expected_version=1,
    )

    assert events == ["commit", "close"]
