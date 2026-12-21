"""Shared HTTP client, retry backoff, and multipart size calculation for upload tools."""

from __future__ import annotations

import json
import math
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

DEFAULT_PART_SIZE = 64 * 1024 * 1024
MIN_MULTIPART_PART_SIZE = 5 * 1024 * 1024
MAX_MULTIPART_PARTS = 10_000
DEFAULT_MAX_PART_RETRIES = 5
DEFAULT_RETRY_BASE_SECONDS = 1.0
_RETRYABLE_HTTP_STATUSES = frozenset({408, 429, 500, 502, 503, 504})


class UploadTransportError(RuntimeError):
    """A direct API or object-storage request has no reliable HTTP result."""


@dataclass(frozen=True, slots=True)
class HttpResponse:
    status: int
    headers: Mapping[str, str]
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body)


class UploadHttpPort(Protocol):
    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        body: bytes | None = None,
    ) -> HttpResponse: ...


class UrllibUploadHttpClient:
    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        body: bytes | None = None,
    ) -> HttpResponse:
        request = Request(url, data=body, headers=dict(headers or {}), method=method)
        try:
            with urlopen(request) as response:  # noqa: S310 - caller supplies the API/storage URLs
                return HttpResponse(
                    status=response.status,
                    headers=dict(response.headers.items()),
                    body=response.read(),
                )
        except HTTPError as exc:
            return HttpResponse(
                status=exc.code,
                headers=dict(exc.headers.items()),
                body=exc.read(),
            )
        except (OSError, TimeoutError, URLError) as exc:
            raise UploadTransportError("upload transport did not return a response") from exc


def effective_part_size(*, file_size: int, requested_part_size: int) -> int:
    """Choose a legal multipart size without ever exceeding 10,000 parts.

    The old fixed 64 MiB default is valid for routine bundles but produces more
    than 10,000 parts for a multi-TiB MCAP.  This calculation is local and
    deterministic, so a restarted importer selects exactly the same boundaries.
    """

    if file_size < 1:
        raise ValueError("file_size must be positive")
    if requested_part_size < MIN_MULTIPART_PART_SIZE:
        raise ValueError("part_size must be at least 5 MiB for OSS/S3 multipart uploads")
    return max(
        requested_part_size,
        MIN_MULTIPART_PART_SIZE,
        math.ceil(file_size / MAX_MULTIPART_PARTS),
    )


def _json_request(
    client: UploadHttpPort,
    method: str,
    url: str,
    *,
    headers: Mapping[str, str],
    payload: Any,
    expected: set[int],
    max_retries: int = DEFAULT_MAX_PART_RETRIES,
    retry_base_seconds: float = DEFAULT_RETRY_BASE_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
) -> Any:
    body = None if payload is None else json.dumps(payload, separators=(",", ":")).encode()
    response = _request_with_retry(
        client,
        method,
        url,
        headers=headers,
        body=body,
        max_retries=max_retries,
        retry_base_seconds=retry_base_seconds,
        sleep=sleep,
    )
    _raise_for_status(response, expected)
    return response.json()


def _request_with_retry(
    client: UploadHttpPort,
    method: str,
    url: str,
    *,
    headers: Mapping[str, str],
    body: bytes | None,
    max_retries: int,
    retry_base_seconds: float,
    sleep: Callable[[float], None],
) -> HttpResponse:
    for attempt in range(max_retries + 1):
        try:
            response = client.request(method, url, headers=headers, body=body)
        except UploadTransportError:
            if attempt == max_retries:
                raise
        else:
            if response.status not in _RETRYABLE_HTTP_STATUSES or attempt == max_retries:
                return response
        sleep(_retry_delay_seconds(attempt, retry_base_seconds))
    raise AssertionError("bounded request retry unexpectedly exhausted without a result")


def _validate_retry_policy(max_part_retries: int, retry_base_seconds: float) -> None:
    if not 0 <= max_part_retries <= 10:
        raise ValueError("max_part_retries must be between 0 and 10")
    if not 0 < retry_base_seconds <= 60:
        raise ValueError("retry_base_seconds must be greater than 0 and at most 60")


def _retry_delay_seconds(attempt: int, retry_base_seconds: float) -> float:
    delay = retry_base_seconds * float(2**attempt)
    return 60.0 if delay > 60.0 else delay


def _failure_code(response: HttpResponse | None) -> str:
    if response is None:
        return "NETWORK_INTERRUPTED"
    return f"HTTP_{response.status}"


def _raise_for_status(response: HttpResponse, expected: set[int]) -> None:
    if response.status in expected:
        return
    detail = response.body.decode(errors="replace")[:1000]
    raise RuntimeError(f"upload protocol returned HTTP {response.status}: {detail}")
