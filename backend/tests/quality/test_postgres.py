from __future__ import annotations

import asyncio
import os
from collections.abc import Iterator
from urllib.parse import urlsplit
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql

from hc_data_platform.core.context import (
    RequestContext,
    bind_request_context,
    reset_request_context,
)
from hc_data_platform.core.dbapi import normalize_postgres_dsn, psycopg_connection_factory
from hc_data_platform.core.errors import ProblemException
from hc_data_platform.core.migrations import apply_migrations
from hc_data_platform.ingest.raw_sources import (
    CommittedRawSourceGraph,
    PostgresRawSourceRepository,
    RawIngestJob,
    RawIngestJobType,
    RawSource,
    RawSourceEpisode,
    RawSourceFormat,
)
from hc_data_platform.quality import (
    FindingSeverity,
    ImageObservation,
    QcFinding,
    QcReportV1,
    QualityCode,
    QualityEngine,
    QualityProfileV1,
    QualityStatus,
)
from hc_data_platform.quality.internal.reclassify import reclassify_scope
from hc_data_platform.quality.postgres import PostgresQualityRepository

from .test_quality import _input

pytestmark = pytest.mark.integration


def test_policy_reclassification_is_scoped_idempotent_and_preserves_history(
    isolated_dsn: str,
) -> None:
    with psycopg.connect(isolated_dsn) as connection:
        connection.execute(
            """INSERT INTO registry.organization_projects
               (organization_id, project_id, display_name) VALUES ('org-a', 'project-a', 'QC')"""
        )
    token = bind_request_context(
        RequestContext(
            organization_id="org-a",
            project_id="project-a",
            region_code="cn-test",
        )
    )
    try:
        connect = psycopg_connection_factory(isolated_dsn)
        repository = PostgresQualityRepository(connect)
        previous = QualityProfileV1(
            profile_id="policy",
            required_topics={"/camera/front"},
            engine_version="be06-qc/1",
        )
        repository.put_profile("project-a", previous)
        data = _input(
            images={
                "/camera/front": (
                    ImageObservation(timestamp_ns=0, luma_mean=0, fingerprint="dark"),
                )
            }
        )
        original = QualityEngine().evaluate(data, previous)
        assert original.status is QualityStatus.REJECT
        repository.put_report(project_id="project-a", region_code="cn-test", report=original)
        repository.put_report(project_id="project-a", region_code="cn-other", report=original)
        scope = dict(organization_id="org-a", project_id="project-a", region_code="cn-test")
        assert reclassify_scope(connect, **scope, apply=False) == {
            "applied": False,
            "reports": 1,
            "released": 1,
            "risks": 0,
            "profiles": 1,
        }
        assert (
            repository.get_report(project_id="project-a", region_code="cn-test", rollout_id="r1")
            == original
        )
        assert reclassify_scope(connect, **scope, apply=True)["released"] == 1
        updated = repository.get_report(
            project_id="project-a", region_code="cn-test", rollout_id="r1"
        )
        assert updated is not None and updated.status is QualityStatus.PASS
        assert updated.engine_version == "be06-qc/2" and updated.profile_version == 2
        assert (
            repository.get_report(project_id="project-a", region_code="cn-other", rollout_id="r1")
            == original
        )
        assert reclassify_scope(connect, **scope, apply=True)["reports"] == 0
        with connect() as connection:
            row = connection.execute(
                """SELECT report_json FROM qc_reports
                   WHERE project_id=%s AND region_code=%s AND report_sha256=%s""",
                ("project-a", "cn-test", original.content_sha256),
            ).fetchone()
            assert QcReportV1.model_validate(row[0]) == original
        future = previous.model_copy(update={"profile_version": 3, "engine_version": "be06-qc/2"})
        repository.put_profile("project-a", future)
        with pytest.raises(ProblemException) as conflict:
            repository.put_report(
                project_id="project-a",
                region_code="cn-test",
                report=QualityEngine().evaluate(data, future),
                expected_previous_report_sha256=original.content_sha256,
            )
        assert conflict.value.problem.code == "QUALITY_SUMMARY_CHANGED"
        assert (
            repository.get_report(project_id="project-a", region_code="cn-test", rollout_id="r1")
            == updated
        )
    finally:
        reset_request_context(token)


