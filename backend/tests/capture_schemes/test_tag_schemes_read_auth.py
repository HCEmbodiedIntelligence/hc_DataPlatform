"""Verify annotation and review roles can read organization tag library and schemes."""

from contextlib import nullcontext

import pytest
from fastapi.testclient import TestClient

from hc_data_platform.capture_schemes import tag_library
from hc_data_platform.capture_schemes.components import CaptureServices
from hc_data_platform.capture_schemes.tag_library import TagScheme

from .test_application_dependencies import Samples, application, identity


def _services() -> CaptureServices:
    return CaptureServices(lambda: nullcontext(object()), Samples("tag-auth"), lambda _: True)


@pytest.mark.parametrize(
    "capability",
    ["robot.read", "annotation.read", "annotation.edit", "annotation_task.read"],
)
def test_tag_read_endpoints_allow_annotation_and_robot_readers(monkeypatch, capability):
    scope = ("org-1", "proj-1", "region-1")
    root = f"/api/v1/organizations/{scope[0]}"
    monkeypatch.setattr(tag_library, "names", lambda db, org: ["抓取", "放置"])
    monkeypatch.setattr(
        tag_library,
        "list_schemes",
        lambda db, org: [TagScheme(name="默认方案", description="", tags=("抓取", "放置"))],
    )
    with TestClient(application(identity(scope, capability), _services())) as client:
        tags_resp = client.get(root + "/annotation-tags")
        assert tags_resp.status_code == 200, tags_resp.text
        assert tags_resp.json() == ["抓取", "放置"]

        schemes_resp = client.get(root + "/annotation-tag-schemes")
        assert schemes_resp.status_code == 200, schemes_resp.text
        assert schemes_resp.json()[0]["name"] == "默认方案"
        assert schemes_resp.json()[0]["tags"] == ["抓取", "放置"]


def test_tag_read_endpoints_deny_unrelated_capability_and_writes_require_tag_manage(monkeypatch):
    scope = ("org-1", "proj-1", "region-1")
    root = f"/api/v1/organizations/{scope[0]}"
    monkeypatch.setattr(tag_library, "names", lambda db, org: [])
    monkeypatch.setattr(tag_library, "list_schemes", lambda db, org: [])

    with TestClient(application(identity(scope, "dashboard.read"), _services())) as client:
        assert client.get(root + "/annotation-tags").status_code == 403
        assert client.get(root + "/annotation-tag-schemes").status_code == 403

    with TestClient(application(identity(scope, "annotation.edit"), _services())) as client:
        write_resp = client.post(
            root + "/annotation-tag-schemes",
            json={"name": "新方案", "description": "", "tags": ["抓取"]},
        )
        assert write_resp.status_code == 403

        create_tag_resp = client.post(root + "/annotation-tags", json={"name": "抓取"})
        assert create_tag_resp.status_code == 403

    with TestClient(
        application(identity(("org-other", scope[1], scope[2]), "annotation.edit"), _services())
    ) as other:
        assert other.get(root + "/annotation-tag-schemes").status_code == 403
