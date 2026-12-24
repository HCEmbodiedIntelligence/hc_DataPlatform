"""HTTP routes and background job runner for manual 3-layer model quality inspection."""

from __future__ import annotations

import logging
import threading
import time
from typing import Annotated, Any, Literal
from uuid import uuid4

from fastapi import APIRouter, Header, Query, Request, Response
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict

from hc_data_platform.annotation.internal.router_state import get_annotation_service
from hc_data_platform.annotation.model_router import ProjectModelSettings
from hc_data_platform.annotation.internal.errors import _add_interval, _subtract_interval
from hc_data_platform.annotation.internal.queue_sql import QUEUE_TASKS
from hc_data_platform.annotation.models import (
    AnnotationStatus,
    AnnotationTag,
    ModelEpisodeUpload,
    ReviewDecision,
    SubmissionKind,
)
from hc_data_platform.continuous_recordings.presentation import (
    decoded_source_name,
    duration_seconds_from_ns,
    readable_source_display_name,
)
from hc_data_platform.dataset_registry.display_labels import annotation_task_label
from hc_data_platform.episode_store.upload_candidates import admitted_upload_batches

logger = logging.getLogger(__name__)
from hc_data_platform.continuous_recordings.frame_trimming import (
    FrameTrimBatchResponse,
    FrameTrimRequest,
    _lookup_existing_tasks,
    apply_dataset_frame_trim,
    build_trim_operations,
)
from hc_data_platform.core.context import (
    RequestContext,
    bind_request_context,
    reset_request_context,
    select_request_scope,
)
from hc_data_platform.core.errors import problem
from hc_data_platform.episode_store.dependencies import PackageServices
from hc_data_platform.security.http import VerifiedAuth
from hc_data_platform.security.scope import ScopeGuard

from .model_qc import (
    DEFAULT_MODEL_QC_SCHEME,
    BatchHealthReport,
    ModelQcConfig,
    ModelQcEpisodeItem,
    ModelQcScheme,
    ModelQcSyncItemResult,
    ModelQcSyncRequest,
    ModelQcSyncResponse,
    run_model_qc_batch,
)

router = APIRouter(
    prefix="/projects/{project_id}/regions/{region_code}/quality/model-qc",
    tags=["quality"],
)

OrganizationHeader = Annotated[str, Header(alias="X-Organization-Id", min_length=1, max_length=128)]

_JOB_LOCK = threading.Lock()
_JOBS: dict[str, dict[str, Any]] = {}
_SCHEME_LOCK = threading.Lock()
_MEM_SCHEMES: dict[tuple[str, str, str], ModelQcScheme] = {}

RECOVERY_TAG_LABEL = "A-Recovery（失败恢复）"


class ModelQcStatusResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    model_configured: bool
    model_name: str | None = None
    endpoint: str | None = None


class ModelQcJobStatus(BaseModel):
    model_config = ConfigDict(frozen=True)

    job_id: str
    status: Literal["queued", "running", "done", "cancelled", "failed"]
    created_at: float
    updated_at: float
    processed_episodes: int = 0
    total_episodes: int = 0
    error: str | None = None
    config: ModelQcConfig
    items: tuple[ModelQcEpisodeItem, ...] = ()
    report: BatchHealthReport | None = None


class ModelQcJobStore:
    """PostgreSQL store for model QC jobs & batch health reports, with in-memory fallback."""

    def __init__(
        self,
        repository: Any,
        organization_id: str,
        project_id: str,
        region_code: str,
    ) -> None:
        self.repo = repository
        self.organization_id = organization_id
        self.project_id = project_id
        self.region_code = region_code
        tx = getattr(repository, "transaction", None)
        self._has_db = callable(tx)

    @staticmethod
    def _ensure_table(cursor: Any) -> None:
        cursor.execute(
            """
            CREATE SCHEMA IF NOT EXISTS quality;
            CREATE TABLE IF NOT EXISTS quality.model_qc_jobs (
                job_id text PRIMARY KEY,
                organization_id text NOT NULL,
                project_id text NOT NULL,
                region_code text NOT NULL,
                status text NOT NULL CHECK (status IN ('queued', 'running', 'done', 'cancelled', 'failed')),
                created_at double precision NOT NULL,
                updated_at double precision NOT NULL,
                processed_episodes integer NOT NULL DEFAULT 0,
                total_episodes integer NOT NULL DEFAULT 0,
                error text,
                config_json jsonb NOT NULL,
                items_json jsonb NOT NULL DEFAULT '[]'::jsonb,
                report_json jsonb,
                CHECK (organization_id <> '' AND project_id <> '' AND region_code <> '')
            );
            CREATE INDEX IF NOT EXISTS model_qc_jobs_scope_created_idx
                ON quality.model_qc_jobs (organization_id, project_id, region_code, created_at DESC);
            """
        )

    @staticmethod
    def _row_to_status(row: tuple[Any, ...]) -> ModelQcJobStatus:
        (
            job_id,
            status,
            created_at,
            updated_at,
            processed_episodes,
            total_episodes,
            error,
            config_json,
            items_json,
            report_json,
        ) = row
        return ModelQcJobStatus.model_validate(
            {
                "job_id": job_id,
                "status": status,
                "created_at": created_at,
                "updated_at": updated_at,
                "processed_episodes": processed_episodes,
                "total_episodes": total_episodes,
                "error": error,
                "config": config_json,
                "items": items_json or [],
                "report": report_json,
            }
        )

    def upsert(self, snapshot: ModelQcJobStatus) -> None:
        if not self._has_db:
            return
        dumped = snapshot.model_dump(mode="json")
        with self.repo.transaction() as cursor:
            self._ensure_table(cursor)
            cursor.execute(
                """
                INSERT INTO quality.model_qc_jobs (
                    job_id, organization_id, project_id, region_code,
                    status, created_at, updated_at,
                    processed_episodes, total_episodes, error,
                    config_json, items_json, report_json
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (job_id) DO UPDATE SET
                    status = EXCLUDED.status,
                    updated_at = EXCLUDED.updated_at,
                    processed_episodes = EXCLUDED.processed_episodes,
                    total_episodes = EXCLUDED.total_episodes,
                    error = EXCLUDED.error,
                    config_json = EXCLUDED.config_json,
                    items_json = EXCLUDED.items_json,
                    report_json = EXCLUDED.report_json
                """,
                (
                    snapshot.job_id,
                    self.organization_id,
                    self.project_id,
                    self.region_code,
                    snapshot.status,
                    snapshot.created_at,
                    snapshot.updated_at,
                    snapshot.processed_episodes,
                    snapshot.total_episodes,
                    snapshot.error,
                    Jsonb(dumped["config"]),
                    Jsonb(dumped["items"]),
                    Jsonb(dumped["report"]) if dumped["report"] is not None else None,
                ),
            )

    def get(self, job_id: str) -> ModelQcJobStatus | None:
        scope = (self.organization_id, self.project_id, self.region_code)
        with _JOB_LOCK:
            mem = _JOBS.get(job_id)
            if mem is not None and mem["scope"] == scope:
                return _serialize_job(mem)
        if not self._has_db:
            return None
        with self.repo.transaction() as cursor:
            self._ensure_table(cursor)
            cursor.execute(
                """
                SELECT job_id, status, created_at, updated_at,
                       processed_episodes, total_episodes, error,
                       config_json, items_json, report_json
                FROM quality.model_qc_jobs
                WHERE job_id = %s
                  AND organization_id = %s
                  AND project_id = %s
                  AND region_code = %s
                """,
                (job_id, self.organization_id, self.project_id, self.region_code),
            )
            row = cursor.fetchone()
        return self._row_to_status(row) if row is not None else None

    def list_recent(self, limit: int = 20) -> list[ModelQcJobStatus]:
        scope = (self.organization_id, self.project_id, self.region_code)
        by_id: dict[str, ModelQcJobStatus] = {}
        if self._has_db:
            with self.repo.transaction() as cursor:
                self._ensure_table(cursor)
                cursor.execute(
                    """
                    SELECT job_id, status, created_at, updated_at,
                           processed_episodes, total_episodes, error,
                           config_json, items_json, report_json
                    FROM quality.model_qc_jobs
                    WHERE organization_id = %s
                      AND project_id = %s
                      AND region_code = %s
                    ORDER BY created_at DESC
                    LIMIT %s
                    """,
                    (self.organization_id, self.project_id, self.region_code, limit),
                )
                for row in cursor.fetchall():
                    item = self._row_to_status(row)
                    by_id[item.job_id] = item
        with _JOB_LOCK:
            for job in _JOBS.values():
                if job["scope"] == scope:
                    snap = _serialize_job(job)
                    existing = by_id.get(snap.job_id)
                    if existing is None or snap.updated_at >= existing.updated_at:
                        by_id[snap.job_id] = snap
        ordered = sorted(by_id.values(), key=lambda j: j.created_at, reverse=True)
        return ordered[:limit]

    def mark_cancelled(self, job_id: str) -> ModelQcJobStatus | None:
        scope = (self.organization_id, self.project_id, self.region_code)
        now = time.time()
        mem_snap: ModelQcJobStatus | None = None
        with _JOB_LOCK:
            job = _JOBS.get(job_id)
            if job is not None and job["scope"] == scope:
                job["cancel_event"].set()
                if job["status"] in {"queued", "running"}:
                    job["status"] = "cancelled"
                    job["updated_at"] = now
                mem_snap = _serialize_job(job)
        if self._has_db:
            with self.repo.transaction() as cursor:
                self._ensure_table(cursor)
                cursor.execute(
                    """
                    UPDATE quality.model_qc_jobs
                    SET status = 'cancelled', updated_at = %s
                    WHERE job_id = %s
                      AND organization_id = %s
                      AND project_id = %s
                      AND region_code = %s
                      AND status IN ('queued', 'running')
                    RETURNING job_id, status, created_at, updated_at,
                              processed_episodes, total_episodes, error,
                              config_json, items_json, report_json
                    """,
                    (now, job_id, self.organization_id, self.project_id, self.region_code),
                )
                row = cursor.fetchone()
                if row is not None:
                    return self._row_to_status(row)
        if mem_snap is not None:
            return mem_snap
        return self.get(job_id)


