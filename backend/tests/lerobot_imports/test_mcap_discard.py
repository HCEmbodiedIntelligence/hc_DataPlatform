from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from hc_data_platform.collection_tasks.captures import capture_counts, capture_from_row
from hc_data_platform.core.errors import ProblemException
from hc_data_platform.dashboard.models import TaskPackageMainState
from hc_data_platform.dashboard.recording_projection import recording_package
from hc_data_platform.dashboard.service import _blockers, _data_issues, _package_main_state
from hc_data_platform.lerobot_imports import mcap_processing
from hc_data_platform.lerobot_imports.mcap_retention import purge_failed
from hc_data_platform.lerobot_imports.router import DiscardMcapProcessing, discard_mcap
from hc_data_platform.object_storage.memory import InMemoryObjectStorage
from hc_data_platform.security.auth import AuthContext

NOW = datetime(2026, 12, 11, tzinfo=timezone.utc)


def test_discarded_failed_mcap_excluded_from_dashboard_issues_and_counts():
    item = capture_from_row(
        (
            "upload-1",
            "task-1",
            "robot-1",
            "dataset-1",
            None,
            "COMMITTED",
            NOW,
            NOW,
            None,
            None,
            None,
            "DISCARDED",
            None,
            [],
            "CONTINUOUS",
            "proc-1",
            "proc-1",
            "raw-1",
            "teleop_20261203_160848/raw.mcap",
            None,
            None,
            None,
        )
    )
    assert item.stage == "DISCARDED"
    assert capture_counts((item,)).failed_count == 0
    fact = recording_package(item)
    assert _package_main_state(fact) is TaskPackageMainState.DISCARDED
    assert _blockers((fact,), "task-1") == ()
    assert _data_issues((fact,)) == ()


def test_purge_failed_accepts_discarded_unregistered_preparation():
    store = InMemoryObjectStorage()
    ident = "b" * 64
    prefix = f"derived-mcap/o/p/r/{ident}/"
    store.objects[prefix + "partial"] = b"abc"
    results = iter([("DISCARDED", None), None])
    db = SimpleNamespace(execute=lambda *a: SimpleNamespace(fetchone=lambda: next(results)))

    @contextmanager
    def connections():
        yield db

    assert (
        purge_failed(
            SimpleNamespace(storage=store, connections=connections), ("o", "p", "r"), ident
        )
        == 3
    )
    assert prefix + "partial" not in store.objects


