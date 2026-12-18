"""Unit tests locking the single explicit data baseline contract table."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from hc_data_platform.data_formats import baselines


def test_baseline_constants_match_platform_contract() -> None:
    assert baselines.NANOSECONDS_PER_SECOND == 1_000_000_000
    assert baselines.NANOSECONDS_PER_MILLISECOND == 1_000_000
    assert baselines.DEFAULT_CAPTURE_FPS == 30
    assert baselines.JOINT_MATCH_MS == 25
    assert baselines.JOINT_MATCH_NS == 25_000_000
    assert baselines.LEGACY_JOINT_MATCH_MS == 20
    assert baselines.LEGACY_JOINT_MATCH_NS == 20_000_000
    assert baselines.JOINT_MAX_AGE_NS == 200_000_000
    assert baselines.CAMERA_MAX_AGE_NS == 50_000_000
    assert baselines.CAMERA_CACHE_LIMIT_NS == 500_000_000
    assert baselines.CLOCK_DOMAIN_MAX_SKEW_NS == 2_000_000_000
    assert baselines.DEFAULT_BINARY_GRIP_THRESHOLD == 0.5
    assert baselines.DEFAULT_ANCHOR_CAMERA == "head"
    assert (
        baselines.OPENARM_PROVISIONAL_ALIGNMENT_STATUS
        == "provisional_engineering_targets_pending_device_validation"
    )
    assert dict(baselines.OPENARM_PROVISIONAL_ALIGNMENT_DEFAULTS) == {
        "clock_jump_tolerance_ms": 5,
        "delay_ms": 80,
        "camera_max_error_ms": 1,
        "rgbd_max_midpoint_skew_ms": 1,
        "camera_pair_max_skew_ms": 1,
        "joint_max_bracket_gap_ms": 30,
        "retention_ms": 250,
        "exposure_max_actual_us": 5000,
        "status": "provisional_engineering_targets_pending_device_validation",
    }
    with pytest.raises(TypeError):
        baselines.OPENARM_PROVISIONAL_ALIGNMENT_DEFAULTS["delay_ms"] = 10  # type: ignore[index]


def test_baselines_module_imports_only_stdlib() -> None:
    script = """
import importlib, importlib.abc, sys
blocked = (
    'numpy', 'pyarrow', 'psycopg', 'sqlalchemy', 'boto3', 'oss2', 'lance',
    'fastapi', 'temporalio', 'pydantic', 'hc_data_platform.runtime',
)
class NoHeavyDeps(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if any(fullname == p or fullname.startswith(p + '.') for p in blocked):
            raise AssertionError('baselines imported forbidden module: ' + fullname)
sys.meta_path.insert(0, NoHeavyDeps())
mod = importlib.import_module('hc_data_platform.data_formats.baselines')
assert mod.DEFAULT_CAPTURE_FPS == 30
"""
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_baseline_consumers_reexport_and_stay_consistent() -> None:
    from hc_data_platform.alignment import timing
    from hc_data_platform.continuous_recordings import openarm_grid
    from hc_data_platform.continuous_recordings.openarm_raw import config as openarm_config
    from hc_data_platform.hc_lerobot import binary_grip, recording_time

    assert timing.JOINT_MATCH_MS == baselines.JOINT_MATCH_MS
    assert timing.JOINT_MATCH_NS == baselines.JOINT_MATCH_NS
    assert timing.LEGACY_JOINT_MATCH_MS == baselines.LEGACY_JOINT_MATCH_MS
    assert timing.LEGACY_JOINT_MATCH_NS == baselines.LEGACY_JOINT_MATCH_NS

    assert recording_time.NSEC == baselines.NANOSECONDS_PER_SECOND
    assert recording_time.JOINT_MAX_AGE_NS == baselines.JOINT_MAX_AGE_NS
    assert recording_time.CAMERA_MAX_AGE_NS == baselines.CAMERA_MAX_AGE_NS
    assert recording_time.CAMERA_CACHE_LIMIT_NS == baselines.CAMERA_CACHE_LIMIT_NS

    assert openarm_grid.FREQUENCY == baselines.DEFAULT_CAPTURE_FPS
    assert openarm_grid.SECOND == baselines.NANOSECONDS_PER_SECOND

    grip = binary_grip.BinaryGrip("r_grip", ["j"], [0.0], [1.0], native_unit="rad")
    assert grip.threshold == baselines.DEFAULT_BINARY_GRIP_THRESHOLD
    from_prof = binary_grip.BinaryGrip.from_profile(
        "right",
        {"right": {"finger_joint_names": ["j"], "finger_open": [0.0], "finger_closed": [1.0]}},
        ["j"],
        "rad",
    )
    assert from_prof.threshold == baselines.DEFAULT_BINARY_GRIP_THRESHOLD

    assert openarm_config.DEFAULT["dataset"]["fps"] == baselines.DEFAULT_CAPTURE_FPS
    assert openarm_config.DEFAULT["alignment"]["delay_ms"] == 80
    assert openarm_config.DEFAULT["requirement_status"]["synchronization_and_grid_limits"] == (
        baselines.OPENARM_PROVISIONAL_ALIGNMENT_STATUS
    )
    json.dumps(openarm_config.DEFAULT, allow_nan=False)
    validated = openarm_config.validate({})
    assert validated["dataset"]["fps"] == baselines.DEFAULT_CAPTURE_FPS
