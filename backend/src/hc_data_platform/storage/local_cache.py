"""Local, expiring storage for regenerable previews and delivery archives."""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import io
import json
import os
import re
import shutil
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote, urlencode

from .cache.overflow import CacheOverflow, PartStream

PREVIEW_CACHE_KINDS = frozenset({"recording-previews", "episode-previews", "episode-deliveries"})
CACHE_KINDS = PREVIEW_CACHE_KINDS | {"derived-mcap"}


def processing_cache_key(key):
    parts = key.split("/")
    if len(parts) < 7 or parts[0] != "derived-mcap":
        return False
    from hc_data_platform.continuous_recordings.derived_cache import evictable

    return bool(re.fullmatch("[a-f0-9]{64}", parts[5])) and evictable("/".join(parts[6:]))


class CacheError(RuntimeError):
    def __init__(self, status, code):
        super().__init__(code)
        self.status, self.code, self.message = status, code, code


class CacheBody:
    def __init__(self, stream, meta, byte_range=None):
        self.stream = stream
        start, end = byte_range or (0, meta["size"] - 1)
        start = start or 0
        end = meta["size"] - 1 if end is None else min(end, meta["size"] - 1)
        self.stream.seek(start)
        self.remaining = max(0, end - start + 1)
        self.content_length = self.remaining
        self.headers = {"content-length": str(self.content_length)}

    def read(self, size=-1):
        value = self.stream.read(self.remaining if size < 0 else min(size, self.remaining))
        self.remaining -= len(value)
        return value

    def close(self):
        self.stream.close()


