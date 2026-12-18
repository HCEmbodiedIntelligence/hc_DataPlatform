"""SQL query templates and raw verification problem formatter for dashboard."""

from __future__ import annotations

from hc_data_platform.ingest.problem_lifecycle import active_problem_sql
from hc_data_platform.quality.recording_diagnostics import LABELS, RawProblem

_SCOPE_CTE = """
requested_scope AS (
    SELECT %s::text AS principal_id,
           %s::text AS project_id,
           %s::text AS region_code,
           %s::timestamptz AS range_start,
           %s::timestamptz AS range_end,
           %s::text AS authorized_principal_id
)
""".strip()

COMMITTED_OBJECTS_QUERY = f"""
WITH {_SCOPE_CTE}, committed_facts AS (
    SELECT organization_id,project_id,region_code,rollout_id,data_package_id,file_size,committed_at
    FROM ingest.rollout_objects
    UNION ALL
    SELECT u.organization_id,u.project_id,u.region_code,COALESCE(r.rollout_id,u.upload_id),
           COALESCE(r.data_package_id,u.upload_id),
           COALESCE((u.upload_document ->> 'total_bytes')::bigint, 0),u.committed_at
    FROM ingest.robot_ingest_uploads u
    LEFT JOIN ingest.continuous_recordings r
      ON (r.organization_id,r.project_id,r.region_code,r.recording_id)
       = (u.organization_id,u.project_id,u.region_code,u.upload_document
               #>> '{{manifest,format_metadata,recording_id}}')
    WHERE u.capture_mode='CONTINUOUS' AND u.state='COMMITTED'
      AND NOT EXISTS (SELECT 1 FROM ingest.rollout_objects o WHERE
        (o.organization_id,o.project_id,o.region_code,o.data_package_id)
        = (r.organization_id,r.project_id,r.region_code,r.data_package_id))
)
SELECT fact.project_id, fact.region_code, fact.rollout_id, fact.data_package_id,
       fact.file_size, fact.committed_at
FROM requested_scope scope
JOIN committed_facts fact
  ON fact.project_id = scope.project_id
 AND fact.region_code = scope.region_code
WHERE scope.principal_id = scope.authorized_principal_id
  AND fact.committed_at >= scope.range_start
  AND fact.committed_at < scope.range_end
  AND (%s::timestamptz IS NULL OR (fact.committed_at, fact.rollout_id) < (%s, %s))
ORDER BY fact.committed_at DESC, fact.rollout_id DESC
LIMIT %s
""".strip()

COLLECTION_OBSERVATIONS_QUERY = f"""
WITH {_SCOPE_CTE}, rollout_facts AS (
    SELECT organization_id,project_id,region_code,collection_job_id,rollout_id,robot_id,created_at
    FROM ingest.rollouts
    UNION ALL
    SELECT u.organization_id,u.project_id,u.region_code,u.collection_job_id,
           COALESCE(r.rollout_id,u.upload_id),u.authenticated_robot_id,u.created_at
    FROM ingest.robot_ingest_uploads u
    LEFT JOIN ingest.continuous_recordings r
      ON (r.organization_id,r.project_id,r.region_code,r.recording_id)
       = (u.organization_id,u.project_id,u.region_code,u.upload_document
               #>> '{{manifest,format_metadata,recording_id}}')
    WHERE u.capture_mode='CONTINUOUS' AND NOT EXISTS (
      SELECT 1 FROM ingest.rollouts x
      WHERE (x.organization_id,x.project_id,x.region_code,x.rollout_id)
        = (r.organization_id,r.project_id,r.region_code,r.rollout_id))
), bounded_rollouts AS (
    SELECT rollout.project_id, rollout.region_code, rollout.collection_job_id,
           rollout.rollout_id, rollout.robot_id, rollout.created_at
    FROM requested_scope scope
    JOIN rollout_facts rollout
      ON rollout.project_id = scope.project_id
     AND rollout.region_code = scope.region_code
    WHERE scope.principal_id = scope.authorized_principal_id
      AND rollout.created_at >= scope.range_start
      AND rollout.created_at < scope.range_end
      AND (%s::timestamptz IS NULL OR (rollout.created_at, rollout.rollout_id) < (%s, %s))
    ORDER BY rollout.created_at DESC, rollout.rollout_id DESC
    LIMIT %s
)
SELECT rollout.project_id, rollout.region_code, rollout.rollout_id,
       job.task_id, rollout.robot_id, rollout.created_at AS observed_at
FROM bounded_rollouts rollout
JOIN ingest.collection_jobs job
  ON job.project_id = rollout.project_id
 AND job.region_code = rollout.region_code
 AND job.collection_job_id = rollout.collection_job_id
ORDER BY rollout.created_at DESC, rollout.rollout_id DESC
""".strip()

