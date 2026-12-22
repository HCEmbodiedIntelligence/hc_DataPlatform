"""Read current annotation work and its labels from the latest dataset projection."""

# Match the current attempt selection in collection_tasks.captures. Rank before
# filtering missing recording IDs: failed replacements also supersede old runs.
_SLIM_BASE_CTES = """
WITH scope AS NOT MATERIALIZED (
    SELECT NULLIF(current_setting('app.organization_id', true), '') AS organization_id,
           NULLIF(current_setting('app.project_id', true), '') AS project_id,
           NULLIF(current_setting('app.region_code', true), '') AS region_code
), matched_tasks AS MATERIALIZED (
    SELECT a.organization_id,
           a.project_id,
           a.region_code,
           a.task_id,
           a.dataset_id,
           a.episode_id,
           a.updated_at
    FROM annotation.annotation_tasks a
    JOIN scope s USING (organization_id, project_id, region_code)
    WHERE {predicate}
), matched_task_processing AS MATERIALIZED (
    SELECT p.annotation_task_id, p.recording_id, p.updated_at, p.episode_id
    FROM ingest.recording_episode_processing p
    JOIN scope USING (organization_id, project_id, region_code)
    WHERE p.annotation_task_id IN (SELECT task_id FROM matched_tasks)
), file_runs AS MATERIALIZED (
    SELECT m.recording_id, m.source_path, m.raw_source_id, m.error, row_number() OVER (
        PARTITION BY m.raw_source_id, m.source_path
        ORDER BY (m.error IS NOT DISTINCT FROM 'MCAP_REPROCESS_CANCELLED'),
                 m.created_at DESC, m.processing_id
    ) AS position
    FROM ingest.mcap_processing_files m
    JOIN scope USING (organization_id, project_id, region_code)
), superseded_recordings AS MATERIALIZED (
    SELECT recording_id
    FROM file_runs
    WHERE recording_id IS NOT NULL
      AND recording_id IN (
          SELECT recording_id FROM matched_task_processing WHERE recording_id IS NOT NULL
      )
    GROUP BY recording_id
    HAVING NOT bool_or(position = 1 AND error IS DISTINCT FROM 'MCAP_REPROCESS_CANCELLED')
), hidden_tasks AS MATERIALIZED (
    SELECT annotation_task_id FROM episode_store.qc_retired_versions
    JOIN scope USING (organization_id, project_id, region_code)
    WHERE annotation_task_id IN (SELECT task_id FROM matched_tasks)
    UNION ALL
    SELECT p.annotation_task_id FROM matched_task_processing p
    JOIN superseded_recordings USING (recording_id)
)"""

_LATEST_VERSION_CTES = """
, matched_datasets AS (
    SELECT DISTINCT organization_id, project_id, region_code, dataset_id
    FROM {source_cte}
    WHERE dataset_id IS NOT NULL
), latest_versions AS MATERIALIZED (
    SELECT DISTINCT ON (v.organization_id, v.project_id, v.region_code, v.dataset_id)
           v.organization_id, v.project_id, v.region_code, v.dataset_id, v.version_id
    FROM dataset_registry.dataset_versions v
    JOIN matched_datasets md USING (organization_id, project_id, region_code, dataset_id)
    ORDER BY v.organization_id, v.project_id, v.region_code, v.dataset_id,
             v.created_at DESC, v.version_id DESC
)"""

_COLLECTION_JOINS = """
LEFT JOIN latest_versions latest
  ON (latest.organization_id, latest.project_id, latest.region_code, latest.dataset_id)
   = ({alias}.organization_id, {alias}.project_id, {alias}.region_code, {alias}.dataset_id)
LEFT JOIN LATERAL (
    SELECT e.ordinal, e.task
    FROM dataset_registry.dataset_version_episodes e
    WHERE (e.organization_id, e.project_id, e.region_code, e.dataset_id, e.version_id, e.episode_id)
        = ({alias}.organization_id, {alias}.project_id, {alias}.region_code, {alias}.dataset_id,
           latest.version_id, {episode_expr})
    LIMIT 1
) e ON true
LEFT JOIN dataset_registry.datasets d
  ON (d.organization_id, d.project_id, d.region_code, d.dataset_id)
   = ({alias}.organization_id, {alias}.project_id, {alias}.region_code, {alias}.dataset_id)
LEFT JOIN collection_tasks.collection_tasks et
  ON (et.organization_id, et.project_id, et.collection_task_id)
   = ({alias}.organization_id, {alias}.project_id, e.task)
LEFT JOIN collection_tasks.collection_tasks dt
  ON (dt.organization_id, dt.project_id, dt.collection_task_id)
   = ({alias}.organization_id, {alias}.project_id, d.collection_task_id)
LEFT JOIN LATERAL (
    SELECT rev.revision_document->>'duration_ns' AS rev_duration_ns
    FROM dataset_registry.dataset_version_episode_revisions rev
    WHERE (rev.organization_id, rev.project_id, rev.region_code, rev.dataset_id, rev.version_id, rev.episode_id)
        = ({alias}.organization_id, {alias}.project_id, {alias}.region_code, {alias}.dataset_id,
           latest.version_id, {episode_expr})
    ORDER BY rev.revision_id DESC
    LIMIT 1
) rev ON true"""

