from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from hc_data_platform.core.errors import ProblemException
from hc_data_platform.quality import (
    FindingSeverity,
    QcFinding,
    QcReportV1,
    QualityCode,
    QualityProfileV1,
    QualityStatus,
)
from hc_data_platform.quality.models import AutoQualityProblemV1
from hc_data_platform.quality.router import configure_quality_repository, router
from hc_data_platform.security.auth import AuthContext


class _Repository:
    def __init__(
        self,
        report: QcReportV1,
        problems: tuple[AutoQualityProblemV1, ...] = (),
    ) -> None:
        self.report = report
        self.problems = problems

    def put_profile(self, project_id: str, profile: QualityProfileV1) -> None:
        del project_id, profile

    def get_profile(
        self, project_id: str, profile_id: str, profile_version: int
    ) -> QualityProfileV1 | None:
        del project_id, profile_id, profile_version
        return None

    def get_report(
        self, *, project_id: str, region_code: str, rollout_id: str
    ) -> QcReportV1 | None:
        if (project_id, region_code, rollout_id) != ("p1", "cn-hz", "rollout-1"):
            return None
        return self.report

    def list_problem_reports(
        self, *, project_id: str, region_code: str
    ) -> tuple[AutoQualityProblemV1, ...]:
        if (project_id, region_code) != ("p1", "cn-hz"):
            return ()
        return self.problems


def _report() -> QcReportV1:
    profile = QualityProfileV1(profile_id="quality-router", required_topics=frozenset())
    return QcReportV1.build(
        rollout_id="rollout-1",
        source_sha256="a" * 64,
        profile_id=profile.profile_id,
        profile_version=profile.profile_version,
        profile_sha256=profile.content_sha256(),
        engine_version=profile.engine_version,
        start_ns=0,
        end_ns=1,
        status=QualityStatus.PASS,
        topic_metrics=(),
        findings=(),
    )


def _client(*extra_capabilities: str) -> TestClient:
    configure_quality_repository(_Repository(_report()))
    app = FastAPI()

    @app.exception_handler(ProblemException)
    async def handle_problem(_request: Request, exc: ProblemException) -> JSONResponse:
        return JSONResponse(exc.problem.model_dump(mode="json"), status_code=exc.problem.status)

    @app.middleware("http")
    async def install_auth(request: Request, call_next: Any) -> Any:
        request.state.auth_context = AuthContext(
            subject_id="quality-router-reader",
            project_ids=frozenset({"p1"}),
            region_codes=frozenset({"cn-hz"}),
            capabilities=frozenset({"upload.read", "upload.manage", *extra_capabilities}),
            scope_pairs=frozenset({("p1", "cn-hz"), ("p1", None)}),
        )
        return await call_next(request)

    app.include_router(router)
    return TestClient(app)


def test_rollout_quality_is_tenant_scoped_and_not_cacheable() -> None:
    response = _client().get("/api/v1/projects/p1/regions/cn-hz/rollouts/rollout-1/quality")

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json()["status"] == "PASS"


def test_independent_qc_configuration_is_replaced_by_capture_scheme():
    profile = QualityProfileV1(profile_id="independent", required_topics=frozenset())
    url = "/api/v1/projects/p1/quality-profiles"
    body = profile.model_dump(mode="json")
    assert _client().post(url, json=body).status_code == 403
    response = _client("quality.manage").post(url, json=body)
    assert response.status_code == 409
    assert response.json()['code'] == 'CAPTURE_SCHEME_REQUIRED'


