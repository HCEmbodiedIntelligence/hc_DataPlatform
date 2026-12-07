"""Only approved tags on the exact selected Episode versions are discoverable."""

from dataclasses import replace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from hc_data_platform.annotation import postgres
from hc_data_platform.annotation.models import AnnotationTag, ReviewDecision
from hc_data_platform.core.errors import ProblemException
from hc_data_platform.episode_store.annotation_options import (
    RequestAnnotationOptions,
    annotation_options,
)
from hc_data_platform.episode_store.delivery_router import router
from hc_data_platform.episode_store.errors import PackageConflict
from hc_data_platform.security.http import require_auth_context
from tests.episode_store.test_annotation_bindings_services import actor, publish_schema
from tests.episode_store.test_collection_export_services import pair  # noqa: F401
from tests.episode_store.test_commit_services import scoped
from tests.episode_store.test_detail_services import auth_for


@pytest.mark.integration
def test_batch_reads_only_current_approved_segments_in_request_order(target, pair, monkeypatch):  # noqa: F811
    monkeypatch.setattr(postgres, "scheme_tag_names", lambda *args, **kwargs: ("grasp",))
    packages, source, annotation, automatic, task_request = target
    _, first, second = pair
    data = first.receipt.data
    auth = auth_for(data)
    auth = replace(auth, capabilities=auth.capabilities | {"export.read"})
    body = RequestAnnotationOptions(data=(second.receipt.data, data))
    expected = [{"data_version_id": ref.data_version_id, "tasks": []} for ref in body.data]

    def read():
        return [
            row.model_dump(mode="json")
            for row in annotation_options(packages.deliveries, body, auth)
        ]

    with scoped(source):
        assert read() == expected
        publish_schema(source, annotation)
        task = automatic.ensure_task(task_request)
        editor = actor(data.identity)
        claimed = annotation.claim(task.task_id, editor)
        tag = AnnotationTag(
            annotation_id="grasp-a",
            tag_id="action",
            label="grasp",
            path=("action",),
            start_step=1,
            end_step=3,
        )
        annotation.save_draft(
            task.task_id,
            editor,
            (),
            tags=(tag,),
            expected_revision=0,
            if_match=claimed.etag,
            client_mutation_id="batch-tag",
        )
        submitted = annotation.submit_for_review(
            task.task_id,
            editor,
            expected_revision=1,
            if_match=annotation.get_task(task.task_id).etag,
            idempotency_key="batch-tag-submit",
        )
        assert read() == expected
        annotation.review(
            task.task_id,
            actor(data.identity, "reviewer"),
            ReviewDecision.APPROVE,
            revision=1,
            submission_id=submitted.submission_id,
            if_match=annotation.get_task(task.task_id).etag,
            comment="Batch selection fixture",
        )
        expected[1]["tasks"] = [
            dict(
                task_id=task.task_id,
                revision=1,
                tags=[
                    dict(
                        annotation_id="grasp-a",
                        tag_id="action",
                        label="grasp",
                        start_step=1,
                        end_step=3,
                    )
                ],
            )
        ]
        assert read() == expected
        app = FastAPI()
        app.include_router(router)
        app.state.episode_packages = packages
        app.dependency_overrides[require_auth_context] = lambda: auth
        path = f"/projects/{data.identity.project_id}/regions/{data.identity.region_code}/episode-deliveries"
        with TestClient(app) as client:
            response = client.post(path + "/annotation-options", json=body.model_dump(mode="json"))
            assert response.status_code == 200
            assert response.headers["cache-control"] == "no-store"
            assert response.json() == expected
        denied = replace(auth, capabilities=auth.capabilities - {"annotation_task.read"})
        with pytest.raises(ProblemException, match="CAPABILITY_REQUIRED"):
            annotation_options(packages.deliveries, body, denied)
        other_ref = data.model_copy(
            update={"identity": data.identity.model_copy(update={"region_code": "other"})}
        )
        with pytest.raises(PermissionError):
            annotation_options(
                packages.deliveries, RequestAnnotationOptions(data=(other_ref,)), auth
            )
        with pytest.raises(PackageConflict):
            annotation_options(
                packages.deliveries,
                RequestAnnotationOptions(
                    data=(data.model_copy(update={"frame_count": data.frame_count + 1}),),
                ),
                auth,
            )
        with pytest.raises(ValidationError):
            RequestAnnotationOptions(data=(data, data))
        with pytest.raises(ValidationError):
            RequestAnnotationOptions(data=(data,) * 101)
