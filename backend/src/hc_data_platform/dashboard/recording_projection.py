"""Continuous uploads in the existing dashboard's package lifecycle projection."""

from dataclasses import dataclass, replace

from hc_data_platform.collection_tasks.captures import CaptureProgress
from hc_data_platform.continuous_recordings.current_qc import CURRENT_EPISODE_QC
from hc_data_platform.continuous_recordings.presentation import decoded_source_name
from hc_data_platform.quality.processing_errors import recording_preparation_error
from hc_data_platform.quality.recording_diagnostics import preparation_problem

from .models import TaskIssueFinding
from .repository import TaskStatusPackageFact


@dataclass(frozen=True, slots=True)
class RecordingEpisodeWorkflow:
    annotation_task_id: str | None = None
    annotation_status: str | None = None
    review_decision: str | None = None
    published: bool = False
    processing_status: str = "READY"
    qc_status: str | None = "PASS"
    error_code: str | None = None
    failure_stage: str | None = None


def read_recording_workflows(cursor, organization_id, project_id, region_code, task_id=None):
    """Use each finalized slice's bound task, not the parent recording's rollout."""
    cursor.execute(
        """
        SELECT r.recording_id, a.task_id, a.status, review.decision,
               EXISTS (
                 SELECT 1 FROM publishing.rollout_publication_lineage publication
                 WHERE publication.organization_id=a.organization_id
                   AND publication.project_id=a.project_id
                   AND publication.region_code=a.region_code
                   AND publication.rollout_id=a.rollout_id
               ) AS published,
               COALESCE(p.status, 'PENDING_QC'),
               CASE WHEN p.status='QC_FAILED' OR latest_qc.status='REJECT' THEN 'REJECT'
                    WHEN p.qc_report_id IS NOT NULL
                      AND p.status IN ('PENDING_ALIGNMENT','ALIGNING','READY','FAILED')
                    THEN 'PASS' END,
               COALESCE(p.failure_code, dispatch.last_error_code), p.failure_stage
        FROM ingest.continuous_recordings r
        JOIN ingest.recording_episode_slices s
          ON s.organization_id=r.organization_id AND s.project_id=r.project_id
         AND s.region_code=r.region_code AND s.recording_id=r.recording_id
         AND s.revision=r.finalized_revision
        LEFT JOIN ingest.recording_episode_processing p
          ON p.organization_id=s.organization_id AND p.project_id=s.project_id
         AND p.region_code=s.region_code AND p.recording_id=s.recording_id
         AND p.episode_id=s.episode_id AND p.finalized_revision=s.revision
        LEFT JOIN """ + CURRENT_EPISODE_QC + """ latest_qc ON TRUE
        LEFT JOIN core.outbox_events dispatch
          ON dispatch.organization_id=p.organization_id AND dispatch.project_id=p.project_id
         AND dispatch.region_code=p.region_code AND dispatch.event_id=p.event_id
         AND dispatch.published_at IS NULL AND p.status='PENDING_QC'
        LEFT JOIN annotation.annotation_tasks a
          ON a.organization_id=p.organization_id AND a.project_id=p.project_id
         AND a.region_code=p.region_code AND a.dataset_id=p.dataset_id
         AND a.task_id=p.annotation_task_id AND p.status='READY'
        LEFT JOIN LATERAL (
          SELECT decision.decision FROM annotation.annotation_reviews decision
          WHERE decision.task_id=a.task_id
          ORDER BY decision.created_at DESC, decision.review_id DESC LIMIT 1
        ) review ON true
        WHERE r.organization_id=%s AND r.project_id=%s AND r.region_code=%s
          AND (%s::text IS NULL OR r.collection_task_id=%s)
          AND p.status IS DISTINCT FROM 'DISCARDED'
        ORDER BY r.recording_id,s.ordinal,s.episode_id
        """,
        (organization_id, project_id, region_code, task_id, task_id),
    )
    result = {}
    for (
        recording, task_id, status, review, published, processing, qc, error, stage
    ) in cursor.fetchall():
        result.setdefault(recording, []).append(
            RecordingEpisodeWorkflow(
                task_id, status, review, published, processing, qc, error, stage
            )
        )
    return {recording: tuple(episodes) for recording, episodes in result.items()}


