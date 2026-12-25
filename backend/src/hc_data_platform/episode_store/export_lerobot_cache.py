"""Durable per-episode LeRobot view cache enabling shard parallelism and resume."""

from __future__ import annotations

import json
import shutil
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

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
from .models import FileEntry, digest


def _view_cache_key(selection, modalities: str, processor: str, clean_dataset: bool) -> str:
    ann = selection.annotation_file
    return digest(
        {
            "data_version_id": selection.package.receipt.data.data_version_id,
            "manifest_sha256": selection.package.receipt.manifest_sha256,
            "modalities": modalities,
            "processor": processor,
            "clean_dataset": bool(clean_dataset),
            "annotation_sha256": ann.file.content_sha256 if ann is not None else None,
            "track": selection.track.model_dump(mode="json") if selection.track is not None else None,
            "approved_exclusions": [list(s) for s in getattr(selection, "approved_exclusions", ())],
        }
    )


def _materialize_view_snapshot(view, dst_dir: Path) -> dict:
    """Copy a live SelectedView directory + metadata into a durable shard slot."""
    dst_dir.mkdir(parents=True, exist_ok=True)
    files = []
    if hasattr(view, "root") and Path(view.root).is_dir():
        for src in sorted(Path(view.root).rglob("*")):
            if not src.is_file():
                continue
            rel = src.relative_to(view.root).as_posix()
            target = dst_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, target)
            files.append({"path": rel, "size": target.stat().st_size})
    ann = getattr(view, "annotation", None)
    return {
        "files": files,
        "frames": getattr(view, "frames", None),
        "segments": getattr(view, "segments", None),
        "operations": getattr(view, "operations", None),
        "selection": getattr(view, "selection", None),
        "has_annotation": ann is not None,
        "annotation": (
            {
                "subtasks": ann.subtasks.model_dump(mode="json"),
                "review": ann.review.model_dump(mode="json"),
            }
            if ann is not None
            else None
        ),
    }


class _CachedView:
    def __init__(self, root: Path, parent, meta: dict):
        self.root = root
        self.parent = parent
        self.frames = meta.get("frames")
        self.segments = meta.get("segments")
        self.operations = meta.get("operations")
        self.selection = meta.get("selection")
        entries = {e.path: e for e in parent.manifest.files}
        for item in meta.get("files", []):
            rel = item["path"]
            path = root / rel
            if path.is_file():
                from hc_data_platform.data_formats.depth_evidence import file_hash

                entries[rel] = FileEntry(
                    path=rel,
                    size=path.stat().st_size,
                    sha256=file_hash(path),
                    media_type="application/octet-stream",
                )
        self.manifest = SimpleNamespace(files=tuple(entries.values()))
        if meta.get("has_annotation") and meta.get("annotation") is not None:
            from hc_data_platform.annotation.subtasks import FrozenSubtasks

            from .annotated_delivery import ReviewReference

            ann = meta["annotation"]
            self.annotation = SimpleNamespace(
                subtasks=FrozenSubtasks.model_validate(ann["subtasks"]),
                review=ReviewReference.model_validate(ann["review"]),
            )

    @contextmanager
    def file(self, relative: str):
        path = self.root / relative
        if path.is_file():
            yield path
        else:
            with self.parent.file(relative) as original:
                yield original

    def document(self, relative: str):
        with self.file(relative) as path:
            return json.loads(path.read_bytes())


