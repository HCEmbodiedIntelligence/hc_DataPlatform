"""PostgreSQL quality profile, immutable report, and latest-summary adapter."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from hc_data_platform.collection_tasks.captures import read_captures
from hc_data_platform.continuous_recordings.current_qc import CURRENT_EPISODE_QC
from hc_data_platform.continuous_recordings.presentation import decoded_source_name
from hc_data_platform.core.context import current_request_context
from hc_data_platform.core.errors import problem

from .models import AutoQualityProblemV1, QcReportV1, QualityProfileV1, QualitySummaryV1


class PostgresQualityRepository:
    def __init__(self, connection_factory: Callable[[], Any]) -> None:
        self._connection_factory = connection_factory

    def put_profile(self, project_id: str, profile: QualityProfileV1) -> None:
        connection = self._connection_factory()
        digest = profile.content_sha256()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO quality_profiles (
                        project_id, profile_id, profile_version, schema_version,
                        profile_sha256, profile_json
                    ) VALUES (%s, %s, %s, %s, %s, %s::jsonb)
                    ON CONFLICT (project_id, profile_id, profile_version) DO NOTHING
                    """,
                    (
                        project_id,
                        profile.profile_id,
                        profile.profile_version,
                        profile.schema_version,
                        digest,
                        profile.model_dump_json(),
                    ),
                )
                cursor.execute(
                    """
                    SELECT profile_sha256 FROM quality_profiles
                    WHERE project_id = %s AND profile_id = %s AND profile_version = %s
                    """,
                    (project_id, profile.profile_id, profile.profile_version),
                )
                row = cursor.fetchone()
                if row is None or str(row[0]) != digest:
                    raise problem(
                        status=409,
                        code="QUALITY_PROFILE_IMMUTABLE",
                        title="Quality profile is immutable",
                        detail="The profile version already exists with different content.",
                    )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def get_profile(
        self, project_id: str, profile_id: str, profile_version: int
    ) -> QualityProfileV1 | None:
        row = self._fetchone(
            """
            SELECT profile_json FROM quality_profiles
            WHERE project_id = %s AND profile_id = %s AND profile_version = %s
            """,
            (project_id, profile_id, profile_version),
        )
        return None if row is None else QualityProfileV1.model_validate(row[0])

    def put_report(
        self,
        *,
        project_id: str,
        region_code: str,
        report: QcReportV1,
        expected_previous_report_sha256: str | None = None,
    ) -> None:
        summary = QualitySummaryV1.from_report(report)
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO qc_reports (
                        report_sha256, project_id, region_code, rollout_id,
                        source_sha256, profile_id, profile_version, profile_sha256,
                        engine_version, schema_version, status, report_json
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb
                    ) ON CONFLICT (
                        project_id, region_code, rollout_id, source_sha256,
                        profile_id, profile_version, engine_version
                    ) DO NOTHING
                    """,
                    (
                        report.content_sha256,
                        project_id,
                        region_code,
                        report.rollout_id,
                        report.source_sha256,
                        report.profile_id,
                        report.profile_version,
                        report.profile_sha256,
                        report.engine_version,
                        report.schema_version,
                        report.status.value,
                        report.model_dump_json(),
                    ),
                )
                cursor.execute(
                    """
                    SELECT report_json FROM qc_reports
                    WHERE project_id = %s AND region_code = %s AND rollout_id = %s
                      AND source_sha256 = %s AND profile_id = %s
                      AND profile_version = %s AND engine_version = %s
                    """,
                    (
                        project_id,
                        region_code,
                        report.rollout_id,
                        report.source_sha256,
                        report.profile_id,
                        report.profile_version,
                        report.engine_version,
                    ),
                )
                row = cursor.fetchone()
                if row is None or self._report(row[0]) != report:
                    raise problem(
                        status=409,
                        code="QUALITY_REPORT_IMMUTABLE",
                        title="Quality report is immutable",
                        detail="This evaluation identity already has different report content.",
                    )
                summary_guard = (
                    " WHERE quality_rollout_summaries.report_sha256 IN (%s, %s)"
                    if expected_previous_report_sha256 is not None
                    else ""
                )
                cursor.execute(
                    """
                    INSERT INTO quality_rollout_summaries (
                        project_id, region_code, rollout_id, source_sha256,
                        profile_id, profile_version, engine_version, status, report_sha256
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (project_id, region_code, rollout_id) DO UPDATE SET
                        source_sha256 = EXCLUDED.source_sha256,
                        profile_id = EXCLUDED.profile_id,
                        profile_version = EXCLUDED.profile_version,
                        engine_version = EXCLUDED.engine_version,
                        status = EXCLUDED.status,
                        report_sha256 = EXCLUDED.report_sha256,
                        updated_at = now()
                    """
                    + summary_guard,
                    (
                        project_id,
                        region_code,
                        summary.rollout_id,
                        summary.source_sha256,
                        summary.profile_id,
                        summary.profile_version,
                        summary.engine_version,
                        summary.status.value,
                        summary.report_sha256,
                    )
                    + (
                        (expected_previous_report_sha256, report.content_sha256)
                        if expected_previous_report_sha256 is not None
                        else ()
                    ),
                )
                if expected_previous_report_sha256 is not None and cursor.rowcount != 1:
                    raise problem(
                        status=409,
                        code="QUALITY_SUMMARY_CHANGED",
                        title="Quality summary changed",
                        detail="A newer evaluation replaced the selected report.",
                    )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def get_report(
        self, *, project_id: str, region_code: str, rollout_id: str
    ) -> QcReportV1 | None:
        row = self._fetchone(
            """
            SELECT report.report_json
            FROM quality_rollout_summaries summary
            JOIN qc_reports report
              ON report.project_id = summary.project_id
             AND report.region_code = summary.region_code
             AND report.report_sha256 = summary.report_sha256
            WHERE summary.project_id = %s AND summary.region_code = %s
              AND summary.rollout_id = %s
            """,
            (project_id, region_code, rollout_id),
        )
        return None if row is None else self._report(row[0])

    def problem_locations(self, project_id, region_code, digest, code, recording_id, rollout_id):
        from .models import ProblemLocation, action_gap_segments

        scope = (current_request_context().organization_id, project_id, region_code)
        if recording_id:
            key = (*scope, recording_id)
            row = self._fetchone(
                """WITH reports AS (
                     SELECT report_document FROM ingest.recording_episode_qc_reports
                     WHERE (organization_id, project_id, region_code, recording_id, report_sha256)
                         = (%s, %s, %s, %s, %s)
                     UNION ALL
                     SELECT report_document FROM ingest.recording_quality_reports
                     WHERE (organization_id, project_id, region_code, recording_id, report_id)
                         = (%s, %s, %s, %s, %s)
                   )
                   SELECT report_document,
                          (extract(epoch from capture_started_at)*1000000000)::bigint
                   FROM reports, ingest.continuous_recordings
                   WHERE (organization_id,project_id,region_code,recording_id)=(%s,%s,%s,%s)""",
                (*key, digest, *key, "recording_qc_" + digest, *key),
            )
            if not row:
                return None
            document, origin = row
            report = document["quality_report"]
            if code == "MCAP_INTERIOR_ACTION_MISSING":
                return [ProblemLocation(topic="/action", start_ns=str(g.first_offset_ns),
                                        end_ns=str(g.last_offset_ns), first_frame=g.first_frame,
                                        last_frame=g.last_frame) for g in action_gap_segments(
                    document.get("capture_quality", {}).get("interior_action_gaps", []))]
        else:
            row = self._fetchone(
                """SELECT report_json FROM qc_reports WHERE
                (organization_id,project_id,region_code,rollout_id,report_sha256)=(%s,%s,%s,%s,%s)""",
                (*scope, rollout_id, digest),
            )
            if not row:
                return None
            report = row[0]
            origin = int(report["start_ns"])
        return [ProblemLocation(topic=f["topic"], start_ns=str(int(f["start_ns"])-origin),
                                end_ns=str(int(f["end_ns"])-origin))
                for f in report["findings"] if f["code"] == code and f["severity"] != "info"
                and int(f["start_ns"]) >= origin]

    def action_gaps(self, project_id, region_code, recording_id, report_sha256):
        from .models import action_gap_segments

        scope = (current_request_context().organization_id, project_id, region_code, recording_id)
        row = self._fetchone(
            """SELECT report_document #> '{capture_quality,interior_action_gaps}'
            FROM ingest.recording_episode_qc_reports
            WHERE (organization_id, project_id, region_code, recording_id, report_sha256)
                = (%s, %s, %s, %s, %s)
            UNION ALL
            SELECT report_document #> '{capture_quality,interior_action_gaps}'
            FROM ingest.recording_quality_reports
            WHERE (organization_id, project_id, region_code, recording_id, report_id)
                = (%s, %s, %s, %s, %s)""",
            (*scope, report_sha256, *scope, "recording_qc_" + report_sha256),
        )
        return action_gap_segments(row[0]) if row and row[0] else None

    def list_problem_reports(
        self,
        *,
        project_id: str,
        region_code: str,
        include_discarded: bool = False,
        include_progress: bool = False,
        collection_task_id: str | None = None,
    ) -> tuple[AutoQualityProblemV1, ...]:
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT report.report_json,
                           session.session_id,
                           COALESCE(session.data_package_id, native.episode_id),
                           summary.updated_at,
                           native.source_import_id,
                           native.source_episode_index,
                           COALESCE(native.collection_task_id, job.task_id),
                           CASE WHEN native.status='DISCARDED' OR resolution.status='DISCARDED'
                                     THEN 'DISCARDED'
                                WHEN resolution.status IN ('PENDING','RUNNING') THEN 'IN_PROGRESS'
                                WHEN resolution.status='SUCCEEDED'
                                 AND resolution.updated_at >= summary.updated_at THEN 'RESOLVED'
                                ELSE 'OPEN' END
                      FROM quality_rollout_summaries AS summary
                      JOIN qc_reports AS report
                        ON report.organization_id = summary.organization_id
                       AND report.project_id = summary.project_id
                       AND report.region_code = summary.region_code
                       AND report.report_sha256 = summary.report_sha256
                      LEFT JOIN ingest.rollouts AS rollout
                        ON (rollout.organization_id, rollout.project_id,
                            rollout.region_code, rollout.rollout_id)
                         = (summary.organization_id, summary.project_id,
                            summary.region_code, summary.rollout_id)
                      LEFT JOIN ingest.collection_jobs AS job
                        ON (job.organization_id, job.project_id,
                            job.region_code, job.collection_job_id)
                         = (rollout.organization_id, rollout.project_id,
                            rollout.region_code, rollout.collection_job_id)
                      LEFT JOIN LATERAL (
                           SELECT upload.session_id, upload.data_package_id
                             FROM ingest.upload_sessions AS upload
                            WHERE upload.organization_id = summary.organization_id
                              AND upload.project_id = summary.project_id
                              AND upload.region_code = summary.region_code
                              AND upload.rollout_id = summary.rollout_id
                            ORDER BY upload.created_at DESC, upload.session_id DESC
                            LIMIT 1
                      ) AS session ON TRUE
                      LEFT JOIN LATERAL (
                           SELECT source.raw_source_id AS source_import_id,
                                  episode.source_episode_index, episode.episode_id,
                                  source.collection_task_id, episode.status
                             FROM ingest.raw_source_episodes AS episode
                             JOIN ingest.raw_sources AS source
                               ON source.organization_id = episode.organization_id
                              AND source.project_id = episode.project_id
                              AND source.region_code = episode.region_code
                              AND source.raw_source_id = episode.raw_source_id
                            WHERE episode.organization_id = summary.organization_id
                              AND episode.project_id = summary.project_id
                              AND episode.region_code = summary.region_code
                              AND episode.episode_id = summary.rollout_id
                              AND source.raw_status = 'COMMITTED'
                              AND source.source_format = 'LEROBOT_V3'
                            ORDER BY source.committed_at DESC, source.raw_source_id
                            LIMIT 1
                      ) AS native ON TRUE
                      LEFT JOIN LATERAL (
                           SELECT status, updated_at FROM ingest.episode_resolutions d
                           WHERE (d.organization_id,d.project_id,d.region_code,d.episode_id) =
                                 (summary.organization_id,summary.project_id,summary.region_code,summary.rollout_id)
                           ORDER BY created_at DESC,resolution_id DESC LIMIT 1
                      ) resolution ON TRUE
                     WHERE summary.project_id = %s
                       AND summary.region_code = %s
                       AND summary.status IN ('RISK', 'REJECT')
                       AND report.has_findings IS TRUE
                       AND NOT (
                           COALESCE(native.status, '') <> 'DISCARDED'
                           AND COALESCE(resolution.status, '') = 'SUCCEEDED'
                           AND COALESCE(resolution.updated_at >= summary.updated_at, FALSE)
                       )
                       AND (
                           %s::boolean
                           OR (
                               COALESCE(native.status, '') <> 'DISCARDED'
                               AND COALESCE(resolution.status, '') <> 'DISCARDED'
                           )
                       )
                       AND (
                           %s::boolean
                           OR native.status = 'DISCARDED'
                           OR resolution.status = 'DISCARDED'
                           OR COALESCE(resolution.status, '') NOT IN ('PENDING', 'RUNNING')
                       )
                       AND (
                           %s::text IS NULL
                           OR COALESCE(native.collection_task_id, job.task_id) = %s
                       )
                       AND rollout.duplicate_of_rollout_id IS NULL
                       AND NOT EXISTS (
                           SELECT 1 FROM ingest.recording_episode_processing p
                           WHERE (p.organization_id,p.project_id,p.region_code)
                             = (summary.organization_id,summary.project_id,summary.region_code)
                             AND strpos(summary.rollout_id, ':') > 0
                             AND p.recording_id = split_part(summary.rollout_id, ':', 1)
                             AND p.episode_id = substr(
                                 summary.rollout_id, strpos(summary.rollout_id, ':') + 1
                             )
                             AND (p.status='DISCARDED' OR EXISTS (
                                 SELECT 1 FROM ingest.mcap_processing_files d
                                 WHERE (d.organization_id,d.project_id,d.region_code,d.recording_id)
                                     = (p.organization_id,p.project_id,p.region_code,p.recording_id)
                                   AND d.duplicate_of IS NOT NULL))
                       )
                     ORDER BY summary.updated_at DESC, summary.rollout_id DESC
                    """,
                    (
                        project_id,
                        region_code,
                        include_discarded,
                        include_progress,
                        collection_task_id,
                        collection_task_id,
                    ),
                )
                result: list[AutoQualityProblemV1] = []
                for (
                    report_json,
                    session_id,
                    data_package_id,
                    updated_at,
                    source_import_id,
                    source_episode_index,
                    task_id, progress,
                ) in cursor.fetchall():
                    if progress == "RESOLVED":
                        continue
                    if isinstance(report_json, dict) and not report_json.get("findings"):
                        continue
                    report = self._report(report_json)
                    if not report.findings:
                        continue
                    result.append(
                        AutoQualityProblemV1.from_report(
                            report,
                            session_id=None if session_id is None else str(session_id),
                            data_package_id=(
                                None if data_package_id is None else str(data_package_id)
                            ),
                            updated_at=updated_at,
                            source_import_id=source_import_id,
                            source_episode_index=source_episode_index,
                            collection_task_id=task_id,
                        ).model_copy(
                            update={"progress": progress, "discarded": progress == "DISCARDED"}
                        )
                    )
                org_id = current_request_context().organization_id
                discarded_ep_filter = (
                    ""
                    if include_discarded
                    else """
                      AND p.status <> 'DISCARDED'
                      AND NOT EXISTS (
                          SELECT 1 FROM episode_store.qc_retired_versions v
                          WHERE (v.organization_id, v.project_id, v.region_code,
                                 v.recording_id, v.report_id)
                              =(p.organization_id,p.project_id,p.region_code,p.recording_id,q.report_id)
                      )"""
                )
                discarded_rec_filter = (
                    ""
                    if include_discarded
                    else (
                        "\n                      AND "
                        "r.quality_discarded_at IS NULL"
                    )
                )
                cursor.execute(
                    f"""
                    WITH problems AS (
                    SELECT 'ep'::text AS source_kind, q.report_id, q.report_sha256 AS digest,
                           r.recording_id, p.episode_id, r.rollout_id,
                           r.data_package_id, q.created_at AS checked_at, r.collection_task_id,
                           (p.status='DISCARDED' OR EXISTS (
                               SELECT 1 FROM episode_store.qc_retired_versions v
                               WHERE (v.organization_id, v.project_id, v.region_code,
                                      v.recording_id, v.report_id)
                                   =(p.organization_id,p.project_id,p.region_code,p.recording_id,q.report_id)
                           )) AS discarded, r.recording_upload_id, r.superseded_by_processing_id
                    FROM ingest.recording_episode_processing p
                    JOIN {CURRENT_EPISODE_QC} q ON TRUE
                    JOIN ingest.continuous_recordings r
                      ON (r.organization_id,r.project_id,r.region_code,r.recording_id)
                       = (p.organization_id,p.project_id,p.region_code,p.recording_id)
                    WHERE p.organization_id=%s AND p.project_id=%s AND p.region_code=%s
                      AND q.status='REJECT'
                      AND (
                          p.status <> 'READY'
                          OR q.finding_codes ? 'MCAP_INTERIOR_ACTION_MISSING'
                      )
                      AND p.finalized_revision=r.finalized_revision
                      AND (%s::text IS NULL OR r.collection_task_id=%s){discarded_ep_filter}
                    UNION ALL
                    SELECT 'rec'::text AS source_kind, q.report_id, substr(q.report_id, 14),
                           r.recording_id, NULL::text AS episode_id, r.rollout_id,
                           r.data_package_id, r.updated_at, r.collection_task_id,
                           r.quality_discarded_at IS NOT NULL,
                           r.recording_upload_id, r.superseded_by_processing_id
                    FROM ingest.continuous_recordings r
                    JOIN ingest.recording_quality_reports q USING
                        (organization_id,project_id,region_code,recording_id)
                    WHERE r.organization_id=%s AND r.project_id=%s AND r.region_code=%s
                      AND r.status='QC_FAILED'
                      AND q.report_id=r.quality_report_id
                      AND (%s::text IS NULL OR r.collection_task_id=%s){discarded_rec_filter}
                    )
                    SELECT p.source_kind, p.report_id, p.digest, p.recording_id,
                           p.episode_id, p.rollout_id, p.data_package_id, p.checked_at,
                           p.collection_task_id, p.discarded,
                           COALESCE(m.source_path, source.asset_path), m.raw_source_id
                    FROM problems p
                    LEFT JOIN LATERAL (
                        SELECT raw_source_id, source_path, duplicate_of
                        FROM ingest.mcap_processing_files
                        WHERE organization_id=%s AND project_id=%s AND region_code=%s
                          AND recording_id=p.recording_id
                        ORDER BY created_at DESC, processing_id DESC LIMIT 1
                    ) m ON TRUE
                    LEFT JOIN LATERAL (
                        SELECT asset_path FROM ingest.recording_upload_assets
                        WHERE organization_id=%s AND project_id=%s AND region_code=%s
                          AND upload_id=p.recording_upload_id
                          AND right(lower(asset_path), 5) = '.mcap'
                        ORDER BY (left(asset_path, 16) = 'source/original/') DESC, asset_path
                        LIMIT 1
                    ) source ON TRUE
                    WHERE m.duplicate_of IS NULL
                      AND (p.superseded_by_processing_id IS NULL OR m.raw_source_id IS NOT NULL)
                    ORDER BY p.checked_at DESC, p.recording_id, p.digest
                    """,
                    (
                        org_id,
                        project_id,
                        region_code,
                        collection_task_id,
                        collection_task_id,
                        org_id,
                        project_id,
                        region_code,
                        collection_task_id,
                        collection_task_id,
                        org_id,
                        project_id,
                        region_code,
                        org_id,
                        project_id,
                        region_code,
                    ),
                )
                reports = cursor.fetchall()
                raw_source_ids = sorted({str(row[-1]) for row in reports if row[-1]})
                capture_scope_kwargs: dict[str, Any]
                if (
                    collection_task_id is None
                    and reports
                    and all(row[8] for row in reports)
                ):
                    capture_scope_kwargs = {
                        "task_ids": sorted({str(row[8]) for row in reports if row[8]}),
                        "raw_source_ids": raw_source_ids,
                    }
                else:
                    capture_scope_kwargs = {
                        "task_id": collection_task_id,
                        "raw_source_ids": raw_source_ids,
                    }
                captures = (
                    read_captures(
                        cursor,
                        org_id,
                        project_id,
                        region_code,
                        **capture_scope_kwargs,
                    )
                    if reports and raw_source_ids
                    else ()
                )
                if any(capture.stage == "DISCARDED" for capture in captures):
                    cursor.execute("""
                        SELECT recording_id FROM episode_store.qc_retired_versions
                        WHERE organization_id=%s AND project_id=%s AND region_code=%s
                          AND starts_with(report_id, 'issue_')
                    """, (current_request_context().organization_id, project_id, region_code))
                    manual_retirements = {row[0] for row in cursor.fetchall()}
                    captures = [capture for capture in captures if not (
                        capture.stage == "DISCARDED" and capture.recording_id in manual_retirements
                    )]
                allowed_progress = {"OPEN"}
                if include_discarded:
                    allowed_progress.add("DISCARDED")
                if include_progress:
                    allowed_progress.add("IN_PROGRESS")
                selected = _select_recording_problems(reports, captures)
                surviving = [
                    (row, progress)
                    for row, progress in selected
                    if progress in allowed_progress
                ]
                hydrated_docs = _hydrate_recording_report_documents(
                    cursor,
                    org_id,
                    project_id,
                    region_code,
                    [row for row, _ in surviving],
                )
                continuous = _build_recording_problems(surviving, hydrated_docs)
                # Suppress the generic copy even when the recording report was folded into a retry.
                if result and reports:
                    covered = {
                        doc["quality_report"]["rollout_id"]
                        for doc in hydrated_docs.values()
                    }
                    remaining_rollouts = [
                        item.rollout_id
                        for item in result
                        if item.rollout_id not in covered
                    ]
                    if remaining_rollouts:
                        unhydrated = [
                            row
                            for row in reports
                            if (row[0], row[3], row[1]) not in hydrated_docs
                        ]
                        covered |= _fetch_covered_rollout_ids(
                            cursor,
                            org_id,
                            project_id,
                            region_code,
                            unhydrated,
                            remaining_rollouts,
                        )
                    result = [
                        item for item in result if item.rollout_id not in covered
                    ] + continuous
                else:
                    result = result + continuous
                return tuple(
                    sorted(
                        (item for item in result if item.progress in allowed_progress),
                        key=lambda item: (item.updated_at, item.id),
                        reverse=True,
                    )
                )
        finally:
            connection.close()

    def _fetchone(self, query: str, params: tuple[object, ...]) -> Any | None:
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                cursor.execute(query, params)
                return cursor.fetchone()
        finally:
            connection.close()

    @staticmethod
    def _report(value: object) -> QcReportV1:
        if isinstance(value, str):
            return QcReportV1.model_validate_json(value)
        return QcReportV1.model_validate(value)


