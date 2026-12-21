"""Canonical JSON encoding used by fragment hashes and Arrow payloads."""

from __future__ import annotations

import base64
import json
from typing import Any

from hc_data_platform.data_formats.json import normalize_for_json as normalize_for_json


def canonical_json_bytes(value: Any) -> bytes:
    """Encode supported aligned values without process- or locale-dependent details."""

    return json.dumps(
        normalize_for_json(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def denormalize_from_json(value: Any) -> Any:
    """Restore canonical binary markers after an Arrow staging round trip."""

    if isinstance(value, dict):
        if set(value) == {"$bytes_base64"}:
            encoded = value["$bytes_base64"]
            if not isinstance(encoded, str):
                raise TypeError("canonical byte marker must contain a base64 string")
            return base64.b64decode(encoded, validate=True)
        return {str(key): denormalize_from_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [denormalize_from_json(item) for item in value]
    return value
