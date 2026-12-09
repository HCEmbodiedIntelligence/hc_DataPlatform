-- Wave 5: remaining hot query indexes and redundant index cleanup.
SET LOCAL lock_timeout = '5s';

CREATE INDEX IF NOT EXISTS qc_retired_versions_recording_report_idx
    ON episode_store.qc_retired_versions (
        organization_id,
        project_id,
        region_code,
        recording_id,
        report_id
    );

CREATE INDEX IF NOT EXISTS upload_batch_members_upload_lookup_idx
    ON ingest.upload_batch_members (
        organization_id,
        project_id,
        region_code,
        upload_id
    )
    INCLUDE (batch_key);

CREATE INDEX IF NOT EXISTS media_previews_ready_object_key_idx
    ON episode_store.media_previews (
        organization_id,
        project_id,
        region_code,
        (receipt ->> 'object_key')
    )
    INCLUDE (data_version_id, updated_at)
    WHERE status = 'READY' AND (receipt ->> 'object_key') IS NOT NULL;

CREATE INDEX IF NOT EXISTS mcap_processing_files_source_run_idx
    ON ingest.mcap_processing_files (
        organization_id,
        project_id,
        region_code,
        raw_source_id,
        source_path,
        created_at DESC,
        processing_id
    )
    INCLUDE (recording_id, error, duplicate_of);

CREATE INDEX IF NOT EXISTS mcap_processing_files_duplicate_of_idx
    ON ingest.mcap_processing_files (
        organization_id,
        project_id,
        region_code,
        duplicate_of
    )
    WHERE duplicate_of IS NOT NULL;

DROP INDEX IF EXISTS storage.storage_inventory_facts_project_role_idx;
DROP INDEX IF EXISTS ingest.recording_quality_reports_recording_report_idx;