def _persist_job_safe(job_store: ModelQcJobStore | None, snapshot: ModelQcJobStatus) -> None:
    if job_store is None:
        return
    try:
        job_store.upsert(snapshot)
    except Exception:
        logger.warning("Failed to persist model QC job %s", snapshot.job_id, exc_info=True)


class ModelQcSchemeStore:
    """PostgreSQL store for project model QC schemes, with in-memory fallback for tests."""

    def __init__(self, repository: Any, organization_id: str, project_id: str) -> None:
        self.repo = repository
        self.organization_id = organization_id
        self.project_id = project_id
        tx = getattr(repository, "transaction", None)
        self._has_db = callable(tx)

    @staticmethod
    def _ensure_table(cursor: Any) -> None:
        cursor.execute(
            """
            CREATE SCHEMA IF NOT EXISTS quality;
            CREATE TABLE IF NOT EXISTS quality.model_qc_schemes (
                organization_id text NOT NULL,
                project_id text NOT NULL,
                name text NOT NULL,
                revision integer NOT NULL DEFAULT 1 CHECK (revision >= 1),
                model_name text,
                instructions text NOT NULL DEFAULT '',
                prompt text NOT NULL DEFAULT '',
                enable_l1 boolean NOT NULL DEFAULT true,
                enable_l2 boolean NOT NULL DEFAULT true,
                enable_l3 boolean NOT NULL DEFAULT true,
                thresholds jsonb NOT NULL DEFAULT '{}'::jsonb,
                created_at timestamptz NOT NULL DEFAULT now(),
                updated_at timestamptz NOT NULL DEFAULT now(),
                PRIMARY KEY (organization_id, project_id, name)
            )
            """
        )

    def list(self) -> list[ModelQcScheme]:
        if not self._has_db:
            with _SCHEME_LOCK:
                rows = [
                    scheme
                    for (org, proj, _), scheme in _MEM_SCHEMES.items()
                    if org == self.organization_id and proj == self.project_id
                ]
            rows.sort(key=lambda s: s.name)
            return rows if rows else [DEFAULT_MODEL_QC_SCHEME]

        with self.repo.transaction() as cursor:
            self._ensure_table(cursor)
            cursor.execute(
                """
                SELECT name, revision, model_name, instructions, prompt,
                       enable_l1, enable_l2, enable_l3, thresholds
                FROM quality.model_qc_schemes
                WHERE organization_id = %s AND project_id = %s
                ORDER BY name
                """,
                (self.organization_id, self.project_id),
            )
            rows = cursor.fetchall()
        if not rows:
            return [DEFAULT_MODEL_QC_SCHEME]
        return [
            ModelQcScheme(
                name=str(row[0]),
                revision=int(row[1]),
                model_name=str(row[2]) if row[2] else None,
                instructions=str(row[3] or ""),
                prompt=str(row[4] or ""),
                enable_l1=bool(row[5]),
                enable_l2=bool(row[6]),
                enable_l3=bool(row[7]),
                thresholds=dict(row[8] or {}),
                is_default=False,
            )
            for row in rows
        ]

    def save(self, scheme: ModelQcScheme) -> ModelQcScheme:
        clean_model = scheme.model_name.strip() if scheme.model_name else None
        if not self._has_db:
            key = (self.organization_id, self.project_id, scheme.name)
            with _SCHEME_LOCK:
                existing = _MEM_SCHEMES.get(key)
                if scheme.revision == 0:
                    if existing is not None:
                        raise problem(
                            status=409,
                            code="MODEL_QC_SCHEME_CONFLICT",
                            title="Scheme conflict",
                            detail="同名质检方案已存在，请刷新后编辑。",
                        )
                    next_rev = 1
                else:
                    if existing is None or existing.revision != scheme.revision:
                        raise problem(
                            status=409,
                            code="MODEL_QC_SCHEME_CONFLICT",
                            title="Scheme conflict",
                            detail="质检方案已更新，请刷新后重新保存。",
                        )
                    next_rev = existing.revision + 1
                saved = scheme.model_copy(
                    update={
                        "revision": next_rev,
                        "model_name": clean_model,
                        "is_default": False,
                    }
                )
                _MEM_SCHEMES[key] = saved
                return saved

        with self.repo.transaction() as cursor:
            self._ensure_table(cursor)
            if scheme.revision == 0:
                cursor.execute(
                    """
                    INSERT INTO quality.model_qc_schemes
                        (organization_id, project_id, name, revision, model_name,
                         instructions, prompt, enable_l1, enable_l2, enable_l3, thresholds)
                    VALUES (%s, %s, %s, 1, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (organization_id, project_id, name) DO NOTHING
                    RETURNING revision
                    """,
                    (
                        self.organization_id,
                        self.project_id,
                        scheme.name,
                        clean_model,
                        scheme.instructions,
                        scheme.prompt,
                        scheme.enable_l1,
                        scheme.enable_l2,
                        scheme.enable_l3,
                        Jsonb(scheme.thresholds),
                    ),
                )
            else:
                cursor.execute(
                    """
                    UPDATE quality.model_qc_schemes
                    SET revision = revision + 1,
                        model_name = %s,
                        instructions = %s,
                        prompt = %s,
                        enable_l1 = %s,
                        enable_l2 = %s,
                        enable_l3 = %s,
                        thresholds = %s,
                        updated_at = now()
                    WHERE organization_id = %s AND project_id = %s
                      AND name = %s AND revision = %s
                    RETURNING revision
                    """,
                    (
                        clean_model,
                        scheme.instructions,
                        scheme.prompt,
                        scheme.enable_l1,
                        scheme.enable_l2,
                        scheme.enable_l3,
                        Jsonb(scheme.thresholds),
                        self.organization_id,
                        self.project_id,
                        scheme.name,
                        scheme.revision,
                    ),
                )
            row = cursor.fetchone()
            if row is None:
                raise problem(
                    status=409,
                    code="MODEL_QC_SCHEME_CONFLICT",
                    title="Scheme conflict",
                    detail="质检方案已更新或同名方案已存在，请刷新后重试。",
                )
            return scheme.model_copy(
                update={
                    "revision": int(row[0]),
                    "model_name": clean_model,
                    "is_default": False,
                }
            )

    def delete(self, name: str) -> None:
        if not self._has_db:
            with _SCHEME_LOCK:
                _MEM_SCHEMES.pop((self.organization_id, self.project_id, name), None)
            return
        with self.repo.transaction() as cursor:
            self._ensure_table(cursor)
            cursor.execute(
                """
                DELETE FROM quality.model_qc_schemes
                WHERE organization_id = %s AND project_id = %s AND name = %s
                """,
                (self.organization_id, self.project_id, name),
            )


