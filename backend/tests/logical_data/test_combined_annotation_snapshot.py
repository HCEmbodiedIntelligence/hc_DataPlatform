from types import SimpleNamespace as N
from unittest.mock import Mock

import pytest

from hc_data_platform.core.context import RequestContext, bind_request_context, reset_request_context
from hc_data_platform.integrations.annotation_logical import AnnotationLogicalService
from hc_data_platform.logical_data.models import LogicalRobotScene
from hc_data_platform.logical_data.service import LogicalDataService


@pytest.mark.parametrize("model_read", [True, False])
def test_combined_snapshot_reuses_the_exact_authorized_revision(model_read):
    scope = dict(organization_id="org", project_id="project", region_code="region")
    task = N(task_id="task", **scope, data_ref=None, dataset_id="dataset", base_lance_version=1,
             rollout_id="rollout", base_step_count=12)
    revision = N(scope=N(**scope), dataset_id="dataset", version_id="version_lance_1",
                 revision_id="revision", episode_id="episode", content_sha256="a" * 64, streams=())
    annotations = N(read_task=Mock(return_value=task))
    revisions = N(version_bootstrap=Mock(return_value=N(data=N(snapshot_token="fixed-snapshot-token"))),
                  rollout_revision=Mock(return_value=N(data=revision)),
                  episode_revision=Mock(side_effect=AssertionError("duplicate revision read")))
    scenes = N(scene=Mock(side_effect=lambda revision, snapshot: LogicalRobotScene(snapshot_id=snapshot, provenance="MISSING_HISTORICAL")),
               authorize_assets=Mock(return_value=[]))
    logical = LogicalDataService(revisions, N(), scenes=scenes)
    service = AnnotationLogicalService(annotations, N(), revisions, logical)
    auth = N(has_organization_capability=Mock(return_value=model_read))
    context = bind_request_context(RequestContext(**scope))
    try:
        result = service.snapshot("task", **scope, auth=auth, include_model=True)
        assert result.task_id == "task" and result.snapshot.selection.revision_id == "revision"
        assert annotations.read_task.call_count == revisions.rollout_revision.call_count == 1
        revisions.episode_revision.assert_not_called()
        assert (result.robot is not None) == model_read
        if model_read:
            scenes.authorize_assets.assert_called_once_with(revision, result.robot, auth, "glb")
        else:
            scenes.scene.assert_not_called()
        scenes.scene.reset_mock()
        scenes.authorize_assets.reset_mock()
        scenes.scene.side_effect = AssertionError("playback must not wait for model metadata")
        playback = service.snapshot("task", **scope, auth=auth, include_model=False)
        assert playback.snapshot == result.snapshot and playback.robot is None
        scenes.scene.assert_not_called()
        scenes.authorize_assets.assert_not_called()
        revisions.episode_revision.assert_not_called()
        revision.scope = N(**{**scope, "organization_id": "foreign"})
        with pytest.raises(ValueError, match="differs from authorized"):
            service.snapshot("task", **scope, auth=auth, include_model=True)
    finally:
        reset_request_context(context)



def _make_problem_exception(detail: str):
    from hc_data_platform.core.errors import ProblemException, problem

    exc = problem(
        status=409,
        code="LOGICAL_SOURCE_BINDING_UNAVAILABLE",
        title="Logical source binding unavailable",
        detail=detail,
    )
    assert isinstance(exc, ProblemException)
    return exc