def _reconcile_recording_rows(
    reports,
    captures,
    *,
    recording_index: int,
    discarded_index: int,
):
    """Reconcile failed report rows with the same current MCAP member used by the dashboard."""
    current = {(c.source_import_id, c.source_path): c for c in captures if c.source_path}
    by_member = {}
    standalone = []
    for row in reports:
        source_path, raw_source_id = row[-2:]
        if raw_source_id is None:
            standalone.append((row, "DISCARDED" if row[discarded_index] else "OPEN"))
        else:
            by_member.setdefault((raw_source_id, source_path), []).append(row)

    selected = list(standalone)
    for key, history in by_member.items():
        capture = current.get(key)
        if capture is None or capture.canonical_episode_id or capture.stage == "CANCELLED":
            continue
        # Rows are newest first. Prefer evidence for the active recording. Keep
        # separate current Episode reports so their diagnostic actions stay scoped.
        active = [row for row in history if row[recording_index] == capture.recording_id]
        if capture.stage == "DISCARDED":
            selected.append(((active or history)[0], "DISCARDED"))
        elif capture.stage == "READY" or capture.qc_outcome == "PASS":
            continue
        elif (
            capture.stage in {"PENDING_QC", "QC_RUNNING", "PREPARING", "PROCESSING"}
            and capture.qc_outcome not in {"REJECT", "RISK"}
        ):
            selected.append(((active or history)[0], "IN_PROGRESS"))
        elif active and (capture.stage == "QC_FAILED" or capture.qc_outcome in {"REJECT", "RISK"}):
            selected.extend((row, "OPEN") for row in active if not row[discarded_index])
    return selected


