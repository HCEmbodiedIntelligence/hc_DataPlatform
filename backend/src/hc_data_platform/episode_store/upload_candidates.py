"""Export candidates from the exact ingested version and its upload submission."""

from collections.abc import Sequence
from datetime import datetime
from typing import Annotated, Literal

from pydantic import AwareDatetime, Field

from hc_data_platform.continuous_recordings.current_qc import CURRENT_EPISODE_QC
from hc_data_platform.continuous_recordings.presentation import (
    decoded_source_name,
    duration_seconds_from_ns,
    readable_source_display_name,
)

from .models import DataVersionRef, FrozenModel


# "unannotated" is the original wire value used by previously loaded clients.
UploadExportStage = Literal["qc_passed", "annotated", "dataset", "unannotated"]


class UploadExportFilter(FrozenModel):
    stage: UploadExportStage
    uploaded_from: AwareDatetime | None = Field(default=None, exclude_if=lambda v: v is None)
    uploaded_before: AwareDatetime | None = Field(default=None, exclude_if=lambda v: v is None)
    batch_number: int | None = Field(None, ge=1)
    batch_numbers: tuple[Annotated[int, Field(ge=1)], ...] = Field(default=(), exclude_if=lambda v: not v)
    all_batches: bool = Field(default=False, exclude_if=lambda v: not v)


class ExportUploadBatch(FrozenModel):
    batch_number: int
    channel: Literal["web", "oss", "historical"]
    created_at: datetime


def upload_batches(repository, scope, before, limit):
    with repository.transaction() as cursor:
        cursor.execute(
            """SELECT batch_number,channel,created_at FROM ingest.upload_batches
            WHERE (organization_id,project_id,region_code)=(%s,%s,%s)
              AND (%s::bigint IS NULL OR batch_number<%s)
            ORDER BY batch_number DESC LIMIT %s""",
            (*scope, before, before, limit),
        )
        return [
            ExportUploadBatch(batch_number=n, channel=c, created_at=t)
            for n, c, t in cursor.fetchall()
        ]


class UploadCandidate(FrozenModel):
    data: DataVersionRef
    batch_numbers: tuple[int, ...]
    source_file_name: str | None = None
    source_display_name: str | None = None
    task_name: str | None = None
    duration_sec: float | None = None


