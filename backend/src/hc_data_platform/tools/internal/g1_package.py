"""Package manifest, config, checksum, and verification builders for G1 MCAPs."""

from __future__ import annotations

import hashlib
import json
from datetime import timedelta
from pathlib import Path

from mcap.reader import make_reader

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
from hc_data_platform.ingest.manifest import parse_manifest_bytes
from hc_data_platform.object_storage.checksums import crc64_ecma
from hc_data_platform.verification.engine import McapVerifier
from hc_data_platform.verification.models import VerificationStatus
from hc_data_platform.verification.ports import RegisteredDecoderProbe

from .g1_constants import (
    MANIFEST_FILE_NAME,
    RAW_FILE_NAME,
    RECORDER_VERSION,
    RECORDING_CONFIG_FILE_NAME,
    ROBOT_REPOSITORY,
    ROBOT_REVISION,
    ROBOT_URDF_NAME,
    ConversionRequest,
    _LocalFileStorage,
)


def _file_checksums(path: Path) -> tuple[int, str, int]:
    digest = hashlib.sha256()
    crc64 = 0
    size = 0
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            size += len(chunk)
            digest.update(chunk)
            crc64 = crc64_ecma(chunk, crc64)
    return size, digest.hexdigest(), crc64



def _identity(request: ConversionRequest) -> dict[str, str]:
    seed = (
        f"{request.project_id}|{request.collection_task_id}|{request.repository}|"
        f"{request.resolved_revision}|{request.episode_index}|{request.robot_id}|"
        f"{RECORDER_VERSION}"
    )
    digest = hashlib.sha256(seed.encode()).hexdigest()[:16]
    return {
        "collection_job_id": f"hf-g1-job-{digest}",
        "rollout_id": f"hf-g1-ep-{request.episode_index:06d}-{digest}",
        "collection_session_id": f"hf-g1-session-{digest}",
        "recording_request_id": f"hf-g1-request-{digest}",
        "data_package_id": f"hf-g1-package-{request.episode_index:06d}-{digest}",
    }



