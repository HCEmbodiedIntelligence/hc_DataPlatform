from fastapi import FastAPI
from fastapi.testclient import TestClient

from hc_data_platform.core.app import create_app
from hc_data_platform.core.config import Settings
from hc_data_platform.core.error_messages import has_chinese, localize_problem
from hc_data_platform.core.errors import problem
from hc_data_platform.core.health import ReadinessProbe


class _ReadyProbe:
    async def check(self) -> None:
        return None


def _app() -> FastAPI:
    ready: ReadinessProbe = _ReadyProbe()
    return create_app(
        settings=Settings(environment="test", runtime_backend="memory"),
        readiness_probes={"postgresql": ready, "temporal": ready, "object_storage": ready},
    )


def test_localize_problem_translates_english_and_preserves_clean_chinese():
    english = problem(
        status=404,
        code="CUSTOM_ITEM_NOT_FOUND",
        title="Item not found",
        detail="The requested item does not exist.",
    ).problem
    localized = localize_problem(english)
    assert localized.code == "CUSTOM_ITEM_NOT_FOUND"
    assert localized.status == 404
    assert has_chinese(localized.title)
    assert has_chinese(localized.detail)

    chinese = problem(
        status=409,
        code="ROBOT_IN_USE",
        title="机器人被占用",
        detail="当前机器人仍关联原始数据 2 条，请先移除关联后再试。",
    ).problem
    assert localize_problem(chinese) == chinese

    leaked = problem(
        status=422,
        code="BAD_INPUT",
        title="校验失败",
        detail="失败：ValueError: invalid psycopg syntax",
    ).problem
    sanitized = localize_problem(leaked)
    assert "ValueError" not in sanitized.detail
    assert "psycopg" not in sanitized.detail
    assert has_chinese(sanitized.detail)


def test_app_surfaces_chinese_details_for_logs_503_validation_and_404():
    app = _app()

    @app.get("/api/v1/test/logs-unavailable")
    def logs_unavailable():
        raise problem(
            status=503,
            code="PLATFORM_LOG_BACKEND_UNAVAILABLE",
            title="运行日志查询失败",
            detail="集中运行日志服务暂不可用或未配置，请稍后重试或联系管理员检查日志服务。",
            retryable=True,
        )

    @app.get("/api/v1/test/validated")
    def validated(limit: int):
        return {"limit": limit}

    with TestClient(app) as client:
        logs_resp = client.get("/api/v1/test/logs-unavailable")
        val_resp = client.get("/api/v1/test/validated", params={"limit": "bad"})
        missing_resp = client.get("/api/v1/does-not-exist")

    assert logs_resp.status_code == 503
    assert logs_resp.json()["code"] == "HTTP_503"
    assert has_chinese(logs_resp.json()["title"])
    assert has_chinese(logs_resp.json()["detail"])

    assert val_resp.status_code == 422
    assert val_resp.json()["code"] == "REQUEST_VALIDATION_FAILED"
    assert has_chinese(val_resp.json()["title"])
    assert has_chinese(val_resp.json()["detail"])

    assert missing_resp.status_code == 404
    assert missing_resp.json()["code"] == "HTTP_404"
    assert has_chinese(missing_resp.json()["title"])
    assert has_chinese(missing_resp.json()["detail"])
