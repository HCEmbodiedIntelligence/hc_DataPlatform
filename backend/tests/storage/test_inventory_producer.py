from __future__ import annotations

from datetime import datetime, timezone

import pytest

from hc_data_platform.core.context import current_request_context
from hc_data_platform.core.errors import ProblemException
from hc_data_platform.security.auth import AuthContext
from hc_data_platform.storage.inventory import (
    InventoryCatalogEntry,
    InventoryUnavailable,
    PostgresStorageInventoryCatalog,
    ProviderInventoryObject,
    StorageInventorySnapshotProducer,
)
from hc_data_platform.storage.inventory_worker import _inventory_task_id, run_inventory_cycle
from hc_data_platform.storage.models import (
    BusinessCapacityCategory,
    InventoryDisposition,
    ObjectRole,
)
from hc_data_platform.storage.repository import InMemoryStorageRepository
from hc_data_platform.storage.service import StorageGovernanceService

OBSERVED_AT = datetime(2026, 8, 24, 4, 0, tzinfo=timezone.utc)


class Catalog:
    def entries(self, *, project_id: str) -> tuple[InventoryCatalogEntry, ...]:
        if project_id != "project-inventory":
            return ()
        return (
            InventoryCatalogEntry(
                identity="ingest:rollout-1:raw",
                object_key="raw/recording.mcap",
                expected_bytes=100,
                business_category=BusinessCapacityCategory.RAW,
                object_role=ObjectRole.RAW,
                observed_at=OBSERVED_AT,
                priority=60,
            ),
            InventoryCatalogEntry(
                identity="lance:dataset-1",
                object_key="lance/project-inventory/dataset-1/",
                business_category=BusinessCapacityCategory.PENDING_ANNOTATION,
                object_role=ObjectRole.REBUILDABLE_DERIVATIVE,
                observed_at=OBSERVED_AT,
                prefix=True,
                priority=40,
            ),
        )


class Provider:
    objects = {
        "raw/recording.mcap": ProviderInventoryObject(
            object_key="raw/recording.mcap",
            physical_bytes=100,
            observed_at=OBSERVED_AT,
        ),
        "lance/project-inventory/dataset-1/data/part.lance": ProviderInventoryObject(
            object_key="lance/project-inventory/dataset-1/data/part.lance",
            physical_bytes=25,
            observed_at=OBSERVED_AT,
        ),
        "lance/project-inventory/dataset-1/_versions/1.manifest": ProviderInventoryObject(
            object_key="lance/project-inventory/dataset-1/_versions/1.manifest",
            physical_bytes=5,
            observed_at=OBSERVED_AT,
        ),
    }

    def head(self, object_key: str) -> ProviderInventoryObject | None:
        return self.objects.get(object_key)

    def list_prefix(self, prefix: str) -> tuple[ProviderInventoryObject, ...]:
        return tuple(value for key, value in sorted(self.objects.items()) if key.startswith(prefix))


class CatalogCursor:
    description = (("unused",),)

    def __init__(self) -> None:
        self._rows: tuple[dict[str, object], ...] = ()

    def execute(self, query: str, parameters: tuple[str, ...]) -> None:
        assert parameters == ("project-inventory",)
        if "FROM publishing.published_exports" in query:
            self._rows = (
                {
                    "dataset_id": "dataset-1",
                    "dataset_version": "version-1",
                    "export_format": "lerobot_v3",
                    "artifact_uri": "exports/project-inventory/dataset-1/artifact.zip",
                    "published_at": OBSERVED_AT,
                },
            )
        else:
            self._rows = ()

    def fetchall(self) -> tuple[dict[str, object], ...]:
        return self._rows

    def close(self) -> None:
        pass


class CatalogConnection:
    def __init__(self) -> None:
        self.catalog_cursor = CatalogCursor()

    def cursor(self) -> CatalogCursor:
        return self.catalog_cursor

    def close(self) -> None:
        pass


