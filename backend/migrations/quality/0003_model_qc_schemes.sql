-- Model QC scheme configurations per organization/project (reusable presets for P23 cleanup tasks).

CREATE SCHEMA IF NOT EXISTS quality;

CREATE TABLE IF NOT EXISTS quality.model_qc_schemes (
    organization_id text NOT NULL,
    project_id text NOT NULL,
    name text NOT NULL,
    revision integer NOT NULL DEFAULT 1 CHECK (revision >= 1),
    model_name text,
    instructions text NOT NULL DEFAULT '',
    prompt text NOT NULL DEFAULT '',
    enable_l1 boolean NOT NULL DEFAULT true,
    enable_l2 boolean NOT NULL DEFAULT true,
    enable_l3 boolean NOT NULL DEFAULT true,
    thresholds jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (organization_id, project_id, name)
);
