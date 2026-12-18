"""PostgreSQL logical and physical backup/restore verification adapters."""

from __future__ import annotations

import os
import re
import shutil
import stat
from collections.abc import Sequence
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .postgresql_contracts import (
    _TOOL_VERSION,
    _USER_SCHEMA_PREDICATE,
    CommandResult,
    CommandRunner,
    DatabaseVerificationEvidence,
    LogicalDumpArtifact,
    MaintenanceBackupLease,
    ManifestLogicalDumpArtifact,
    PhysicalBaselineArtifact,
    PostgresBackupError,
    PostgresEndpoint,
    PostgresPITREvidence,
    PostgresToolchain,
    PostgresWalAnchor,
    RestoreVerificationReport,
    SubprocessCommandRunner,
    WalArchiveVerificationPort,
    _assert_secure_directory,
)
from .postgresql_evidence import (
    ConnectionFactory,
    _assert_backup_lease,
    _default_connection_factory,
    _file_sha256,
    _fsync_directory,
    _fsync_file,
    _lsn_integer,
    _parse_control_identity,
    _pgpass_file,
    _physical_files,
    _read_physical_manifest,
    _server_identity,
    collect_database_evidence,
)


class PostgresLogicalBackupAdapter:
    def __init__(
        self,
        *,
        toolchain: PostgresToolchain | None = None,
        command_runner: CommandRunner | None = None,
        connection_factory: ConnectionFactory | None = None,
        command_timeout_seconds: int = 7200,
    ) -> None:
        if command_timeout_seconds < 1 or command_timeout_seconds > 86400:
            raise ValueError("command timeout must be between 1 and 86400 seconds")
        self._toolchain = toolchain or PostgresToolchain()
        self._command_runner = command_runner or SubprocessCommandRunner()
        self._connection_factory = connection_factory or _default_connection_factory
        self._command_timeout_seconds = command_timeout_seconds

    def _run_tool(
        self,
        argv: Sequence[str],
        *,
        endpoint: PostgresEndpoint,
        passfile: Path,
        cwd: Path,
        capture_stdout: bool = False,
    ) -> CommandResult:
        result = self._command_runner.run(
            argv,
            environment=endpoint.command_environment(passfile=passfile),
            cwd=cwd,
            timeout_seconds=self._command_timeout_seconds,
            capture_stdout=capture_stdout,
        )
        if result.returncode != 0:
            raise PostgresBackupError(
                "BACKUP_POSTGRES_TOOL_FAILED",
                "a PostgreSQL client program failed without producing trusted output",
            )
        return result

    def _tool_major(
        self,
        prefix: tuple[str, ...],
        *,
        endpoint: PostgresEndpoint,
        passfile: Path,
        cwd: Path,
    ) -> int:
        result = self._run_tool(
            (*prefix, "--version"),
            endpoint=endpoint,
            passfile=passfile,
            cwd=cwd,
            capture_stdout=True,
        )
        match = _TOOL_VERSION.search(result.stdout.decode("ascii", errors="replace"))
        if match is None:
            raise PostgresBackupError(
                "BACKUP_POSTGRES_TOOL_VERSION_INVALID",
                "the PostgreSQL client version could not be authenticated",
            )
        return int(match.group("major"))

    def create_dump(
        self,
        source: PostgresEndpoint,
        *,
        lease: MaintenanceBackupLease,
        staging_directory: Path,
        artifact_name: str = "postgresql.dump",
    ) -> LogicalDumpArtifact:
        staging = _assert_secure_directory(staging_directory)
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", artifact_name):
            raise PostgresBackupError(
                "BACKUP_POSTGRES_ARTIFACT_NAME_INVALID", "the dump artifact name is invalid"
            )
        final_path = staging / artifact_name
        if final_path.exists() or final_path.is_symlink():
            raise PostgresBackupError(
                "BACKUP_POSTGRES_ARTIFACT_EXISTS", "the dump artifact already exists"
            )
        temporary_path = staging / f".{artifact_name}.{uuid4().hex}.partial"
        try:
            with _pgpass_file(source, staging) as passfile:
                with self._connection_factory(source) as connection:
                    connection.execute(
                        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY, DEFERRABLE"
                    )
                    _assert_backup_lease(connection, lease)
                    (
                        server_major,
                        server_version,
                        system_identifier,
                        timeline_id,
                        wal_lsn,
                        in_recovery,
                        _database_oid,
                    ) = _server_identity(connection)
                    if in_recovery:
                        raise PostgresBackupError(
                            "BACKUP_POSTGRES_RECOVERY_SOURCE_REJECTED",
                            "logical backup requires the configured writable primary",
                        )
                    tool_major = self._tool_major(
                        self._toolchain.pg_dump,
                        endpoint=source,
                        passfile=passfile,
                        cwd=staging,
                    )
                    if tool_major != server_major:
                        raise PostgresBackupError(
                            "BACKUP_POSTGRES_MAJOR_MISMATCH",
                            "pg_dump and the PostgreSQL server must have the same major version",
                        )
                    snapshot_row = connection.execute("SELECT pg_export_snapshot()").fetchone()
                    if snapshot_row is None:
                        raise PostgresBackupError(
                            "BACKUP_POSTGRES_SNAPSHOT_UNAVAILABLE",
                            "PostgreSQL did not export a consistent snapshot",
                        )
                    snapshot_id = str(snapshot_row[0])
                    source_evidence = collect_database_evidence(connection)
                    self._run_tool(
                        (
                            *self._toolchain.pg_dump,
                            "--format=custom",
                            "--file",
                            str(temporary_path),
                            "--snapshot",
                            snapshot_id,
                        ),
                        endpoint=source,
                        passfile=passfile,
                        cwd=staging,
                    )
                with self._connection_factory(source) as fresh_connection:
                    _assert_backup_lease(fresh_connection, lease)
                if not temporary_path.exists() or temporary_path.is_symlink():
                    raise PostgresBackupError(
                        "BACKUP_POSTGRES_ARCHIVE_MISSING",
                        "pg_dump did not create a regular archive",
                    )
                info = temporary_path.stat()
                if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
                    raise PostgresBackupError(
                        "BACKUP_POSTGRES_ARCHIVE_INVALID",
                        "pg_dump did not create a non-empty regular archive",
                    )
                temporary_path.chmod(0o600)
                self._run_tool(
                    (*self._toolchain.pg_restore, "--list", str(temporary_path)),
                    endpoint=source,
                    passfile=passfile,
                    cwd=staging,
                )
                _fsync_file(temporary_path)
                temporary_path.replace(final_path)
                _fsync_directory(staging)
                return LogicalDumpArtifact(
                    path=final_path,
                    size_bytes=info.st_size,
                    sha256=_file_sha256(final_path),
                    server_major=server_major,
                    wal_anchor=PostgresWalAnchor(
                        system_identifier=system_identifier,
                        timeline_id=timeline_id,
                        wal_lsn=wal_lsn,
                        server_version=server_version,
                        server_major=server_major,
                        database_name=source.database,
                        in_recovery=in_recovery,
                    ),
                    source_evidence=source_evidence,
                )
        except BaseException:
            with suppress(FileNotFoundError):
                temporary_path.unlink()
            raise

    def restore_and_verify(
        self,
        artifact: LogicalDumpArtifact,
        target: PostgresEndpoint,
        *,
        staging_directory: Path,
    ) -> RestoreVerificationReport:
        return self._restore_exact_and_verify(
            path=artifact.path,
            size_bytes=artifact.size_bytes,
            sha256=artifact.sha256,
            server_major=artifact.server_major,
            source_database=artifact.wal_anchor.database_name,
            source_system_identifier=artifact.wal_anchor.system_identifier,
            source_evidence=artifact.source_evidence,
            target=target,
            staging_directory=staging_directory,
            allow_verified_existing=False,
        )

    def restore_manifest_dump_and_verify(
        self,
        artifact: ManifestLogicalDumpArtifact,
        target: PostgresEndpoint,
        *,
        staging_directory: Path,
    ) -> RestoreVerificationReport:
        return self._restore_exact_and_verify(
            path=artifact.path,
            size_bytes=artifact.size_bytes,
            sha256=artifact.sha256,
            server_major=artifact.server_major,
            source_database=artifact.source_database,
            source_system_identifier=None,
            source_evidence=artifact.source_evidence,
            target=target,
            staging_directory=staging_directory,
            allow_verified_existing=True,
        )

    def _restore_exact_and_verify(
        self,
        *,
        path: Path,
        size_bytes: int,
        sha256: str,
        server_major: int,
        source_database: str,
        source_system_identifier: int | None,
        source_evidence: DatabaseVerificationEvidence,
        target: PostgresEndpoint,
        staging_directory: Path,
        allow_verified_existing: bool,
    ) -> RestoreVerificationReport:
        staging = _assert_secure_directory(staging_directory)
        archive = path.resolve(strict=True)
        if not archive.is_relative_to(staging) or path.is_symlink():
            raise PostgresBackupError(
                "BACKUP_POSTGRES_ARCHIVE_PATH_INVALID",
                "the archive is outside the exact staging directory",
            )
        parent = archive.parent
        while True:
            parent_info = parent.stat()
            if (
                parent.is_symlink()
                or not stat.S_ISDIR(parent_info.st_mode)
                or parent_info.st_uid != os.getuid()
                or stat.S_IMODE(parent_info.st_mode) & 0o077
            ):
                raise PostgresBackupError(
                    "BACKUP_POSTGRES_ARCHIVE_PATH_INVALID",
                    "the archive parent path is unsafe",
                )
            if parent == staging:
                break
            parent = parent.parent
        info = archive.stat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & 0o077
            or info.st_size != size_bytes
        ):
            raise PostgresBackupError(
                "BACKUP_POSTGRES_ARCHIVE_INVALID", "the archive metadata changed"
            )
        if _file_sha256(archive) != sha256:
            raise PostgresBackupError(
                "BACKUP_POSTGRES_ARCHIVE_HASH_MISMATCH", "the archive digest changed"
            )
        restored: DatabaseVerificationEvidence | None = None
        with _pgpass_file(target, staging) as passfile:
            with self._connection_factory(target) as connection:
                connection.execute(
                    "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY, DEFERRABLE"
                )
                target_major, _version, system_id, _timeline, _lsn, _recovery, db_oid = (
                    _server_identity(connection)
                )
                source_same_cluster = (
                    source_system_identifier is not None and system_id == source_system_identifier
                )
                source_database_row = connection.execute(
                    "SELECT oid::bigint FROM pg_database WHERE datname = %s",
                    (source_database,),
                ).fetchone()
                if (
                    source_same_cluster
                    and source_database_row is not None
                    and int(source_database_row[0]) == db_oid
                ):
                    raise PostgresBackupError(
                        "BACKUP_POSTGRES_TARGET_SOURCE_COLLISION",
                        "restore target resolves to the source database",
                    )
                if target_major != server_major:
                    raise PostgresBackupError(
                        "BACKUP_POSTGRES_MAJOR_MISMATCH",
                        "the restore target must use the recorded PostgreSQL major version",
                    )
                object_count = connection.execute(
                    f"""
                    SELECT
                        (SELECT count(*) FROM pg_class AS c JOIN pg_namespace AS n
                         ON n.oid = c.relnamespace WHERE {_USER_SCHEMA_PREDICATE})
                      + (SELECT count(*) FROM pg_proc AS p JOIN pg_namespace AS n
                         ON n.oid = p.pronamespace WHERE {_USER_SCHEMA_PREDICATE})
                      + (SELECT count(*) FROM pg_type AS t JOIN pg_namespace AS n
                         ON n.oid = t.typnamespace WHERE {_USER_SCHEMA_PREDICATE}
                           AND t.typtype <> 'b')
                      + (SELECT count(*) FROM pg_extension WHERE extname <> 'plpgsql')
                    """
                ).fetchone()
                if object_count is None:
                    raise PostgresBackupError(
                        "BACKUP_POSTGRES_TARGET_NOT_EMPTY",
                        "restore requires a database created empty from template0",
                    )
                if int(object_count[0]) != 0:
                    if not allow_verified_existing:
                        raise PostgresBackupError(
                            "BACKUP_POSTGRES_TARGET_NOT_EMPTY",
                            "restore requires a database created empty from template0",
                        )
                    restored = collect_database_evidence(connection)
            if restored is None:
                tool_major = self._tool_major(
                    self._toolchain.pg_restore,
                    endpoint=target,
                    passfile=passfile,
                    cwd=staging,
                )
                if tool_major != server_major:
                    raise PostgresBackupError(
                        "BACKUP_POSTGRES_MAJOR_MISMATCH",
                        "pg_restore and the archive server must have the same major version",
                    )
                self._run_tool(
                    (
                        *self._toolchain.pg_restore,
                        "--exit-on-error",
                        "--single-transaction",
                        "--dbname",
                        target.database,
                        str(archive),
                    ),
                    endpoint=target,
                    passfile=passfile,
                    cwd=staging,
                )
        if restored is None:
            with self._connection_factory(target) as connection:
                connection.execute(
                    "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY, DEFERRABLE"
                )
                restored = collect_database_evidence(connection)
        expected = source_evidence
        if (
            restored.migration_count != expected.migration_count
            or restored.migration_sha256 != expected.migration_sha256
        ):
            raise PostgresBackupError(
                "BACKUP_POSTGRES_MIGRATION_MISMATCH", "restored migration evidence differs"
            )
        if (
            restored.schema_object_count != expected.schema_object_count
            or restored.schema_sha256 != expected.schema_sha256
        ):
            raise PostgresBackupError(
                "BACKUP_POSTGRES_SCHEMA_MISMATCH", "restored schema evidence differs"
            )
        if (
            restored.constraint_count != expected.constraint_count
            or restored.constraint_sha256 != expected.constraint_sha256
        ):
            raise PostgresBackupError(
                "BACKUP_POSTGRES_CONSTRAINT_MISMATCH", "restored constraints differ"
            )
        if (
            restored.sequence_count != expected.sequence_count
            or restored.sequence_sha256 != expected.sequence_sha256
        ):
            raise PostgresBackupError(
                "BACKUP_POSTGRES_SEQUENCE_MISMATCH", "restored sequence state differs"
            )
        expected_counts = {
            (table.schema_name, table.table_name): table.row_count for table in expected.tables
        }
        restored_counts = {
            (table.schema_name, table.table_name): table.row_count for table in restored.tables
        }
        if restored_counts != expected_counts:
            raise PostgresBackupError(
                "BACKUP_POSTGRES_ROW_COUNT_MISMATCH", "restored table row counts differ"
            )
        expected_hashes = {
            (table.schema_name, table.table_name): table.content_sha256 for table in expected.tables
        }
        restored_hashes = {
            (table.schema_name, table.table_name): table.content_sha256 for table in restored.tables
        }
        if (
            restored_hashes != expected_hashes
            or restored.aggregate_sha256 != expected.aggregate_sha256
        ):
            raise PostgresBackupError(
                "BACKUP_POSTGRES_CONTENT_HASH_MISMATCH", "restored content hashes differ"
            )
        return RestoreVerificationReport(
            target_database=target.database,
            server_major=server_major,
            aggregate_sha256=restored.aggregate_sha256,
        )


