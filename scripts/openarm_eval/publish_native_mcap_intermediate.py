"""Publish a completed experimental native recording as the unchanged LeRobot intermediate."""

import json
from pathlib import Path

from hc_data_platform.lerobot_imports.mcap_processing import _intermediate_objects, _publish_derived


def publish_native_intermediate(storage, run_dir: Path, prefix: str, *, raw_sha256: str,
                                checkpoint=lambda: None, workers: int = 4) -> dict:
    """Use a successful native CLI run directly; publish info.json after all other members."""
    run_dir = Path(run_dir)
    dataset = run_dir / "dataset"
    run = json.loads((run_dir / "run.json").read_bytes())
    info = json.loads((dataset / "meta/info.json").read_bytes())
    if (run.get("schema") != "native-mcap-cli/v1" or run.get("raw_sha256") != raw_sha256
            or run.get("input_error") is not None or run.get("rows", 0) <= 0):
        raise ValueError("Missing or unsuccessful native recording for the requested input")
    if (info.get("codebase_version") != "v3.0" or info.get("total_frames") != run["rows"]
            or info.get("total_episodes") != 1):
        raise ValueError("Native dataset metadata and recording receipt disagree")
    # The directory is private to this completed CLI job. Only dataset members
    # are published; peripheral traces and logs remain in the experiment directory.
    descriptor, members = _intermediate_objects(dataset, prefix, checkpoint)
    written = _publish_derived(
        storage, prefix, run_dir, list(members), checkpoint, workers=workers,
        intermediate_objects=members, intermediate_root=dataset,
    )
    return {
        **descriptor,
        "frames": run["rows"],
        "files": [
            {"relative": str(path.relative_to(dataset).as_posix()), "key": key, "sha256": digest, "size": size}
            for path, key, size, digest, _ in written
        ],
    }
