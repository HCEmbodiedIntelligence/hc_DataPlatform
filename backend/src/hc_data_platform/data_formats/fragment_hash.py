"""Deterministic SHA-256 hashing over logical StepRecord sequences."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence

from hc_data_platform.data_formats.json import normalize_for_json

from .catalog_models import StepRecord


def _dump_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def compute_fragment_hash(steps: Sequence[StepRecord]) -> str:
    """Return a deterministic logical hash independent of Python object identity."""

    digest = hashlib.sha256()
    digest.update(b"[")
    for index, step in enumerate(steps):
        if index:
            digest.update(b",")
        digest.update(_dump_json(normalize_for_json(step.model_dump(mode="python"))).encode())
    digest.update(b"]")
    return digest.hexdigest()
