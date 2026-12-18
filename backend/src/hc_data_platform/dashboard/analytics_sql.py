"""Aggregate current RAW Episode projections and current QC reports in the authorized region."""

from hc_data_platform.continuous_recordings.current_qc import (
    ACTIVE_RECORDINGS_CTE,
    CURRENT_THREE_STAGE_QC_REPORTS_SQL,
)

# Read one snapshot per dataset. Later versions can repeat all prior Episodes.
VOLUME = """
WITH bounds AS (
    SELECT %s::text AS organization_id, %s::text AS project_id, %s::text AS region_code,
           %s::timestamptz AS lo, %s::timestamptz AS hi, %s::text AS task_id, %s::interval AS stride
), latest AS (
    SELECT DISTINCT ON (dataset_id) v.organization_id, v.project_id, v.region_code,
           dataset_id, version_id
    FROM dataset_registry.dataset_versions v
    JOIN bounds USING (organization_id,project_id,region_code)
    WHERE version_kind='RAW'
      AND (bounds.task_id IS NULL OR EXISTS (
          SELECT 1 FROM collection_tasks.collection_tasks t
          WHERE (t.organization_id,t.project_id,t.dataset_id) =
                (v.organization_id,v.project_id,v.dataset_id)
            AND t.collection_task_id=bounds.task_id
      ))
    ORDER BY dataset_id,created_at DESC,version_id DESC
), volumes AS (
    SELECT date_bin(stride,e.started_at,lo) AS start,
           count(*) AS episodes, sum(episode.frames) AS frames,
           sum((r.revision_document->>'duration_ns')::numeric)/1000000000 AS seconds
    FROM latest
    JOIN dataset_registry.dataset_version_episodes e
        USING (organization_id,project_id,region_code,dataset_id,version_id)
    JOIN dataset_registry.dataset_version_episode_revisions r
        USING (organization_id,project_id,region_code,dataset_id,version_id,episode_id,revision_id)
    JOIN bounds USING (organization_id,project_id,region_code)
    CROSS JOIN LATERAL (
        -- Synchronized channels describe the same Episode timeline.
        SELECT max(COALESCE((binding->>'end_step')::bigint - (binding->>'start_step')::bigint,
                            (binding#>>'{data,frame_count}')::bigint)) AS frames
        FROM jsonb_array_elements(r.revision_document->'streams') stream
        CROSS JOIN LATERAL (SELECT COALESCE(NULLIF(stream->'package_binding','null'::jsonb),
                                            NULLIF(stream->'data_binding','null'::jsonb),
                                            stream->'aligned_media_binding') AS binding) selected
    ) episode
    WHERE e.included AND e.started_at >= lo AND e.started_at < hi
    GROUP BY 1
)
SELECT bucket AS start, COALESCE(episodes,0) AS episodes,
       COALESCE(frames,0) AS frames, COALESCE(seconds,0) AS seconds
FROM bounds CROSS JOIN LATERAL generate_series(lo,hi,stride) bucket
LEFT JOIN volumes ON start=bucket
WHERE bucket < hi ORDER BY bucket
"""

# Select current reports in the window, then collapse layers and repeated codes per package.
QUALITY = """
WITH bounds AS (
    SELECT %s::text AS organization_id, %s::text AS project_id, %s::text AS region_code,
           %s::timestamptz AS lo, %s::timestamptz AS hi, %s::text AS task_id
), recordings AS (
""" + ACTIVE_RECORDINGS_CTE + """
), reports AS (
""" + CURRENT_THREE_STAGE_QC_REPORTS_SQL + """
), packages AS (
    SELECT task_id,package_id,
           CASE WHEN bool_or(status='REJECT') THEN 'REJECT'
                WHEN bool_or(status='RISK') THEN 'RISK' ELSE 'PASS' END AS status
    FROM reports GROUP BY task_id,package_id
), package_issues AS (
    SELECT DISTINCT r.task_id,r.package_id,issue.code
    FROM reports r CROSS JOIN LATERAL (
        SELECT f->>'code' AS code FROM jsonb_array_elements(r.findings) f
        WHERE lower(f->>'severity') != 'info'
        UNION ALL
        SELECT c FROM jsonb_array_elements_text(r.codes) c
        WHERE NOT EXISTS (SELECT 1 FROM jsonb_array_elements(r.findings) f WHERE f->>'code'=c)
    ) issue
    WHERE r.status IN ('RISK', 'REJECT')
      AND issue.code <> '' AND issue.code <> 'QUALITY_REJECT'
)
SELECT 'outcome' AS kind,status AS key,count(*) AS n FROM packages GROUP BY status
UNION ALL
SELECT 'report',stage,count(*) FROM reports GROUP BY stage
UNION ALL
SELECT 'affected','packages',count(DISTINCT (task_id,package_id)) FROM package_issues
UNION ALL
SELECT 'issue',code,count(*) FROM package_issues GROUP BY code
"""
