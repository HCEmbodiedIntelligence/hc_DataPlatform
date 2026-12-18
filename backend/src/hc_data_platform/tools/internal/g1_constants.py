"""Shared schema, repository, and request definitions for Unitree G1 conversion."""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO

from hc_data_platform.data_formats.lerobot_g1 import (
    ACTION_TOPIC as ACTION_TOPIC,
)
from hc_data_platform.data_formats.lerobot_g1 import (
    ACTUAL_TOPICS as ACTUAL_TOPICS,
)
from hc_data_platform.data_formats.lerobot_g1 import (
    BASE_POSE_TOPIC as BASE_POSE_TOPIC,
)
from hc_data_platform.data_formats.lerobot_g1 import (
    BASE_TARGET_TOPIC as BASE_TARGET_TOPIC,
)
from hc_data_platform.data_formats.lerobot_g1 import (
    CAMERAS as CAMERAS,
)
from hc_data_platform.data_formats.lerobot_g1 import (
    DEX1_RAW_NAMES as DEX1_RAW_NAMES,
)
from hc_data_platform.data_formats.lerobot_g1 import (
    DEX1_URDF_JOINTS as DEX1_URDF_JOINTS,
)
from hc_data_platform.data_formats.lerobot_g1 import (
    END_EFFECTOR_ACTION_TOPIC as END_EFFECTOR_ACTION_TOPIC,
)
from hc_data_platform.data_formats.lerobot_g1 import (
    END_EFFECTOR_NAMES as END_EFFECTOR_NAMES,
)
from hc_data_platform.data_formats.lerobot_g1 import (
    END_EFFECTOR_STATE_TOPIC as END_EFFECTOR_STATE_TOPIC,
)
from hc_data_platform.data_formats.lerobot_g1 import (
    G1_JOINT_NAMES as G1_JOINT_NAMES,
)
from hc_data_platform.data_formats.lerobot_g1 import (
    GRIPPER_COMMAND_TOPIC as GRIPPER_COMMAND_TOPIC,
)
from hc_data_platform.data_formats.lerobot_g1 import (
    GRIPPER_STATE_TOPIC as GRIPPER_STATE_TOPIC,
)
from hc_data_platform.data_formats.lerobot_g1 import (
    JOINT_TOPIC as JOINT_TOPIC,
)
from hc_data_platform.data_formats.lerobot_g1 import (
    REQUIRED_TOPICS as REQUIRED_TOPICS,
)
from hc_data_platform.data_formats.lerobot_g1 import (
    SOURCE_TOPIC as SOURCE_TOPIC,
)
from hc_data_platform.data_formats.lerobot_g1 import (
    STATE_TOPIC as STATE_TOPIC,
)
from hc_data_platform.data_formats.lerobot_g1 import (
    CameraSpec as CameraSpec,
)
from hc_data_platform.data_formats.lerobot_g1 import (
    EpisodeData as EpisodeData,
)
from hc_data_platform.data_formats.lerobot_g1 import (
    SourceLayout as SourceLayout,
)
from hc_data_platform.data_formats.lerobot_g1 import (
    VideoSlice as VideoSlice,
)
from hc_data_platform.data_formats.lerobot_g1 import (
    _essential_episode_metadata as _essential_episode_metadata,
)
from hc_data_platform.data_formats.lerobot_g1 import (
    _finite_vector as _finite_vector,
)
from hc_data_platform.data_formats.lerobot_g1 import (
    _format_path as _format_path,
)
from hc_data_platform.data_formats.lerobot_g1 import (
    _parquet_rows as _parquet_rows,
)
from hc_data_platform.data_formats.lerobot_g1 import (
    load_episode_data as load_episode_data,
)

DEFAULT_REPOSITORY = "unitreerobotics/G1_WBT_Dex1_Put_Clothes_into_Washing_Machine"
DEFAULT_REVISION = "6d698e2641cc4bb765cd738835fe3a4ecc0fe2c7"
DEFAULT_SOURCE_LICENSE = "Apache-2.0"
DEFAULT_CAPTURE_START = datetime(2026, 4, 16, tzinfo=timezone.utc)

ROBOT_REPOSITORY = "unitreerobotics/unitree_ros"
ROBOT_REVISION = "4ddbf6df0aa5bf8c8789d3edfa83e5e3ca45fe48"
ROBOT_SOURCE_ROOT = "robots/g1_description"
ROBOT_URDF_NAME = "g1_29dof_mode_15_with_dex1_1.urdf"
ROBOT_CONFIG_NAME = "robot.config.json"
ROBOT_OUTPUT_DIRECTORY = "unitree_g1_mode15_dex1"

RAW_FILE_NAME = "recording.mcap"
RECORDING_CONFIG_FILE_NAME = "recording-config.json"
MANIFEST_FILE_NAME = "rollout_manifest.json"
RECORDER_VERSION = "hf-unitree-g1-mcap/1.0.0"



@dataclass(frozen=True)
class ConversionRequest:
    project_id: str
    collection_task_id: str
    episode_index: int
    repository: str
    requested_revision: str
    resolved_revision: str
    robot_id: str
    output_root: Path
    capture_start: datetime



class _LocalFileStorage:
    def open_reader(self, object_key: str) -> BinaryIO:
        return Path(object_key).open("rb")



def _json_bytes(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")



def _parse_datetime(value: str) -> datetime:
    normalized = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("capture start must be ISO-8601") from exc
    if parsed.tzinfo is None:
        raise argparse.ArgumentTypeError("capture start must include a timezone")
    return parsed.astimezone(timezone.utc)


CAMERA_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "additionalProperties": False,
    "required": ["data_base64", "encoding", "height", "jpeg_sha256", "width"],
    "properties": {
        "data_base64": {"type": "string", "contentEncoding": "base64"},
        "encoding": {"const": "jpeg"},
        "height": {"type": "integer", "minimum": 1},
        "jpeg_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
        "width": {"type": "integer", "minimum": 1},
    },
}
JOINT_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "additionalProperties": False,
    "required": ["names", "positions"],
    "properties": {
        "names": {"type": "array", "items": {"type": "string"}},
        "positions": {"type": "array", "items": {"type": "number"}},
    },
}
ACTION_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "additionalProperties": False,
    "required": ["names", "values"],
    "properties": {
        "names": {"type": "array", "items": {"type": "string"}},
        "values": {"type": "array", "items": {"type": "number"}},
    },
}
POSE_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "additionalProperties": False,
    "required": ["orientation_wxyz", "position_xyz"],
    "properties": {
        "position_xyz": {
            "type": "array",
            "minItems": 3,
            "maxItems": 3,
            "items": {"type": "number"},
        },
        "orientation_wxyz": {
            "type": "array",
            "minItems": 4,
            "maxItems": 4,
            "items": {"type": "number"},
        },
    },
}
SOURCE_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "additionalProperties": False,
    "required": [
        "episode_index",
        "license",
        "nominal_frequency_hz",
        "repository",
        "resolved_revision",
        "source_format",
        "task_index",
    ],
    "properties": {
        "episode_index": {"type": "integer", "minimum": 0},
        "license": {"type": "string"},
        "nominal_frequency_hz": {"type": "number", "exclusiveMinimum": 0},
        "repository": {"type": "string"},
        "resolved_revision": {"type": "string"},
        "source_format": {"type": "string"},
        "task_index": {"type": "integer", "minimum": 0},
    },
}