def _serialize_job(job: dict[str, Any]) -> ModelQcJobStatus:
    return ModelQcJobStatus(
        job_id=job["job_id"],
        status=job["status"],
        created_at=job["created_at"],
        updated_at=job["updated_at"],
        processed_episodes=job.get("processed", 0),
        total_episodes=job.get("total", 0),
        error=job.get("error"),
        config=job["config"],
        items=tuple(job.get("items", ())),
        report=job.get("report"),
    )


def _read_model_credentials(
    request: Request,
    packages: Any,
    organization_id: str,
    project_id: str,
) -> tuple[Any, str | None, dict[str, Any]]:
    settings_obj = getattr(request.app.state, "settings", None)
    secret = (
        settings_obj.data_source_credential_key.get_secret_value()
        if settings_obj is not None
        else None
    )
    repo = getattr(packages, "repository", None)
    if not secret or repo is None or not callable(getattr(repo, "transaction", None)):
        return None, None, {"model_configured": False, "model_name": None, "endpoint": None}
    store = ProjectModelSettings(repo, organization_id, project_id, secret)
    try:
        conn_status = store.connection()
        cfg = conn_status.get("config")
        if not cfg:
            return None, None, {"model_configured": False, "model_name": None, "endpoint": None}
        model_cfg, api_key = store.credentials()
        return model_cfg, api_key, {
            "model_configured": True,
            "model_name": model_cfg.model,
            "endpoint": model_cfg.endpoint,
        }
    except Exception:
        return None, None, {"model_configured": False, "model_name": None, "endpoint": None}


def _execute_job(
    *,
    job_id: str,
    organization_id: str,
    project_id: str,
    region_code: str,
    auth: Any,
    packages: Any,
    annotation_service: Any,
    config: ModelQcConfig,
    model_config: Any,
    api_key: str | None,
    cancel_event: threading.Event,
    job_store: ModelQcJobStore | None = None,
) -> None:
    is_platform_admin = bool(
        hasattr(auth, "has_exact_platform_capability")
        and auth.has_exact_platform_capability("platform.admin")
    )
    req_ctx = RequestContext(
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        subject_id=getattr(auth, "subject_id", None),
        request_id=str(uuid4()),
        service_identity=bool(getattr(auth, "service_identity", False)),
        platform_admin=is_platform_admin,
    )
    token = bind_request_context(req_ctx)
    snap: ModelQcJobStatus | None = None
    with _JOB_LOCK:
        job = _JOBS.get(job_id)
        if not job or cancel_event.is_set():
            if job:
                job["status"] = "cancelled"
                job["updated_at"] = time.time()
                snap = _serialize_job(job)
        else:
            job["status"] = "running"
            job["updated_at"] = time.time()
            snap = _serialize_job(job)
    if snap is not None:
        _persist_job_safe(job_store, snap)
    if snap is None or snap.status == "cancelled":
        reset_request_context(token)
        return

    last_persist = [time.monotonic()]

    def on_progress(done: int, total: int) -> None:
        prog_snap: ModelQcJobStatus | None = None
        now_mono = time.monotonic()
        with _JOB_LOCK:
            current = _JOBS.get(job_id)
            if current:
                current["processed"] = done
                current["total"] = total
                current["updated_at"] = time.time()
                if done == total or (now_mono - last_persist[0]) >= 1.0:
                    last_persist[0] = now_mono
                    prog_snap = _serialize_job(current)
        if prog_snap is not None:
            _persist_job_safe(job_store, prog_snap)

    try:
        effective_model_cfg = model_config
        if effective_model_cfg is not None and config.model_name and config.model_name.strip():
            effective_model_cfg = effective_model_cfg.model_copy(
                update={"model": config.model_name.strip()}
            )
        items, report = run_model_qc_batch(
            packages=packages,
            annotation_service=annotation_service,
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            config=config,
            model_config=effective_model_cfg,
            api_key=api_key,
            cancel_event=cancel_event,
            on_progress=on_progress,
        )
        final_snap: ModelQcJobStatus | None = None
        with _JOB_LOCK:
            current = _JOBS.get(job_id)
            if current:
                current["items"] = items
                current["report"] = report
                current["processed"] = len(items)
                current["total"] = max(current.get("total", 0), len(items))
                current["status"] = "cancelled" if cancel_event.is_set() else "done"
                current["updated_at"] = time.time()
                final_snap = _serialize_job(current)
        if final_snap is not None:
            _persist_job_safe(job_store, final_snap)
    except Exception as exc:
        err_snap: ModelQcJobStatus | None = None
        with _JOB_LOCK:
            current = _JOBS.get(job_id)
            if current:
                current["status"] = "failed"
                current["error"] = str(exc)
                current["updated_at"] = time.time()
                err_snap = _serialize_job(current)
        if err_snap is not None:
            _persist_job_safe(job_store, err_snap)
    finally:
        reset_request_context(token)


