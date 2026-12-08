-- Expand DDL for P08 (annotation), P09 (quality/manual cleaning), and P23 (continuous recordings)
-- hot queries using PostgreSQL 16 IMMUTABLE GENERATED ALWAYS AS STORED columns and partial/covering indexes.

-- A. annotation.annotation_tasks
ALTER TABLE annotation.annotation_tasks
    ADD COLUMN IF NOT EXISTS episode_id text
        GENERATED ALWAYS AS (data_ref #>> '{identity,episode_id}') STORED,
    ADD COLUMN IF NOT EXISTS rollout_recording_id text
        GENERATED ALWAYS AS (split_part(rollout_id, ':', 1)) STORED;

CREATE INDEX IF NOT EXISTS annotation_tasks_scope_updated_idx
ON annotation.annotation_tasks (
    organization_id, project_id, region_code, updated_at DESC, task_id DESC
);

CREATE INDEX IF NOT EXISTS annotation_tasks_scope_status_updated_idx
ON annotation.annotation_tasks (
    organization_id, project_id, region_code, status, updated_at DESC, task_id DESC
);

CREATE INDEX IF NOT EXISTS annotation_tasks_rollout_recording_idx
ON annotation.annotation_tasks (
    organization_id, project_id, region_code, rollout_recording_id
);

-- B. ingest.recording_episode_processing
CREATE INDEX IF NOT EXISTS recording_episode_processing_annotation_task_idx
ON ingest.recording_episode_processing (
    organization_id, project_id, region_code, annotation_task_id, updated_at DESC, episode_id DESC
) INCLUDE (recording_id)
WHERE annotation_task_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS recording_episode_processing_ready_data_version_idx
ON ingest.recording_episode_processing (
    organization_id, project_id, region_code, (data_ref ->> 'data_version_id')
)
WHERE status = 'READY' AND data_ref IS NOT NULL;

-- C. ingest.recording_upload_assets
CREATE INDEX IF NOT EXISTS recording_upload_assets_mcap_lookup_idx
ON ingest.recording_upload_assets (
    organization_id,
    project_id,
    region_code,
    upload_id,
    (left(asset_path, 16) = 'source/original/') DESC,
    asset_path
)
WHERE right(lower(asset_path), 5) = '.mcap';

CREATE INDEX IF NOT EXISTS recording_upload_assets_derived_committed_idx
ON ingest.recording_upload_assets (
    organization_id, project_id, region_code, upload_id, object_key
)
WHERE status = 'COMMITTED' AND multipart_upload_id = 'platform-derived';

-- D. ingest.continuous_recordings
ALTER TABLE ingest.continuous_recordings
    ADD COLUMN IF NOT EXISTS ingest_mode text
        GENERATED ALWAYS AS (recording_document ->> 'ingest_mode') STORED;

CREATE INDEX IF NOT EXISTS continuous_recordings_active_page_idx
ON ingest.continuous_recordings (
    organization_id, project_id, region_code, created_at DESC, recording_id DESC
)
WHERE superseded_by_processing_id IS NULL;

CREATE INDEX IF NOT EXISTS continuous_recordings_qc_failed_open_idx
ON ingest.continuous_recordings (
    organization_id, project_id, region_code, updated_at DESC
)
WHERE status = 'QC_FAILED' AND quality_discarded_at IS NULL;

-- E. public.qc_reports
ALTER TABLE public.qc_reports
    ADD COLUMN IF NOT EXISTS has_findings boolean
        GENERATED ALWAYS AS (
            CASE WHEN jsonb_typeof(report_json -> 'findings') = 'array'
                 THEN jsonb_array_length(report_json -> 'findings') > 0
                 ELSE FALSE END
        ) STORED;
