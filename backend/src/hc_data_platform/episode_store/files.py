"""Authorized immutable package files and a bounded, process-private disk cache.

Public callers supply identity/version and a manifest-relative name. Object keys
come exclusively from a committed PostgreSQL receipt and its verified manifest.
Initial access verifies all bytes; later seeks reuse the verified local file.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
from collections import OrderedDict
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from pathlib import Path

from hc_data_platform.core.ingest_timing import span

from .errors import PackageConflict
from .models import CommitReceipt, EpisodeIdentity, FileEntry, PackageManifest
from .scope import assert_scope


_export_reads = ContextVar("episode_export_reads", default=None)


@contextmanager
def reuse_export_reads(prefix, shared):
    # Each prepare request and its submitted build share this immutable version.
    token = _export_reads.set((prefix.rstrip("/") + "/", shared, {}))
    try:
        yield
    finally:
        _export_reads.reset(token)


def package_head(storage, key):
    active = _export_reads.get()
    if active is None or not key.startswith(active[0]):
        return storage.head(key)
    headers = active[2]
    if key not in headers:
        headers[key] = storage.head(key)
    return headers[key]


class VerifiedFileCache:
    def __init__(
        self, directory: Path, *, capacity_bytes=2 * 1024**3, max_object_bytes=32 * 1024**3
    ):
        if capacity_bytes < 0 or max_object_bytes < max(1, capacity_bytes):
            raise ValueError("invalid package cache limits")
        directory.mkdir(parents=True, exist_ok=True)
        self._temporary = tempfile.TemporaryDirectory(prefix="episode-reader-", dir=directory)
        self.root = Path(self._temporary.name)
        from hc_data_platform.storage.staging_lease import staging_lease
        self._staging_lease = staging_lease(self.root)
        self._staging_lease.__enter__()
        self.capacity, self.max_object = capacity_bytes, max_object_bytes
        self.entries = OrderedDict()
        self._pinned: dict[str, int] = {}
        self.total = 0
        self._mem_entries: OrderedDict[str, bytes] = OrderedDict()
        self._mem_total = 0
        self._mem_capacity = 64 * 1024**2
        self._mem_max_item = 256 * 1024
        # Hold the lease during a read: cached files cannot be evicted underneath
        # Arrow/FFmpeg. Each service instance has a bounded independent cache.
        self.lock = threading.RLock()

    def _evict_for(self, needed_bytes: int) -> None:
        if not self.capacity or self.total + needed_bytes <= self.capacity:
            return
        for sha in list(self.entries):
            if self.total + needed_bytes <= self.capacity:
                break
            if self._pinned.get(sha, 0) > 0:
                continue
            old, size = self.entries.pop(sha)
            old.unlink(missing_ok=True)
            self.total -= size

    def _pin(self, sha: str) -> None:
        self._pinned[sha] = self._pinned.get(sha, 0) + 1

    def _unpin(self, sha: str) -> None:
        count = self._pinned.get(sha, 0)
        if count <= 1:
            self._pinned.pop(sha, None)
        else:
            self._pinned[sha] = count - 1

    def close(self):
        with self.lock:
            self.entries.clear()
            self._pinned.clear()
            self.total = 0
            self._mem_entries.clear()
            self._mem_total = 0
            self._temporary.cleanup()
            self._staging_lease.__exit__(None, None, None)

    def adopt(self, path: Path, entry: FileEntry):
        """Hard-link a file this process just committed, so readers skip the download."""
        if not self.capacity or entry.size > self.capacity:
            return
        with self.lock:
            if entry.sha256 in self.entries:
                return
            target = self.root / entry.sha256
            try:
                os.link(path, target)
            except OSError:
                return
            if target.stat().st_size != entry.size:
                target.unlink()
                return
            self._evict_for(entry.size)
            if self.total + entry.size > self.capacity:
                target.unlink(missing_ok=True)
                return
            self.entries[entry.sha256] = (target, entry.size)
            self.total += entry.size

    @contextmanager
    def file(self, storage, key: str, entry: FileEntry):
        if entry.size > self.max_object:
            raise ValueError("package object exceeds configured local reader disk limit")
        pinned_sha: str | None = None
        cached_path: Path | None = None
        with self.lock:
            active = _export_reads.get()
            if active is not None and active[1] is not self and key.startswith(active[0]) and entry.sha256 not in self.entries:
                shared = active[1]
                # A shared reader can be busy decoding another Episode. In that
                # case this build can use its own verified read immediately.
                if shared.lock.acquire(blocking=False):
                    try:
                        item = shared.entries.get(entry.sha256)
                        if item is not None and item[1] == entry.size:
                            self.adopt(item[0], entry)
                    finally:
                        shared.lock.release()
            cached = self.entries.get(entry.sha256)
            if cached is not None:
                path, size = cached
                if size != entry.size or path.stat().st_size != size:
                    raise PackageConflict("cached package file size mismatch")
                self.entries.move_to_end(entry.sha256)
                self._pin(entry.sha256)
                pinned_sha = entry.sha256
                cached_path = path
        if cached_path is not None:
            try:
                yield cached_path
            finally:
                with self.lock:
                    if pinned_sha is not None:
                        self._unpin(pinned_sha)
            return

        with ExitStack() as stack:
            directory = (
                self.root
                if self.capacity
                else Path(stack.enter_context(tempfile.TemporaryDirectory(dir=self.root)))
            )
            fd, tmp_name = tempfile.mkstemp(prefix=f".dl-{entry.sha256[:12]}-", dir=directory)
            os.close(fd)
            tmp_path = Path(tmp_name)
            digest, total = hashlib.sha256(), 0
            yield_path: Path | None = None
            try:
                with span("CACHE_READBACK"), tmp_path.open("wb") as output:
                    for chunk in storage.read_chunks(key):
                        total += len(chunk)
                        if total > entry.size:
                            raise PackageConflict("package object exceeds manifest size")
                        digest.update(chunk)
                        output.write(chunk)
                if total != entry.size or digest.hexdigest() != entry.sha256:
                    raise PackageConflict("package file hash differs from committed manifest")
                if self.capacity and entry.size <= self.capacity:
                    with self.lock:
                        existing = self.entries.get(entry.sha256)
                        if existing is not None:
                            path, size = existing
                            if size != entry.size or path.stat().st_size != size:
                                raise PackageConflict("cached package file size mismatch")
                            self.entries.move_to_end(entry.sha256)
                            self._pin(entry.sha256)
                            pinned_sha = entry.sha256
                            yield_path = path
                        else:
                            self._evict_for(entry.size)
                            if self.total + entry.size <= self.capacity:
                                target = self.root / entry.sha256
                                os.replace(tmp_path, target)
                                self.entries[entry.sha256] = (target, total)
                                self.total += total
                                self._pin(entry.sha256)
                                pinned_sha = entry.sha256
                                yield_path = target
                            else:
                                yield_path = tmp_path
                else:
                    yield_path = tmp_path
                yield yield_path
            finally:
                if pinned_sha is not None:
                    with self.lock:
                        self._unpin(pinned_sha)
                # Only private temp copies are removed; never delete cached/storage files.
                if tmp_path.exists():
                    tmp_path.unlink(missing_ok=True)

    def read_verified_bytes(
        self,
        storage,
        key: str,
        *,
        expected_sha256: str,
        expected_size: int | None = None,
        max_bytes: int = 16 * 1024**2,
    ) -> bytes:
        limit = expected_size if expected_size is not None else max_bytes
        if limit <= 0 or limit > max_bytes:
            raise ValueError("package object exceeds reader limit")
        pinned_path: Path | None = None
        with self.lock:
            mem = self._mem_entries.get(expected_sha256)
            if mem is not None:
                if (expected_size is not None and len(mem) != expected_size) or len(mem) > max_bytes:
                    raise PackageConflict("cached package file size mismatch")
                self._mem_entries.move_to_end(expected_sha256)
                return mem
            cached = self.entries.get(expected_sha256)
            if cached is not None:
                path, size = cached
                if (expected_size is not None and size != expected_size) or size > max_bytes:
                    raise PackageConflict("cached package file size mismatch")
                self.entries.move_to_end(expected_sha256)
                self._pin(expected_sha256)
                pinned_path = path
        if pinned_path is not None:
            try:
                data = pinned_path.read_bytes()
            finally:
                with self.lock:
                    self._unpin(expected_sha256)
            if expected_size is not None and len(data) != expected_size:
                raise PackageConflict("cached package file size mismatch")
            return data

        from hc_data_platform.object_storage.providers import _not_found

        raw = bytearray()
        try:
            with span("CACHE_READBACK"):
                for chunk in storage.read_chunks(key):
                    raw.extend(chunk)
                    if len(raw) > limit:
                        raise PackageConflict("package object exceeds manifest size")
        except Exception as exc:
            if _not_found(exc):
                raise PackageConflict(
                    "committed package file is missing or has a different size"
                ) from exc
            raise
        data = bytes(raw)
        if expected_size is not None and len(data) != expected_size:
            raise PackageConflict("committed package file is missing or has a different size")
        if hashlib.sha256(data).hexdigest() != expected_sha256:
            raise PackageConflict("package file hash differs from committed manifest")
        if len(data) <= self._mem_max_item:
            with self.lock:
                if expected_sha256 in self._mem_entries:
                    self._mem_entries.move_to_end(expected_sha256)
                else:
                    while self._mem_entries and self._mem_total + len(data) > self._mem_capacity:
                        _, old_data = self._mem_entries.popitem(last=False)
                        self._mem_total -= len(old_data)
                    self._mem_entries[expected_sha256] = data
                    self._mem_total += len(data)
        if self.capacity and len(data) <= self.capacity:
            fd, tmp_name = tempfile.mkstemp(prefix=f".dl-{expected_sha256[:12]}-", dir=self.root)
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, "wb") as output:
                    output.write(data)
                with self.lock:
                    if expected_sha256 in self.entries:
                        self.entries.move_to_end(expected_sha256)
                    else:
                        self._evict_for(len(data))
                        if self.total + len(data) <= self.capacity:
                            target = self.root / expected_sha256
                            os.replace(tmp_path, target)
                            self.entries[expected_sha256] = (target, len(data))
                            self.total += len(data)
            finally:
                tmp_path.unlink(missing_ok=True)
        return data


class AuthorizedPackage:
    def __init__(self, receipt, manifest, storage, cache):
        self.receipt: CommitReceipt = receipt
        self.manifest: PackageManifest = manifest
        self.storage, self.cache = storage, cache
        self.entries = {entry.path: entry for entry in manifest.files}

    @contextmanager
    def file(self, relative: str):
        assert_scope(self.receipt.data.identity)
        if relative not in self.entries:
            raise KeyError("file is not part of the authorized committed package")
        key = f"{self.receipt.data.package_prefix}/{relative}"
        metadata = package_head(self.storage, key)
        if metadata is None or metadata.size != self.entries[relative].size:
            raise PackageConflict("committed package file is missing or has a different size")
        with self.cache.file(self.storage, key, self.entries[relative]) as path:
            yield path

    def document(self, relative: str):
        if self.entries[relative].size > 16 * 1024**2:
            raise ValueError("package JSON exceeds reader limit")
        with self.file(relative) as path:
            return json.loads(path.read_bytes())


class PackageFiles:
    def __init__(self, repository, storage, cache: VerifiedFileCache):
        self.repository, self.storage, self.cache = repository, storage, cache

    def open(self, identity: EpisodeIdentity, data_version_id: str) -> AuthorizedPackage:
        assert_scope(identity)
        # This exact-version lookup is mandatory even on a warm content cache.
        receipt = self.repository.get(identity, data_version_id)
        key = f"{receipt.data.package_prefix}/hc/manifest.json"
        head = package_head(self.storage, key)
        if head is None or not 0 < head.size <= 16 * 1024**2:
            raise PackageConflict("committed package manifest missing or too large")
        entry = FileEntry(
            path="manifest.json",
            size=head.size,
            sha256=receipt.manifest_sha256,
            media_type="application/json",
        )
        with self.cache.file(self.storage, key, entry) as path:
            manifest = PackageManifest.model_validate_json(path.read_bytes())
        source, data = manifest.input, receipt.data
        if (
            manifest.content_hash != data.content_hash
            or source.identity != identity
            or source.data_version_id != data.data_version_id
            or source.package_prefix != data.package_prefix
            or source.schema_snapshot_id != data.schema_snapshot_id
            or manifest.frame_count != data.frame_count
        ):
            raise PackageConflict("manifest differs from authorized data version")
        return AuthorizedPackage(receipt, manifest, self.storage, self.cache)