def _annotation_priority(episode: RecordingEpisodeWorkflow) -> int:
    # A package only finishes a stage once every active slice has finished it.
    # Select the earliest unfinished slice for the existing package action link.
    if episode.annotation_task_id is None:
        return 0
    return {
        "NEEDS_REVISION": 1,
        "REJECTED": 1,
        "DRAFT": 2,
        "SUBMITTED": 3,
        "APPROVED": 4,
    }.get(episode.annotation_status, 0)


def read_preparation_problems(
    cursor, organization_id, project_id, region_code, captures, selected_id
):
    ids = [c.data_package_id for c in captures if c.stage in {"FAILED", "BLOCKED"}
           and not c.recording_id and (selected_id is None or c.collection_task_id == selected_id)]
    if not ids:
        return {}
    cursor.execute(
        """
        SELECT processing_id, error, source_path, configuration->>'state_topic',
               configuration->>'action_topic', channel_inventory,
               configuration->'postprocessing_rules'->'rules'
        FROM ingest.mcap_processing_files
        WHERE organization_id=%s AND project_id=%s AND region_code=%s
          AND processing_id=ANY(%s) AND status='FAILED'
        """,
        (organization_id, project_id, region_code, ids),
    )
    return {key: preparation_problem(*row) for key, *row in cursor.fetchall()}


def read_recording_findings(cursor, organization_id, project_id, region_code, task_id=None):
    projected_doc = """
        jsonb_build_object(
          'quality_report',
          jsonb_build_object(
            'findings',
            CASE
              WHEN jsonb_typeof({findings}) = 'array' THEN {findings}
              ELSE '[]'::jsonb
            END
          ),
          'finding_codes',
          CASE
            WHEN jsonb_typeof({codes}) = 'array' THEN {codes}
            ELSE '[]'::jsonb
          END
        )
    """.strip()
    ep_doc = projected_doc.format(
        findings="COALESCE(qr.findings_summary, q_orig.findings_summary)",
        codes="COALESCE(qr.finding_codes, q_orig.finding_codes)",
    )
    rec_doc = projected_doc.format(
        findings="q.findings_summary",
        codes="q.finding_codes",
    )
    cursor.execute(
        f"""
        WITH candidate_p AS (
          SELECT p.organization_id, p.project_id, p.region_code,
                 p.recording_id, p.episode_id, p.status, p.qc_report_id
          FROM ingest.recording_episode_processing p
          JOIN ingest.continuous_recordings r
            ON (r.organization_id, r.project_id, r.region_code, r.recording_id) =
               (p.organization_id, p.project_id, p.region_code, p.recording_id)
          WHERE p.organization_id=%s AND p.project_id=%s AND p.region_code=%s
            AND (%s::text IS NULL OR r.collection_task_id=%s)
            AND p.status IN ('QC_FAILED', 'READY')
            AND p.qc_report_id IS NOT NULL
        ), qc_rechecked AS (
          SELECT DISTINCT ON (cp.recording_id, cp.episode_id, cp.qc_report_id)
                 cp.recording_id, cp.episode_id, cp.qc_report_id,
                 report.status, report.findings_summary, report.finding_codes
          FROM candidate_p cp
          JOIN ingest.recording_episode_qc_reports report
            ON (report.organization_id, report.project_id, report.region_code,
                report.recording_id, report.episode_id) =
               (cp.organization_id, cp.project_id, cp.region_code,
                cp.recording_id, cp.episode_id)
          WHERE report.rechecked_report_id = cp.qc_report_id
          ORDER BY cp.recording_id, cp.episode_id, cp.qc_report_id,
                   report.created_at DESC, report.report_id DESC
        )
        SELECT cp.recording_id,
               {ep_doc}
        FROM candidate_p cp
        LEFT JOIN qc_rechecked qr
          ON qr.recording_id=cp.recording_id AND qr.episode_id=cp.episode_id
         AND qr.qc_report_id=cp.qc_report_id
        LEFT JOIN ingest.recording_episode_qc_reports q_orig
          ON (q_orig.organization_id, q_orig.project_id, q_orig.region_code,
              q_orig.recording_id, q_orig.episode_id, q_orig.report_id) =
             (cp.organization_id, cp.project_id, cp.region_code,
              cp.recording_id, cp.episode_id, cp.qc_report_id)
        WHERE COALESCE(qr.status, q_orig.status) IS NOT NULL
          AND (cp.status='QC_FAILED' OR COALESCE(qr.status, q_orig.status)='REJECT')
        UNION ALL
        SELECT r.recording_id,
               {rec_doc}
        FROM ingest.continuous_recordings r
        JOIN ingest.recording_quality_reports q
          ON (q.organization_id, q.project_id, q.region_code, q.recording_id, q.report_id) =
             (r.organization_id, r.project_id, r.region_code, r.recording_id,
              r.quality_report_id)
        WHERE r.organization_id=%s AND r.project_id=%s AND r.region_code=%s
          AND (%s::text IS NULL OR r.collection_task_id=%s)
          AND r.status='QC_FAILED'
        """,
        (organization_id, project_id, region_code, task_id, task_id) * 2,
    )
    result = {}
    for recording, document in cursor.fetchall():
        findings = result.setdefault(recording, [])
        for finding in document["quality_report"]["findings"]:
            if finding["severity"].upper() == "INFO":
                continue
            findings.append(TaskIssueFinding.model_validate(finding))
        for code in document.get("finding_codes", []):
            if not any(item.code == code for item in findings):
                findings.append(
                    TaskIssueFinding(
                        code=code,
                        severity="ERROR",
                        message={
                            "MCAP_DUPLICATE_RECORDING": "原始 MCAP 内容重复，已拦截入库",
                            "MCAP_INTERIOR_ACTION_MISSING": "两个实录动作之间存在缺失帧",
                            "OPENARM_CAPTURE_FRAME_INVALID": "采集包含无效帧",
                            "OPENARM_CAPTURE_VECTOR_INVALID": "关节或动作向量包含缺失值 / 无效值",
                            "OPENARM_CAPTURE_VECTOR_LAYOUT_MISMATCH": (
                                "有效关节或动作缺失，或名称 / 单位不一致"
                            ),
                            "QUALITY_RISK": "自动检查存在风险项",
                        }.get(code, code),
                    )
                )
    return {key: tuple(values) for key, values in result.items()}


