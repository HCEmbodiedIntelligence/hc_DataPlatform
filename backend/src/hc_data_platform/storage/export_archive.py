"""Publish a ZIP stream to the platform's persistent OSS namespace."""

import hashlib
import io
import json
import logging
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from contextvars import copy_context
from uuid import uuid4

from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask

from hc_data_platform.core.errors import problem
from hc_data_platform.object_storage.checksums import crc64_ecma
from hc_data_platform.object_storage.models import CompletedPart

logger = logging.getLogger(__name__)
PART_SIZE = 16 * 1024**2


def _prepare_export_target(storage, scope, name):
    uri_for = getattr(storage, "persistent_oss_uri", None)
    if uri_for is None:
        raise problem(
            status=503,
            code="OSS_EXPORT_UNAVAILABLE",
            title="OSS 导出不可用",
            detail="当前平台尚未配置 OSS 存储。",
        )
    if any(
        not part or part in {".", ".."} or "/" in part or "\\" in part for part in (*scope, name)
    ):
        raise ValueError("Invalid export path")
    key = "/".join(("exports", *scope, uuid4().hex, name))
    return key, uri_for(key)


def _stream_ndjson(events):
    return StreamingResponse(
        events,
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        background=BackgroundTask(events.close),
    )


def publish_archive(storage, scope, name, chunks, *, item_count=1, expected_sha256=None, on_complete=None, on_published=None):
    key, uri = _prepare_export_target(storage, scope, name)
    events = upload_events(storage, key, uri, chunks, expected_sha256, on_complete, item_count=item_count, on_published=on_published)
    return _stream_ndjson(events)


def copy_events(storage, key, uri, source_key, *, expected_size=None, on_complete=None, on_published=None):
    try:
        src_meta = storage.head(source_key)
        if src_meta is None or (expected_size is not None and src_meta.size != expected_size):
            raise ValueError("Source archive metadata mismatch")
        storage.copy_object(source_key, key)
        dst_meta = storage.head(key)
        if (
            dst_meta is None
            or dst_meta.size != src_meta.size
            or (src_meta.crc64 is not None and dst_meta.crc64 is not None and dst_meta.crc64 != src_meta.crc64)
        ):
            storage.delete_object(key)
            raise ValueError("Copied archive integrity mismatch")
        if on_complete:
            on_complete()
        if on_published:
            on_published(uri, dst_meta.size)
        yield event(uploaded_bytes=dst_meta.size, oss_uri=uri)
    except Exception:
        logger.exception("OSS archive server copy failed for %s -> %s", source_key, key)
        yield event(error="写入 OSS 未完成，请重试。")


def copy_archive(
    storage,
    scope,
    name,
    source_key,
    *,
    item_count=1,
    size=None,
    sha256=None,
    expected_sha256=None,
    on_complete=None,
    on_published=None,
):
    sha256_val = expected_sha256 if expected_sha256 is not None else sha256
    key, uri = _prepare_export_target(storage, scope, name)
    if callable(getattr(storage, "can_server_copy", None)) and storage.can_server_copy(source_key):
        events = copy_events(storage, key, uri, source_key, expected_size=size, on_complete=on_complete, on_published=on_published)
        return _stream_ndjson(events)
    return publish_archive(
        storage,
        scope,
        name,
        storage.read_chunks(source_key),
        item_count=item_count,
        expected_sha256=sha256_val,
        on_complete=on_complete,
        on_published=on_published,
    )


def event(**fields):
    return json.dumps(fields, ensure_ascii=False) + "\n"


def upload_events(storage, key, uri, chunks, expected_sha256=None, on_complete=None, *, item_count=1, on_published=None):
    upload = None
    try:
        workers = 4 if item_count > 50 else 1
        with closing(chunks), ExitStack() as stack:
            pool = stack.enter_context(ThreadPoolExecutor(max_workers=workers))
            part_buf = bytearray()
            stack.callback(lambda: part_buf.clear())
            pending = deque()
            submitted = 0
            upload = storage.create_multipart(key)
            parts = []
            total = 0
            crc = 0
            checksum = hashlib.sha256() if expected_sha256 else None

            def send(number, stream, size):
                with stream:
                    result = storage.upload_part_stream(key, upload, number, stream, size)
                    return CompletedPart(number, result.etag), size

            def submit():
                nonlocal part_buf, submitted
                size = len(part_buf)
                submitted += 1
                stream = io.BytesIO(part_buf)
                part_buf = bytearray()
                try:
                    pending.append(pool.submit(copy_context().run, send, submitted, stream, size))
                except BaseException:
                    stream.close()
                    raise

            def collect():
                nonlocal total
                receipt, size = pending.popleft().result()
                parts.append(receipt)
                total += size
                return event(uploaded_bytes=total)

            for chunk in chunks:
                crc = crc64_ecma(chunk, crc)
                if checksum is not None:
                    checksum.update(chunk)
                view = memoryview(chunk)
                while view:
                    # Increase part sizes for large archives within OSS's 10,000-part limit.
                    limit = min(PART_SIZE << (submitted // 1000), 5 * 1024**3)
                    length = min(len(view), limit - len(part_buf))
                    part_buf.extend(view[:length])
                    view = view[length:]
                    if len(part_buf) == limit:
                        submit()
                        if len(pending) >= workers:
                            yield collect()
            if checksum is not None and checksum.hexdigest() != expected_sha256:
                raise ValueError("Archive checksum mismatch")
            if part_buf:
                submit()
            while pending:
                yield collect()
            metadata = storage.complete_multipart(key, upload, parts)
            upload = None
            if metadata.size != total or (metadata.crc64 is not None and metadata.crc64 != crc):
                storage.delete_object(key)
                raise ValueError("Uploaded archive integrity mismatch")
            if on_complete:
                on_complete()
            if on_published:
                on_published(uri, total)
            yield event(uploaded_bytes=total, oss_uri=uri)
    except Exception:
        logger.exception("OSS archive export failed for %s", key)
        yield event(error="写入 OSS 未完成，请重试。")
    finally:
        if upload is not None:
            storage.abort_multipart(key, upload)
