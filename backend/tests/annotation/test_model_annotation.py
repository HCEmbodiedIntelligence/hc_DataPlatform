import asyncio
import json
import os
from contextlib import nullcontext
from types import SimpleNamespace
from uuid import uuid4

import av
import httpx
import numpy as np
import psycopg
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError

from hc_data_platform.annotation import InMemoryAnnotationService, codex_video, model_inference
from hc_data_platform.annotation.model_router import InferenceCommand, annotation_service
from hc_data_platform.annotation.models import TagSchemaDocument
from hc_data_platform.annotation.router import get_annotation_service, router
from hc_data_platform.core.context import (
    RequestContext,
    bind_request_context,
    reset_request_context,
)
from hc_data_platform.core.errors import ProblemException
from hc_data_platform.core.migrations import apply_migrations
from hc_data_platform.data_formats.lerobot_layout import DATA_PATH
from hc_data_platform.episode_store.models import DataVersionRef, EpisodeIdentity
from hc_data_platform.episode_store.postgres import PostgresEpisodeStore
from hc_data_platform.security import AuthContext


@pytest.mark.parametrize(
    "span",
    [
        {"label_id": 2, "start_step": 0, "end_step": 2},
        {"label_id": 1, "start_step": 1, "end_step": 1},
        {"label_id": 1, "start_step": 0, "end_step": 3},
        {"label_id": True, "start_step": 0, "end_step": 2},
    ],
)
def test_invalid_prediction_rejects_entire_response(span):
    valid = {"label_id": 1, "start_step": 0, "end_step": 2}
    with pytest.raises(ProblemException, match="MODEL_ANNOTATION_INVALID"):
        model_inference.parse_tags(json.dumps({"segments": [valid, span]}), {1: "拿取"}, 2)


@pytest.mark.parametrize(
    ("path", "request_path"),
    [
        ("", "/v1/chat/completions"),
        ("/", "/v1/chat/completions"),
        ("/v1", "/v1/chat/completions"),
        ("/v1/", "/v1/chat/completions"),
        ("/v1/chat/completions", "/v1/chat/completions"),
        ("/custom/inference/", "/custom/inference/"),
        ("//another.test/inference", "//another.test/inference"),
    ],
)
def test_completion_sends_to_project_provider(monkeypatch, path, request_path):
    origin = "https://provider.test:8443"
    config = model_inference.ModelConnection(endpoint=origin + path, model="vision")

    def provider(request):
        assert request.method == "POST"
        assert str(request.url) == origin + request_path
        assert request.headers["Authorization"] == "Bearer test-key"
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    client_class = httpx.Client
    monkeypatch.setattr(
        model_inference.httpx,
        "Client",
        lambda **kw: client_class(transport=httpx.MockTransport(provider), **kw),
    )
    assert (
        model_inference.completion(config, "test-key", [{"role": "user", "content": "ping"}])
        == "OK"
    )
    assert config.model_dump()["endpoint"] == origin + path


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"method": "sampled_frames"},
        {"method": "codex_rgb_video", "guide": "half"},
        {"method": "codex_rgb_video", "guide_revision": 1},
    ],
)
def test_run_requires_consistent_guide(fields):
    with pytest.raises(ValidationError):
        InferenceCommand(expected_revision=1, mutation_id=uuid4(), **fields)