class LocalCacheBucket:
    def __init__(self, root, signing_key, *, ttl_days=None, clock=time.time):
        service_uid = os.environ.get("HC_CACHE_SERVICE_UID")
        if service_uid is not None and os.geteuid() != int(service_uid):
            raise RuntimeError("Run cache operations as the configured platform service account")
        self.root = Path(root).resolve()
        self.overflow = CacheOverflow(
            os.environ.get("HC_CACHE_OSS_OVERFLOW_ROOT"),
            int(os.environ.get("HC_CACHE_LOCAL_RESERVE_BYTES", 12 * 1024**3)),
        )
        self.signing_key = signing_key.encode()
        self.ttl = None if ttl_days is None else ttl_days * 86400
        self.clock = clock
        self._last_sweep = 0.0
        self.root.mkdir(parents=True, exist_ok=True)

    def identity(self, key):
        parts = key.split("/")
        if (
            parts[0] not in CACHE_KINDS
            or (parts[0] == "derived-mcap" and not processing_cache_key(key))
            or any(p in {"", ".", ".."} for p in parts)
            or "\\" in key
            or "\x00" in key
        ):
            raise ValueError("invalid local cache key")
        return parts[0], hashlib.sha256(key.encode()).hexdigest()

    def directory(self, key):
        kind, identity = self.identity(key)
        return self.root / kind / identity

    @contextmanager
    def lock(self, key):
        kind, identity = self.identity(key)
        locks = self.root / ".locks" / kind
        locks.mkdir(parents=True, exist_ok=True)
        with (locks / identity).open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    @contextmanager
    def rebuild_lock(self, key):
        kind, identity = self.identity(key)
        directory = self.root / ".rebuild" / kind
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / identity).open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def metadata(self, key):
        try:
            directory = self.directory(key)
            data = json.loads((directory / "meta.json").read_text())
            if self.overflow.target(directory / "payload") is not None:
                self.overflow.check_mount()
            if data["key"] != key or not (self.directory(key) / "payload").is_file():
                raise CacheError(404, "NoSuchKey")
            return data
        except FileNotFoundError:
            raise CacheError(404, "NoSuchKey") from None

    def head_object(self, key):
        with self.lock(key):
            meta = self.metadata(key)
            return SimpleNamespace(
                content_length=meta["size"],
                etag=meta["etag"],
                last_modified=meta["modified"],
                headers={
                    **meta["headers"],
                    "content-length": str(meta["size"]),
                    "etag": meta["etag"],
                    "x-oss-meta-sha256": meta["sha256"],
                },
            )

    get_object_meta = head_object

    def get_object(self, key, *, byte_range=None, **kwargs):
        with self.lock(key):
            meta = self.metadata(key)
            directory = self.directory(key)
            body = CacheBody((directory / "payload").open("rb"), meta, byte_range)
            os.utime(directory / "meta.json", (self.clock(), self.clock()))
            return body

    def put_object(self, key, body, headers=None):
        self.sweep()
        with self.lock(key):
            return self._put_locked(key, body, headers)

    def put_bytes(self, key, body, *, if_none_match):
        self.put_object(
            key, body, headers={"x-oss-forbid-overwrite": "true"} if if_none_match else None
        )

    def _put_locked(self, key, body, headers):
        headers = {k.lower(): v for k, v in (headers or {}).items()}
        directory = self.directory(key)
        directory.parent.mkdir(parents=True, exist_ok=True)
        stream = io.BytesIO(body) if isinstance(body, (bytes, bytearray)) else body
        with tempfile.TemporaryDirectory(prefix=".write-", dir=directory.parent) as temp:
            staging = Path(temp)
            if directory.exists() and headers.get("x-oss-forbid-overwrite") == "true":
                raise CacheError(409, "FileAlreadyExists")
            size_hint = len(body) if isinstance(body, (bytes, bytearray)) else int(headers.get("content-length", 0))
            md5, sha, size = self.overflow.write(stream, staging / "payload", size_hint)
            from hc_data_platform.core.context import current_request_context

            try:
                context = current_request_context()
                scope = [context.organization_id, context.project_id, context.region_code]
            except RuntimeError:
                scope = None
            meta = dict(
                scope=scope,
                key=key,
                size=size,
                etag=md5,
                sha256=sha,
                modified=self.clock(),
                headers=headers,
            )
            old_target = self.overflow.target(directory / "payload")
            try:
                expected_sha = headers.get("x-oss-meta-sha256")
                if ((expected_sha is not None and sha != expected_sha)
                        or ("content-length" in headers and size != int(headers["content-length"]))):
                    raise ValueError("cache payload differs from its frozen receipt")
                (staging / "meta.json").write_text(json.dumps(meta))
                os.utime(staging / "meta.json", (self.clock(), self.clock()))
                if directory.exists():
                    backup = staging.parent / (".previous-" + uuid.uuid4().hex)
                    directory.rename(backup)
                    try:
                        staging.rename(directory)
                    except BaseException:
                        backup.rename(directory)
                        raise
                    shutil.rmtree(backup)
                else:
                    staging.rename(directory)
            except BaseException:
                self.overflow.release(self.overflow.target(staging / "payload"))
                raise
            self.overflow.release(old_target)
            return SimpleNamespace(etag=meta["etag"], headers={"x-oss-meta-sha256": sha})

    def remove_directory(self, directory):
        self.overflow.release(self.overflow.target(directory / "payload"))
        shutil.rmtree(directory)

    def delete_object(self, key):
        with self.lock(key):
            directory = self.directory(key)
            if directory.exists():
                self.remove_directory(directory)
        return SimpleNamespace(request_id="local-cache")

    def upload_directory(self, key, upload_id):
        self.identity(key)
        if not re.fullmatch("[a-f0-9]{32}", upload_id):
            raise ValueError("invalid upload ID")
        directory = self.root / ".uploads" / upload_id
        try:
            saved = json.loads((directory / "owner.json").read_text())
        except FileNotFoundError:
            raise CacheError(404, "NoSuchUpload") from None
        if saved["key"] != key:
            raise CacheError(403, "AccessDenied")
        return directory

    def init_multipart_upload(self, key, headers=None):
        self.identity(key)
        upload = uuid.uuid4().hex
        directory = self.root / ".uploads" / upload
        directory.mkdir(parents=True)
        (directory / "owner.json").write_text(json.dumps({"key": key, "headers": headers or {}}))
        return SimpleNamespace(upload_id=upload)

    def upload_part(self, key, upload_id, part_number, body, headers=None):
        if not 1 <= int(part_number) <= 10000:
            raise ValueError("invalid part number")
        directory = self.upload_directory(key, upload_id)
        part = directory / str(int(part_number))
        stream = io.BytesIO(body) if isinstance(body, bytes) else body
        expected = (headers or {}).get("Content-Length")
        with self.lock(key), tempfile.TemporaryDirectory(dir=directory) as temp:
            path = Path(temp) / "payload"
            old_target = self.overflow.target(part)
            digest, _, size = self.overflow.write(stream, path, int(expected or 0))
            try:
                if expected is not None and size != int(expected):
                    raise ValueError("part length differs")
                path.replace(part)
            except BaseException:
                self.overflow.release(self.overflow.target(path))
                raise
            self.overflow.release(old_target)
        return SimpleNamespace(etag=digest, headers={})

    def list_parts(self, key, upload_id, **kwargs):
        directory = self.upload_directory(key, upload_id)
        parts = []
        for path in sorted(
            (p for p in directory.iterdir() if p.name.isdigit()), key=lambda p: int(p.name)
        ):
            digest = hashlib.md5()
            with path.open("rb") as stream:
                while block := stream.read(1024**2):
                    digest.update(block)
            parts.append(
                SimpleNamespace(
                    part_number=int(path.name),
                    size=path.stat().st_size,
                    etag=digest.hexdigest(),
                    headers={},
                )
            )
        return SimpleNamespace(parts=parts, is_truncated=False, next_marker="")

    def complete_multipart_upload(self, key, upload_id, parts, headers=None):
        self.sweep()
        with self.lock(key):
            directory = self.upload_directory(key, upload_id)
            found = self.list_parts(key, upload_id).parts
            if [(p.part_number, p.etag.strip('"')) for p in parts] != [
                (p.part_number, p.etag) for p in found
            ]:
                raise ValueError("multipart inventory differs")
            with PartStream(directory, found) as stream:
                result = self._put_locked(key, stream, headers)
            self._remove_upload(directory)
            return result

    def abort_multipart_upload(self, key, upload_id):
        with self.lock(key):
            try:
                directory = self.upload_directory(key, upload_id)
            except CacheError as exc:
                if exc.status == 404:
                    return SimpleNamespace(request_id="local-cache")
                raise
            self._remove_upload(directory)
        return SimpleNamespace(request_id="local-cache")

    def _remove_upload(self, directory):
        for part in directory.iterdir():
            if part.name.isdigit():
                self.overflow.release(self.overflow.target(part))
        shutil.rmtree(directory)

    def signature(self, kind, identity, expires, name=""):
        return hmac.new(
            self.signing_key,
            (f"{kind}/{identity}:{expires}" + (":" + name if name else "")).encode(),
            hashlib.sha256,
        ).hexdigest()

    def sign_url(self, method, key, expires, **kwargs):
        if method.upper() not in {"GET", "HEAD"}:
            raise ValueError("local cache upload is server-side only")
        if not 1 <= expires <= 86400:
            raise ValueError("invalid cache URL lifetime")
        self.sweep()
        with self.lock(key):
            self.metadata(key)
            os.utime(self.directory(key) / "meta.json", (self.clock(), self.clock()))
        kind, identity = self.identity(key)
        expiry = int(self.clock()) + expires
        disposition = (kwargs.get("params") or {}).get("response-content-disposition", "")
        name = (
            unquote(disposition.split("filename*=UTF-8''", 1)[1])
            if "filename*=UTF-8''" in disposition
            else ""
        )
        if len(name) > 240 or any(char in name for char in "\r\n/\\"):
            raise ValueError("invalid download filename")
        return f"/api/v1/local-cache/{kind}/{identity}?" + urlencode(
            {
                "expires": expiry,
                "signature": self.signature(kind, identity, expiry, name),
                **({"name": name} if name else {}),
            }
        )

    def signed_file(self, kind, identity, expires, signature, name=""):
        if kind not in CACHE_KINDS or not re.fullmatch("[a-f0-9]{64}", identity):
            raise CacheError(404, "NoSuchKey")
        if (
            not re.fullmatch("[a-f0-9]{64}", signature)
            or expires < int(self.clock())
            or not hmac.compare_digest(signature, self.signature(kind, identity, expires, name))
        ):
            raise CacheError(403, "AccessDenied")
        directory = self.root / kind / identity
        try:
            meta = json.loads((directory / "meta.json").read_text())
        except FileNotFoundError:
            raise CacheError(404, "NoSuchKey") from None
        if self.identity(meta["key"]) != (kind, identity):
            raise CacheError(403, "AccessDenied")
        with self.lock(meta["key"]):
            self.metadata(meta["key"])
            os.utime(directory / "meta.json", (self.clock(), self.clock()))
            return directory / "payload", meta

    def listing(self, prefix="", *, sweep=True):
        if sweep:
            self.sweep()
        items = []
        for kind in sorted(CACHE_KINDS):
            if prefix and not (
                prefix.startswith(kind + "/") or kind.startswith(prefix) or prefix == kind
            ):
                continue
            for path in (self.root / kind).glob("*/meta.json"):
                try:
                    meta = json.loads(path.read_text())
                except FileNotFoundError:
                    continue
                if meta["key"].startswith(prefix):
                    items.append(
                        SimpleNamespace(
                            key=meta["key"],
                            size=meta["size"],
                            etag=meta["etag"],
                            last_modified=meta["modified"],
                        )
                    )
        return sorted(items, key=lambda item: item.key)

    def sweep(self, *, force=False):
        if self.ttl is None:
            return 0
        now = self.clock()
        if not force and now - self._last_sweep < 3600:
            return 0
        self._last_sweep = now
        removed = 0
        for kind in PREVIEW_CACHE_KINDS:
            for path in (self.root / kind).glob("*/meta.json"):
                try:
                    if now - path.stat().st_mtime < self.ttl:
                        continue
                    meta = json.loads(path.read_text())
                    directory = self.directory(meta["key"])
                    if directory != path.parent:
                        raise ValueError("cache metadata owner mismatch")
                    with self.lock(meta["key"]):
                        if now - path.stat().st_mtime >= self.ttl:
                            self.remove_directory(directory)
                            removed += 1
                except FileNotFoundError:
                    continue
        return removed

    def sweep_orphans(self, *, grace_seconds: float = 3600.0) -> dict[str, int]:
        """Remove stale staging directories and unreferenced OSS overflow payloads."""
        now = self.clock()
        cutoff = now - grace_seconds
        stats = {
            "orphan_uploads": 0,
            "orphan_work_dirs": 0,
            "orphan_overflow_files": 0,
            "orphan_overflow_bytes": 0,
        }
        uploads_dir = self.root / ".uploads"
        if uploads_dir.is_dir():
            for entry in list(uploads_dir.iterdir()):
                if not entry.is_dir():
                    continue
                try:
                    owner = entry / "owner.json"
                    ref = owner if owner.exists() else entry
                    if ref.stat().st_mtime >= cutoff:
                        continue
                    self._remove_upload(entry)
                    stats["orphan_uploads"] += 1
                except (FileNotFoundError, OSError):
                    continue
        work_dir = self.root / ".work"
        if work_dir.is_dir():
            for entry in list(work_dir.iterdir()):
                try:
                    if entry.stat(follow_symlinks=False).st_mtime >= cutoff:
                        continue
                    if entry.is_dir() and not entry.is_symlink():
                        shutil.rmtree(entry)
                    else:
                        entry.unlink(missing_ok=True)
                    stats["orphan_work_dirs"] += 1
                except (FileNotFoundError, OSError):
                    continue
        if self.overflow.root is None or not self.overflow.root.is_dir():
            return stats
        self.overflow.check_mount()
        referenced: set[Path] = set()
        for kind in CACHE_KINDS:
            kind_dir = self.root / kind
            if not kind_dir.is_dir():
                continue
            for payload in kind_dir.glob("*/payload"):
                try:
                    target = self.overflow.target(payload)
                    if target is not None:
                        referenced.add(target)
                except (OSError, ValueError):
                    continue
        if uploads_dir.is_dir():
            for entry in uploads_dir.iterdir():
                if not entry.is_dir():
                    continue
                for part in entry.iterdir():
                    if part.name.isdigit():
                        try:
                            target = self.overflow.target(part)
                            if target is not None:
                                referenced.add(target)
                        except (OSError, ValueError):
                            continue
        for bucket_dir in self.overflow.root.iterdir():
            if not bucket_dir.is_dir() or bucket_dir.name == ".recovery-index-v1":
                continue
            if not re.fullmatch("[0-9a-f]{2}", bucket_dir.name):
                continue
            for candidate in list(bucket_dir.iterdir()):
                if not re.fullmatch("[0-9a-f]{32}", candidate.name):
                    continue
                if candidate in referenced:
                    continue
                try:
                    st = candidate.stat(follow_symlinks=False)
                    if st.st_mtime >= cutoff:
                        continue
                    size = st.st_size
                    candidate.unlink(missing_ok=True)
                    stats["orphan_overflow_files"] += 1
                    stats["orphan_overflow_bytes"] += size
                except FileNotFoundError:
                    continue
        return stats