def _select_recording_problems(reports, captures):
    """Reconcile lightweight recording problem metadata rows before TOAST hydration."""
    return _reconcile_recording_rows(reports, captures, recording_index=3, discarded_index=9)


def _hydrate_recording_report_documents(
    cursor,
    org_id: str | None,
    project_id: str,
    region_code: str,
    rows,
) -> dict[tuple[str, str, str], dict[str, Any]]:
    """Fetch TOAST report_document blobs only for surviving problem rows."""
    if not rows:
        return {}
    docs: dict[tuple[str, str, str], dict[str, Any]] = {}
    for source_kind, table in (
        ("ep", "ingest.recording_episode_qc_reports"),
        ("rec", "ingest.recording_quality_reports"),
    ):
        keys = list(dict.fromkeys((row[3], row[1]) for row in rows if row[0] == source_kind))
        if not keys:
            continue
        cursor.execute(
            f"""
            SELECT q.recording_id, q.report_id, q.report_document
            FROM {table} q
            JOIN unnest(%s::text[], %s::text[]) AS k(recording_id, report_id)
              ON q.recording_id = k.recording_id AND q.report_id = k.report_id
            WHERE q.organization_id = %s AND q.project_id = %s AND q.region_code = %s
            """,
            (
                [k[0] for k in keys],
                [k[1] for k in keys],
                org_id,
                project_id,
                region_code,
            ),
        )
        for recording_id, report_id, doc in cursor.fetchall():
            docs[(source_kind, recording_id, report_id)] = doc
    return docs