def resolve_candidate_metadata(
    cursor, scope: tuple[str, str, str], data_version_ids: Sequence[str]
) -> dict[str, dict[str, object]]:
    """Look up readable names, task name, and duration for committed data versions."""
    if not data_version_ids:
        return {}
    cursor.execute(
        """SELECT DISTINCT ON (v.data_version_id)
                  v.data_version_id,
                  COALESCE(m.source_path, source.asset_path) AS source_path,
                  src.storage_prefix,
                  COALESCE(ct.name, ds.name) AS task_name,
                  COALESCE(
                      r.duration_ns,
                      NULLIF(rev.revision_document->>'duration_ns', '')::bigint
                  ) AS duration_ns,
                  r.capture_started_at,
                  r.capture_ended_at
           FROM episode_store.versions v
           LEFT JOIN LATERAL (
               SELECT p.recording_id, p.updated_at
               FROM ingest.recording_episode_processing p
               WHERE (p.organization_id, p.project_id, p.region_code)
                   = (v.organization_id, v.project_id, v.region_code)
                 AND p.status = 'READY'
                 AND p.data_ref->>'data_version_id' = v.data_version_id
               ORDER BY p.updated_at DESC, p.episode_id DESC
               LIMIT 1
           ) p ON true
           LEFT JOIN ingest.continuous_recordings r
             ON (r.organization_id, r.project_id, r.region_code, r.recording_id)
              = (v.organization_id, v.project_id, v.region_code, p.recording_id)
           LEFT JOIN LATERAL (
               SELECT m.source_path, m.raw_source_id
               FROM ingest.mcap_processing_files m
               WHERE (m.organization_id, m.project_id, m.region_code, m.recording_id)
                   = (r.organization_id, r.project_id, r.region_code, r.recording_id)
               ORDER BY m.created_at DESC, m.processing_id DESC
               LIMIT 1
           ) m ON true
           LEFT JOIN ingest.raw_sources src
             ON (src.organization_id, src.project_id, src.region_code, src.raw_source_id)
              = (v.organization_id, v.project_id, v.region_code, m.raw_source_id)
           LEFT JOIN LATERAL (
               SELECT a.asset_path
               FROM ingest.recording_upload_assets a
               WHERE (a.organization_id, a.project_id, a.region_code, a.upload_id)
                   = (r.organization_id, r.project_id, r.region_code, r.recording_upload_id)
                 AND lower(a.asset_path) LIKE '%%.mcap'
               ORDER BY (a.asset_path LIKE 'source/original/%%') DESC, a.asset_path
               LIMIT 1
           ) source ON true
           LEFT JOIN LATERAL (
               SELECT rev.revision_document
               FROM dataset_registry.dataset_version_episode_revisions rev
               WHERE (rev.organization_id, rev.project_id, rev.region_code, rev.dataset_id, rev.episode_id)
                   = (v.organization_id, v.project_id, v.region_code, v.dataset_id, v.episode_id)
               ORDER BY rev.revision_id DESC
               LIMIT 1
           ) rev ON true
           LEFT JOIN collection_tasks.collection_tasks ct
             ON (ct.organization_id, ct.project_id, ct.collection_task_id)
              = (v.organization_id, v.project_id, COALESCE(r.collection_task_id, v.input_document->>'task_id'))
           LEFT JOIN dataset_registry.datasets ds
             ON (ds.organization_id, ds.project_id, ds.region_code, ds.dataset_id)
              = (v.organization_id, v.project_id, v.region_code, v.dataset_id)
           WHERE (v.organization_id, v.project_id, v.region_code) = (%s, %s, %s)
             AND v.data_version_id = ANY(%s)
           ORDER BY v.data_version_id""",
        (*scope, list(data_version_ids)),
    )
    resolved: dict[str, dict[str, object]] = {}
    for row in cursor.fetchall():
        (
            data_version_id,
            source_path,
            storage_prefix,
            task_name,
            duration_ns,
            started_at,
            ended_at,
        ) = row
        resolved[data_version_id] = {
            "source_file_name": decoded_source_name(source_path),
            "source_display_name": readable_source_display_name(
                source_path,
                storage_prefix=storage_prefix,
                capture_started_at=started_at,
            ),
            "task_name": task_name,
            "duration_sec": duration_seconds_from_ns(
                duration_ns, started_at=started_at, ended_at=ended_at
            ),
        }
    return resolved


def resolve_source_file_names(
    cursor, scope: tuple[str, str, str], data_version_ids: Sequence[str]
) -> dict[str, str]:
    """Look up original uploaded filenames for committed data versions in a scope."""
    if not data_version_ids:
        return {}
    cursor.execute(
        """SELECT DISTINCT ON (p.data_ref->>'data_version_id')
                  p.data_ref->>'data_version_id' AS data_version_id,
                  COALESCE(m.source_path, source.asset_path) AS source_path
           FROM ingest.recording_episode_processing p
           JOIN ingest.continuous_recordings r
             USING (organization_id, project_id, region_code, recording_id)
           LEFT JOIN LATERAL (
               SELECT m.source_path
               FROM ingest.mcap_processing_files m
               WHERE (m.organization_id, m.project_id, m.region_code, m.recording_id)
                   = (r.organization_id, r.project_id, r.region_code, r.recording_id)
               ORDER BY m.created_at DESC, m.processing_id DESC
               LIMIT 1
           ) m ON true
           LEFT JOIN LATERAL (
               SELECT a.asset_path
               FROM ingest.recording_upload_assets a
               WHERE (a.organization_id, a.project_id, a.region_code, a.upload_id)
                   = (r.organization_id, r.project_id, r.region_code, r.recording_upload_id)
                 AND lower(a.asset_path) LIKE '%%.mcap'
               ORDER BY (a.asset_path LIKE 'source/original/%%') DESC, a.asset_path
               LIMIT 1
           ) source ON true
           WHERE (p.organization_id, p.project_id, p.region_code) = (%s, %s, %s)
             AND p.status = 'READY'
             AND p.data_ref->>'data_version_id' = ANY(%s)
           ORDER BY p.data_ref->>'data_version_id', p.updated_at DESC, p.episode_id DESC""",
        (*scope, list(data_version_ids)),
    )
    resolved: dict[str, str] = {}
    for data_version_id, source_path in cursor.fetchall():
        name = decoded_source_name(source_path)
        if name:
            resolved[data_version_id] = name
    return resolved