@pytest.mark.parametrize(
    ("session_id", "source_import_id", "source_episode_index"),
    [("upload-session-1", None, None), (None, "native-import-1", 0), (None, "native-import-1", 7)],
)
def test_failed_quality_report_is_projected_into_unified_problem_data(
    session_id: str | None,
    source_import_id: str | None,
    source_episode_index: int | None,
) -> None:
    profile = QualityProfileV1(
        profile_id="quality-router",
        required_topics=frozenset(),
    )
    report = QcReportV1.build(
        rollout_id="rollout-1",
        source_sha256="b" * 64,
        profile_id=profile.profile_id,
        profile_version=profile.profile_version,
        profile_sha256=profile.content_sha256(),
        engine_version=profile.engine_version,
        start_ns=1_725_000_000_000_000_000,
        end_ns=1_725_000_001_000_000_000,
        status=QualityStatus.REJECT,
        topic_metrics=(),
        findings=(
            QcFinding(
                code=QualityCode.CONSECUTIVE_FRAMES_MISSING,
                severity=FindingSeverity.ERROR,
                message="front camera has consecutive missing frames",
                topic="/camera/front",
                start_ns=1_725_000_000_100_000_000,
                end_ns=1_725_000_000_300_000_000,
                observed=12,
                threshold=2,
            ),
        ),
    )
    problem_row = AutoQualityProblemV1.from_report(
        report,
        session_id=session_id,
        source_import_id=source_import_id,
        source_episode_index=source_episode_index,
        data_package_id="data-package-1",
        updated_at=datetime(2026, 8, 26, tzinfo=timezone.utc),
    )
    client = _client()
    configure_quality_repository(_Repository(report, (problem_row,)))

    response = client.get("/api/v1/projects/p1/regions/cn-hz/quality-problems")

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    body = response.json()
    assert body["total"] == 1
    assert body["items"][0]["source"] == "AUTO_QC"
    assert body["items"][0]["session_id"] == session_id
    assert body["items"][0]["source_import_id"] == source_import_id
    assert body["items"][0]["source_episode_index"] == source_episode_index
    assert body["items"][0]["start_ns"] == "1725000000100000000"


def test_quality_problems_filter_search_and_paginate_while_preserving_default_shape() -> None:
    report = _report().model_copy(
        update={
            "status": QualityStatus.REJECT,
            "findings": (
                QcFinding(
                    code=QualityCode.CONSECUTIVE_FRAMES_MISSING,
                    severity=FindingSeverity.ERROR,
                    message="front camera missing",
                    topic="/camera/front",
                    start_ns=10,
                    end_ns=20,
                    observed=5,
                    threshold=2,
                ),
            ),
        }
    )
    items = (
        AutoQualityProblemV1.from_report(
            report.model_copy(update={"rollout_id": "rollout-a"}),
            session_id="s-1",
            data_package_id="pkg-alpha",
            collection_task_id="task-1",
            updated_at=datetime(2026, 8, 26, 3, tzinfo=timezone.utc),
        ).model_copy(update={"id": "qc_" + "a" * 32, "progress": "OPEN"}),
        AutoQualityProblemV1.from_report(
            report.model_copy(update={"rollout_id": "rollout-b"}),
            session_id="s-2",
            data_package_id="pkg-beta",
            collection_task_id="task-1",
            updated_at=datetime(2026, 8, 26, 2, tzinfo=timezone.utc),
        ).model_copy(update={"id": "qc_" + "b" * 32, "progress": "IN_PROGRESS"}),
        AutoQualityProblemV1.from_report(
            report.model_copy(update={"rollout_id": "rollout-c"}),
            session_id="s-3",
            data_package_id="pkg-gamma",
            collection_task_id="task-2",
            updated_at=datetime(2026, 8, 26, 1, tzinfo=timezone.utc),
        ).model_copy(update={"id": "qc_" + "c" * 32, "progress": "OPEN"}),
    )
    client = _client()
    configure_quality_repository(_Repository(report, items))

    # Default (limit=None, include_progress=False) drops IN_PROGRESS & progress field
    default_resp = client.get("/api/v1/projects/p1/regions/cn-hz/quality-problems")
    assert default_resp.status_code == 200
    default_body = default_resp.json()
    assert default_body["total"] == 2
    assert [row["rollout_id"] for row in default_body["items"]] == ["rollout-a", "rollout-c"]
    assert "progress" not in default_body["items"][0]

    # Pushdown-compatible filtering + search + pagination
    filtered = client.get(
        "/api/v1/projects/p1/regions/cn-hz/quality-problems",
        params={
            "include_progress": "true",
            "collection_task_id": "task-1",
            "q": "PKG-BETA",
            "limit": 1,
            "offset": 0,
        },
    )
    assert filtered.status_code == 200
    assert filtered.json()["total"] == 1
    assert [row["rollout_id"] for row in filtered.json()["items"]] == ["rollout-b"]

    paged = client.get(
        "/api/v1/projects/p1/regions/cn-hz/quality-problems",
        params={"include_progress": "true", "limit": 1, "offset": 1},
    )
    assert paged.status_code == 200
    assert paged.json()["total"] == 3
    assert [row["rollout_id"] for row in paged.json()["items"]] == ["rollout-b"]


