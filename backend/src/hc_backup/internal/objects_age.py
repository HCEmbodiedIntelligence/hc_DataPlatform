"""Subprocess age CLI encryption and decryption adapters."""

from __future__ import annotations

import os
import stat
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from threading import Lock
from typing import BinaryIO, cast

from pydantic import TypeAdapter

from .objects_contracts import (
    _AGE_VERSION,
    AgeRecipient,
    AgeToolchain,
    ObjectBackupError,
)


class _AgeCliBase:
    def __init__(
        self,
        toolchain: AgeToolchain | None = None,
        *,
        command_timeout_seconds: int = 7_200,
    ) -> None:
        if command_timeout_seconds < 1:
            raise ValueError("age command timeout must be positive")
        self._toolchain = toolchain or AgeToolchain()
        self._timeout = command_timeout_seconds
        self._version_lock = Lock()
        self._version_verified = False

    @staticmethod
    def _environment() -> dict[str, str]:
        return {
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        }

    def _assert_version(self, *, cwd: Path) -> None:
        with self._version_lock:
            if self._version_verified:
                return
            try:
                completed = subprocess.run(
                    [*self._toolchain.age, "--version"],
                    cwd=cwd,
                    env=self._environment(),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    check=False,
                    timeout=min(self._timeout, 30),
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise ObjectBackupError(
                    "BACKUP_OBJECT_AGE_UNAVAILABLE",
                    "the pinned age tool could not be executed",
                ) from exc
            match = _AGE_VERSION.match(completed.stdout.decode("ascii", errors="ignore").strip())
            if (
                completed.returncode != 0
                or match is None
                or match.group("version") != self._toolchain.required_version
            ):
                raise ObjectBackupError(
                    "BACKUP_OBJECT_AGE_VERSION_MISMATCH",
                    "the age tool version does not match the backup image contract",
                )
            self._version_verified = True


class AgeCliEncryptor(_AgeCliBase):
    """Streaming age X25519 encryption; recipient material is public."""

    def __init__(
        self,
        recipient: AgeRecipient,
        toolchain: AgeToolchain | None = None,
        *,
        command_timeout_seconds: int = 7_200,
    ) -> None:
        super().__init__(toolchain, command_timeout_seconds=command_timeout_seconds)
        try:
            self.recipient = TypeAdapter(AgeRecipient).validate_python(recipient)
        except Exception as exc:
            raise ObjectBackupError(
                "BACKUP_OBJECT_AGE_RECIPIENT_INVALID",
                "the age X25519 recipient is invalid",
            ) from exc

    @contextmanager
    def open(self, destination: Path, *, cwd: Path) -> Iterator[BinaryIO]:
        self._assert_version(cwd=cwd)
        descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        output = os.fdopen(descriptor, "wb", buffering=0)
        process: subprocess.Popen[bytes] | None = None
        try:
            process = subprocess.Popen(
                [*self._toolchain.age, "--encrypt", "--recipient", self.recipient],
                cwd=cwd,
                env=self._environment(),
                stdin=subprocess.PIPE,
                stdout=output,
                stderr=subprocess.DEVNULL,
            )
            if process.stdin is None:
                raise ObjectBackupError(
                    "BACKUP_OBJECT_AGE_FAILED", "the age encryptor did not open its input"
                )
            yield cast(BinaryIO, process.stdin)
            process.stdin.close()
            returncode = process.wait(timeout=self._timeout)
            if returncode != 0:
                raise ObjectBackupError(
                    "BACKUP_OBJECT_AGE_FAILED", "age encryption did not complete"
                )
            output.flush()
            os.fsync(output.fileno())
        except BaseException:
            if process is not None and process.poll() is None:
                process.kill()
                with suppress(Exception):
                    process.wait(timeout=5)
            raise
        finally:
            output.close()


class AgeCliDecryptor(_AgeCliBase):
    """Streaming age decryption using an owner-only identity file."""

    def __init__(
        self,
        identity_path: Path,
        toolchain: AgeToolchain | None = None,
        *,
        command_timeout_seconds: int = 7_200,
    ) -> None:
        super().__init__(toolchain, command_timeout_seconds=command_timeout_seconds)
        resolved = identity_path.resolve(strict=True)
        info = resolved.stat()
        if (
            identity_path.is_symlink()
            or not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & 0o077
        ):
            raise ObjectBackupError(
                "BACKUP_OBJECT_AGE_IDENTITY_UNSAFE",
                "the age identity file must be an owner-only regular file",
            )
        self._identity_path = resolved

    @contextmanager
    def open(self, source: Path, *, cwd: Path) -> Iterator[BinaryIO]:
        self._assert_version(cwd=cwd)
        process: subprocess.Popen[bytes] | None = None
        encrypted = source.open("rb")
        try:
            process = subprocess.Popen(
                [
                    *self._toolchain.age,
                    "--decrypt",
                    "--identity",
                    str(self._identity_path),
                ],
                cwd=cwd,
                env=self._environment(),
                stdin=encrypted,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            if process.stdout is None:
                raise ObjectBackupError(
                    "BACKUP_OBJECT_AGE_FAILED", "the age decryptor did not open its output"
                )
            yield cast(BinaryIO, process.stdout)
            process.stdout.close()
            returncode = process.wait(timeout=self._timeout)
            if returncode != 0:
                raise ObjectBackupError(
                    "BACKUP_OBJECT_AGE_FAILED", "age decryption did not complete"
                )
        except BaseException:
            if process is not None and process.poll() is None:
                process.kill()
                with suppress(Exception):
                    process.wait(timeout=5)
            raise
        finally:
            encrypted.close()