def build_recording_config(
    *, request: ConversionRequest, episode: EpisodeData, layout: SourceLayout
) -> dict[str, object]:
    intervals = [
        right - left
        for left, right in zip(
            episode.relative_timestamps_ns,
            episode.relative_timestamps_ns[1:],
            strict=False,
        )
    ]
    median = (
        sorted(intervals)[len(intervals) // 2] if intervals else round(1_000_000_000 / episode.fps)
    )
    features = layout.info.get("features", {})
    cameras: list[dict[str, object]] = []
    for camera in CAMERAS:
        feature = features.get(camera.feature_key, {}) if isinstance(features, dict) else {}
        source_video = feature.get("info", {}) if isinstance(feature, dict) else {}
        video = layout.videos[camera.feature_key]
        cameras.append(
            {
                "camera_id": camera.camera_id,
                "source_feature": camera.feature_key,
                "source_path": video.source_relative_path,
                "source_time_window_seconds": {
                    "from": video.from_timestamp,
                    "to": video.to_timestamp,
                },
                "source_video": source_video,
                "output_topic": camera.topic,
            }
        )
    return {
        "schema_version": "hc-recording-config/v1",
        "source": {
            "repository": request.repository,
            "requested_revision": request.requested_revision,
            "resolved_revision": request.resolved_revision,
            "episode_index": request.episode_index,
            "data_path": layout.data_relative_path,
            "episode_metadata": layout.episode_metadata,
        },
        "clock": {
            "basis": "source_episode_timestamps",
            "nominal_frequency_hz": episode.fps,
            "frame_count": episode.frame_count,
            "start_offset_ns": episode.relative_timestamps_ns[0],
            "last_sample_offset_ns": episode.relative_timestamps_ns[-1],
            "observed_interval_ns": {
                "minimum": min(intervals) if intervals else median,
                "median": median,
                "maximum": max(intervals) if intervals else median,
            },
            "absolute_time": {
                "source_status": "NOT_PRESENT_IN_DATASET",
                "platform_anchor_utc": request.capture_start.isoformat(),
                "platform_anchor_purpose": "deterministic MCAP time window only",
            },
        },
        "streams": {
            "cameras": cameras,
            "root_pose": {
                "source_feature": "observation.state.robot_q_current[0:7]",
                "output_topic": BASE_POSE_TOPIC,
                "layout": ["x", "y", "z", "qw", "qx", "qy", "qz"],
            },
            "joint_state": {
                "source_feature": "observation.state.robot_q_current[7:36]",
                "output_topic": JOINT_TOPIC,
                "joint_names": list(G1_JOINT_NAMES),
                "order_source": "unitreerobotics/unitree_sdk2 JointIndex",
                "observed_range_radians": {
                    name: {
                        "minimum": min(row[index] for row in episode.joints),
                        "maximum": max(row[index] for row in episode.joints),
                    }
                    for index, name in enumerate(G1_JOINT_NAMES)
                },
                "value_policy": "SOURCE_TELEMETRY_UNCLAMPED",
            },
            "dex1_raw": {
                "source_feature": "observation.state.hand_state[0:2]",
                "output_topic": GRIPPER_STATE_TOPIC,
                "source_units": "controller units; 5.5 open to 0.0 closed",
                "observed_range": {
                    name: {
                        "minimum": min(row[index] for row in episode.hand_states_raw),
                        "maximum": max(row[index] for row in episode.hand_states_raw),
                    }
                    for index, name in enumerate(DEX1_RAW_NAMES)
                },
                "urdf_drive_status": "PRESERVED_UNSCALED_NOT_DRIVING_URDF",
            },
            "joint_target": {
                "source_feature": "action.robot_q_desired[7:36]",
                "output_topic": ACTION_TOPIC,
            },
        },
        "robot_model": {
            "manufacturer": "Unitree Robotics",
            "source_repository": ROBOT_REPOSITORY,
            "source_revision": ROBOT_REVISION,
            "entry_urdf": ROBOT_URDF_NAME,
            "dataset_robot_type": layout.info.get("robot_type"),
            "status": "OFFICIAL_MATCHING_G1_MODE15_DEX1_DESCRIPTION",
        },
        "source_metadata": layout.info,
    }



def build_manifest(
    *,
    request: ConversionRequest,
    episode: EpisodeData,
    raw_file: Path,
    config_file: Path,
) -> dict[str, object]:
    size, sha256, crc64 = _file_checksums(raw_file)
    config_size, config_sha256, config_crc64 = _file_checksums(config_file)
    period_ns = round(1_000_000_000 / episode.fps)
    end = request.capture_start + timedelta(
        microseconds=(episode.relative_timestamps_ns[-1] + period_ns) / 1000
    )
    schemas = {
        **{camera.topic: "hc.camera.JpegEnvelope" for camera in CAMERAS},
        ACTION_TOPIC: "hc.robot.Action",
        BASE_POSE_TOPIC: "hc.robot.Pose",
        BASE_TARGET_TOPIC: "hc.robot.Pose",
        END_EFFECTOR_ACTION_TOPIC: "hc.robot.Action",
        END_EFFECTOR_STATE_TOPIC: "hc.robot.Action",
        GRIPPER_COMMAND_TOPIC: "hc.robot.Action",
        GRIPPER_STATE_TOPIC: "hc.robot.Action",
        JOINT_TOPIC: "hc.robot.JointState",
        SOURCE_TOPIC: "hc.source.HuggingFace",
        STATE_TOPIC: "hc.robot.JointState",
    }
    return {
        "schema_version": 1,
        "project_id": request.project_id,
        "task_id": request.collection_task_id,
        **_identity(request),
        "pico_instance_id": "hf-lerobot-importer",
        "sequence_no": request.episode_index + 1,
        "robot_id": request.robot_id,
        "start_time": request.capture_start.isoformat().replace("+00:00", "Z"),
        "end_time": end.isoformat().replace("+00:00", "Z"),
        "cameras": [
            {
                "camera_id": camera.camera_id,
                "topic": camera.topic,
                "frame_id": camera.frame_id,
                "encoding": "jpeg",
            }
            for camera in CAMERAS
        ],
        "topics": [
            {
                "name": topic,
                "required": topic in REQUIRED_TOPICS,
                "message_encoding": "json",
                "schema_name": schemas[topic],
            }
            for topic in ACTUAL_TOPICS
        ],
        "expected_topics": list(REQUIRED_TOPICS),
        "actual_topics": list(ACTUAL_TOPICS),
        "files": [
            {
                "path": RAW_FILE_NAME,
                "size": size,
                "sha256": sha256,
                "crc64": str(crc64),
                "media_type": "application/x-mcap",
                "role": "RAW_MCAP",
            },
            {
                "path": RECORDING_CONFIG_FILE_NAME,
                "size": config_size,
                "sha256": config_sha256,
                "crc64": str(config_crc64),
                "media_type": "application/json",
                "role": "AUXILIARY",
            },
        ],
        "file_size": size,
        "sha256": sha256,
        "crc64": str(crc64),
        "compression": "zstd",
        "recorder_version": RECORDER_VERSION,
        "source_recording": {
            "kind": "HUGGING_FACE_EPISODE",
            "repository": request.repository,
            "resolved_revision": request.resolved_revision,
            "episode_index": request.episode_index,
        },
    }



def validate_package(package: Path) -> None:
    manifest_path = package / MANIFEST_FILE_NAME
    raw_file = package / RAW_FILE_NAME
    config_file = package / RECORDING_CONFIG_FILE_NAME
    preflight = parse_manifest_bytes(manifest_path.read_bytes())
    manifest = preflight.manifest
    if _file_checksums(raw_file) != (
        manifest.file_size,
        manifest.sha256,
        manifest.crc64,
    ):
        raise RuntimeError("generated MCAP does not match Manifest checksums")
    auxiliary = next(
        (item for item in manifest.files if item.path == RECORDING_CONFIG_FILE_NAME),
        None,
    )
    if auxiliary is None or _file_checksums(config_file) != (
        auxiliary.size,
        auxiliary.sha256,
        auxiliary.crc64,
    ):
        raise RuntimeError("recording configuration does not match Manifest")

    def decode_json(_schema: bytes, message: bytes) -> object:
        return json.loads(message)

    report = McapVerifier(
        _LocalFileStorage(),
        decoder=RegisteredDecoderProbe({("json", "jsonschema"): decode_json}),
    ).verify(
        rollout_id=manifest.rollout_id,
        object_key=str(raw_file),
        source_sha256=manifest.sha256,
        required_topics=set(manifest.expected_topics),
        known_optional_topics=set(manifest.actual_topics) - set(manifest.expected_topics),
    )
    if report.status is not VerificationStatus.VERIFIED:
        codes = ", ".join(item.code.value for item in report.findings)
        raise RuntimeError(f"generated MCAP failed platform verification: {codes}")
    with raw_file.open("rb") as stream:
        observed = {
            channel.topic for _schema, channel, _message in make_reader(stream).iter_messages()
        }
    if observed != set(manifest.actual_topics):
        raise RuntimeError("generated MCAP topic inventory differs from Manifest")

