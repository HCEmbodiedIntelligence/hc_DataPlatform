from __future__ import annotations

import math

import pytest

from hc_data_platform.ingest.upload_http import (
    DEFAULT_PART_SIZE,
    MAX_MULTIPART_PARTS,
    MIN_MULTIPART_PART_SIZE,
    HttpResponse,
    UploadTransportError,
    _request_with_retry,
    effective_part_size,
)


def test_effective_part_size_bounds_large_objects_to_10000_parts() -> None:
    assert effective_part_size(file_size=1024, requested_part_size=DEFAULT_PART_SIZE) == DEFAULT_PART_SIZE
    huge = 2 * 1024**4  # 2 TiB
    chosen = effective_part_size(file_size=huge, requested_part_size=DEFAULT_PART_SIZE)
    assert math.ceil(huge / chosen) <= MAX_MULTIPART_PARTS

    with pytest.raises(ValueError, match="positive"):
        effective_part_size(file_size=0, requested_part_size=DEFAULT_PART_SIZE)
    with pytest.raises(ValueError, match="5 MiB"):
        effective_part_size(file_size=1024, requested_part_size=MIN_MULTIPART_PART_SIZE - 1)


def test_request_with_retry_recovers_from_transient_transport_and_503() -> None:
    class _FlakyHttp:
        def __init__(self) -> None:
            self.calls = 0

        def request(self, method: str, url: str, *, headers=None, body=None) -> HttpResponse:
            del method, url, headers, body
            self.calls += 1
            if self.calls == 1:
                raise UploadTransportError("timeout")
            if self.calls == 2:
                return HttpResponse(status=503, headers={}, body=b"retry")
            return HttpResponse(status=200, headers={}, body=b'{"ok":true}')

    sleeps: list[float] = []
    client = _FlakyHttp()
    response = _request_with_retry(
        client,
        "GET",
        "https://example.test/status",
        headers={},
        body=None,
        max_retries=3,
        retry_base_seconds=0.5,
        sleep=sleeps.append,
    )
    assert response.status == 200
    assert response.json() == {"ok": True}
    assert sleeps == [0.5, 1.0]