def sync_qc_items_to_annotation(
    *,
    packages: Any,
    annotation_service: Any,
    auth: Any,
    organization_id: str,
    project_id: str,
    region_code: str,
    dataset_ids: tuple[str, ...],
    items: tuple[ModelQcEpisodeItem, ...],
    request: ModelQcSyncRequest,
) -> ModelQcSyncResponse:
    """Sync L2 trims, A-Recovery tags, and Reject DELETE_DATA submissions into annotation tasks."""
    refs_by_version: dict[str, tuple[str, int, Any]] = {}
    for ds_id in dict.fromkeys(dataset_ids):
        snapshot = packages.collections.current(ds_id, project_id=project_id)
        if snapshot is None:
            continue
        for ref in snapshot.episodes:
            refs_by_version[ref.data_version_id] = (ds_id, snapshot.version, ref)

    tasks_by_version: dict[str, Any] = {}
    for ds_id in dict.fromkeys(dataset_ids):
        ds_refs = [ref for d, _, ref in refs_by_version.values() if d == ds_id]
        if ds_refs:
            tasks_by_version.update(
                _lookup_existing_tasks(
                    packages,
                    annotation_service,
                    organization_id=organization_id,
                    project_id=project_id,
                    region_code=region_code,
                    dataset_id=ds_id,
                    refs=ds_refs,
                )
            )

    if hasattr(auth, "has_capability"):
        can_auto_approve_actor = bool(
            auth.has_capability("annotation.submit", project_id, organization_id)
            and auth.has_capability("annotation.review", project_id, organization_id)
        )
    elif isinstance(getattr(auth, "capabilities", None), (set, frozenset)):
        caps = auth.capabilities
        can_auto_approve_actor = "annotation.submit" in caps and "annotation.review" in caps
    else:
        can_auto_approve_actor = True

    results: list[ModelQcSyncItemResult] = []
    trimmed_count = 0
    recovery_tagged_count = 0
    sku_tagged_count = 0
    deletion_submitted_count = 0
    auto_approved_count = 0
    skipped_count = 0
    failed_count = 0

    for item in items:
        entry = refs_by_version.get(item.data_version_id)
        if entry is None:
            skipped_count += 1
            results.append(
                ModelQcSyncItemResult(
                    episode_id=item.episode_id,
                    data_version_id=item.data_version_id,
                    tier=item.tier,
                    action="skipped_missing",
                    message="未在当前数据集中找到该 Episode 版本",
                )
            )
            continue
        ds_id, ds_version, ref = entry
        task = tasks_by_version.get(item.data_version_id)
        try:
            # Path 1: Reject -> submit DELETE_DATA review when opted in
            if item.tier == "Reject":
                if not request.submit_reject_deletion:
                    skipped_count += 1
                    results.append(
                        ModelQcSyncItemResult(
                            episode_id=item.episode_id,
                            data_version_id=item.data_version_id,
                            tier=item.tier,
                            task_id=task.task_id if task else None,
                            action="skipped_reject",
                            message="未勾选提交删除审核",
                        )
                    )
                    continue
                if task is not None and task.status in {
                    AnnotationStatus.SUBMITTED,
                    AnnotationStatus.REJECTED,
                }:
                    skipped_count += 1
                    results.append(
                        ModelQcSyncItemResult(
                            episode_id=item.episode_id,
                            data_version_id=item.data_version_id,
                            tier=item.tier,
                            task_id=task.task_id,
                            action="skipped_status",
                            message=f"当前状态为 {task.status.value}，跳过重复提交",
                        )
                    )
                    continue
                if task is not None and task.status is AnnotationStatus.APPROVED and not request.reopen_approved:
                    skipped_count += 1
                    results.append(
                        ModelQcSyncItemResult(
                            episode_id=item.episode_id,
                            data_version_id=item.data_version_id,
                            tier=item.tier,
                            task_id=task.task_id,
                            action="skipped_approved",
                            message="任务已审核通过，未启用重新打开",
                        )
                    )
                    continue
                if task is None:
                    task = annotation_service.create_task(
                        task_id=f"mqc_{ref.data_version_id[:24]}",
                        project_id=project_id,
                        region_code=region_code,
                        dataset_id=ds_id,
                        dataset_version=ds_version,
                        rollout_id=ref.identity.rollout_id,
                        base_lance_version=None,
                        data_ref=ref,
                        base_step_count=ref.frame_count,
                        tag_schema_id="default-flat",
                        tag_schema_version=1,
                    )
                if task.assignee_id is None and not (
                    hasattr(auth, "has_capability")
                    and auth.has_capability("annotation_task.assign", project_id, organization_id)
                ):
                    task = annotation_service.claim(task.task_id, auth)
                if task.status is AnnotationStatus.APPROVED:
                    latest = annotation_service.get_revision(task.task_id, task.current_revision, auth)
                    annotation_service.save_draft(
                        task.task_id,
                        auth,
                        (),
                        tags=latest.tags,
                        episode_outcome=latest.episode_outcome,
                        expected_revision=task.current_revision,
                        if_match=task.etag,
                        client_mutation_id=f"mqc-reopen-{uuid4().hex}",
                    )
                    task = annotation_service.read_task(task.task_id, auth)
                reason = f"模型质检 Reject：{', '.join(item.tier_reasons) or '质检未通过'}"
                annotation_service.submit_for_review(
                    task.task_id,
                    auth,
                    expected_revision=task.current_revision,
                    if_match=task.etag,
                    idempotency_key=f"mqc-del-{task.task_id}-{task.current_revision}",
                    submission_kind=SubmissionKind.DELETE_DATA,
                    reason=reason[:1800],
                )
                deletion_submitted_count += 1
                results.append(
                    ModelQcSyncItemResult(
                        episode_id=item.episode_id,
                        data_version_id=item.data_version_id,
                        tier=item.tier,
                        task_id=task.task_id,
                        action="deletion_submitted",
                        message="已提交删除审核，等待审核人员确认",
                    )
                )
                continue

            # Path 2: Non-Reject -> apply L2 trim, A-Recovery tag, and/or SKU cluster tag
            want_trim = request.apply_l2_trim and item.l2 is not None and item.l2.repaired
            want_recovery_tag = request.tag_recovery and item.tier == "A-Recovery"
            raw_cluster = (
                item.l3.object_cluster.strip()
                if item.l3 is not None and item.l3.executed and isinstance(item.l3.object_cluster, str)
                else ""
            )
            sku_cluster = (
                raw_cluster[:64]
                if raw_cluster and raw_cluster.casefold() not in {"none", "null", "n/a", "unknown"}
                else ""
            )
            want_sku_tag = bool(request.tag_sku and sku_cluster)
            if not want_trim and not want_recovery_tag and not want_sku_tag:
                skipped_count += 1
                results.append(
                    ModelQcSyncItemResult(
                        episode_id=item.episode_id,
                        data_version_id=item.data_version_id,
                        tier=item.tier,
                        task_id=task.task_id if task else None,
                        action="no_change",
                        message="无需写入裁剪、恢复或 SKU 标签",
                    )
                )
                continue
            if task is not None and task.status is AnnotationStatus.SUBMITTED:
                skipped_count += 1
                results.append(
                    ModelQcSyncItemResult(
                        episode_id=item.episode_id,
                        data_version_id=item.data_version_id,
                        tier=item.tier,
                        task_id=task.task_id,
                        action="skipped_submitted",
                        message="任务待审核中，跳过写入",
                    )
                )
                continue
            was_approved = task is not None and task.status is AnnotationStatus.APPROVED
            if was_approved and not request.reopen_approved:
                skipped_count += 1
                results.append(
                    ModelQcSyncItemResult(
                        episode_id=item.episode_id,
                        data_version_id=item.data_version_id,
                        tier=item.tier,
                        task_id=task.task_id,
                        action="skipped_approved",
                        message="任务已审核通过，未启用重新打开",
                    )
                )
                continue

            if task is None:
                total_steps = item.l2.total_frames if item.l2 else ref.frame_count
                task = annotation_service.create_task(
                    task_id=f"trim_{ref.data_version_id[:24]}",
                    project_id=project_id,
                    region_code=region_code,
                    dataset_id=ds_id,
                    dataset_version=ds_version,
                    rollout_id=ref.identity.rollout_id,
                    base_lance_version=None,
                    data_ref=ref,
                    base_step_count=total_steps,
                    tag_schema_id="default-flat",
                    tag_schema_version=1,
                )
            if task.assignee_id is None and not (
                hasattr(auth, "has_capability")
                and auth.has_capability("annotation_task.assign", project_id, organization_id)
            ):
                task = annotation_service.claim(task.task_id, auth)

            latest = annotation_service.get_revision(task.task_id, task.current_revision, auth)
            current_ranges = annotation_service.effective_exclusions(task.task_id, actor=auth)
            current_exclusions = tuple((r.start_step, r.end_step) for r in current_ranges)
            ops = (
                build_trim_operations(
                    current_exclusions,
                    item.l2.exclusions,
                    run_id=uuid4().hex[:12],
                )
                if want_trim and item.l2 is not None
                else ()
            )
            # Never demote an already-APPROVED task (e.g., approved trim) back to DRAFT
            # just to append metadata tags when caller lacks auto-review permissions.
            if was_approved and not ops and not request.effective_auto_approve and not can_auto_approve_actor:
                skipped_count += 1
                results.append(
                    ModelQcSyncItemResult(
                        episode_id=item.episode_id,
                        data_version_id=item.data_version_id,
                        tier=item.tier,
                        task_id=task.task_id,
                        action="skipped_approved_no_review_perm",
                        message="任务已有已审核裁剪且当前账号无自动复审权限，已跳过以免覆盖已生效裁剪",
                    )
                )
                continue

            tags = list(latest.tags)
            total_len = task.base_step_count or ref.frame_count
            tag_start = item.l2.keep_start if item.l2 else 0
            tag_end = item.l2.keep_end if item.l2 else total_len
            if tag_end <= tag_start:
                tag_start, tag_end = 0, total_len

            added_recovery_tag = False
            if want_recovery_tag and not any(t.label == RECOVERY_TAG_LABEL for t in tags):
                if tag_end > tag_start:
                    tags.append(
                        AnnotationTag(
                            annotation_id=f"recovery-{uuid4().hex[:12]}",
                            tag_id="a_recovery",
                            path=("a_recovery",),
                            label=RECOVERY_TAG_LABEL,
                            start_step=tag_start,
                            end_step=tag_end,
                        )
                    )
                    added_recovery_tag = True

            added_sku_tag = False
            if want_sku_tag:
                target_tag_id = f"sku:{sku_cluster}"
                if not any(t.tag_id.casefold() == target_tag_id.casefold() for t in tags):
                    tags = [t for t in tags if not t.annotation_id.startswith("sku-")]
                    if tag_end > tag_start:
                        tags.append(
                            AnnotationTag(
                                annotation_id=f"sku-{uuid4().hex[:12]}",
                                tag_id=target_tag_id,
                                path=(target_tag_id,),
                                label=sku_cluster,
                                start_step=tag_start,
                                end_step=tag_end,
                            )
                        )
                        added_sku_tag = True

            should_auto_approve = bool(
                request.effective_auto_approve
                or (was_approved and not ops and can_auto_approve_actor)
            )
            if not ops and not added_recovery_tag and not added_sku_tag:
                if should_auto_approve and task.status is AnnotationStatus.DRAFT:
                    t_sub = annotation_service.read_task(task.task_id, auth)
                    annotation_service.submit_for_review(
                        t_sub.task_id,
                        auth,
                        expected_revision=t_sub.current_revision,
                        if_match=t_sub.etag,
                        idempotency_key=f"mqc-auto-submit-{t_sub.task_id}-{t_sub.current_revision}",
                    )
                    t_rev = annotation_service.read_task(task.task_id, auth)
                    annotation_service.review(
                        t_rev.task_id,
                        auth,
                        ReviewDecision.APPROVE,
                        revision=t_rev.submitted_revision,
                        if_match=t_rev.etag,
                        submission_id=t_rev.current_submission_id,
                        comment="模型质检同步自动审核通过",
                    )
                    auto_approved_count += 1
                    results.append(
                        ModelQcSyncItemResult(
                            episode_id=item.episode_id,
                            data_version_id=item.data_version_id,
                            tier=item.tier,
                            task_id=task.task_id,
                            action="auto_approved",
                            message="已同步并自动审核通过，已生效的裁剪与标签将在导出时生效",
                        )
                    )
                    continue
                skipped_count += 1
                results.append(
                    ModelQcSyncItemResult(
                        episode_id=item.episode_id,
                        data_version_id=item.data_version_id,
                        tier=item.tier,
                        task_id=task.task_id,
                        action="already_synced",
                        message="裁剪区间、恢复标签和 SKU 标签已存在",
                    )
                )
                continue

            annotation_service.save_draft(
                task.task_id,
                auth,
                ops,
                tags=tuple(tags),
                episode_outcome=latest.episode_outcome,
                expected_revision=task.current_revision,
                if_match=task.etag,
                client_mutation_id=f"mqc-sync-{uuid4().hex}",
            )
            actions = []
            if ops:
                trimmed_count += 1
                actions.append("trimmed")
            if added_recovery_tag:
                recovery_tagged_count += 1
                actions.append("recovery_tagged")
            if added_sku_tag:
                sku_tagged_count += 1
                actions.append("sku_tagged")
            msg = "已同步至数据标注草稿，请前往数据标注核对并提交审核"
            if should_auto_approve:
                t_sub = annotation_service.read_task(task.task_id, auth)
                annotation_service.submit_for_review(
                    t_sub.task_id,
                    auth,
                    expected_revision=t_sub.current_revision,
                    if_match=t_sub.etag,
                    idempotency_key=f"mqc-auto-submit-{t_sub.task_id}-{t_sub.current_revision}",
                )
                t_rev = annotation_service.read_task(task.task_id, auth)
                annotation_service.review(
                    t_rev.task_id,
                    auth,
                    ReviewDecision.APPROVE,
                    revision=t_rev.submitted_revision,
                    if_match=t_rev.etag,
                    submission_id=t_rev.current_submission_id,
                    comment=(
                        "质检标签同步并保持已审核通过状态"
                        if was_approved and not ops
                        else "模型质检同步自动审核通过"
                    ),
                )
                auto_approved_count += 1
                actions.append("auto_approved")
                msg = (
                    "已写入标签并保持已审核通过状态，既有静态裁剪继续生效"
                    if was_approved and not ops
                    else "已同步并自动审核通过，裁剪与标签将在导出时生效"
                )
            results.append(
                ModelQcSyncItemResult(
                    episode_id=item.episode_id,
                    data_version_id=item.data_version_id,
                    tier=item.tier,
                    task_id=task.task_id,
                    action="+".join(actions),
                    message=msg,
                )
            )
        except Exception as exc:
            failed_count += 1
            results.append(
                ModelQcSyncItemResult(
                    episode_id=item.episode_id,
                    data_version_id=item.data_version_id,
                    tier=item.tier,
                    task_id=task.task_id if task else None,
                    action="failed",
                    message=str(exc),
                )
            )

    return ModelQcSyncResponse(
        trimmed_count=trimmed_count,
        recovery_tagged_count=recovery_tagged_count,
        sku_tagged_count=sku_tagged_count,
        deletion_submitted_count=deletion_submitted_count,
        skipped_count=skipped_count,
        failed_count=failed_count,
        auto_approved_count=auto_approved_count,
        items=tuple(results),
    )




