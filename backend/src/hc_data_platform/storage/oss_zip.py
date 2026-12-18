"""Read source ZIPs with the current project's OSS import policy."""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import re
import stat
import time
import zipfile
from base64 import urlsafe_b64decode, urlsafe_b64encode
from contextlib import contextmanager
from pathlib import PurePosixPath
from urllib.parse import quote, unquote, urlsplit

from fastapi import HTTPException, Request
from starlette.responses import StreamingResponse

from hc_data_platform.core.config import get_settings
from hc_data_platform.core.context import (
    RequestContext,
    bind_request_context,
    current_request_context,
    reset_request_context,
)
from hc_data_platform.object_storage.models import ObjectMetadata
from hc_data_platform.storage.oss_reference import reference_key

MAX_MEMBER = 2 * 1024**3
MAX_TOTAL = 32 * 1024**3
BLOCK = 2 * 1024**2
MEMBER_READ_AHEAD = 64 * 1024**2


class RangeFile(io.RawIOBase):
    def __init__(self, bucket, key, size, etag):
        self.bucket, self.key, self.size, self.etag = bucket, key, size, etag
        self.pos, self.start, self.block = 0, 0, b""
        self.member_end = None

    def seekable(self):
        return True

    def tell(self):
        return self.pos

    def seek(self, offset, whence=0):
        pos = (0, self.pos, self.size)[whence] + offset
        if pos < 0:
            raise OSError("negative ZIP offset")
        self.pos = pos
        return pos

    def read(self, size=-1):
        length = min(self.size - self.pos, size if size >= 0 else self.size)
        if length <= 0:
            return b""
        if length > 16 * 1024**2:
            raise ValueError("ZIP 目录或单次读取超过限制。")
        cached_end = self.start + len(self.block)
        if self.start <= self.pos < cached_end < self.pos + length:
            prefix = self.block[self.pos - self.start:]
            self.pos = cached_end
            return prefix + self.read(length - len(prefix))
        if not (self.start <= self.pos and self.pos + length <= cached_end):
            end = min(self.size, self.pos + max(length, BLOCK))
            if self.member_end is not None and self.pos < self.member_end:
                end = max(self.pos + length, min(self.member_end, self.pos + MEMBER_READ_AHEAD))
            response = self.bucket.get_object(
                self.key, byte_range=(self.pos, end - 1), headers={"If-Match": f'"{self.etag}"'}
            )
            try:
                self.block = response.read()
            finally:
                if close := getattr(response, "close", None):
                    close()
            if len(self.block) != end - self.pos:
                raise OSError("OSS byte range length mismatch")
            self.start = self.pos
        offset = self.pos - self.start
        self.pos += length
        return self.block[offset : offset + length]


def is_member(key):
    return key.startswith("oss://") and "#zip=" in key