def reader(*project_ids: str) -> AuthContext:
    return AuthContext(
        subject_id="inventory-reader",
        organization_ids=frozenset({"organization-a"}),
        project_ids=frozenset(project_ids),
        region_codes=frozenset(),
        capabilities=frozenset({"storage.overview.read"}),
        scope_pairs=frozenset((project_id, None) for project_id in project_ids),
        organization_scope_triples=frozenset(
            ("organization-a", project_id, None) for project_id in project_ids
        ),
        organization_scoped_capabilities=frozenset(
            ("organization-a", project_id, "storage.overview.read") for project_id in project_ids
        ),
    )


def producer() -> tuple[StorageInventorySnapshotProducer, StorageGovernanceService]:
    service = StorageGovernanceService(
        InMemoryStorageRepository(),
        cursor_secret="inventory-producer-test",
        clock=lambda: OBSERVED_AT,
    )
    return (
        StorageInventorySnapshotProducer(Catalog(), Provider(), service, clock=lambda: OBSERVED_AT),
        service,
    )


def test_producer_publishes_snapshot_and_facts_idempotently() -> None:
    target, service = producer()

    first = target.run(project_id="project-inventory")
    replay = target.run(project_id="project-inventory")

    assert replay == first
    assert first.snapshot_id.startswith("inventory-")
    assert first.physical_total_bytes == "130"
    assert first.candidate_business_total_bytes == "130"
    inventory = service.inventory_page(
        project_id="project-inventory",
        actor=reader("project-inventory"),
        snapshot_id=first.snapshot_id,
        limit=10,
    )
    assert len(inventory.items) == 3
    assert {item.business_category for item in inventory.items} == {
        BusinessCapacityCategory.RAW,
        BusinessCapacityCategory.PENDING_ANNOTATION,
    }
    history = service.capacity_history(
        project_id="project-inventory", actor=reader("project-inventory")
    )
    assert [item.snapshot_id for item in history.items] == [first.snapshot_id]


def test_producer_counts_leftover_lance_attempts_as_temporary_physical_bytes() -> None:
    class AttemptCatalog:
        def entries(self, *, project_id: str) -> tuple[InventoryCatalogEntry, ...]:
            assert project_id == "project-inventory"
            return (
                InventoryCatalogEntry(
                    identity="raw:one",
                    object_key="raw/recording.mcap",
                    expected_bytes=100,
                    business_category=BusinessCapacityCategory.RAW,
                    object_role=ObjectRole.RAW,
                    observed_at=OBSERVED_AT,
                ),
                InventoryCatalogEntry(
                    identity="lance-attempt:dataset-1",
                    object_key="lance/_attempts/project-inventory/dataset-1/",
                    business_category=None,
                    object_role=ObjectRole.REBUILDABLE_DERIVATIVE,
                    observed_at=OBSERVED_AT,
                    prefix=True,
                    disposition=InventoryDisposition.TEMPORARY,
                    required=False,
                ),
            )

    class AttemptProvider(Provider):
        objects = {
            "raw/recording.mcap": Provider.objects["raw/recording.mcap"],
            "lance/_attempts/project-inventory/dataset-1/a.lance/data/part.arrow": (
                ProviderInventoryObject(
                    object_key=(
                        "lance/_attempts/project-inventory/dataset-1/a.lance/data/part.arrow"
                    ),
                    physical_bytes=50,
                    observed_at=OBSERVED_AT,
                )
            ),
        }

    service = StorageGovernanceService(
        InMemoryStorageRepository(), cursor_secret="inventory-attempt-test"
    )
    snapshot = StorageInventorySnapshotProducer(
        AttemptCatalog(), AttemptProvider(), service, clock=lambda: OBSERVED_AT
    ).run(project_id="project-inventory")

    assert snapshot.physical_total_bytes == "150"
    assert snapshot.candidate_business_total_bytes == "100"
    assert snapshot.reconciliation.temporary_bytes == "50"
    assert snapshot.reconciliation.temporary_instance_count == 1