class QcEpisodeCandidate(BaseModel):
    model_config = ConfigDict(frozen=True)

    task_id: str
    dataset_id: str
    data_version_id: str
    episode_id: str
    label: str
    collection_task_id: str | None = None
    collection_task_code: str | None = None
    collection_task_name: str | None = None
    source_file_name: str | None = None
    source_display_name: str | None = None
    duration_sec: float | None = None
    annotation_status: str
    tag_count: int = 0
    excluded_frames: int = 0
    has_exclusions: bool = False
    uploads: tuple[ModelEpisodeUpload, ...] = ()


_QC_QUEUE = QUEUE_TASKS.format(
    columns="a.task_id,a.project_id,a.region_code,a.dataset_id,a.data_ref,a.status,"
    "a.current_revision,a.updated_at",
    predicate="a.project_id=%(project)s AND a.region_code=%(region)s AND a.data_ref IS NOT NULL "
    "AND a.dataset_id IS NOT NULL AND a.status IN ('DRAFT','NEEDS_REVISION','SUBMITTED','APPROVED')",
)
_QC_EPISODES_SQL = (
    admitted_upload_batches()
    + f"""
, queue AS ({_QC_QUEUE})
SELECT q.task_id,q.dataset_id,q.data_ref->>'data_version_id',
       q.data_ref #>> '{{identity,episode_id}}',q.queue_ordinal,q.queue_task_code,
       q.queue_task_name,q.collection_task_id,q.status,q.current_revision,
       coalesce(jsonb_array_length(r.tags),0),u.upload_batches,
       q.queue_source_path,q.queue_storage_prefix,q.queue_duration_ns,
       q.queue_capture_started_at,q.queue_capture_ended_at
FROM queue q
LEFT JOIN uploads u ON u.data_ref=q.data_ref
LEFT JOIN annotation.annotation_revisions r ON r.task_id=q.task_id AND r.revision=q.current_revision
ORDER BY q.updated_at DESC,q.task_id
"""
)