_RECORDING_SOURCE_CTES = """
, task_recordings AS MATERIALIZED (
    SELECT DISTINCT ON (p.annotation_task_id)
           p.annotation_task_id, p.recording_id
    FROM matched_task_processing p
    {processing_filter}
    ORDER BY p.annotation_task_id, p.updated_at DESC, p.episode_id DESC
), recording_sources AS MATERIALIZED (
    SELECT DISTINCT ON (recording_id) recording_id, source_path, raw_source_id
    FROM file_runs
    WHERE recording_id IS NOT NULL
      AND recording_id IN (
          SELECT recording_id FROM {recording_source_cte} WHERE recording_id IS NOT NULL
      )
    ORDER BY recording_id,
             (position = 1 AND error IS DISTINCT FROM 'MCAP_REPROCESS_CANCELLED') DESC,
             source_path
)"""

_RECORDING_JOINS = """
LEFT JOIN task_recordings tr
  ON tr.annotation_task_id = {alias}.task_id
LEFT JOIN recording_sources rs
  ON rs.recording_id = tr.recording_id
LEFT JOIN ingest.raw_sources rsrc
  ON (rsrc.organization_id, rsrc.project_id, rsrc.region_code, rsrc.raw_source_id)
   = ({alias}.organization_id, {alias}.project_id, {alias}.region_code, rs.raw_source_id)
LEFT JOIN ingest.continuous_recordings cr
  ON (cr.organization_id, cr.project_id, cr.region_code, cr.recording_id)
   = ({alias}.organization_id, {alias}.project_id, {alias}.region_code, tr.recording_id)
LEFT JOIN LATERAL (
    SELECT ua.asset_path
    FROM ingest.recording_upload_assets ua
    WHERE rs.source_path IS NULL
      AND (ua.organization_id, ua.project_id, ua.region_code, ua.upload_id)
        = (cr.organization_id, cr.project_id, cr.region_code, cr.recording_upload_id)
      AND right(lower(ua.asset_path), 5) = '.mcap'
    ORDER BY (left(ua.asset_path, 16) = 'source/original/') DESC, ua.asset_path
    LIMIT 1
) ua ON true"""


QUEUE_TASKS = (
    _SLIM_BASE_CTES
    + """
, visible_tasks AS (
    SELECT m.organization_id, m.project_id, m.region_code,
           m.task_id, m.dataset_id, m.episode_id, m.updated_at
    FROM matched_tasks m
    WHERE NOT EXISTS (SELECT 1 FROM hidden_tasks h WHERE h.annotation_task_id = m.task_id)
)"""
    + _LATEST_VERSION_CTES.format(source_cte="visible_tasks")
    + _RECORDING_SOURCE_CTES.format(
        processing_filter="",
        recording_source_cte="matched_task_processing",
    )
    + """
SELECT {columns}, e.ordinal AS queue_ordinal,
       COALESCE(et.task_code, dt.task_code) AS queue_task_code,
       COALESCE(et.name, dt.name) AS queue_task_name,
       COALESCE(et.collection_task_id, dt.collection_task_id) AS collection_task_id,
       COALESCE(rs.source_path, ua.asset_path) AS queue_source_path,
       rsrc.storage_prefix AS queue_storage_prefix,
       COALESCE(cr.duration_ns, NULLIF(rev.rev_duration_ns, '')::bigint) AS queue_duration_ns,
       cr.capture_started_at AS queue_capture_started_at,
       cr.capture_ended_at AS queue_capture_ended_at
FROM visible_tasks vt
JOIN annotation.annotation_tasks a
  ON a.task_id = vt.task_id"""
    + _COLLECTION_JOINS.format(alias="a", episode_expr="a.episode_id")
    + _RECORDING_JOINS.format(alias="a")
    + """
ORDER BY a.updated_at DESC, a.task_id DESC
"""
)