class UploadCandidatePage(FrozenModel):
    items: tuple[UploadCandidate, ...]
    next_after: str | None
    total: int


_SCOPE_PARAMS = ("%(org)s", "%(project)s", "%(region)s")


# recording_episode_processing and raw_source_episodes bind admission to a fixed data_ref.
# Formal single-rollout uploads can instead have their exact package receipt on the workflow.

def _admitted_uploads(scope: tuple[str, str, str], *, latest_only: bool = False) -> str:
    rec_extra = (
        """,
           CASE WHEN m.raw_source_id IS NOT NULL
                THEN concat_ws('|', 'mcap', m.raw_source_id, coalesce(m.source_path, ''),
                               p.episode_id, p.data_ref->'identity'->>'dataset_id')
                ELSE concat_ws('|', 'dv', p.data_ref->>'data_version_id')
           END AS dedup_key,
           coalesce(m.created_at, p.updated_at) AS dedup_ts,
           coalesce(m.processing_id, p.recording_id) AS dedup_tie"""
        if latest_only
        else ""
    )
    rec_filter = "\n      AND r.superseded_by_processing_id IS NULL" if latest_only else ""
    raw_extra = (
        """,
           concat_ws('|', 'dv', coalesce(e.data_ref, w.result#>'{{derived,data}}')->>'data_version_id') AS dedup_key,
           e.updated_at AS dedup_ts,
           e.episode_id AS dedup_tie"""
        if latest_only
        else ""
    )
    return f"""
WITH admitted AS (
    SELECT p.data_ref, coalesce(src.upload_id, r.upload_session_id::text,
           r.recording_upload_id::text) AS upload_id, q.status AS qc{rec_extra}
    FROM ingest.recording_episode_processing p
    JOIN ingest.continuous_recordings r USING (organization_id,project_id,region_code,recording_id)
    LEFT JOIN ingest.mcap_processing_files m USING (organization_id,project_id,region_code,recording_id)
    LEFT JOIN ingest.raw_sources src ON (src.organization_id,src.project_id,src.region_code,src.raw_source_id)
        = (m.organization_id,m.project_id,m.region_code,m.raw_source_id)
    LEFT JOIN {CURRENT_EPISODE_QC} q ON true
    WHERE (p.organization_id,p.project_id,p.region_code)=({','.join(scope)})
      AND p.status='READY' AND p.data_ref IS NOT NULL{rec_filter}
    UNION ALL
    SELECT coalesce(e.data_ref, w.result#>'{{derived,data}}'), src.upload_id,
           CASE WHEN qc.source_sha256=v.input_document->>'source_sha256' THEN qc.status
                WHEN qc.rollout_id IS NULL AND e.qc_report_id IS NOT NULL THEN e.quality_status END{raw_extra}
    FROM ingest.raw_source_episodes e
    JOIN ingest.raw_sources src USING (organization_id,project_id,region_code,raw_source_id)
    LEFT JOIN ingest.raw_ingest_jobs j USING (organization_id,project_id,region_code,raw_source_id)
    LEFT JOIN workflow.jobs w ON e.data_ref IS NULL AND w.organization_id=j.organization_id
        AND w.project_id=j.project_id AND w.workflow_id=j.workflow_id AND w.status='SUCCEEDED'
        AND w.resource_id=e.episode_id
    JOIN episode_store.versions v ON (v.organization_id,v.project_id,v.region_code,v.data_version_id)
        =(e.organization_id,e.project_id,e.region_code,
          coalesce(e.data_ref,w.result#>'{{derived,data}}')->>'data_version_id')
    LEFT JOIN quality_rollout_summaries qc ON (qc.organization_id,qc.project_id,qc.region_code,qc.rollout_id)
        =(e.organization_id,e.project_id,e.region_code,e.episode_id)
    WHERE (e.organization_id,e.project_id,e.region_code)=({','.join(scope)})
      AND src.raw_status='COMMITTED' AND (e.status='READY' OR
          (e.status<>'DISCARDED' AND e.data_ref IS NULL AND w.result#>'{{derived,data}}'=v.receipt_document->'data'))
)
"""