class OssZipSources:
    def __init__(self, allowed, bucket_factory, *, relocations=None):
        self.allowed, self.bucket_factory = allowed, bucket_factory
        self.relocations = relocations or {}

    @staticmethod
    def is_member(key: str) -> bool:
        return is_member(key)

    def presign_member(
        self, locator: str, expires_seconds: int, download_name: str | None = None
    ) -> str:
        return download_url(locator, expires_seconds, download_name)

    def configured_sources(self):
        ctx = current_request_context()
        scope = f"{ctx.organization_id}/{ctx.project_id}/{ctx.region_code}"
        return self.allowed.get(scope, ())

    def allows(self, uri):
        sources = self.configured_sources()
        # A scoped "*" uses the OSS identity's read permissions for recording ZIPs.
        if "*" not in sources:
            return uri in sources
        parsed = urlsplit(uri)
        if (parsed.scheme != "oss" or not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", parsed.netloc)
                or "?" in uri or "#" in uri or any(ord(c) < 32 for c in uri)):
            return False
        return reference_key(uri, parsed.netloc).lower().endswith(".zip")

    def _source_object(self, bucket_name, key):
        bucket = self.bucket_factory(bucket_name)
        try:
            return bucket, bucket.get_object_meta(key)
        except Exception as original:
            if getattr(original, "status", None) not in {301, 403}:
                raise
            # HEAD can omit OSS's error body. The signed location request can also
            # return the regional endpoint in its error XML for an object-only grant.
            try:
                region = bucket.get_bucket_location().location
                host = region + ".aliyuncs.com"
            except Exception as location_error:
                details = getattr(location_error, "details", {}) or {}
                host = details.get("Endpoint", "")
                if not host:
                    host = details.get("HostId", "").removeprefix(bucket_name + ".")
            if not re.fullmatch(r"oss-[a-z0-9-]+\.aliyuncs\.com", host):
                raise original
            endpoint = "https://" + host
            if endpoint.rstrip("/") == getattr(bucket, "endpoint", "").rstrip("/"):
                raise original
            regional = self.bucket_factory(bucket_name, endpoint=endpoint)
            return regional, regional.get_object_meta(key)

    @contextmanager
    def opened(self, uri, expected=None):
        if not self.allows(uri):
            raise ValueError("该项目未配置此只读 OSS 压缩包。")
        ctx = current_request_context()
        scope = f"{ctx.organization_id}/{ctx.project_id}/{ctx.region_code}"
        actual = self.relocations.get(scope, {}).get(uri, uri)
        bucket_name = urlsplit(uri).netloc
        if not self.allows(actual) or urlsplit(actual).netloc != bucket_name:
            raise ValueError("源 ZIP 的新位置必须在当前项目白名单中并属于同一 Bucket。")
        key = reference_key(actual, bucket_name)
        bucket, meta = self._source_object(bucket_name, key)
        etag = str(meta.etag).strip('"')
        size = int(meta.headers["Content-Length"])
        if expected is not None and etag != expected:
            raise ValueError("源 ZIP 已变化，请重新检查。")
        if size > MAX_TOTAL:
            raise ValueError("源 ZIP 超过 32 GiB。")
        with RangeFile(bucket, key, size, etag) as reader, zipfile.ZipFile(reader) as archive:
            entries = archive.infolist()
            if len(entries) > 10000 or sum(e.file_size for e in entries) > MAX_TOTAL:
                raise ValueError("ZIP 超出条目数或解压容量限制。")
            yield archive, etag, size

    def inventory(self, uri, *, managed=False):
        from hc_data_platform.lerobot_imports.topic_video_source import OPTIONAL_FILES

        with self.opened(uri) as (archive, etag, size):
            # Dataset archives inside the managed root retain the generic import path.
            if managed and uri not in self.configured_sources():
                names = [entry.filename.lower() for entry in archive.infolist()]
                if (not any(name.endswith(".mcap") for name in names)
                        or any(name.endswith((".bag", "metadata.yaml", "meta/info.json")) for name in names)):
                    return None
            names = {entry.orig_filename for entry in archive.infolist() if not entry.is_dir()}
            bundle_roots = {
                PurePosixPath(name).parent for name in names
                if name.rsplit("/", 1)[-1] == "raw.mcap"
                and name.removesuffix("raw.mcap") + "session.json" in names and name.removesuffix("raw.mcap") + "manifest.json" in names
            }
            descriptors = {"session.json", "manifest.json", *OPTIONAL_FILES}
            files, seen = [], set()
            for entry in archive.infolist():
                path = entry.orig_filename.rstrip("/")
                if (
                    not path
                    or path in seen
                    or any(c in path for c in ("\\", ":"))
                    or any(ord(c) < 32 for c in path)
                    or any(p in {"", ".", ".."} for p in path.split("/"))
                    or stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFDIR, stat.S_IFREG)
                    or entry.flag_bits & 1
                ):
                    raise ValueError("ZIP 包含重复、不安全或加密的条目。")
                seen.add(path)
                if entry.is_dir():
                    continue
                if not path.lower().endswith((".mcap", ".takeovers.json")):
                    member = PurePosixPath(path)
                    is_descriptor = member.parent in bundle_roots and member.name in descriptors
                    is_video = any(p.name == "videos" and p.parent in bundle_roots for p in member.parents)
                    if not is_descriptor and not is_video:
                        continue
                if not 0 < entry.file_size <= MAX_MEMBER:
                    raise ValueError("单条录制或配套文件必须大于 0 且不超过 2 GiB。")
                locator = f"{uri}#zip={quote(path, safe='')}&etag={quote(etag, safe='')}"
                files.append(dict(path=path, size=entry.file_size, object_key=locator, etag=etag))
            if not any(f["path"].lower().endswith(".mcap") for f in files):
                raise ValueError("只读录制压缩包中没有 MCAP 文件。")
            return dict(
                source_uri=uri,
                source_prefix=uri,
                archive_members=True,
                archive=dict(path=uri.rsplit("/", 1)[-1], object_key=uri, size=size, etag=etag),
                files=sorted(files, key=lambda f: f["path"]),
            )

    @contextmanager
    def member(self, locator):
        uri, suffix = locator.split("#zip=", 1)
        name, etag = (unquote(p) for p in suffix.rsplit("&etag=", 1))
        with self.opened(uri, etag) as (archive, _, _):
            info = archive.getinfo(name)
            if not 0 < info.file_size <= MAX_MEMBER or info.is_dir():
                raise ValueError("无效的 ZIP 成员。")
            yield archive, info, etag

    def head(self, locator):
        with self.member(locator) as (_, info, etag):
            return ObjectMetadata(key=locator, size=info.file_size, etag=etag, crc64=None)

    def chunks(self, locator, chunk_size, start=0, end=None, *, expected_version=None):
        with self.member(locator) as (archive, info, etag), archive.open(info) as src:
            if expected_version is not None and (etag, info.file_size) != expected_version:
                raise ValueError("OSS_IMPORT_SOURCE_CHANGED: ZIP member differs from its registered version")
            if start == 0 and end is None:
                # The local header has been validated. Read ahead only within this member.
                reader = archive.fp
                reader.member_end = reader.tell() + info.compress_size
            remaining = (info.file_size if end is None else min(end, info.file_size)) - start
            if start:
                src.seek(start)
            while remaining > 0:
                chunk = src.read(min(remaining, chunk_size))
                if not chunk:
                    raise OSError("unexpected end of ZIP member")
                yield chunk
                remaining -= len(chunk)