def test_codex_maps_sparse_media_boundaries_to_annotation_steps(tmp_path, monkeypatch):
    parquet = tmp_path / "steps.parquet"
    pq.write_table(pa.table({"hc.video_frame_index": [1, 3, 6, 8]}), parquet)
    video_path = tmp_path / "rgb.mp4"
    video_path.write_bytes(b"fake-mp4")
    meta = {"hc.media_frame_count": 9, "fps": 30, "features": {"rgb": {"dtype": "video"}}}
    package = SimpleNamespace(
        receipt=SimpleNamespace(data=SimpleNamespace(frame_count=4)),
        document=lambda _: meta,
        file=lambda path: nullcontext(parquet if path == DATA_PATH else video_path),
    )

    def run(**kw):
        assert kw["frame_count"] == 9 and kw["fps"] == 30
        assert kw["video_path"] != video_path
        assert kw["video_path"].read_bytes() == b"fake-mp4"
        return json.dumps(
            {
                "segments": [
                    {"label_id": 1, "start_step": 3, "end_step": 8},
                    {"label_id": 1, "start_step": 4, "end_step": 6},
                ]
            }
        )

    monkeypatch.setattr(codex_video, "run_video_annotation", run)
    tags = model_inference.predict(
        model_inference.ModelConnection(endpoint="https://provider.test", model="vision"),
        "test-key",
        package,
        ["Pick"],
        None,
        SimpleNamespace(document=TagSchemaDocument(nodes=())),
        method="codex_rgb_video",
    )
    assert [(tag.label, tag.start_step, tag.end_step) for tag in tags] == [("Pick", 1, 3)]


