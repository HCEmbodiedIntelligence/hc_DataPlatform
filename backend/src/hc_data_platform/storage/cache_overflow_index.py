"""Save the lookup data for historical cache URLs alongside their verified OSS payloads."""

import gzip
import hashlib
import json
import os
import shutil
import tempfile
import uuid
from collections import Counter
from pathlib import Path

from hc_data_platform.storage.migrate_cache_overflow import _directories, _inspect, _remote_devices


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def save_index(cache):
    overflow = cache.overflow
    overflow.check_mount()
    totals = Counter()
    devices = _remote_devices()
    safe_headers = {"content-type", "content-disposition", "content-encoding", "content-length",
                    "cache-control", "x-oss-meta-sha256", "x-oss-forbid-overwrite"}
    with tempfile.TemporaryDirectory(prefix="cache-oss-index-") as tmp:
        index = Path(tmp) / "index.jsonl.gz"
        with index.open("xb") as packed, gzip.GzipFile(fileobj=packed, mode="wb", mtime=0) as gz:
            for directory, _ in sorted(_directories(cache, ())):
                try:
                    key, _, _, _, _ = _inspect(cache, directory, None, devices, None)
                    with cache.lock(key):
                        _, size, digest, state, _ = _inspect(cache, directory, key, devices, None)
                        if state != "linked":
                            totals["pending_local"] += 1
                            continue
                        relative = overflow.target(directory / "payload").relative_to(overflow.root)
                        meta = json.loads((directory / "meta.json").read_bytes())
                        # Only rebuild fields needed by the historical bucket. Never archive
                        # request headers/credentials or process configuration.
                        headers = {k: v for k, v in meta["headers"].items() if k.lower() in safe_headers}
                        minimal = {k: meta[k] for k in ("key","scope","etag","sha256","size","modified")}
                        minimal["headers"] = headers
                        value = {"payload":relative.as_posix(), "metadata":minimal}
                        gz.write(json.dumps(value, separators=(",", ":"), sort_keys=True).encode() + b"\n")
                        totals["indexed_objects"] += 1
                        totals["indexed_payload_bytes"] += size
                except FileNotFoundError:
                    totals["removed_during_scan"] += 1
        digest = _digest(index)
        folder = overflow.root / ".recovery-index-v1"
        folder.mkdir(exist_ok=True)
        if folder.is_symlink() or folder.stat().st_dev != overflow.root.stat().st_dev:
            raise ValueError("Expected the configured OSS mount for the recovery index")
        dest = folder / f"{uuid.uuid4().hex}-{digest}.jsonl.gz"
        with dest.open("xb") as output, index.open("rb") as source:
            shutil.copyfileobj(source, output)
            output.flush()
            os.fsync(output.fileno())
        overflow.check_mount()
        if _digest(dest) != digest:
            raise OSError("Stored OSS recovery index failed read-back validation")
        return {**totals, "index_relative":str(dest.relative_to(overflow.root)),
                "index_sha256":digest, "index_bytes":dest.stat().st_size}


if __name__ == "__main__":
    from hc_data_platform.core.config import get_settings
    from hc_data_platform.storage.local_cache import LocalCacheBucket

    settings = get_settings()
    cache = LocalCacheBucket(settings.object_store_cache_root, settings.data_source_credential_key.get_secret_value())
    print(json.dumps(save_index(cache)))
