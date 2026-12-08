"""Unit tests for dataset_registry historical projection compactor."""

from __future__ import annotations

import pytest

from hc_data_platform.dataset_registry.version_compaction import (
    DEFAULT_KEEP_LATEST_VERSIONS,
    PROJECTION_TABLES,
    DatasetVersionCompactor,
)


class FakeCursor:
    def __init__(
        self,
        *,
        existing_tables: set[str],
        has_version_scope: bool = True,
        deletable_counts: dict[str, int] | None = None,
        total_rows: dict[str, int] | None = None,
        total_bytes: dict[str, int] | None = None,
        summary_row: dict[str, int] | None = None,
    ) -> None:
        self.existing_tables = set(existing_tables)
        self.has_version_scope = has_version_scope
        self.deletable_counts = deletable_counts or {t: 10 for t in PROJECTION_TABLES}
        self.total_rows = total_rows or {t: 20 for t in PROJECTION_TABLES}
        self.total_bytes = total_bytes or {t: 2000 for t in PROJECTION_TABLES}
        self.summary_row = summary_row or {
            "scopes_scanned": 1,
            "total_versions": 15,
            "candidate_versions": 10,
        }
        self.executed: list[tuple[str, tuple[object, ...] | list[object] | None]] = []
        self._next_result: object = None
        self.rowcount = 0

    def __enter__(self) -> FakeCursor:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def execute(self, query: str, params: list[object] | tuple[object, ...] | None = None) -> None:
        if params is not None:
            assert query.count("%s") == len(params), (
                f"placeholder mismatch: {query.count('%s')} != {len(params)}\\n{query}"
            )
        self.executed.append((query, list(params) if params is not None else None))
        normalized = " ".join(query.split())
        self.rowcount = 0

        if normalized.startswith("SELECT set_config("):
            self._next_result = None
            return
        if "SELECT to_regclass(%s)" in normalized:
            assert params is not None
            self._next_result = {"exists": str(params[0]) in self.existing_tables}
            return
        if "FROM information_schema.columns" in normalized:
            self._next_result = {"exists": self.has_version_scope}
            return
        if ") AS scopes_scanned," in normalized:
            self._next_result = dict(self.summary_row)
            return
        if "SELECT COUNT(*) AS deletable_rows" in normalized:
            table = next(t for t in PROJECTION_TABLES if f"dataset_registry.{t}" in normalized)
            self._next_result = {"deletable_rows": self.deletable_counts[table]}
            return
        if "pg_total_relation_size(%s) AS total_bytes" in normalized:
            table = next(t for t in PROJECTION_TABLES if f"dataset_registry.{t}" in normalized)
            self._next_result = {
                "total_bytes": self.total_bytes[table],
                "total_rows": self.total_rows[table],
            }
            return
        if normalized.startswith("WITH ") and "DELETE FROM dataset_registry." in normalized:
            table = next(
                t for t in PROJECTION_TABLES if f"DELETE FROM dataset_registry.{t}" in normalized
            )
            self.rowcount = self.deletable_counts[table]
            self._next_result = None
            return
        raise AssertionError(f"Unexpected query executed: {normalized}")

    def fetchone(self) -> object:
        return self._next_result


class FakeConnection:
    def __init__(self, cursor: FakeCursor) -> None:
        self._cursor = cursor

    def __enter__(self) -> FakeConnection:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def cursor(self) -> FakeCursor:
        return self._cursor


ALL_OPTIONAL_TABLES = {
    "dataset_registry.dataset_version_review_decisions",
    "dataset_registry.dataset_version_review_findings",
    "dataset_registry.dataset_version_successor_drafts",
    "dataset_registry.dataset_version_async_jobs",
    "episode_store.collection_releases",
    "episode_store.delivery_jobs",
    "manual_cleaning.manual_issues",
    "manual_cleaning.cleaning_drafts",
    "manual_cleaning.cleaning_draft_commits",
    "manual_cleaning.cleaning_workbench_drafts",
    "manual_cleaning.cleaning_workbench_commits",
}


def test_projection_table_order_is_fk_safe() -> None:
    assert PROJECTION_TABLES == (
        "dataset_version_episode_revisions",
        "dataset_version_episodes",
        "dataset_version_manifest_entries",
        "dataset_version_source_provenance",
    )


def test_keep_latest_versions_validation() -> None:
    with pytest.raises(ValueError, match="keep_latest_versions"):
        DatasetVersionCompactor(
            lambda: FakeConnection(FakeCursor(existing_tables=set())),
            keep_latest_versions=0,
        )

    compactor = DatasetVersionCompactor(
        lambda: FakeConnection(FakeCursor(existing_tables=set())),
        keep_latest_versions=DEFAULT_KEEP_LATEST_VERSIONS,
    )
    with pytest.raises(ValueError, match="keep_latest_versions"):
        compactor.compact(keep_latest_versions=0)