def recording_package(
    capture: CaptureProgress,
    findings=(),
    *,
    episodes: tuple[RecordingEpisodeWorkflow, ...] = (),
) -> TaskStatusPackageFact:
    downstream = min(episodes, key=_annotation_priority) if episodes else RecordingEpisodeWorkflow()
    failure_stage = next(
        (
            ep.failure_stage
            for ep in episodes
            if ep.failure_stage and ep.error_code == capture.error_code
        ),
        None,
    ) if capture.stage == "FAILED" and capture.error_code else None
    error_code = recording_preparation_error(capture.error_code)
    fact = TaskStatusPackageFact(
        task_id=capture.collection_task_id,
        rollout_id=capture.rollout_id,
        data_package_id=capture.data_package_id,
        rollout_status=capture.upload_state,
        upload_status=capture.upload_state,
        raw_committed=capture.received,
        duplicate_of_rollout_id=capture.canonical_episode_id,
        recording_id=capture.recording_id,
        source_import_id=capture.source_import_id,
        source_file_name=decoded_source_name(capture.source_path),
        resolution_status="DISCARDED" if capture.stage == "DISCARDED" else None,
        upload_failure_code=capture.error_code if not capture.received else None,
        verification_status=(
            "REJECTED"
            if capture.stage == "FAILED" and not capture.recording_id
            else "RAW_VERIFIED"
            if capture.recording_id
            else None
        ),
        verification_reason_code=error_code,
        qc_status=capture.qc_outcome,
        lance_ready=capture.stage == "READY",
        annotation_task_id=downstream.annotation_task_id,
        annotation_status=downstream.annotation_status,
        review_decision=downstream.review_decision,
        published=bool(episodes) and all(episode.published for episode in episodes),
        workflow_status=(
            "TECHNICAL_FAILED"
            if capture.stage in {"FAILED", "BLOCKED"}
            else "SUCCEEDED"
            if capture.stage == "READY"
            else "RUNNING"
            if capture.stage in {"PREPARING", "QC_RUNNING", "PROCESSING"}
            else "PENDING"
        ),
        workflow_stage=failure_stage or (
            "dispatch"
            if capture.stage == "BLOCKED"
            else "awaiting_slice"
            if capture.stage == "AWAITING_SLICE"
            else "qc"
            if capture.stage in {"PENDING_QC", "QC_RUNNING", "QC_FAILED"}
            else "alignment"
            if capture.qc_outcome == "PASS"
            else "verification"
        ),
        workflow_error_code=error_code,
        quality_findings=findings,
    )
    return replace(
        fact,
        episode_facts=tuple(_episode_fact(fact, episode) for episode in episodes),
    )