def _replay_excluded_frames(ops: list[tuple[int, str, int, int]], max_revision: int) -> int:
    intervals: list[tuple[int, int]] = []
    for rev, kind, start_step, end_step in ops:
        if rev <= 0 or rev > max_revision:
            continue
        if kind == "EXCLUDE":
            intervals = _add_interval(intervals, int(start_step), int(end_step))
        elif kind == "RESTORE":
            intervals = _subtract_interval(intervals, int(start_step), int(end_step))
    return sum(max(0, end - start) for start, end in intervals)


def _list_qc_episodes(
    repository: Any, organization_id: str, project_id: str, region_code: str
) -> list[QcEpisodeCandidate]:
    tx = getattr(repository, "transaction", None)
    if not callable(tx):
        return []
    with repository.transaction() as cursor:
        cursor.execute(
            _QC_EPISODES_SQL,
            dict(org=organization_id, project=project_id, region=region_code),
        )
        rows = cursor.fetchall()
        task_ids = [row[0] for row in rows if row[0]]
        ops_by_task: dict[str, list[tuple[int, str, int, int]]] = {}
        if task_ids:
            cursor.execute(
                """
                SELECT task_id, revision, kind, start_step, end_step
                FROM annotation.annotation_operations
                WHERE task_id = ANY(%s)
                ORDER BY task_id, revision, operation_sequence
                """,
                (task_ids,),
            )
            for tid, rev, kind, start_step, end_step in cursor.fetchall():
                ops_by_task.setdefault(tid, []).append(
                    (int(rev), str(kind), int(start_step), int(end_step))
                )
    items: list[QcEpisodeCandidate] = []
    for (
        task_id,
        dataset_id,
        data_version_id,
        episode_id,
        ordinal,
        code,
        task_name,
        collection_task_id,
        status,
        current_revision,
        tag_count,
        uploads,
        source_path,
        storage_prefix,
        duration_ns,
        started_at,
        ended_at,
    ) in rows:
        if not dataset_id or not data_version_id:
            continue
        source_file_name = decoded_source_name(source_path)
        source_display_name = readable_source_display_name(
            source_path, storage_prefix=storage_prefix, capture_started_at=started_at
        )
        label_source = source_display_name or source_file_name
        excluded = _replay_excluded_frames(
            ops_by_task.get(task_id, []), int(current_revision or 0)
        )
        items.append(
            QcEpisodeCandidate(
                task_id=task_id,
                dataset_id=dataset_id,
                data_version_id=data_version_id,
                episode_id=episode_id,
                label=(
                    annotation_task_label(ordinal, code, label_source)
                    if ordinal is not None or label_source is not None
                    else episode_id
                ),
                collection_task_id=collection_task_id,
                collection_task_code=code,
                collection_task_name=task_name,
                source_file_name=source_file_name,
                source_display_name=source_display_name,
                duration_sec=duration_seconds_from_ns(
                    duration_ns, started_at=started_at, ended_at=ended_at
                ),
                annotation_status=str(status),
                tag_count=int(tag_count or 0),
                excluded_frames=excluded,
                has_exclusions=excluded > 0,
                uploads=tuple(uploads or ()),
            )
        )
    return items


