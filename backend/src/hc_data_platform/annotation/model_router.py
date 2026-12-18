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
    if not task.allowed_tags:
        raise failure(422, "MODEL_VOCABULARY_EMPTY", "请先为该采集任务的方案选择标签")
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
    config, key = store.credentials()
    package = packages.files.open(ref.identity, ref.data_version_id)
    if package.receipt.data != ref:
        raise failure(409, "MODEL_EPISODE_CHANGED", "Episode 版本与标注任务不一致")
    schema = service.get_bound_tag_schema(task_id, auth)
    predictions = predict(
        config, key, package, task.allowed_tags, guide, schema, method=body.method
    )
    names = {node.tag_id: node.display_name for node in schema.document.nodes}
    seen = {
        (tag.label or names.get(tag.tag_id), tag.start_step, tag.end_step) for tag in draft.tags
    }
    added = []
    for tag in predictions:
        interval = (tag.label, tag.start_step, tag.end_step)
        if interval not in seen:
            added.append(tag)
            seen.add(interval)
    revision = draft.revision
    if added:
        saved = service.save_draft(
            task_id,
            auth,
            (),
            tags=(*draft.tags, *added),
            expected_revision=draft.revision,
            if_match=if_match,
            client_mutation_id=f"model-annotation:{body.mutation_id}",
        )
        revision = saved.revision
    return InferenceResult(task_id=task_id, revision=revision, added=len(added))