def _episode_fact(
    package: TaskStatusPackageFact, episode: RecordingEpisodeWorkflow
) -> TaskStatusPackageFact:
    status = episode.processing_status
    return replace(
        package,
        qc_status=episode.qc_status,
        lance_ready=status == "READY",
        annotation_task_id=episode.annotation_task_id,
        annotation_status=episode.annotation_status,
        review_decision=episode.review_decision,
        published=episode.published,
        verification_reason_code=episode.error_code,
        workflow_error_code=episode.error_code,
        workflow_status=(
            "TECHNICAL_FAILED"
            if status == "FAILED" or episode.error_code
            else "RUNNING"
            if status in {"QC_RUNNING", "ALIGNING"}
            else "SUCCEEDED"
            if status == "READY"
            else "PENDING"
        ),
        workflow_stage=episode.failure_stage or (
            "dispatch"
            if status == "PENDING_QC" and episode.error_code
            else "alignment"
            if episode.qc_status == "PASS"
            else "verification"
        ),
        source_episode_status="FAILED" if status == "FAILED" else None,
        episode_facts=(),
    )


def merge_recording_facts(
    tasks, packages, captures, findings, selected_id, *, workflows=None, problems=None
):
    """One package per upload; replace matching legacy facts instead of double counting."""
    visible_tasks = {task.task_id for task in tasks}
    continuous = [
        item
        for item in captures
        if item.capture_mode == "CONTINUOUS" and item.collection_task_id in visible_tasks
    ]
    by_key = {(item.task_id, item.data_package_id): item for item in packages}
    additions = []
    for capture in continuous:
        if selected_id is not None and capture.collection_task_id != selected_id:
            continue
        key = (capture.collection_task_id, capture.data_package_id)
        if key not in by_key:
            additions.append(capture)
        fact = recording_package(
            capture,
            findings.get(capture.recording_id, ()),
            episodes=(workflows or {}).get(capture.recording_id, ()),
        )
        problem = (problems or {}).get(capture.data_package_id)
        if (
            not problem
            and capture.received
            and not capture.recording_id
            and capture.stage in {"FAILED", "BLOCKED"}
        ):
            previous = by_key.get(key)
            problem = previous.raw_problem if previous else None
            if not problem:
                problem = preparation_problem(
                    capture.error_code,
                    capture.source_path or capture.data_package_id,
                    None,
                    None,
                    None,
                )
        if problem and problem.code == fact.verification_reason_code:
            fact = replace(fact, raw_problem=problem)
        by_key[key] = fact
    # Task totals must cover all tasks, even when the package list is filtered.
    # Existing registered facts may include manual recordings; only direct uploads
    # absent from the selected package projection add counts to that task.
    updated = []
    for task in tasks:
        if selected_id is not None and task.task_id != selected_id:
            extra = [item for item in continuous if item.collection_task_id == task.task_id]
        else:
            extra = [item for item in additions if item.collection_task_id == task.task_id]
        updated.append(
            replace(
                task,
                registered_count=task.registered_count + len(extra),
                received_count=task.received_count + sum(item.received for item in extra),
                confirmed_duration_seconds=task.confirmed_duration_seconds
                + sum(item.duration_seconds or 0 for item in extra if item.received),
            )
        )
    return tuple(updated), tuple(by_key.values())