@pytest.fixture
def isolated_dsn() -> Iterator[str]:
    base_dsn = os.environ.get("HC_TEST_POSTGRES_DSN")
    if not base_dsn:
        pytest.skip("HC_TEST_POSTGRES_DSN is not set")
    base_dsn = normalize_postgres_dsn(base_dsn)
    database = f"hc_quality_raw_{uuid4().hex[:12]}"
    with psycopg.connect(base_dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
    dsn = urlsplit(base_dsn)._replace(path=f"/{database}").geturl()
    try:
        asyncio.run(apply_migrations(dsn))
        yield dsn
    finally:
        with psycopg.connect(base_dsn, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database)))


def test_problem_sources_resolve_native_episodes_within_the_report_scope(isolated_dsn: str) -> None:
    with psycopg.connect(isolated_dsn) as connection:
        connection.execute(
            """INSERT INTO registry.organization_projects
               (organization_id, project_id, display_name)
               VALUES ('org-a', 'project-a', 'Raw test A'),
                      ('org-b', 'project-a', 'Raw test B')"""
        )
    token = bind_request_context(
        RequestContext(
            organization_id="org-a",
            project_id="project-a",
            region_code="cn-test",
            subject_id="quality-test",
            request_id="quality-raw-test",
        )
    )
    try:
        connect = psycopg_connection_factory(isolated_dsn)
        raw_sources = PostgresRawSourceRepository(connect)
        for organization, region, import_id in (
            ("org-a", "cn-test", "native-a"),
            ("org-b", "cn-test", "other-organization"),
            ("org-a", "cn-other", "other-region"),
        ):
            scope = dict(organization_id=organization, project_id="project-a", region_code=region)
            raw_sources.register_committed(
                CommittedRawSourceGraph(
                    source=RawSource(
                        **scope,
                        raw_source_id=import_id,
                        upload_id=f"upload-{import_id}",
                        source_format=RawSourceFormat.LEROBOT_V3,
                        source_format_version="v3.0",
                        manifest_key=f"raw/{import_id}/manifest.json",
                        storage_prefix=f"raw/{import_id}",
                        content_hash="a" * 64,
                        file_count=1,
                        total_bytes=1024,
                    ),
                    episodes=tuple(
                        RawSourceEpisode(
                            **scope,
                            raw_source_id=import_id,
                            episode_id=f"episode-{index}",
                            source_episode_index=index,
                        )
                        for index in (0, 7)
                    ),
                    job=RawIngestJob(
                        **scope,
                        raw_source_id=import_id,
                        job_id=f"job-{import_id}",
                        job_type=RawIngestJobType.LEROBOT_IMPORT,
                        adapter_name="lerobot_v3",
                    ),
                )
            )
        repository = PostgresQualityRepository(connect)
        profile = QualityProfileV1(profile_id="quality-raw", required_topics=frozenset())
        repository.put_profile("project-a", profile)
        for rollout_id in ("episode-0", "episode-7", "no-source"):
            repository.put_report(
                project_id="project-a",
                region_code="cn-test",
                report=QcReportV1.build(
                    rollout_id=rollout_id,
                    source_sha256="a" * 64,
                    profile_id=profile.profile_id,
                    profile_version=profile.profile_version,
                    profile_sha256=profile.content_sha256(),
                    engine_version=profile.engine_version,
                    start_ns=0,
                    end_ns=100,
                    status=QualityStatus.REJECT,
                    topic_metrics=(),
                    findings=(
                        QcFinding(
                            code=QualityCode.CONSECUTIVE_FRAMES_MISSING,
                            severity=FindingSeverity.ERROR,
                            message="Missing frames",
                            topic="camera/front",
                            start_ns=0,
                            end_ns=100,
                            observed=12,
                            threshold=2,
                        ),
                    ),
                ),
            )
        rows = {
            row.rollout_id: row
            for row in repository.list_problem_reports(
                project_id="project-a",
                region_code="cn-test",
            )
        }
        assert set(rows) == {"episode-0", "episode-7", "no-source"}
        for index in (0, 7):
            row = rows[f"episode-{index}"]
            assert row.session_id is None
            assert row.source_import_id == "native-a"
            assert row.source_episode_index == index
            assert row.data_package_id == row.rollout_id
        assert rows["no-source"].source_import_id is None
        assert rows["no-source"].source_episode_index is None
        assert repository.list_problem_reports(project_id="project-a", region_code="cn-other") == ()
        with connect() as connection:
            connection.execute(
                """UPDATE ingest.raw_source_episodes SET status='DISCARDED'
                WHERE organization_id='org-a' AND project_id='project-a'
                  AND region_code='cn-test' AND raw_source_id='native-a'
                  AND episode_id='episode-0'"""
            )
        remaining = repository.list_problem_reports(project_id="project-a", region_code="cn-test")
        assert {row.rollout_id for row in remaining} == {"episode-7", "no-source"}
        history = repository.list_problem_reports(
            project_id="project-a", region_code="cn-test", include_discarded=True
        )
        assert [row.rollout_id for row in history if row.discarded] == ["episode-0"]
        archived = next(row for row in history if row.discarded)
        locations = repository.problem_locations(
            "project-a",
            "cn-test",
            archived.report_sha256,
            archived.finding_codes[0],
            None,
            archived.rollout_id,
        )
        assert [(item.topic, item.start_ns, item.end_ns) for item in locations] == [
            ("camera/front", "0", "100")
        ]
        assert repository.get_report(
            project_id="project-a", region_code="cn-test", rollout_id="episode-0"
        ) is not None
    finally:
        reset_request_context(token)



