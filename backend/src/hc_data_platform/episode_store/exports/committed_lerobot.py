"""Deliver committed LeRobot Episodes without rebuilding their sensor alignment."""

from pathlib import Path

from hc_data_platform.data_formats.depth_evidence import file_hash

from ..collection_export import CollectionIncompatible, copy_member, write_collection
from ..writer import write_json


def _entry(root, relative):
    path = root / relative
    return {"path": relative, "size": path.stat().st_size, "sha256": file_hash(path)}


def _copy_episode(root, source, checkpoint):
    package = source.package
    files = []
    for entry in package.manifest.files:
        # Original recordings have a separate download format.
        if entry.path.startswith(("raw/", "source/")) or Path(entry.path).suffix.lower() in {
            ".mcap",
            ".zip",
        }:
            continue
        copy_member(root, package, entry, entry.path, checkpoint)
        files.append({"path": entry.path, "sha256": entry.sha256, "size": entry.size})
    if source.camera_calibration is not None:
        relative = "hc/export_camera_calibration.json"
        write_json(root, relative, source.camera_calibration.model_dump(mode="json"))
        files.append(_entry(root, relative))
    return files


def _merge(
    root,
    selections,
    checkpoint,
    *,
    modalities="rgbd",
    strip_hc_columns=False,
    clean_dataset=False,
    cast_float64_to_float32=False,
    strip_non_training_columns=False,
    merge_gripper_into_action=False,
    include_waist=True,
    pack_data_files=False,
    normalize_timestamps=False,
    val_split_ratio=None,
    work_dir=None,
):
    manifest, _ = write_collection(
        root,
        selections,
        modalities=modalities,
        checkpoint=checkpoint,
        preserve_committed=True,
        strip_hc_columns=strip_hc_columns,
        strip_diagnostic_columns=clean_dataset,
        clean_dataset=clean_dataset,
        cast_float64_to_float32=cast_float64_to_float32,
        strip_non_training_columns=strip_non_training_columns,
        merge_gripper_into_action=merge_gripper_into_action,
        include_waist=include_waist,
        pack_data_files=pack_data_files,
        normalize_timestamps=normalize_timestamps,
        val_split_ratio=val_split_ratio,
        work_dir=work_dir,
    )
    # The manifest cannot include its own hash, but the archive must include the manifest.
    files = (
        manifest["files"]
        if clean_dataset
        else [*manifest["files"], _entry(root, "hc/collection_manifest.json")]
    )
    return {**manifest, "files": files}


def write_committed_collection(
    root,
    selections,
    *,
    modalities="rgbd",
    checkpoint,
    strip_hc_columns=False,
    clean_dataset=False,
    cast_float64_to_float32=False,
    strip_non_training_columns=False,
    merge_gripper_into_action=False,
    include_waist=True,
    pack_data_files=False,
    normalize_timestamps=False,
    val_split_ratio=None,
    work_dir=None,
):
    root = Path(root)
    if (
        len(selections) > 1
        or strip_hc_columns
        or clean_dataset
        or any(bool(getattr(s, "approved_exclusions", ())) for s in selections)
    ):
        try:
            return (
                _merge(
                    root,
                    selections,
                    checkpoint,
                    modalities=modalities,
                    strip_hc_columns=strip_hc_columns,
                    clean_dataset=clean_dataset,
                    cast_float64_to_float32=cast_float64_to_float32,
                    strip_non_training_columns=strip_non_training_columns,
                    merge_gripper_into_action=merge_gripper_into_action,
                    include_waist=include_waist,
                    pack_data_files=pack_data_files,
                    normalize_timestamps=normalize_timestamps,
                    val_split_ratio=val_split_ratio,
                    work_dir=work_dir,
                ),
                None,
            )
        except CollectionIncompatible as exc:
            # Schema compatibility is checked before the shared dataset directory is created.
            if root.exists() or exc.field in {
                "depth evidence inventory",
                "task table",
                "independent LeRobot v3 package layout",
            }:
                raise
    if len(selections) == 1 and (
        selections[0].annotation_file is not None
        or bool(getattr(selections[0], "approved_exclusions", ()))
    ):
        return _merge(root, selections, checkpoint, modalities=modalities, work_dir=work_dir), None

    root.mkdir(parents=True, exist_ok=False)
    members, files = [], []
    for index, source in enumerate(selections):
        checkpoint()
        target = root if len(selections) == 1 else root / f"episodes/{index:06d}"
        if source.annotation_file is None and not (strip_hc_columns or clean_dataset):
            entries = _copy_episode(target, source, checkpoint)
        else:
            entries = _merge(
                target,
                [source],
                checkpoint,
                modalities=modalities,
                strip_hc_columns=strip_hc_columns,
                clean_dataset=clean_dataset,
                cast_float64_to_float32=cast_float64_to_float32,
                strip_non_training_columns=strip_non_training_columns,
                merge_gripper_into_action=merge_gripper_into_action,
                include_waist=include_waist,
                pack_data_files=pack_data_files,
                normalize_timestamps=normalize_timestamps,
                work_dir=work_dir,
            )["files"]
        episode_files = [
            {**entry, "path": (target / entry["path"]).relative_to(root).as_posix()}
            for entry in entries
        ]
        members.append(
            {
                "data": source.package.receipt.data.model_dump(mode="json"),
                "root": target.relative_to(root).as_posix(),
                "files": episode_files,
            }
        )
        files.extend(episode_files)
    if len(members) > 1:
        write_json(root, "episodes.json", [{"root": m["root"], "data": m["data"]} for m in members])
        files.append(_entry(root, "episodes.json"))
    return {"format": "committed-lerobot/1", "members": members, "files": files}, None
