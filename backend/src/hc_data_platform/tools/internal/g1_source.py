"""Hugging Face download, cache, and Unitree URDF acquisition helpers."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, cast
from xml.etree import ElementTree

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
from hc_data_platform.data_formats.lerobot_g1 import (
    read_source,
)

from .g1_constants import (
    DEFAULT_REPOSITORY,
    DEFAULT_REVISION,
    ROBOT_CONFIG_NAME,
    ROBOT_OUTPUT_DIRECTORY,
    ROBOT_REPOSITORY,
    ROBOT_REVISION,
    ROBOT_SOURCE_ROOT,
    ROBOT_URDF_NAME,
)


def _request_json(url: str) -> dict[str, Any]:
    request = urllib.request.Request(url, headers={"User-Agent": "hc-data-platform/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            decoded = json.load(response)
    except (OSError, urllib.error.URLError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"failed to read {url}") from exc
    if not isinstance(decoded, dict):
        raise RuntimeError(f"expected a JSON object from {url}")
    return cast(dict[str, Any], decoded)



def _resolved_revision(repository: str, revision: str) -> str:
    if len(revision) == 40 and all(char in "0123456789abcdefABCDEF" for char in revision):
        return revision.lower()
    encoded_repo = urllib.parse.quote(repository, safe="/")
    encoded_revision = urllib.parse.quote(revision, safe="")
    payload = _request_json(
        f"https://huggingface.co/api/datasets/{encoded_repo}/revision/{encoded_revision}"
    )
    value = payload.get("sha")
    if not isinstance(value, str) or len(value) != 40:
        raise RuntimeError("Hugging Face did not return an immutable revision")
    return value



def _hf_url(repository: str, revision: str, relative_path: str) -> str:
    path = urllib.parse.quote(relative_path, safe="/")
    rev = urllib.parse.quote(revision, safe="")
    return f"https://huggingface.co/datasets/{repository}/resolve/{rev}/{path}"



def _remote_size(url: str) -> int | None:
    request = urllib.request.Request(
        url,
        method="HEAD",
        headers={"User-Agent": "hc-data-platform/1.0"},
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            value = response.headers.get("Content-Length") or response.headers.get("X-Linked-Size")
    except (OSError, urllib.error.URLError) as exc:
        raise RuntimeError(f"failed to inspect {url}") from exc
    return int(value) if value else None



def _download_file(url: str, destination: Path) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    total_size: int | None = None
    try:
        total_size = _remote_size(url)
    except RuntimeError:
        if destination.is_file():
            return destination
    if destination.is_file() and (total_size is None or destination.stat().st_size == total_size):
        return destination
    partial = destination.with_suffix(destination.suffix + ".part")
    if destination.exists():
        os.replace(destination, partial)
    for attempt in range(1, 9):
        offset = partial.stat().st_size if partial.exists() else 0
        headers = {"User-Agent": "hc-data-platform/1.0"}
        if offset:
            headers["Range"] = f"bytes={offset}-"
        request = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                append = offset > 0 and getattr(response, "status", None) == 206
                mode = "ab" if append else "wb"
                copied = offset if append else 0
                print(
                    f"download {destination.name} (attempt {attempt}/8)",
                    file=sys.stderr,
                    flush=True,
                )
                with partial.open(mode) as output:
                    while chunk := response.read(1024 * 1024):
                        output.write(chunk)
                        copied += len(chunk)
                        if total_size:
                            print(
                                f"\r  {copied / 1024**2:.1f} / "
                                f"{total_size / 1024**2:.1f} MiB "
                                f"({min(100, copied * 100 // total_size)}%)",
                                end="",
                                file=sys.stderr,
                                flush=True,
                            )
                if total_size:
                    print(file=sys.stderr)
        except (OSError, urllib.error.URLError) as exc:
            if attempt == 8:
                raise RuntimeError(f"failed to download {url}") from exc
            continue
        copied = partial.stat().st_size
        if total_size is None or copied == total_size:
            os.replace(partial, destination)
            return destination
    raise RuntimeError(f"download remained incomplete: {destination}")



def _source_file(
    *,
    repository: str,
    revision: str,
    root: Path,
    relative_path: str,
    local_source: bool,
) -> Path:
    candidate = (root / relative_path).resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError as exc:
        raise RuntimeError(f"unsafe LeRobot source path: {relative_path}") from exc
    if local_source:
        if not candidate.is_file():
            raise RuntimeError(f"local LeRobot source file is missing: {candidate}")
        return candidate
    return _download_file(_hf_url(repository, revision, relative_path), candidate)



def acquire_source(
    *,
    repository: str,
    revision: str,
    episode_index: int,
    cache_root: Path,
    source_root: Path | None = None,
) -> SourceLayout:
    root = (
        source_root.expanduser().resolve()
        if source_root is not None
        else cache_root / repository.replace("/", "--") / revision
    )

    def localize(relative_path: str) -> Path:
        return _source_file(
            repository=repository,
            revision=revision,
            root=root,
            relative_path=relative_path,
            local_source=source_root is not None,
        )

    return read_source(
        episode_index,
        localize,
        metadata_files=(
            sorted((root / "meta/episodes").glob("chunk-*/*.parquet"))
            if source_root is not None
            else None
        ),
    )



def prune_source_cache(layout: SourceLayout, cache_root: Path) -> None:
    """Remove only source files used by one successfully converted episode.

    LeRobot video files are substantially larger than the resulting MCAP package.  This
    opt-in cleanup keeps bulk conversion bounded on a workstation while retaining shared
    metadata and the final validated upload package.  Every deletion target is resolved
    and required to remain below the explicitly selected cache root.
    """

    resolved_root = cache_root.resolve()
    files = {layout.data_file, *(video.file for video in layout.videos.values())}
    parents: set[Path] = set()
    for source in files:
        resolved = source.resolve()
        try:
            resolved.relative_to(resolved_root)
        except ValueError as exc:
            raise RuntimeError(f"refusing to prune outside cache root: {resolved}") from exc
        if resolved.is_file():
            resolved.unlink()
        parents.add(resolved.parent)

    for parent in sorted(parents, key=lambda value: len(value.parts), reverse=True):
        current = parent
        while current != resolved_root:
            try:
                current.relative_to(resolved_root)
            except ValueError as exc:
                raise RuntimeError(f"refusing to prune outside cache root: {current}") from exc
            try:
                current.rmdir()
            except OSError:
                break
            current = current.parent



def _raw_github_url(relative_path: str) -> str:
    encoded = "/".join(urllib.parse.quote(part, safe="") for part in relative_path.split("/"))
    return f"https://raw.githubusercontent.com/{ROBOT_REPOSITORY}/{ROBOT_REVISION}/{encoded}"



def _robot_configuration(actuated_joints: tuple[str, ...]) -> dict[str, object]:
    body = [
        {
            "source_joint_name": name,
            "target_joint_name": name,
            "direction": "SAME",
        }
        for name in G1_JOINT_NAMES
    ]
    unmapped = [
        {
            "source_joint_name": f"unmapped_no_calibration/{name}",
            "target_joint_name": name,
            "direction": "SAME",
        }
        for name in DEX1_URDF_JOINTS
    ]
    expected = set(G1_JOINT_NAMES) | set(DEX1_URDF_JOINTS)
    if set(actuated_joints) != expected:
        raise RuntimeError("official Unitree URDF actuated joints changed at the pinned revision")
    return {
        "format": "hc-robot-description/v1",
        "robot": {
            "id": "unitree-g1-mode15-dex1",
            "display_name": "Unitree G1 Mode 15 + Dex1-1",
            "serial_no": "HF-UNITREE-G1-WBT-OPEN-DATA",
        },
        "urdf": {"entry": ROBOT_URDF_NAME, "name": "g1_29dof_mode_15"},
        "joint_mapping": [*body, *unmapped],
        "mapping_provenance": {
            "body_joint_order": {
                "source": "unitreerobotics/unitree_sdk2 JointIndex",
                "dataset_slice": "observation.state.robot_q_current[7:36]",
                "status": "EXACT_29_JOINT_MAPPING",
            },
            "dex1": {
                "dataset_slice": "observation.state.hand_state[0:2]",
                "source_range": "5.5 open to 0.0 closed in controller units",
                "urdf_joints": list(DEX1_URDF_JOINTS),
                "status": "UNMAPPED_NO_PUBLISHED_CONTROLLER_TO_METRE_CALIBRATION",
                "note": (
                    "The four placeholder source names are intentionally absent from MCAP; "
                    "the official Dex1 geometry remains at its URDF rest position."
                ),
            },
        },
        "source": {
            "dataset_repository": DEFAULT_REPOSITORY,
            "dataset_revision": DEFAULT_REVISION,
            "robot_repository": ROBOT_REPOSITORY,
            "robot_revision": ROBOT_REVISION,
        },
    }



def acquire_robot_model_assets(*, cache_root: Path, output_root: Path) -> Path:
    destination = output_root / "_robot_model" / ROBOT_OUTPUT_DIRECTORY
    config_path = destination / ROBOT_CONFIG_NAME
    urdf_path = destination / ROBOT_URDF_NAME
    if destination.exists():
        if not config_path.is_file() or not urdf_path.is_file():
            raise RuntimeError(f"incomplete robot model directory: {destination}")
        return destination
    cache = cache_root / "robot-model" / ROBOT_REVISION / ROBOT_OUTPUT_DIRECTORY
    cached_urdf = _download_file(
        _raw_github_url(f"{ROBOT_SOURCE_ROOT}/{ROBOT_URDF_NAME}"),
        cache / ROBOT_URDF_NAME,
    )
    root = ElementTree.parse(cached_urdf).getroot()
    if root.tag != "robot":
        raise RuntimeError("official Unitree model is not a URDF robot document")
    mesh_references = sorted(
        {mesh.attrib["filename"] for mesh in root.findall(".//mesh") if "filename" in mesh.attrib}
    )
    for reference in mesh_references:
        relative = Path(reference)
        if relative.is_absolute() or ".." in relative.parts:
            raise RuntimeError(f"unsafe official URDF mesh reference: {reference}")
        _download_file(_raw_github_url(f"{ROBOT_SOURCE_ROOT}/{reference}"), cache / relative)
    license_file = _download_file(_raw_github_url("LICENSE"), cache / "UNITREE_LICENSE.txt")
    actuated = tuple(
        joint.attrib["name"]
        for joint in root.findall("joint")
        if joint.attrib.get("type", "fixed").lower() != "fixed"
    )
    staging_parent = output_root / "_robot_model"
    staging_parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".unitree-g1-", dir=staging_parent))
    try:
        shutil.copy2(cached_urdf, staging / ROBOT_URDF_NAME)
        for reference in mesh_references:
            source = cache / reference
            target = staging / reference
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
        shutil.copy2(license_file, staging / license_file.name)
        config_path_in_staging = staging / ROBOT_CONFIG_NAME
        config_path_in_staging.write_text(
            json.dumps(_robot_configuration(actuated), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        (staging / "MODEL_PROVENANCE.md").write_text(
            "# Unitree G1 model provenance\n\n"
            f"- Official repository: `{ROBOT_REPOSITORY}`\n"
            f"- Pinned revision: `{ROBOT_REVISION}`\n"
            f"- Entry URDF: `{ROBOT_SOURCE_ROOT}/{ROBOT_URDF_NAME}`\n"
            "- URDF and mesh bytes are unmodified.\n"
            "- The HC JSON file only records import identity and joint mappings.\n"
            "- Dex1 raw controller values are not converted to prismatic metres.\n",
            encoding="utf-8",
        )
        os.replace(staging, destination)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return destination