def test_postgres_list_problem_reports_pushes_filters_into_sql_and_narrows_captures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hc_data_platform.core.context import (
        RequestContext,
        bind_request_context,
        reset_request_context,
    )
    from hc_data_platform.quality import postgres as quality_pg

    executed: list[tuple[str, tuple[object, ...]]] = []
    capture_calls: list[str | None] = []

    class _FakeCursor:
        def __enter__(self) -> _FakeCursor:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def execute(self, query: str, params: tuple[object, ...] = ()) -> None:
            executed.append((query, params))

        def fetchall(self) -> list[tuple[object, ...]]:
            return []

    class _FakeConn:
        def cursor(self) -> _FakeCursor:
            return _FakeCursor()

        def close(self) -> None:
            return None

    monkeypatch.setattr(
        quality_pg,
        "read_captures",
        lambda _cursor, _org, _proj, _reg, task_id=None: capture_calls.append(task_id) or (),
    )
    repo = quality_pg.PostgresQualityRepository(lambda: _FakeConn())
    token = bind_request_context(
        RequestContext(organization_id="org-1", project_id="p1", region_code="cn-hz")
    )
    try:
        rows = repo.list_problem_reports(
            project_id="p1",
            region_code="cn-hz",
            include_discarded=False,
            collection_task_id="task-7",
        )
    finally:
        reset_request_context(token)

    assert rows == ()
    assert capture_calls == []
    assert len(executed) == 2
    q1_sql, q1_params = executed[0]
    q2_sql, q2_params = executed[1]
    assert "COALESCE(resolution.status, '') = 'SUCCEEDED'" in q1_sql
    assert "report.has_findings IS TRUE" in q1_sql
    assert "strpos(summary.rollout_id, ':') > 0" in q1_sql
    assert "p.recording_id = split_part(summary.rollout_id, ':', 1)" in q1_sql
    assert "p.recording_id || ':' || p.episode_id" not in q1_sql
    assert q1_params == ("p1", "cn-hz", False, False, "task-7", "task-7")
    assert "p.status <> 'DISCARDED'" in q2_sql
    assert "q.finding_codes ? 'MCAP_INTERIOR_ACTION_MISSING'" in q2_sql
    assert "r.quality_discarded_at IS NULL" in q2_sql
    assert "r.quality_report_id" in q2_sql
    assert "right(lower(asset_path), 5) = '.mcap'" in q2_sql
    assert "(left(asset_path, 16) = 'source/original/') DESC" in q2_sql
    assert "recording_document" not in q2_sql
    assert "report_document" not in q2_sql
    assert "r.collection_task_id=%s" in q2_sql
    assert "task-7" in q2_params


