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
        if normalized.startswith("WITH ") and "UPDATE dataset_registry." in normalized:
            self.rowcount = 0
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



def test_protected_sql_includes_version_prefix_for_releases_and_delivery_jobs() -> None:
    cursor = FakeCursor(
        existing_tables={
            "episode_store.collection_releases",
            "episode_store.delivery_jobs",
        },
        summary_row={"scopes_scanned": 1, "total_versions": 10, "candidate_versions": 2},
    )
    compactor = DatasetVersionCompactor(lambda: FakeConnection(cursor), keep_latest_versions=5)
    compactor.compact(dry_run=True, organization_id="01", project_id="01", region_code="global")

    summary_query = next(q for q, _ in cursor.executed if "protected_versions AS" in q)
    assert "'version_' || collection_version_id" in summary_query
    assert "'version_' || NULLIF(dj.plan ->> 'collection_version_id', '')" in summary_query
    assert "'version_' || NULLIF(member ->> 'collection_version_id', '')" in summary_query


@pytest.mark.integration
def test_postgres_compactor_protects_prefixed_collection_versions_for_releases_and_deliveries(
) -> None:
    import asyncio
    import json
    import os
    from datetime import datetime, timedelta, timezone
    from urllib.parse import urlsplit
    from uuid import uuid4

    import psycopg
    from psycopg import sql

    from hc_data_platform.core.dbapi import normalize_postgres_dsn
    from hc_data_platform.core.migrations import apply_migrations

    base_dsn = os.environ.get("HC_TEST_POSTGRES_DSN")
    if not base_dsn:
        pytest.skip("HC_TEST_POSTGRES_DSN is not set")
    base_dsn = normalize_postgres_dsn(base_dsn)
    database = f"hc_vc_{uuid4().hex[:12]}"
    with psycopg.connect(base_dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
    dsn = urlsplit(base_dsn)._replace(path=f"/{database}").geturl()
    try:
        asyncio.run(apply_migrations(dsn))
        org_id, project_id, region_code, dataset_id = "org-a", "project-a", "cn-test", "dataset_01"
        base_time = datetime(2026, 8, 26, 0, 0, tzinfo=timezone.utc)
        release_hash = "a" * 64
        release_vid = "version_release_" + ("1" * 32)
        scope_obj = {
            "organization_id": org_id,
            "project_id": project_id,
            "region_code": region_code,
        }

        with psycopg.connect(dsn) as conn:
            conn.execute(
                """INSERT INTO registry.organization_projects
                   (organization_id, project_id, display_name)
                   VALUES (%s, %s, 'Compaction Test')""",
                (org_id, project_id),
            )
            conn.execute(
                """SELECT set_config('app.organization_id', %s, true),
                          set_config('app.project_id', %s, true),
                          set_config('app.region_code', %s, true)""",
                (org_id, project_id, region_code),
            )
            conn.execute(
                """INSERT INTO dataset_registry.datasets
                   (organization_id, project_id, region_code, dataset_id, name, description,
                    availability, owner_id, owner_display_name, asset_state, storage_class,
                    version, dataset_document, created_at, updated_at, activity_at)
                   VALUES (%s, %s, %s, %s, 'DS', 'desc', 'ACTIVE', 'owner-1', 'Owner',
                           'READY', 'STANDARD', 1, %s::jsonb, %s, %s, %s)""",
                (
                    org_id,
                    project_id,
                    region_code,
                    dataset_id,
                    json.dumps({"dataset_id": dataset_id, "scope": scope_obj}),
                    base_time,
                    base_time,
                    base_time,
                ),
            )

            # Seed 5 collection versions + 1 DATASET_RELEASE version
            versions = [
                ("version_cv_unprotected", "v1", base_time + timedelta(minutes=1), "INTERNAL"),
                ("version_cv_rel", "v2", base_time + timedelta(minutes=2), "INTERNAL"),
                ("version_cv_dj_root", "v3", base_time + timedelta(minutes=3), "INTERNAL"),
                ("version_cv_dj_member", "v4", base_time + timedelta(minutes=4), "INTERNAL"),
                (release_vid, "r1", base_time + timedelta(minutes=5), "DATASET_RELEASE"),
                ("version_cv_latest", "v5", base_time + timedelta(minutes=6), "INTERNAL"),
            ]
            for vid, disp, ts, vscope in versions:
                doc: dict[str, object] = {
                    "dataset_id": dataset_id,
                    "version_id": vid,
                    "kind": "RAW",
                    "status": "READY",
                    "scope": scope_obj,
                }
                if vscope == "DATASET_RELEASE":
                    doc["manifest"] = {"sha256": release_hash}
                conn.execute(
                    """INSERT INTO dataset_registry.dataset_versions
                       (organization_id, project_id, region_code, dataset_id, version_id,
                        display_version, version_kind, version_status, version_scope,
                        created_at, published_at, version_document)
                       VALUES (%s, %s, %s, %s, %s, %s, 'RAW', 'READY', %s, %s, %s, %s::jsonb)""",
                    (
                        org_id,
                        project_id,
                        region_code,
                        dataset_id,
                        vid,
                        disp,
                        vscope,
                        ts,
                        ts,
                        json.dumps(doc),
                    ),
                )
                conn.execute(
                    """INSERT INTO dataset_registry.dataset_version_source_provenance
                       (organization_id, project_id, region_code, dataset_id, version_id,
                        provenance_id, upload_id, source_manifest_id, registered_at,
                        provenance_document)
                       VALUES (%s, %s, %s, %s, %s, %s, 'u-1', 'm-1', %s, '{}'::jsonb)""",
                    (org_id, project_id, region_code, dataset_id, vid, f"prov-{vid}", ts),
                )

            # Collection & release referencing collection_version_id='cv_rel'
            conn.execute(
                """INSERT INTO episode_store.collections
                   (organization_id, project_id, region_code, dataset_id,
                    collection_version_id, content_hash, document)
                   VALUES (%s, %s, %s, %s, 'cv_rel', %s, '{}'::jsonb)""",
                (org_id, project_id, region_code, dataset_id, release_hash),
            )
            release_doc = {
                "format": "hc-collection-release/1",
                "content_hash": release_hash,
                "content": {
                    "dataset_version": "r1",
                    "source_collection": {
                        "organization_id": org_id,
                        "project_id": project_id,
                        "region_code": region_code,
                        "dataset_id": dataset_id,
                        "collection_version_id": "cv_rel",
                    },
                },
            }
            conn.execute(
                """INSERT INTO episode_store.collection_releases
                   (organization_id, project_id, region_code, dataset_id, dataset_version,
                    version_id, collection_version_id, request_document, document,
                    content_hash, document_sha256, document_size, object_key, actor_id, created_at)
                   VALUES (%s, %s, %s, %s, 'r1', %s, 'cv_rel', %s::jsonb, %s::jsonb,
                           %s, %s, 128, 'rel/r1.json', 'actor-1', %s)""",
                (
                    org_id,
                    project_id,
                    region_code,
                    dataset_id,
                    release_vid,
                    json.dumps({"collection_version_id": "cv_rel"}),
                    json.dumps(release_doc),
                    release_hash,
                    release_hash,
                    base_time,
                ),
            )

            # Seed a committed episode_store version so delivery_jobs trigger validates members
            conn.execute(
                """INSERT INTO episode_store.bindings
                   (organization_id, project_id, region_code, dataset_id, episode_id, rollout_id)
                   VALUES (%s, %s, %s, %s, 'ep-1', 'rollout-1')""",
                (org_id, project_id, region_code, dataset_id),
            )
            member_data = {"data_version_id": "dv-1"}
            receipt_doc = {"data": member_data, "manifest_sha256": release_hash}
            conn.execute(
                """INSERT INTO episode_store.versions
                   (organization_id, project_id, region_code, dataset_id, episode_id,
                    data_version_id, version, idempotency_key, input_document, content_hash,
                    status, receipt_document, committed_at)
                   VALUES (%s, %s, %s, %s, 'ep-1', 'dv-1', 1, %s, '{}'::jsonb, %s,
                           'COMMITTED', %s::jsonb, %s)""",
                (
                    org_id,
                    project_id,
                    region_code,
                    dataset_id,
                    release_hash,
                    release_hash,
                    json.dumps(receipt_doc),
                    base_time,
                ),
            )
            base_member = {
                "data": member_data,
                "manifest_sha256": release_hash,
                "annotation": None,
            }
            # Delivery job 1: top-level plan.collection_version_id='cv_dj_root'
            conn.execute(
                """INSERT INTO episode_store.delivery_jobs
                   (organization_id, project_id, region_code, job_id, plan, actor_id,
                    status, phase, total_files, total_bytes)
                   VALUES (
                       %s, %s, %s, %s, %s::jsonb, 'actor-1', 'PENDING', 'queued', NULL, NULL
                   )""",
                (
                    org_id,
                    project_id,
                    region_code,
                    "ed_" + ("2" * 64),
                    json.dumps(
                        {
                            "format": "hc-collection-delivery-plan/1",
                            "modalities": "rgb",
                            "archive_format": "lerobot_collection_zip/1",
                            "annotation_selection": "per_episode_fixed_selection",
                            "collection_version_id": "cv_dj_root",
                            "members": [base_member],
                        }
                    ),
                ),
            )
            # Delivery job 2: plan.members[].collection_version_id='cv_dj_member'
            conn.execute(
                """INSERT INTO episode_store.delivery_jobs
                   (organization_id, project_id, region_code, job_id, plan, actor_id,
                    status, phase, total_files, total_bytes)
                   VALUES (
                       %s, %s, %s, %s, %s::jsonb, 'actor-1', 'PENDING', 'queued', NULL, NULL
                   )""",
                (
                    org_id,
                    project_id,
                    region_code,
                    "ed_" + ("3" * 64),
                    json.dumps(
                        {
                            "format": "hc-collection-delivery-plan/1",
                            "modalities": "rgb",
                            "archive_format": "lerobot_collection_zip/1",
                            "annotation_selection": "per_episode_fixed_selection",
                            "members": [{**base_member, "collection_version_id": "cv_dj_member"}],
                        }
                    ),
                ),
            )

        compactor = DatasetVersionCompactor(
            lambda: psycopg.connect(dsn),
            keep_latest_versions=1,
        )
        report = compactor.run(
            dry_run=False,
            organization_id=org_id,
            project_id=project_id,
            region_code=region_code,
            dataset_id=dataset_id,
        )
        assert report.candidate_versions == 1
        assert report.total_deleted_rows == 1

        with psycopg.connect(dsn) as conn:
            conn.execute(
                """SELECT set_config('app.organization_id', %s, true),
                          set_config('app.project_id', %s, true),
                          set_config('app.region_code', %s, true)""",
                (org_id, project_id, region_code),
            )
            remaining = {
                row[0]
                for row in conn.execute(
                    """SELECT version_id
                         FROM dataset_registry.dataset_version_source_provenance
                        WHERE dataset_id = %s""",
                    (dataset_id,),
                ).fetchall()
            }
        assert remaining == {
            "version_cv_rel",
            "version_cv_dj_root",
            "version_cv_dj_member",
            "version_cv_latest",
            release_vid,
        }
    finally:
        with psycopg.connect(base_dsn, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database)))