TASK_STATUS_TASKS_QUERY = """
WITH requested_scope AS (
    SELECT %s::text AS principal_id, %s::text AS project_id,
           %s::text AS region_code, %s::text AS authorized_principal_id
), scoped_tasks AS (
    SELECT task.organization_id, task.project_id,
           task.collection_task_id, task.task_code, task.name,
           task.status, task.target_json, task.created_at
    FROM requested_scope scope
    JOIN collection_tasks.collection_tasks task
      ON task.organization_id = current_setting('app.organization_id', true)
     AND task.project_id = scope.project_id
    WHERE scope.principal_id = scope.authorized_principal_id
      AND (
          task.upload_region_code = scope.region_code
          OR EXISTS (
              SELECT 1 FROM ingest.collection_jobs job
              WHERE job.organization_id = task.organization_id
                AND job.project_id = task.project_id
                AND job.task_id = task.collection_task_id
                AND job.region_code = scope.region_code
          )
      )
)
SELECT task.collection_task_id AS task_id, task.task_code, task.name,
       task.status AS lifecycle,
       NULLIF(task.target_json->>'package_count', '')::integer AS target_package_count,
       NULLIF(task.target_json->>'duration_seconds', '')::double precision
           AS target_duration_seconds,
       count(DISTINCT rollout.data_package_id) AS registered_count,
       count(DISTINCT rollout.data_package_id) FILTER (
           WHERE object.rollout_id IS NOT NULL OR native.source_import_id IS NOT NULL
       ) AS received_count,
       device.captured_count AS device_captured_count,
       device.saved_count AS device_saved_count,
       device.confirmed_duration_seconds
FROM scoped_tasks task
LEFT JOIN ingest.collection_jobs job
  ON job.organization_id = task.organization_id
 AND job.project_id = task.project_id
 AND job.task_id = task.collection_task_id
 AND job.region_code = %s
LEFT JOIN ingest.rollouts rollout
  ON rollout.organization_id = job.organization_id
 AND rollout.project_id = job.project_id
 AND rollout.region_code = job.region_code
 AND rollout.collection_job_id = job.collection_job_id
LEFT JOIN ingest.rollout_objects object
  ON object.organization_id = rollout.organization_id
 AND object.project_id = rollout.project_id
 AND object.region_code = rollout.region_code
 AND object.rollout_id = rollout.rollout_id
LEFT JOIN LATERAL (
    SELECT source.raw_source_id AS source_import_id, episode.source_episode_index
    FROM ingest.raw_source_episodes episode
    JOIN ingest.raw_sources source
      ON source.organization_id = episode.organization_id
     AND source.project_id = episode.project_id
     AND source.region_code = episode.region_code
     AND source.raw_source_id = episode.raw_source_id
    WHERE episode.organization_id = rollout.organization_id
      AND episode.project_id = rollout.project_id
      AND episode.region_code = rollout.region_code
      AND episode.episode_id = rollout.rollout_id
      AND source.raw_status = 'COMMITTED'
      AND source.source_format = 'LEROBOT_V3'
    ORDER BY source.committed_at DESC, source.raw_source_id
    LIMIT 1
) native ON true
LEFT JOIN LATERAL (
    SELECT
        (
            SELECT count(DISTINCT fact.data_package_id)
            FROM ingest.device_capture_facts fact
            WHERE fact.organization_id = task.organization_id
              AND fact.project_id = task.project_id
              AND fact.region_code = %s
              AND fact.collection_task_id = task.collection_task_id
              AND fact.event_type IN ('CAPTURED', 'SAVED')
        ) AS captured_count,
        (
            SELECT count(DISTINCT fact.data_package_id)
            FROM ingest.device_capture_facts fact
            WHERE fact.organization_id = task.organization_id
              AND fact.project_id = task.project_id
              AND fact.region_code = %s
              AND fact.collection_task_id = task.collection_task_id
              AND fact.event_type = 'SAVED'
        ) AS saved_count,
        (
            SELECT COALESCE(
                sum(EXTRACT(EPOCH FROM (latest.capture_ended_at - latest.capture_started_at))),
                0
            )::double precision
            FROM (
                SELECT DISTINCT ON (fact.data_package_id)
                       fact.capture_started_at, fact.capture_ended_at
                FROM ingest.device_capture_facts fact
                WHERE fact.organization_id = task.organization_id
                  AND fact.project_id = task.project_id
                  AND fact.region_code = %s
                  AND fact.collection_task_id = task.collection_task_id
                  AND fact.event_type = 'SAVED'
                ORDER BY fact.data_package_id, fact.occurred_at DESC, fact.fact_id DESC
            ) latest
        ) AS confirmed_duration_seconds
) device ON true
GROUP BY task.collection_task_id, task.task_code, task.name, task.status,
         task.target_json, task.created_at, device.captured_count,
         device.saved_count, device.confirmed_duration_seconds
ORDER BY task.created_at DESC, task.collection_task_id DESC
""".strip()