@router.get(
    "/episodes",
    operation_id="listModelQcEpisodes",
    response_model=list[QcEpisodeCandidate],
)
def list_model_qc_episodes(
    project_id: str,
    region_code: str,
    response: Response,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    packages: PackageServices,
) -> list[QcEpisodeCandidate]:
    response.headers["Cache-Control"] = "no-store"
    ScopeGuard.require(auth, project_id, region_code, organization_id)
    auth.require_capability("dataset.read", project_id, organization_id)
    auth.require_capability("annotation_task.read", project_id, organization_id)
    select_request_scope(project_id, region_code, organization_id=organization_id)
    repo = getattr(packages, "repository", None)
    return _list_qc_episodes(repo, organization_id, project_id, region_code)


@router.get(
    "/status",
    operation_id="getModelQcStatus",
    response_model=ModelQcStatusResponse,
)
def get_model_qc_status(
    project_id: str,
    region_code: str,
    request: Request,
    response: Response,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    packages: PackageServices,
) -> ModelQcStatusResponse:
    response.headers["Cache-Control"] = "no-store"
    ScopeGuard.require(auth, project_id, region_code, organization_id)
    auth.require_capability("dataset.read", project_id, organization_id)
    select_request_scope(project_id, region_code, organization_id=organization_id)
    _, _, status_info = _read_model_credentials(request, packages, organization_id, project_id)
    return ModelQcStatusResponse(**status_info)


@router.get(
    "/schemes",
    operation_id="listModelQcSchemes",
    response_model=list[ModelQcScheme],
)
def list_model_qc_schemes(
    project_id: str,
    region_code: str,
    response: Response,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    packages: PackageServices,
) -> list[ModelQcScheme]:
    response.headers["Cache-Control"] = "no-store"
    ScopeGuard.require(auth, project_id, region_code, organization_id)
    if not auth.has_capability("robot.read", project_id, organization_id):
        auth.require_capability("dataset.read", project_id, organization_id)
    select_request_scope(project_id, region_code, organization_id=organization_id)
    repo = getattr(packages, "repository", None)
    return ModelQcSchemeStore(repo, organization_id, project_id).list()


@router.put(
    "/schemes",
    operation_id="saveModelQcScheme",
    response_model=ModelQcScheme,
)
def save_model_qc_scheme(
    project_id: str,
    region_code: str,
    command: ModelQcScheme,
    response: Response,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    packages: PackageServices,
) -> ModelQcScheme:
    response.headers["Cache-Control"] = "no-store"
    ScopeGuard.require(auth, project_id, region_code, organization_id)
    if not auth.has_capability("quality.manage", project_id, organization_id):
        auth.require_capability("annotation.save", project_id, organization_id)
    select_request_scope(project_id, region_code, organization_id=organization_id)
    repo = getattr(packages, "repository", None)
    return ModelQcSchemeStore(repo, organization_id, project_id).save(command)


@router.delete(
    "/schemes/{scheme_name}",
    operation_id="deleteModelQcScheme",
    status_code=204,
)
def delete_model_qc_scheme(
    project_id: str,
    region_code: str,
    scheme_name: str,
    response: Response,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    packages: PackageServices,
) -> None:
    response.headers["Cache-Control"] = "no-store"
    ScopeGuard.require(auth, project_id, region_code, organization_id)
    if not auth.has_capability("quality.manage", project_id, organization_id):
        auth.require_capability("annotation.save", project_id, organization_id)
    select_request_scope(project_id, region_code, organization_id=organization_id)
    repo = getattr(packages, "repository", None)
    ModelQcSchemeStore(repo, organization_id, project_id).delete(scheme_name)


@router.post(
    "/jobs",
    operation_id="enqueueModelQcJob",
    response_model=ModelQcJobStatus,
    status_code=202,
)
def enqueue_model_qc_job(
    project_id: str,
    region_code: str,
    command: ModelQcConfig,
    request: Request,
    response: Response,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    packages: PackageServices,
) -> ModelQcJobStatus:
    response.headers["Cache-Control"] = "no-store"
    ScopeGuard.require(auth, project_id, region_code, organization_id)
    auth.require_capability("dataset.read", project_id, organization_id)
    if packages is None:
        raise problem(
            status=503,
            code="EPISODE_PACKAGES_UNAVAILABLE",
            title="Episode package service unavailable",
            detail="Episode package service is not configured.",
        )
    select_request_scope(project_id, region_code, organization_id=organization_id)
    model_cfg, api_key, _ = _read_model_credentials(
        request, packages, organization_id, project_id
    )
    now = time.time()
    job_id = f"mqc_{uuid4().hex[:16]}"
    cancel_event = threading.Event()
    job: dict[str, Any] = {
        "job_id": job_id,
        "scope": (organization_id, project_id, region_code),
        "status": "queued",
        "created_at": now,
        "updated_at": now,
        "processed": 0,
        "total": 0,
        "error": None,
        "config": command,
        "items": (),
        "report": None,
        "cancel_event": cancel_event,
    }
    job_store = ModelQcJobStore(
        getattr(packages, "repository", None), organization_id, project_id, region_code
    )
    with _JOB_LOCK:
        _JOBS[job_id] = job
        snapshot = _serialize_job(job)
    _persist_job_safe(job_store, snapshot)

    thread = threading.Thread(
        target=_execute_job,
        kwargs={
            "job_id": job_id,
            "organization_id": organization_id,
            "project_id": project_id,
            "region_code": region_code,
            "auth": auth,
            "packages": packages,
            "annotation_service": get_annotation_service(),
            "config": command,
            "model_config": model_cfg,
            "api_key": api_key,
            "cancel_event": cancel_event,
            "job_store": job_store,
        },
        daemon=True,
        name=f"model-qc-{job_id}",
    )
    thread.start()
    return snapshot