@pytest.mark.integration
def test_reuse_project_settings_and_read_generated_episode_draft(tmp_path, monkeypatch):
    dsn = os.getenv("HC_ANNOTATION_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("requires isolated PostgreSQL")
    asyncio.run(apply_migrations(dsn))
    project = "vision-" + uuid4().hex
    org, region = "org", "cn-test"
    identity = EpisodeIdentity(
        organization_id=org,
        project_id=project,
        region_code=region,
        dataset_id="dataset",
        rollout_id="rollout",
        episode_id="episode",
    )
    ref = DataVersionRef(
        identity=identity,
        data_version_id="data",
        version=1,
        content_hash="f" * 64,
        schema_snapshot_id="schema",
        package_prefix="test",
        frame_count=4,
    )
    service = InMemoryAnnotationService(allowed_tags=("拿取", "放置"))
    service.create_task(
        task_id="task",
        project_id=project,
        region_code=region,
        dataset_id="dataset",
        dataset_version=1,
        rollout_id="rollout",
        data_ref=ref,
        base_step_count=4,
    )
    auth = AuthContext(
        subject_id="admin",
        project_ids=frozenset({project}),
        region_codes=frozenset({region}),
        organization_ids=frozenset({org}),
        organization_scope_triples=frozenset({(org, project, region)}),
        capabilities=frozenset({"platform.admin"}),
    )
    video_path = tmp_path / "camera.mp4"
    with av.open(str(video_path), "w") as video:
        stream = video.add_stream("mpeg4", rate=10)
        stream.width = stream.height = 16
        for step in range(4):
            frame = av.VideoFrame.from_ndarray(
                np.full((16, 16, 3), step * 50, dtype=np.uint8), format="rgb24"
            )
            video.mux(stream.encode(frame))
        video.mux(stream.encode())
    package = SimpleNamespace(
        receipt=SimpleNamespace(data=ref),
        file=lambda _: nullcontext(video_path),
        document=lambda _: {"features": {"front": {"dtype": "video", "info": {}}}},
    )
    repository = PostgresEpisodeStore(lambda: psycopg.connect(dsn))
    app = FastAPI()
    app.include_router(router)
    app.state.settings = SimpleNamespace(data_source_credential_key=SecretStr("test-only"))
    app.state.episode_packages = SimpleNamespace(
        repository=repository, files=SimpleNamespace(open=lambda *_: package)
    )
    app.dependency_overrides[annotation_service] = lambda: service
    app.dependency_overrides[get_annotation_service] = lambda: service

    @app.middleware("http")
    async def authenticate(request, call_next):
        request.state.auth_context = auth
        token = bind_request_context(
            RequestContext(organization_id=org, project_id=project, region_code=region)
        )
        try:
            return await call_next(request)
        finally:
            reset_request_context(token)

    @app.exception_handler(ProblemException)
    async def error_handler(request, exc):
        return JSONResponse(
            status_code=exc.problem.status, content=exc.problem.model_dump(mode="json")
        )

    span = {"label_id": 1, "start_step": 0, "end_step": 3}

    def provider(request):
        assert request.headers["Authorization"] == "Bearer test-provider-key"
        body = json.loads(request.content)
        content = body["messages"][-1]["content"]
        assert json.loads(content[0]["text"])["标签候选"] == {"1": "拿取", "2": "放置"}
        assert sum(item["type"] == "image_url" for item in content) == 4
        return httpx.Response(
            200, json={"choices": [{"message": {"content": json.dumps({"segments": [span]})}}]}
        )

    client_class = httpx.Client
    monkeypatch.setattr(
        model_inference.httpx,
        "Client",
        lambda **kw: client_class(transport=httpx.MockTransport(provider), **kw),
    )
    headers = {"X-Organization-ID": org, "X-Project-ID": project, "X-Region-Code": region}
    base = f"/api/v1/projects/{project}/regions/{region}/model-annotation"
    task_path = "/api/v1/annotation-tasks/task"
    with TestClient(app, headers=headers) as client:
        cfg = {"endpoint": "https://example.test/chat/completions", "model": "vision"}
        response = client.put(
            base + "/connection",
            json={"revision": 0, "config": cfg, "api_key": "test-provider-key"},
        )
        assert response.status_code == 200, response.text
        assert "test-provider-key" not in client.get(base + "/connection").text
        assert (
            client.put(base + "/connection", json={"revision": 1, "config": cfg}).status_code == 200
        )
        assert (
            client.put(base + "/connection", json={"revision": 1, "config": cfg}).status_code == 409
        )
        guide = {
            "name": "流程",
            "revision": 0,
            "instructions": "标记完整动作",
            "prompt": "按帧观察",
        }
        assert client.put(base + "/guides", json=guide).json()["revision"] == 1
        assert client.get(base + "/guides").json()[0]["prompt"] == guide["prompt"]
        claimed = client.post(task_path + "/claim")
        assert claimed.status_code == 200, claimed.text
        etag = claimed.headers["etag"]
        human = {
            "label": "放置",
            "annotation_id": "human",
            "tag_id": "local",
            "path": ["local"],
            "start_step": 3,
            "end_step": 4,
        }
        response = client.post(
            task_path + "/revisions",
            json={
                "expected_revision": 0,
                "client_mutation_id": "manual",
                "operations": [],
                "tags": [human],
            },
            headers={"If-Match": etag},
        )
        assert response.status_code == 201, response.text
        queue = f"/api/v1/projects/{project}/annotation-tasks"
        assert client.get(queue).json()[0]["current_tag_labels"] == ["放置"]
        command = {
            "guide": "流程",
            "guide_revision": 1,
            "expected_revision": 1,
            "mutation_id": str(uuid4()),
        }
        etag = response.headers["etag"]
        response = client.post(base + "/tasks/task/run", json=command, headers={"If-Match": etag})
        assert response.status_code == 200, response.text
        assert response.json() == {"task_id": "task", "added": 1, "revision": 2}
        assert (
            client.post(
                base + "/tasks/task/run", json=command, headers={"If-Match": etag}
            ).status_code
            == 409
        )
        draft = client.get(task_path + "/draft")
        assert [(t["label"], t["start_step"], t["end_step"]) for t in draft.json()["tags"]] == [
            ("放置", 3, 4),
            ("拿取", 0, 3),
        ]
        command.update(expected_revision=2, mutation_id=str(uuid4()))
        assert (
            client.post(
                base + "/tasks/task/run", json=command, headers={"If-Match": draft.headers["etag"]}
            ).json()["added"]
            == 0
        )
        span["label_id"] = 3
        assert (
            client.post(
                base + "/tasks/task/run", json=command, headers={"If-Match": draft.headers["etag"]}
            ).status_code
            == 422
        )
        assert client.get(task_path + "/draft").json()["revision"] == 2
        assert set(client.get(queue).json()[0]["current_tag_labels"]) == {"拿取", "放置"}
        tags = draft.json()["tags"]
        tags[1]["label"] = "放置"
        response = client.post(
            task_path + "/revisions",
            json={
                "expected_revision": 2,
                "client_mutation_id": "correction",
                "operations": [],
                "tags": tags,
            },
            headers={"If-Match": draft.headers["etag"]},
        )
        assert response.status_code == 201, response.text
        assert client.get(queue).json()[0]["current_tag_labels"] == ["放置"]


def _make_batch_job_client(monkeypatch, *, predict_fn):
    from hc_data_platform.annotation import model_router
    from hc_data_platform.annotation.model_inference import ModelConnection
    from hc_data_platform.annotation.models import AnnotationTag

    org, project, region = "org-retry", "proj-retry", "cn-bj"
    auth = AuthContext(
        subject_id="alice",
        project_ids=frozenset({project}),
        region_codes=frozenset({region}),
        organization_ids=frozenset({org}),
        organization_scope_triples=frozenset({(org, project, region)}),
        capabilities=frozenset({"annotation_task.read", "annotation.save", "annotation_task.assign"}),
    )

    class FakeRef:
        def __init__(self, ep):
            self.identity = SimpleNamespace(organization_id=org, episode_id=ep)
            self.data_version_id = "v1"
            self.frame_count = 4

    refs = {"task-1": FakeRef("ep-1"), "task-2": FakeRef("ep-2")}
    tasks = {
        tid: SimpleNamespace(
            task_id=tid,
            project_id=project,
            region_code=region,
            dataset_id="ds-1",
            data_ref=ref,
            status=SimpleNamespace(value="DRAFT"),
            allowed_tags=("拿取",),
            assignee_id="alice",
            current_revision=0,
            etag="rev0",
        )
        for tid, ref in refs.items()
    }
    drafts = {tid: SimpleNamespace(revision=0, etag="rev0", tags=()) for tid in refs}

    class FakeService:
        def read_task(self, task_id, _auth):
            return tasks[task_id]

        def get_bound_tag_schema(self, _task_id, _auth):
            return SimpleNamespace(document=TagSchemaDocument(nodes=()))

        def get_draft(self, task_id, _auth):
            return drafts[task_id]

        def save_draft(self, task_id, _auth, _ops, *, tags, expected_revision, if_match, client_mutation_id):
            saved = SimpleNamespace(revision=expected_revision + 1, etag=f"rev{expected_revision + 1}", tags=tags)
            drafts[task_id] = saved
            return saved

    class FakeStore:
        def get_guide(self, name, revision):
            return model_router.Guide(name=name, revision=revision, instructions="说明", prompt="提示")

        def credentials(self):
            return ModelConnection(endpoint="https://provider.test", model="vision"), "test-key"

    class FakeFiles:
        def open(self, identity, _version_id):
            tid = "task-1" if identity.episode_id == "ep-1" else "task-2"
            return SimpleNamespace(receipt=SimpleNamespace(data=refs[tid]))

    service = FakeService()
    store = FakeStore()
    packages = SimpleNamespace(files=FakeFiles(), repository=None)

    monkeypatch.setattr(model_router, "authorize_episode_preview", lambda *a, **kw: None)
    monkeypatch.setattr(model_router, "predict", predict_fn)

    app = FastAPI()
    app.include_router(model_router.router, prefix="/api/v1")
    app.state.settings = SimpleNamespace(data_source_credential_key=SecretStr("k"))
    app.state.episode_packages = packages
    app.dependency_overrides[model_router.settings] = lambda: store
    app.dependency_overrides[annotation_service] = lambda: service

    @app.middleware("http")
    async def authenticate(request, call_next):
        request.state.auth_context = auth
        token = bind_request_context(
            RequestContext(organization_id=org, project_id=project, region_code=region)
        )
        try:
            return await call_next(request)
        finally:
            reset_request_context(token)

    @app.exception_handler(ProblemException)
    async def error_handler(request, exc):
        return JSONResponse(
            status_code=exc.problem.status, content=exc.problem.model_dump(mode="json")
        )

    headers = {"X-Organization-ID": org, "X-Project-ID": project, "X-Region-Code": region}
    base = f"/api/v1/projects/{project}/regions/{region}/model-annotation"
    tag = AnnotationTag(
        annotation_id="a1",
        tag_id="t1",
        path=("t1",),
        label="拿取",
        start_step=0,
        end_step=2,
    )
    return app, model_router, base, headers, tag


def _wait_for_job_done(client, base, job_id, timeout=5.0):
    import time as _time

    deadline = _time.monotonic() + timeout
    while _time.monotonic() < deadline:
        jobs = client.get(base + "/jobs").json()
        job = next(j for j in jobs if j["job_id"] == job_id)
        if job["status"] != "running":
            return job
        _time.sleep(0.02)
    raise AssertionError(f"job {job_id} did not finish in {timeout}s")


def test_batch_job_retry_failed_and_single_item(monkeypatch):
    from hc_data_platform.core.errors import problem

    should_fail = {"ep-2": True}
    tag_holder = []

    def fake_predict(_cfg, _key, pkg, _labels, _guide, _schema, *, method, cancel_event=None):
        ep = pkg.receipt.data.identity.episode_id
        if should_fail.get(ep):
            raise problem(status=504, code="MODEL_VIDEO_TIMEOUT", title="Model annotation", detail="模型视频标注超时")
        return list(tag_holder)

    app, model_router, base, headers, tag = _make_batch_job_client(monkeypatch, predict_fn=fake_predict)
    tag_holder.append(tag)
    try:
        with TestClient(app, headers=headers) as client:
            created = client.post(
                base + "/jobs",
                json={"task_ids": ["task-1", "task-2"], "method": "codex_rgb_video"},
            )
            assert created.status_code == 202, created.text
            job_id = created.json()["job_id"]

            finished = _wait_for_job_done(client, base, job_id)
            assert finished["succeeded"] == 1
            assert finished["failed"] == 1
            by_task = {it["task_id"]: it for it in finished["items"]}
            assert by_task["task-2"]["status"] == "failed"
            assert by_task["task-2"]["error"] == "模型视频标注超时"
            assert by_task["task-2"]["error_code"] == "MODEL_VIDEO_TIMEOUT"
            assert by_task["task-2"]["attempts"] == 1

            should_fail["ep-2"] = False
            retried = client.post(f"{base}/jobs/{job_id}/retry", json={})
            assert retried.status_code == 202, retried.text
            assert retried.json()["job_id"] == job_id

            done = _wait_for_job_done(client, base, job_id)
            assert done["succeeded"] == 2
            assert done["failed"] == 0
            by_task = {it["task_id"]: it for it in done["items"]}
            assert by_task["task-2"]["status"] == "done"
            assert by_task["task-2"]["attempts"] == 2
            assert by_task["task-2"]["error"] is None

            again = client.post(f"{base}/jobs/{job_id}/retry", json={})
            assert again.status_code == 422
            assert again.json()["code"] == "MODEL_RETRY_NO_ELIGIBLE_TASKS"
    finally:
        with model_router._JOB_LOCK:
            model_router._JOBS.clear()
            model_router._ACTIVE_TASKS.clear()


def test_batch_job_retry_single_task_and_not_found(monkeypatch):
    from hc_data_platform.core.errors import problem

    should_fail = {"ep-1": True, "ep-2": True}
    tag_holder = []

    def fake_predict(_cfg, _key, pkg, _labels, _guide, _schema, *, method, cancel_event=None):
        ep = pkg.receipt.data.identity.episode_id
        if should_fail.get(ep):
            raise problem(status=504, code="MODEL_VIDEO_TIMEOUT", title="Model annotation", detail="模型视频标注超时")
        return list(tag_holder)

    app, model_router, base, headers, tag = _make_batch_job_client(monkeypatch, predict_fn=fake_predict)
    tag_holder.append(tag)
    try:
        with TestClient(app, headers=headers) as client:
            created = client.post(
                base + "/jobs",
                json={"task_ids": ["task-1", "task-2"], "method": "codex_rgb_video"},
            )
            assert created.status_code == 202, created.text
            job_id = created.json()["job_id"]
            finished = _wait_for_job_done(client, base, job_id)
            assert finished["failed"] == 2

            should_fail["ep-1"] = False
            retried = client.post(f"{base}/jobs/{job_id}/retry", json={"task_ids": ["task-1"]})
            assert retried.status_code == 202, retried.text
            done = _wait_for_job_done(client, base, job_id)
            by_task = {it["task_id"]: it for it in done["items"]}
            assert by_task["task-1"]["status"] == "done"
            assert by_task["task-1"]["attempts"] == 2
            assert by_task["task-2"]["status"] == "failed"
            assert by_task["task-2"]["attempts"] == 1

            missing = client.post(f"{base}/jobs/no-such-job/retry", json={})
            assert missing.status_code == 404
            assert missing.json()["code"] == "MODEL_JOB_NOT_FOUND"
    finally:
        with model_router._JOB_LOCK:
            model_router._JOBS.clear()
            model_router._ACTIVE_TASKS.clear()


class _FakeCursor:
    def __init__(self, rows: dict[str, tuple]):
        self._rows = rows
        self._result = []

    def execute(self, sql: str, params=()):
        norm = " ".join(sql.split()).upper()
        if norm.startswith("INSERT INTO ANNOTATION.MODEL_ANNOTATION_JOBS"):
            (
                job_id,
                organization_id,
                project_id,
                region_code,
                created_at,
                updated_at,
                method,
                guide_name,
                guide_revision,
                guide_payload,
                tag_scheme,
                scheme_tags,
                cancelled,
                auth_snapshot,
                items,
            ) = params
            self._rows[job_id] = (
                job_id,
                organization_id,
                project_id,
                region_code,
                created_at,
                updated_at,
                method,
                guide_name,
                guide_revision,
                guide_payload.obj if guide_payload is not None else None,
                tag_scheme,
                scheme_tags.obj if scheme_tags is not None else None,
                cancelled,
                auth_snapshot.obj,
                items.obj,
            )
            self._result = []
        elif "FROM ANNOTATION.MODEL_ANNOTATION_JOBS" in norm and "WHERE JOB_ID = %S" in norm:
            job_id, org, proj, reg = params
            row = self._rows.get(job_id)
            if row and (row[1], row[2], row[3]) == (org, proj, reg):
                self._result = [row]
            else:
                self._result = []
        elif "FROM ANNOTATION.MODEL_ANNOTATION_JOBS" in norm and "WHERE ORGANIZATION_ID = %S" in norm:
            org, proj, reg, limit = params
            matched = [r for r in self._rows.values() if (r[1], r[2], r[3]) == (org, proj, reg)]
            matched.sort(key=lambda r: r[5], reverse=True)
            self._result = matched[:limit]
        elif "FROM ANNOTATION.MODEL_ANNOTATION_JOBS" in norm and "WHERE NOT CANCELLED" in norm:
            (limit,) = params
            matched = [
                r
                for r in self._rows.values()
                if not r[12]
                and any(it.get("status") in {"queued", "running"} for it in (r[14] or {}).values())
            ]
            matched.sort(key=lambda r: r[4])
            self._result = matched[:limit]
        else:
            raise AssertionError(f"Unexpected SQL in _FakeCursor: {sql}")

    def fetchall(self):
        return list(self._result)

    def fetchone(self):
        return self._result[0] if self._result else None


class _FakeRepo:
    def __init__(self):
        self.rows: dict[str, tuple] = {}

    def transaction(self):
        from contextlib import contextmanager

        @contextmanager
        def _tx():
            yield _FakeCursor(self.rows)

        return _tx()


def test_batch_job_persists_across_memory_wipe_and_recovers_on_startup(monkeypatch):
    from hc_data_platform.annotation import model_router
    from hc_data_platform.annotation.internal.model_job_store import serialize_auth_context
    from hc_data_platform.annotation.model_inference import ModelConnection
    from hc_data_platform.annotation.models import AnnotationTag
    from hc_data_platform.core.errors import problem

    org, project, region = "org-persist", "proj-persist", "cn-bj"
    auth = AuthContext(
        subject_id="alice",
        project_ids=frozenset({project}),
        region_codes=frozenset({region}),
        organization_ids=frozenset({org}),
        organization_scope_triples=frozenset({(org, project, region)}),
        capabilities=frozenset({"annotation_task.read", "annotation.save", "annotation_task.assign"}),
    )

    class FakeRef:
        def __init__(self, ep):
            self.identity = SimpleNamespace(organization_id=org, episode_id=ep)
            self.data_version_id = "v1"
            self.frame_count = 4

    refs = {"task-1": FakeRef("ep-1"), "task-2": FakeRef("ep-2"), "task-3": FakeRef("ep-3")}
    tasks = {
        tid: SimpleNamespace(
            task_id=tid,
            project_id=project,
            region_code=region,
            dataset_id="ds-1",
            data_ref=ref,
            status=SimpleNamespace(value="DRAFT"),
            allowed_tags=("拿取",),
            assignee_id="alice",
            current_revision=0,
            etag="rev0",
        )
        for tid, ref in refs.items()
    }
    drafts = {tid: SimpleNamespace(revision=0, etag="rev0", tags=()) for tid in refs}
    should_fail = {"ep-2": True}
    tag = AnnotationTag(
        annotation_id="a1",
        tag_id="t1",
        path=("t1",),
        label="拿取",
        start_step=0,
        end_step=2,
    )

    def fake_predict(_cfg, _key, pkg, _labels, _guide, _schema, *, method, cancel_event=None):
        ep = pkg.receipt.data.identity.episode_id
        if should_fail.get(ep):
            raise problem(status=504, code="MODEL_VIDEO_TIMEOUT", title="Model annotation", detail="超时")
        return [tag]

    class FakeService:
        def read_task(self, task_id, _auth):
            return tasks[task_id]

        def get_bound_tag_schema(self, _task_id, _auth):
            return SimpleNamespace(document=TagSchemaDocument(nodes=()))

        def get_draft(self, task_id, _auth):
            return drafts[task_id]

        def save_draft(self, task_id, _auth, _ops, *, tags, expected_revision, if_match, client_mutation_id):
            saved = SimpleNamespace(revision=expected_revision + 1, etag=f"rev{expected_revision + 1}", tags=tags)
            drafts[task_id] = saved
            return saved

    repo = _FakeRepo()

    class FakeStore:
        def __init__(self):
            self.db = repo

        def get_guide(self, name, revision):
            return model_router.Guide(name=name, revision=revision, instructions="说明", prompt="提示")

        def credentials(self):
            return ModelConnection(endpoint="https://provider.test", model="vision"), "test-key"

    class FakeFiles:
        def open(self, identity, _version_id):
            tid = next(k for k, r in refs.items() if r.identity.episode_id == identity.episode_id)
            return SimpleNamespace(receipt=SimpleNamespace(data=refs[tid]))

    service = FakeService()
    store = FakeStore()
    packages = SimpleNamespace(files=FakeFiles(), repository=repo)

    monkeypatch.setattr(model_router, "authorize_episode_preview", lambda *a, **kw: None)
    monkeypatch.setattr(model_router, "predict", fake_predict)
    monkeypatch.setattr(
        model_router.ProjectModelSettings,
        "credentials",
        lambda self: (ModelConnection(endpoint="https://provider.test", model="vision"), "test-key"),
    )

    app = FastAPI()
    app.include_router(model_router.router, prefix="/api/v1")
    app.state.settings = SimpleNamespace(data_source_credential_key=SecretStr("k"))
    app.state.episode_packages = packages
    app.dependency_overrides[model_router.settings] = lambda: store
    app.dependency_overrides[annotation_service] = lambda: service

    @app.middleware("http")
    async def authenticate(request, call_next):
        request.state.auth_context = auth
        token = bind_request_context(
            RequestContext(organization_id=org, project_id=project, region_code=region)
        )
        try:
            return await call_next(request)
        finally:
            reset_request_context(token)

    @app.exception_handler(ProblemException)
    async def error_handler(request, exc):
        return JSONResponse(
            status_code=exc.problem.status, content=exc.problem.model_dump(mode="json")
        )

    headers = {"X-Organization-ID": org, "X-Project-ID": project, "X-Region-Code": region}
    base = f"/api/v1/projects/{project}/regions/{region}/model-annotation"
    try:
        with TestClient(app, headers=headers) as client:
            # 1. Enqueue, wait for completion, then simulate API restart (wipe RAM)
            created = client.post(
                base + "/jobs",
                json={"task_ids": ["task-1", "task-2"], "method": "codex_rgb_video"},
            )
            assert created.status_code == 202, created.text
            job_id = created.json()["job_id"]
            finished = _wait_for_job_done(client, base, job_id)
            assert finished["succeeded"] == 1 and finished["failed"] == 1

            with model_router._JOB_LOCK:
                model_router._JOBS.clear()
                model_router._ACTIVE_TASKS.clear()

            # 2. GET /jobs still returns persisted job after RAM wipe
            reloaded_list = client.get(base + "/jobs").json()
            assert len(reloaded_list) == 1
            assert reloaded_list[0]["job_id"] == job_id
            assert reloaded_list[0]["failed"] == 1

            # 3. Retry after RAM wipe hydrates from DB and succeeds
            should_fail["ep-2"] = False
            retried = client.post(f"{base}/jobs/{job_id}/retry", json={})
            assert retried.status_code == 202, retried.text
            done = _wait_for_job_done(client, base, job_id)
            assert done["succeeded"] == 2 and done["failed"] == 0

            # 4. Simulate interrupted job persisted on DB (task-1 done, task-2 running, task-3 queued)
            with model_router._JOB_LOCK:
                model_router._JOBS.clear()
                model_router._ACTIVE_TASKS.clear()

            interrupted_id = "job-interrupted-1"
            repo.rows[interrupted_id] = (
                interrupted_id,
                org,
                project,
                region,
                1000.0,
                1001.0,
                "codex_rgb_video",
                None,
                None,
                None,
                None,
                None,
                False,
                serialize_auth_context(auth),
                {
                    "task-1": {"task_id": "task-1", "status": "done", "attempts": 1, "added": 1, "revision": 1},
                    "task-2": {"task_id": "task-2", "status": "running", "attempts": 1},
                    "task-3": {"task_id": "task-3", "status": "queued", "attempts": 1},
                },
            )
            recovered = model_router.recover_unfinished_model_annotation_jobs(packages, service, "k")
            assert recovered == 1
            resumed = _wait_for_job_done(client, base, interrupted_id)
            assert resumed["succeeded"] == 3
            assert resumed["failed"] == 0
            assert resumed["running"] == 0
            assert resumed["queued"] == 0
    finally:
        with model_router._JOB_LOCK:
            model_router._JOBS.clear()
            model_router._ACTIVE_TASKS.clear()
