-- Add composite and partial expression indexes for hot ingest, annotation,
-- storage inventory, and delivery queue lookup paths (transactional expand DDL).

CREATE INDEX IF NOT EXISTS mcap_processing_files_raw_source_idx
ON ingest.mcap_processing_files (
    organization_id, project_id, region_code, raw_source_id, created_at DESC, processing_id
);

CREATE INDEX IF NOT EXISTS mcap_processing_files_recording_idx
ON ingest.mcap_processing_files (
    organization_id, project_id, region_code, recording_id, created_at DESC, processing_id
);

CREATE INDEX IF NOT EXISTS recording_episode_processing_finalized_rev_idx
ON ingest.recording_episode_processing (
    organization_id, project_id, region_code, recording_id, episode_id, finalized_revision
);

CREATE INDEX IF NOT EXISTS storage_inventory_facts_org_project_snapshot_idx
ON storage.inventory_facts (organization_id, project_id, snapshot_id);

CREATE INDEX IF NOT EXISTS recording_quality_reports_recording_report_idx
ON ingest.recording_quality_reports (
    organization_id, project_id, region_code, recording_id, report_id
);

CREATE INDEX IF NOT EXISTS annotation_reviews_task_created_idx
ON annotation.annotation_reviews (task_id, created_at DESC, review_id DESC);

CREATE INDEX IF NOT EXISTS robot_ingest_uploads_continuous_recording_idx
ON ingest.robot_ingest_uploads (
    organization_id,
    project_id,
    region_code,
    (upload_document #>> '{manifest,format_metadata,recording_id}')
)
WHERE capture_mode = 'CONTINUOUS';

CREATE INDEX IF NOT EXISTS episode_delivery_jobs_status_created_idx
ON episode_store.delivery_jobs (
    organization_id, project_id, status, created_at DESC, job_id DESC
);
