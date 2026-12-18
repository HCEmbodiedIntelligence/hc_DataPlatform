"""Convert pinned Unitree G1 LeRobot v3 episodes into HC upload packages.

The selected Hugging Face recording stores a floating-base pose followed by the
29 Unitree G1 joints, two raw Dex1 controller values, and four camera streams.
The companion robot-model folder is downloaded byte-for-byte from Unitree's
official ``unitree_ros`` repository.  Dex1 controller units are preserved but
are deliberately not converted to the URDF's prismatic metres because the
source does not publish that calibration.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import cast

from mcap.writer import CompressionType, Writer
from PIL import Image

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

from .internal.g1_constants import (
    ACTION_SCHEMA as ACTION_SCHEMA,
)
from .internal.g1_constants import (
    CAMERA_SCHEMA as CAMERA_SCHEMA,
)
from .internal.g1_constants import (
    DEFAULT_CAPTURE_START as DEFAULT_CAPTURE_START,
)
from .internal.g1_constants import (
    DEFAULT_REPOSITORY as DEFAULT_REPOSITORY,
)
from .internal.g1_constants import (
    DEFAULT_REVISION as DEFAULT_REVISION,
)
from .internal.g1_constants import (
    DEFAULT_SOURCE_LICENSE as DEFAULT_SOURCE_LICENSE,
)
from .internal.g1_constants import (
    JOINT_SCHEMA as JOINT_SCHEMA,
)
from .internal.g1_constants import (
    MANIFEST_FILE_NAME as MANIFEST_FILE_NAME,
)
from .internal.g1_constants import (
    POSE_SCHEMA as POSE_SCHEMA,
)
from .internal.g1_constants import (
    RAW_FILE_NAME as RAW_FILE_NAME,
)
from .internal.g1_constants import (
    RECORDER_VERSION as RECORDER_VERSION,
)
from .internal.g1_constants import (
    RECORDING_CONFIG_FILE_NAME as RECORDING_CONFIG_FILE_NAME,
)
from .internal.g1_constants import (
    ROBOT_CONFIG_NAME as ROBOT_CONFIG_NAME,
)
from .internal.g1_constants import (
    ROBOT_OUTPUT_DIRECTORY as ROBOT_OUTPUT_DIRECTORY,
)
from .internal.g1_constants import (
    ROBOT_REPOSITORY as ROBOT_REPOSITORY,
)
from .internal.g1_constants import (
    ROBOT_REVISION as ROBOT_REVISION,
)
from .internal.g1_constants import (
    ROBOT_SOURCE_ROOT as ROBOT_SOURCE_ROOT,
)
from .internal.g1_constants import (
    ROBOT_URDF_NAME as ROBOT_URDF_NAME,
)
from .internal.g1_constants import (
    SOURCE_SCHEMA as SOURCE_SCHEMA,
)
from .internal.g1_constants import (
    ConversionRequest as ConversionRequest,
)
from .internal.g1_constants import (
    _json_bytes as _json_bytes,
)
from .internal.g1_constants import (
    _LocalFileStorage as _LocalFileStorage,
)
from .internal.g1_constants import (
    _parse_datetime as _parse_datetime,
)
from .internal.g1_package import (
    _file_checksums as _file_checksums,
)
from .internal.g1_package import (
    _identity as _identity,
)
from .internal.g1_package import (
    build_manifest as build_manifest,
)
from .internal.g1_package import (
    build_recording_config as build_recording_config,
)
from .internal.g1_package import (
    validate_package as validate_package,
)
from .internal.g1_source import (
    _download_file as _download_file,
)
from .internal.g1_source import (
    _hf_url as _hf_url,
)
from .internal.g1_source import (
    _raw_github_url as _raw_github_url,
)
from .internal.g1_source import (
    _remote_size as _remote_size,
)
from .internal.g1_source import (
    _request_json as _request_json,
)
from .internal.g1_source import (
    _resolved_revision as _resolved_revision,
)
from .internal.g1_source import (
    _robot_configuration as _robot_configuration,
)
from .internal.g1_source import (
    _source_file as _source_file,
)
from .internal.g1_source import (
    acquire_robot_model_assets as acquire_robot_model_assets,
)
from .internal.g1_source import (
    acquire_source as acquire_source,
)
from .internal.g1_source import (
    prune_source_cache as prune_source_cache,
)


def _extract_frames(video: VideoSlice, *, frame_count: int, destination: Path) -> tuple[Path, ...]:
    destination.mkdir(parents=True, exist_ok=True)
    command = (
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        f"{video.from_timestamp:.9f}",
        "-i",
        str(video.file),
        "-an",
        "-frames:v",
        str(frame_count),
        "-threads",
        "2",
        "-fps_mode",
        "passthrough",
        "-q:v",
        "3",
        str(destination / "frame_%06d.jpg"),
    )
    try:
        subprocess.run(command, check=True, timeout=900)
    except FileNotFoundError as exc:
        raise RuntimeError("ffmpeg is required to decode LeRobot video") from exc
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"ffmpeg could not decode {video.file}") from exc
    frames = tuple(sorted(destination.glob("frame_*.jpg")))
    if len(frames) != frame_count:
        raise RuntimeError(
            f"decoded {len(frames)} frames from {video.file}; expected {frame_count}"
        )
    return frames



def extract_camera_frames(
    layout: SourceLayout, episode: EpisodeData, temporary: Path
) -> dict[str, tuple[Path, ...]]:
    frames: dict[str, tuple[Path, ...]] = {}
    for camera in CAMERAS:
        frames[camera.feature_key] = _extract_frames(
            layout.videos[camera.feature_key],
            frame_count=episode.frame_count,
            destination=temporary / camera.camera_id,
        )
    return frames



def _camera_message(frame: Path) -> bytes:
    encoded = frame.read_bytes()
    with Image.open(frame) as image:
        image.load()
        if image.format != "JPEG":
            raise RuntimeError(f"camera frame is not JPEG: {frame}")
        width, height = image.size
    return _json_bytes(
        {
            "data_base64": base64.b64encode(encoded).decode("ascii"),
            "encoding": "jpeg",
            "height": height,
            "jpeg_sha256": hashlib.sha256(encoded).hexdigest(),
            "width": width,
        }
    )



def _register_channels(writer: Writer) -> dict[str, int]:
    camera_schema = writer.register_schema(
        "hc.camera.JpegEnvelope", "jsonschema", _json_bytes(CAMERA_SCHEMA)
    )
    joint_schema = writer.register_schema(
        "hc.robot.JointState", "jsonschema", _json_bytes(JOINT_SCHEMA)
    )
    action_schema = writer.register_schema(
        "hc.robot.Action", "jsonschema", _json_bytes(ACTION_SCHEMA)
    )
    pose_schema = writer.register_schema("hc.robot.Pose", "jsonschema", _json_bytes(POSE_SCHEMA))
    source_schema = writer.register_schema(
        "hc.source.HuggingFace", "jsonschema", _json_bytes(SOURCE_SCHEMA)
    )
    channels = {
        camera.topic: writer.register_channel(camera.topic, "json", camera_schema)
        for camera in CAMERAS
    }
    for topic in (STATE_TOPIC, JOINT_TOPIC):
        channels[topic] = writer.register_channel(topic, "json", joint_schema)
    for topic in (
        ACTION_TOPIC,
        END_EFFECTOR_ACTION_TOPIC,
        END_EFFECTOR_STATE_TOPIC,
        GRIPPER_COMMAND_TOPIC,
        GRIPPER_STATE_TOPIC,
    ):
        channels[topic] = writer.register_channel(topic, "json", action_schema)
    for topic in (BASE_POSE_TOPIC, BASE_TARGET_TOPIC):
        channels[topic] = writer.register_channel(topic, "json", pose_schema)
    channels[SOURCE_TOPIC] = writer.register_channel(SOURCE_TOPIC, "json", source_schema)
    return channels



def write_mcap(
    destination: Path,
    *,
    request: ConversionRequest,
    episode: EpisodeData,
    camera_frames: dict[str, tuple[Path, ...]],
) -> None:
    for camera in CAMERAS:
        if len(camera_frames.get(camera.feature_key, ())) != episode.frame_count:
            raise RuntimeError(f"camera {camera.feature_key} has the wrong frame count")
    start_ns = round(request.capture_start.timestamp() * 1_000_000_000)
    source = {
        "episode_index": request.episode_index,
        "license": DEFAULT_SOURCE_LICENSE,
        "nominal_frequency_hz": episode.fps,
        "repository": request.repository,
        "resolved_revision": request.resolved_revision,
        "source_format": "LeRobotDataset v3.0",
        "task_index": episode.task_index,
    }
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("wb") as output:
        writer = Writer(
            output,
            compression=CompressionType.ZSTD,
            chunk_size=8 * 1024 * 1024,
            enable_crcs=True,
            enable_data_crcs=True,
        )
        writer.start(profile="hc-robotics-json/v1", library=RECORDER_VERSION)
        channels = _register_channels(writer)
        for index, relative_ns in enumerate(episode.relative_timestamps_ns):
            timestamp_ns = start_ns + relative_ns
            sequence = index + 1
            for camera in CAMERAS:
                writer.add_message(
                    channels[camera.topic],
                    log_time=timestamp_ns,
                    publish_time=timestamp_ns,
                    sequence=sequence,
                    data=_camera_message(camera_frames[camera.feature_key][index]),
                )
            joint_message = _json_bytes(
                {"names": G1_JOINT_NAMES, "positions": episode.joints[index]}
            )
            for topic in (STATE_TOPIC, JOINT_TOPIC):
                writer.add_message(
                    channels[topic],
                    log_time=timestamp_ns,
                    publish_time=timestamp_ns,
                    sequence=sequence,
                    data=joint_message,
                )
            values_by_topic = {
                ACTION_TOPIC: (G1_JOINT_NAMES, episode.target_joints[index]),
                END_EFFECTOR_STATE_TOPIC: (
                    END_EFFECTOR_NAMES,
                    episode.end_effector_states[index],
                ),
                END_EFFECTOR_ACTION_TOPIC: (
                    END_EFFECTOR_NAMES,
                    episode.end_effector_actions[index],
                ),
                GRIPPER_STATE_TOPIC: (DEX1_RAW_NAMES, episode.hand_states_raw[index]),
                GRIPPER_COMMAND_TOPIC: (
                    DEX1_RAW_NAMES,
                    episode.hand_commands_raw[index],
                ),
            }
            for topic, (names, values) in values_by_topic.items():
                writer.add_message(
                    channels[topic],
                    log_time=timestamp_ns,
                    publish_time=timestamp_ns,
                    sequence=sequence,
                    data=_json_bytes({"names": names, "values": values}),
                )
            for topic, positions, orientations in (
                (
                    BASE_POSE_TOPIC,
                    episode.root_positions[index],
                    episode.root_orientations_wxyz[index],
                ),
                (
                    BASE_TARGET_TOPIC,
                    episode.target_root_positions[index],
                    episode.target_root_orientations_wxyz[index],
                ),
            ):
                writer.add_message(
                    channels[topic],
                    log_time=timestamp_ns,
                    publish_time=timestamp_ns,
                    sequence=sequence,
                    data=_json_bytes(
                        {
                            "orientation_wxyz": orientations,
                            "position_xyz": positions,
                        }
                    ),
                )
            writer.add_message(
                channels[SOURCE_TOPIC],
                log_time=timestamp_ns,
                publish_time=timestamp_ns,
                sequence=sequence,
                data=_json_bytes(source),
            )
        writer.finish()



def write_package(
    *,
    request: ConversionRequest,
    episode: EpisodeData,
    layout: SourceLayout,
    camera_frames: dict[str, tuple[Path, ...]],
) -> Path:
    package = request.output_root / _identity(request)["data_package_id"]
    if package.exists():
        validate_package(package)
        return package
    request.output_root.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{package.name}.", dir=request.output_root))
    try:
        raw_file = staging / RAW_FILE_NAME
        write_mcap(
            raw_file,
            request=request,
            episode=episode,
            camera_frames=camera_frames,
        )
        config_file = staging / RECORDING_CONFIG_FILE_NAME
        config_file.write_text(
            json.dumps(
                build_recording_config(request=request, episode=episode, layout=layout),
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        (staging / MANIFEST_FILE_NAME).write_text(
            json.dumps(
                build_manifest(
                    request=request,
                    episode=episode,
                    raw_file=raw_file,
                    config_file=config_file,
                ),
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        validate_package(staging)
        os.replace(staging, package)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return package



def _convert_episode(
    args: argparse.Namespace,
    *,
    repository: str,
    requested_revision: str,
    resolved_revision: str,
    episode_index: int,
    cache_root: Path,
    output_root: Path,
    source_root: Path | None,
) -> Path:
    request = ConversionRequest(
        project_id=cast(str, args.project_id),
        collection_task_id=cast(str, args.collection_task_id),
        episode_index=episode_index,
        repository=repository,
        requested_revision=requested_revision,
        resolved_revision=resolved_revision,
        robot_id=cast(str, args.robot_id),
        output_root=output_root,
        capture_start=cast(datetime, args.capture_start) + timedelta(days=episode_index),
    )
    existing = output_root / _identity(request)["data_package_id"]
    if existing.exists():
        validate_package(existing)
        return existing
    layout = acquire_source(
        repository=repository,
        revision=resolved_revision,
        episode_index=episode_index,
        cache_root=cache_root,
        source_root=source_root,
    )
    fps_value = layout.info.get("fps")
    if not isinstance(fps_value, (int, float)) or not 0 < float(fps_value) <= 240:
        raise RuntimeError("LeRobot metadata has an invalid fps")
    episode = load_episode_data(layout.data_file, episode_index, float(fps_value))
    declared_length = layout.episode_metadata.get("length")
    if declared_length != episode.frame_count:
        raise RuntimeError(
            f"episode metadata length {declared_length} != data rows {episode.frame_count}"
        )
    with tempfile.TemporaryDirectory(prefix="hc-hf-unitree-g1-frames-") as temporary:
        frames = extract_camera_frames(layout, episode, Path(temporary))
        package = write_package(
            request=request,
            episode=episode,
            layout=layout,
            camera_frames=frames,
        )
    if cast(bool, args.prune_source_cache):
        prune_source_cache(layout, cache_root)
    return package



def convert(args: argparse.Namespace) -> tuple[Path, ...]:
    repository = cast(str, args.repository)
    requested_revision = cast(str, args.revision)
    resolved_revision = _resolved_revision(repository, requested_revision)
    cache_root = cast(Path, args.cache_dir).expanduser().resolve()
    output_root = cast(Path, args.output_dir).expanduser().resolve()
    source_dir = cast(Path | None, args.source_dir)
    source_root = None if source_dir is None else source_dir.expanduser().resolve()
    if source_root is not None:
        if not (source_root / "meta/info.json").is_file():
            raise ValueError(
                "--source-dir must be a LeRobot revision root containing meta/info.json"
            )
        if cast(bool, args.prune_source_cache):
            raise ValueError("--prune-source-cache cannot be used with an explicit --source-dir")
    model = acquire_robot_model_assets(cache_root=cache_root, output_root=output_root)
    print(f"official robot model {model}", file=sys.stderr)
    indexes = (
        range(cast(int, args.episode_count))
        if cast(bool, args.all_episodes)
        else (cast(int, args.episode),)
    )
    return tuple(
        _convert_episode(
            args,
            repository=repository,
            requested_revision=requested_revision,
            resolved_revision=resolved_revision,
            episode_index=index,
            cache_root=cache_root,
            output_root=output_root,
            source_root=source_root,
        )
        for index in indexes
    )



def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--collection-task-id", required=True)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--episode", type=int, default=0)
    selection.add_argument("--all-episodes", action="store_true")
    parser.add_argument("--episode-count", type=int, default=100)
    parser.add_argument("--repository", default=DEFAULT_REPOSITORY)
    parser.add_argument("--revision", default=DEFAULT_REVISION)
    parser.add_argument("--robot-id", default="unitree-g1-mode15-dex1")
    parser.add_argument("--capture-start", type=_parse_datetime, default=DEFAULT_CAPTURE_START)
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=Path(".cache/huggingface/hc-unitree-g1-import"),
    )
    parser.add_argument(
        "--source-dir",
        type=Path,
        help=(
            "read an existing LeRobot v3 revision directory containing meta/info.json; "
            "missing source files fail instead of being downloaded"
        ),
    )
    parser.add_argument(
        "--prune-source-cache",
        action="store_true",
        help=(
            "after each package validates, remove only that episode's downloaded "
            "Parquet/video source files while retaining shared metadata"
        ),
    )
    parser.add_argument("--output-dir", type=Path, default=Path("artifacts/hf-unitree-g1-mcap"))
    return parser



def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.episode < 0:
        parser.error("--episode must be non-negative")
    if not 1 <= args.episode_count <= 100:
        parser.error("--episode-count must be between 1 and 100")
    try:
        packages = convert(args)
    except (RuntimeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    for package in packages:
        print(package)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
