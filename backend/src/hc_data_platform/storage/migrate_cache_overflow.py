"""Inventory or migrate legacy LocalCacheBucket payloads to its configured OSSFS overflow.

Run as the cache service account. The default inventory reads metadata and inode sizes.
With --apply, each selected payload and the closed OSS object must match its frozen digest
before the single local payload name changes. Existing signed URLs and metadata survive.
"""

import argparse
import errno
import hashlib
import json
import os
import re
import stat
import tempfile
import uuid
from collections import Counter
from pathlib import Path

from hc_data_platform.storage.local_cache import CACHE_KINDS, LocalCacheBucket


def _directories(cache, keys):
    if keys:
        for key in dict.fromkeys(keys):
            yield cache.directory(key), key
        return
    for kind in sorted(CACHE_KINDS):
        folder = cache.root / kind
        if folder.is_symlink():
            raise ValueError(f"unexpected cache kind symlink: {kind}")
        if folder.is_dir():
            for directory in sorted(folder.iterdir()):
                if re.fullmatch("[0-9a-f]{64}", directory.name):
                    yield directory, None


def _remote_devices():
    devices = set()
    with open("/proc/self/mountinfo") as mounts:
        for line in mounts:
            before, _, after = line.partition(" - ")
            fs_type = after.split()[0]
            if fs_type.startswith(("fuse.ossfs", "nfs", "ceph", "cifs", "smb3", "fuse.s3fs", "fuse.rclone")):
                major, minor = before.split()[2].split(":")
                devices.add(os.makedev(int(major), int(minor)))
    return devices


def _inspect(cache, directory, expected_key, remote_devices, payload_device):
    if directory.parent.is_symlink() or directory.is_symlink() or not directory.is_dir():
        raise ValueError("cache entry is not a real directory")
    metadata = directory / "meta.json"
    meta_stat = metadata.lstat()
    if not stat.S_ISREG(meta_stat.st_mode) or meta_stat.st_dev in remote_devices:
        raise ValueError("cache metadata is not a regular file")
    meta = json.loads(metadata.read_bytes())
    key = meta["key"]
    if not isinstance(key, str) or cache.directory(key) != directory or (expected_key is not None and key != expected_key):
        raise ValueError("cache metadata does not own this directory")
    size, sha = meta["size"], meta["sha256"]
    headers = meta["headers"]
    if (type(size) is not int or size < 0 or not isinstance(sha, str)
            or not re.fullmatch("[0-9a-f]{64}", sha) or not isinstance(headers, dict)
            or headers.get("x-oss-meta-sha256", sha) != sha
            or ("content-length" in headers and int(headers["content-length"]) != size)):
        raise ValueError("invalid cache size or SHA-256 declaration")
    payload = directory / "payload"
    info = payload.lstat()
    if stat.S_ISLNK(info.st_mode):
        cache.overflow.target(payload)  # Reject any unrecognized target; leave existing references alone.
        return key, size, sha, "linked", 0
    if not stat.S_ISREG(info.st_mode) or info.st_dev in remote_devices or info.st_size != size:
        raise ValueError("local payload is not a regular file of the declared size")
    # An open reader (or additional hard link) may retain blocks after replacement.
    status = "local" if payload_device is None or info.st_dev == payload_device else "skipped_other_device"
    return key, size, sha, status, info.st_blocks * 512 if info.st_nlink == 1 else 0


def _new_object(overflow):
    root = overflow.root
    if root is None or not root.is_absolute() or ".." in root.parts:
        raise ValueError("an absolute configured HC_CACHE_OSS_OVERFLOW_ROOT is required")
    overflow.check_mount()
    token = uuid.uuid4().hex
    directory = root / token[:2]
    directory.mkdir(parents=True, exist_ok=True)
    overflow.check_mount()
    if directory.is_symlink() or directory.stat().st_dev != root.stat().st_dev:
        raise ValueError("unexpected overflow shard directory")
    return directory / token


