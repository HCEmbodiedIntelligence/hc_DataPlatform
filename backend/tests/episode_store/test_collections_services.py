"""Collection recovery/concurrency and real legacy Lance + new Parquet routing."""

from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

from hc_data_platform.data_formats.catalog_models import (
    DatasetSchemaSnapshot,
    StepRecord,
)
from hc_data_platform.episode_store.collections import EpisodeCollections
from hc_data_platform.episode_store.commit import EpisodePackageCommitter
from hc_data_platform.episode_store.models import PackageInput
from hc_data_platform.episode_store.postgres import PackageConflict
from hc_data_platform.episode_store.prepared_assets import PreparedAssets
from hc_data_platform.episode_store.service import EpisodePackageService
from hc_data_platform.episode_store.writer import write_episode
from tests.episode_store.test_commit_services import scoped
from tests.episode_store.test_writer import identity


def numeric(root, ident, *, configuration="4" * 64):
    source = PackageInput(
        identity=ident,
        source_sha256="3" * 64,
        processor_version="collection-test/1",
        configuration_sha256=configuration,
        schema_snapshot_id="schema-1",
        required_features=("observation.state",),
    )
    rows = tuple(
        StepRecord(
            rollout_id=ident.rollout_id,
            step_index=i,
            timestamp_ns=i * 33_333_333,
            modalities={"/observation/state": [0.1 + i * 1e-12]},
            source_timestamps_ns={"/observation/state": (i * 33_333_333,)},
            time_error_ns={"/observation/state": 0},
            valid={"/observation/state": True},
            repeated={"/observation/state": False},
        )
        for i in range(3)
    )
    with scoped(source):
        write_episode(
            root,
            source,
            rows,
            PreparedAssets(ident, "fixture", {}),
            fps=30,
            metadata={"task": "collection integration fixture"},
        )
    return source, rows


def schema(ident):
    return DatasetSchemaSnapshot.create(
        project_id=ident.project_id,
        dataset_id=ident.dataset_id,
        schema_snapshot_id="schema-1",
        frequency_hz=30,
        fields={"/observation/state": "list<float64>"},
    )


@pytest.mark.integration
def test_processing_handoff_writes_package_and_collection_without_lance(
    services, tmp_path, monkeypatch
):
    repository, storage = services
    ident = identity().model_copy(update={"organization_id": "handoff-" + uuid4().hex})
    source, rows = numeric(tmp_path / "input", ident)

    service = EpisodePackageService(repository.connections, storage, tmp_path / "service")
    try:
        with scoped(source):
            first = service.write_and_publish(
                source,
                iter(rows),
                PreparedAssets(ident, "attempt-a", {}),
                schema=schema(ident),
                metadata={"task": "handoff"},
            )
            retried = service.write_and_publish(
                source,
                iter(rows),
                PreparedAssets(ident, "attempt-b", {}),
                schema=schema(ident),
                metadata={"task": "handoff"},
            )
            assert first == retried
            collection, ready = first
            assert ready.data == collection.episodes[0]
            assert "lance_version" not in ready.model_dump_json()
            assert service.steps.read_steps(ident, ready.data.data_version_id, 0, 3).steps == rows
    finally:
        service.close()


@pytest.mark.integration
@pytest.mark.parametrize("fault", ["collection_object_verified", "collection_database_committed"])
def test_collection_interruption_and_retry_preserve_original_publication(services, tmp_path, fault):
    repository, storage = services
    ident = identity().model_copy(update={"organization_id": "collection-" + uuid4().hex})
    root = tmp_path / "episode"
    source, _ = numeric(root, ident)

    def interrupt(stage):
        if stage == fault:
            raise InterruptedError("synthetic collection checkpoint fault")

    with scoped(source):
        receipt = EpisodePackageCommitter(repository, storage).commit(root, source)
        failing = EpisodeCollections(repository, storage, checkpoint=interrupt)
        with pytest.raises(InterruptedError):
            failing.publish(receipt.data, schema(ident))
        assert (failing.current(ident.dataset_id) is not None) == (
            fault == "collection_database_committed"
        )
        collections = EpisodeCollections(repository, storage)
        published = collections.publish(receipt.data, schema(ident))
        assert published.version == 1 and published.episodes == (receipt.data,)
        assert collections.publish(receipt.data, schema(ident)) == published
        assert "lance_version" not in published.model_dump_json()
        forged = receipt.data.model_copy(update={"content_hash": "e" * 64})
        with pytest.raises(PackageConflict, match="differs"):
            collections.publish(forged, schema(ident))