TASK_STATUS_PACKAGES_QUERY = """
WITH requested_scope AS (
    SELECT %s::text AS principal_id, %s::text AS project_id,
           %s::text AS region_code, %s::text AS authorized_principal_id,
           %s::text AS selected_task_id
), selected_rollouts AS (
    SELECT rollout.organization_id, rollout.project_id, rollout.region_code,
           job.task_id, rollout.rollout_id, rollout.data_package_id,
           rollout.status AS rollout_status, rollout.duplicate_of_rollout_id
    FROM requested_scope scope
    JOIN ingest.collection_jobs job
      ON job.project_id = scope.project_id
     AND job.organization_id = current_setting('app.organization_id', true)
     AND job.region_code = scope.region_code
    JOIN collection_tasks.collection_tasks task
      ON task.organization_id = job.organization_id
     AND task.project_id = job.project_id
     AND task.collection_task_id = job.task_id
    JOIN ingest.rollouts rollout
      ON rollout.organization_id = job.organization_id
     AND rollout.project_id = job.project_id
     AND rollout.region_code = job.region_code
     AND rollout.collection_job_id = job.collection_job_id
    WHERE scope.principal_id = scope.authorized_principal_id
      AND (scope.selected_task_id IS NULL OR job.task_id = scope.selected_task_id)
)
SELECT rollout.task_id, rollout.rollout_id, rollout.data_package_id,
       rollout.rollout_status, rollout.duplicate_of_rollout_id,
       upload.status AS upload_status, upload.failure_code AS upload_failure_code,
       (object.rollout_id IS NOT NULL OR native.source_import_id IS NOT NULL) AS raw_committed,
       native.source_import_id, native.source_episode_index,
       native.source_episode_status, native.source_processing_status,
       verification.status AS verification_status, verification.findings AS raw_findings,
       COALESCE(verification.reason_code, native.source_processing_error)
           AS verification_reason_code,
       qc.status AS qc_status, qc_report.report_json->'findings' AS quality_findings,
       alignment.status AS alignment_status, alignment.attempt_id AS alignment_attempt_id,
       resolution.status AS resolution_status,
       (lineage.rollout_id IS NOT NULL OR native.source_episode_status = 'READY') AS lance_ready,
       annotation.task_id AS annotation_task_id,
       annotation.status AS annotation_status,
       review.decision AS review_decision,
       (publication.rollout_id IS NOT NULL) AS published,
       workflow.status AS workflow_status, workflow.stage AS workflow_stage,
       workflow.error_code AS workflow_error_code
FROM selected_rollouts rollout
LEFT JOIN LATERAL (
    SELECT session.status, session.failure_code
    FROM ingest.upload_sessions session
    WHERE session.organization_id = rollout.organization_id
      AND session.project_id = rollout.project_id
      AND session.region_code = rollout.region_code
      AND session.rollout_id = rollout.rollout_id
    ORDER BY session.updated_at DESC
    LIMIT 1
) upload ON true
LEFT JOIN ingest.rollout_objects object
  ON object.organization_id = rollout.organization_id
 AND object.project_id = rollout.project_id
 AND object.region_code = rollout.region_code
 AND object.rollout_id = rollout.rollout_id
LEFT JOIN LATERAL (
    SELECT source.raw_source_id AS source_import_id, episode.source_episode_index,
           episode.status AS source_episode_status,
           ingest_job.status AS source_processing_status,
           ingest_job.last_error_code AS source_processing_error
    FROM ingest.raw_source_episodes episode
    JOIN ingest.raw_sources source
      ON source.organization_id = episode.organization_id
     AND source.project_id = episode.project_id
     AND source.region_code = episode.region_code
     AND source.raw_source_id = episode.raw_source_id
    LEFT JOIN ingest.raw_ingest_jobs ingest_job
      ON ingest_job.organization_id = source.organization_id
     AND ingest_job.project_id = source.project_id
     AND ingest_job.region_code = source.region_code
     AND ingest_job.raw_source_id = source.raw_source_id
    WHERE episode.organization_id = rollout.organization_id
      AND episode.project_id = rollout.project_id
      AND episode.region_code = rollout.region_code
      AND episode.episode_id = rollout.rollout_id
      AND source.raw_status = 'COMMITTED'
      AND source.source_format = 'LEROBOT_V3'
    ORDER BY source.committed_at DESC, source.raw_source_id
    LIMIT 1
) native ON true
LEFT JOIN LATERAL (
    SELECT decision.status FROM ingest.episode_resolutions decision
    WHERE decision.organization_id = rollout.organization_id
      AND decision.project_id = rollout.project_id
      AND decision.region_code = rollout.region_code
      AND decision.episode_id = rollout.rollout_id
    ORDER BY decision.created_at DESC LIMIT 1
) resolution ON true
LEFT JOIN LATERAL (
    SELECT report.status,
           CASE WHEN report.status='REJECTED' THEN report.report_json->'findings' END AS findings,
           COALESCE(
               (SELECT finding->>'code'
                  FROM jsonb_array_elements(report.report_json->'findings') finding
                 WHERE finding->>'severity' = 'error'
                 LIMIT 1),
               'RAW_STRUCTURE_REJECTED'
           ) AS reason_code
    FROM raw_verification_reports report
    WHERE report.organization_id = rollout.organization_id
      AND report.project_id = rollout.project_id
      AND report.region_code = rollout.region_code
      AND report.rollout_id = rollout.rollout_id
    ORDER BY report.created_at DESC, report.report_sha256 DESC
    LIMIT 1
) verification ON true
LEFT JOIN quality_rollout_summaries qc
  ON qc.organization_id = rollout.organization_id
 AND qc.project_id = rollout.project_id
 AND qc.region_code = rollout.region_code
 AND qc.rollout_id = rollout.rollout_id
LEFT JOIN qc_reports qc_report
  ON qc_report.report_sha256 = qc.report_sha256
 AND qc_report.organization_id = qc.organization_id
 AND qc_report.project_id = qc.project_id
 AND qc_report.region_code = qc.region_code
 AND qc_report.rollout_id = qc.rollout_id
LEFT JOIN LATERAL (
    SELECT attempt.status, attempt.attempt_id
    FROM aligned_fragment_attempts attempt
    WHERE attempt.organization_id = rollout.organization_id
      AND attempt.project_id = rollout.project_id
      AND attempt.region_code = rollout.region_code
      AND attempt.rollout_id = rollout.rollout_id
    ORDER BY attempt.updated_at DESC, attempt.attempt_id DESC
    LIMIT 1
) alignment ON true
LEFT JOIN LATERAL (
    SELECT item.rollout_id
    FROM lance_rollout_lineage item
    WHERE item.organization_id = rollout.organization_id
      AND item.project_id = rollout.project_id
      AND item.rollout_id = rollout.rollout_id
    ORDER BY item.created_at DESC
    LIMIT 1
) lineage ON true
LEFT JOIN LATERAL (
    SELECT task.task_id, task.status
    FROM annotation.annotation_tasks task
    WHERE task.organization_id = rollout.organization_id
      AND task.project_id = rollout.project_id
      AND task.region_code = rollout.region_code
      AND task.rollout_id = rollout.rollout_id
    ORDER BY task.updated_at DESC, task.task_id DESC
    LIMIT 1
) annotation ON true
LEFT JOIN LATERAL (
    SELECT decision.decision
    FROM annotation.annotation_reviews decision
    WHERE decision.task_id = annotation.task_id
    ORDER BY decision.created_at DESC, decision.review_id DESC
    LIMIT 1
) review ON true
LEFT JOIN LATERAL (
    SELECT item.rollout_id
    FROM publishing.rollout_publication_lineage item
    WHERE item.organization_id = rollout.organization_id
      AND item.project_id = rollout.project_id
      AND item.region_code = rollout.region_code
      AND item.rollout_id = rollout.rollout_id
    ORDER BY item.published_at DESC
    LIMIT 1
) publication ON true
LEFT JOIN LATERAL (
    SELECT job.status, job.stage, job.error_code
    FROM workflow.jobs job
    WHERE job.project_id = rollout.project_id
      AND job.resource_id = rollout.rollout_id
      AND job.job_type = 'IngestRolloutWorkflow'
    ORDER BY job.updated_at DESC, job.job_id DESC
    LIMIT 1
) workflow ON true
ORDER BY rollout.data_package_id
""".strip()

