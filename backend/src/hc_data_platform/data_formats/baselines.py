"""Single explicit contract table for platform timing, FPS, gripper, and alignment baselines.

Pure standard library module: must remain importable without numpy, pyarrow,
pydantic, database, HTTP, or workflow SDKs.
"""

from __future__ import annotations

from types import MappingProxyType

# Time unit conversions
NANOSECONDS_PER_SECOND: int = 1_000_000_000
NANOSECONDS_PER_MILLISECOND: int = 1_000_000

# Default capture / dataset frame rate (Hz)
DEFAULT_CAPTURE_FPS: int = 30

# Joint-to-frame / state-to-action matching windows
JOINT_MATCH_MS: int = 25
JOINT_MATCH_NS: int = JOINT_MATCH_MS * NANOSECONDS_PER_MILLISECOND
LEGACY_JOINT_MATCH_MS: int = 20
LEGACY_JOINT_MATCH_NS: int = LEGACY_JOINT_MATCH_MS * NANOSECONDS_PER_MILLISECOND

# Signal staleness & cache bounds (nanoseconds)
JOINT_MAX_AGE_NS: int = 200_000_000
CAMERA_MAX_AGE_NS: int = 50_000_000
CAMERA_CACHE_LIMIT_NS: int = 500_000_000
CLOCK_DOMAIN_MAX_SKEW_NS: int = 2 * NANOSECONDS_PER_SECOND

# Gripper binarization default trigger threshold (normalized [0, 1] stroke)
DEFAULT_BINARY_GRIP_THRESHOLD: float = 0.5

# Default anchor camera identifier when primary_camera is not explicitly resolved
DEFAULT_ANCHOR_CAMERA: str = "head"

# OpenArm raw capture engineering defaults (explicitly marked provisional until hardware validation)
OPENARM_PROVISIONAL_ALIGNMENT_STATUS: str = (
    "provisional_engineering_targets_pending_device_validation"
)
OPENARM_PROVISIONAL_ALIGNMENT_DEFAULTS = MappingProxyType(
    {
        "clock_jump_tolerance_ms": 5,
        "delay_ms": 80,
        "camera_max_error_ms": 1,
        "rgbd_max_midpoint_skew_ms": 1,
        "camera_pair_max_skew_ms": 1,
        "joint_max_bracket_gap_ms": 30,
        "retention_ms": 250,
        "exposure_max_actual_us": 5000,
        "status": OPENARM_PROVISIONAL_ALIGNMENT_STATUS,
    }
)