class PostgresPhysicalBackupAdapter(PostgresLogicalBackupAdapter):
    """Create a checksummed physical baseline for an external WAL archive."""

    def create_physical_baseline(
        self,
        source: PostgresEndpoint,
        *,
        lease: MaintenanceBackupLease,
        staging_directory: Path,
        artifact_directory_name: str = "postgresql-physical",
    ) -> PhysicalBaselineArtifact:
        staging = _assert_secure_directory(staging_directory)
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", artifact_directory_name):
            raise PostgresBackupError(
                "BACKUP_POSTGRES_ARTIFACT_NAME_INVALID",
                "the physical artifact directory name is invalid",
            )
        final_path = staging / artifact_directory_name
        if final_path.exists() or final_path.is_symlink():
            raise PostgresBackupError(
                "BACKUP_POSTGRES_ARTIFACT_EXISTS",
                "the physical baseline artifact already exists",
            )
        temporary_path = staging / f".{artifact_directory_name}.{uuid4().hex}.partial"
        temporary_path.mkdir(mode=0o700)
        try:
            with _pgpass_file(source, staging) as passfile:
                with self._connection_factory(source) as connection:
                    _assert_backup_lease(connection, lease)
                    (
                        server_major,
                        _server_version,
                        system_identifier,
                        timeline_id,
                        _wal_lsn,
                        in_recovery,
                        _database_oid,
                    ) = _server_identity(connection)
                if in_recovery:
                    raise PostgresBackupError(
                        "BACKUP_POSTGRES_RECOVERY_SOURCE_REJECTED",
                        "physical backup requires the configured writable primary",
                    )
                basebackup_major = self._tool_major(
                    self._toolchain.pg_basebackup,
                    endpoint=source,
                    passfile=passfile,
                    cwd=staging,
                )
                verifybackup_major = self._tool_major(
                    self._toolchain.pg_verifybackup,
                    endpoint=source,
                    passfile=passfile,
                    cwd=staging,
                )
                controldata_major = self._tool_major(
                    self._toolchain.pg_controldata,
                    endpoint=source,
                    passfile=passfile,
                    cwd=staging,
                )
                if (
                    basebackup_major != server_major
                    or verifybackup_major != server_major
                    or controldata_major != server_major
                ):
                    raise PostgresBackupError(
                        "BACKUP_POSTGRES_MAJOR_MISMATCH",
                        "physical backup tools and server must have the same major version",
                    )
                self._run_tool(
                    (
                        *self._toolchain.pg_basebackup,
                        "--pgdata",
                        str(temporary_path),
                        "--format=plain",
                        "--wal-method=stream",
                        "--checkpoint=fast",
                        "--manifest-checksums=SHA256",
                        "--label",
                        f"hc-platform:{lease.operation_id}",
                        "--no-password",
                    ),
                    endpoint=source,
                    passfile=passfile,
                    cwd=staging,
                )
                control_identity = _parse_control_identity(
                    self._run_tool(
                        (*self._toolchain.pg_controldata, str(temporary_path)),
                        endpoint=source,
                        passfile=passfile,
                        cwd=staging,
                        capture_stdout=True,
                    ).stdout
                )
                self._run_tool(
                    (
                        *self._toolchain.pg_verifybackup,
                        "--exit-on-error",
                        "--quiet",
                        str(temporary_path),
                    ),
                    endpoint=source,
                    passfile=passfile,
                    cwd=staging,
                )
                (
                    manifest_system_identifier,
                    manifest_timeline_id,
                    start_lsn,
                    end_lsn,
                    manifest_sha256,
                ) = _read_physical_manifest(temporary_path)
                if (
                    manifest_system_identifier not in {0, system_identifier}
                    or manifest_timeline_id != timeline_id
                    or control_identity != (system_identifier, timeline_id)
                ):
                    raise PostgresBackupError(
                        "BACKUP_POSTGRES_PHYSICAL_IDENTITY_MISMATCH",
                        "the physical baseline does not belong to the fenced primary",
                    )
                files, total_bytes, aggregate_sha256 = _physical_files(temporary_path)
                with self._connection_factory(source) as fresh_connection:
                    _assert_backup_lease(fresh_connection, lease)
                    fresh_identity = _server_identity(fresh_connection)
                if (
                    fresh_identity[0] != server_major
                    or fresh_identity[2] != system_identifier
                    or fresh_identity[3] != timeline_id
                    or fresh_identity[5]
                ):
                    raise PostgresBackupError(
                        "BACKUP_POSTGRES_PHYSICAL_IDENTITY_CHANGED",
                        "the PostgreSQL primary identity changed during physical backup",
                    )
            artifact = PhysicalBaselineArtifact(
                path=final_path,
                server_major=server_major,
                system_identifier=system_identifier,
                timeline_id=timeline_id,
                start_lsn=start_lsn,
                end_lsn=end_lsn,
                manifest_sha256=manifest_sha256,
                total_bytes=total_bytes,
                files=files,
                aggregate_sha256=aggregate_sha256,
            )
            temporary_path.replace(final_path)
            _fsync_directory(staging)
            return artifact
        except BaseException:
            if temporary_path.parent == staging and temporary_path.name.startswith("."):
                shutil.rmtree(temporary_path, ignore_errors=True)
            raise

    @staticmethod
    def bind_verified_wal_archive(
        baseline: PhysicalBaselineArtifact,
        verifier: WalArchiveVerificationPort,
    ) -> PostgresPITREvidence:
        receipt = verifier.verify_for_baseline(baseline)
        now = datetime.now(timezone.utc)
        if receipt.system_identifier != baseline.system_identifier:
            raise PostgresBackupError(
                "BACKUP_POSTGRES_WAL_SYSTEM_MISMATCH",
                "the WAL archive belongs to a different PostgreSQL system",
            )
        if receipt.timeline_id != baseline.timeline_id:
            raise PostgresBackupError(
                "BACKUP_POSTGRES_WAL_TIMELINE_MISMATCH",
                "the WAL archive belongs to a different PostgreSQL timeline",
            )
        if _lsn_integer(receipt.continuous_from_lsn) > _lsn_integer(baseline.start_lsn):
            raise PostgresBackupError(
                "BACKUP_POSTGRES_WAL_GAP",
                "the WAL archive starts after the physical baseline requires",
            )
        if _lsn_integer(receipt.continuous_through_lsn) < _lsn_integer(baseline.end_lsn):
            raise PostgresBackupError(
                "BACKUP_POSTGRES_WAL_GAP",
                "the WAL archive ends before the physical baseline completes",
            )
        if receipt.verified_at > now or receipt.retained_until <= now:
            raise PostgresBackupError(
                "BACKUP_POSTGRES_WAL_RETENTION_INVALID",
                "the WAL archive receipt has no current retained recovery window",
            )
        return PostgresPITREvidence(
            baseline=baseline,
            wal_archive=receipt,
            recovery_target_lsn=receipt.continuous_through_lsn,
        )
