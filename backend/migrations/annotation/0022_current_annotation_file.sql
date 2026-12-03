-- The latest file is mutable. Only an explicitly frozen revision needs its own object.
ALTER TABLE annotation.revision_files ADD COLUMN current_object_key text;
ALTER TABLE annotation.revision_files DROP CONSTRAINT revision_files_check2;
ALTER TABLE annotation.revision_files ADD CONSTRAINT revision_files_ready_receipt
    CHECK (status <> 'READY' OR (content_sha256 IS NOT NULL AND size_bytes IS NOT NULL));
CREATE UNIQUE INDEX revision_files_one_current_object ON annotation.revision_files (task_id)
    WHERE current_object_key IS NOT NULL;