@router.get(
    "/jobs",
    operation_id="listModelQcJobs",
    response_model=list[ModelQcJobStatus],
)
def list_model_qc_jobs(
    project_id: str,
    region_code: str,
    response: Response,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    packages: PackageServices,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[ModelQcJobStatus]:
    response.headers["Cache-Control"] = "no-store"
    ScopeGuard.require(auth, project_id, region_code, organization_id)
    auth.require_capability("dataset.read", project_id, organization_id)
    select_request_scope(project_id, region_code, organization_id=organization_id)
    job_store = ModelQcJobStore(
        getattr(packages, "repository", None) if packages is not None else None,
        organization_id,
        project_id,
        region_code,
    )
    return job_store.list_recent(limit=limit)


@router.get(
    "/jobs/{job_id}",
    operation_id="getModelQcJob",
    response_model=ModelQcJobStatus,
)
def get_model_qc_job(
    project_id: str,
    region_code: str,
    job_id: str,
    response: Response,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    packages: PackageServices,
) -> ModelQcJobStatus:
    response.headers["Cache-Control"] = "no-store"
    ScopeGuard.require(auth, project_id, region_code, organization_id)
    auth.require_capability("dataset.read", project_id, organization_id)
    select_request_scope(project_id, region_code, organization_id=organization_id)
    job_store = ModelQcJobStore(
        getattr(packages, "repository", None) if packages is not None else None,
        organization_id,
        project_id,
        region_code,
    )
    snap = job_store.get(job_id)
    if snap is None:
        raise problem(
            status=404,
            code="MODEL_QC_JOB_NOT_FOUND",
            title="Model QC job not found",
            detail="未找到指定的模型质检任务。",
        )
    return snap


@router.post(
    "/jobs/{job_id}/cancel",
    operation_id="cancelModelQcJob",
    response_model=ModelQcJobStatus,
)
def cancel_model_qc_job(
    project_id: str,
    region_code: str,
    job_id: str,
    response: Response,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    packages: PackageServices,
) -> ModelQcJobStatus:
    response.headers["Cache-Control"] = "no-store"
    ScopeGuard.require(auth, project_id, region_code, organization_id)
    auth.require_capability("dataset.read", project_id, organization_id)
    select_request_scope(project_id, region_code, organization_id=organization_id)
    job_store = ModelQcJobStore(
        getattr(packages, "repository", None) if packages is not None else None,
        organization_id,
        project_id,
        region_code,
    )
    snap = job_store.mark_cancelled(job_id)
    if snap is None:
        raise problem(
            status=404,
            code="MODEL_QC_JOB_NOT_FOUND",
            title="Model QC job not found",
            detail="未找到指定的模型质检任务。",
        )
    return snap


@router.post(
    "/jobs/{job_id}/apply-l2-trim",
    operation_id="applyModelQcL2Trim",
    response_model=FrameTrimBatchResponse,
)
def apply_model_qc_l2_trim(
    project_id: str,
    region_code: str,
    job_id: str,
    response: Response,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    packages: PackageServices,
) -> FrameTrimBatchResponse:
    response.headers["Cache-Control"] = "no-store"
    ScopeGuard.require(auth, project_id, region_code, organization_id)
    auth.require_capability("dataset.read", project_id, organization_id)
    auth.require_capability("annotation_task.read", project_id, organization_id)
    auth.require_capability("annotation.save", project_id, organization_id)
    if packages is None:
        raise problem(
            status=503,
            code="EPISODE_PACKAGES_UNAVAILABLE",
            title="Episode package service unavailable",
            detail="Episode package service is not configured.",
        )
    select_request_scope(project_id, region_code, organization_id=organization_id)
    job_store = ModelQcJobStore(
        getattr(packages, "repository", None), organization_id, project_id, region_code
    )
    snap = job_store.get(job_id)
    if snap is None:
        raise problem(
            status=404,
            code="MODEL_QC_JOB_NOT_FOUND",
            title="Model QC job not found",
            detail="未找到指定的模型质检任务。",
        )
    cfg = snap.config
    items = snap.items
    version_ids = {
        item.data_version_id
        for item in items
        if item.tier != "Reject" and item.l2 is not None and item.l2.repaired
    }
    trim_request = FrameTrimRequest(
        dataset_ids=cfg.dataset_ids,
        threshold_rad=cfg.threshold_rad,
        head_buffer_frames=cfg.head_buffer_frames,
        tail_buffer_frames=cfg.tail_buffer_frames,
        velocity_threshold_rad_s=cfg.velocity_threshold_rad_s,
        tracking_max_err_rad=cfg.tracking_max_err_rad,
        mid_stall_seconds=cfg.mid_stall_seconds,
        reopen_approved=True,
    )
    select_request_scope(project_id, region_code, organization_id=organization_id)
    return apply_dataset_frame_trim(
        packages=packages,
        annotation_service=get_annotation_service(),
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        request=trim_request,
        only_version_ids=version_ids,
    )


@router.post(
    "/jobs/{job_id}/sync-to-annotation",
    operation_id="syncModelQcToAnnotation",
    response_model=ModelQcSyncResponse,
)
def sync_model_qc_to_annotation(
    project_id: str,
    region_code: str,
    job_id: str,
    command: ModelQcSyncRequest,
    response: Response,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    packages: PackageServices,
) -> ModelQcSyncResponse:
    response.headers["Cache-Control"] = "no-store"
    ScopeGuard.require(auth, project_id, region_code, organization_id)
    auth.require_capability("dataset.read", project_id, organization_id)
    auth.require_capability("annotation_task.read", project_id, organization_id)
    auth.require_capability("annotation.save", project_id, organization_id)
    if command.submit_reject_deletion:
        auth.require_capability("annotation.submit", project_id, organization_id)
    if command.effective_auto_approve:
        auth.require_capability("annotation.submit", project_id, organization_id)
        auth.require_capability("annotation.review", project_id, organization_id)
    if packages is None:
        raise problem(
            status=503,
            code="EPISODE_PACKAGES_UNAVAILABLE",
            title="Episode package service unavailable",
            detail="Episode package service is not configured.",
        )
    select_request_scope(project_id, region_code, organization_id=organization_id)
    job_store = ModelQcJobStore(
        getattr(packages, "repository", None), organization_id, project_id, region_code
    )
    snap = job_store.get(job_id)
    if snap is None:
        raise problem(
            status=404,
            code="MODEL_QC_JOB_NOT_FOUND",
            title="Model QC job not found",
            detail="未找到指定的模型质检任务。",
        )
    cfg = snap.config
    items = snap.items
    return sync_qc_items_to_annotation(
        packages=packages,
        annotation_service=get_annotation_service(),
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        dataset_ids=cfg.dataset_ids,
        items=items,
        request=command,
    )
