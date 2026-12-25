"""Original-byte delivery and schema-preserving MCAP slices from frozen lineage."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from .export_concurrency import (
    deserialize_collection_source,
    extract_storage_spec,
    get_subprocess_runtime,
    run_adaptive_map,
    serialize_collection_source,
)
from .export_workspace import (
    read_episode_checkpoint,
    touch_workspace_heartbeat,
    write_episode_checkpoint,
)
from .models import canonical
from .native_plan import NativeFile


def originals(package, storage=None):
    source = package.document("hc/source.json")
    entries = source.get("original_inventory") or source.get("inventory")
    if not entries and source.get("raw_upload_id") and storage is not None:
        from hc_data_platform.ingest.raw_sources import PostgresRawSourceRepository
        from hc_data_platform.lerobot_imports.configuration import connections
        from hc_data_platform.lerobot_imports.source_browser import OriginalSourceBrowser

        browser = OriginalSourceBrowser(storage, PostgresRawSourceRepository(connections()))
        identity = package.receipt.data.identity
        raw = browser.source(*identity.scope, source["raw_upload_id"])
        if raw.dataset_id != identity.dataset_id:
            raise PermissionError("original dataset differs from package")
        entries = [
            {
                "relative_path": f["path"],
                "object": {
                    "key": f.get("object_key") or raw.storage_prefix + "/" + f["path"],
                    "size": f["size"],
                    "sha256": f["sha256"],
                },
            }
            for f in browser.manifest(raw)["files"]
        ]
    if not entries:
        raise ValueError("ORIGINAL_SOURCE_UNAVAILABLE: package has no verified original inventory")
    files = tuple(NativeFile.model_validate(e) for e in entries)
    if len({f.relative_path for f in files}) != len(files):
        raise ValueError("duplicate original paths")
    # Native MCAP derivation retains its input alongside derived preview assets.
    raw = tuple(f for f in files if f.relative_path.startswith("source/original/"))
    return raw or files


def copy_original(storage, file, destination, checkpoint):
    destination.parent.mkdir(parents=True, exist_ok=True)
    sha, size = hashlib.sha256(), 0
    with destination.open("xb") as output:
        for block in storage.read_chunks(file.object.key):
            checkpoint()
            size += len(block)
            if size > file.object.size:
                raise ValueError("original exceeds committed size")
            sha.update(block)
            output.write(block)
    if size != file.object.size or sha.hexdigest() != file.object.sha256:
        raise ValueError("original differs from committed hash")


def selection_document(selection):
    from .exports.outcome import selection_outcome

    source = selection.package.document("hc/source.json")
    return {
        "format": "hc-original-selection/1",
        "data": selection.package.receipt.data.model_dump(mode="json"),
        "source": source,
        **selection_outcome(selection),
        "annotations": json.loads(selection.annotation_file.content)
        if selection.annotation_file
        else None,
        "review": selection.review_document,
        "annotation_coordinates": "episode steps, half-open [start_step,end_step)",
        "original_policy": "unchanged source bytes; selection and annotations are sidecars",
    }


def inventory(root, members, format, *, hash_files=True, known_hashes=None):
    files = []
    known = known_hashes or {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        checksum = {}
        if hash_files:
            pre = known.get(rel)
            if isinstance(pre, str) and len(pre) == 64:
                checksum["sha256"] = pre
            else:
                with path.open("rb") as stream:
                    checksum["sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
        files.append({"path": rel, "size": path.stat().st_size, **checksum})
    return {"format": format, "members": members, "files": files}, None


def _stage_original_blob(storage, file_dict: dict, shard_dir: Path, checkpoint) -> str:
    nf = NativeFile.model_validate(file_dict)
    blob_name = f"{nf.object.sha256}_{nf.object.size}.blob"
    done_path = shard_dir / f"{nf.object.sha256}_{nf.object.size}.done.json"
    blob_path = shard_dir / blob_name
    if read_episode_checkpoint(done_path, shard_dir) is not None and blob_path.is_file():
        return blob_name
    blob_path.unlink(missing_ok=True)
    tmp_blob = shard_dir / f".{blob_name}.{os.getpid()}.tmp"
    tmp_blob.unlink(missing_ok=True)
    try:
        copy_original(storage, nf, tmp_blob, checkpoint)
        os.replace(tmp_blob, blob_path)
    finally:
        tmp_blob.unlink(missing_ok=True)
    write_episode_checkpoint(
        done_path,
        {"files": [{"path": blob_name, "size": nf.object.size, "sha256": nf.object.sha256}]},
    )
    touch_workspace_heartbeat(shard_dir.parent.parent)
    return blob_name


def _stage_original_blob_subprocess(spec: dict) -> str:
    storage, _ = get_subprocess_runtime(spec["storage_spec"])
    return _stage_original_blob(storage, spec["file"], Path(spec["shard_dir"]), lambda: None)


def prebuild_original_episodes(selections, indices, *, storage, work_dir, checkpoint=lambda: None):
    shard_dir = Path(work_dir) / "shards" / "original"
    shard_dir.mkdir(parents=True, exist_ok=True)
    subset = [selections[i] for i in indices]
    per_sel = run_adaptive_map(
        subset,
        thread_fn=lambda sel: originals(sel.package, storage),
        cpu_bound=False,
        checkpoint=checkpoint,
        thread_name_prefix="orig-meta",
    )
    unique_files: dict[tuple[str, int], NativeFile] = {}
    for files in per_sel:
        for nf in files:
            unique_files.setdefault((nf.object.sha256, nf.object.size), nf)
    items = [nf.model_dump(mode="json") for nf in unique_files.values()]
    storage_spec = extract_storage_spec(storage)
    proc_items = (
        [{"storage_spec": storage_spec, "file": item, "shard_dir": str(shard_dir)} for item in items]
        if storage_spec is not None
        else None
    )
    run_adaptive_map(
        items,
        thread_fn=lambda item: _stage_original_blob(storage, item, shard_dir, checkpoint),
        process_fn=_stage_original_blob_subprocess if proc_items is not None else None,
        process_items=proc_items,
        cpu_bound=False,
        checkpoint=checkpoint,
        thread_name_prefix="orig-dl",
    )


def write_original_collection(root, selections, *, storage, checkpoint=lambda: None, work_dir=None):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=False)
    per_sel = run_adaptive_map(
        selections,
        thread_fn=lambda sel: originals(sel.package, storage),
        cpu_bound=False,
        checkpoint=checkpoint,
        thread_name_prefix="orig-meta",
    )
    members, seen, downloads, known_hashes = [], {}, [], {}
    per_references = []
    for files in per_sel:
        references = []
        for file in files:
            key = (file.object.key, file.object.sha256, file.relative_path)
            if key not in seen:
                target = f"sources/{len(seen):06d}/{file.relative_path}"
                seen[key] = target
                downloads.append((file, target))
                known_hashes[target] = file.object.sha256
            references.append(
                {
                    "path": seen[key],
                    "original_path": file.relative_path,
                    "size": file.object.size,
                    "sha256": file.object.sha256,
                }
            )
        per_references.append(references)

    shard_dir = (Path(work_dir) / "shards" / "original") if work_dir is not None else None
    if shard_dir is not None:
        shard_dir.mkdir(parents=True, exist_ok=True)

        def _place_unique(pair):
            file, target = pair
            blob_name = _stage_original_blob(
                storage, file.model_dump(mode="json"), shard_dir, checkpoint
            )
            dest = root / target
            dest.parent.mkdir(parents=True, exist_ok=True)
            blob_path = shard_dir / blob_name
            try:
                os.link(blob_path, dest)
            except OSError:
                shutil.copyfile(blob_path, dest)

        run_adaptive_map(
            downloads,
            thread_fn=_place_unique,
            cpu_bound=False,
            checkpoint=checkpoint,
            thread_name_prefix="orig-dl",
        )
        # Drop shard hardlink references so unlink-on-archive frees blocks immediately.
        shutil.rmtree(shard_dir, ignore_errors=True)
    else:
        run_adaptive_map(
            downloads,
            thread_fn=lambda pair: copy_original(storage, pair[0], root / pair[1], checkpoint),
            cpu_bound=False,
            checkpoint=checkpoint,
            thread_name_prefix="orig-dl",
        )

    def _write_sidecars(idx_sel):
        index, selected, references = idx_sel
        sidecar = f"selections/{index:06d}.json"
        sidecar_path = root / sidecar
        sidecar_path.parent.mkdir(parents=True, exist_ok=True)
        body = canonical({**selection_document(selected), "files": references})
        sidecar_path.write_bytes(body)
        sidecar_hashes = {sidecar: hashlib.sha256(body).hexdigest()}
        for entry in selected.package.manifest.files:
            if entry.path in {"hc/recording/source_frames.jsonl", "hc/source_frames.parquet"}:
                rel_map = f"selections/{index:06d}-{Path(entry.path).name}"
                target = root / rel_map
                with (
                    selected.package.file(entry.path) as source,
                    source.open("rb") as stream,
                    target.open("wb") as output,
                ):
                    for block in iter(lambda: stream.read(1024**2), b""):
                        checkpoint()
                        output.write(block)
                sidecar_hashes[rel_map] = entry.sha256
        return (
            {
                "data": selected.package.receipt.data.model_dump(mode="json"),
                "selection": sidecar,
                "files": references,
            },
            sidecar_hashes,
        )

    sidecar_results = run_adaptive_map(
        [(i, sel, per_references[i]) for i, sel in enumerate(selections)],
        thread_fn=_write_sidecars,
        cpu_bound=False,
        checkpoint=checkpoint,
        thread_name_prefix="orig-sidecar",
    )
    for member, sh in sidecar_results:
        members.append(member)
        known_hashes.update(sh)
    return inventory(root, members, "hc-original-collection/1", known_hashes=known_hashes)


def original_mcap_window(package):
    source = package.document("hc/source.json")
    if source.get("mcap", {}).get("source_profile") == "hc-episode-mcap/1":
        return None
    if "start_offset_ns" not in source:
        return None
    files = originals(package)
    mcaps = [f for f in files if f.relative_path.lower().endswith(".mcap")]
    ros_originals = [f for f in mcaps if Path(f.relative_path).name == "originals.mcap"]
    if ros_originals:
        mcaps = ros_originals
    if len(mcaps) != 1:
        return None
    origin = source.get("clock", {}).get("recording_origin_ns")
    if origin is None:
        return None
    return mcaps[0], int(origin) + source["start_offset_ns"], int(origin) + source["end_offset_ns"]


def require_original_mcap(package):
    from .errors import failure

    window = original_mcap_window(package)
    if window is None:
        raise failure(
            "MCAP_ORIGINAL_REQUIRED",
            "MCAP 导出需要保留原始 MCAP 和切片时间映射；LeRobot 数据不支持转换为 MCAP。",
            422,
        )
    return window


def validate_original_mcap(path):
    from mcap.reader import make_reader

    from .errors import failure

    with Path(path).open("rb") as stream:
        if make_reader(stream, validate_crcs=True).get_header().profile == "hc-episode-mcap/1":
            raise failure("MCAP_ORIGINAL_REQUIRED", "LeRobot 数据不支持转换为 MCAP。", 422)


def _slice_one_legacy_mcap(index: int, selected, shard_dir: Path, storage, checkpoint):
    from .mcap_export import slice_original

    vid = selected.package.receipt.data.data_version_id
    ep_dir = shard_dir / f"ep-{index:06d}"
    done_path = shard_dir / f"ep-{index:06d}.done.json"
    cached = read_episode_checkpoint(done_path, ep_dir, cleanup_dir=ep_dir)
    if cached is not None and cached.get("data_version_id") == vid:
        return cached["member"], cached["files"]

    shutil.rmtree(ep_dir, ignore_errors=True)
    ep_dir.mkdir(parents=True, exist_ok=True)
    file, start, end = require_original_mcap(selected.package)
    target_name = f"episode-{index:06d}.mcap"
    target = ep_dir / target_name
    document = selection_document(selected)
    out_files = []
    for entry in selected.package.manifest.files:
        if entry.path == "hc/source_frames.parquet":
            sidecar = f"episode-{index:06d}-source-frames.parquet"
            with selected.package.file(entry.path) as local_mapping:
                shutil.copyfile(local_mapping, ep_dir / sidecar)
            document["annotation_frame_mapping"] = sidecar
            out_files.append({"path": sidecar, "size": entry.size, "sha256": entry.sha256})
    with TemporaryDirectory(dir=ep_dir) as temp:
        local = Path(temp) / "source.mcap"
        copy_original(storage, file, local, checkpoint)
        validate_original_mcap(local)
        slice_original(
            local,
            target,
            start_ns=start,
            end_ns=end,
            annotation=document,
            checkpoint=checkpoint,
        )
    with target.open("rb") as stream:
        target_sha = hashlib.file_digest(stream, "sha256").hexdigest()
    out_files.append({"path": target_name, "size": target.stat().st_size, "sha256": target_sha})
    member = {
        "data": selected.package.receipt.data.model_dump(mode="json"),
        "path": target_name,
        "topic_policy": "original_topics_schemas_and_message_bytes",
    }
    write_episode_checkpoint(
        done_path,
        {"data_version_id": vid, "member": member, "files": out_files},
    )
    touch_workspace_heartbeat(shard_dir.parent.parent)
    return member, out_files


def _slice_one_legacy_mcap_subprocess(spec: dict):
    storage, cache = get_subprocess_runtime(spec["storage_spec"])
    selected = deserialize_collection_source(spec["source"], storage, cache)
    return _slice_one_legacy_mcap(
        spec["index"], selected, Path(spec["shard_dir"]), storage, lambda: None
    )


def prebuild_legacy_mcap_episodes(selections, indices, *, storage, work_dir, checkpoint=lambda: None):
    shard_dir = Path(work_dir) / "shards" / "legacy_mcap"
    shard_dir.mkdir(parents=True, exist_ok=True)
    items = [(i, selections[i]) for i in indices]
    storage_spec = extract_storage_spec(storage)
    proc_items = (
        [
            {
                "index": i,
                "source": serialize_collection_source(sel),
                "shard_dir": str(shard_dir),
                "storage_spec": storage_spec,
            }
            for i, sel in items
        ]
        if storage_spec is not None
        else None
    )
    run_adaptive_map(
        items,
        thread_fn=lambda pair: _slice_one_legacy_mcap(pair[0], pair[1], shard_dir, storage, checkpoint),
        process_fn=_slice_one_legacy_mcap_subprocess if proc_items is not None else None,
        process_items=proc_items,
        cpu_bound=True,
        checkpoint=checkpoint,
        thread_name_prefix="legacy-mcap",
    )


def write_mcap_collection(root, selections, *, storage, checkpoint=lambda: None, work_dir=None):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=False)
    with TemporaryDirectory(dir=root.parent) as temp:
        shard_dir = (
            Path(work_dir) / "shards" / "legacy_mcap"
            if work_dir is not None
            else Path(temp) / "shards"
        )
        shard_dir.mkdir(parents=True, exist_ok=True)
        items = list(enumerate(selections))
        storage_spec = extract_storage_spec(storage)
        proc_items = (
            [
                {
                    "index": i,
                    "source": serialize_collection_source(sel),
                    "shard_dir": str(shard_dir),
                    "storage_spec": storage_spec,
                }
                for i, sel in items
            ]
            if storage_spec is not None
            else None
        )
        built = run_adaptive_map(
            items,
            thread_fn=lambda pair: _slice_one_legacy_mcap(
                pair[0], pair[1], shard_dir, storage, checkpoint
            ),
            process_fn=_slice_one_legacy_mcap_subprocess if proc_items is not None else None,
            process_items=proc_items,
            cpu_bound=True,
            checkpoint=checkpoint,
            thread_name_prefix="legacy-mcap",
        )
        members = []
        known_hashes = {}
        for idx, (member, out_files) in enumerate(built):
            ep_dir = shard_dir / f"ep-{idx:06d}"
            for f in out_files:
                (ep_dir / f["path"]).rename(root / f["path"])
                known_hashes[f["path"]] = f["sha256"]
            (shard_dir / f"ep-{idx:06d}.done.json").unlink(missing_ok=True)
            shutil.rmtree(ep_dir, ignore_errors=True)
            members.append(member)
        return inventory(root, members, "hc-mcap-collection/1", known_hashes=known_hashes)