def admitted_upload_batches(scope: tuple[str, str, str] = _SCOPE_PARAMS) -> str:
    """Exact admitted Episode versions and their distinct upload submissions."""
    return _admitted_uploads(scope) + f"""
, batch_rows AS (
    SELECT DISTINCT a.data_ref, b.batch_number, b.created_at
    FROM admitted a JOIN ingest.upload_batch_members m
        ON (m.organization_id,m.project_id,m.region_code,m.upload_id)
         = ({','.join(scope)},a.upload_id)
    JOIN ingest.upload_batches b USING (organization_id,project_id,region_code,batch_key)
), uploads AS (
    SELECT data_ref, max(created_at) AS uploaded_at,
           jsonb_agg(jsonb_build_object('batch_number',batch_number,'uploaded_at',created_at)
                     ORDER BY created_at DESC,batch_number DESC) AS upload_batches
    FROM batch_rows GROUP BY data_ref
)
"""


ADMITTED_UPLOADS = _admitted_uploads(_SCOPE_PARAMS)
ADMISSIONS = _admitted_uploads(_SCOPE_PARAMS, latest_only=True) + """
, eligible AS (
    SELECT v.data_version_id, a.data_ref,
           a.upload_id, a.dedup_key, a.dedup_ts, a.dedup_tie
    FROM admitted a JOIN episode_store.versions v
        ON (v.organization_id,v.project_id,v.region_code)=(%(org)s,%(project)s,%(region)s)
        AND v.data_version_id=a.data_ref->>'data_version_id'
        AND v.status='COMMITTED' AND v.receipt_document->'data'=a.data_ref
    JOIN episode_store.bindings bind USING (organization_id,project_id,region_code,dataset_id,episode_id)
    WHERE bind.current_data_version_id=v.data_version_id
      AND EXISTS (SELECT FROM episode_store.collection_publications pub
          WHERE (pub.organization_id,pub.project_id,pub.region_code,pub.dataset_id,pub.data_version_id)
               =(v.organization_id,v.project_id,v.region_code,v.dataset_id,v.data_version_id))
      AND NOT EXISTS (SELECT FROM episode_store.qc_retired_versions retired
          WHERE (retired.organization_id,retired.project_id,retired.region_code,retired.data_version_id)
               =(v.organization_id,v.project_id,v.region_code,v.data_version_id))
      AND (%(datasets)s::text[] IS NULL OR v.dataset_id=ANY(%(datasets)s))
      AND (%(tasks)s::text[] IS NULL OR v.input_document->>'task_id'=ANY(%(tasks)s))
      AND (%(ids)s::text[] IS NULL OR v.data_version_id=ANY(%(ids)s))
      AND (%(stage)s NOT IN ('qc_passed', 'unannotated') OR a.qc='PASS')
      AND (%(stage)s<>'annotated' OR EXISTS (
          SELECT FROM annotation.annotation_tasks t
          WHERE (t.organization_id,t.project_id,t.region_code,t.dataset_id)
               =(v.organization_id,v.project_id,v.region_code,v.dataset_id)
            AND t.data_ref=a.data_ref AND t.status='APPROVED'
            AND t.approved_revision=t.current_revision AND t.approved_review_id IS NOT NULL))
), filtered_raw AS (
    SELECT e.data_version_id,e.data_ref,
           coalesce(array_agg(DISTINCT b.batch_number ORDER BY b.batch_number)
                    FILTER (WHERE b.batch_number IS NOT NULL), ARRAY[]::bigint[]) AS batches,
           coalesce(max(b.batch_number), 0)::bigint AS latest_batch,
           max(e.dedup_key) AS dedup_key,
           max(e.dedup_ts) AS dedup_ts,
           max(e.dedup_tie) AS dedup_tie
    FROM eligible e LEFT JOIN ingest.upload_batch_members m
      ON (m.organization_id,m.project_id,m.region_code,m.upload_id)
         =(%(org)s,%(project)s,%(region)s,e.upload_id)
    LEFT JOIN ingest.upload_batches b USING (organization_id,project_id,region_code,batch_key)
    WHERE (%(uploaded_from)s::timestamptz IS NULL OR b.created_at >= %(uploaded_from)s)
      AND (%(uploaded_before)s::timestamptz IS NULL OR b.created_at < %(uploaded_before)s)
    GROUP BY e.data_version_id,e.data_ref
    HAVING (%(batch_list)s::bigint[] IS NULL OR bool_or(b.batch_number=ANY(%(batch_list)s)))
       AND (NOT %(all_batches)s OR count(b.batch_number)>0)
), filtered AS (
    SELECT DISTINCT ON (dedup_key)
           data_version_id, data_ref, batches, latest_batch
    FROM filtered_raw
    ORDER BY dedup_key, dedup_ts DESC NULLS LAST, dedup_tie DESC NULLS LAST, data_version_id DESC
)
"""


