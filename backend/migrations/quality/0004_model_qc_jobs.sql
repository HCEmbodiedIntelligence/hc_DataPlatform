-- Persist asynchronous model QC jobs, per-episode verdicts, and batch health reports.

CREATE SCHEMA IF NOT EXISTS quality;

CREATE TABLE IF NOT EXISTS quality.model_qc_jobs (
    job_id text PRIMARY KEY,
    organization_id text NOT NULL,
    project_id text NOT NULL,
    region_code text NOT NULL,
    status text NOT NULL CHECK (status IN ('queued', 'running', 'done', 'cancelled', 'failed')),
    created_at double precision NOT NULL,
    updated_at double precision NOT NULL,
    processed_episodes integer NOT NULL DEFAULT 0,
    total_episodes integer NOT NULL DEFAULT 0,
    error text,
    config_json jsonb NOT NULL,
    items_json jsonb NOT NULL DEFAULT '[]'::jsonb,
    report_json jsonb,
    CHECK (organization_id <> '' AND project_id <> '' AND region_code <> '')
);

CREATE INDEX IF NOT EXISTS model_qc_jobs_scope_created_idx
    ON quality.model_qc_jobs (organization_id, project_id, region_code, created_at DESC);