def _make_fake_connections(state: dict):
    class _CursorResult:
        def __init__(self, rows=None, one=None, rowcount=0):
            self._rows = rows or []
            self._one = one
            self.rowcount = rowcount

        def fetchall(self):
            return list(self._rows)

        def fetchone(self):
            return self._one

    class _Conn:
        def __init__(self):
            self.committed = False

        def execute(self, sql: str, params: tuple = ()):
            norm = " ".join(sql.split())
            if norm.startswith("SELECT pg_advisory_xact_lock"):
                return _CursorResult()
            if norm.startswith("SELECT pg_try_advisory_lock"):
                return _CursorResult(one=(True,))
            if norm.startswith("SELECT pg_advisory_unlock"):
                return _CursorResult(one=(True,))
            if "SELECT upload_id FROM ingest.raw_sources" in norm:
                return _CursorResult(one=(state["upload_id"],) if state["source_exists"] else None)
            if (
                "SELECT DISTINCT ON (source_path) processing_id, source_path, status, recording_id"
                in norm
            ):
                rows = [
                    (f["processing_id"], f["path"], f["status"], f["recording_id"])
                    for f in state["files"]
                ]
                return _CursorResult(rows=rows)
            if "UPDATE ingest.mcap_processing_files SET status='DISCARDED'" in norm:
                actor = params[0]
                target = params[4]
                targets = set(target if isinstance(target, list) else [target])
                count = 0
                for f in state["files"]:
                    if (
                        f["processing_id"] in targets
                        and f["status"] == "FAILED"
                        and f["recording_id"] is None
                    ):
                        f["status"] = "DISCARDED"
                        f["discarded_by"] = actor
                        f["discarded_at"] = NOW
                        count += 1
                return _CursorResult(rowcount=count)
            if "SELECT 1 FROM ingest.raw_ingest_jobs" in norm:
                return _CursorResult(one=(1,))
            if "SELECT DISTINCT ON (source_path) status,error,attempts,processing_id" in norm:
                return _CursorResult(
                    rows=[
                        (f["status"], f.get("error"), f.get("attempts", 1), f["processing_id"])
                        for f in state["files"]
                    ]
                )
            if "SELECT status FROM ingest.raw_ingest_jobs" in norm:
                return _CursorResult(one=(state["job_status"],) if state["job_exists"] else None)
            if norm.startswith("UPDATE ingest.raw_ingest_jobs"):
                state["job_status"] = params[0]
                return _CursorResult(rowcount=1)
            if norm.startswith("UPDATE ingest.raw_sources"):
                state["processing_status"] = params[0]
                return _CursorResult(rowcount=1)
            if norm.startswith("UPDATE ingest.robot_ingest_uploads"):
                return _CursorResult(rowcount=1)
            if "SELECT status,recording_id FROM ingest.mcap_processing_files" in norm:
                ident = params[3]
                match = next((f for f in state["files"] if f["processing_id"] == ident), None)
                return _CursorResult(
                    one=(match["status"], match["recording_id"]) if match else None
                )
            if "SELECT 1 FROM ingest.recording_upload_assets" in norm:
                return _CursorResult(one=None)
            return _CursorResult()

        def commit(self):
            self.committed = True

    @contextmanager
    def _ctx():
        yield _Conn()

    return lambda: lambda: _ctx()


def test_discard_file_transitions_failed_mcap_and_is_idempotent(monkeypatch: pytest.MonkeyPatch):
    ident = "a" * 64
    state = {
        "upload_id": "up-1",
        "source_exists": True,
        "job_exists": True,
        "job_status": "FAILED",
        "processing_status": "FAILED",
        "files": [
            {
                "processing_id": ident,
                "path": "teleop_20261203_160848/raw.mcap",
                "status": "FAILED",
                "recording_id": None,
                "error": "MCAP_TIME_DISCONTINUITY: unordered",
                "attempts": 1,
            }
        ],
    }
    monkeypatch.setattr(mcap_processing, "connections", _make_fake_connections(state))
    called = []
    monkeypatch.setattr(
        mcap_processing,
        "progress",
        lambda scope, raw_id, manifest=None: {
            "files": [{"processing_id": ident, "status": state["files"][0]["status"]}],
            "history": [],
            "same_recording": None,
        },
    )
    store = InMemoryObjectStorage()
    store.objects[f"derived-mcap/org/proj/reg/{ident}/temp.bin"] = b"1234"
    store.objects["raw/org/proj/reg/raw-1/raw.mcap"] = b"keep"

    out = mcap_processing.discard_file(
        ("org", "proj", "reg"),
        "raw-1",
        processing_id=ident,
        actor="user-1",
        storage=store,
    )
    assert state["files"][0]["status"] == "DISCARDED"
    assert state["files"][0]["discarded_by"] == "user-1"
    assert state["job_status"] == "DISCARDED"
    assert state["processing_status"] == "DISCARDED"
    assert out["files"][0]["status"] == "DISCARDED"
    assert f"derived-mcap/org/proj/reg/{ident}/temp.bin" not in store.objects
    assert store.objects["raw/org/proj/reg/raw-1/raw.mcap"] == b"keep"

    # Idempotent repeat call
    out2 = mcap_processing.discard_file(
        ("org", "proj", "reg"),
        "raw-1",
        processing_id=ident,
        actor="user-1",
        storage=store,
    )
    assert out2["files"][0]["status"] == "DISCARDED"
    assert not called