def _parse_candidate_cursor(after: str | None) -> tuple[int | None, str | None]:
    """Parse a composite 'latest_batch:data_version_id' cursor or legacy bare ID."""
    if after is None:
        return None, None
    if ":" in after:
        batch_part, version_id = after.split(":", 1)
        if batch_part.isdigit() and version_id:
            return int(batch_part), version_id
    return None, after


def candidates(
    repository, scope, selection, *, datasets=(), tasks=(), ids=None, after=None, limit=25
):
    after_batch, after_id = _parse_candidate_cursor(after)
    args = dict(
        org=scope[0],
        project=scope[1],
        region=scope[2],
        stage=selection.stage,
        uploaded_from=selection.uploaded_from,
        uploaded_before=selection.uploaded_before,
        batch_list=list(selection.batch_numbers) or ([selection.batch_number] if selection.batch_number else None),
        all_batches=selection.all_batches,
        datasets=list(datasets) or None,
        tasks=list(tasks) or None,
        ids=ids,
        after_batch=after_batch,
        after_id=after_id,
        limit=limit + 1,
    )
    with repository.transaction() as cursor:
        cursor.execute(
            ADMISSIONS
            + """
            SELECT (SELECT count(*) FROM filtered), page.data_ref, page.batches, page.latest_batch
            FROM (SELECT 1) anchor LEFT JOIN LATERAL (
                SELECT data_version_id, data_ref, batches, latest_batch FROM filtered
                WHERE (%(after_batch)s::bigint IS NULL AND %(after_id)s::text IS NULL)
                   OR (%(after_batch)s::bigint IS NOT NULL AND (latest_batch, data_version_id) < (%(after_batch)s, %(after_id)s))
                   OR (%(after_batch)s::bigint IS NULL AND %(after_id)s::text IS NOT NULL AND (latest_batch, data_version_id) < COALESCE(
                       (SELECT (f2.latest_batch, f2.data_version_id) FROM filtered f2 WHERE f2.data_version_id = %(after_id)s),
                       (0::bigint, %(after_id)s)
                   ))
                ORDER BY latest_batch DESC, data_version_id DESC
                LIMIT %(limit)s
            ) page ON true
            ORDER BY page.latest_batch DESC NULLS LAST, page.data_ref->>'data_version_id' DESC NULLS LAST""",
            args,
        )
        rows = cursor.fetchall()
        version_ids = [ref["data_version_id"] for _, ref, _, _ in rows[:limit] if ref is not None]
        metadata = resolve_candidate_metadata(cursor, scope, version_ids)
    items = tuple(
        UploadCandidate(
            data=ref,
            batch_numbers=batches,
            source_file_name=metadata.get(ref["data_version_id"], {}).get("source_file_name"),
            source_display_name=metadata.get(ref["data_version_id"], {}).get("source_display_name"),
            task_name=metadata.get(ref["data_version_id"], {}).get("task_name"),
            duration_sec=metadata.get(ref["data_version_id"], {}).get("duration_sec"),
        )
        for _, ref, batches, _ in rows[:limit]
        if ref is not None
    )
    next_after = (
        f"{rows[limit - 1][3]}:{rows[limit - 1][1]['data_version_id']}"
        if len(rows) > limit and rows[limit - 1][1] is not None
        else None
    )
    return UploadCandidatePage(
        total=rows[0][0],
        items=items,
        next_after=next_after,
    )
