-- Support review-gated data deletion submissions on the annotation workflow.
ALTER TABLE annotation.annotation_submissions
    ADD COLUMN IF NOT EXISTS submission_kind text NOT NULL DEFAULT 'ANNOTATION'
    CHECK (submission_kind IN ('ANNOTATION', 'DELETE_DATA')),
    ADD COLUMN IF NOT EXISTS submission_reason text NOT NULL DEFAULT '';
