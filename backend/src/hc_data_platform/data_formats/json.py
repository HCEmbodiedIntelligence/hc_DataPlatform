"""Publication JSON v1: UTF-8 (unescaped Unicode), sorted keys, no NaN.

Episode manifests use a distinct ASCII-escaped hc-json/v1 representation.
Do not substitute this serializer for that contract.
"""

from __future__ import annotations

import base64
from enum import Enum
import json
import math
from typing import Any


def normalize_for_json(value: Any) -> Any:
    if isinstance(value, bytes):
        return {"$bytes_base64": base64.b64encode(value).decode("ascii")}
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("non-finite values cannot be encoded deterministically")
    if isinstance(value, dict):
        if any(not isinstance(key, str) for key in value):
            raise TypeError("aligned object keys must be strings")
        return {str(key): normalize_for_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [normalize_for_json(item) for item in value]
    if isinstance(value, Enum):
        return normalize_for_json(value.value)
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    raise TypeError(f"unsupported aligned value type: {type(value).__name__}")


def canonical_json_bytes(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
