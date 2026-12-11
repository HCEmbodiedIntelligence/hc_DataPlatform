-- Allow explicit user discard of failed MCAP preparations without mutating Raw receipts.
ALTER TABLE ingest.mcap_processing_files
    DROP CONSTRAINT IF EXISTS mcap_processing_files_status_check;
ALTER TABLE ingest.mcap_processing_files
    ADD CONSTRAINT mcap_processing_files_status_check
    CHECK (status IN ('PENDING', 'RUNNING', 'READY', 'FAILED', 'DISCARDED'));
ALTER TABLE ingest.mcap_processing_files
    ADD COLUMN IF NOT EXISTS discarded_at timestamptz,
    ADD COLUMN IF NOT EXISTS discarded_by text;

ALTER TABLE ingest.raw_sources
    DROP CONSTRAINT IF EXISTS raw_sources_processing_status_check;
ALTER TABLE ingest.raw_sources
    ADD CONSTRAINT raw_sources_processing_status_check
    CHECK (processing_status IN (
        'NOT_REQUESTED', 'PENDING', 'DISCOVERING_EPISODES',
        'PROCESSING', 'READY', 'PARTIALLY_FAILED', 'FAILED', 'DISCARDED'
    ));

ALTER TABLE ingest.raw_ingest_jobs
    DROP CONSTRAINT IF EXISTS raw_ingest_jobs_status_check;
ALTER TABLE ingest.raw_ingest_jobs
    ADD CONSTRAINT raw_ingest_jobs_status_check
    CHECK (status IN (
        'PENDING', 'RUNNING', 'SUCCEEDED', 'PARTIALLY_FAILED',
        'FAILED', 'CANCELLED', 'DISCARDED'
    ));
