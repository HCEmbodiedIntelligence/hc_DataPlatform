"""Project model settings, reusable instructions and Episode pre-annotation."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request, Response
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from hc_data_platform.core.context import select_request_scope
from hc_data_platform.episode_store.dependencies import PackageServices
from hc_data_platform.episode_store.preview_access import authorize_episode_preview
from hc_data_platform.security.http import VerifiedAuth
from hc_data_platform.security.scope import ScopeGuard

from .model_episodes import ModelEpisode, model_episodes
from .model_inference import InferenceMethod, ModelConnection, completion, failure, predict
from .service import AnnotationService


class ModelConnectionStatus(BaseModel):
    revision: int
    config: ModelConnection | None


class ConnectionUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=0)
    config: ModelConnection
    api_key: SecretStr | None = Field(default=None, min_length=1, max_length=4096)


class Guide(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=128)
    revision: int = Field(ge=0)
    instructions: str = Field(min_length=1, max_length=12000)
    prompt: str = Field(min_length=1, max_length=12000)


def conflict():
    return failure(409, "MODEL_SETTINGS_CHANGED", "配置已更新，请刷新后重新选择")


class ProjectModelSettings:
    def __init__(self, repository, organization, project, encryption_key):
        self.db = repository
        self.scope = (organization, project)
        self.encryption_key = encryption_key

    def connection(self):
        with self.db.transaction() as cursor:
            cursor.execute(
                """SELECT revision, config FROM annotation.model_connections
                WHERE organization_id=%s AND project_id=%s""",
                self.scope,
            )
            row = cursor.fetchone()
        return {"revision": row[0], "config": row[1]} if row else {"revision": 0, "config": None}

    def credentials(self):
        with self.db.transaction() as cursor:
            cursor.execute(
                """SELECT config, pgp_sym_decrypt(api_key_ciphertext,%s)
                FROM annotation.model_connections WHERE organization_id=%s AND project_id=%s""",
                (self.encryption_key, *self.scope),
            )
            row = cursor.fetchone()
        if not row:
            raise failure(409, "MODEL_CONNECTION_MISSING", "请先在平台设置中配置当前项目的模型")
        return ModelConnection.model_validate(row[0]), row[1]

    def save_connection(self, update):
        key = update.api_key.get_secret_value() if update.api_key else None
        config = Jsonb(update.config.model_dump())
        with self.db.transaction() as cursor:
            if update.revision == 0:
                if not key:
                    raise failure(422, "MODEL_KEY_REQUIRED", "首次配置需要填写 API Key")
                cursor.execute(
                    """INSERT INTO annotation.model_connections
                    (organization_id,project_id,revision,config,api_key_ciphertext)
                    VALUES (%s,%s,1,%s,pgp_sym_encrypt(%s,%s))
                    ON CONFLICT DO NOTHING RETURNING revision""",
                    (*self.scope, config, key, self.encryption_key),
                )
            else:
                cursor.execute(
                    """SELECT config->>'endpoint' FROM annotation.model_connections
                    WHERE organization_id=%s AND project_id=%s AND revision=%s FOR UPDATE""",
                    (*self.scope, update.revision),
                )
                row = cursor.fetchone()
                if not row:
                    raise conflict()
                if row[0] != update.config.endpoint and not key:
                    raise failure(422, "MODEL_KEY_REQUIRED", "更换模型服务地址时请重新输入 API Key")
                cursor.execute(
                    """UPDATE annotation.model_connections SET revision=revision+1,
                    config=%s,
                    api_key_ciphertext=COALESCE(pgp_sym_encrypt(%s,%s),api_key_ciphertext)
                    WHERE organization_id=%s AND project_id=%s AND revision=%s
                    RETURNING revision""",
                    (config, key, self.encryption_key, *self.scope, update.revision),
                )
            saved = cursor.fetchone()
            if not saved:
                raise conflict()
        return {"revision": saved[0], "config": update.config}

    def guides(self):
        with self.db.transaction() as cursor:
            cursor.execute(
                """SELECT name,revision,instructions,prompt FROM annotation.model_annotation_guides
                WHERE organization_id=%s AND project_id=%s ORDER BY name""",
                self.scope,
            )
            return [
                Guide(name=name, revision=rev, instructions=rules, prompt=prompt)
                for name, rev, rules, prompt in cursor.fetchall()
            ]

    def get_guide(self, name, revision):
        with self.db.transaction() as cursor:
            cursor.execute(
                """SELECT instructions,prompt FROM annotation.model_annotation_guides
                WHERE organization_id=%s AND project_id=%s AND name=%s AND revision=%s""",
                (*self.scope, name, revision),
            )
            row = cursor.fetchone()
        if not row:
            raise conflict()
        return Guide(name=name, revision=revision, instructions=row[0], prompt=row[1])

    def save_guide(self, guide):
        with self.db.transaction() as cursor:
            if guide.revision == 0:
                cursor.execute(
                    """INSERT INTO annotation.model_annotation_guides
                    (organization_id,project_id,name,revision,instructions,prompt)
                    VALUES (%s,%s,%s,1,%s,%s)
                    ON CONFLICT DO NOTHING RETURNING revision""",
                    (*self.scope, guide.name, guide.instructions, guide.prompt),
                )
            else:
                cursor.execute(
                    """UPDATE annotation.model_annotation_guides
                    SET revision=revision+1,instructions=%s,prompt=%s
                    WHERE organization_id=%s AND project_id=%s AND name=%s AND revision=%s
                    RETURNING revision""",
                    (guide.instructions, guide.prompt, *self.scope, guide.name, guide.revision),
                )
            saved = cursor.fetchone()
            if not saved:
                raise conflict()
        return guide.model_copy(update={"revision": saved[0]})


router = APIRouter(prefix="/projects/{project_id}/regions/{region_code}/model-annotation")
Organization = Annotated[str, Header(alias="X-Organization-ID", min_length=1)]


async def settings(
    project_id: str,
    region_code: str,
    organization: Organization,
    auth: VerifiedAuth,
    request: Request,
    response: Response,
    packages: PackageServices,
):
    ScopeGuard.require(auth, project_id, region_code, organization)
    select_request_scope(project_id, region_code, organization_id=organization)
    response.headers["Cache-Control"] = "private, no-store"
    if packages is None:
        raise failure(503, "EPISODE_PACKAGES_UNAVAILABLE", "Episode 服务尚未配置")
    return ProjectModelSettings(
        packages.repository,
        organization,
        project_id,
        request.app.state.settings.data_source_credential_key.get_secret_value(),
    )


Settings = Annotated[ProjectModelSettings, Depends(settings)]


@router.get("/connection", response_model=ModelConnectionStatus)
def model_connection(store: Settings, auth: VerifiedAuth):
    auth.require_exact_platform_capability("platform.admin")
    return store.connection()


@router.put("/connection", response_model=ModelConnectionStatus)
def save_model_connection(body: ConnectionUpdate, store: Settings, auth: VerifiedAuth):
    auth.require_exact_platform_capability("platform.admin")
    return store.save_connection(body)


@router.post("/connection/test")
def test_model_connection(store: Settings, auth: VerifiedAuth):
    auth.require_exact_platform_capability("platform.admin")
    config, key = store.credentials()
    completion(config, key, [{"role": "user", "content": "Reply OK"}])
    return {"model": config.model}


@router.get("/episodes", response_model=list[ModelEpisode])
def list_model_episodes(
    project_id: str,
    region_code: str,
    organization: Organization,
    store: Settings,
    auth: VerifiedAuth,
):
    auth.require_capability("annotation_task.read", project_id, organization)
    return model_episodes(store.db, organization, project_id, region_code)


@router.get("/guides", response_model=list[Guide])
def model_guides(project_id: str, organization: Organization, store: Settings, auth: VerifiedAuth):
    auth.require_capability("annotation_task.read", project_id, organization)
    return store.guides()


@router.put("/guides", response_model=Guide)
def save_model_guide(
    project_id: str, organization: Organization, body: Guide, store: Settings, auth: VerifiedAuth
):
    auth.require_capability("annotation.save", project_id, organization)
    return store.save_guide(body)


class InferenceCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")
    guide: str | None = Field(default=None, min_length=1, max_length=128)
    guide_revision: int | None = Field(default=None, ge=1)
    expected_revision: int = Field(ge=0)
    mutation_id: UUID
    method: InferenceMethod = "sampled_frames"
    tag_scheme: str | None = Field(default=None, min_length=1, max_length=100)

    @model_validator(mode="after")
    def validate_guide(self):
        if (self.guide is None) != (self.guide_revision is None):
            raise ValueError("标注规范名称和版本须一并提供")
        if self.guide is None and self.method != "codex_rgb_video":
            raise ValueError("抽帧标注需要选择已保存的标注规范")
        return self


class InferenceResult(BaseModel):
    task_id: str
    revision: int
    added: int


def annotation_service():
    from .router import get_annotation_service

    return get_annotation_service()


@router.post("/tasks/{task_id}/run", response_model=InferenceResult)
def run_model_annotation(
    project_id: str,
    region_code: str,
    organization: Organization,
    task_id: str,
    body: InferenceCommand,
    store: Settings,
    auth: VerifiedAuth,
    packages: PackageServices,
    service: Annotated[AnnotationService, Depends(annotation_service)],
    if_match: str = Header(alias="If-Match"),
):
    auth.require_capability("annotation.save", project_id, organization)
    task = service.read_task(task_id, auth)
    ref = task.data_ref
    if ref is None or (task.project_id, task.region_code, ref.identity.organization_id) != (
        project_id,
        region_code,
        organization,
    ):
        raise failure(404, "MODEL_EPISODE_UNAVAILABLE", "选中的标注任务没有可用的 Episode")
    draft = service.get_draft(task_id, auth)
    if draft.revision != body.expected_revision or draft.etag != if_match:
        raise failure(409, "MODEL_DRAFT_CHANGED", "标注草稿已更新，请刷新后重试")
    if task.status.value not in {"DRAFT", "NEEDS_REVISION"}:
        raise failure(409, "MODEL_TASK_NOT_EDITABLE", "仅可对待标注或退回的 Episode 进行预标注")
    effective_tags: tuple[str, ...] = task.allowed_tags or ()
    if body.tag_scheme:
        from hc_data_platform.capture_schemes import tag_library
        from hc_data_platform.core.config import get_settings
        from hc_data_platform.core.dbapi import psycopg_connection_factory

        with psycopg_connection_factory(get_settings().postgres_dsn)() as db:
            matched = next(
                (s for s in tag_library.list_schemes(db, organization) if s.name == body.tag_scheme),
                None,
            )
        if matched is None:
            raise failure(422, "MODEL_TAG_SCHEME_UNKNOWN", f"未找到标注方案「{body.tag_scheme}」")
        effective_tags = matched.tags
    if not effective_tags:
        raise failure(422, "MODEL_VOCABULARY_EMPTY", "请先选择标注方案或在采集方案中选择标签")
    authorize_episode_preview(
        packages,
        auth,
        organization,
        project_id,
        region_code,
        task.dataset_id,
        episode_id=ref.identity.episode_id,
        version_id=ref.data_version_id,
    )
    guide = store.get_guide(body.guide, body.guide_revision) if body.guide is not None else None
    if guide is None and body.tag_scheme and (matched.instructions or matched.prompt):
        guide = Guide(
            name=matched.name,
            revision=1,
            instructions=matched.instructions or "根据标签候选按时间顺序标注画面中的动作片段。",
            prompt=matched.prompt or "观察动作起止与转折帧，返回左闭右开的帧区间。",
        )
    config, key = store.credentials()
    package = packages.files.open(ref.identity, ref.data_version_id)
    if package.receipt.data != ref:
        raise failure(409, "MODEL_EPISODE_CHANGED", "Episode 版本与标注任务不一致")
    schema = service.get_bound_tag_schema(task_id, auth)
    predictions = predict(
        config, key, package, effective_tags, guide, schema, method=body.method
    )
    # Refresh draft after slow model inference so overlapping runs do not 409.
    latest_draft = service.get_draft(task_id, auth)
    names = {node.tag_id: node.display_name for node in schema.document.nodes}
    existing = [
        (tag.label or names.get(tag.tag_id), tag.start_step, tag.end_step) for tag in latest_draft.tags
    ]
    incoming = [(tag.label, tag.start_step, tag.end_step) for tag in predictions]
    revision = latest_draft.revision
    if incoming != existing:
        saved = service.save_draft(
            task_id,
            auth,
            (),
            tags=tuple(predictions),
            expected_revision=latest_draft.revision,
            if_match=latest_draft.etag,
            client_mutation_id=f"model-annotation:{body.mutation_id}",
        )
        revision = saved.revision
    return InferenceResult(task_id=task_id, revision=revision, added=len(predictions))


# --- Background concurrent batch annotation queue (survives browser tab close) ---
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4 as _uuid4

import logging

from hc_data_platform.core.context import RequestContext, bind_request_context, reset_request_context

from .internal.model_job_store import (
    deserialize_auth_context,
    load_job_by_id,
    load_scope_jobs,
    load_unfinished_jobs_all_scopes,
    persist_job_locked,
    serialize_auth_context,
)

logger = logging.getLogger(__name__)

_JOB_LOCK = threading.Lock()
_JOB_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="model-ann")
_JOBS: dict[str, dict] = {}
_ACTIVE_TASKS: set[str] = set()
_MAX_JOBS = 20


class BatchJobCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_ids: list[str] = Field(min_length=1, max_length=2000)
    guide: str | None = Field(default=None, min_length=1, max_length=128)
    guide_revision: int | None = Field(default=None, ge=1)
    method: InferenceMethod = "codex_rgb_video"
    tag_scheme: str | None = Field(default=None, min_length=1, max_length=100)


class BatchJobRetryCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_ids: list[str] | None = Field(default=None, min_length=1, max_length=2000)
    include_cancelled: bool = False


class BatchJobItem(BaseModel):
    task_id: str
    status: str  # queued | running | done | failed | cancelled
    revision: int | None = None
    added: int | None = None
    error: str | None = None
    error_code: str | None = None
    attempts: int = 1


class BatchJobStatus(BaseModel):
    job_id: str
    created_at: float
    updated_at: float | None = None
    status: str  # running | done | cancelled
    method: str
    guide_name: str | None = None
    guide_revision: int | None = None
    tag_scheme: str | None = None
    total: int
    queued: int
    running: int
    succeeded: int
    failed: int
    cancelled: int
    items: list[BatchJobItem]


def _serialize_job(job: dict) -> BatchJobStatus:
    items = [BatchJobItem(**it) for it in job["items"].values()]
    queued = sum(1 for i in items if i.status == "queued")
    running = sum(1 for i in items if i.status == "running")
    succeeded = sum(1 for i in items if i.status == "done")
    failed = sum(1 for i in items if i.status == "failed")
    cancelled = sum(1 for i in items if i.status == "cancelled")
    state = "running" if (queued or running) else ("cancelled" if job.get("cancelled") else "done")
    return BatchJobStatus(
        job_id=job["job_id"],
        created_at=job["created_at"],
        updated_at=job.get("updated_at", job["created_at"]),
        status=state,
        method=job["method"],
        guide_name=job.get("guide_name"),
        guide_revision=job.get("guide_revision"),
        tag_scheme=job.get("tag_scheme"),
        total=len(items),
        queued=queued,
        running=running,
        succeeded=succeeded,
        failed=failed,
        cancelled=cancelled,
        items=items,
    )


def _run_job_item(
    *,
    job_id: str,
    task_id: str,
    organization: str,
    project_id: str,
    region_code: str,
    auth,
    packages,
    service: AnnotationService,
    config,
    key: str,
    guide,
    scheme_tags: tuple[str, ...] | None,
    method: InferenceMethod,
    attempt: int = 1,
):
    with _JOB_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            _ACTIVE_TASKS.discard(task_id)
            return
        item = job["items"].get(task_id)
        if not item or item.get("attempts", 1) != attempt:
            return
        if item["status"] == "cancelled" or job.get("cancelled"):
            if item["status"] == "queued":
                item["status"] = "cancelled"
                job["updated_at"] = time.time()
            _ACTIVE_TASKS.discard(task_id)
            return
        item["status"] = "running"
        job["updated_at"] = time.time()
        cancel_event = job.get("cancel_event")

    repo = getattr(packages, "repository", None)
    is_platform_admin = bool(
        hasattr(auth, "has_exact_platform_capability")
        and auth.has_exact_platform_capability("platform.admin")
    )
    req_ctx = RequestContext(
        organization_id=organization,
        project_id=project_id,
        region_code=region_code,
        subject_id=getattr(auth, "subject_id", None),
        request_id=str(_uuid4()),
        service_identity=bool(getattr(auth, "service_identity", False)),
        platform_admin=is_platform_admin,
    )
    token = bind_request_context(req_ctx)
    persist_job_locked(repo, _JOB_LOCK, job)
    try:
        task = service.read_task(task_id, auth)
        ref = task.data_ref
        if ref is None or (task.project_id, task.region_code, ref.identity.organization_id) != (
            project_id,
            region_code,
            organization,
        ):
            raise ValueError("选中的标注任务没有可用的 Episode")
        if task.status.value not in {"DRAFT", "NEEDS_REVISION"}:
            raise ValueError("仅可对待标注或退回的 Episode 进行预标注")
        effective_tags: tuple[str, ...] = scheme_tags if scheme_tags else (task.allowed_tags or ())
        if not effective_tags:
            raise ValueError("请先选择标注方案或在采集方案中选择标签")
        if task.assignee_id is None and not auth.has_capability("annotation_task.assign", project_id, organization):
            task = service.claim_task(task_id, auth, expected_revision=task.current_revision, if_match=task.etag)
        authorize_episode_preview(
            packages,
            auth,
            organization,
            project_id,
            region_code,
            task.dataset_id,
            episode_id=ref.identity.episode_id,
            version_id=ref.data_version_id,
        )
        package = packages.files.open(ref.identity, ref.data_version_id)
        if package.receipt.data != ref:
            raise ValueError("Episode 版本与标注任务不一致")
        schema = service.get_bound_tag_schema(task_id, auth)
        predictions = predict(
            config,
            key,
            package,
            effective_tags,
            guide,
            schema,
            method=method,
            cancel_event=cancel_event,
        )
        if (cancel_event is not None and cancel_event.is_set()) or job.get("cancelled"):
            with _JOB_LOCK:
                if item.get("attempts", 1) == attempt:
                    item["status"] = "cancelled"
                    job["updated_at"] = time.time()
            return
        latest_draft = service.get_draft(task_id, auth)
        names = {node.tag_id: node.display_name for node in schema.document.nodes}
        existing = [
            (tag.label or names.get(tag.tag_id), tag.start_step, tag.end_step)
            for tag in latest_draft.tags
        ]
        incoming = [(tag.label, tag.start_step, tag.end_step) for tag in predictions]
        revision = latest_draft.revision
        if incoming != existing:
            saved = service.save_draft(
                task_id,
                auth,
                (),
                tags=tuple(predictions),
                expected_revision=latest_draft.revision,
                if_match=latest_draft.etag,
                client_mutation_id=f"model-annotation:{_uuid4()}",
            )
            revision = saved.revision
        with _JOB_LOCK:
            if item.get("attempts", 1) == attempt:
                item["status"] = "done"
                item["revision"] = revision
                item["added"] = len(predictions)
                item["error"] = None
                item["error_code"] = None
                job["updated_at"] = time.time()
    except Exception as exc:
        if (cancel_event is not None and cancel_event.is_set()) or job.get("cancelled"):
            with _JOB_LOCK:
                if item.get("attempts", 1) == attempt:
                    item["status"] = "cancelled"
                    job["updated_at"] = time.time()
        else:
            problem_obj = getattr(exc, "problem", None)
            detail = getattr(problem_obj, "detail", None) or str(exc) or "预标注失败"
            error_code = getattr(problem_obj, "code", None)
            with _JOB_LOCK:
                if item.get("attempts", 1) == attempt:
                    item["status"] = "failed"
                    item["error"] = detail
                    item["error_code"] = error_code
                    job["updated_at"] = time.time()
    finally:
        with _JOB_LOCK:
            current_job = _JOBS.get(job_id)
            if not current_job or current_job["items"].get(task_id, {}).get("attempts", 1) == attempt:
                _ACTIVE_TASKS.discard(task_id)
        if current_job is not None:
            persist_job_locked(repo, _JOB_LOCK, current_job)
        reset_request_context(token)


@router.post("/jobs", response_model=BatchJobStatus, status_code=202)
def enqueue_model_annotation_job(
    project_id: str,
    region_code: str,
    organization: Organization,
    body: BatchJobCommand,
    store: Settings,
    auth: VerifiedAuth,
    packages: PackageServices,
    service: Annotated[AnnotationService, Depends(annotation_service)],
):
    auth.require_capability("annotation.save", project_id, organization)
    scheme_tags: tuple[str, ...] | None = None
    scheme_instructions = ""
    scheme_prompt = ""
    if body.tag_scheme:
        from hc_data_platform.capture_schemes import tag_library
        from hc_data_platform.core.config import get_settings
        from hc_data_platform.core.dbapi import psycopg_connection_factory

        with psycopg_connection_factory(get_settings().postgres_dsn)() as db:
            matched = next(
                (s for s in tag_library.list_schemes(db, organization) if s.name == body.tag_scheme),
                None,
            )
        if matched is None:
            raise failure(422, "MODEL_TAG_SCHEME_UNKNOWN", f"未找到标注方案「{body.tag_scheme}」")
        scheme_tags = matched.tags
        scheme_instructions = matched.instructions
        scheme_prompt = matched.prompt

    guide = (
        store.get_guide(body.guide, body.guide_revision)
        if body.guide is not None and body.guide_revision is not None
        else None
    )
    if guide is None and body.tag_scheme and (scheme_instructions or scheme_prompt):
        guide = Guide(
            name=body.tag_scheme,
            revision=1,
            instructions=scheme_instructions or "根据标签候选按时间顺序标注画面中的动作片段。",
            prompt=scheme_prompt or "观察动作起止与转折帧，返回左闭右开的帧区间。",
        )
    if guide is None and body.method != "codex_rgb_video":
        raise failure(422, "MODEL_GUIDE_REQUIRED", "抽帧标注需要选择标注规范或带提示词的标注方案")

    config, key = store.credentials()
    unique_ids = list(dict.fromkeys(body.task_ids))
    job_id = str(_uuid4())
    scope = (organization, project_id, region_code)
    with _JOB_LOCK:
        to_submit = [tid for tid in unique_ids if tid not in _ACTIVE_TASKS]
        if not to_submit:
            raise failure(409, "MODEL_TASKS_ALREADY_RUNNING", "所选 Episode 正在后台标注中，请稍候查看进度")
        for tid in to_submit:
            _ACTIVE_TASKS.add(tid)
        now = time.time()
        job = {
            "job_id": job_id,
            "scope": scope,
            "created_at": now,
            "updated_at": now,
            "method": body.method,
            "guide_name": guide.name if guide else None,
            "guide_revision": guide.revision if guide else None,
            "guide": guide,
            "scheme_tags": scheme_tags,
            "tag_scheme": body.tag_scheme,
            "cancelled": False,
            "cancel_event": threading.Event(),
            "persist_lock": threading.Lock(),
            "auth_snapshot": serialize_auth_context(auth),
            "items": {
                tid: {
                    "task_id": tid,
                    "status": "queued",
                    "attempts": 1,
                    "error": None,
                    "error_code": None,
                    "revision": None,
                    "added": None,
                }
                for tid in to_submit
            },
        }
        _JOBS[job_id] = job
        # Keep only the most recent _MAX_JOBS completed/active jobs in memory.
        while len(_JOBS) > _MAX_JOBS:
            oldest = min(_JOBS.values(), key=lambda j: j.get("updated_at", j["created_at"]))
            del _JOBS[oldest["job_id"]]
        snapshot = _serialize_job(job)

    persist_job_locked(getattr(packages, "repository", None), _JOB_LOCK, job)

    for tid in to_submit:
        _JOB_EXECUTOR.submit(
            _run_job_item,
            job_id=job_id,
            task_id=tid,
            organization=organization,
            project_id=project_id,
            region_code=region_code,
            auth=auth,
            packages=packages,
            service=service,
            config=config,
            key=key,
            guide=guide,
            scheme_tags=scheme_tags,
            method=body.method,
            attempt=1,
        )
    return snapshot


@router.get("/jobs", response_model=list[BatchJobStatus])
def list_model_annotation_jobs(
    project_id: str,
    region_code: str,
    organization: Organization,
    store: Settings,
    auth: VerifiedAuth,
):
    auth.require_capability("annotation_task.read", project_id, organization)
    scope = (organization, project_id, region_code)
    repo = getattr(store, "db", None)
    persisted: list[dict] = []
    if repo is not None:
        try:
            persisted = load_scope_jobs(repo, scope, Guide, limit=20)
        except Exception:
            logger.warning("Failed to load persisted model annotation jobs for %s", scope, exc_info=True)
    with _JOB_LOCK:
        merged: dict[str, dict] = {j["job_id"]: j for j in persisted}
        for j in _JOBS.values():
            if j["scope"] == scope:
                merged[j["job_id"]] = j
        matching = sorted(
            merged.values(),
            key=lambda j: j.get("updated_at", j["created_at"]),
            reverse=True,
        )
        return [_serialize_job(j) for j in matching[:10]]


def _hydrate_job_if_missing(repo, scope: tuple[str, str, str], job_id: str) -> dict | None:
    with _JOB_LOCK:
        existing = _JOBS.get(job_id)
        if existing is not None:
            return existing if existing["scope"] == scope else None
    loaded = None
    if repo is not None:
        try:
            loaded = load_job_by_id(repo, scope, job_id, Guide)
        except Exception:
            logger.warning("Failed to load model annotation job %s", job_id, exc_info=True)
    if loaded is None:
        return None
    with _JOB_LOCK:
        existing = _JOBS.get(job_id)
        if existing is not None:
            return existing if existing["scope"] == scope else None
        _JOBS[job_id] = loaded
        return loaded


@router.post("/jobs/{job_id}/cancel", response_model=BatchJobStatus)
def cancel_model_annotation_job(
    project_id: str,
    region_code: str,
    organization: Organization,
    job_id: str,
    store: Settings,
    auth: VerifiedAuth,
):
    auth.require_capability("annotation.save", project_id, organization)
    scope = (organization, project_id, region_code)
    repo = getattr(store, "db", None)
    _hydrate_job_if_missing(repo, scope, job_id)
    with _JOB_LOCK:
        job = _JOBS.get(job_id)
        if not job or job["scope"] != scope:
            raise failure(404, "MODEL_JOB_NOT_FOUND", "未找到该后台标注任务")
        job["cancelled"] = True
        if job.get("cancel_event"):
            job["cancel_event"].set()
        for tid, item in job["items"].items():
            if item["status"] in {"queued", "running"}:
                item["status"] = "cancelled"
                _ACTIVE_TASKS.discard(tid)
        job["updated_at"] = time.time()
        snapshot = _serialize_job(job)
    persist_job_locked(repo, _JOB_LOCK, job)
    return snapshot


@router.post("/jobs/{job_id}/retry", response_model=BatchJobStatus, status_code=202)
def retry_model_annotation_job(
    project_id: str,
    region_code: str,
    organization: Organization,
    job_id: str,
    store: Settings,
    auth: VerifiedAuth,
    packages: PackageServices,
    service: Annotated[AnnotationService, Depends(annotation_service)],
    body: BatchJobRetryCommand | None = None,
):
    auth.require_capability("annotation.save", project_id, organization)
    config, key = store.credentials()
    scope = (organization, project_id, region_code)
    repo = getattr(packages, "repository", None) or getattr(store, "db", None)
    _hydrate_job_if_missing(repo, scope, job_id)
    with _JOB_LOCK:
        job = _JOBS.get(job_id)
        if not job or job["scope"] != scope:
            raise failure(404, "MODEL_JOB_NOT_FOUND", "未找到该后台标注任务")
        if body and body.task_ids:
            unique_ids = list(dict.fromkeys(body.task_ids))
            candidates = [
                tid
                for tid in unique_ids
                if tid in job["items"] and job["items"][tid]["status"] in {"failed", "cancelled"}
            ]
        else:
            eligible = {"failed", "cancelled"} if (body and body.include_cancelled) else {"failed"}
            candidates = [
                tid for tid, item in job["items"].items() if item["status"] in eligible
            ]
        if not candidates:
            raise failure(422, "MODEL_RETRY_NO_ELIGIBLE_TASKS", "当前批次没有可重试的失败项")
        to_submit = [tid for tid in candidates if tid not in _ACTIVE_TASKS]
        if not to_submit:
            raise failure(409, "MODEL_TASKS_ALREADY_RUNNING", "所选 Episode 正在后台标注中，请稍候查看进度")
        if job.get("cancelled"):
            job["cancelled"] = False
            job["cancel_event"] = threading.Event()
        submitted: list[tuple[str, int]] = []
        for tid in to_submit:
            _ACTIVE_TASKS.add(tid)
            item = job["items"][tid]
            item["status"] = "queued"
            item["error"] = None
            item["error_code"] = None
            item["attempts"] = int(item.get("attempts", 1)) + 1
            submitted.append((tid, item["attempts"]))
        job["updated_at"] = time.time()
        snapshot = _serialize_job(job)
        guide = job.get("guide")
        scheme_tags = job.get("scheme_tags")
        method = job["method"]

    persist_job_locked(repo, _JOB_LOCK, job)

    for tid, attempt in submitted:
        _JOB_EXECUTOR.submit(
            _run_job_item,
            job_id=job_id,
            task_id=tid,
            organization=organization,
            project_id=project_id,
            region_code=region_code,
            auth=auth,
            packages=packages,
            service=service,
            config=config,
            key=key,
            guide=guide,
            scheme_tags=scheme_tags,
            method=method,
            attempt=attempt,
        )
    return snapshot



def recover_unfinished_model_annotation_jobs(packages, service, encryption_key: str) -> int:
    """Resume persisted queued/running model annotation jobs after an API restart."""
    repo = getattr(packages, "repository", None) if packages is not None else None
    if repo is None:
        return 0
    boot_token = bind_request_context(
        RequestContext(
            organization_id="",
            project_id="__model_job_recovery__",
            region_code="global",
            subject_id="system:model-job-recovery",
            service_identity=True,
            platform_admin=True,
        )
    )
    try:
        unfinished = load_unfinished_jobs_all_scopes(repo, Guide, limit=50)
    finally:
        reset_request_context(boot_token)

    recovered_jobs = 0
    recovered_items = 0
    for job in unfinished:
        job_id = job["job_id"]
        organization, project_id, region_code = job["scope"]
        with _JOB_LOCK:
            if job_id in _JOBS:
                continue
            _JOBS[job_id] = job
            pending: list[tuple[str, int]] = []
            for tid, item in job["items"].items():
                if item.get("status") in {"queued", "running"}:
                    item["status"] = "queued"
                    _ACTIVE_TASKS.add(tid)
                    pending.append((tid, int(item.get("attempts", 1))))
            if not pending:
                continue
            job["updated_at"] = time.time()
            guide = job.get("guide")
            scheme_tags = job.get("scheme_tags")
            method = job["method"]

        auth_data = job.get("auth_snapshot") or {}
        try:
            auth = deserialize_auth_context(auth_data)
        except Exception as exc:
            msg = f"服务重启后自动恢复失败：{exc}，请点击重试"
            with _JOB_LOCK:
                for tid, _ in pending:
                    item = job["items"].get(tid)
                    if item and item.get("status") in {"queued", "running"}:
                        item["status"] = "failed"
                        item["error"] = msg
                        item["error_code"] = "MODEL_JOB_RECOVERY_FAILED"
                    _ACTIVE_TASKS.discard(tid)
                job["updated_at"] = time.time()
            err_token = bind_request_context(
                RequestContext(
                    organization_id=organization,
                    project_id=project_id,
                    region_code=region_code,
                    subject_id="system:model-job-recovery",
                    service_identity=True,
                    platform_admin=True,
                )
            )
            try:
                persist_job_locked(repo, _JOB_LOCK, job)
            finally:
                reset_request_context(err_token)
            continue

        is_admin = bool(
            hasattr(auth, "has_exact_platform_capability")
            and auth.has_exact_platform_capability("platform.admin")
        )
        job_token = bind_request_context(
            RequestContext(
                organization_id=organization,
                project_id=project_id,
                region_code=region_code,
                subject_id=auth.subject_id,
                service_identity=bool(auth.service_identity),
                platform_admin=is_admin,
            )
        )
        try:
            try:
                config, key = ProjectModelSettings(
                    repo, organization, project_id, encryption_key
                ).credentials()
            except Exception as exc:
                detail = getattr(getattr(exc, "problem", None), "detail", None) or str(exc)
                msg = f"服务重启后自动恢复失败：{detail}，请点击重试"
                with _JOB_LOCK:
                    for tid, _ in pending:
                        item = job["items"].get(tid)
                        if item and item.get("status") in {"queued", "running"}:
                            item["status"] = "failed"
                            item["error"] = msg
                            item["error_code"] = "MODEL_JOB_RECOVERY_FAILED"
                        _ACTIVE_TASKS.discard(tid)
                    job["updated_at"] = time.time()
                persist_job_locked(repo, _JOB_LOCK, job)
                continue

            persist_job_locked(repo, _JOB_LOCK, job)
        finally:
            reset_request_context(job_token)

        for tid, attempt in pending:
            _JOB_EXECUTOR.submit(
                _run_job_item,
                job_id=job_id,
                task_id=tid,
                organization=organization,
                project_id=project_id,
                region_code=region_code,
                auth=auth,
                packages=packages,
                service=service,
                config=config,
                key=key,
                guide=guide,
                scheme_tags=scheme_tags,
                method=method,
                attempt=attempt,
            )
        recovered_jobs += 1
        recovered_items += len(pending)

    logger.info(
        "Model annotation job recovery complete: recovered_jobs=%d recovered_items=%d",
        recovered_jobs,
        recovered_items,
    )
    return recovered_jobs