def _fetch_covered_rollout_ids(
    cursor,
    org_id: str | None,
    project_id: str,
    region_code: str,
    rows,
    candidate_rollout_ids: list[str],
) -> set[str]:
    """Fetch only matching quality_report rollout_ids when Query 1 has items to deduplicate."""
    if not rows or not candidate_rollout_ids:
        return set()
    covered: set[str] = set()
    for source_kind, table in (
        ("ep", "ingest.recording_episode_qc_reports"),
        ("rec", "ingest.recording_quality_reports"),
    ):
        keys = list(dict.fromkeys((row[3], row[1]) for row in rows if row[0] == source_kind))
        if not keys:
            continue
        cursor.execute(
            f"""
            SELECT q.report_document -> 'quality_report' ->> 'rollout_id'
            FROM {table} q
            JOIN unnest(%s::text[], %s::text[]) AS k(recording_id, report_id)
              ON q.recording_id = k.recording_id AND q.report_id = k.report_id
            WHERE q.organization_id = %s AND q.project_id = %s AND q.region_code = %s
              AND (q.report_document -> 'quality_report' ->> 'rollout_id') = ANY(%s)
            """,
            (
                [k[0] for k in keys],
                [k[1] for k in keys],
                org_id,
                project_id,
                region_code,
                candidate_rollout_ids,
            ),
        )
        covered.update(row[0] for row in cursor.fetchall() if row[0])
    return covered


