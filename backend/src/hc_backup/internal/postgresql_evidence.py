"""PostgreSQL evidence collection, lease checks, and physical manifest parsers."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any
from uuid import uuid4

from .io_helpers import fsync_directory
from .postgresql_contracts import (
    _CONTROL_SYSTEM_IDENTIFIER,
    _CONTROL_TIMELINE,
    _USER_SCHEMA_PREDICATE,
    DatabaseVerificationEvidence,
    MaintenanceBackupLease,
    PhysicalBackupFile,
    PostgresBackupError,
    PostgresEndpoint,
    TableContentDigest,
)

ConnectionFactory = Callable[[PostgresEndpoint], Any]


def _default_connection_factory(endpoint: PostgresEndpoint) -> Any:
    import psycopg

    return psycopg.connect(
        host=endpoint.host,
        port=endpoint.port,
        dbname=endpoint.database,
        user=endpoint.username,
        password=endpoint.password.get_secret_value(),
        sslmode=endpoint.sslmode,
    )


def _canonical_sha256(value: object) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _fsync_file(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _fsync_directory(path: Path) -> None:
    fsync_directory(path)


def _escape_pgpass(value: str) -> str:
    return value.replace("\\", "\\\\").replace(":", "\\:")


@contextmanager
def _pgpass_file(endpoint: PostgresEndpoint, directory: Path) -> Iterator[Path]:
    path = directory / f".pgpass-{uuid4().hex}"
    lines = []
    for database in dict.fromkeys((endpoint.database, "replication")):
        lines.append(
            ":".join(
                _escape_pgpass(value)
                for value in (
                    endpoint.host,
                    str(endpoint.port),
                    database,
                    endpoint.username,
                    endpoint.password.get_secret_value(),
                )
            )
        )
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            stream.write("\n".join(lines))
            stream.write("\n")
        yield path
    finally:
        with suppress(FileNotFoundError):
            path.unlink()




def _server_identity(connection: Any) -> tuple[int, str, int, int, str, bool, int]:
    row = connection.execute(
        """
        SELECT
            current_setting('server_version_num')::integer,
            current_setting('server_version'),
            (SELECT system_identifier FROM pg_control_system()),
            (SELECT timeline_id FROM pg_control_checkpoint()),
            pg_current_wal_lsn()::text,
            pg_is_in_recovery(),
            (SELECT oid::bigint FROM pg_database WHERE datname = current_database())
        """
    ).fetchone()
    if row is None:
        raise PostgresBackupError(
            "BACKUP_POSTGRES_IDENTITY_UNAVAILABLE",
            "PostgreSQL did not return its recovery identity",
        )
    version_num = int(row[0])
    return (
        version_num // 10000,
        str(row[1]),
        int(row[2]),
        int(row[3]),
        str(row[4]),
        bool(row[5]),
        int(row[6]),
    )


def _assert_backup_lease(connection: Any, lease: MaintenanceBackupLease) -> None:
    row = connection.execute(
        """
        SELECT 1
        FROM platform.maintenance_operations AS operation
        JOIN platform.environment_fences AS fence USING (environment_id)
        WHERE operation.operation_id = %s
          AND operation.environment_id = %s
          AND operation.operation_kind = 'BACKUP'
          AND operation.state = 'EXECUTING'
          AND operation.owner_instance_id = %s
          AND operation.fencing_token = %s
          AND operation.lease_until > statement_timestamp()
          AND fence.mode = 'READ_ONLY_MAINTENANCE'
          AND fence.fencing_token = operation.fencing_token
        """,
        (
            lease.operation_id,
            lease.environment_id,
            lease.owner_instance_id,
            lease.fencing_token,
        ),
    ).fetchone()
    if row is None:
        raise PostgresBackupError(
            "BACKUP_POSTGRES_FENCE_REJECTED",
            "the backup Job does not own a current fenced maintenance operation",
        )


def assert_current_backup_lease(
    endpoint: PostgresEndpoint,
    lease: MaintenanceBackupLease,
    *,
    connection_factory: ConnectionFactory | None = None,
) -> None:
    """Verify an exact backup lease without accepting a password-bearing DSN."""

    factory = connection_factory or _default_connection_factory
    try:
        with factory(endpoint) as connection:
            _assert_backup_lease(connection, lease)
    except PostgresBackupError:
        raise
    except Exception as exc:
        raise PostgresBackupError(
            "BACKUP_POSTGRES_CONNECTION_FAILED",
            "the PostgreSQL maintenance fence could not be verified",
        ) from exc


def _migration_rows(connection: Any) -> list[tuple[str, str]]:
    exists = connection.execute(
        "SELECT to_regclass('core.schema_migrations') IS NOT NULL"
    ).fetchone()
    if exists is None or not bool(exists[0]):
        raise PostgresBackupError(
            "BACKUP_POSTGRES_MIGRATION_LEDGER_MISSING",
            "the source database has no migration ledger",
        )
    rows = connection.execute(
        """
        SELECT version, checksum_sha256
        FROM core.schema_migrations
        ORDER BY version COLLATE "C"
        """
    ).fetchall()
    result = [(str(row[0]), str(row[1])) for row in rows]
    if not result:
        raise PostgresBackupError(
            "BACKUP_POSTGRES_MIGRATION_LEDGER_EMPTY",
            "the source database migration ledger is empty",
        )
    return result


def _schema_rows(connection: Any) -> list[tuple[object, ...]]:
    statements = (
        """
        SELECT 'schema', n.nspname, pg_get_userbyid(n.nspowner)
        FROM pg_namespace AS n
        WHERE n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'
        ORDER BY n.nspname COLLATE "C"
        """,
        f"""
        SELECT 'relation', n.nspname, c.relname, c.relkind, c.relpersistence,
               c.relrowsecurity, c.relforcerowsecurity,
               CASE WHEN c.relkind IN ('v', 'm') THEN pg_get_viewdef(c.oid, true) ELSE NULL END,
               pg_get_userbyid(c.relowner)
        FROM pg_class AS c
        JOIN pg_namespace AS n ON n.oid = c.relnamespace
        WHERE {_USER_SCHEMA_PREDICATE}
          AND c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f')
          AND NOT EXISTS (
              SELECT 1 FROM pg_depend AS d
              WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e'
          )
        ORDER BY n.nspname COLLATE "C", c.relname COLLATE "C"
        """,
        f"""
        SELECT 'column', n.nspname, c.relname, a.attname, a.attnum,
               format_type(a.atttypid, a.atttypmod), a.attnotnull,
               a.attidentity, a.attgenerated,
               COALESCE(pg_get_expr(ad.adbin, ad.adrelid, true), ''),
               COALESCE(coll.collname, '')
        FROM pg_attribute AS a
        JOIN pg_class AS c ON c.oid = a.attrelid
        JOIN pg_namespace AS n ON n.oid = c.relnamespace
        LEFT JOIN pg_attrdef AS ad ON ad.adrelid = a.attrelid AND ad.adnum = a.attnum
        LEFT JOIN pg_collation AS coll ON coll.oid = a.attcollation
        WHERE {_USER_SCHEMA_PREDICATE}
          AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
          AND a.attnum > 0 AND NOT a.attisdropped
        ORDER BY n.nspname COLLATE "C", c.relname COLLATE "C", a.attnum
        """,
        f"""
        SELECT 'index', n.nspname, c.relname, i.relname, pg_get_indexdef(i.oid)
        FROM pg_index AS x
        JOIN pg_class AS c ON c.oid = x.indrelid
        JOIN pg_class AS i ON i.oid = x.indexrelid
        JOIN pg_namespace AS n ON n.oid = c.relnamespace
        WHERE {_USER_SCHEMA_PREDICATE}
        ORDER BY n.nspname COLLATE "C", c.relname COLLATE "C", i.relname COLLATE "C"
        """,
        f"""
        SELECT 'function', n.nspname, p.proname, p.prokind,
               pg_get_function_identity_arguments(p.oid),
               CASE WHEN p.prokind IN ('f', 'p') THEN pg_get_functiondef(p.oid) ELSE NULL END,
               p.prosrc, p.probin, p.provolatile, p.proparallel, p.prosecdef,
               p.proleakproof, p.proisstrict, p.proretset,
               pg_get_userbyid(p.proowner),
               (
                   SELECT jsonb_agg(
                       jsonb_build_array(
                           CASE acl.grantee
                               WHEN 0 THEN 'PUBLIC'
                               ELSE pg_get_userbyid(acl.grantee)
                           END,
                           pg_get_userbyid(acl.grantor),
                           acl.privilege_type,
                           acl.is_grantable
                       )
                       ORDER BY acl.grantee, acl.grantor, acl.privilege_type
                   )
                   FROM aclexplode(COALESCE(p.proacl, acldefault('f', p.proowner))) AS acl
               )
        FROM pg_proc AS p
        JOIN pg_namespace AS n ON n.oid = p.pronamespace
        WHERE {_USER_SCHEMA_PREDICATE}
          AND NOT EXISTS (
              SELECT 1 FROM pg_depend AS d
              WHERE d.classid = 'pg_proc'::regclass AND d.objid = p.oid AND d.deptype = 'e'
          )
        ORDER BY n.nspname COLLATE "C", p.proname COLLATE "C",
                 pg_get_function_identity_arguments(p.oid) COLLATE "C"
        """,
        f"""
        SELECT 'policy', n.nspname, c.relname, p.polname, p.polcmd,
               p.polpermissive, pg_get_expr(p.polqual, p.polrelid, true),
               pg_get_expr(p.polwithcheck, p.polrelid, true)
        FROM pg_policy AS p
        JOIN pg_class AS c ON c.oid = p.polrelid
        JOIN pg_namespace AS n ON n.oid = c.relnamespace
        WHERE {_USER_SCHEMA_PREDICATE}
        ORDER BY n.nspname COLLATE "C", c.relname COLLATE "C", p.polname COLLATE "C"
        """,
        f"""
        SELECT 'trigger', n.nspname, c.relname, t.tgname, pg_get_triggerdef(t.oid, true)
        FROM pg_trigger AS t
        JOIN pg_class AS c ON c.oid = t.tgrelid
        JOIN pg_namespace AS n ON n.oid = c.relnamespace
        WHERE {_USER_SCHEMA_PREDICATE} AND NOT t.tgisinternal
        ORDER BY n.nspname COLLATE "C", c.relname COLLATE "C", t.tgname COLLATE "C"
        """,
        """
        SELECT 'extension', e.extname, e.extversion, n.nspname,
               pg_get_userbyid(e.extowner)
        FROM pg_extension AS e
        JOIN pg_namespace AS n ON n.oid = e.extnamespace
        WHERE e.extname <> 'plpgsql'
        ORDER BY e.extname COLLATE "C"
        """,
        f"""
        WITH securable AS (
            SELECT 'schema'::text AS object_kind, n.nspname AS schema_name,
                   ''::text AS object_name, n.nspowner AS owner_oid,
                   n.nspacl AS acl, 'n'::"char" AS acl_kind
            FROM pg_namespace AS n
            WHERE n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'
            UNION ALL
            SELECT CASE WHEN c.relkind = 'S' THEN 'sequence' ELSE 'relation' END,
                   n.nspname, c.relname, c.relowner, c.relacl,
                   CASE WHEN c.relkind = 'S' THEN 'S'::"char" ELSE 'r'::"char" END
            FROM pg_class AS c
            JOIN pg_namespace AS n ON n.oid = c.relnamespace
            WHERE {_USER_SCHEMA_PREDICATE}
              AND c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f')
              AND NOT EXISTS (
                  SELECT 1 FROM pg_depend AS d
                  WHERE d.classid = 'pg_class'::regclass
                    AND d.objid = c.oid AND d.deptype = 'e'
              )
            UNION ALL
            SELECT 'function', n.nspname,
                   p.proname || '(' || pg_get_function_identity_arguments(p.oid) || ')',
                   p.proowner, p.proacl, 'f'::"char"
            FROM pg_proc AS p
            JOIN pg_namespace AS n ON n.oid = p.pronamespace
            WHERE {_USER_SCHEMA_PREDICATE}
              AND NOT EXISTS (
                  SELECT 1 FROM pg_depend AS d
                  WHERE d.classid = 'pg_proc'::regclass
                    AND d.objid = p.oid AND d.deptype = 'e'
              )
        )
        SELECT 'acl', object_kind, schema_name, object_name,
               CASE exploded.grantee
                   WHEN 0 THEN 'PUBLIC'
                   ELSE pg_get_userbyid(exploded.grantee)
               END,
               pg_get_userbyid(exploded.grantor),
               exploded.privilege_type, exploded.is_grantable
        FROM securable
        CROSS JOIN LATERAL aclexplode(
            COALESCE(securable.acl, acldefault(securable.acl_kind, securable.owner_oid))
        ) AS exploded
        ORDER BY object_kind COLLATE "C", schema_name COLLATE "C",
                 object_name COLLATE "C", exploded.grantee,
                 exploded.grantor, exploded.privilege_type COLLATE "C"
        """,
    )
    result: list[tuple[object, ...]] = []
    for statement in statements:
        result.extend(tuple(row) for row in connection.execute(statement).fetchall())
    return result


def _constraint_rows(connection: Any) -> list[tuple[object, ...]]:
    rows = connection.execute(
        f"""
        SELECT n.nspname, c.relname, x.conname, x.contype,
               x.condeferrable, x.condeferred, x.convalidated,
               pg_get_constraintdef(x.oid, true)
        FROM pg_constraint AS x
        JOIN pg_class AS c ON c.oid = x.conrelid
        JOIN pg_namespace AS n ON n.oid = c.relnamespace
        WHERE {_USER_SCHEMA_PREDICATE}
        ORDER BY n.nspname COLLATE "C", c.relname COLLATE "C", x.conname COLLATE "C"
        """
    ).fetchall()
    return [tuple(row) for row in rows]


def _sequence_rows(connection: Any) -> list[tuple[object, ...]]:
    from psycopg import sql

    definitions = connection.execute(
        f"""
        SELECT n.nspname, c.relname, s.seqstart, s.seqincrement,
               s.seqmax, s.seqmin, s.seqcache, s.seqcycle
        FROM pg_sequence AS s
        JOIN pg_class AS c ON c.oid = s.seqrelid
        JOIN pg_namespace AS n ON n.oid = c.relnamespace
        WHERE {_USER_SCHEMA_PREDICATE}
        ORDER BY n.nspname COLLATE "C", c.relname COLLATE "C"
        """
    ).fetchall()
    result: list[tuple[object, ...]] = []
    for definition in definitions:
        schema_name, sequence_name = str(definition[0]), str(definition[1])
        state = connection.execute(
            sql.SQL("SELECT last_value, is_called FROM {}.{}").format(
                sql.Identifier(schema_name), sql.Identifier(sequence_name)
            )
        ).fetchone()
        if state is None:
            raise PostgresBackupError(
                "BACKUP_POSTGRES_SEQUENCE_UNREADABLE",
                "a database sequence did not return its state",
            )
        result.append((*tuple(definition), *tuple(state)))
    return result


def _table_digests(connection: Any) -> tuple[TableContentDigest, ...]:
    from psycopg import sql

    tables = connection.execute(
        f"""
        SELECT n.nspname, c.relname
        FROM pg_class AS c
        JOIN pg_namespace AS n ON n.oid = c.relnamespace
        WHERE {_USER_SCHEMA_PREDICATE} AND c.relkind = 'r'
          AND NOT EXISTS (
              SELECT 1 FROM pg_depend AS d
              WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e'
          )
        ORDER BY n.nspname COLLATE "C", c.relname COLLATE "C"
        """
    ).fetchall()
    result: list[TableContentDigest] = []
    for index, row in enumerate(tables):
        schema_name, table_name = str(row[0]), str(row[1])
        digest = hashlib.sha256()
        row_count = 0
        cursor = connection.cursor(name=f"backup_hash_{index}")
        try:
            cursor.execute(
                sql.SQL(
                    "SELECT to_jsonb(value)::text FROM ONLY {}.{} AS value "
                    'ORDER BY to_jsonb(value)::text COLLATE "C"'
                ).format(sql.Identifier(schema_name), sql.Identifier(table_name))
            )
            while True:
                batch = cursor.fetchmany(1000)
                if not batch:
                    break
                for value_row in batch:
                    encoded = str(value_row[0]).encode("utf-8")
                    digest.update(len(encoded).to_bytes(8, "big"))
                    digest.update(encoded)
                    row_count += 1
        finally:
            cursor.close()
        result.append(
            TableContentDigest(
                schema_name=schema_name,
                table_name=table_name,
                row_count=row_count,
                content_sha256=digest.hexdigest(),
            )
        )
    return tuple(result)


def collect_database_evidence(connection: Any) -> DatabaseVerificationEvidence:
    """Collect deterministic, content-free restore evidence in the current snapshot."""

    migrations = _migration_rows(connection)
    schema = _schema_rows(connection)
    constraints = _constraint_rows(connection)
    sequences = _sequence_rows(connection)
    tables = _table_digests(connection)
    size_row = connection.execute("SELECT pg_database_size(current_database())::bigint").fetchone()
    if size_row is None or int(size_row[0]) < 0:
        raise PostgresBackupError(
            "BACKUP_POSTGRES_DATABASE_SIZE_INVALID",
            "the source database size could not be measured",
        )
    components = {
        "migrations": migrations,
        "schema": schema,
        "constraints": constraints,
        "sequences": sequences,
        "tables": [table.model_dump(mode="json") for table in tables],
    }
    return DatabaseVerificationEvidence(
        database_size_bytes=int(size_row[0]),
        migration_count=len(migrations),
        migration_sha256=_canonical_sha256(migrations),
        schema_object_count=len(schema),
        schema_sha256=_canonical_sha256(schema),
        constraint_count=len(constraints),
        constraint_sha256=_canonical_sha256(constraints),
        sequence_count=len(sequences),
        sequence_sha256=_canonical_sha256(sequences),
        tables=tables,
        aggregate_sha256=_canonical_sha256(components),
    )


def _reject_duplicate_json_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise PostgresBackupError(
                "BACKUP_POSTGRES_MANIFEST_INVALID",
                "the PostgreSQL backup manifest contains duplicate keys",
            )
        result[key] = value
    return result


def _read_physical_manifest(directory: Path) -> tuple[int, int, str, str, str]:
    manifest_path = directory / "backup_manifest"
    if not manifest_path.is_file() or manifest_path.is_symlink():
        raise PostgresBackupError(
            "BACKUP_POSTGRES_MANIFEST_MISSING",
            "pg_basebackup did not produce a regular backup manifest",
        )
    size = manifest_path.stat().st_size
    if size <= 0 or size > 64 * 1024 * 1024:
        raise PostgresBackupError(
            "BACKUP_POSTGRES_MANIFEST_INVALID",
            "the PostgreSQL backup manifest size is invalid",
        )
    try:
        manifest = json.loads(
            manifest_path.read_text(encoding="utf-8"),
            object_pairs_hook=_reject_duplicate_json_pairs,
        )
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise PostgresBackupError(
            "BACKUP_POSTGRES_MANIFEST_INVALID",
            "the PostgreSQL backup manifest is malformed",
        ) from exc
    if not isinstance(manifest, dict):
        raise PostgresBackupError(
            "BACKUP_POSTGRES_MANIFEST_INVALID",
            "the PostgreSQL backup manifest has an invalid root",
        )
    if manifest.get("PostgreSQL-Backup-Manifest-Version") not in {1, 2}:
        raise PostgresBackupError(
            "BACKUP_POSTGRES_MANIFEST_VERSION_UNSUPPORTED",
            "the PostgreSQL backup manifest version is unsupported",
        )
    try:
        raw_system_identifier = manifest.get("System-Identifier")
        system_identifier = int(raw_system_identifier) if raw_system_identifier is not None else 0
        ranges = manifest["WAL-Ranges"]
    except (KeyError, TypeError, ValueError) as exc:
        raise PostgresBackupError(
            "BACKUP_POSTGRES_MANIFEST_INVALID",
            "the PostgreSQL backup manifest lacks recovery coordinates",
        ) from exc
    if not isinstance(ranges, list) or not ranges:
        raise PostgresBackupError(
            "BACKUP_POSTGRES_MANIFEST_INVALID",
            "the PostgreSQL backup manifest has no WAL range",
        )
    parsed_ranges: list[tuple[int, str, str]] = []
    try:
        for item in ranges:
            if not isinstance(item, dict):
                raise TypeError
            timeline = int(item["Timeline"])
            start = str(item["Start-LSN"])
            end = str(item["End-LSN"])
            if not re.fullmatch(r"[0-9A-F]+/[0-9A-F]+", start):
                raise ValueError
            if not re.fullmatch(r"[0-9A-F]+/[0-9A-F]+", end):
                raise ValueError
            parsed_ranges.append((timeline, start, end))
    except (KeyError, TypeError, ValueError) as exc:
        raise PostgresBackupError(
            "BACKUP_POSTGRES_MANIFEST_INVALID",
            "the PostgreSQL backup WAL range is malformed",
        ) from exc
    timelines = {item[0] for item in parsed_ranges}
    if len(timelines) != 1:
        raise PostgresBackupError(
            "BACKUP_POSTGRES_TIMELINE_AMBIGUOUS",
            "one physical baseline must resolve to exactly one timeline",
        )
    timeline_id = next(iter(timelines))
    start_lsn = min((item[1] for item in parsed_ranges), key=_lsn_integer)
    end_lsn = max((item[2] for item in parsed_ranges), key=_lsn_integer)
    if _lsn_integer(end_lsn) < _lsn_integer(start_lsn):
        raise PostgresBackupError(
            "BACKUP_POSTGRES_MANIFEST_INVALID", "the PostgreSQL WAL range is reversed"
        )
    return system_identifier, timeline_id, start_lsn, end_lsn, _file_sha256(manifest_path)


def _physical_files(directory: Path) -> tuple[tuple[PhysicalBackupFile, ...], int, str]:
    files: list[PhysicalBackupFile] = []
    total_bytes = 0
    for path in sorted(directory.rglob("*")):
        if path.is_symlink():
            raise PostgresBackupError(
                "BACKUP_POSTGRES_PHYSICAL_SYMLINK_UNSUPPORTED",
                "physical backup tablespace symlinks require an explicit mapping",
            )
        if path.is_dir():
            continue
        if not path.is_file():
            raise PostgresBackupError(
                "BACKUP_POSTGRES_PHYSICAL_FILE_INVALID",
                "the physical baseline contains a non-regular entry",
            )
        relative = path.relative_to(directory).as_posix()
        size = path.stat().st_size
        total_bytes += size
        files.append(
            PhysicalBackupFile(
                relative_path=relative,
                size_bytes=size,
                sha256=_file_sha256(path),
            )
        )
    if not files or total_bytes <= 0:
        raise PostgresBackupError(
            "BACKUP_POSTGRES_PHYSICAL_EMPTY", "the physical baseline is empty"
        )
    aggregate = _canonical_sha256([item.model_dump(mode="json") for item in files])
    return tuple(files), total_bytes, aggregate


def _lsn_integer(value: str) -> int:
    high, low = value.split("/", 1)
    return (int(high, 16) << 32) + int(low, 16)


def _parse_control_identity(output: bytes) -> tuple[int, int]:
    system_match = _CONTROL_SYSTEM_IDENTIFIER.search(output)
    timeline_match = _CONTROL_TIMELINE.search(output)
    if system_match is None or timeline_match is None:
        raise PostgresBackupError(
            "BACKUP_POSTGRES_CONTROL_IDENTITY_INVALID",
            "pg_controldata did not return a bounded physical identity",
        )
    return int(system_match.group("value")), int(timeline_match.group("value"))