def test_discard_file_handles_mixed_ready_and_failed_and_rejects_ready(
    monkeypatch: pytest.MonkeyPatch,
):
    state = {
        "upload_id": "up-1",
        "source_exists": True,
        "job_exists": True,
        "job_status": "FAILED",
        "processing_status": "FAILED",
        "files": [
            {
                "processing_id": "p-ready",
                "path": "a.mcap",
                "status": "READY",
                "recording_id": "rec-1",
            },
            {"processing_id": "p-fail", "path": "b.mcap", "status": "FAILED", "recording_id": None},
        ],
    }
    monkeypatch.setattr(mcap_processing, "connections", _make_fake_connections(state))
    monkeypatch.setattr(
        mcap_processing,
        "progress",
        lambda *a, **kw: {"files": state["files"], "history": [], "same_recording": None},
    )

    with pytest.raises(ProblemException) as exc:
        mcap_processing.discard_file(
            ("org", "proj", "reg"), "raw-1", processing_id="p-ready", actor="u1"
        )
    assert exc.value.problem.code == "MCAP_DISCARD_NOT_ALLOWED"

    mcap_processing.discard_file(
        ("org", "proj", "reg"), "raw-1", processing_id="p-fail", actor="u1"
    )
    assert state["files"][1]["status"] == "DISCARDED"
    assert state["job_status"] == "SUCCEEDED"
    assert state["processing_status"] == "READY"


def test_discard_file_handles_receipt_failure_without_processing_rows(
    monkeypatch: pytest.MonkeyPatch,
):
    state = {
        "upload_id": "up-1",
        "source_exists": True,
        "job_exists": True,
        "job_status": "FAILED",
        "processing_status": "FAILED",
        "files": [],
    }
    monkeypatch.setattr(mcap_processing, "connections", _make_fake_connections(state))
    monkeypatch.setattr(
        mcap_processing,
        "progress",
        lambda *a, **kw: {"files": [], "history": [], "same_recording": None},
    )

    mcap_processing.discard_file(
        ("org", "proj", "reg"),
        "raw-1",
        processing_id="receipt:teleop.mcap",
        actor="u1",
    )
    assert state["job_status"] == "DISCARDED"
    assert state["processing_status"] == "DISCARDED"


def test_router_discard_mcap_enforces_scope_and_clears_dashboard_cache(
    monkeypatch: pytest.MonkeyPatch,
):
    from hc_data_platform.dashboard import router as dashboard_router
    from hc_data_platform.lerobot_imports import router as imports_router

    cleared = []
    monkeypatch.setattr(
        dashboard_router,
        "get_dashboard_service",
        lambda: SimpleNamespace(
            _repository=SimpleNamespace(clear_task_status_cache=lambda: cleared.append(True))
        ),
    )

    class _FakeBrowser:
        def __init__(self, *_args):
            pass

        def source(self, *_args):
            return SimpleNamespace(
                raw_source_id="raw-1", source_format=SimpleNamespace(value="MCAP")
            )

        def manifest(self, _raw):
            return {"files": []}

    monkeypatch.setattr(imports_router, "OriginalSourceBrowser", _FakeBrowser)
    monkeypatch.setattr(imports_router, "authorize_scope", lambda *a, **kw: None)
    captured = {}
    monkeypatch.setattr(
        mcap_processing,
        "discard_file",
        lambda scope, raw_id, **kw: (
            captured.update({"scope": scope, "raw_id": raw_id, **kw})
            or {"files": [], "history": [], "same_recording": None}
        ),
    )

    service = SimpleNamespace(storage=object(), raw_sources=object())
    auth = AuthContext(
        subject_id="u-1",
        project_ids=frozenset({"proj-a"}),
        region_codes=frozenset({"cn-hz"}),
        scope_pairs=frozenset({("proj-a", "cn-hz")}),
    )
    discard_mcap(
        "proj-a",
        "cn-hz",
        "raw-1",
        auth,
        "org-a",
        service,  # type: ignore[arg-type]
        DiscardMcapProcessing(processing_id="proc-1"),
    )
    assert captured["scope"] == ("org-a", "proj-a", "cn-hz")
    assert captured["raw_id"] == "raw-1"
    assert captured["processing_id"] == "proc-1"
    assert captured["actor"] == "u-1"
    assert cleared == [True]