class CacheRoutingBucket:
    def __init__(self, remote, cache, *, local_processing=False, remote_only=False):
        self.remote, self.cache = remote, cache
        self.local_processing = local_processing
        self.remote_only = remote_only
        self.bucket_name, self.key_prefix = remote.bucket_name, remote.key_prefix

    def local_key(self, key):
        if self.remote_only:
            return None
        legacy = self.legacy_cache_key(key)
        if legacy and not self.local_processing and processing_cache_key(legacy):
            return None
        return legacy

    def legacy_cache_key(self, key):
        if key.startswith("oss://"):
            from .oss_reference import reference_key

            value = reference_key(key, self.bucket_name, self.key_prefix)[len(self.key_prefix) :]
            if self.remote.key_layout is not None:
                value = self.remote.key_layout.logical(value)
        else:
            value = key
        if processing_cache_key(value):
            return value
        return value if value.split("/", 1)[0] in PREVIEW_CACHE_KINDS else None

    def __getattr__(self, name):
        from .oss_prefix import PrefixedOssBucket

        if name not in PrefixedOssBucket._OBJECT_METHODS:
            return getattr(self.remote, name)

        def invoke(key, *args, **kwargs):
            if self.remote_only:
                if name in {"get_object", "get_object_meta", "head_object"}:
                    try:
                        return getattr(self.remote, name)(key, *args, **kwargs)
                    except Exception as exc:
                        from hc_data_platform.object_storage.providers import _not_found

                        legacy = self.legacy_cache_key(key)
                        if (not legacy or not _not_found(exc) or getattr(exc, "code", None) == "NoSuchBucket"
                                or not (self.cache.directory(legacy) / "meta.json").is_file()):
                            raise
                        return getattr(self.cache, name)(legacy, *args, **kwargs)
                if name in {"upload_part", "list_parts", "complete_multipart_upload", "abort_multipart_upload"}:
                    upload = args[0] if args else kwargs.get("upload_id")
                    if isinstance(upload, str) and re.fullmatch("[a-f0-9]{32}", upload):
                        owner = self.cache.root / ".uploads" / upload / "owner.json"
                        legacy = self.legacy_cache_key(key)
                        if legacy and owner.is_file():
                            result = getattr(self.cache, name)(legacy, *args, **kwargs)
                            if name == "complete_multipart_upload":
                                self._publish_legacy(legacy, key)
                            return result
                if name == "delete_object":
                    result = self.remote.delete_object(key, *args, **kwargs)
                    legacy = self.legacy_cache_key(key)
                    if legacy and (self.cache.directory(legacy) / "meta.json").is_file():
                        self.cache.delete_object(legacy)
                    return result
                return getattr(self.remote, name)(key, *args, **kwargs)
            local = self.local_key(key)
            return (
                getattr(self.cache, name)(local, *args, **kwargs)
                if local
                else getattr(self.remote, name)(key, *args, **kwargs)
            )

        return invoke

    def _publish_legacy(self, source, target):
        from contextlib import closing

        from hc_data_platform.object_storage.immutable import MultipartImmutableWriter
        from hc_data_platform.object_storage.providers import OssObjectStorage

        meta = self.cache.head_object(source)
        with closing(self.cache.get_object(source)) as body:
            MultipartImmutableWriter(OssObjectStorage(self.remote)).write_immutable(
                target, body, size=meta.content_length, sha256=meta.headers["x-oss-meta-sha256"]
            )
        return self.remote.head_object(target)

    def legacy_metadata_if_remote_missing(self, key):
        from hc_data_platform.object_storage.providers import _not_found

        legacy = self.legacy_cache_key(key)
        if not legacy or not (self.cache.directory(legacy) / "meta.json").is_file():
            return None
        try:
            self.remote.get_object_meta(key)
        except Exception as exc:
            if not _not_found(exc) or getattr(exc, "code", None) == "NoSuchBucket":
                raise
            return legacy, self.cache.head_object(legacy)
        return None

    def sign_url(self, method, key, *args, **kwargs):
        if self.remote_only and method.upper() in {"GET", "HEAD"}:
            legacy = self.legacy_metadata_if_remote_missing(key)
            local = legacy[0] if legacy else None
        else:
            local = self.local_key(key)
        return (
            self.cache.sign_url(method, local, *args, **kwargs)
            if local
            else self.remote.sign_url(method, key, *args, **kwargs)
        )

    def copy_object(self, bucket, source, target, **kwargs):
        if self.remote_only and bucket == self.bucket_name and (legacy := self.legacy_metadata_if_remote_missing(source)):
            return self._publish_legacy(legacy[0], target)
        source_local, target_local = self.local_key(source), self.local_key(target)
        if not source_local and not target_local:
            return self.remote.copy_object(bucket, source, target, **kwargs)
        if bucket != self.bucket_name or not (source_local and target_local):
            raise ValueError("cache copies must remain within local cache storage")
        source_body = self.cache.get_object(source_local)
        try:
            return self.cache.put_object(
                target_local, source_body, headers={"x-oss-forbid-overwrite": "true"}
            )
        finally:
            source_body.close()

    def list_objects_v2(self, prefix="", **kwargs):
        if not self.remote_only:
            self.cache.sweep()
        cursor = kwargs.get("continuation_token") or ""
        if (not self.remote_only and prefix.split("/", 1)[0] in PREVIEW_CACHE_KINDS) or cursor.startswith("hc-local:"):
            items = self.cache.listing(prefix, sweep=not self.remote_only)
            token = cursor.removeprefix("hc-local:") or "0"
            if not re.fullmatch("[0-9]+", token):
                raise ValueError("invalid local cache cursor")
            offset = int(token)
            limit = max(1, min(int(kwargs.get("max_keys", 1000)), 1000))
            page = items[offset : offset + limit]
            if self.remote_only:
                page = [item for item in page if self.legacy_metadata_if_remote_missing(item.key)]
            more = offset + limit < len(items)
            return SimpleNamespace(
                object_list=page,
                prefix_list=[],
                is_truncated=more,
                next_continuation_token="hc-local:" + str(offset + limit) if more else "",
            )
        page = self.remote.list_objects_v2(prefix=prefix, **kwargs)
        page.object_list = [item for item in page.object_list if not self.local_key(item.key)]
        if not page.is_truncated and self.cache.listing(prefix, sweep=not self.remote_only):
            page.is_truncated = True
            page.next_continuation_token = "hc-local:0"
        return page


