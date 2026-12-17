-- Allow refreshing derived (non-source_reused) READY preview receipts when an expired
-- derivative is deterministically rebuilt under the exact same preview contract.
CREATE OR REPLACE FUNCTION episode_store.immutable_ready_preview() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' AND collection_tasks.purge_permitted(TG_TABLE_SCHEMA||'.'||TG_TABLE_NAME,to_jsonb(OLD)) THEN
        RETURN OLD;
    END IF;
    IF OLD.status = 'READY' THEN
        IF TG_OP = 'UPDATE'
           AND NEW.status = 'READY'
           AND (NEW.organization_id, NEW.project_id, NEW.region_code, NEW.dataset_id, NEW.episode_id,
                NEW.data_version_id, NEW.feature, NEW.profile_id, NEW.source_hash, NEW.failure_code)
               IS NOT DISTINCT FROM
               (OLD.organization_id, OLD.project_id, OLD.region_code, OLD.dataset_id, OLD.episode_id,
                OLD.data_version_id, OLD.feature, OLD.profile_id, OLD.source_hash, OLD.failure_code)
           AND (NEW.receipt - 'object_key' - 'file')
               IS NOT DISTINCT FROM
               (OLD.receipt - 'object_key' - 'file')
           AND NEW.receipt->'file'->>'media_type'
               IS NOT DISTINCT FROM
               OLD.receipt->'file'->>'media_type'
           AND COALESCE((OLD.receipt->>'source_reused')::boolean, false) = false
        THEN
            RETURN NEW;
        END IF;
        IF TG_OP = 'DELETE' OR NEW IS DISTINCT FROM OLD THEN
            RAISE EXCEPTION 'ready Episode preview is immutable';
        END IF;
    END IF;
    RETURN NEW;
END $$;
