ALTER TABLE episode_store.delivery_jobs
    ADD COLUMN IF NOT EXISTS oss_exports jsonb NOT NULL DEFAULT '[]'::jsonb;
