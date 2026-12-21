from __future__ import annotations

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path

from hc_data_platform.core.capacity_evidence import (
    REQUIRED_BYTES_PER_SECOND as EVIDENCE_REQUIRED_BYTES_PER_SECOND,
)
from hc_data_platform.core.capacity_evidence import validate_capacity_evidence

TARGET_BYTES_PER_DAY = 5_000_000_000_000
HEADROOM = 1.30
REQUIRED_BYTES_PER_SECOND = TARGET_BYTES_PER_DAY * HEADROOM / 86_400


def _passing_capacity_evidence() -> dict[str, object]:
    latency = {"p50": 0.1, "p95": 0.2, "p99": 0.3}
    throughput = {
        "minimum": EVIDENCE_REQUIRED_BYTES_PER_SECOND + 1,
        "p50": EVIDENCE_REQUIRED_BYTES_PER_SECOND + 2,
        "p95": EVIDENCE_REQUIRED_BYTES_PER_SECOND + 3,
        "p99": EVIDENCE_REQUIRED_BYTES_PER_SECOND + 4,
    }
    rates = {
        "operations_total": 100,
        "errors_total": 0,
        "retries_total": 1,
        "error_rate": 0.0,
        "retry_rate": 0.01,
    }
    byte_stages = {"object_storage", "lance", "aligned_media", "export"}
    stages = {
        name: {
            "status": "PASS",
            "latency_seconds": dict(latency),
            "throughput_bytes_per_second": dict(throughput) if name in byte_stages else None,
            **rates,
        }
        for name in (
            "api",
            "postgresql",
            "object_storage",
            "temporal",
            "quality_control",
            "lance",
            "aligned_media",
            "export",
        )
    }
    resources = {
        name: {
            "cpu_percent_p95": 70.0,
            "memory_percent_p95": 75.0,
            "disk_percent_p95": 60.0,
            "network_percent_p95": 50.0,
            "saturated": False,
        }
        for name in (
            "api",
            "postgresql",
            "object_storage",
            "temporal_worker",
            "lance",
            "aligned_media",
            "export",
        )
    }
    return {
        "schema_version": "hc-capacity-evidence/v1",
        "run": {
            "run_id": "production-like-capacity-001",
            "deployment_id": "pilot-cluster-immutable-revision",
            "environment_kind": "PRODUCTION_LIKE",
            "mock_mode": "off",
            "started_at": "2026-08-24T00:00:00Z",
            "finished_at": "2026-08-24T00:30:00Z",
            "duration_seconds": 1800,
        },
        "target": {
            "bytes_per_day": TARGET_BYTES_PER_DAY,
            "headroom_ratio": HEADROOM,
            "required_bytes_per_second": EVIDENCE_REQUIRED_BYTES_PER_SECOND,
        },
        "workload": {
            "object_sizes_bytes": [256 * 1024**2, 20 * 1024**3],
            "concurrency": 50,
            "completed_rollouts": 100,
            "completed_bytes": int(EVIDENCE_REQUIRED_BYTES_PER_SECOND * 1800) + 1,
        },
        "end_to_end": {
            "throughput_bytes_per_second": throughput,
            "latency_seconds": latency,
            **rates,
        },
        "stages": stages,
        "saturation": resources,
        "recovery": {
            "faults_injected": ["object_storage_interruption", "worker_restart"],
            "all_recovered": True,
            "duplicate_side_effects": 0,
        },
        "cleanup": {
            "verified": True,
            "residual_database_rows": 0,
            "residual_objects": 0,
        },
        "verdict": {"end_to_end_5tb_per_day": "PASS"},
    }


def test_20gb_rollout_control_plane_fixture_is_sparse(tmp_path: Path) -> None:
    path = tmp_path / "rollout-20gib.mcap"
    logical_size = 20 * 1024**3
    with path.open("wb") as stream:
        stream.truncate(logical_size)
    stat = path.stat()
    assert stat.st_size == logical_size
    assert stat.st_blocks * 512 < 1024 * 1024


def test_5tb_daily_target_includes_30_percent_headroom() -> None:
    assert TARGET_BYTES_PER_DAY == 5_000_000_000_000
    assert HEADROOM == 1.30
    assert REQUIRED_BYTES_PER_SECOND == TARGET_BYTES_PER_DAY * HEADROOM / 86_400
    assert REQUIRED_BYTES_PER_SECOND > 75_000_000
    assert os.path.exists("/proc/cpuinfo")