@pytest.mark.integration
def test_concurrent_episode_publications_and_replacement_do_not_overwrite_history(
    services, tmp_path
):
    repository, storage = services
    organization = "collection-" + uuid4().hex
    prepared = []
    for i in range(4):
        ident = identity().model_copy(
            update={
                "organization_id": organization,
                "episode_id": f"episode-{i}",
                "rollout_id": f"rollout-{i}",
            }
        )
        root = tmp_path / f"episode-{i}"
        source, _ = numeric(root, ident)
        with scoped(source):
            receipt = EpisodePackageCommitter(repository, storage).commit(root, source)
        prepared.append((source, receipt))
    collections = EpisodeCollections(repository, storage)

    def publish(item):
        source, receipt = item
        with scoped(source):
            return collections.publish(receipt.data, schema(source.identity))

    with ThreadPoolExecutor(max_workers=4) as pool:
        published = list(pool.map(publish, prepared))
    assert sorted(v.version for v in published) == [1, 2, 3, 4]
    source, receipt = prepared[0]
    ident = source.identity
    with scoped(source):
        assert len(collections.current(ident.dataset_id).episodes) == 4
        # Retry an old publication returns its own immutable receipt, never the latest head.
        assert collections.publish(receipt.data, schema(ident)) == published[0]
        root = tmp_path / "new-profile"
        changed, _ = numeric(root, ident, configuration="5" * 64)
        new_receipt = EpisodePackageCommitter(repository, storage).commit(root, changed)
        latest = collections.publish(new_receipt.data, schema(ident))
        assert latest.version == 5 and len(latest.episodes) == 4
        assert next(e for e in latest.episodes if e.identity == ident) == new_receipt.data
        old = collections.get(ident.dataset_id, version=published[0].version)
        assert next(e for e in old.episodes if e.identity == ident) == receipt.data
        with repository.transaction() as cursor:
            cursor.execute(
                "SELECT count(*) FROM episode_store.collection_events WHERE organization_id=%s",
                (organization,),
            )
            assert cursor.fetchone()[0] == 5


@pytest.mark.integration
def test_publication_after_pointer_rollback_never_reuses_an_archived_version(services, tmp_path):
    repository, storage = services
    ident = identity().model_copy(update={"organization_id": "rollback-number-" + uuid4().hex})
    collections = EpisodeCollections(repository, storage)
    published = []
    source = None
    for i in range(2):
        source, _ = numeric(tmp_path / f"episode-{i}", ident, configuration=str(i + 1) * 64)
        with scoped(source):
            receipt = EpisodePackageCommitter(repository, storage).commit(
                tmp_path / f"episode-{i}", source
            )
            published.append(collections.publish(receipt.data, schema(ident)))
    with scoped(source):
        # Simulate the isolated pointer condition; this is not the W7 rollback tool.
        with repository.transaction() as cursor:
            cursor.execute(
                """UPDATE episode_store.collection_heads SET collection_version_id=%s
                WHERE organization_id=%s AND project_id=%s AND region_code=%s AND dataset_id=%s""",
                (published[0].collection_version_id, *ident.scope, ident.dataset_id),
            )
        root = tmp_path / "after-rollback"
        next_input, _ = numeric(root, ident, configuration="8" * 64)
        receipt = EpisodePackageCommitter(repository, storage).commit(root, next_input)
        resumed = collections.publish(receipt.data, schema(ident))
        assert resumed.version == 3
        assert resumed.previous_collection_version_id == published[0].collection_version_id
        assert collections.get(ident.dataset_id, version=2) == published[1]
        assert [v.version for v in collections.list_versions(ident.dataset_id)] == [1, 2, 3]