_ACTIVITY_EVENTS = """
SELECT object.project_id, object.region_code,
       'UPLOAD_COMMITTED'::text AS event_type,
       object.data_package_id::text AS source_id,
       object.committed_at AS occurred_at,
       object.status::text AS source_state,
       CASE WHEN session.session_id IS NULL THEN 'ROLLOUT' ELSE 'UPLOAD_SESSION' END::text
           AS target_resource_type,
       COALESCE(session.session_id::text, object.rollout_id)::text AS target_resource_id,
       NULL::text AS target_resource_version
FROM requested_scope scope
JOIN ingest.rollout_objects object
  ON object.project_id = scope.project_id
 AND object.region_code = scope.region_code
LEFT JOIN ingest.upload_sessions session
  ON session.project_id = object.project_id
 AND session.region_code = object.region_code
 AND session.rollout_id = object.rollout_id
WHERE scope.principal_id = scope.authorized_principal_id
  AND object.committed_at >= scope.range_start
  AND object.committed_at < scope.range_end
UNION ALL
SELECT report.project_id, report.region_code,
       'QC_COMPLETED'::text,
       report.report_sha256::text,
       report.created_at,
       report.status::text,
       CASE WHEN session.session_id IS NULL THEN 'ROLLOUT' ELSE 'UPLOAD_SESSION' END::text,
       COALESCE(session.session_id::text, report.rollout_id)::text,
       NULL::text
FROM requested_scope scope
JOIN qc_reports report
  ON report.project_id = scope.project_id
 AND report.region_code = scope.region_code
LEFT JOIN ingest.upload_sessions session
  ON session.project_id = report.project_id
 AND session.region_code = report.region_code
 AND session.rollout_id = report.rollout_id
WHERE scope.principal_id = scope.authorized_principal_id
  AND report.created_at >= scope.range_start
  AND report.created_at < scope.range_end
UNION ALL
SELECT task.project_id, rollout.region_code,
       'TAG_REVIEW_DECIDED'::text,
       review.review_id::text,
       review.created_at,
       review.decision::text,
       'ANNOTATION_TASK'::text,
       task.task_id::text,
       review.revision::text
FROM requested_scope scope
JOIN ingest.rollouts rollout
  ON rollout.project_id = scope.project_id
 AND rollout.region_code = scope.region_code
JOIN annotation.annotation_tasks task
  ON task.project_id = rollout.project_id
 AND task.rollout_id = rollout.rollout_id
JOIN annotation.annotation_reviews review
  ON review.task_id = task.task_id
WHERE scope.principal_id = scope.authorized_principal_id
  AND review.created_at >= scope.range_start
  AND review.created_at < scope.range_end
""".strip()

