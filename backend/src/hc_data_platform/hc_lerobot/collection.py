"""Resolve only verified original ROS recordings from frozen platform selections."""

from pathlib import Path
from tempfile import TemporaryDirectory

import pyarrow.parquet as pq

from hc_data_platform.continuous_recordings.whole_recording import WHOLE_EPISODE_ID
from hc_data_platform.episode_store.original_export import (
    copy_original,
    inventory,
    require_original_mcap,
    validate_original_mcap,
)

from .dataset import prepared, write_dataset
from .inputs import read_recording_metadata
from .recording_time import CAMERA_MAX_AGE_NS


def write_collection(root, selections, *, storage, modalities, checkpoint, archive_version=3):
    if modalities != "rgb":
        raise ValueError("HC raw LeRobot exports RGB observations")
    members = []

    def manifests():
        for selection in selections:
            package = selection.package
            if selection.annotation_file:
                raise ValueError("Annotations use processed Episode frame coordinates")
            file, start, end = require_original_mcap(package)
            source = package.document("hc/source.json")
            info = package.document("meta/info.json")
            with package.file("meta/tasks.parquet") as path:
                instructions = pq.read_table(path, columns=["task"])["task"].to_pylist()
            if len(instructions) != 1:
                raise ValueError("Original recording requires one unambiguous task instruction")
            with TemporaryDirectory(dir=Path(root).parent, prefix=".hc-source-") as temp:
                staging = Path(temp)
                raw = staging / "original.mcap"
                copy_original(storage, file, raw, checkpoint)
                validate_original_mcap(raw)
                metadata = read_recording_metadata(raw)
                robot = (
                    metadata.get("profile_id") or metadata.get("robot_name") or info["robot_type"]
                )
                manifest = prepared(
                    raw, staging, info["fps"], instructions[0], robot, checkpoint,
                    logical_grip_targets=archive_version >= 2,
                    camera_max_age_ns=CAMERA_MAX_AGE_NS if archive_version >= 3 else 250_000_000,
                )
                whole = (
                    source.get("slice_id") == WHOLE_EPISODE_ID
                    and source["start_offset_ns"] == 0
                    and package.receipt.data.identity.rollout_id.endswith(":" + WHOLE_EPISODE_ID)
                )
                window = None if whole else (start, end)
                yield manifest, window
                members.append(
                    {
                        "data": package.receipt.data.model_dump(mode="json"),
                        "source_sha256": file.object.sha256,
                        "selected_time_ns": window,
                    }
                )

    write_dataset(root, manifests(), checkpoint)
    return inventory(Path(root), members, f"hc-original-lerobot/{archive_version}")