def _signature(token):
    key = get_settings().data_source_credential_key.get_secret_value().encode()
    return hmac.new(key, b"oss-zip-download/v1:" + token.encode(), hashlib.sha256).hexdigest()


def download_url(locator, ttl, name):
    scope = current_request_context()
    payload = [
        scope.organization_id,
        scope.project_id,
        scope.region_code,
        locator,
        int(time.time()) + min(ttl, 900),
        name or "",
    ]
    token = urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode()
    return f"/api/v1/oss-archive-member/{token}?signature={_signature(token)}"


def download_member(token: str, signature: str, request: Request):
    if len(token) > 8192 or not hmac.compare_digest(signature, _signature(token)):
        raise HTTPException(403)
    org, project, region, locator, expires, name = json.loads(urlsafe_b64decode(token))
    if time.time() >= expires or not is_member(locator):
        raise HTTPException(403)
    scope = RequestContext(
        organization_id=org, project_id=project, region_code=region, service_identity=True
    )
    storage = request.app.state.lerobot_uploads.storage
    previous = bind_request_context(scope)
    try:
        metadata = storage.head(locator)
    finally:
        reset_request_context(previous)

    def content():
        # Starlette may resume successive iterations in distinct thread contexts.
        stream = iter(storage.read_chunks(locator))
        try:
            while True:
                previous = bind_request_context(scope)
                try:
                    chunk = next(stream, None)
                finally:
                    reset_request_context(previous)
                if chunk is None:
                    break
                yield chunk
        finally:
            stream.close()

    headers = {
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
        "Content-Length": str(metadata.size),
    }
    if name:
        headers["Content-Disposition"] = "attachment; filename*=UTF-8''" + quote(name, safe="")
    return StreamingResponse(content(), media_type="application/octet-stream", headers=headers)