def test_include_progress_propagates_without_include_discarded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hc_data_platform.core.context import (
        RequestContext,
        bind_request_context,
        reset_request_context,
    )
    from hc_data_platform.quality import postgres as quality_pg

    profile = QualityProfileV1(profile_id="quality-router", required_topics=frozenset())
    findings = (
        QcFinding(
            code=QualityCode.CONSECUTIVE_FRAMES_MISSING,
            severity=FindingSeverity.ERROR,
            message="front camera missing",
            topic="/camera/front",
            start_ns=10,
            end_ns=20,
            observed=5,
            threshold=2,
        ),
    )

    def _build_reject_report(rollout_id: str) -> QcReportV1:
        return QcReportV1.build(
            rollout_id=rollout_id,
            source_sha256="a" * 64,
            profile_id=profile.profile_id,
            profile_version=profile.profile_version,
            profile_sha256=profile.content_sha256(),
            engine_version=profile.engine_version,
            start_ns=0,
            end_ns=1,
            status=QualityStatus.REJECT,
            topic_metrics=(),
            findings=findings,
        )

    report = _build_reject_report("rollout-progress")
    report_in_progress = report
    report_discarded = _build_reject_report("rollout-discarded")

    executed: list[tuple[str, tuple[object, ...]]] = []

    class _FakeCursor:
        def __enter__(self) -> _FakeCursor:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def execute(self, query: str, params: tuple[object, ...] = ()) -> None:
            executed.append((query, params))

        def fetchall(self) -> list[tuple[object, ...]]:
            if len(executed) == 1:
                now = datetime(2026, 8, 26, tzinfo=timezone.utc)
                return [
                    (
                        report_in_progress.model_dump(mode="json"),
                        "s-1",
                        "pkg-1",
                        now,
                        None,
                        None,
                        "task-1",
                        "IN_PROGRESS",
                    ),
                    (
                        report_discarded.model_dump(mode="json"),
                        "s-2",
                        "pkg-2",
                        now,
                        None,
                        None,
                        "task-1",
                        "DISCARDED",
                    ),
                ]
            return []

    class _FakeConn:
        def cursor(self) -> _FakeCursor:
            return _FakeCursor()

        def close(self) -> None:
            return None

    monkeypatch.setattr(quality_pg, "read_captures", lambda *_args, **_kwargs: ())
    pg_repo = quality_pg.PostgresQualityRepository(lambda: _FakeConn())
    token = bind_request_context(
        RequestContext(organization_id="org-1", project_id="p1", region_code="cn-hz")
    )
    try:
        rows = pg_repo.list_problem_reports(
            project_id="p1",
            region_code="cn-hz",
            include_discarded=False,
            include_progress=True,
        )
    finally:
        reset_request_context(token)

    assert [row.rollout_id for row in rows] == ["rollout-progress"]
    assert rows[0].progress == "IN_PROGRESS"
    assert executed[0][1] == ("p1", "cn-hz", False, True, None, None)

    recorded_calls: list[dict[str, object]] = []

    class _ForwardingRepo(_Repository):
        def list_problem_reports(
            self,
            *,
            project_id: str,
            region_code: str,
            include_discarded: bool = False,
            include_progress: bool = False,
        ) -> tuple[AutoQualityProblemV1, ...]:
            recorded_calls.append(
                {
                    "project_id": project_id,
                    "region_code": region_code,
                    "include_discarded": include_discarded,
                    "include_progress": include_progress,
                }
            )
            return self.problems

    row_in_progress = AutoQualityProblemV1.from_report(
        report_in_progress,
        session_id="s-1",
        data_package_id="pkg-1",
        collection_task_id="task-1",
        updated_at=datetime(2026, 8, 26, tzinfo=timezone.utc),
    ).model_copy(update={"id": "qc_" + "d" * 32, "progress": "IN_PROGRESS"})
    client = _client()
    configure_quality_repository(_ForwardingRepo(report, (row_in_progress,)))
    resp = client.get(
        "/api/v1/projects/p1/regions/cn-hz/quality-problems",
        params={"include_progress": "true"},
    )
    assert resp.status_code == 200
    assert [item["rollout_id"] for item in resp.json()["items"]] == ["rollout-progress"]
    assert recorded_calls == [
        {
            "project_id": "p1",
            "region_code": "cn-hz",
            "include_discarded": False,
            "include_progress": True,
        }
    ]


