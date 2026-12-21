"""Safe historical projection compactor for dataset_registry O(N^2) tables.

Deletes rows belonging to superseded historical dataset versions from the four
large projection tables in FK-safe order while preserving ``dataset_versions``
header rows and protecting latest versions, published/release versions, active
jobs, delivery jobs, review workflows, and manual cleaning references.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from psycopg.rows import dict_row

from hc_data_platform.core.dbapi import normalize_postgres_dsn, pooled_psycopg_connect

DEFAULT_KEEP_LATEST_VERSIONS = 5

# Ordered for foreign-key safety: episode_revisions references episodes.
PROJECTION_TABLES: tuple[str, ...] = (
    "dataset_version_episode_revisions",
    "dataset_version_episodes",
    "dataset_version_manifest_entries",
    "dataset_version_source_provenance",
)

_PROTECTED_VERSIONS_BASE_SQL = """
latest_versions AS (
    SELECT organization_id, project_id, region_code, dataset_id, version_id
      FROM (
            SELECT organization_id,
                   project_id,
                   region_code,
                   dataset_id,
                   version_id,
                   ROW_NUMBER() OVER (
                       PARTITION BY organization_id, project_id, region_code, dataset_id
                       ORDER BY created_at DESC, version_id DESC
                   ) AS rn
              FROM dataset_registry.dataset_versions
             WHERE {scope_filter}
           ) ranked
     WHERE rn <= %s
),
protected_versions AS (
    SELECT organization_id, project_id, region_code, dataset_id, version_id
      FROM latest_versions
    UNION
    SELECT organization_id, project_id, region_code, dataset_id, version_id
      FROM dataset_registry.dataset_versions
     WHERE {scope_filter}
       AND (
           version_status IN ('PUBLISHED', 'REVIEWING', 'RETURNED')
           {version_scope_clause}
       )
    UNION
    SELECT organization_id, project_id, region_code, dataset_id, pointer.version_id
      FROM dataset_registry.datasets
      CROSS JOIN LATERAL (
          VALUES
              (dataset_document ->> 'current_ready_version_id'),
              (dataset_document ->> 'latest_version_id'),
              (dataset_document -> 'current_ready_version' ->> 'version_id'),
              (dataset_document -> 'latest_version' ->> 'version_id')
      ) AS pointer(version_id)
     WHERE {scope_filter}
       AND pointer.version_id IS NOT NULL
       AND pointer.version_id <> ''
    {optional_unions}
),
candidate_versions AS (
    SELECT dv.organization_id,
           dv.project_id,
           dv.region_code,
           dv.dataset_id,
           dv.version_id
      FROM dataset_registry.dataset_versions AS dv
     WHERE {dv_scope_filter}
       AND NOT EXISTS (
           SELECT 1
             FROM protected_versions AS pv
            WHERE pv.organization_id = dv.organization_id
              AND pv.project_id = dv.project_id
              AND pv.region_code = dv.region_code
              AND pv.dataset_id = dv.dataset_id
              AND pv.version_id = dv.version_id
       )
)
"""


@dataclass(frozen=True, slots=True)
class TableCompactionStat:
    """Per-table compaction counts and size estimates."""

    table: str
    deletable_rows: int
    deleted_rows: int
    estimated_reclaimable_bytes: int
    total_table_bytes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "table": self.table,
            "deletable_rows": self.deletable_rows,
            "deleted_rows": self.deleted_rows,
            "estimated_reclaimable_bytes": self.estimated_reclaimable_bytes,
            "total_table_bytes": self.total_table_bytes,
        }


@dataclass(frozen=True, slots=True)
class CompactionReport:
    """Aggregated outcome from a dry-run or live compaction pass."""

    dry_run: bool
    keep_latest_versions: int
    scopes_scanned: int
    total_versions: int
    protected_versions: int
    candidate_versions: int
    tables: tuple[TableCompactionStat, ...]
    estimated_reclaimable_bytes: int
    total_deleted_rows: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "keep_latest_versions": self.keep_latest_versions,
            "scopes_scanned": self.scopes_scanned,
            "total_versions": self.total_versions,
            "protected_versions": self.protected_versions,
            "candidate_versions": self.candidate_versions,
            "tables": [table.to_dict() for table in self.tables],
            "estimated_reclaimable_bytes": self.estimated_reclaimable_bytes,
            "total_deleted_rows": self.total_deleted_rows,
        }


def _row_value(row: Mapping[str, Any] | Sequence[Any] | None, key: str, index: int = 0) -> Any:
    if row is None:
        return None
    if isinstance(row, Mapping):
        return row.get(key)
    return row[index]


def _table_exists(cursor: Any, regclass_name: str) -> bool:
    cursor.execute("SELECT to_regclass(%s) IS NOT NULL AS exists", (regclass_name,))
    return bool(_row_value(cursor.fetchone(), "exists", 0))


def _column_exists(cursor: Any, schema: str, table: str, column: str) -> bool:
    cursor.execute(
        """
        SELECT EXISTS (
            SELECT 1
              FROM information_schema.columns
             WHERE table_schema = %s
               AND table_name = %s
               AND column_name = %s
        ) AS exists
        """,
        (schema, table, column),
    )
    return bool(_row_value(cursor.fetchone(), "exists", 0))


def _build_scope_filter(
    *,
    alias: str | None,
    organization_id: str | None,
    project_id: str | None,
    region_code: str | None,
    dataset_id: str | None,
) -> tuple[str, list[Any]]:
    prefix = f"{alias}." if alias else ""
    clauses: list[str] = []
    params: list[Any] = []
    for col, value in (
        ("organization_id", organization_id),
        ("project_id", project_id),
        ("region_code", region_code),
        ("dataset_id", dataset_id),
    ):
        if value is not None:
            clauses.append(f"{prefix}{col} = %s")
            params.append(value)
    if not clauses:
        return "TRUE", []
    return " AND ".join(clauses), params


def _build_optional_unions(
    cursor: Any,
    *,
    scope_filter: str,
    scope_params: Sequence[Any],
    organization_id: str | None,
    project_id: str | None,
    region_code: str | None,
    dataset_id: str | None,
) -> tuple[str, list[Any]]:
    unions: list[str] = []
    params: list[Any] = []

    simple_version_tables: tuple[tuple[str, str], ...] = (
        ("dataset_registry.dataset_version_review_decisions", "version_id"),
        ("dataset_registry.dataset_version_review_findings", "version_id"),
        ("dataset_registry.dataset_version_successor_drafts", "version_id"),
    )
    for table_name, column_name in simple_version_tables:
        if _table_exists(cursor, table_name):
            unions.append(
                f"""
                UNION
                SELECT organization_id, project_id, region_code,
                       dataset_id, {column_name} AS version_id
                  FROM {table_name}
                 WHERE {scope_filter}
                """
            )
            params.extend(scope_params)

    if _table_exists(cursor, "dataset_registry.dataset_version_async_jobs"):
        unions.append(
            f"""
            UNION
            SELECT organization_id, project_id, region_code, dataset_id, version_id
              FROM dataset_registry.dataset_version_async_jobs
             WHERE {scope_filter}
               AND job_status IN ('QUEUED', 'RUNNING')
            """
        )
        params.extend(scope_params)

    if _table_exists(cursor, "episode_store.collection_releases"):
        unions.append(
            f"""
            UNION
            SELECT organization_id, project_id, region_code, dataset_id, rel.version_id
              FROM episode_store.collection_releases
              CROSS JOIN LATERAL (
                  VALUES
                      (version_id),
                      (collection_version_id),
                      (
                          CASE
                              WHEN collection_version_id IS NOT NULL
                               AND collection_version_id <> ''
                              THEN 'version_' || collection_version_id
                          END
                      )
              ) AS rel(version_id)
             WHERE {scope_filter}
               AND rel.version_id IS NOT NULL
               AND rel.version_id <> ''
            """
        )
        params.extend(scope_params)

    dj_scope_filter, dj_scope_params = _build_scope_filter(
        alias="dv",
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        dataset_id=dataset_id,
    )

    if _table_exists(cursor, "episode_store.delivery_jobs"):
        unions.append(
            f"""
            UNION
            SELECT dv.organization_id, dv.project_id, dv.region_code, dv.dataset_id, dv.version_id
              FROM episode_store.delivery_jobs AS dj
              JOIN dataset_registry.dataset_versions AS dv
                ON dv.organization_id = dj.organization_id
               AND dv.project_id = dj.project_id
               AND dv.region_code = dj.region_code
               AND (
                   dv.version_id IN (
                       dj.plan ->> 'version_id',
                       dj.plan ->> 'dataset_version_id',
                       dj.plan ->> 'collection_version_id',
                       'version_' || NULLIF(dj.plan ->> 'collection_version_id', '')
                   )
                   OR EXISTS (
                       SELECT 1
                         FROM jsonb_array_elements(
                             COALESCE(dj.plan -> 'members', '[]'::jsonb)
                         ) AS member
                        WHERE dv.version_id IN (
                            member ->> 'version_id',
                            member ->> 'dataset_version_id',
                            member ->> 'collection_version_id',
                            'version_' || NULLIF(member ->> 'collection_version_id', '')
                        )
                   )
               )
             WHERE ({dj_scope_filter})
               AND dj.status IN ('PENDING', 'RUNNING', 'READY')
            """
        )
        params.extend(dj_scope_params)

    if _table_exists(cursor, "manual_cleaning.manual_issues"):
        unions.append(
            f"""
            UNION
            SELECT organization_id, project_id, region_code, dataset_id, ref.version_id
              FROM manual_cleaning.manual_issues
              CROSS JOIN LATERAL (
                  VALUES (origin_dataset_version_id), (resolution_version_id)
              ) AS ref(version_id)
             WHERE {scope_filter}
               AND ref.version_id IS NOT NULL
               AND ref.version_id <> ''
            """
        )
        params.extend(scope_params)

    if _table_exists(cursor, "manual_cleaning.cleaning_drafts"):
        unions.append(
            f"""
            UNION
            SELECT organization_id, project_id, region_code,
                   dataset_id, base_version_id AS version_id
              FROM manual_cleaning.cleaning_drafts
             WHERE {scope_filter}
               AND base_version_id IS NOT NULL
               AND base_version_id <> ''
            """
        )
        params.extend(scope_params)

    if _table_exists(cursor, "manual_cleaning.cleaning_draft_commits"):
        unions.append(
            f"""
            UNION
            SELECT organization_id, project_id, region_code,
                   dataset_id, output_version_id AS version_id
              FROM manual_cleaning.cleaning_draft_commits
             WHERE {scope_filter}
               AND output_version_id IS NOT NULL
               AND output_version_id <> ''
            """
        )
        params.extend(scope_params)

    if _table_exists(cursor, "manual_cleaning.cleaning_workbench_drafts"):
        unions.append(
            f"""
            UNION
            SELECT organization_id, project_id, region_code, dataset_id, ref.version_id
              FROM manual_cleaning.cleaning_workbench_drafts
              CROSS JOIN LATERAL (
                  VALUES (base_version_id), (returned_from_version_id)
              ) AS ref(version_id)
             WHERE {scope_filter}
               AND ref.version_id IS NOT NULL
               AND ref.version_id <> ''
            """
        )
        params.extend(scope_params)

    if _table_exists(cursor, "manual_cleaning.cleaning_workbench_commits"):
        unions.append(
            f"""
            UNION
            SELECT dv.organization_id, dv.project_id, dv.region_code, dv.dataset_id, dv.version_id
              FROM manual_cleaning.cleaning_workbench_commits AS cwc
              JOIN dataset_registry.dataset_versions AS dv
                ON dv.organization_id = cwc.organization_id
               AND dv.project_id = cwc.project_id
               AND dv.region_code = cwc.region_code
               AND dv.version_id = cwc.output_version_id
             WHERE ({dj_scope_filter})
               AND cwc.output_version_id IS NOT NULL
               AND cwc.output_version_id <> ''
            """
        )
        params.extend(dj_scope_params)

    return "\n".join(unions), params


class DatasetVersionCompactor:
    """Compact historical dataset_registry version projections safely."""

    def __init__(
        self,
        connection_factory: Callable[[], Any],
        *,
        keep_latest_versions: int = DEFAULT_KEEP_LATEST_VERSIONS,
    ) -> None:
        if keep_latest_versions < 1:
            raise ValueError("keep_latest_versions must be >= 1")
        self._connection_factory = connection_factory
        self._keep_latest_versions = int(keep_latest_versions)

    @classmethod
    def from_dsn(
        cls,
        dsn: str,
        *,
        keep_latest_versions: int = DEFAULT_KEEP_LATEST_VERSIONS,
    ) -> DatasetVersionCompactor:
        normalized = normalize_postgres_dsn(dsn)

        def connect() -> Any:
            return pooled_psycopg_connect(normalized, row_factory=dict_row)

        return cls(connect, keep_latest_versions=keep_latest_versions)

    def compact(
        self,
        *,
        dry_run: bool = True,
        organization_id: str | None = None,
        project_id: str | None = None,
        region_code: str | None = None,
        dataset_id: str | None = None,
        keep_latest_versions: int | None = None,
    ) -> CompactionReport:
        keep_n = (
            self._keep_latest_versions
            if keep_latest_versions is None
            else int(keep_latest_versions)
        )
        if keep_n < 1:
            raise ValueError("keep_latest_versions must be >= 1")

        scope_filter, scope_params = _build_scope_filter(
            alias=None,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            dataset_id=dataset_id,
        )
        dv_scope_filter, dv_scope_params = _build_scope_filter(
            alias="dv",
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            dataset_id=dataset_id,
        )

        with self._connection_factory() as conn, conn.cursor() as cursor:
            self._apply_rls_scope(
                cursor,
                organization_id=organization_id,
                project_id=project_id,
                region_code=region_code,
            )

            has_version_scope = _column_exists(
                cursor, "dataset_registry", "dataset_versions", "version_scope"
            )
            version_scope_clause = (
                "OR version_scope = 'DATASET_RELEASE'" if has_version_scope else ""
            )
            optional_unions, optional_params = _build_optional_unions(
                cursor,
                scope_filter=scope_filter,
                scope_params=scope_params,
                organization_id=organization_id,
                project_id=project_id,
                region_code=region_code,
                dataset_id=dataset_id,
            )

            cte_sql = _PROTECTED_VERSIONS_BASE_SQL.format(
                scope_filter=scope_filter,
                dv_scope_filter=dv_scope_filter,
                version_scope_clause=version_scope_clause,
                optional_unions=optional_unions,
            )
            cte_params: list[Any] = [
                *scope_params,
                keep_n,
                *scope_params,
                *scope_params,
                *optional_params,
                *dv_scope_params,
            ]

            cursor.execute(
                f"""
                    WITH {cte_sql}
                    SELECT
                        (SELECT COUNT(DISTINCT (organization_id, project_id, region_code))
                           FROM dataset_registry.dataset_versions
                          WHERE {scope_filter}) AS scopes_scanned,
                        (SELECT COUNT(*)
                           FROM dataset_registry.dataset_versions
                          WHERE {scope_filter}) AS total_versions,
                        (SELECT COUNT(*)
                           FROM candidate_versions) AS candidate_versions
                    """,
                [*cte_params, *scope_params, *scope_params],
            )
            summary_row = cursor.fetchone()
            scopes_scanned = int(_row_value(summary_row, "scopes_scanned", 0) or 0)
            total_versions = int(_row_value(summary_row, "total_versions", 1) or 0)
            candidate_versions = int(_row_value(summary_row, "candidate_versions", 2) or 0)
            protected_versions = max(0, total_versions - candidate_versions)

            table_stats: list[TableCompactionStat] = []
            total_estimated_bytes = 0
            total_deleted_rows = 0

            for table in PROJECTION_TABLES:
                regclass = f"dataset_registry.{table}"
                cursor.execute(
                    f"""
                        WITH {cte_sql}
                        SELECT COUNT(*) AS deletable_rows
                          FROM {regclass} AS target
                          JOIN candidate_versions AS cv
                            ON cv.organization_id = target.organization_id
                           AND cv.project_id = target.project_id
                           AND cv.region_code = target.region_code
                           AND cv.dataset_id = target.dataset_id
                           AND cv.version_id = target.version_id
                        """,
                    cte_params,
                )
                deletable_rows = int(_row_value(cursor.fetchone(), "deletable_rows", 0) or 0)

                cursor.execute(
                    f"""
                        SELECT pg_total_relation_size(%s) AS total_bytes,
                               COUNT(*) AS total_rows
                          FROM {regclass}
                        """,
                    (regclass,),
                )
                size_row = cursor.fetchone()
                total_table_bytes = int(_row_value(size_row, "total_bytes", 0) or 0)
                total_rows = int(_row_value(size_row, "total_rows", 1) or 0)
                estimated_bytes = (
                    int(total_table_bytes * deletable_rows / total_rows)
                    if total_rows > 0 and deletable_rows > 0
                    else 0
                )

                deleted_rows = 0
                if not dry_run and deletable_rows > 0:
                    cursor.execute(
                        f"""
                            WITH {cte_sql}
                            DELETE FROM {regclass} AS target
                            USING candidate_versions AS cv
                            WHERE cv.organization_id = target.organization_id
                              AND cv.project_id = target.project_id
                              AND cv.region_code = target.region_code
                              AND cv.dataset_id = target.dataset_id
                              AND cv.version_id = target.version_id
                            """,
                        cte_params,
                    )
                    deleted_rows = max(0, int(getattr(cursor, "rowcount", 0) or 0))
                    total_deleted_rows += deleted_rows

                total_estimated_bytes += estimated_bytes
                table_stats.append(
                    TableCompactionStat(
                        table=table,
                        deletable_rows=deletable_rows,
                        deleted_rows=deleted_rows,
                        estimated_reclaimable_bytes=estimated_bytes,
                        total_table_bytes=total_table_bytes,
                    )
                )

            if not dry_run and candidate_versions > 0:
                for doc_table, doc_col in (
                    ("dataset_versions", "version_document"),
                    ("dataset_version_content_projections", "content_document"),
                ):
                    cursor.execute(
                        f"""
                            WITH {cte_sql}
                            UPDATE dataset_registry.{doc_table} AS target
                               SET {doc_col} = jsonb_set(
                                   jsonb_set(
                                       target.{doc_col},
                                       '{{content_snapshot,revision_refs}}',
                                       '[]'::jsonb,
                                       false
                                   ),
                                   '{{content_snapshot,source_manifest_refs}}',
                                   '[]'::jsonb,
                                   false
                               )
                              FROM candidate_versions AS cv
                             WHERE cv.organization_id = target.organization_id
                               AND cv.project_id = target.project_id
                               AND cv.region_code = target.region_code
                               AND cv.dataset_id = target.dataset_id
                               AND cv.version_id = target.version_id
                               AND (
                                   jsonb_array_length(
                                       COALESCE(target.{doc_col}->'content_snapshot'->'revision_refs', '[]'::jsonb)
                                   ) > 0
                                   OR jsonb_array_length(
                                       COALESCE(target.{doc_col}->'content_snapshot'->'source_manifest_refs', '[]'::jsonb)
                                   ) > 0
                               )
                        """,
                        cte_params,
                    )

        return CompactionReport(
            dry_run=dry_run,
            keep_latest_versions=keep_n,
            scopes_scanned=scopes_scanned,
            total_versions=total_versions,
            protected_versions=protected_versions,
            candidate_versions=candidate_versions,
            tables=tuple(table_stats),
            estimated_reclaimable_bytes=total_estimated_bytes,
            total_deleted_rows=total_deleted_rows,
        )

    def run(
        self,
        *,
        dry_run: bool = True,
        organization_id: str | None = None,
        project_id: str | None = None,
        region_code: str | None = None,
        dataset_id: str | None = None,
        keep_latest_versions: int | None = None,
    ) -> CompactionReport:
        """Alias for ``compact(...)``."""
        return self.compact(
            dry_run=dry_run,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            dataset_id=dataset_id,
            keep_latest_versions=keep_latest_versions,
        )

    @staticmethod
    def _apply_rls_scope(
        cursor: Any,
        *,
        organization_id: str | None,
        project_id: str | None,
        region_code: str | None,
    ) -> None:
        settings: list[tuple[str, str]] = []
        if organization_id is not None:
            settings.append(("app.organization_id", organization_id))
        if project_id is not None:
            settings.append(("app.project_id", project_id))
        if region_code is not None:
            settings.append(("app.region_code", region_code))
        if not settings:
            return
        selects = ", ".join("set_config(%s, %s, true)" for _ in settings)
        params: list[str] = []
        for key, value in settings:
            params.extend((key, value))
        cursor.execute(f"SELECT {selects}", params)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compact historical dataset_registry version projection tables."
    )
    parser.add_argument("--dsn", required=True, help="PostgreSQL connection DSN")
    parser.add_argument("--organization-id", default=None)
    parser.add_argument("--project-id", default=None)
    parser.add_argument("--region-code", default=None)
    parser.add_argument("--dataset-id", default=None)
    parser.add_argument(
        "--keep-latest-versions",
        type=int,
        default=DEFAULT_KEEP_LATEST_VERSIONS,
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Perform DELETE instead of read-only dry-run.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    compactor = DatasetVersionCompactor.from_dsn(
        args.dsn, keep_latest_versions=args.keep_latest_versions
    )
    report = compactor.compact(
        dry_run=not args.execute,
        organization_id=args.organization_id,
        project_id=args.project_id,
        region_code=args.region_code,
        dataset_id=args.dataset_id,
    )
    print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    return 0


__all__ = [
    "CompactionReport",
    "DEFAULT_KEEP_LATEST_VERSIONS",
    "DatasetVersionCompactor",
    "PROJECTION_TABLES",
    "TableCompactionStat",
    "main",
]