_PUBLICATION_ACTIVITY = """
UNION ALL
SELECT lineage.project_id, lineage.region_code,
       'DATASET_PUBLISHED'::text,
       lineage.publication_identity::text,
       lineage.published_at,
       'PUBLISHED'::text,
       'DATASET_VERSION'::text,
       lineage.dataset_id::text,
       lineage.dataset_version::text
FROM requested_scope scope
JOIN publishing.rollout_publication_lineage lineage
  ON lineage.project_id = scope.project_id
 AND lineage.region_code = scope.region_code
WHERE scope.principal_id = scope.authorized_principal_id
  AND lineage.published_at >= scope.range_start
  AND lineage.published_at < scope.range_end
GROUP BY lineage.project_id, lineage.region_code, lineage.publication_identity,
         lineage.dataset_id, lineage.dataset_version, lineage.published_at
""".strip()


def _activity_query(include_publication: bool) -> str:
    publication = f"\n{_PUBLICATION_ACTIVITY}" if include_publication else ""
    return f"""
WITH {_SCOPE_CTE},
events AS (
{_ACTIVITY_EVENTS}
{publication}
)
SELECT project_id, region_code, event_type, source_id, occurred_at, source_state,
       target_resource_type, target_resource_id, target_resource_version
FROM events
WHERE (%s::timestamptz IS NULL OR (occurred_at, event_type, source_id) < (%s, %s, %s))
ORDER BY occurred_at DESC, event_type DESC, source_id DESC
LIMIT %s
""".strip()


