ALTER TABLE collection_tasks.collection_tasks
    ADD COLUMN IF NOT EXISTS governance_json jsonb;

DO $$
BEGIN
    ALTER TABLE collection_tasks.collection_tasks
        ADD CONSTRAINT collection_tasks_governance_object
        CHECK (governance_json IS NULL OR jsonb_typeof(governance_json) = 'object');
EXCEPTION
    WHEN duplicate_object THEN NULL;
END
$$;

DO $$
BEGIN
    IF to_regclass('episode_store.data_reviews') IS NOT NULL THEN
        CREATE INDEX IF NOT EXISTS episode_store_data_reviews_dataset_latest_idx
            ON episode_store.data_reviews (
                organization_id,
                project_id,
                region_code,
                dataset_id,
                episode_id,
                sequence DESC
            );
    END IF;
END
$$;