def _build_one_cached_view(
    selection,
    cache_dir: Path,
    checkpoint,
    modalities: str,
    processor: str,
    clean_dataset: bool,
) -> Path:
    from .internal.collection_export_member import collection_views

    key = _view_cache_key(selection, modalities, processor, clean_dataset)
    slot_dir = cache_dir / f"view-{key[:24]}"
    done_path = cache_dir / f"view-{key[:24]}.done.json"
    if read_episode_checkpoint(done_path, slot_dir, cleanup_dir=slot_dir) is not None:
        return slot_dir

    shutil.rmtree(slot_dir, ignore_errors=True)
    slot_dir.mkdir(parents=True, exist_ok=True)
    view_meta = []
    try:
        view_kwargs = {"clean_dataset": True} if clean_dataset else {}
        with collection_views(
            selection, cache_dir, checkpoint, modalities, processor, **view_kwargs
        ) as views:
            for vidx, view in enumerate(views):
                if not hasattr(view, "root"):
                    # Unmodified package view (zero transcode); skip staging.
                    return Path()
                sub_dir = slot_dir / f"v-{vidx:03d}"
                meta = _materialize_view_snapshot(view, sub_dir)
                meta["sub_dir"] = f"v-{vidx:03d}"
                meta["files"] = [
                    {**f, "path": f"v-{vidx:03d}/{f['path']}"} for f in meta["files"]
                ]
                view_meta.append(meta)
        all_files = [f for m in view_meta for f in m["files"]]
        write_episode_checkpoint(
            done_path,
            {"key": key, "views": view_meta, "files": all_files},
        )
        touch_workspace_heartbeat(cache_dir.parent.parent)
        return slot_dir
    except BaseException:
        shutil.rmtree(slot_dir, ignore_errors=True)
        done_path.unlink(missing_ok=True)
        raise


def _build_one_cached_view_subprocess(spec: dict) -> str:
    storage, cache = get_subprocess_runtime(spec["storage_spec"])
    selection = deserialize_collection_source(spec["source"], storage, cache)
    result = _build_one_cached_view(
        selection,
        Path(spec["cache_dir"]),
        lambda: None,
        spec["modalities"],
        spec["processor"],
        bool(spec["clean_dataset"]),
    )
    return str(result)


@contextmanager
def open_cached_or_live_views(
    selection,
    parent_directory: Path,
    checkpoint,
    modalities: str,
    processor: str,
    *,
    clean_dataset: bool = False,
    cache_dir: Path | None = None,
    views_fn=None,
):
    if cache_dir is not None:
        key = _view_cache_key(selection, modalities, processor, clean_dataset)
        slot_dir = cache_dir / f"view-{key[:24]}"
        done_path = cache_dir / f"view-{key[:24]}.done.json"
        cached = read_episode_checkpoint(done_path, slot_dir, cleanup_dir=slot_dir)
        if cached is not None and cached.get("key") == key:
            yield [
                _CachedView(slot_dir / m["sub_dir"], selection.package, m)
                for m in cached.get("views", [])
            ]
            return
    if views_fn is None:
        from .internal.collection_export_member import collection_views as views_fn
    view_kwargs = {"clean_dataset": True} if clean_dataset else {}
    with views_fn(
        selection, parent_directory, checkpoint, modalities, processor, **view_kwargs
    ) as views:
        yield views


def prebuild_lerobot_episodes(
    selections,
    indices,
    *,
    storage,
    work_dir: Path,
    modalities: str,
    processor_version: str | None = None,
    clean_dataset: bool = True,
    checkpoint=lambda: None,
):
    from .exports.normalized_lerobot import PROCESSOR as SELECTED_PROCESSOR

    cache_dir = Path(work_dir) / "shards" / "lerobot"
    cache_dir.mkdir(parents=True, exist_ok=True)
    processor = processor_version or SELECTED_PROCESSOR
    items = [selections[i] for i in indices]
    storage_spec = extract_storage_spec(storage)
    proc_items = (
        [
            {
                "source": serialize_collection_source(sel),
                "cache_dir": str(cache_dir),
                "storage_spec": storage_spec,
                "modalities": modalities,
                "processor": processor,
                "clean_dataset": bool(clean_dataset),
            }
            for sel in items
        ]
        if storage_spec is not None
        else None
    )
    run_adaptive_map(
        items,
        thread_fn=lambda sel: _build_one_cached_view(
            sel, cache_dir, checkpoint, modalities, processor, clean_dataset
        ),
        process_fn=_build_one_cached_view_subprocess if proc_items is not None else None,
        process_items=proc_items,
        cpu_bound=True,
        checkpoint=checkpoint,
        thread_name_prefix="lr-shard",
    )
