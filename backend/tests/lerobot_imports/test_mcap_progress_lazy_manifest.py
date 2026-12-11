from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from hc_data_platform.lerobot_imports import mcap_processing
from hc_data_platform.lerobot_imports.router import mcap_progress
from hc_data_platform.security.auth import AuthContext


def _fake_db_context(
    *,
    processing_rows: list[tuple[object, ...]],
    receipt_row: tuple[object, ...] | None,
    source_row: tuple[object, ...] | None,
):
    class _Result:
        def __init__(self, rows: list[tuple[object, ...]], one: tuple[object, ...] | None) -> None:
            self._rows = rows
            self._one = one

        def fetchall(self) -> list[tuple[object, ...]]:
            return self._rows

        def fetchone(self) -> tuple[object, ...] | None:
            return self._one

    class _Conn:
        def execute(self, sql: str, _params: tuple[object, ...] = ()) -> _Result:
            if "FROM" in sql and "ingest.mcap_processing_files" in sql:
                return _Result(processing_rows, None)
            if "ingest.robot_ingest_uploads" in sql:
                return _Result([], receipt_row)
            if "JOIN ingest.raw_ingest_jobs" in sql:
                return _Result([], source_row)
            return _Result([], None)

    class _Ctx:
        def __enter__(self) -> _Conn:
            return _Conn()

        def __exit__(self, *_args: object) -> None:
            return None

    return lambda: lambda: _Ctx()


def test_progress_evaluates_callable_manifest_lazily(monkeypatch: pytest.MonkeyPatch) -> None:
    manifest_calls = 0

    def load_manifest() -> dict[str, object]:
        nonlocal manifest_calls
        manifest_calls += 1
        return {
            "files": [
                {"path": "capture/demo.mcap"},
                {"path": "capture/notes.txt"},
            ]
        }

    # Case 1: Existing mcap_processing_files rows -> manifest() must NOT be called.
    monkeypatch.setattr(
        mcap_processing,
        "connections",
        _fake_db_context(
            processing_rows=[
                (
                    "proc-1",
                    "capture/demo.mcap",
                    "READY",
                    None,
                    "rec-1",
                    1,
                    datetime(2026, 8, 26, tzinfo=timezone.utc),
                    "robot-1",
                    {},
                    {},
                    [],
                    "task-1",
                    None,
                )
            ],
            receipt_row=None,
            source_row=("robot-1", "task-1", None, "READY", "SUCCEEDED"),
        ),
    )
    out_with_files = mcap_processing.progress(("org-a", "proj-a", "cn-hz"), "raw-1", load_manifest)
    assert manifest_calls == 0
    assert len(out_with_files["files"]) == 1

    # Case 2: No files and missing source -> manifest() must NOT be called.
    monkeypatch.setattr(
        mcap_processing,
        "connections",
        _fake_db_context(processing_rows=[], receipt_row=None, source_row=None),
    )
    out_no_source = mcap_processing.progress(("org-a", "proj-a", "cn-hz"), "raw-1", load_manifest)
    assert manifest_calls == 0
    assert out_no_source["files"] == []

    # Case 3: No files and valid source -> manifest() is called once to synthesize receipt row.
    monkeypatch.setattr(
        mcap_processing,
        "connections",
        _fake_db_context(
            processing_rows=[],
            receipt_row=({"processing_config_snapshot": {"error": "CONFIG_MISSING"}},),
            source_row=("robot-1", "task-1", None, "FAILED", "FAILED"),
        ),
    )
    out_synthesized = mcap_processing.progress(("org-a", "proj-a", "cn-hz"), "raw-1", load_manifest)
    assert manifest_calls == 1
    assert [item["processing_id"] for item in out_synthesized["files"]] == [
        "receipt:capture/demo.mcap"
    ]


def test_router_mcap_progress_passes_lazy_manifest_callable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hc_data_platform.lerobot_imports import router as imports_router

    manifest_calls = 0
    captured_progress_args: list[object] = []

    class _FakeBrowser:
        def __init__(self, _storage: object, _raw_sources: object) -> None:
            return None

        def source(self, *_args: object) -> object:
            return SimpleNamespace(raw_source_id="raw-1")

        def manifest(self, _raw: object) -> dict[str, object]:
            nonlocal manifest_calls
            manifest_calls += 1
            return {"files": []}

    monkeypatch.setattr(imports_router, "_require_import_read", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(imports_router, "OriginalSourceBrowser", _FakeBrowser)
    monkeypatch.setattr(
        mcap_processing,
        "progress",
        lambda scope, raw_id, manifest=None: captured_progress_args.append(
            (scope, raw_id, manifest)
        )
        or {"files": [], "history": [], "same_recording": None},
    )

    service = SimpleNamespace(storage=object(), raw_sources=object())
    auth = AuthContext(
        subject_id="u-1",
        project_ids=frozenset({"proj-a"}),
        region_codes=frozenset({"cn-hz"}),
        scope_pairs=frozenset({("proj-a", "cn-hz")}),
    )
    mcap_progress("proj-a", "cn-hz", "raw-1", auth, "org-a", service)  # type: ignore[arg-type]
    assert manifest_calls == 0
    assert len(captured_progress_args) == 1
    scope, raw_id, passed_manifest = captured_progress_args[0]  # type: ignore[misc]
    assert scope == ("org-a", "proj-a", "cn-hz")
    assert raw_id == "raw-1"
    assert callable(passed_manifest)
    passed_manifest()
    assert manifest_calls == 1
