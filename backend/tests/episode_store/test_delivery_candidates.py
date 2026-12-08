"""Completed annotations filter exact references before counting and paging."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from hc_data_platform.core.context import (
    RequestContext,
    bind_request_context,
    reset_request_context,
)
from hc_data_platform.core.errors import ProblemException
from hc_data_platform.episode_store.delivery import EpisodeDeliveryService
from hc_data_platform.episode_store.models import (
    CollectionSnapshot,
    DataVersionRef,
    EpisodeIdentity,
)
from hc_data_platform.security import AuthContext


@pytest.fixture
def candidates():
    entries = tuple(
        DataVersionRef(
            identity=EpisodeIdentity(
                organization_id="org",
                project_id="project",
                region_code="region",
                dataset_id="dataset",
                episode_id=f"episode-{i}",
                rollout_id=f"rollout-{i}",
            ),
            data_version_id=f"dv-{i}",
            version=1,
            content_hash="a" * 64,
            schema_snapshot_id="schema",
            package_prefix=f"episodes/{i}",
            frame_count=10,
        )
        for i in range(44)
    )
    snapshot = CollectionSnapshot(
        organization_id="org",
        project_id="project",
        region_code="region",
        dataset_id="dataset",
        collection_version_id="cv-fixed",
        version=1,
        schema_snapshot_id="schema",
        schema_fingerprint="b" * 64,
        frequency_hz=30,
        episodes=entries,
    )
    collections = Mock()
    collections.current.return_value = collections.get.return_value = snapshot
    repository = Mock()
    repository.approved_data_versions.return_value = (entries[40], entries[43])
    repository.source_file_names.return_value = {}
    service = EpisodeDeliveryService(
        SimpleNamespace(collections=collections, files=SimpleNamespace(storage=Mock())),
        repository,
    )
    auth = AuthContext(
        subject_id="reader",
        service_identity=True,
        organization_ids=frozenset({"org"}),
        project_ids=frozenset({"project"}),
        region_codes=frozenset({"region"}),
        scope_pairs=frozenset({("project", "region")}),
        organization_scope_triples=frozenset({("org", "project", "region")}),
        capabilities=frozenset({"dataset_version.read", "export.read", "annotation_task.read"}),
    )
    token = bind_request_context(
        RequestContext(
            organization_id="org",
            project_id="project",
            region_code="region",
            subject_id="reader",
        )
    )
    try:
        yield service, auth, entries
    finally:
        reset_request_context(token)


def test_approved_entries_after_first_raw_page_are_counted_and_paginated(candidates):
    service, auth, entries = candidates
    first = service.candidates("dataset", auth, data_stage="annotated", limit=1)
    assert first.total == 2
    assert first.items == (entries[40],)
    assert first.next_offset == 1
    second = service.candidates(
        "dataset",
        auth,
        data_stage="annotated",
        collection_version_id=first.collection_version_id,
        offset=first.next_offset,
        limit=1,
    )
    assert second.total == 2
    assert second.items == (entries[43],)
    assert second.next_offset is None
    assert service.candidates("dataset", auth, limit=100).items == entries


def test_old_approval_cannot_qualify_a_changed_data_reference(candidates):
    service, auth, entries = candidates
    service.repository.approved_data_versions.return_value = (
        entries[40].model_copy(update={"version": 2}),
        entries[43].model_copy(update={"data_version_id": "old-data-version"}),
    )
    page = service.candidates("dataset", auth, data_stage="annotated")
    assert page.total == 0
    assert page.items == ()
    assert page.next_offset is None


def test_annotated_candidates_require_annotation_access(candidates):
    service, auth, _ = candidates
    auth = replace(auth, capabilities=auth.capabilities - {"annotation_task.read"})
    with pytest.raises(ProblemException, match="CAPABILITY_REQUIRED"):
        service.candidates("dataset", auth, data_stage="annotated")
    service.repository.approved_data_versions.assert_not_called()
    assert service.candidates("dataset", auth).total == 44


def test_delivery_download_requires_a_grant_covering_each_version(candidates):
    service, auth, entries = candidates
    first, second = entries[:2]
    reader = replace(auth, capabilities=frozenset({"export.read"}))
    with pytest.raises(ProblemException, match="CAPABILITY_REQUIRED"):
        service.require_download(reader, first)
    version = replace(auth, capabilities=frozenset({"export.download/version:" + first.data_version_id}))
    service.require_download(version, first)
    with pytest.raises(ProblemException, match="CAPABILITY_REQUIRED"):
        service.require_download(version, second)
    dataset = replace(auth, capabilities=frozenset({"export.download/dataset:" + first.identity.dataset_id}))
    service.require_download(dataset, first)
    service.require_download(dataset, second)


def test_export_read_can_list_jobs_without_dataset_or_download_privileges(candidates):
    service, auth, _ = candidates
    auth = replace(auth, capabilities=frozenset({"export.read"}))
    service.repository.list_jobs.return_value = []
    assert service.list(auth) == []
    service.repository.list_jobs.assert_called_once_with(include_annotated=False)
    with pytest.raises(ProblemException, match="CAPABILITY_REQUIRED"):
        service.list(replace(auth, capabilities=frozenset()))



def test_candidates_expose_source_file_names_for_current_page(candidates):
    service, auth, entries = candidates
    service.repository.source_file_names.return_value = {
        entries[0].data_version_id: "teleop_20261118_091410.mcap",
    }
    page = service.candidates("dataset", auth, limit=2)
    service.repository.source_file_names.assert_called_once_with(
        [entries[0].data_version_id, entries[1].data_version_id]
    )
    assert page.source_file_names == {
        entries[0].data_version_id: "teleop_20261118_091410.mcap",
    }


def test_resolve_source_file_names_decodes_and_filters_empty_paths():
    from hc_data_platform.episode_store.upload_candidates import (
        UploadCandidate,
        resolve_source_file_names,
    )

    cursor = Mock()
    assert resolve_source_file_names(cursor, ("org", "project", "region"), []) == {}
    cursor.execute.assert_not_called()

    cursor.fetchall.return_value = [
        ("dv-1", "mcap/teleop_20261118_091410.mcap"),
        ("dv-2", None),
        ("dv-3", "source/original/teleop%20v2.mcap"),
    ]
    resolved = resolve_source_file_names(
        cursor, ("org", "project", "region"), ["dv-1", "dv-2", "dv-3"]
    )
    assert resolved == {
        "dv-1": "teleop_20261118_091410.mcap",
        "dv-3": "teleop v2.mcap",
    }
    candidate = UploadCandidate(
        data={
            "identity": {
                "organization_id": "org",
                "project_id": "project",
                "region_code": "region",
                "dataset_id": "dataset",
                "episode_id": "episode-1",
                "rollout_id": "rollout-1",
            },
            "data_version_id": "dv-1",
            "version": 1,
            "content_hash": "a" * 64,
            "schema_snapshot_id": "schema",
            "package_prefix": "episodes/1",
            "frame_count": 10,
        },
        batch_numbers=(1,),
        source_file_name=resolved["dv-1"],
    )
    assert candidate.source_file_name == "teleop_20261118_091410.mcap"
