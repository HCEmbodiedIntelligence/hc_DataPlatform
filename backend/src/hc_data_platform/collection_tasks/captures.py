"""Read projection of robot/web uploads, receipt, recording QC and admission.

Count an upload once, and count Episodes separately. Never treat receipt or a
successful recording preparation as training-data admission.
"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class CaptureProgress(BaseModel):
    model_config = ConfigDict(extra="forbid")
    upload_id: str
    capture_mode: str
    rollout_id: str
    data_package_id: str
    collection_task_id: str
    robot_id: str
    dataset_id: str
    recording_id: str | None = None
    source_import_id: str | None = None
    source_path: str | None = None
    canonical_episode_id: str | None = None
    upload_state: str
    stage: Literal[
        "UPLOADING",
        "RECEIVED",
        "PREPARING",
        "PENDING_QC",
        "QC_RUNNING",
        "QC_FAILED",
        "AWAITING_SLICE",
        "PROCESSING",
        "READY",
        "BLOCKED",
        "FAILED",
        "CANCELLED",
        "DISCARDED",
    ]
    received: bool
    duration_seconds: float | None = None
    episode_count: int = Field(ge=0)
    ready_episode_count: int = Field(ge=0)
    failed_episode_count: int = Field(ge=0)
    blocked_episode_count: int = Field(default=0, ge=0)
    qc_outcome: Literal["PASS", "RISK", "REJECT"] | None = None
    error_code: str | None = None
    created_at: datetime
    received_at: datetime | None = None


class CaptureCounts(BaseModel):
    upload_count: int = 0
    received_count: int = 0
    awaiting_slice_count: int = 0
    processing_count: int = 0
    failed_count: int = 0
    blocked_count: int = 0
    episode_count: int = 0
    ready_episode_count: int = 0
    failed_episode_count: int = 0


class CaptureProgressPage(BaseModel):
    items: tuple[CaptureProgress, ...]
    total: int
    counts: CaptureCounts


def capture_counts(items):
    unique = [
        item for item in items
        if not item.canonical_episode_id and item.error_code != "MCAP_DUPLICATE_RECORDING"
    ]
    return CaptureCounts(
        upload_count=len({item.upload_id for item in items}),
        received_count=len({item.upload_id for item in unique if item.received}),
        awaiting_slice_count=sum(item.stage == "AWAITING_SLICE" for item in unique),
        processing_count=sum(
            item.stage in {"RECEIVED", "PREPARING", "PENDING_QC", "QC_RUNNING", "PROCESSING"}
            for item in unique
        ),
        failed_count=sum(item.stage in {"FAILED", "QC_FAILED"} for item in unique),
        blocked_count=sum(item.stage == "BLOCKED" for item in unique),
        episode_count=sum(item.episode_count for item in unique),
        ready_episode_count=sum(item.ready_episode_count for item in unique),
        failed_episode_count=sum(item.failed_episode_count for item in unique),
    )


def read_captures(
    cursor,
    organization_id,
    project_id,
    region_code,
    task_id=None,
    *,
    task_ids=None,
    raw_source_ids=None,
):
    if task_ids is not None:
        scoped_task_ids: list[str] | None = list(dict.fromkeys(task_ids))
        if not scoped_task_ids:
            return ()
    elif task_id is not None:
        scoped_task_ids = [task_id]
    else:
        scoped_task_ids = None
    if raw_source_ids is not None:
        scoped_raw_source_ids: list[str] | None = list(dict.fromkeys(raw_source_ids))
        if not scoped_raw_source_ids:
            return ()
    else:
        scoped_raw_source_ids = None
    cursor.execute(
        """
        WITH scope AS NOT MATERIALIZED (
          SELECT %s::text AS organization_id, %s::text AS project_id,
                 %s::text AS region_code, %s::text[] AS task_ids,
                 %s::text[] AS raw_source_ids
        ), uploads AS MATERIALIZED (
          SELECT u.organization_id, u.project_id, u.region_code, u.upload_id,
                 u.collection_task_id, u.authenticated_robot_id, u.dataset_id,
                 u.state, u.committed_at, u.created_at,
                 u.manifest_recording_id, u.manifest_started_at,
                 u.manifest_ended_at, u.primary_asset_path,
                 u.capture_mode, u.collection_job_id, u.raw_source_id
          FROM ingest.robot_ingest_uploads u
          JOIN scope USING (organization_id, project_id, region_code)
          WHERE (scope.task_ids IS NULL OR u.collection_task_id = ANY(scope.task_ids))
            AND (scope.raw_source_ids IS NULL OR u.raw_source_id = ANY(scope.raw_source_ids))
          UNION ALL
          -- A native web import has a committed Raw receipt but no robot upload
          -- or legacy rollout object. Count that receipt once across its Episodes.
          SELECT s.organization_id, s.project_id, s.region_code, s.upload_id,
                 s.collection_task_id, s.robot_id, s.dataset_id,
                 s.raw_status, s.committed_at, s.created_at,
                 NULL::text AS manifest_recording_id,
                 NULL::text AS manifest_started_at,
                 NULL::text AS manifest_ended_at,
                 NULL::text AS primary_asset_path,
                 CASE WHEN s.source_format='MCAP' THEN 'CONTINUOUS'
                      ELSE 'PRESEGMENTED' END,
                 s.raw_source_id, s.raw_source_id
          FROM ingest.raw_sources s
          JOIN scope USING (organization_id, project_id, region_code)
          WHERE s.source_format IN ('LEROBOT_V3','MCAP') AND s.raw_status='COMMITTED'
            AND s.collection_task_id IS NOT NULL AND s.dataset_id IS NOT NULL
            AND s.robot_id IS NOT NULL
            AND (scope.task_ids IS NULL OR s.collection_task_id = ANY(scope.task_ids))
            AND (scope.raw_source_ids IS NULL OR s.raw_source_id = ANY(scope.raw_source_ids))
            AND NOT EXISTS (
              SELECT 1 FROM ingest.robot_ingest_uploads direct
              WHERE direct.organization_id=s.organization_id
                AND direct.project_id=s.project_id AND direct.region_code=s.region_code
                AND (direct.raw_source_id=s.raw_source_id OR direct.upload_id=s.upload_id)
            )
            AND NOT EXISTS (
              SELECT 1 FROM ingest.rollout_objects legacy
              WHERE legacy.organization_id=s.organization_id
                AND legacy.project_id=s.project_id AND legacy.region_code=s.region_code
                AND legacy.manifest_key=s.manifest_key
            )
        ), mcap_latest AS MATERIALIZED (
          SELECT DISTINCT ON (m.raw_source_id, m.source_path)
                 m.raw_source_id, m.processing_id, m.recording_id,
                 m.status, m.error_code, m.source_path, m.duplicate_of
          FROM ingest.mcap_processing_files m
          JOIN scope USING (organization_id, project_id, region_code)
          WHERE m.error IS DISTINCT FROM 'MCAP_REPROCESS_CANCELLED'
            AND m.raw_source_id IN (
              SELECT raw_source_id FROM uploads WHERE raw_source_id IS NOT NULL
            )
          ORDER BY m.raw_source_id, m.source_path, m.created_at DESC, m.processing_id
        ), matched_uploads AS MATERIALIZED (
          SELECT u.upload_id, u.collection_task_id, u.authenticated_robot_id, u.dataset_id,
                 u.state, u.committed_at, u.created_at,
                 u.manifest_started_at, u.manifest_ended_at, u.primary_asset_path,
                 u.capture_mode, u.raw_source_id,
                 m.processing_id AS m_processing_id, m.status AS m_status,
                 m.error_code AS m_error_code, m.source_path AS m_source_path,
                 j.status AS j_status, j.last_error_code AS j_last_error_code,
                 COALESCE(r_m.recording_id, r_u.recording_id) AS r_recording_id,
                 COALESCE(r_m.finalized_revision, r_u.finalized_revision) AS r_finalized_revision,
                 COALESCE(r_m.capture_started_at, r_u.capture_started_at) AS r_capture_started_at,
                 COALESCE(r_m.capture_ended_at, r_u.capture_ended_at) AS r_capture_ended_at,
                 COALESCE(r_m.status, r_u.status) AS r_status,
                 COALESCE(r_m.rollout_id, r_u.rollout_id) AS r_rollout_id,
                 COALESCE(r_m.data_package_id, r_u.data_package_id) AS r_data_package_id,
                 COALESCE(r_m.quality_status, r_u.quality_status) AS r_quality_status,
                 COALESCE(r_m.quality_error_code, r_u.quality_error_code) AS r_quality_error_code,
                 COALESCE(
                   r_m.quality_discarded_at, r_u.quality_discarded_at
                 ) AS r_quality_discarded_at
          FROM uploads u
          LEFT JOIN mcap_latest m ON m.raw_source_id=u.raw_source_id
          LEFT JOIN ingest.continuous_recordings r_m
            ON r_m.organization_id=u.organization_id AND r_m.project_id=u.project_id
           AND r_m.region_code=u.region_code
           AND m.recording_id IS NOT NULL AND r_m.recording_id=m.recording_id
          LEFT JOIN ingest.continuous_recordings r_u
            ON r_u.organization_id=u.organization_id AND r_u.project_id=u.project_id
           AND r_u.region_code=u.region_code
           AND m.processing_id IS NULL AND r_u.collection_job_id=u.collection_job_id
           AND r_u.recording_id=u.manifest_recording_id
          LEFT JOIN ingest.raw_ingest_jobs j
            ON j.organization_id=u.organization_id AND j.project_id=u.project_id
           AND j.region_code=u.region_code AND j.raw_source_id=u.raw_source_id
          WHERE m.duplicate_of IS NULL
        ), active_recordings AS MATERIALIZED (
          SELECT DISTINCT r_recording_id AS recording_id, r_finalized_revision AS revision
          FROM matched_uploads
          WHERE r_recording_id IS NOT NULL AND r_finalized_revision IS NOT NULL
        ), slice_processing AS MATERIALIZED (
          SELECT s.organization_id, s.project_id, s.region_code,
                 s.recording_id, s.revision, s.episode_id,
                 p.status AS p_status, p.qc_report_id, p.failure_code, p.event_id
          FROM active_recordings ar
          JOIN scope ON TRUE
          JOIN ingest.recording_episode_slices s
            ON s.organization_id=scope.organization_id AND s.project_id=scope.project_id
           AND s.region_code=scope.region_code AND s.recording_id=ar.recording_id
           AND s.revision=ar.revision
          LEFT JOIN ingest.recording_episode_processing p
            ON p.organization_id=s.organization_id AND p.project_id=s.project_id
           AND p.region_code=s.region_code AND p.recording_id=s.recording_id
           AND p.episode_id=s.episode_id AND p.finalized_revision=s.revision
        ), qc_rechecked AS MATERIALIZED (
          SELECT DISTINCT ON (sp.recording_id, sp.episode_id, sp.qc_report_id)
                 sp.recording_id, sp.episode_id, sp.qc_report_id, report.status
          FROM slice_processing sp
          JOIN ingest.recording_episode_qc_reports report
            ON (report.organization_id, report.project_id, report.region_code,
                report.recording_id, report.episode_id) =
               (sp.organization_id, sp.project_id, sp.region_code,
                sp.recording_id, sp.episode_id)
          WHERE sp.qc_report_id IS NOT NULL
            AND report.rechecked_report_id = sp.qc_report_id
          ORDER BY sp.recording_id, sp.episode_id, sp.qc_report_id,
                   report.created_at DESC, report.report_id DESC
        ), pending_outbox AS MATERIALIZED (
          SELECT d.event_id, d.last_error_code
          FROM core.outbox_events d
          JOIN scope USING (organization_id, project_id, region_code)
          WHERE d.published_at IS NULL
        ), recording_episodes AS MATERIALIZED (
          SELECT sp.recording_id, sp.revision,
                 jsonb_agg(
                   jsonb_build_object(
                     'status',
                     CASE WHEN dispatch.last_error_code IS NOT NULL THEN 'DISPATCH_BLOCKED'
                          ELSE COALESCE(sp.p_status, 'PENDING_QC') END,
                     'quality',
                     CASE WHEN sp.p_status='QC_FAILED'
                            OR COALESCE(qr.status, q_orig.status)='REJECT' THEN 'REJECT'
                          WHEN sp.qc_report_id IS NOT NULL
                            AND sp.p_status IN ('PENDING_ALIGNMENT','ALIGNING','READY','FAILED')
                            THEN 'PASS' END,
                     'error', COALESCE(sp.failure_code, dispatch.last_error_code)
                   )
                 ) AS items
          FROM slice_processing sp
          LEFT JOIN qc_rechecked qr
            ON qr.recording_id=sp.recording_id AND qr.episode_id=sp.episode_id
           AND qr.qc_report_id=sp.qc_report_id
          LEFT JOIN ingest.recording_episode_qc_reports q_orig
            ON sp.qc_report_id IS NOT NULL
           AND (q_orig.organization_id, q_orig.project_id, q_orig.region_code,
                q_orig.recording_id, q_orig.episode_id, q_orig.report_id) =
               (sp.organization_id, sp.project_id, sp.region_code,
                sp.recording_id, sp.episode_id, sp.qc_report_id)
          LEFT JOIN pending_outbox dispatch
            ON sp.p_status='PENDING_QC' AND dispatch.event_id=sp.event_id
          GROUP BY sp.recording_id, sp.revision
        ), active_raw_sources AS MATERIALIZED (
          SELECT DISTINCT raw_source_id, j_last_error_code
          FROM matched_uploads
          WHERE r_recording_id IS NULL AND raw_source_id IS NOT NULL
        ), raw_episodes AS MATERIALIZED (
          SELECT e.raw_source_id,
                 jsonb_agg(
                   jsonb_build_object(
                     'status', e.status,
                     'quality', COALESCE(q.status, NULLIF(e.quality_status, 'PENDING')),
                     'error', ars.j_last_error_code
                   )
                 ) AS items
          FROM active_raw_sources ars
          JOIN scope ON TRUE
          JOIN ingest.raw_source_episodes e
            ON e.organization_id=scope.organization_id AND e.project_id=scope.project_id
           AND e.region_code=scope.region_code AND e.raw_source_id=ars.raw_source_id
          LEFT JOIN quality_rollout_summaries q
            ON q.organization_id=e.organization_id AND q.project_id=e.project_id
           AND q.region_code=e.region_code
           AND q.rollout_id=COALESCE(e.data_ref #>> '{identity,rollout_id}', e.episode_id)
          GROUP BY e.raw_source_id
        )
        SELECT mu.upload_id, mu.collection_task_id, mu.authenticated_robot_id, mu.dataset_id,
               mu.r_recording_id, mu.state, mu.committed_at, mu.created_at,
               COALESCE(mu.r_capture_started_at::text, mu.manifest_started_at),
               COALESCE(mu.r_capture_ended_at::text, mu.manifest_ended_at),
               mu.r_status, COALESCE(mu.m_status, mu.j_status),
               CASE WHEN mu.m_processing_id IS NOT NULL THEN mu.m_error_code
                    ELSE mu.j_last_error_code END,
               CASE WHEN mu.r_recording_id IS NOT NULL THEN COALESCE(re.items, '[]'::jsonb)
                    ELSE COALESCE(rwe.items, '[]'::jsonb) END,
               mu.capture_mode,
               COALESCE(mu.r_rollout_id, mu.m_processing_id, mu.upload_id),
               COALESCE(mu.r_data_package_id, mu.m_processing_id, mu.upload_id),
               mu.raw_source_id,
               COALESCE(mu.m_source_path, mu.primary_asset_path),
               CASE WHEN mu.r_quality_status IS NOT NULL
                    THEN jsonb_build_object('status', mu.r_quality_status) END,
               mu.r_quality_error_code,
               mu.r_quality_discarded_at
        FROM matched_uploads mu
        LEFT JOIN recording_episodes re
          ON re.recording_id=mu.r_recording_id AND re.revision=mu.r_finalized_revision
        LEFT JOIN raw_episodes rwe
          ON mu.r_recording_id IS NULL AND rwe.raw_source_id=mu.raw_source_id
        ORDER BY mu.created_at DESC, mu.upload_id
        """,
        (
            organization_id,
            project_id,
            region_code,
            scoped_task_ids,
            scoped_raw_source_ids,
        ),
    )
    items = tuple(capture_from_row(row) for row in cursor.fetchall())
    if scoped_raw_source_ids is not None:
        cursor.execute(
            """SELECT raw_source_id, canonical_episode_id FROM ingest.recording_source_links
               WHERE organization_id=%s AND project_id=%s AND region_code=%s
                 AND raw_source_id = ANY(%s)""",
            (organization_id, project_id, region_code, scoped_raw_source_ids),
        )
    else:
        cursor.execute(
            """SELECT raw_source_id, canonical_episode_id FROM ingest.recording_source_links
               WHERE organization_id=%s AND project_id=%s AND region_code=%s""",
            (organization_id, project_id, region_code),
        )
    links = dict(cursor.fetchall())
    return tuple(
        item.model_copy(
            update={
                "canonical_episode_id": links[item.source_import_id],
                "stage": "RECEIVED",
                "error_code": "RECORDING_ALREADY_PROCESSED",
                "episode_count": 0,
                "ready_episode_count": 0,
                "failed_episode_count": 0,
            }
        )
        if item.source_import_id in links
        else item
        for item in items
    )


def capture_from_row(row):
    (
        upload_id,
        task,
        robot,
        dataset,
        recording,
        state,
        committed,
        created,
        start,
        end,
        recording_status,
        job_status,
        error,
        episodes,
        mode,
        rollout,
        package,
        *source,
    ) = row
    received = state == "COMMITTED"
    all_discarded = bool(episodes) and all(ep["status"] == "DISCARDED" for ep in episodes)
    episodes = [ep for ep in episodes if ep["status"] != "DISCARDED"]
    ready = sum(
        ep["status"] == "READY" and ep.get("quality") not in {"RISK", "REJECT"} for ep in episodes
    )
    failed = sum(
        ep["status"] in {"FAILED", "QC_FAILED"} or ep.get("quality") in {"RISK", "REJECT"}
        for ep in episodes
    )
    blocked = sum(ep["status"] == "DISPATCH_BLOCKED" for ep in episodes)
    quality = (
        "REJECT"
        if any(ep.get("quality") == "REJECT" for ep in episodes)
        else "RISK"
        if any(ep.get("quality") == "RISK" for ep in episodes)
        else "PASS"
        if episodes and all(ep.get("quality") == "PASS" for ep in episodes)
        else None
    )
    if not episodes and len(source) > 2 and source[2]:
        quality = source[2]["status"]
    if len(source) > 3 and source[3]:
        error = source[3]
    stage = (
        "DISCARDED"
        if all_discarded or (len(source) > 4 and source[4]) or job_status == "DISCARDED"
        else "CANCELLED"
        if state == "CANCELLED"
        else "FAILED"
        if state == "FAILED"
        else "UPLOADING"
        if not received
        else recording_status
        if recording_status in {"PENDING_QC", "QC_RUNNING", "QC_FAILED"}
        else "FAILED"
        if recording_status == "QC_ERROR"
        else "AWAITING_SLICE"
        if recording_status == "READY_FOR_SLICING"
        else "READY"
        if episodes and ready == len(episodes)
        else "FAILED"
        if failed and ready + failed + blocked == len(episodes)
        else "BLOCKED"
        if blocked
        else "PROCESSING"
        if episodes or recording_status == "SLICED"
        else "BLOCKED"
        if job_status == "FAILED"
        and error
        in {
            "MCAP_MAPPING_REQUIRED",
            "MCAP_MAPPING_INVALID",
            "MCAP_DEPTH_UNITS_REQUIRED",
            "ROBOT_PROCESSING_CONFIG_REQUIRED",
            "ROBOT_PROCESSING_CONFIG_CONFLICT",
            "ROBOT_PROCESSING_CONFIG_VERSION_UNKNOWN",
            "ROBOT_TASK_DATA_INCOMPATIBLE",
        }
        else "FAILED"
        if job_status in {"FAILED", "PARTIALLY_FAILED"}
        else "PREPARING"
        if job_status == "RUNNING"
        else "RECEIVED"
    )
    duration = (
        max(0, (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds())
        if start and end
        else None
    )
    return CaptureProgress(
        upload_id=upload_id,
        capture_mode=mode,
        rollout_id=rollout,
        data_package_id=package,
        collection_task_id=task,
        robot_id=robot,
        dataset_id=dataset,
        recording_id=recording,
        source_import_id=source[0] if source else None,
        source_path=source[1] if len(source) > 1 else None,
        upload_state=state,
        stage=stage,
        received=received,
        duration_seconds=duration,
        episode_count=len(episodes),
        ready_episode_count=ready,
        failed_episode_count=failed,
        blocked_episode_count=blocked,
        qc_outcome=quality,
        error_code=next((ep.get("error") for ep in episodes if ep.get("error")), error),
        created_at=created,
        received_at=committed,
    )