def test_list_problem_reports_pk_sargable_suppression_handles_non_uuid_and_mcap_rollouts(
    isolated_dsn: str,
) -> None:
    from dataclasses import replace
    from datetime import datetime, timezone

    from hc_data_platform.continuous_recordings.asset_models import (
        RetryEpisodeCommand,
    )
    from hc_data_platform.continuous_recordings.models import RecordingScope
    from hc_data_platform.continuous_recordings.repository import (
        PostgresContinuousRecordingRepository,
    )
    from tests.continuous_recordings.test_continuous_recordings import (
        _auth,
        _committed_services,
        _register,
    )
    from tests.continuous_recordings.test_problem_actions import finalized
    from tests.dashboard.test_dashboard_postgres import seed_rollout

    now = datetime(2026, 8, 26, tzinfo=timezone.utc)
    with psycopg.connect(isolated_dsn) as connection:
        connection.execute(
            """INSERT INTO registry.organization_projects
               (organization_id, project_id, display_name)
               VALUES ('org-a', 'project-a', 'PK Sargable Test')"""
        )

    token = bind_request_context(
        RequestContext(
            organization_id="org-a",
            project_id="project-a",
            region_code="cn-test",
            subject_id="quality-test",
            request_id="quality-pk-sargable",
        )
    )
    try:
        connect = psycopg_connection_factory(isolated_dsn)
        scope = RecordingScope(
            organization_id="org-a",
            project_id="project-a",
            region_code="cn-test",
        )
        rec_repo = PostgresContinuousRecordingRepository(connect)
        service, _, _, session_id = _committed_services()
        template = _register(service, session_id).data
        service._repository = rec_repo
        actor = replace(
            _auth(),
            organization_ids=frozenset({"org-a"}),
            region_codes=frozenset({"cn-test"}),
            scope_pairs=frozenset({("project-a", "cn-test")}),
            organization_scope_triples=frozenset({("org-a", "project-a", "cn-test")}),
        )

        rec_discarded_uuid = str(uuid4())
        rec_dup_uuid = str(uuid4())
        rec_active_uuid = str(uuid4())

        finalized_by_rec: dict[str, tuple[dict[str, object], object]] = {}
        for rec_id, suffix in (
            (rec_discarded_uuid, "disc"),
            (rec_dup_uuid, "dup"),
            (rec_active_uuid, "act"),
        ):
            with connect() as connection:
                _, upload_id = seed_rollout(
                    connection,
                    project_id="project-a",
                    region_code="cn-test",
                    suffix=f"sarg-{suffix}-{uuid4().hex[:6]}",
                    at=now,
                )
            rec = template.model_copy(
                update={
                    "scope": scope,
                    "upload_session_id": upload_id,
                    "recording_id": rec_id,
                    "rollout_id": f"rec-rollout-{suffix}",
                    "data_package_id": f"rec-pkg-{suffix}",
                }
            )
            rec_repo.create(rec, actor_id="operator-a", request_id=f"create-{suffix}")
            finalized_by_rec[rec_id] = finalized(service, actor, rec)

        # Mark episode_00 on rec_discarded_uuid as DISCARDED
        disc_args, disc_failed = finalized_by_rec[rec_discarded_uuid]
        service.retry_episode(
            **disc_args,
            episode_id="episode_00",
            command=RetryEpisodeCommand(
                request_id=uuid4(),
                expected_workflow_id=disc_failed.workflow_id,  # type: ignore[attr-defined]
            ),
            discard=True,
        )

        # Mark rec_dup_uuid as duplicate MCAP in ingest.mcap_processing_files
        raw_sources = PostgresRawSourceRepository(connect)
        raw_sources.register_committed(
            CommittedRawSourceGraph(
                source=RawSource(
                    organization_id="org-a",
                    project_id="project-a",
                    region_code="cn-test",
                    raw_source_id="raw-dup-1",
                    upload_id="upload-raw-dup-1",
                    source_format=RawSourceFormat.MCAP,
                    source_format_version="mcap/1",
                    manifest_key="raw/raw-dup-1/manifest.json",
                    storage_prefix="raw/raw-dup-1",
                    content_hash="b" * 64,
                    file_count=1,
                    total_bytes=1024,
                ),
                episodes=(),
                job=RawIngestJob(
                    organization_id="org-a",
                    project_id="project-a",
                    region_code="cn-test",
                    raw_source_id="raw-dup-1",
                    job_id="job-raw-dup-1",
                    job_type=RawIngestJobType.LEROBOT_IMPORT,
                    adapter_name="mcap",
                ),
            )
        )
        with connect() as connection:
            connection.execute(
                """INSERT INTO ingest.mcap_processing_files
                   (organization_id, project_id, region_code, raw_source_id, processing_id,
                    source_path, source_document, configuration, collection_task_id, robot_id,
                    dataset_id, status, recording_id, duplicate_of)
                   VALUES ('org-a', 'project-a', 'cn-test', 'raw-dup-1', 'proc-dup-1',
                           'dup.mcap', '{}'::jsonb, '{}'::jsonb, 'task-1', 'robot-1',
                           'dataset-1', 'READY', %s, 'canonical-proc')""",
                (rec_dup_uuid,),
            )

        repository = PostgresQualityRepository(connect)
        profile = QualityProfileV1(profile_id="quality-pk", required_topics=frozenset())
        repository.put_profile("project-a", profile)

        rollout_native = "rollout-native-1"
        rollout_discarded = f"{rec_discarded_uuid}:episode_00"
        rollout_dup = f"{rec_dup_uuid}:episode_00"
        rollout_active = f"{rec_active_uuid}:episode_00"
        for rollout_id in (rollout_native, rollout_discarded, rollout_dup, rollout_active):
            repository.put_report(
                project_id="project-a",
                region_code="cn-test",
                report=QcReportV1.build(
                    rollout_id=rollout_id,
                    source_sha256="c" * 64,
                    profile_id=profile.profile_id,
                    profile_version=profile.profile_version,
                    profile_sha256=profile.content_sha256(),
                    engine_version=profile.engine_version,
                    start_ns=0,
                    end_ns=100,
                    status=QualityStatus.REJECT,
                    topic_metrics=(),
                    findings=(
                        QcFinding(
                            code=QualityCode.CONSECUTIVE_FRAMES_MISSING,
                            severity=FindingSeverity.ERROR,
                            message="Missing frames",
                            topic="camera/front",
                            start_ns=0,
                            end_ns=100,
                            observed=12,
                            threshold=2,
                        ),
                    ),
                ),
            )

        items = repository.list_problem_reports(project_id="project-a", region_code="cn-test")
        assert {item.rollout_id for item in items} == {rollout_native, rollout_active}
        assert len(items) == 2
    finally:
        reset_request_context(token)



