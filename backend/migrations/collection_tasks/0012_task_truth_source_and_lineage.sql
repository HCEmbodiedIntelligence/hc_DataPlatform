-- P20 task truth source (structured ZH/EN model instructions, QC criteria,
-- SKU quotas, A-Recovery ratio, scene/calibration fingerprint) and DAgger lineage.

ALTER TABLE collection_tasks.collection_tasks
    ADD COLUMN IF NOT EXISTS model_instruction_zh text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS model_instruction_en text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS qc_criteria text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS parent_task_spec_id text;

DO $$
BEGIN
    ALTER TABLE collection_tasks.collection_tasks
        ADD CONSTRAINT collection_tasks_parent_not_self_check
        CHECK (
            parent_task_spec_id IS NULL
            OR (parent_task_spec_id <> '' AND parent_task_spec_id <> collection_task_id)
        );
EXCEPTION
    WHEN duplicate_object THEN NULL;
END
$$;

CREATE INDEX IF NOT EXISTS collection_tasks_parent_spec_idx
    ON collection_tasks.collection_tasks (organization_id, project_id, parent_task_spec_id)
    WHERE parent_task_spec_id IS NOT NULL;

ALTER TABLE collection_tasks.collection_tasks
    DROP CONSTRAINT IF EXISTS collection_tasks_target_positive_dimensions_check;

ALTER TABLE collection_tasks.collection_tasks
    ADD CONSTRAINT collection_tasks_target_positive_dimensions_check
    CHECK (
        target_json IS NULL
        OR (
            jsonb_typeof(target_json) = 'object'
            AND (
                NOT (target_json ? 'package_count')
                OR jsonb_typeof(target_json -> 'package_count') = 'null'
                OR (
                    jsonb_typeof(target_json -> 'package_count') = 'number'
                    AND (target_json ->> 'package_count')::numeric > 0
                )
            )
            AND (
                NOT (target_json ? 'duration_seconds')
                OR jsonb_typeof(target_json -> 'duration_seconds') = 'null'
                OR (
                    jsonb_typeof(target_json -> 'duration_seconds') = 'number'
                    AND (target_json ->> 'duration_seconds')::numeric > 0
                )
            )
            AND (
                NOT (target_json ? 'a_recovery_target_ratio')
                OR jsonb_typeof(target_json -> 'a_recovery_target_ratio') = 'null'
                OR (
                    jsonb_typeof(target_json -> 'a_recovery_target_ratio') = 'number'
                    AND (target_json ->> 'a_recovery_target_ratio')::numeric BETWEEN 0 AND 1
                )
            )
            AND (
                NOT (target_json ? 'sku_quotas')
                OR jsonb_typeof(target_json -> 'sku_quotas') = 'null'
                OR jsonb_typeof(target_json -> 'sku_quotas') = 'array'
            )
            AND (
                (
                    target_json ? 'package_count'
                    AND jsonb_typeof(target_json -> 'package_count') = 'number'
                    AND (target_json ->> 'package_count')::numeric > 0
                )
                OR (
                    target_json ? 'duration_seconds'
                    AND jsonb_typeof(target_json -> 'duration_seconds') = 'number'
                    AND (target_json ->> 'duration_seconds')::numeric > 0
                )
                OR (
                    target_json ? 'sku_quotas'
                    AND jsonb_typeof(target_json -> 'sku_quotas') = 'array'
                    AND jsonb_array_length(target_json -> 'sku_quotas') > 0
                )
                OR (
                    target_json ? 'a_recovery_target_ratio'
                    AND jsonb_typeof(target_json -> 'a_recovery_target_ratio') = 'number'
                )
                OR (
                    target_json ? 'scene_fingerprint'
                    AND jsonb_typeof(target_json -> 'scene_fingerprint') = 'string'
                    AND btrim(target_json ->> 'scene_fingerprint') <> ''
                )
            )
        )
    );