def _copy_verify(cache, directory, size, expected):
    payload = directory / "payload"
    remote = _new_object(cache.overflow)
    # Exclusive creation establishes ownership: a UUID collision must never delete another object.
    with tempfile.TemporaryDirectory(prefix=".migrate-", dir=directory) as temp:
        new_link = Path(temp) / "payload"
        dest = remote.open("xb")
        try:
            digest = hashlib.sha256()
            count = 0
            with dest, payload.open("rb") as src:
                for block in iter(lambda: src.read(1024 * 1024), b""):
                    count += len(block)
                    if count > size or dest.write(block) != len(block):
                        raise OSError(errno.EIO, "unexpected payload size or incomplete OSS write")
                    digest.update(block)
                dest.flush()
                os.fsync(dest.fileno())
            if count != size or digest.hexdigest() != expected:
                raise ValueError("local content differs from its declared SHA-256 or size")
            cache.overflow.check_mount()
            if not stat.S_ISREG(remote.lstat().st_mode) or remote.stat().st_size != size:
                raise ValueError("closed OSS payload differs from the declared size")
            with remote.open("rb") as copied:
                if hashlib.file_digest(copied, "sha256").hexdigest() != expected:
                    raise ValueError("closed OSS payload differs from the declared SHA-256")
                cache.overflow.check_mount()
                new_link.symlink_to(remote)
                os.replace(new_link, payload)
        except BaseException:
            # A signal can arrive just after replace. A published reference must stay readable.
            if not payload.is_symlink() or os.readlink(payload) != str(remote):
                cache.overflow.release(remote)
            raise


def migrate(cache, *, apply=False, keys=(), max_bytes=None, max_objects=None, payload_device=None):
    """Return per-kind audit counts. Dry runs do not lock, touch metadata, or write objects."""
    for limit in (max_bytes, max_objects):
        if limit is not None and (type(limit) is not int or limit < 0):
            raise ValueError("migration limits must be nonnegative integers")
    device = None
    if payload_device is not None:
        if not isinstance(payload_device, str) or not re.fullmatch(r"[0-9]+:[0-9]+", payload_device):
            raise ValueError("payload device must use MAJOR:MINOR in decimal")
        major, minor = map(int, payload_device.split(":"))
        device = os.makedev(major, minor)
    if apply:
        if not cache.overflow.root:
            raise ValueError("configure HC_CACHE_OSS_OVERFLOW_ROOT before migration")
        cache.overflow.check_mount()
    counts = {kind: Counter() for kind in sorted(CACHE_KINDS)}
    selected = used = errors = 0
    examples = []
    remote_devices = _remote_devices()
    for directory, expected_key in _directories(cache, keys):
        stats = counts[directory.parent.name]
        try:
            key, size, digest, status, blocks = _inspect(cache, directory, expected_key, remote_devices, device)
            if apply and status == "local" and _within(size, used, selected, max_bytes, max_objects):
                with cache.lock(key):
                    key, size, digest, status, blocks = _inspect(cache, directory, key, remote_devices, device)
                    if status == "local" and _within(size, used, selected, max_bytes, max_objects):
                        _copy_verify(cache, directory, size, digest)
                        status = "migrated"
            if status == "local":
                status = "eligible" if _within(size, used, selected, max_bytes, max_objects) else "limited"
            stats[status + "_objects"] += 1
            stats[status + "_bytes"] += size
            if status == "skipped_other_device":
                stats["skipped_other_device_allocated_bytes"] += blocks
            if status in {"eligible", "migrated"}:
                used += size
                selected += 1
                stats["selected_allocated_bytes"] += blocks
        except (ValueError, TypeError, KeyError, OSError) as exc:
            errors += 1
            stats["errors"] += 1
            if len(examples) < 20:
                examples.append({"entry": str(directory.relative_to(cache.root)), "error": str(exc)})
    return {"mode": "apply" if apply else "dry-run", "selected_objects": selected, "selected_bytes": used,
            "payload_device": payload_device, "errors": errors, "error_examples": examples, "kinds": counts}


def _within(size, used, selected, max_bytes, max_objects):
    return ((max_bytes is None or used + size <= max_bytes)
            and (max_objects is None or selected < max_objects))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="verify and atomically switch selected payloads")
    parser.add_argument("--key", action="append", default=[], help="select an exact logical key (repeatable)")
    parser.add_argument("--max-bytes", type=int, help="maximum total logical bytes selected")
    parser.add_argument("--max-objects", type=int, help="maximum number of selected payloads")
    parser.add_argument("--payload-device", metavar="MAJOR:MINOR", help="select regular payloads on this inode device")
    args = parser.parse_args(argv)
    from hc_data_platform.core.config import get_settings

    settings = get_settings()
    if not Path(settings.object_store_cache_root).is_dir():
        parser.error("configured local cache root does not exist")
    cache = LocalCacheBucket(settings.object_store_cache_root, settings.data_source_credential_key.get_secret_value())
    report = migrate(cache, apply=args.apply, keys=args.key, max_bytes=args.max_bytes,
                     max_objects=args.max_objects, payload_device=args.payload_device)
    print(json.dumps(report, sort_keys=True))
    return int(bool(report["errors"]))


if __name__ == "__main__":
    raise SystemExit(main())