def test_postgres_catalog_includes_immutable_published_exports() -> None:
    connection = CatalogConnection()
    catalog = PostgresStorageInventoryCatalog(
        lambda: connection,
        object_store_bucket="inventory-bucket",
        artifact_prefix="artifacts",
    )

    entries = catalog.entries(project_id="project-inventory")

    assert len(entries) == 1
    assert entries[0].identity == "published-export:dataset-1:version-1:lerobot_v3"
    assert entries[0].object_key == "artifacts/exports/project-inventory/dataset-1/artifact.zip"
    assert entries[0].business_category is BusinessCapacityCategory.ANNOTATION_COMPLETE
    assert entries[0].object_role is ObjectRole.REBUILDABLE_DERIVATIVE


def test_package_catalog_counts_shared_raw_and_preview_objects_once() -> None:
    class PackageCursor(CatalogCursor):
        def execute(self, query: str, parameters: tuple[str, ...]) -> None:
            assert parameters == ("project-inventory",)
            if "WITH selected_project" not in query:
                self._rows = ()
                return
            self._rows = tuple(
                {
                    "identity": identity,
                    "object_key": key,
                    "expected_bytes": size,
                    "business_category": category,
                    "object_role": role,
                    "observed_at": OBSERVED_AT,
                    "prefix": prefix,
                    "priority": priority,
                }
                for identity, key, size, category, role, prefix, priority in (
                    ("raw-source:one", "raw/source/", None, "RAW", "RAW", True, 65),
                    (
                        "raw-manifest:one",
                        "raw/source/manifest.json",
                        None,
                        "RAW",
                        "MANIFEST",
                        False,
                        66,
                    ),
                    ("recording-asset:one", "raw/source/video.mp4", 100, "RAW", "RAW", False, 60),
                    (
                        "episode:one",
                        "episodes/one/",
                        None,
                        "ANNOTATION_COMPLETE",
                        "REBUILDABLE_DERIVATIVE",
                        True,
                        75,
                    ),
                    (
                        "preview:one",
                        "episodes/one/video.mp4",
                        40,
                        "ANNOTATION_COMPLETE",
                        "REBUILDABLE_DERIVATIVE",
                        False,
                        74,
                    ),
                    (
                        "delivery:one",
                        "exports/one.zip",
                        80,
                        "ANNOTATION_COMPLETE",
                        "REBUILDABLE_DERIVATIVE",
                        False,
                        80,
                    ),
                )
            )

    class PackageConnection(CatalogConnection):
        def __init__(self) -> None:
            self.catalog_cursor = PackageCursor()

    class PackageProvider(Provider):
        objects = {
            key: ProviderInventoryObject(key, size, OBSERVED_AT)
            for key, size in (
                ("raw/source/manifest.json", 10),
                ("raw/source/video.mp4", 100),
                ("episodes/one/video.mp4", 40),
                ("episodes/one/hc/manifest.json", 5),
                ("exports/one.zip", 80),
                ("raw/other-project/video.mp4", 999),
            )
        }

    catalog = PostgresStorageInventoryCatalog(
        PackageConnection, object_store_bucket="inventory-bucket", artifact_prefix="artifacts"
    )
    service = StorageGovernanceService.in_memory()
    target = StorageInventorySnapshotProducer(
        catalog, PackageProvider(), service, clock=lambda: OBSERVED_AT
    )
    result = target.run(project_id="project-inventory")
    assert result.physical_total_bytes == "235"
    assert result.physical_instance_count == 5
    assert result.categories[0].candidate_bytes == "110"
    assert result.categories[1].candidate_bytes == "125"
    assert target.run(project_id="project-inventory") == result