_PENDING_FACTS = f"""
SELECT session.project_id, session.region_code,
       'UPLOAD_FAILED'::text AS item_type,
       session.session_id::text AS source_id,
       session.status::text AS source_state,
       'HIGH'::text AS severity,
       3::integer AS severity_rank,
       session.updated_at AS opened_at,
       'UPLOAD_SESSION'::text AS target_resource_type,
       session.session_id::text AS target_resource_id,
       NULL::text AS target_resource_version
FROM requested_scope scope
JOIN allowed_sources allowed ON allowed.item_type = 'UPLOAD_FAILED'
JOIN ingest.upload_sessions session
  ON session.project_id = scope.project_id
 AND session.region_code = scope.region_code
WHERE scope.principal_id = scope.authorized_principal_id
  AND session.status = 'FAILED'
  AND {active_problem_sql("session")}
  AND session.updated_at >= scope.range_start
  AND session.updated_at < scope.range_end
UNION ALL
SELECT summary.project_id, summary.region_code,
       'QC_ANOMALY'::text,
       summary.report_sha256::text,
       summary.status::text,
       CASE WHEN summary.status = 'REJECT' THEN 'CRITICAL' ELSE 'HIGH' END::text,
       CASE WHEN summary.status = 'REJECT' THEN 4 ELSE 3 END::integer,
       summary.updated_at,
       'UPLOAD_SESSION'::text,
       session.session_id::text,
       NULL::text
FROM requested_scope scope
JOIN allowed_sources allowed ON allowed.item_type = 'QC_ANOMALY'
JOIN quality_rollout_summaries summary
  ON summary.project_id = scope.project_id
 AND summary.region_code = scope.region_code
JOIN ingest.upload_sessions session
  ON session.project_id = summary.project_id
 AND session.region_code = summary.region_code
 AND session.rollout_id = summary.rollout_id
WHERE scope.principal_id = scope.authorized_principal_id
  AND summary.status IN ('RISK', 'REJECT')
  AND {active_problem_sql("summary")}
  AND summary.updated_at >= scope.range_start
  AND summary.updated_at < scope.range_end
UNION ALL
SELECT task.project_id, rollout.region_code,
       'TAG_REVIEW_PENDING'::text,
       task.task_id::text,
       task.status::text,
       'MEDIUM'::text,
       2::integer,
       task.updated_at,
       'ANNOTATION_TASK'::text,
       task.task_id::text,
       task.current_revision::text
FROM requested_scope scope
JOIN allowed_sources allowed ON allowed.item_type = 'TAG_REVIEW_PENDING'
JOIN ingest.rollouts rollout
  ON rollout.project_id = scope.project_id
 AND rollout.region_code = scope.region_code
JOIN annotation.annotation_tasks task
  ON task.project_id = rollout.project_id
 AND task.rollout_id = rollout.rollout_id
WHERE scope.principal_id = scope.authorized_principal_id
  AND task.status = 'SUBMITTED'
  AND task.updated_at >= scope.range_start
  AND task.updated_at < scope.range_end
""".strip()