def test_dry_run_only_selects_and_estimates_reclaimable_bytes() -> None:
    cursor = FakeCursor(
        existing_tables=ALL_OPTIONAL_TABLES,
        deletable_counts={
            "dataset_version_episode_revisions": 80,
            "dataset_version_episodes": 40,
            "dataset_version_manifest_entries": 50,
            "dataset_version_source_provenance": 100,
        },
        total_rows={
            "dataset_version_episode_revisions": 100,
            "dataset_version_episodes": 100,
            "dataset_version_manifest_entries": 100,
            "dataset_version_source_provenance": 200,
        },
        total_bytes={
            "dataset_version_episode_revisions": 10_000,
            "dataset_version_episodes": 8_000,
            "dataset_version_manifest_entries": 6_000,
            "dataset_version_source_provenance": 4_000,
        },
        summary_row={"scopes_scanned": 1, "total_versions": 100, "candidate_versions": 80},
    )
    compactor = DatasetVersionCompactor(lambda: FakeConnection(cursor), keep_latest_versions=5)

    report = compactor.compact(
        dry_run=True,
        organization_id="01",
        project_id="01",
        region_code="global",
        dataset_id="dataset_01",
    )

    assert report.dry_run is True
    assert report.keep_latest_versions == 5
    assert report.scopes_scanned == 1
    assert report.total_versions == 100
    assert report.candidate_versions == 80
    assert report.protected_versions == 20
    assert report.total_deleted_rows == 0
    assert report.estimated_reclaimable_bytes == 8_000 + 3_200 + 3_000 + 2_000

    for query, _ in cursor.executed:
        upper = query.upper()
        assert "DELETE " not in upper
        assert "UPDATE " not in upper
        assert "VACUUM " not in upper

    rls_query, rls_params = cursor.executed[0]
    assert "set_config" in rls_query
    assert rls_params == [
        "app.organization_id",
        "01",
        "app.project_id",
        "01",
        "app.region_code",
        "global",
    ]

    summary_query = next(q for q, _ in cursor.executed if "protected_versions AS" in q)
    for protected_source in (
        "ROW_NUMBER() OVER",
        "version_status IN ('PUBLISHED', 'REVIEWING', 'RETURNED')",
        "version_scope = 'DATASET_RELEASE'",
        "dataset_registry.datasets",
        "dataset_registry.dataset_version_review_decisions",
        "dataset_registry.dataset_version_review_findings",
        "dataset_registry.dataset_version_successor_drafts",
        "dataset_registry.dataset_version_async_jobs",
        "episode_store.collection_releases",
        "episode_store.delivery_jobs",
        "manual_cleaning.manual_issues",
        "manual_cleaning.cleaning_workbench_drafts",
        "manual_cleaning.cleaning_workbench_commits",
    ):
        assert protected_source in summary_query


def test_execute_deletes_in_fk_order_and_never_deletes_dataset_versions() -> None:
    cursor = FakeCursor(
        existing_tables={
            "dataset_registry.dataset_version_review_decisions",
            "episode_store.delivery_jobs",
            "manual_cleaning.manual_issues",
            "manual_cleaning.cleaning_workbench_drafts",
            "manual_cleaning.cleaning_workbench_commits",
        },
        has_version_scope=False,
        deletable_counts={
            "dataset_version_episode_revisions": 12,
            "dataset_version_episodes": 6,
            "dataset_version_manifest_entries": 0,
            "dataset_version_source_provenance": 4,
        },
    )
    compactor = DatasetVersionCompactor(lambda: FakeConnection(cursor))

    report = compactor.run(dry_run=False)

    assert report.dry_run is False
    assert report.total_deleted_rows == 22
    assert [s.table for s in report.tables] == list(PROJECTION_TABLES)
    assert [s.deleted_rows for s in report.tables] == [12, 6, 0, 4]

    delete_queries = [q for q, _ in cursor.executed if "DELETE FROM " in q]
    assert len(delete_queries) == 3  # manifest_entries has 0 deletable_rows so no DELETE issued
    assert "DELETE FROM dataset_registry.dataset_version_episode_revisions" in delete_queries[0]
    assert "DELETE FROM dataset_registry.dataset_version_episodes" in delete_queries[1]
    assert "DELETE FROM dataset_registry.dataset_version_source_provenance" in delete_queries[2]
    for query in delete_queries:
        assert "DELETE FROM dataset_registry.dataset_versions" not in query
