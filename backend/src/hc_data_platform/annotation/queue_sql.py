"""Read current annotation work and its labels from the latest dataset projection."""

# Match the current attempt selection in collection_tasks.captures. Rank before
# filtering missing recording IDs: failed replacements also supersede old runs.
QUEUE_TASKS = """
WITH scope AS (
    SELECT NULLIF(current_setting('app.organization_id', true), '') AS organization_id,
           NULLIF(current_setting('app.project_id', true), '') AS project_id,
           NULLIF(current_setting('app.region_code', true), '') AS region_code
), matched_tasks AS (
    SELECT a.*
    FROM annotation.annotation_tasks a
    JOIN scope s USING (organization_id, project_id, region_code)
    WHERE {predicate}
), matched_datasets AS (
    SELECT DISTINCT organization_id, project_id, region_code, dataset_id
    FROM matched_tasks
    WHERE dataset_id IS NOT NULL
), latest_versions AS (
    SELECT DISTINCT ON (v.organization_id, v.project_id, v.region_code, v.dataset_id)
           v.organization_id, v.project_id, v.region_code, v.dataset_id, v.version_id
    FROM dataset_registry.dataset_versions v
    JOIN matched_datasets md USING (organization_id, project_id, region_code, dataset_id)
    ORDER BY v.organization_id, v.project_id, v.region_code, v.dataset_id,
             v.created_at DESC, v.version_id DESC
), matched_task_processing AS (
    SELECT p.annotation_task_id, p.recording_id, p.updated_at, p.episode_id
    FROM ingest.recording_episode_processing p
    JOIN scope USING (organization_id, project_id, region_code)
    WHERE p.annotation_task_id IN (SELECT task_id FROM matched_tasks)
), task_recordings AS (
    SELECT DISTINCT ON (p.annotation_task_id)
           p.annotation_task_id, p.recording_id
    FROM matched_task_processing p
    ORDER BY p.annotation_task_id, p.updated_at DESC, p.episode_id DESC
), matched_recording_keys AS (
    SELECT DISTINCT m.organization_id, m.project_id, m.region_code, m.raw_source_id, m.source_path
    FROM ingest.mcap_processing_files m
    JOIN scope USING (organization_id, project_id, region_code)
    WHERE m.recording_id IN (
        SELECT DISTINCT p.recording_id
        FROM matched_task_processing p
        WHERE p.recording_id IS NOT NULL
    )
), file_runs AS (
    SELECT m.recording_id, m.source_path, m.error, row_number() OVER (
        PARTITION BY m.raw_source_id, m.source_path
        ORDER BY (m.error IS NOT DISTINCT FROM 'MCAP_REPROCESS_CANCELLED'),
                 m.created_at DESC, m.processing_id
    ) AS position
    FROM ingest.mcap_processing_files m
    JOIN matched_recording_keys k
      ON (m.organization_id, m.project_id, m.region_code)
       = (k.organization_id, k.project_id, k.region_code)
     AND m.raw_source_id IS NOT DISTINCT FROM k.raw_source_id
     AND m.source_path IS NOT DISTINCT FROM k.source_path
), superseded_recordings AS (
    SELECT recording_id FROM file_runs WHERE recording_id IS NOT NULL GROUP BY recording_id
    HAVING NOT bool_or(position = 1 AND error IS DISTINCT FROM 'MCAP_REPROCESS_CANCELLED')
), recording_sources AS (
    SELECT DISTINCT ON (recording_id) recording_id, source_path
    FROM file_runs
    WHERE recording_id IS NOT NULL
    ORDER BY recording_id,
             (position = 1 AND error IS DISTINCT FROM 'MCAP_REPROCESS_CANCELLED') DESC,
             source_path
), hidden_tasks AS (
    SELECT annotation_task_id FROM episode_store.qc_retired_versions
    JOIN scope USING (organization_id, project_id, region_code)
    WHERE annotation_task_id IN (SELECT task_id FROM matched_tasks)
    UNION ALL
    SELECT p.annotation_task_id FROM matched_task_processing p
    JOIN superseded_recordings USING (recording_id)
)
SELECT {columns}, e.ordinal AS queue_ordinal,
       COALESCE(et.task_code, dt.task_code) AS queue_task_code,
       COALESCE(et.collection_task_id, dt.collection_task_id) AS collection_task_id,
       COALESCE(rs.source_path, ua.asset_path) AS queue_source_path
FROM matched_tasks a
LEFT JOIN latest_versions latest
  ON (latest.organization_id,latest.project_id,latest.region_code,latest.dataset_id)
   = (a.organization_id,a.project_id,a.region_code,a.dataset_id)
LEFT JOIN LATERAL (
    SELECT e.ordinal,e.task FROM dataset_registry.dataset_version_episodes e
    WHERE (e.organization_id,e.project_id,e.region_code,e.dataset_id,e.version_id,e.episode_id)
        = (a.organization_id,a.project_id,a.region_code,a.dataset_id,latest.version_id,
           a.data_ref #>> '{{identity,episode_id}}')
    LIMIT 1
) e ON true
LEFT JOIN dataset_registry.datasets d
    ON (d.organization_id,d.project_id,d.region_code,d.dataset_id)
     = (a.organization_id,a.project_id,a.region_code,a.dataset_id)
LEFT JOIN collection_tasks.collection_tasks et
    ON (et.organization_id,et.project_id,et.collection_task_id)
     = (a.organization_id,a.project_id,e.task)
LEFT JOIN collection_tasks.collection_tasks dt
    ON (dt.organization_id,dt.project_id,dt.collection_task_id)
     = (a.organization_id,a.project_id,d.collection_task_id)
LEFT JOIN task_recordings tr
    ON tr.annotation_task_id = a.task_id
LEFT JOIN recording_sources rs
    ON rs.recording_id = tr.recording_id
LEFT JOIN ingest.continuous_recordings cr
    ON rs.source_path IS NULL
   AND (cr.organization_id,cr.project_id,cr.region_code,cr.recording_id)
     = (a.organization_id,a.project_id,a.region_code,tr.recording_id)
LEFT JOIN LATERAL (
    SELECT ua.asset_path
    FROM ingest.recording_upload_assets ua
    WHERE rs.source_path IS NULL
      AND (ua.organization_id,ua.project_id,ua.region_code,ua.upload_id)
        = (cr.organization_id,cr.project_id,cr.region_code,cr.recording_upload_id)
      AND right(lower(ua.asset_path), 5) = '.mcap'
    ORDER BY (left(ua.asset_path, 16) = 'source/original/') DESC, ua.asset_path
    LIMIT 1
) ua ON true
WHERE NOT EXISTS (SELECT FROM hidden_tasks h WHERE h.annotation_task_id = a.task_id)
ORDER BY a.updated_at DESC, a.task_id DESC
"""


# Resolve names from the current revision only. Schema names cover older ID-only tags.
CURRENT_TAG_LABELS = """
ARRAY(
    SELECT DISTINCT label COLLATE "C" AS label FROM (
        SELECT COALESCE(tag->>'label', (
            SELECT node->>'display_name' FROM jsonb_array_elements(schema.document->'nodes') node
            WHERE node->>'tag_id' = tag->>'tag_id'
        )) AS label
        FROM annotation.annotation_revisions rev
        CROSS JOIN LATERAL jsonb_array_elements(rev.tags) tag
        LEFT JOIN annotation.tag_schema_versions schema
          ON (schema.organization_id,schema.project_id,schema.schema_id,schema.version)
           = (a.organization_id,a.project_id,rev.tag_schema_id,rev.tag_schema_version)
        WHERE (rev.task_id,rev.revision) = (a.task_id,a.current_revision)
    ) names WHERE label IS NOT NULL ORDER BY 1
) AS current_tag_labels
"""