_PUBLICATION_PENDING = """
UNION ALL
SELECT task.project_id, rollout.region_code,
       'PUBLICATION_PENDING'::text,
       task.task_id::text,
       task.status::text,
       'LOW'::text,
       1::integer,
       task.updated_at,
       'DATASET_VERSION'::text,
       task.dataset_id::text,
       task.dataset_version::text
FROM requested_scope scope
JOIN allowed_sources allowed ON allowed.item_type = 'PUBLICATION_PENDING'
JOIN ingest.rollouts rollout
  ON rollout.project_id = scope.project_id
 AND rollout.region_code = scope.region_code
JOIN annotation.annotation_tasks task
  ON task.project_id = rollout.project_id
 AND task.rollout_id = rollout.rollout_id
WHERE scope.principal_id = scope.authorized_principal_id
  AND task.status = 'APPROVED'
  AND task.updated_at >= scope.range_start
  AND task.updated_at < scope.range_end
  AND NOT EXISTS (
      SELECT 1
      FROM publishing.rollout_publication_lineage lineage
      WHERE lineage.project_id = task.project_id
        AND lineage.region_code = rollout.region_code
        AND lineage.rollout_id = task.rollout_id
  )
""".strip()


def _pending_query(include_publication: bool) -> str:
    publication = f"\n{_PUBLICATION_PENDING}" if include_publication else ""
    return f"""
WITH {_SCOPE_CTE},
allowed_sources AS (
    SELECT unnest(%s::text[]) AS item_type
),
cursor_boundary AS (
    SELECT %s::integer AS severity_rank,
           %s::timestamptz AS opened_at,
           %s::text AS item_type,
           %s::text AS source_id
),
pending AS (
{_PENDING_FACTS}
{publication}
)
SELECT pending.project_id, pending.region_code, pending.item_type, pending.source_id,
       pending.source_state, pending.severity, pending.severity_rank, pending.opened_at,
       pending.target_resource_type, pending.target_resource_id,
       pending.target_resource_version
FROM pending, cursor_boundary boundary
WHERE boundary.severity_rank IS NULL
   OR pending.severity_rank < boundary.severity_rank
   OR (
       pending.severity_rank = boundary.severity_rank
       AND (pending.opened_at, pending.item_type, pending.source_id)
           > (boundary.opened_at, boundary.item_type, boundary.source_id)
   )
ORDER BY pending.severity_rank DESC, pending.opened_at ASC,
         pending.item_type ASC, pending.source_id ASC
LIMIT %s
""".strip()


def verification_problem(findings):
    errors = [f for f in findings or () if f.get("severity") == "error"]
    if not errors:
        return None
    details = []
    for finding in errors:
        code = finding["code"]
        reason = {
            "decoder probe is not configured": "尚未配置消息解码器",
            "no decoder supports the schema pair": "解码器不支持该消息格式",
        }.get(finding.get("message"), LABELS.get(code, f"原始数据校验异常（{code}）"))
        if finding.get("topic"):
            reason += f"（话题 {finding['topic']}）"
        if finding.get("record_offset") is not None:
            reason += f"，文件字节偏移 {finding['record_offset']}"
        message = finding.get("message", "")
        if message and code not in {
            "MCAP_REQUIRED_TOPIC_MISSING", "MCAP_TOPIC_EMPTY", "MCAP_SCHEMA_MISSING",
        } and message not in {"decoder probe is not configured", "no decoder supports the schema pair"}:
            reason += f"（校验记录：{message}）"
        details.append(reason)
    code = errors[0]["code"]
    return RawProblem(code, LABELS.get(code, "原始数据校验异常"), "。\n".join(dict.fromkeys(details)) + "。")
