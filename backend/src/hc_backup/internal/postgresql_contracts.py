"""PostgreSQL backup schemas, endpoint validation, toolchain, and error contracts."""

from __future__ import annotations

import os
import re
import stat
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal, Protocol
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    field_validator,
    model_validator,
)

from hc_backup.contracts import Sha256

SafeName = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,126}[A-Za-z0-9])?$",
    ),
]
SafeHost = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=255,
        pattern=r"^[A-Za-z0-9](?:[A-Za-z0-9_.:-]{0,253}[A-Za-z0-9])?$",
    ),
]
WalLsn = Annotated[str, StringConstraints(pattern=r"^[0-9A-F]+/[0-9A-F]+$")]
_TOOL_VERSION = re.compile(r"\(PostgreSQL\)\s+(?P<major>[0-9]+)(?:\.[0-9]+)?")
_CONTROL_SYSTEM_IDENTIFIER = re.compile(
    rb"^Database system identifier:\s*(?P<value>[0-9]+)\s*$", re.MULTILINE
)
_CONTROL_TIMELINE = re.compile(
    rb"^Latest checkpoint's TimeLineID:\s*(?P<value>[0-9]+)\s*$", re.MULTILINE
)
_USER_SCHEMA_PREDICATE = "n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'"


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PostgresBackupError(RuntimeError):
    """Stable, redacted PostgreSQL backup failure."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")


class PostgresEndpoint(_StrictModel):
    """Structured libpq endpoint; its password is never rendered into argv."""

    host: SafeHost
    port: int = Field(default=5432, ge=1, le=65535)
    database: SafeName
    username: SafeName
    password: SecretStr
    sslmode: Literal["disable", "allow", "prefer", "require", "verify-ca", "verify-full"] = (
        "verify-full"
    )

    @field_validator("password")
    @classmethod
    def reject_invalid_password(cls, value: SecretStr) -> SecretStr:
        raw = value.get_secret_value()
        if not raw or "\n" in raw or "\r" in raw or "\x00" in raw:
            raise ValueError("PostgreSQL password contains forbidden characters")
        return value

    def connection_kwargs(self) -> dict[str, object]:
        return {
            "host": self.host,
            "port": self.port,
            "dbname": self.database,
            "user": self.username,
            "password": self.password.get_secret_value(),
            "sslmode": self.sslmode,
        }

    def command_environment(self, *, passfile: Path) -> dict[str, str]:
        return {
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "PGCONNECT_TIMEOUT": "10",
            "PGDATABASE": self.database,
            "PGHOST": self.host,
            "PGPASSFILE": str(passfile),
            "PGPORT": str(self.port),
            "PGSSLMODE": self.sslmode,
            "PGUSER": self.username,
        }


class MaintenanceBackupLease(_StrictModel):
    environment_id: SafeName
    operation_id: SafeName
    owner_instance_id: UUID
    fencing_token: int = Field(gt=0)


class PostgresToolchain(_StrictModel):
    """Argument prefixes allow a dedicated external Job or test container."""

    pg_dump: tuple[str, ...] = ("pg_dump",)
    pg_restore: tuple[str, ...] = ("pg_restore",)
    pg_basebackup: tuple[str, ...] = ("pg_basebackup",)
    pg_controldata: tuple[str, ...] = ("pg_controldata",)
    pg_verifybackup: tuple[str, ...] = ("pg_verifybackup",)

    @field_validator("pg_dump", "pg_restore", "pg_basebackup", "pg_controldata", "pg_verifybackup")
    @classmethod
    def require_bounded_argv_prefix(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value or len(value) > 32:
            raise ValueError("PostgreSQL tool argv prefix must contain 1..32 arguments")
        if any(not item or "\x00" in item or "\n" in item or "\r" in item for item in value):
            raise ValueError("PostgreSQL tool argv prefix contains invalid text")
        return value


def compose_functional_postgres_toolchain(
    staging_directory: Path,
    *,
    run_id: str,
) -> PostgresToolchain:
    """Use the pinned Compose PostgreSQL image for host-side functional CLI tools."""

    if re.fullmatch(r"[a-z0-9][a-z0-9-]{5,63}", run_id) is None:
        raise PostgresBackupError(
            "BACKUP_POSTGRES_CONFIGURATION_INVALID",
            "the functional PostgreSQL tool run ID is invalid",
        )
    staging = _assert_secure_directory(staging_directory)
    common = (
        "docker",
        "run",
        "--rm",
        "--network",
        "host",
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "--label",
        f"hc.migration.run_id={run_id}",
        "--volume",
        f"{staging}:{staging}",
        "--env",
        "LANG",
        "--env",
        "LC_ALL",
        "--env",
        "PGCONNECT_TIMEOUT",
        "--env",
        "PGDATABASE",
        "--env",
        "PGHOST",
        "--env",
        "PGPASSFILE",
        "--env",
        "PGPORT",
        "--env",
        "PGSSLMODE",
        "--env",
        "PGUSER",
        (
            "postgres:16.10-bookworm@sha256:"
            "61c57e5eeda4d69232c97cb23ae5d95d170a1a2fd0b40a6b4f34fb56819b056d"
        ),
    )
    return PostgresToolchain(
        pg_dump=(*common, "pg_dump"),
        pg_restore=(*common, "pg_restore"),
    )


class PostgresWalAnchor(_StrictModel):
    format_version: Literal["postgresql-wal-anchor/v1"] = "postgresql-wal-anchor/v1"
    system_identifier: int = Field(gt=0)
    timeline_id: int = Field(gt=0)
    wal_lsn: WalLsn
    server_version: str = Field(min_length=1, max_length=128)
    server_major: int = Field(ge=14, le=99)
    database_name: SafeName
    in_recovery: bool
    physical_recovery_ready: Literal[False] = False

    def manifest_coordinate(self) -> str:
        return (
            "postgresql-wal-anchor/v1:"
            f"system={self.system_identifier};timeline={self.timeline_id};lsn={self.wal_lsn}"
        )


class TableContentDigest(_StrictModel):
    schema_name: str = Field(min_length=1, max_length=128)
    table_name: str = Field(min_length=1, max_length=128)
    row_count: int = Field(ge=0)
    content_sha256: Sha256


class DatabaseVerificationEvidence(_StrictModel):
    database_size_bytes: int = Field(ge=0)
    migration_count: int = Field(gt=0)
    migration_sha256: Sha256
    schema_object_count: int = Field(ge=0)
    schema_sha256: Sha256
    constraint_count: int = Field(ge=0)
    constraint_sha256: Sha256
    sequence_count: int = Field(ge=0)
    sequence_sha256: Sha256
    tables: tuple[TableContentDigest, ...]
    aggregate_sha256: Sha256

    @model_validator(mode="after")
    def require_sorted_unique_tables(self) -> DatabaseVerificationEvidence:
        names = [(table.schema_name, table.table_name) for table in self.tables]
        if names != sorted(names) or len(names) != len(set(names)):
            raise ValueError("table evidence must be sorted and unique")
        return self


class LogicalDumpArtifact(_StrictModel):
    path: Path
    size_bytes: int = Field(gt=0)
    sha256: Sha256
    archive_format: Literal["postgresql_custom"] = "postgresql_custom"
    server_major: int = Field(ge=14, le=99)
    wal_anchor: PostgresWalAnchor
    source_evidence: DatabaseVerificationEvidence


class ManifestLogicalDumpArtifact(_StrictModel):
    """Logical dump evidence reconstructed only from an authenticated manifest."""

    path: Path
    size_bytes: int = Field(gt=0)
    sha256: Sha256
    archive_format: Literal["postgresql_custom"] = "postgresql_custom"
    server_major: int = Field(ge=14, le=99)
    server_version: str = Field(min_length=1, max_length=63)
    source_database: SafeName
    source_evidence: DatabaseVerificationEvidence


class RestoreVerificationReport(_StrictModel):
    target_database: SafeName
    server_major: int = Field(ge=14, le=99)
    migration_match: Literal[True] = True
    schema_match: Literal[True] = True
    constraints_match: Literal[True] = True
    row_count_match: Literal[True] = True
    content_hash_match: Literal[True] = True
    aggregate_sha256: Sha256


class PhysicalBackupFile(_StrictModel):
    relative_path: str = Field(
        min_length=1,
        max_length=1024,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,1023}$",
    )
    size_bytes: int = Field(ge=0)
    sha256: Sha256

    @field_validator("relative_path")
    @classmethod
    def require_normalized_path(cls, value: str) -> str:
        if any(part in {"", ".", ".."} for part in value.split("/")):
            raise ValueError("physical backup file path is not normalized")
        return value


class PhysicalBaselineArtifact(_StrictModel):
    path: Path
    server_major: int = Field(ge=14, le=99)
    system_identifier: int = Field(gt=0)
    timeline_id: int = Field(gt=0)
    start_lsn: WalLsn
    end_lsn: WalLsn
    manifest_sha256: Sha256
    total_bytes: int = Field(gt=0)
    files: tuple[PhysicalBackupFile, ...] = Field(min_length=1)
    aggregate_sha256: Sha256
    baseline_recovery_ready: Literal[True] = True

    @model_validator(mode="after")
    def require_sorted_unique_files(self) -> PhysicalBaselineArtifact:
        paths = [item.relative_path for item in self.files]
        if paths != sorted(paths) or len(paths) != len(set(paths)):
            raise ValueError("physical backup files must be sorted and unique")
        return self


class WalArchiveReceipt(_StrictModel):
    format_version: Literal["postgresql-wal-archive-receipt/v1"] = (
        "postgresql-wal-archive-receipt/v1"
    )
    archive_reference: str = Field(pattern=r"^wal-archive://[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
    system_identifier: int = Field(gt=0)
    timeline_id: int = Field(gt=0)
    continuous_from_lsn: WalLsn
    continuous_through_lsn: WalLsn
    immutable: Literal[True] = True
    verified_at: AwareDatetime
    retained_until: AwareDatetime
    verification_sha256: Sha256


class PostgresPITREvidence(_StrictModel):
    format_version: Literal["postgresql-pitr-evidence/v1"] = "postgresql-pitr-evidence/v1"
    baseline: PhysicalBaselineArtifact
    wal_archive: WalArchiveReceipt
    recovery_target_lsn: WalLsn
    physical_recovery_ready: Literal[True] = True


class WalArchiveVerificationPort(Protocol):
    """External immutable WAL provider verification boundary."""

    def verify_for_baseline(self, baseline: PhysicalBaselineArtifact) -> WalArchiveReceipt: ...


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: bytes = b""


class CommandRunner(Protocol):
    def run(
        self,
        argv: Sequence[str],
        *,
        environment: Mapping[str, str],
        cwd: Path,
        timeout_seconds: int,
        capture_stdout: bool = False,
    ) -> CommandResult: ...


class SubprocessCommandRunner:
    """No shell, no ambient environment, and no database stderr disclosure."""

    def run(
        self,
        argv: Sequence[str],
        *,
        environment: Mapping[str, str],
        cwd: Path,
        timeout_seconds: int,
        capture_stdout: bool = False,
    ) -> CommandResult:
        try:
            completed = subprocess.run(
                list(argv),
                cwd=cwd,
                env=dict(environment),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE if capture_stdout else subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=timeout_seconds,
            )
        except FileNotFoundError as exc:
            raise PostgresBackupError(
                "BACKUP_POSTGRES_TOOL_NOT_FOUND",
                "a required PostgreSQL client program is unavailable",
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise PostgresBackupError(
                "BACKUP_POSTGRES_TOOL_TIMEOUT",
                "a PostgreSQL client program exceeded its deadline",
            ) from exc
        stdout = completed.stdout or b""
        if len(stdout) > 4096:
            raise PostgresBackupError(
                "BACKUP_POSTGRES_TOOL_OUTPUT_INVALID",
                "PostgreSQL client identity output exceeded its bound",
            )
        return CommandResult(returncode=completed.returncode, stdout=stdout)


def _assert_secure_directory(directory: Path) -> Path:
    resolved = directory.resolve(strict=True)
    info = resolved.stat()
    if not stat.S_ISDIR(info.st_mode) or directory.is_symlink():
        raise PostgresBackupError(
            "BACKUP_POSTGRES_STAGING_UNSAFE", "the staging path is not a real directory"
        )
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise PostgresBackupError(
            "BACKUP_POSTGRES_STAGING_UNSAFE",
            "the staging directory must be owner-only",
        )
    return resolved
