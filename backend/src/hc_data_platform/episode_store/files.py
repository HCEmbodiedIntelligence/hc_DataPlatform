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
        self.total = 0
        # Hold the lease during a read: cached files cannot be evicted underneath
        # Arrow/FFmpeg. Each service instance has a bounded independent cache.
        self.lock = threading.RLock()

    def close(self):
        with self.lock:
            self.entries.clear()
            self.total = 0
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
            while self.total + entry.size > self.capacity:
                _, (old, size) = self.entries.popitem(last=False)
                old.unlink()
                self.total -= size
            self.entries[entry.sha256] = (target, entry.size)
            self.total += entry.size

    @contextmanager
    def file(self, storage, key: str, entry: FileEntry):
        if entry.size > self.max_object:
            raise ValueError("package object exceeds configured local reader disk limit")
        with self.lock, ExitStack() as stack:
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
                yield path
                return
            directory = self.root if self.capacity else Path(stack.enter_context(tempfile.TemporaryDirectory(dir=self.root)))
            path = directory / entry.sha256
            digest, total = hashlib.sha256(), 0
            try:
                with span("CACHE_READBACK"), path.open("xb") as output:
                    for chunk in storage.read_chunks(key):
                        total += len(chunk)
                        if total > entry.size:
                            raise PackageConflict("package object exceeds manifest size")
                        digest.update(chunk)
                        output.write(chunk)
                if total != entry.size or digest.hexdigest() != entry.sha256:
                    raise PackageConflict("package file hash differs from committed manifest")
                if self.capacity and entry.size <= self.capacity:
                    while self.total + entry.size > self.capacity:
                        _, (old, size) = self.entries.popitem(last=False)
                        old.unlink()
                        self.total -= size
                    self.entries[entry.sha256] = (path, total)
                    self.total += total
                yield path
            finally:
                # Only private cache/temp copies are removed; no storage deletes.
                if entry.sha256 not in self.entries:
                    path.unlink(missing_ok=True)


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