def unwrap_storage_target(obj):
    """Unwrap ScopedBotoClient or ScopedObjectStore to the active tenant's concrete target."""
    current = obj
    seen = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        cls_unwrap = getattr(type(current), "unwrap_client", None)
        if callable(cls_unwrap):
            nxt = cls_unwrap(current)
        else:
            inst_dict = getattr(current, "__dict__", None)
            if not isinstance(inst_dict, dict):
                break
            inst_unwrap = inst_dict.get("unwrap_client")
            if callable(inst_unwrap):
                nxt = inst_unwrap()
            else:
                directory = inst_dict.get("directory")
                kind = inst_dict.get("kind")
                if (
                    directory is not None
                    and kind is not None
                    and hasattr(directory, "resolve")
                ):
                    nxt = directory.resolve(kind)[0]
                else:
                    break
        if nxt is current:
            break
        current = nxt
    return current


def local_payload_cache_for(storage):
    """Only a routing bucket serves local payloads and signs their playback URLs."""
    target = unwrap_storage_target(storage)
    bucket = getattr(target, "_bucket", None)
    return (
        bucket.cache
        if isinstance(bucket, CacheRoutingBucket) and not bucket.remote_only
        else None
    )


def local_cache_for(storage):
    target = unwrap_storage_target(storage)
    client = unwrap_storage_target(getattr(target, "_client", None))
    return local_payload_cache_for(target) or getattr(client, "lifecycle_cache", None)


def cleanup_cache_for(storage):
    """Return backing LocalCacheBucket for lifecycle cleanup even when remote_only=True."""
    target = unwrap_storage_target(storage)
    bucket = getattr(target, "_bucket", None)
    if isinstance(bucket, CacheRoutingBucket):
        return bucket.cache
    return local_cache_for(target)


def remote_inventory_client(client):
    target = unwrap_storage_target(client)
    bucket = getattr(target, "_bucket", None)
    if not isinstance(bucket, CacheRoutingBucket):
        return target
    from .oss_client import OssBotoCompatClient

    return OssBotoCompatClient(bucket.remote)