def test_compacted_historical_version_falls_back_to_current_collection_when_data_ref_matches():
    from hc_data_platform.logical_data.models import LogicalStream

    scope = dict(organization_id="org", project_id="project", region_code="region")
    data_ref = N(identity=N(scope=("org", "project", "region")), data_version_id="dv_1")
    task = N(
        task_id="task",
        **scope,
        data_ref=data_ref,
        dataset_id="dataset",
        dataset_version=10,
        base_lance_version=None,
        rollout_id="rollout",
        base_step_count=12,
    )
    stream = N(
        package_binding=N(rollout_id="rollout", start_step=0, end_step=12, data=data_ref),
        data_binding=None,
        aligned_media_binding=None,
    )
    current_revision = N(
        scope=N(**scope),
        dataset_id="dataset",
        version_id="version_cv_current",
        revision_id="revision-current",
        episode_id="episode",
        content_sha256="a" * 64,
        streams=(stream,),
    )
    annotations = N(read_task=Mock(return_value=task))
    collections = N(
        get=Mock(return_value=N(collection_version_id="cv_old", episodes=[data_ref])),
        current=Mock(return_value=N(collection_version_id="cv_current", episodes=[data_ref])),
    )

    def bootstrap_side_effect(*, version_id, **_kwargs):
        token = "token-current-version-1234" if version_id == "version_cv_current" else "token-old-version-1234"
        return N(data=N(snapshot_token=token))

    def rollout_side_effect(*, version_id, **_kwargs):
        if version_id == "version_cv_old":
            raise _make_problem_exception(
                "The fixed version must contain exactly one revision for this source."
            )
        assert version_id == "version_cv_current"
        return N(data=current_revision)

    revisions = N(
        version_bootstrap=Mock(side_effect=bootstrap_side_effect),
        rollout_revision=Mock(side_effect=rollout_side_effect),
    )
    logical_stream = LogicalStream(
        stream_id="stream_1",
        name="action",
        kind="numeric",
        sample_count=12,
        temporal=False,
    )
    adapters = N(for_stream=Mock(return_value=N(describe=Mock(return_value=logical_stream))))
    logical = LogicalDataService(
        revisions,
        adapters,
        scenes=N(
            scene=Mock(
                return_value=LogicalRobotScene(snapshot_id="s", provenance="MISSING_HISTORICAL")
            ),
            authorize_assets=Mock(return_value=[]),
        ),
    )
    service = AnnotationLogicalService(annotations, collections, revisions, logical)
    auth = N(has_organization_capability=Mock(return_value=False))
    context = bind_request_context(RequestContext(**scope))
    try:
        result = service.snapshot("task", **scope, auth=auth, include_model=False)
        assert result.task_id == "task"
        assert result.snapshot.selection.version_id == "version_cv_current"
        assert result.snapshot.selection.revision_id == "revision-current"
        assert result.snapshot_token == "token-current-version-1234"
        collections.current.assert_called_once_with("dataset")
    finally:
        reset_request_context(context)


@pytest.mark.parametrize("case", ["absent_in_current", "mixed_source", "no_current_method"])
def test_compacted_fallback_rejects_absent_data_ref_or_mixed_source(case):
    from hc_data_platform.core.errors import ProblemException

    scope = dict(organization_id="org", project_id="project", region_code="region")
    data_ref = N(identity=N(scope=("org", "project", "region")), data_version_id="dv_1")
    other_ref = N(identity=N(scope=("org", "project", "region")), data_version_id="dv_other")
    task = N(
        task_id="task",
        **scope,
        data_ref=data_ref,
        dataset_id="dataset",
        dataset_version=10,
        base_lance_version=None,
        rollout_id="rollout",
        base_step_count=12,
    )
    annotations = N(read_task=Mock(return_value=task))
    if case == "no_current_method":
        collections = N(
            get=Mock(return_value=N(collection_version_id="cv_old", episodes=[data_ref]))
        )
    else:
        episodes = [other_ref] if case == "absent_in_current" else [data_ref]
        collections = N(
            get=Mock(return_value=N(collection_version_id="cv_old", episodes=[data_ref])),
            current=Mock(return_value=N(collection_version_id="cv_current", episodes=episodes)),
        )
    detail = (
        "The revision mixes source identities."
        if case == "mixed_source"
        else "The fixed version must contain exactly one revision for this source."
    )
    revisions = N(
        version_bootstrap=Mock(return_value=N(data=N(snapshot_token="token-old-version-1234"))),
        rollout_revision=Mock(side_effect=_make_problem_exception(detail)),
    )
    service = AnnotationLogicalService(
        annotations, collections, revisions, LogicalDataService(revisions, N())
    )
    auth = N(has_organization_capability=Mock(return_value=False))
    context = bind_request_context(RequestContext(**scope))
    try:
        with pytest.raises(ProblemException) as denied:
            service.snapshot("task", **scope, auth=auth, include_model=False)
        assert denied.value.problem.code == "LOGICAL_SOURCE_BINDING_UNAVAILABLE"
        assert denied.value.problem.detail == detail
        if case == "mixed_source":
            collections.current.assert_not_called()
        elif case == "absent_in_current":
            collections.current.assert_called_once_with("dataset")
    finally:
        reset_request_context(context)
