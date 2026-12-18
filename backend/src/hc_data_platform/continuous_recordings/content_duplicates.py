"""Gate MCAP admission on the verified original bytes across upload locations."""

from __future__ import annotations

from time import sleep

from hc_data_platform.lerobot_imports.mcap_original import ORIGINAL_PATH
from hc_data_platform.security.audit import canonical_hash

ORIGINAL_MCAP_LOCK_NAMESPACE = "original-mcap-content:"


def original_mcap_lock_key(scope: tuple[str, str, str], sha256: str) -> str:
    """Return the shared tenant+sha256 advisory-lock key used by all MCAP entry points."""
    return ORIGINAL_MCAP_LOCK_NAMESPACE + canonical_hash([*scope, sha256])


def acquire_original_mcap_lock(
    cursor,
    scope: tuple[str, str, str],
    sha256: str,
    *,
    checkpoint=None,
    poll_interval: float = 0.25,
) -> str:
    """Acquire the transaction-scoped advisory lock for original MCAP admission."""
    key = original_mcap_lock_key(scope, sha256)
    if checkpoint is None:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (key,))
        return key
    while not cursor.execute(
        "SELECT pg_try_advisory_xact_lock(hashtextextended(%s,0))", (key,)
    ).fetchone()[0]:
        checkpoint()
        sleep(poll_interval)
    return key


def find_active_original_mcap_recording(
    cursor,
    scope: tuple[str, str, str],
    sha256: str,
    *,
    exclude_recording_id: str | None = None,
    exclude_raw_member: tuple[str, str] | None = None,
    admitted_statuses_only: bool = False,
) -> str | None:
    """Look up the active non-superseded, non-duplicate recording owning these original bytes."""
    clauses = [
        "(a.organization_id,a.project_id,a.region_code)=(%s,%s,%s)",
        "a.status='COMMITTED' AND a.asset_path=%s AND a.expected_sha256=%s",
        "r.superseded_by_processing_id IS NULL",
        """NOT EXISTS (SELECT 1 FROM ingest.mcap_processing_files d
            WHERE (d.organization_id,d.project_id,d.region_code,d.recording_id)
                = (r.organization_id,r.project_id,r.region_code,r.recording_id)
              AND d.duplicate_of IS NOT NULL)""",
    ]
    params: list[object] = [*scope, ORIGINAL_PATH, sha256]
    if admitted_statuses_only:
        clauses.append("r.status IN ('READY_FOR_SLICING','SLICED')")
    if exclude_recording_id is not None:
        clauses.append("r.recording_id<>%s")
        # A new processing generation of the same Raw member is a replacement.
        clauses.append(
            """NOT EXISTS (
              SELECT 1 FROM ingest.mcap_processing_files prior
              JOIN ingest.mcap_processing_files current_file
                USING (organization_id,project_id,region_code,raw_source_id,source_path)
              WHERE (prior.organization_id,prior.project_id,prior.region_code,prior.recording_id)
                  = (r.organization_id,r.project_id,r.region_code,r.recording_id)
                AND current_file.recording_id=%s)"""
        )
        params.extend((exclude_recording_id, exclude_recording_id))
    if exclude_raw_member is not None:
        clauses.append(
            """NOT EXISTS (
              SELECT 1 FROM ingest.mcap_processing_files own
              WHERE (own.organization_id,own.project_id,own.region_code,own.recording_id)
                  = (r.organization_id,r.project_id,r.region_code,r.recording_id)
                AND own.raw_source_id=%s AND own.source_path=%s)"""
        )
        params.extend(exclude_raw_member)

    where_sql = "\n             AND ".join(clauses)
    row = cursor.execute(
        f"""SELECT r.recording_id
           FROM ingest.recording_upload_assets a
           JOIN ingest.continuous_recordings r
             ON (r.organization_id,r.project_id,r.region_code,r.recording_upload_id)
              = (a.organization_id,a.project_id,a.region_code,a.upload_id)
           WHERE {where_sql}
           ORDER BY (r.recording_document->'quality_summary'->>'status'='PASS') DESC NULLS LAST,
                    r.created_at,r.recording_id LIMIT 1""",
        tuple(params),
    ).fetchone()
    return row[0] if row else None


def check_original_mcap(cursor, recording, document):
    if recording.recording_upload_id is None:
        return
    scope = recording.scope
    tenant = (scope.organization_id, scope.project_id, scope.region_code)
    original = cursor.execute(
        """SELECT expected_sha256 FROM ingest.recording_upload_assets
           WHERE (organization_id,project_id,region_code,upload_id)=(%s,%s,%s,%s)
             AND asset_path=%s AND status='COMMITTED'""",
        (*tenant, recording.recording_upload_id, ORIGINAL_PATH),
    ).fetchone()
    if original is None:
        return

    sha256 = original[0]
    # Under READ COMMITTED the query after this lock sees the winner's verdict.
    # Hold it until the caller commits the quality report and recording status.
    acquire_original_mcap_lock(cursor, tenant, sha256)
    match_id = find_active_original_mcap_recording(
        cursor,
        tenant,
        sha256,
        exclude_recording_id=recording.recording_id,
        admitted_statuses_only=True,
    )
    if match_id:
        document["status"] = "REJECT"
        document["finding_codes"] = sorted({*document["finding_codes"], "MCAP_DUPLICATE_RECORDING"})
        document["duplicate_of_recording_id"] = match_id
        document["original_mcap_sha256"] = sha256
        document.pop("scan_fingerprint", None)