def build_queue_page_ctes(
    *,
    columns: str,
    predicate: str,
    has_collection_task_filter: bool,
    limit_offset: str,
) -> str:
    """Build key-first paginated queue CTEs ending at ``page_q AS MATERIALIZED``."""

    base = _SLIM_BASE_CTES.format(predicate=predicate)
    recording_ctes = _RECORDING_SOURCE_CTES.format(
        processing_filter="WHERE p.annotation_task_id IN (SELECT task_id FROM slim_page)",
        recording_source_cte="task_recordings",
    )
    recording_joins = _RECORDING_JOINS.format(alias="sp")
    if has_collection_task_filter:
        collection_joins = _COLLECTION_JOINS.format(alias="m", episode_expr="m.episode_id")
        return (
            base
            + """
, visible_tasks AS (
    SELECT m.organization_id, m.project_id, m.region_code,
           m.task_id, m.dataset_id, m.episode_id, m.updated_at
    FROM matched_tasks m
    WHERE NOT EXISTS (SELECT 1 FROM hidden_tasks h WHERE h.annotation_task_id = m.task_id)
)"""
            + _LATEST_VERSION_CTES.format(source_cte="visible_tasks")
            + f"""
, slim_page AS MATERIALIZED (
    SELECT m.organization_id, m.project_id, m.region_code,
           m.task_id, m.updated_at,
           e.ordinal AS queue_ordinal,
           COALESCE(et.task_code, dt.task_code) AS queue_task_code,
           COALESCE(et.name, dt.name) AS queue_task_name,
           COALESCE(et.collection_task_id, dt.collection_task_id) AS collection_task_id,
           NULLIF(rev.rev_duration_ns, '')::bigint AS rev_duration_ns
    FROM visible_tasks m
    {collection_joins}
    WHERE COALESCE(et.collection_task_id, dt.collection_task_id) = %s
    ORDER BY m.updated_at DESC, m.task_id DESC
    {limit_offset}
)"""
            + recording_ctes
            + f"""
, page_q AS MATERIALIZED (
    SELECT {columns},
           sp.queue_ordinal,
           sp.queue_task_code,
           sp.queue_task_name,
           sp.collection_task_id,
           COALESCE(rs.source_path, ua.asset_path) AS queue_source_path,
           rsrc.storage_prefix AS queue_storage_prefix,
           COALESCE(cr.duration_ns, sp.rev_duration_ns) AS queue_duration_ns,
           cr.capture_started_at AS queue_capture_started_at,
           cr.capture_ended_at AS queue_capture_ended_at
    FROM slim_page sp
    JOIN annotation.annotation_tasks a
      ON a.task_id = sp.task_id
    {recording_joins}
    ORDER BY sp.updated_at DESC, sp.task_id DESC
)"""
        )

    collection_joins = _COLLECTION_JOINS.format(alias="sp", episode_expr="sp.episode_id")
    return (
        base
        + f"""
, slim_page AS MATERIALIZED (
    SELECT m.organization_id, m.project_id, m.region_code,
           m.task_id, m.dataset_id, m.episode_id, m.updated_at
    FROM matched_tasks m
    WHERE NOT EXISTS (SELECT 1 FROM hidden_tasks h WHERE h.annotation_task_id = m.task_id)
    ORDER BY m.updated_at DESC, m.task_id DESC
    {limit_offset}
)"""
        + _LATEST_VERSION_CTES.format(source_cte="slim_page")
        + recording_ctes
        + f"""
, page_q AS MATERIALIZED (
    SELECT {columns},
           e.ordinal AS queue_ordinal,
           COALESCE(et.task_code, dt.task_code) AS queue_task_code,
           COALESCE(et.name, dt.name) AS queue_task_name,
           COALESCE(et.collection_task_id, dt.collection_task_id) AS collection_task_id,
           COALESCE(rs.source_path, ua.asset_path) AS queue_source_path,
           rsrc.storage_prefix AS queue_storage_prefix,
           COALESCE(cr.duration_ns, NULLIF(rev.rev_duration_ns, '')::bigint) AS queue_duration_ns,
           cr.capture_started_at AS queue_capture_started_at,
           cr.capture_ended_at AS queue_capture_ended_at
    FROM slim_page sp
    JOIN annotation.annotation_tasks a
      ON a.task_id = sp.task_id
    {collection_joins}
    {recording_joins}
    ORDER BY sp.updated_at DESC, sp.task_id DESC
)"""
    )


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

CURRENT_SUBMISSION_KIND = """
(SELECT s.submission_kind
 FROM annotation.annotation_submissions s
 WHERE s.submission_id = a.current_submission_id) AS current_submission_kind
"""
