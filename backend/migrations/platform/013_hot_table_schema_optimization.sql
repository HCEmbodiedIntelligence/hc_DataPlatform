-- Expand DDL for hot table TOAST avoidance via PostgreSQL 16 IMMUTABLE GENERATED ALWAYS AS
-- STORED columns plus covering/partial indexes. All existing INSERT/UPDATE writers remain untouched.

-- A. ingest.recording_episode_qc_reports
ALTER TABLE ingest.recording_episode_qc_reports
    ADD COLUMN IF NOT EXISTS rechecked_report_id text
        GENERATED ALWAYS AS (report_document ->> 'rechecked_report_id') STORED,
    ADD COLUMN IF NOT EXISTS finding_codes jsonb
        GENERATED ALWAYS AS (
            CASE WHEN jsonb_typeof(report_document -> 'finding_codes') = 'array'
                 THEN report_document -> 'finding_codes' ELSE '[]'::jsonb END
        ) STORED,
    ADD COLUMN IF NOT EXISTS findings_summary jsonb
        GENERATED ALWAYS AS (
            CASE WHEN jsonb_typeof(report_document #> '{quality_report,findings}') = 'array'
                 THEN report_document #> '{quality_report,findings}' ELSE '[]'::jsonb END
        ) STORED;

CREATE INDEX IF NOT EXISTS recording_episode_qc_reports_current_lookup_idx
ON ingest.recording_episode_qc_reports (
    organization_id, project_id, region_code, recording_id, episode_id, created_at DESC, report_id DESC
) INCLUDE (status, rechecked_report_id);

CREATE INDEX IF NOT EXISTS recording_episode_qc_reports_rechecked_lookup_idx
ON ingest.recording_episode_qc_reports (
    organization_id, project_id, region_code, recording_id, episode_id, rechecked_report_id, created_at DESC, report_id DESC
) INCLUDE (status)
WHERE rechecked_report_id IS NOT NULL;

-- B. ingest.recording_quality_reports
ALTER TABLE ingest.recording_quality_reports
    ADD COLUMN IF NOT EXISTS qc_status text
        GENERATED ALWAYS AS (
            COALESCE(report_document ->> 'status', report_document #>> '{quality_report,status}')
        ) STORED,
    ADD COLUMN IF NOT EXISTS finding_codes jsonb
        GENERATED ALWAYS AS (
            CASE WHEN jsonb_typeof(report_document -> 'finding_codes') = 'array'
                 THEN report_document -> 'finding_codes' ELSE '[]'::jsonb END
        ) STORED,
    ADD COLUMN IF NOT EXISTS findings_summary jsonb
        GENERATED ALWAYS AS (
            CASE WHEN jsonb_typeof(report_document #> '{quality_report,findings}') = 'array'
                 THEN report_document #> '{quality_report,findings}' ELSE '[]'::jsonb END
        ) STORED;

-- C. ingest.continuous_recordings
ALTER TABLE ingest.continuous_recordings
    ADD COLUMN IF NOT EXISTS quality_report_id text
        GENERATED ALWAYS AS (recording_document #>> '{quality_summary,report_id}') STORED,
    ADD COLUMN IF NOT EXISTS quality_status text
        GENERATED ALWAYS AS (recording_document #>> '{quality_summary,status}') STORED,
    ADD COLUMN IF NOT EXISTS quality_error_code text
        GENERATED ALWAYS AS (recording_document ->> 'quality_error_code') STORED,
    ADD COLUMN IF NOT EXISTS quality_discarded_at text
        GENERATED ALWAYS AS (recording_document ->> 'quality_discarded_at') STORED;

CREATE INDEX IF NOT EXISTS continuous_recordings_task_status_idx
ON ingest.continuous_recordings (
    organization_id, project_id, region_code, collection_task_id, status, created_at DESC
);

CREATE INDEX IF NOT EXISTS continuous_recordings_job_recording_idx
ON ingest.continuous_recordings (
    organization_id, project_id, region_code, collection_job_id, recording_id
);

-- D. ingest.mcap_processing_files
ALTER TABLE ingest.mcap_processing_files
    ADD COLUMN IF NOT EXISTS source_sha256 text
        GENERATED ALWAYS AS (source_document ->> 'sha256') STORED,
    ADD COLUMN IF NOT EXISTS error_code text
        GENERATED ALWAYS AS (NULLIF(split_part(COALESCE(error, ''), ':', 1), '')) STORED;

CREATE INDEX IF NOT EXISTS mcap_processing_files_processing_id_lookup_idx
ON ingest.mcap_processing_files (processing_id)
INCLUDE (collection_task_id, source_path, recording_id);

CREATE INDEX IF NOT EXISTS mcap_processing_files_active_queue_idx
ON ingest.mcap_processing_files (
    organization_id, project_id, region_code, status, updated_at
)
WHERE status IN ('PENDING', 'RUNNING');

CREATE INDEX IF NOT EXISTS mcap_processing_files_task_created_idx
ON ingest.mcap_processing_files (
    organization_id, project_id, region_code, collection_task_id, created_at DESC
);

-- E. ingest.robot_ingest_uploads
ALTER TABLE ingest.robot_ingest_uploads
    ADD COLUMN IF NOT EXISTS manifest_recording_id text
        GENERATED ALWAYS AS (upload_document #>> '{manifest,format_metadata,recording_id}') STORED,
    ADD COLUMN IF NOT EXISTS manifest_started_at text
        GENERATED ALWAYS AS (upload_document #>> '{manifest,capture_started_at}') STORED,
    ADD COLUMN IF NOT EXISTS manifest_ended_at text
        GENERATED ALWAYS AS (upload_document #>> '{manifest,capture_ended_at}') STORED,
    ADD COLUMN IF NOT EXISTS primary_asset_path text
        GENERATED ALWAYS AS (upload_document #>> '{manifest,assets,0,path}') STORED;

CREATE INDEX IF NOT EXISTS robot_ingest_uploads_raw_source_idx
ON ingest.robot_ingest_uploads (organization_id, project_id, region_code, raw_source_id)
WHERE raw_source_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS robot_ingest_uploads_scope_created_idx
ON ingest.robot_ingest_uploads (organization_id, project_id, region_code, created_at DESC, upload_id);

CREATE INDEX IF NOT EXISTS robot_ingest_uploads_job_recording_idx
ON ingest.robot_ingest_uploads (
    organization_id, project_id, region_code, collection_job_id, manifest_recording_id
)
WHERE manifest_recording_id IS NOT NULL;

-- F. Cross-module hot lookup indexes
CREATE INDEX IF NOT EXISTS recording_upload_assets_org_project_object_key_idx
ON ingest.recording_upload_assets (organization_id, project_id, object_key);

CREATE INDEX IF NOT EXISTS collections_dataset_version_lookup_idx
ON episode_store.collections (dataset_id, collection_version_id)
INCLUDE (version);
