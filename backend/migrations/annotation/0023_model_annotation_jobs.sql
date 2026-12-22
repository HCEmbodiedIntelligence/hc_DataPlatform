CREATE TABLE IF NOT EXISTS annotation.model_annotation_jobs (
    job_id text PRIMARY KEY,
    organization_id text NOT NULL,
    project_id text NOT NULL,
    region_code text NOT NULL,
    created_at double precision NOT NULL,
    updated_at double precision NOT NULL,
    method text NOT NULL,
    guide_name text,
    guide_revision integer,
    guide_payload jsonb,
    tag_scheme text,
    scheme_tags jsonb,
    cancelled boolean NOT NULL DEFAULT false,
    auth_snapshot jsonb NOT NULL,
    items jsonb NOT NULL,
    CHECK (organization_id <> '' AND project_id <> '' AND region_code <> '')
);

CREATE INDEX IF NOT EXISTS model_annotation_jobs_scope_updated_idx
    ON annotation.model_annotation_jobs (organization_id, project_id, region_code, updated_at DESC);

SELECT core.apply_project_rls('annotation.model_annotation_jobs'::regclass);
