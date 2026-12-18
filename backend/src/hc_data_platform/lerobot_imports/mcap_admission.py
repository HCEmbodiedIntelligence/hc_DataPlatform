"""Serialize admission by original MCAP bytes before producing local derivatives."""

from hc_data_platform.continuous_recordings.content_duplicates import (
    acquire_original_mcap_lock,
    find_active_original_mcap_recording,
)

from .mcap_reference import materialize, read_receipt, require_version


def verified_original(storage, entry, checkpoint):
    if entry.get("verification_key"):
        sha = read_receipt(storage, entry)
        if sha:
            if entry.get("sha256") not in (None, sha):
                raise ValueError("MCAP object differs from its verified SHA-256")
            require_version(storage, entry["object_key"], entry["size"], entry["source_etag"])
            return {**entry, "sha256": sha}
    return materialize(storage, entry, None, checkpoint)


def existing_recording(lock, scope, raw_id, original, checkpoint):
    # The caller's outer transaction ends after recording registration commits on
    # its own connection. A concurrent uploader then sees that committed owner.
    acquire_original_mcap_lock(lock, scope, original["sha256"], checkpoint=checkpoint)
    owner = find_active_original_mcap_recording(
        lock,
        scope,
        original["sha256"],
        exclude_raw_member=(raw_id, original["path"]),
    )
    if owner:
        return owner
    # A failed preparation can own an original too. Keep its diagnostic and retry
    # on that submission without generating the same partial files elsewhere.
    failed = lock.execute(
        """SELECT processing_id FROM ingest.mcap_processing_files f
           WHERE (organization_id,project_id,region_code)=(%s,%s,%s)
             AND COALESCE(source_document->'projection'->>'sha256',
                          source_document->>'sha256')=%s
             AND status='FAILED' AND duplicate_of IS NULL
             AND (raw_source_id,source_path)<>(%s,%s)
             AND COALESCE(error,'') NOT LIKE 'MCAP_DUPLICATE_RECORDING:%%'
             AND NOT EXISTS (SELECT 1 FROM ingest.mcap_processing_files newer
                 WHERE (newer.organization_id,newer.project_id,newer.region_code,
                        newer.raw_source_id,newer.source_path) =
                       (f.organization_id,f.project_id,f.region_code,f.raw_source_id,f.source_path)
                   AND (newer.created_at,newer.processing_id)>(f.created_at,f.processing_id))
           ORDER BY created_at,processing_id LIMIT 1""",
        (*scope, original["sha256"], raw_id, original["path"]),
    ).fetchone()
    return "processing:" + failed[0] if failed else None