def test_list_problem_reports_deferred_hydration_handles_states_and_covered_dedup(
    isolated_dsn: str,
) -> None:
    import json
    from dataclasses import replace
    from datetime import datetime, timezone

    from hc_data_platform.collection_tasks.captures import read_captures
    from hc_data_platform.continuous_recordings.asset_models import RetryEpisodeCommand
    from hc_data_platform.continuous_recordings.models import RecordingScope
    from hc_data_platform.continuous_recordings.repository import (
        PostgresContinuousRecordingRepository,
    )
    from tests.continuous_recordings.test_continuous_recordings import (
        _auth,
        _committed_services,
        _register,
    )
    from tests.continuous_recordings.test_problem_actions import finalized
    from tests.dashboard.test_dashboard_postgres import seed_rollout

    now = datetime(2026, 8, 26, tzinfo=timezone.utc)
    with psycopg.connect(isolated_dsn) as connection:
        connection.execute(
            """INSERT INTO registry.organization_projects
               (organization_id, project_id, display_name)
               VALUES ('org-a', 'project-a', 'Deferred Hydration Test')"""
        )

    token = bind_request_context(
        RequestContext(
            organization_id="org-a",
            project_id="project-a",
            region_code="cn-test",
            subject_id="quality-test",
            request_id="quality-deferred-hydration",
        )
    )
    try:
        connect = psycopg_connection_factory(isolated_dsn)
        scope = RecordingScope(
            organization_id="org-a",
            project_id="project-a",
            region_code="cn-test",
        )
        rec_repo = PostgresContinuousRecordingRepository(connect)
        service, _, _, session_id = _committed_services()
        template = _register(service, session_id).data
        service._repository = rec_repo
        actor = replace(
            _auth(),
            organization_ids=frozenset({"org-a"}),
            region_codes=frozenset({"cn-test"}),
            scope_pairs=frozenset({("project-a", "cn-test")}),
            organization_scope_triples=frozenset({("org-a", "project-a", "cn-test")}),
        )

        # Seed two raw sources so read_captures(..., raw_source_ids=[...]) can filter cleanly.
        raw_sources = PostgresRawSourceRepository(connect)
        for rs_id in ("raw-open", "raw-resolved"):
            raw_sources.register_committed(
                CommittedRawSourceGraph(
                    source=RawSource(
                        organization_id="org-a",
                        project_id="project-a",
                        region_code="cn-test",
                        raw_source_id=rs_id,
                        upload_id=f"upload-{rs_id}",
                        source_format=RawSourceFormat.MCAP,
                        source_format_version="mcap/1",
                        manifest_key=f"raw/{rs_id}/manifest.json",
                        storage_prefix=f"raw/{rs_id}",
                        content_hash="d" * 64,
                        file_count=1,
                        total_bytes=1024,
                        collection_task_id="task-1",
                        dataset_id="dataset-1",
                        robot_id="robot-1",
                    ),
                    episodes=(),
                    job=RawIngestJob(
                        organization_id="org-a",
                        project_id="project-a",
                        region_code="cn-test",
                        raw_source_id=rs_id,
                        job_id=f"job-{rs_id}",
                        job_type=RawIngestJobType.LEROBOT_IMPORT,
                        adapter_name="mcap",
                    ),
                )
            )

        with connect() as connection, connection.cursor() as cur:
            assert read_captures(cur, "org-a", "project-a", "cn-test", raw_source_ids=()) == ()
            only_one = read_captures(
                cur, "org-a", "project-a", "cn-test", raw_source_ids=["raw-open"]
            )
            assert [c.source_import_id for c in only_one] == ["raw-open"]

        # Seed recording with OPEN episode QC report and matching Query 1 generic copy
        rec_open_id = f"rec-open-{uuid4().hex[:8]}"
        with connect() as connection:
            _, upload_id = seed_rollout(
                connection,
                project_id="project-a",
                region_code="cn-test",
                suffix=f"hyd-open-{uuid4().hex[:6]}",
                at=now,
            )
        rec_open = template.model_copy(
            update={
                "scope": scope,
                "upload_session_id": upload_id,
                "recording_id": rec_open_id,
                "rollout_id": f"rollout-{rec_open_id}",
                "data_package_id": f"pkg-{rec_open_id}",
            }
        )
        rec_repo.create(rec_open, actor_id="operator-a", request_id="create-open")
        open_args, failed = finalized(service, actor, rec_open)
        report_id = f"qc-{rec_open_id}"
        rec_repo.save_episode_processing(
            failed.model_copy(update={"qc_report_id": report_id}),
            expected_status=failed.status,
        )

        repository = PostgresQualityRepository(connect)
        profile = QualityProfileV1(profile_id="quality-hyd", required_topics=frozenset())
        repository.put_profile("project-a", profile)
        covered_rollout = f"{rec_open_id}:episode_00"
        qc_report = QcReportV1.build(
            rollout_id=covered_rollout,
            source_sha256="e" * 64,
            profile_id=profile.profile_id,
            profile_version=profile.profile_version,
            profile_sha256=profile.content_sha256(),
            engine_version=profile.engine_version,
            start_ns=0,
            end_ns=100,
            status=QualityStatus.REJECT,
            topic_metrics=(),
            findings=(
                QcFinding(
                    code=QualityCode.CONSECUTIVE_FRAMES_MISSING,
                    severity=FindingSeverity.ERROR,
                    message="Missing frames",
                    topic="camera/front",
                    start_ns=0,
                    end_ns=100,
                    observed=12,
                    threshold=2,
                ),
            ),
        )
        # Put generic Query 1 copy with the same rollout_id -> must be suppressed by `covered`
        repository.put_report(project_id="project-a", region_code="cn-test", report=qc_report)

        with connect() as connection:
            connection.execute(
                """INSERT INTO ingest.recording_episode_qc_reports
                   (organization_id, project_id, region_code, recording_id, episode_id,
                    report_id, report_sha256, status, report_document, created_at)
                   VALUES ('org-a', 'project-a', 'cn-test', %s, 'episode_00',
                           %s, %s, 'REJECT', %s::jsonb, %s)""",
                (
                    rec_open_id,
                    report_id,
                    "f" * 64,
                    json.dumps(
                        {
                            "status": "REJECT",
                            "episode_id": "episode_00",
                            "finding_codes": ["OPENARM_CAPTURE_VECTOR_INVALID"],
                            "quality_report": qc_report.model_dump(mode="json"),
                        }
                    ),
                    now,
                ),
            )

        # Hydrated standalone OPEN episode report appears once; Query 1 generic duplicate suppressed
        open_items = repository.list_problem_reports(project_id="project-a", region_code="cn-test")
        assert len(open_items) == 1
        assert open_items[0].recording_id == rec_open_id
        assert open_items[0].rollout_id == covered_rollout
        assert open_items[0].progress == "OPEN"
        assert open_items[0].discarded is False

        # Discard episode -> DISCARDED: omitted by default, returned with include_discarded
        service.retry_episode(
            **open_args,
            episode_id="episode_00",
            command=RetryEpisodeCommand(
                request_id=uuid4(),
                expected_workflow_id=failed.workflow_id,
            ),
            discard=True,
        )

        assert repository.list_problem_reports(project_id="project-a", region_code="cn-test") == ()
        with_disc = repository.list_problem_reports(
            project_id="project-a", region_code="cn-test", include_discarded=True
        )
        assert len(with_disc) == 1
        assert with_disc[0].recording_id == rec_open_id
        assert with_disc[0].progress == "DISCARDED"
        assert with_disc[0].discarded is True
    finally:
        reset_request_context(token)
