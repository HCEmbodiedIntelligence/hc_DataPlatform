"""Centralized SQL definitions for current QC across rollout, episode, and recording stages.

Invariants:
- Rollout stage: selects current rollout QC from ``quality_rollout_summaries`` joined with
  ``qc_reports`` and excludes rollouts belonging to superseded ``continuous_recordings``.
- Episode stage: selects current episode QC via ``CURRENT_EPISODE_QC`` at each active
  recording's ``finalized_revision`` (including ``rechecked_report_id = p.qc_report_id``
  and keeping ``report_document`` out of ``CURRENT_EPISODE_QC`` so original package rows stay
  pinned to their admission report).
- Recording stage: selects whole-recording QC from ``ingest.recording_quality_reports`` pinned
  by ``recording_document #>> '{quality_summary,report_id}'`` on active recordings.
"""

CURRENT_EPISODE_QC = """
LATERAL (
    SELECT report.*
    FROM ingest.recording_episode_qc_reports report
    WHERE (report.organization_id, report.project_id, report.region_code,
           report.recording_id, report.episode_id)
        = (p.organization_id,p.project_id,p.region_code,p.recording_id,p.episode_id)
      AND (report.report_id=p.qc_report_id OR report.rechecked_report_id=p.qc_report_id)
    ORDER BY (report.report_id=p.qc_report_id), report.created_at DESC, report.report_id DESC
    LIMIT 1
)
"""

# Requires a `bounds` CTE with columns:
#   (organization_id, project_id, region_code, lo, hi, task_id).
ACTIVE_RECORDINGS_CTE = """
    SELECT r.*
    FROM ingest.continuous_recordings r
    JOIN bounds b USING (organization_id,project_id,region_code)
    WHERE r.superseded_by_processing_id IS NULL
      AND (b.task_id IS NULL OR r.collection_task_id=b.task_id)
"""

CURRENT_ROLLOUT_QC_STAGE_SQL = """
    SELECT 'rollout' AS stage, j.task_id, rr.data_package_id AS package_id,
           q.status, q.report_json->'findings' AS findings, '[]'::jsonb AS codes
    FROM bounds b
    JOIN quality_rollout_summaries s USING (organization_id,project_id,region_code)
    JOIN qc_reports q USING (organization_id,project_id,region_code,rollout_id,report_sha256)
    JOIN ingest.rollouts rr USING (organization_id,project_id,region_code,rollout_id)
    JOIN ingest.collection_jobs j
      ON (j.organization_id,j.project_id,j.region_code,j.collection_job_id)
       = (rr.organization_id,rr.project_id,rr.region_code,rr.collection_job_id)
    WHERE q.created_at >= lo AND q.created_at < hi
      AND (b.task_id IS NULL OR j.task_id=b.task_id)
      AND NOT EXISTS (
          SELECT 1 FROM ingest.continuous_recordings old
          WHERE (old.organization_id,old.project_id,old.region_code,old.rollout_id) =
                (rr.organization_id,rr.project_id,rr.region_code,rr.rollout_id)
            AND old.superseded_by_processing_id IS NOT NULL
      )
"""

CURRENT_EPISODE_QC_STAGE_SQL = (
    """
    SELECT 'episode' AS stage, r.collection_task_id AS task_id, r.data_package_id AS package_id,
           q.status, q.report_document#>'{quality_report,findings}' AS findings,
           q.report_document->'finding_codes' AS codes
    FROM recordings r
    JOIN ingest.recording_episode_processing p
      USING (organization_id,project_id,region_code,recording_id,finalized_revision)
    JOIN """
    + CURRENT_EPISODE_QC
    + """ q ON true
    CROSS JOIN bounds b
    WHERE q.created_at >= b.lo AND q.created_at < b.hi
"""
)

CURRENT_RECORDING_QC_STAGE_SQL = """
    SELECT 'recording' AS stage, r.collection_task_id AS task_id, r.data_package_id AS package_id,
           q.report_document->>'status' AS status,
           q.report_document#>'{quality_report,findings}' AS findings,
           q.report_document->'finding_codes' AS codes
    FROM recordings r
    JOIN ingest.recording_quality_reports q
      USING (organization_id,project_id,region_code,recording_id)
    CROSS JOIN bounds b
    WHERE q.report_id=r.recording_document#>>'{quality_summary,report_id}'
      AND (r.recording_document#>>'{quality_summary,checked_at}')::timestamptz >= b.lo
      AND (r.recording_document#>>'{quality_summary,checked_at}')::timestamptz < b.hi
"""

CURRENT_THREE_STAGE_QC_REPORTS_SQL = (
    CURRENT_ROLLOUT_QC_STAGE_SQL
    + "\n    UNION ALL\n"
    + CURRENT_EPISODE_QC_STAGE_SQL
    + "\n    UNION ALL\n"
    + CURRENT_RECORDING_QC_STAGE_SQL
)