def _to_auto_quality_problem(
    document: Any,
    digest: object,
    recording_id: str,
    package: str,
    created: Any,
    task_id: str | None,
    source_path: str | None,
    progress: str,
) -> AutoQualityProblemV1:
    return AutoQualityProblemV1.from_recording_report(
        document,
        report_sha256=str(digest),
        recording_id=recording_id,
        data_package_id=package,
        updated_at=created,
        collection_task_id=task_id,
    ).model_copy(
        update={
            "progress": progress,
            "discarded": progress == "DISCARDED",
            "source_file_name": decoded_source_name(source_path),
        }
    )


def _build_recording_problems(surviving, hydrated_docs):
    return [
        _to_auto_quality_problem(
            hydrated_docs[(source_kind, recording_id, report_id)],
            digest,
            recording_id,
            package,
            created,
            task_id,
            source_path,
            progress,
        )
        for (
            source_kind,
            report_id,
            digest,
            recording_id,
            _episode_id,
            _rollout_id,
            package,
            created,
            task_id,
            _discarded,
            source_path,
            _raw_source_id,
        ), progress in surviving
        if (source_kind, recording_id, report_id) in hydrated_docs
    ]


def _recording_problems(reports, captures):
    """Reconcile failed reports with the same current MCAP member used by the dashboard."""
    selected = _reconcile_recording_rows(reports, captures, recording_index=2, discarded_index=6)
    return [
        _to_auto_quality_problem(
            document, digest, recording_id, package, created, task_id, source_path, progress
        )
        for (
            document, digest, recording_id, package, created, task_id, _, source_path, _
        ), progress in selected
    ]