def test_postgres_list_problem_reports_narrows_read_captures_by_report_task_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hc_data_platform.core.context import (
        RequestContext,
        bind_request_context,
        reset_request_context,
    )
    from hc_data_platform.quality import postgres as quality_pg

    capture_calls: list[dict[str, object]] = []
    report_rows: list[tuple[object, ...]] = []

    class _FakeCursor:
        def __init__(self) -> None:
            self._call = 0

        def __enter__(self) -> _FakeCursor:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def execute(self, _query: str, _params: tuple[object, ...] = ()) -> None:
            self._call += 1

        def fetchall(self) -> list[tuple[object, ...]]:
            if self._call == 2:
                return list(report_rows)
            return []

    class _FakeConn:
        def cursor(self) -> _FakeCursor:
            return _FakeCursor()

        def close(self) -> None:
            return None

    def fake_read_captures(
        _cur, _org, _proj, _reg, task_id=None, *, task_ids=None, raw_source_ids=None
    ):
        capture_calls.append(
            {
                "task_id": task_id,
                "task_ids": list(task_ids) if task_ids is not None else None,
                "raw_source_ids": list(raw_source_ids) if raw_source_ids is not None else None,
            }
        )
        return ()

    monkeypatch.setattr(quality_pg, "read_captures", fake_read_captures)
    repo = quality_pg.PostgresQualityRepository(lambda: _FakeConn())
    token = bind_request_context(
        RequestContext(organization_id="org-1", project_id="p1", region_code="cn-hz")
    )
    try:
        now = datetime(2026, 8, 26, tzinfo=timezone.utc)
        report_rows = [
            (
                "ep", "rep-1", "d1", "rec-1", "ep-1", "r1",
                "pkg-1", now, "task-2", False, "a.mcap", "raw-2",
            ),
            (
                "rec", "rep-2", "d2", "rec-2", None, "r2",
                "pkg-2", now, "task-1", False, "b.mcap", "raw-1",
            ),
        ]
        repo.list_problem_reports(project_id="p1", region_code="cn-hz")

        report_rows = [
            (
                "ep", "rep-1", "d1", "rec-1", "ep-1", "r1",
                "pkg-1", now, "task-2", False, "a.mcap", "raw-2",
            ),
            (
                "rec", "rep-2", "d2", "rec-2", None, "r2",
                "pkg-2", now, None, False, "b.mcap", "raw-1",
            ),
        ]
        repo.list_problem_reports(project_id="p1", region_code="cn-hz")
    finally:
        reset_request_context(token)

    assert capture_calls == [
        {
            "task_id": None,
            "task_ids": ["task-1", "task-2"],
            "raw_source_ids": ["raw-1", "raw-2"],
        },
        {
            "task_id": None,
            "task_ids": None,
            "raw_source_ids": ["raw-1", "raw-2"],
        },
    ]


def test_postgres_list_problem_reports_skips_toast_hydration_when_all_resolved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from hc_data_platform.core.context import (
        RequestContext,
        bind_request_context,
        reset_request_context,
    )
    from hc_data_platform.quality import postgres as quality_pg

    executed_sql: list[str] = []
    now = datetime(2026, 8, 26, tzinfo=timezone.utc)
    meta_rows = [
        (
            "ep", "rep-1", "d1", "rec-1", "ep-1", "r1",
            "pkg-1", now, "task-1", False, "a.mcap", "raw-1",
        ),
        (
            "rec", "rep-2", "d2", "rec-2", None, "r2",
            "pkg-2", now, "task-1", False, "b.mcap", "raw-2",
        ),
    ]

    class _FakeCursor:
        def __enter__(self) -> _FakeCursor:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def execute(self, query: str, _params: tuple[object, ...] = ()) -> None:
            executed_sql.append(query)

        def fetchall(self) -> list[tuple[object, ...]]:
            if len(executed_sql) == 2:
                return list(meta_rows)
            return []

    class _FakeConn:
        def cursor(self) -> _FakeCursor:
            return _FakeCursor()

        def close(self) -> None:
            return None

    captures = (
        SimpleNamespace(
            source_import_id="raw-1",
            source_path="a.mcap",
            recording_id="rec-1",
            canonical_episode_id=None,
            stage="READY",
            qc_outcome="PASS",
        ),
        SimpleNamespace(
            source_import_id="raw-2",
            source_path="b.mcap",
            recording_id="rec-2",
            canonical_episode_id=None,
            stage="PREPARING",
            qc_outcome=None,
        ),
    )
    monkeypatch.setattr(quality_pg, "read_captures", lambda *_args, **_kwargs: captures)
    repo = quality_pg.PostgresQualityRepository(lambda: _FakeConn())
    token = bind_request_context(
        RequestContext(organization_id="org-1", project_id="p1", region_code="cn-hz")
    )
    try:
        rows = repo.list_problem_reports(
            project_id="p1",
            region_code="cn-hz",
            include_discarded=False,
            include_progress=False,
        )
    finally:
        reset_request_context(token)

    assert rows == ()
    assert len(executed_sql) == 2
    assert all("report_document" not in sql for sql in executed_sql)