def test_postgres_catalog_counts_committed_aligned_media_exact_receipts() -> None:
    class AlignedCursor(CatalogCursor):
        def execute(self, query: str, parameters: tuple[str, ...]) -> None:
            assert parameters == ("project-inventory",)
            if "FROM aligned_media.artifacts" not in query:
                self._rows = ()
                return
            self._rows = (
                {
                    "artifact_id": "artifact-front",
                    "dataset_id": "dataset-1",
                    "dataset_version": 3,
                    "object_manifest": [
                        {
                            "key": "aligned-media/front/media.mp4",
                            "size": 12_345,
                            "sha256": "a" * 64,
                            "media_type": "video/mp4",
                        },
                        {
                            "key": "aligned-media/front/publication-intent.json",
                            "size": 456,
                            "sha256": "b" * 64,
                            "media_type": "application/json",
                        },
                    ],
                    "dataset_committed_at": OBSERVED_AT,
                },
            )

    class AlignedConnection(CatalogConnection):
        def __init__(self) -> None:
            self.catalog_cursor = AlignedCursor()

    entries = PostgresStorageInventoryCatalog(
        AlignedConnection,
        object_store_bucket="inventory-bucket",
        artifact_prefix="artifacts",
    ).entries(project_id="project-inventory")

    assert [item.object_key for item in entries] == [
        "aligned-media/front/media.mp4",
        "aligned-media/front/publication-intent.json",
    ]
    assert sum(item.expected_bytes or 0 for item in entries) == 12_801
    assert all(
        item.business_category is BusinessCapacityCategory.PENDING_ANNOTATION
        and item.object_role is ObjectRole.REBUILDABLE_DERIVATIVE
        for item in entries
    )


def test_producer_keeps_empty_catalog_unknown_instead_of_publishing_zero_bytes() -> None:
    target, service = producer()

    with pytest.raises(InventoryUnavailable, match="capacity remains unknown"):
        target.run(project_id="project-without-objects")

    with pytest.raises(ProblemException) as missing:
        service.capacity_snapshot(
            project_id="project-without-objects",
            actor=reader("project-without-objects"),
        )
    assert missing.value.problem.code == "CAPACITY_SNAPSHOT_NOT_FOUND"


def test_worker_cycle_binds_exact_scope_and_replays_the_same_sealed_snapshot() -> None:
    target, _ = producer()
    scope = "organization-inventory/project-inventory/cn-east"

    first = run_inventory_cycle(target, scopes=(scope,), strict=True)
    replay = run_inventory_cycle(target, scopes=(scope,), strict=True)

    assert replay == first
    assert len(first) == 1
    with pytest.raises(RuntimeError, match="no RequestContext"):
        current_request_context()


def test_inventory_singleton_task_id_is_stable_and_does_not_expose_scope() -> None:
    scope = "organization-sensitive/project-sensitive/cn-east"

    first = _inventory_task_id(scope)
    second = _inventory_task_id(scope)

    assert first == second
    assert first.startswith("storage-inventory:sha256:")
    assert len(first.removeprefix("storage-inventory:sha256:")) == 64
    assert "organization-sensitive" not in first
    assert "project-sensitive" not in first


def test_package_inventory_sql_includes_retired_episodes_and_cycle_runs_cleanup() -> None:
    from hc_data_platform.storage.catalog.package_inventory import package_inventory_rows

    executed: list[tuple[str, tuple[object, ...]]] = []

    class RecordingCursor:
        def execute(self, query: str, params: tuple[object, ...]) -> None:
            executed.append((query, params))

    package_inventory_rows(RecordingCursor(), "project-inventory")
    assert len(executed) == 1
    sql, params = executed[0]
    assert params == ("project-inventory",)
    assert "'retired-episode:' || v.data_version_id" in sql
    assert "'retired-episode-preview:' || m.data_version_id" in sql
    assert "'ISSUE_DATA'" in sql

    target, _ = producer()
    events: list[str] = []
    snapshots = run_inventory_cycle(
        target,
        scopes=("organization-inventory/project-inventory/cn-east",),
        strict=True,
        cache_retention=lambda s: events.append(f"cache:{s}"),
        retired_episode_cleanup=lambda s: events.append(f"retired:{s}"),
        inventory_retention=lambda s: events.append(f"retention:{s}"),
    )
    assert len(snapshots) == 1
    assert events == [
        "cache:organization-inventory/project-inventory/cn-east",
        "retired:organization-inventory/project-inventory/cn-east",
        "retention:organization-inventory/project-inventory/cn-east",
    ]
