"""Reassemble immutable independent Episodes without encoding their media again.

This is an export writer, not a primary-store commit or an authorization boundary.
Callers must freeze authorized package/revision selections and queue the work.
"""

import copy
import hashlib
import json
import queue
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from contextvars import copy_context
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from hc_data_platform.data_formats.depth_evidence import file_hash
from hc_data_platform.data_formats.lerobot_format import make_task_table
from hc_data_platform.data_formats.lerobot_layout import DATA_PATH, EPISODES_PATH, VIDEO_PATH

from .annotated_delivery import write_annotated_delivery
from .capture.frame_policy import describe_frame_policy
from .exports.collection_metadata import NORMALIZED_PROCESSOR, normalize_capture_metadata
from .exports.normalized_lerobot import LEGACY_PROCESSOR as LEGACY_SELECTED_PROCESSOR
from .exports.normalized_lerobot import PREVIOUS_PROCESSOR as PREVIOUS_SELECTED_PROCESSOR
from .exports.normalized_lerobot import PROCESSOR as SELECTED_PROCESSOR
from .exports.outcome import selection_outcome
from .models import FileEntry, canonical, digest
from .scope import assert_scope
from .writer import Moments, write_json

PROCESSOR = "hc-lerobot-collection/1"
DATA_TEMPLATE = "data/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet"
ANNOTATION_FEATURES = {
    "subtask_index": {"dtype": "int64", "shape": [1], "names": None},
    "hc.annotation.excluded": {"dtype": "bool", "shape": [1], "names": None},
}
DIAGNOSTIC_FEATURES = frozenset({
    "observation.recording_time",
    "observation.source_age",
    "observation.source_available",
    "observation.source_time",
    "observation.source_valid",
})


def describe_export_transforms(
    *,
    strip_hc_columns: bool = False,
    strip_diagnostic_columns: bool = False,
    clean_dataset: bool = False,
    cast_float64_to_float32: bool = False,
    compact_invalid: bool = True,
) -> dict[str, object]:
    """Build an explicit summary of data transforms applied during collection export."""
    effective_strip_hc = bool(strip_hc_columns or clean_dataset)
    effective_strip_diag = bool(strip_diagnostic_columns or clean_dataset)
    return {
        "clean_dataset": bool(clean_dataset),
        "strip_hc_columns": effective_strip_hc,
        "strip_diagnostic_columns": effective_strip_diag,
        "float_downcast": "float64->float32" if cast_float64_to_float32 else None,
        "float_downcast_safe": False if cast_float64_to_float32 else None,
        "frame_policy": describe_frame_policy(compact_invalid=compact_invalid),
    }


def _cast_float64_type(arrow_type):
    if pa.types.is_float64(arrow_type):
        return pa.float32()
    if pa.types.is_fixed_size_list(arrow_type) and pa.types.is_float64(arrow_type.value_type):
        return pa.list_(pa.float32(), arrow_type.list_size)
    if pa.types.is_list(arrow_type) and pa.types.is_float64(arrow_type.value_type):
        return pa.list_(pa.float32())
    if pa.types.is_large_list(arrow_type) and pa.types.is_float64(arrow_type.value_type):
        return pa.large_list(pa.float32())
    return arrow_type


def _cast_table_float64_to_float32(table, target_schema):
    columns = []
    changed = False
    for field in target_schema:
        col = table[field.name]
        if col.type != field.type:
            col = pc.cast(col, field.type, safe=False)
            changed = True
        columns.append(col)
    return pa.table(columns, schema=target_schema) if changed else table


class CollectionIncompatible(ValueError):
    def __init__(self, field):
        self.field = field
        super().__init__(f"collection members have incompatible {field}; no implicit conversion")


@dataclass(frozen=True)
class CollectionSource:
    package: object
    annotation_file: object = None
    track: object = None
    review_document: object = None
    camera_calibration: object = None

    def __post_init__(self):
        if (self.annotation_file is None) != (self.track is None):
            raise ValueError("annotation collection selection needs a revision and explicit track")
        if self.annotation_file is None and self.review_document is not None:
            raise ValueError("a review cannot be selected without its annotation revision")


@dataclass(frozen=True)
class CollectionMetadata:
    info: dict
    processor_version: str
    normalization: dict | None


class LocalDerivative:
    def __init__(self, root, parent, manifest):
        self.root, self.receipt, self.annotation = root, parent.receipt, manifest
        path = root / "hc/delivery_manifest.json"
        self.manifest = SimpleNamespace(
            files=(
                *manifest.files,
                FileEntry(
                    path="hc/delivery_manifest.json",
                    size=path.stat().st_size,
                    sha256=file_hash(path),
                    media_type="application/json",
                ),
            )
        )
        self.entries = {entry.path: entry for entry in self.manifest.files}
        if manifest.exclusion_policy == "drop_invalid_and_excluded_frames":
            self.frames = [
                (row["source_timestamp_ns"], {"parent_frame_index": row["source_frame_index"]})
                for row in pq.read_table(root / "hc/annotation_source_frames.parquet").to_pylist()
            ]

    @contextmanager
    def file(self, relative):
        entry = self.entries[relative]
        path = self.root / relative
        if path.stat().st_size != entry.size or file_hash(path) != entry.sha256:
            raise ValueError("selected annotation artifact differs from its frozen inventory")
        yield path

    def document(self, relative):
        with self.file(relative) as path:
            return json.loads(path.read_bytes())


@contextmanager
def prepared(selection, parent_directory, checkpoint, *, compact_invalid=False):
    if selection.annotation_file is None:
        yield selection.package
        return
    with TemporaryDirectory(prefix="collection-annotation-", dir=parent_directory) as temporary:
        root = Path(temporary) / "episode"
        manifest, _ = write_annotated_delivery(
            root,
            selection.package,
            selection.annotation_file,
            selection.track,
            checkpoint=checkpoint,
            review_document=selection.review_document,
            compact_invalid=compact_invalid,
        )
        yield LocalDerivative(root, selection.package, manifest)


def selected_info(
    package,
    modalities,
    *,
    preserve_committed=False,
    strip_hc_columns=False,
    strip_diagnostic_columns=False,
    cast_float64_to_float32=False,
):
    info = copy.deepcopy(package.document("meta/info.json"))
    if info["codebase_version"] != "v3.0" or info["total_episodes"] != 1:
        raise CollectionIncompatible("independent LeRobot v3 package layout")
    depth = {
        key for key, value in info["features"].items() if value.get("info", {}).get("is_depth_map")
    }
    excluded = depth if modalities == "rgb" else set()
    # HC columns for excluded streams cannot masquerade as selected modalities.
    excluded_columns = {
        key
        for key in info["features"]
        if key in excluded
        or any(key.startswith("hc.") and key.endswith("." + d) for d in excluded)
        or (strip_hc_columns and key.startswith("hc."))
        or (strip_diagnostic_columns and key in DIAGNOSTIC_FEATURES)
    }
    declaration = info.get("hc.capture_contract", {}).get("features")
    if declaration and not preserve_committed:
        bookkeeping = {"index", "frame_index", "episode_index", "task_index", "timestamp",
                       "hc.timestamp_ns", "hc.sample_valid", "hc.action_source_origins",
                       "subtask_index", "hc.annotation.excluded"}
        allowed = set(declaration) | bookkeeping
        for key in info["features"]:
            if key.startswith("hc.") and any(key.endswith("." + name) for name in declaration):
                allowed.add(key)
        excluded_columns.update(set(info["features"]) - allowed)
    for key in excluded_columns:
        del info["features"][key]
    if cast_float64_to_float32:
        for spec in info["features"].values():
            if spec.get("dtype") == "float64":
                spec["dtype"] = "float32"
    for key in ("hc.feature_mapping", "hc.structured_features", "hc.source_shapes"):
        info[key] = {
            k: v
            for k, v in info.get(key, {}).items()
            if (v if key == "hc.feature_mapping" else k) not in excluded
        }
    return info, depth, excluded_columns


def contract(info):
    fields = (
        "fps",
        "features",
        "robot_type",
        "hc.feature_mapping",
        "hc.structured_features",
        "hc.source_shapes",
        "hc.training_policy",
        "hc.capture_contract",
        "hc.capture_presence",
    )
    result = {key: copy.deepcopy(info.get(key)) for key in fields}
    # JSON may spell the same frequency as 30 or 30.0 across ingress writers.
    # Equality and the frozen contract digest must use the same representation.
    result["fps"] = float(result["fps"])
    for feature in result["features"].values():
        feature.get("info", {}).pop("hc.stats_valid_pixels", None)
        feature.get("info", {}).pop("hc.stats_status", None)
        if "video.fps" in feature.get("info", {}):
            feature["info"]["video.fps"] = float(feature["info"]["video.fps"])
    return result


def differing_field(left, right, path):
    if isinstance(left, dict) and isinstance(right, dict):
        for key in sorted(left.keys() | right.keys()):
            current = f"{path}.{key}" if path else key
            if key not in left or key not in right:
                return current
            if left[key] != right[key]:
                return differing_field(left[key], right[key], current)
    return path


def _preflight_details(
    selections,
    modalities,
    *,
    processor_version=None,
    preserve_committed=False,
    strip_hc_columns=False,
    strip_diagnostic_columns=False,
    cast_float64_to_float32=False,
    preselected=None,
):
    if modalities not in {"rgb", "rgbd"} or not 1 <= len(selections) <= 10000:
        raise ValueError("collection requires 1..10000 Episodes and explicit rgb/rgbd selection")
    sources = sorted(selections, key=lambda s: s.package.receipt.data.data_version_id)
    data = [s.package.receipt.data for s in sources]
    if len({d.identity.scope for d in data}) != 1:
        raise PermissionError("collection must stay in one tenant/project/region")
    if len({d.identity.key for d in data}) != len(data):
        raise ValueError("select at most one version of each Episode")
    if processor_version not in {None, PROCESSOR, NORMALIZED_PROCESSOR, SELECTED_PROCESSOR, PREVIOUS_SELECTED_PROCESSOR, LEGACY_SELECTED_PROCESSOR}:
        raise ValueError("unsupported collection processor")
    for selection in sources:
        assert_scope(selection.package.receipt.data.identity)
    preselected = preselected or {}
    selected = [
        preselected[id(s.package)]
        if id(s.package) in preselected
        else selected_info(s.package, modalities, preserve_committed=preserve_committed, strip_hc_columns=strip_hc_columns, strip_diagnostic_columns=strip_diagnostic_columns, cast_float64_to_float32=cast_float64_to_float32)
        for s in sources
    ]
    infos = [item[0] for item in selected]
    selected_capture = all(info.get("hc.capture_contract", {}).get("algorithm") == "capture-structure/v3" for info in infos)
    if processor_version == LEGACY_SELECTED_PROCESSOR and not selected_capture:
        raise CollectionIncompatible("normalized capture contract")
    if processor_version is None and (not preserve_committed or any(s.annotation_file is not None for s in sources)):
        needs_selection = selected_capture or any(s.annotation_file is not None for s in sources)
        if not needs_selection:
            for source in sources:
                with source.package.file(DATA_PATH) as path:
                    schema = pq.read_schema(path)
                    columns = [name for name in ("hc.sample_valid", "hc.annotation.excluded") if name in schema.names]
                    if columns:
                        from .capture.frame_policy import usable_row
                        needs_selection |= any(not usable_row(row) for row in pq.read_table(path, columns=columns).to_pylist())
        if needs_selection:
            processor_version = SELECTED_PROCESSOR
    normalization = None
    if processor_version == NORMALIZED_PROCESSOR or (
        processor_version in {SELECTED_PROCESSOR, PREVIOUS_SELECTED_PROCESSOR, LEGACY_SELECTED_PROCESSOR} and selected_capture
    ) or (
        processor_version is None
        and len(infos) > 1
        and (first_contract := contract(infos[0])) is not None
        and any(contract(info) != first_contract for info in infos[1:])
    ):
        normalization = normalize_capture_metadata(sources, infos)
        if processor_version == NORMALIZED_PROCESSOR and normalization is None:
            raise CollectionIncompatible("metadata normalization evidence")
    processor_version = processor_version or (NORMALIZED_PROCESSOR if normalization else PROCESSOR)
    baseline, profiles, tasks = None, None, set()
    for selection, (info, depth, _) in zip(sources, selected, strict=True):
        current = contract(info)
        package = selection.package
        if baseline is None:
            baseline = current
        for field, value in current.items():
            if value != baseline[field]:
                raise CollectionIncompatible(differing_field(baseline[field], value, field))
        evidence = package.document("hc/modalities.json").get("depth", {})
        if set(evidence) != depth:
            raise CollectionIncompatible("depth evidence inventory")
        selected_profiles = {
            feature: package.document(item["evidence_path"] + "/profile.json")
            for feature, item in evidence.items()
            if modalities == "rgbd"
        }
        if profiles is None:
            profiles = selected_profiles
        if selected_profiles != profiles:
            raise CollectionIncompatible(
                differing_field(profiles, selected_profiles, "depth_profile")
            )
        with package.file("meta/tasks.parquet") as path:
            rows = pq.read_table(path).to_pylist()
        if not rows or len({row["task_index"] for row in rows}) != len(rows):
            raise CollectionIncompatible("task table")
        tasks.update(row["task"] for row in rows)
    selected_by_source = {id(s): sel for s, sel in zip(sources, selected, strict=True)}
    return sources, sorted(tasks), CollectionMetadata(infos[0], processor_version, normalization), selected_by_source


def preflight(
    selections,
    modalities,
    *,
    processor_version=None,
    preserve_committed=False,
    strip_hc_columns=False,
    strip_diagnostic_columns=False,
    cast_float64_to_float32=False,
    preselected=None,
):
    sources, tasks, metadata, _ = _preflight_details(
        selections,
        modalities,
        processor_version=processor_version,
        preserve_committed=preserve_committed,
        strip_hc_columns=strip_hc_columns,
        strip_diagnostic_columns=strip_diagnostic_columns,
        cast_float64_to_float32=cast_float64_to_float32,
        preselected=preselected,
    )
    return sources, tasks, metadata


def copy_member(root, view, entry, relative, checkpoint):
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    checksum = hashlib.sha256()
    written = 0
    with view.file(entry.path) as origin, origin.open("rb") as source, target.open("xb") as output:
        for block in iter(lambda: source.read(1024**2), b""):
            checkpoint()
            written += len(block)
            checksum.update(block)
            output.write(block)
    if written != entry.size or checksum.hexdigest() != entry.sha256:
        raise ValueError("copied collection member differs from its frozen inventory")


def pooled_stats(items):
    """Pool moments by actual samples; depth excludes invalid pixels, count stays frames."""
    weight = sum(w for _, w in items)
    if weight <= 0:
        raise ValueError("cannot pool empty media statistics")
    mean = sum(np.asarray(s["mean"]) * w for s, w in items) / weight
    variance = (
        sum((np.square(s["std"]) + np.square(np.asarray(s["mean"]) - mean)) * w for s, w in items)
        / weight
    )
    return {
        "count": [sum(s["count"][0] for s, _ in items)],
        "min": np.minimum.reduce([s["min"] for s, _ in items]).tolist(),
        "max": np.maximum.reduce([s["max"] for s, _ in items]).tolist(),
        "mean": mean.tolist(),
        "std": np.sqrt(np.maximum(variance, 0)).tolist(),
    }


def write_collection(
    root,
    selections,
    *,
    modalities,
    checkpoint=lambda: None,
    processor_version=None,
    preserve_committed=False,
    strip_hc_columns=False,
    strip_diagnostic_columns=False,
    clean_dataset=False,
    cast_float64_to_float32=False,
):
    """Rebuild indexes, task/subtask tables, metadata, moments and media offsets.

    Selected views compact media and preserve parent frame mappings before
    collection assembly. Legacy frozen plans retain their original behavior.
    """
    if clean_dataset:
        strip_hc_columns = True
        strip_diagnostic_columns = True
    sources, tasks, metadata, selected_by_source = _preflight_details(
        selections,
        modalities,
        processor_version=processor_version,
        preserve_committed=preserve_committed,
        strip_hc_columns=strip_hc_columns,
        strip_diagnostic_columns=strip_diagnostic_columns,
        cast_float64_to_float32=cast_float64_to_float32,
    )
    root = Path(root)
    root.mkdir(parents=True, exist_ok=False)
    info = metadata.info
    annotated = any(s.annotation_file is not None for s in sources)
    if annotated:
        info["features"].update(
            {k: v for k, v in ANNOTATION_FEATURES.items() if not (strip_hc_columns and k.startswith("hc."))}
        )
    numeric = {
        k: Moments() for k, v in info["features"].items() if v["dtype"] not in {"video", "string"}
    }
    videos = {k: [] for k, v in info["features"].items() if v["dtype"] == "video"}
    episodes, members, subtask_rows = [], [], []
    offset = subtask_offset = 0
    mapping_schema = pa.schema(
        [
            ("index", pa.int64()),
            ("episode_index", pa.int64()),
            ("frame_index", pa.int64()),
            ("parent_data_version_id", pa.string()),
            ("parent_frame_index", pa.int64()),
            ("parent_timestamp_ns", pa.int64()),
        ]
    )
    if not clean_dataset:
        (root / "hc").mkdir()
        if metadata.normalization is not None:
            info["hc.metadata_normalization"] = "hc/metadata_normalization.json"
            write_json(root, info["hc.metadata_normalization"], metadata.normalization)
    with (
        nullcontext(None)
        if clean_dataset
        else pq.ParquetWriter(root / "hc/collection_frames.parquet", mapping_schema)
    ) as mapping:
        if metadata.processor_version in {SELECTED_PROCESSOR, PREVIOUS_SELECTED_PROCESSOR, LEGACY_SELECTED_PROCESSOR}:
            from .normalized_export import frame_selection
            selected_tasks = set()
            for source in sources:
                if uses_selected_views(source, metadata.processor_version):
                    selected_tasks.update(row["task"] for row in frame_selection(
                        source, split_annotations=metadata.processor_version == SELECTED_PROCESSOR
                    ).values())
                else:
                    with source.package.file("meta/tasks.parquet") as path:
                        selected_tasks.update(row["task"] for row in pq.read_table(path).to_pylist())
            tasks = sorted(selected_tasks)
        def append_view(selection, view, source_selected):
            nonlocal offset, subtask_offset
            index = len(members)
            member, episode, segments = write_member(
                root,
                index,
                offset,
                subtask_offset,
                selection,
                view,
                modalities,
                tasks,
                info,
                numeric,
                videos,
                mapping,
                annotated,
                checkpoint,
                preserve_committed,
                strip_hc_columns,
                strip_diagnostic_columns=strip_diagnostic_columns,
                clean_dataset=clean_dataset,
                cast_float64_to_float32=cast_float64_to_float32,
                source_selected=source_selected,
            )
            calibration_path = f"hc/episodes/{index:06d}/hc/camera_calibration.json"
            if not clean_dataset and selection.camera_calibration is not None:
                write_json(root, calibration_path, selection.camera_calibration.model_dump(mode="json"))
                member["camera_calibration"] = calibration_path
            else:
                member["camera_calibration"] = None
            members.append(member)
            episodes.append(episode)
            subtask_rows.extend(segments)
            offset += episode["length"]
            subtask_offset += len(segments)

        workers = min(4, len(sources))
        if workers <= 1:
            for selection in sources:
                checkpoint()
                source_selected = selected_by_source[id(selection)]
                with collection_views(selection, root.parent, checkpoint, modalities, metadata.processor_version) as views:
                    for view in views:
                        append_view(selection, view, source_selected)
        else:
            abort = threading.Event()
            slots = {}
            next_submit = 0

            def produce_views(sel, q: queue.Queue):
                try:
                    with collection_views(sel, root.parent, checkpoint, modalities, metadata.processor_version) as views:
                        for view in views:
                            if abort.is_set():
                                return
                            done = threading.Event()
                            q.put((True, view, done))
                            while not done.wait(timeout=0.05):
                                if abort.is_set():
                                    return
                    q.put((False, None, None))
                except BaseException as exc:
                    q.put((None, exc, None))

            with ThreadPoolExecutor(max_workers=workers) as pool:
                try:
                    for idx, selection in enumerate(sources):
                        checkpoint()
                        while next_submit < len(sources) and next_submit < idx + workers:
                            q = queue.Queue()
                            fut = pool.submit(copy_context().run, produce_views, sources[next_submit], q)
                            slots[next_submit] = (q, fut)
                            next_submit += 1
                        q, fut = slots.pop(idx)
                        source_selected = selected_by_source[id(selection)]
                        while True:
                            kind, payload, done = q.get()
                            if kind is False:
                                fut.result()
                                break
                            if kind is None:
                                raise payload
                            try:
                                append_view(selection, payload, source_selected)
                            finally:
                                done.set()
                finally:
                    abort.set()
                    for _, fut in slots.values():
                        try:
                            fut.result()
                        except BaseException:
                            pass
    if not offset:
        raise ValueError("LEROBOT_NO_SELECTED_FRAMES")
    statistics = {key: moments.document() for key, moments in numeric.items() if moments.count}
    for key, items in videos.items():
        if items:
            statistics[key] = pooled_stats(items)
            statistics[key]["count"] = [offset]
        if info["features"][key].get("info", {}).get("is_depth_map"):
            if clean_dataset:
                info["features"][key]["info"].pop("hc.stats_valid_pixels", None)
                info["features"][key]["info"].pop("hc.stats_status", None)
            else:
                info["features"][key]["info"]["hc.stats_valid_pixels"] = sum(w for _, w in items)
                if items:
                    info["features"][key]["info"].pop("hc.stats_status", None)
                else:
                    info["features"][key]["info"]["hc.stats_status"] = "NO_VALID_PIXELS"
    info.update(
        {
            "total_episodes": len(episodes),
            "total_frames": offset,
            "total_tasks": len(tasks),
            "splits": {"train": f"0:{len(episodes)}"},
            "data_path": DATA_TEMPLATE,
            "video_path": VIDEO_PATH if videos else None,
            **(
                {}
                if strip_hc_columns
                else {
                    "hc.package_version": metadata.processor_version,
                    "hc.collection": "hc/collection.json",
                    "hc.camera_calibration": "meta/camera_calibration.json",
                }
            ),
        }
    )
    if strip_hc_columns:
        for hc_key in [k for k in info if k.startswith("hc.")]:
            info.pop(hc_key, None)
    if not clean_dataset:
        write_json(
            root,
            "meta/camera_calibration.json",
            {
                "format": "hc-collection-camera-calibration/1",
                "episodes": [
                    {
                        "episode_index": index,
                        "path": member["camera_calibration"],
                        "status": "CONFIGURED" if member["camera_calibration"] else "UNCONFIGURED",
                    }
                    for index, member in enumerate(members)
                ],
                "scope": "static parameters; not per-frame observations",
            },
        )
    (root / EPISODES_PATH).parent.mkdir(parents=True, exist_ok=True)
    # Arrow otherwise infers only the first row's keys, losing later measured
    # statistics when the first Episode has no valid depth. Null means absent.
    columns = dict.fromkeys(key for episode in episodes for key in episode)
    pq.write_table(
        pa.Table.from_pylist([{key: episode.get(key) for key in columns} for episode in episodes]),
        root / EPISODES_PATH,
    )
    pq.write_table(make_task_table(tasks), root / "meta/tasks.parquet")
    if subtask_rows and not clean_dataset:
        (root / "hc/subtasks.jsonl").write_bytes(
            b"".join(canonical(r) + b"\n" for r in subtask_rows)
        )
    documents = {
        "meta/info.json": info,
        "meta/stats.json": statistics,
    }
    export_transforms = describe_export_transforms(
        strip_hc_columns=strip_hc_columns,
        strip_diagnostic_columns=strip_diagnostic_columns,
        clean_dataset=clean_dataset,
        cast_float64_to_float32=cast_float64_to_float32,
        compact_invalid=metadata.processor_version != LEGACY_SELECTED_PROCESSOR,
    )
    if not clean_dataset:
        documents["hc/collection.json"] = {
            "format": metadata.processor_version,
            "members": members,
            "modalities": modalities,
            "is_reassembled_collection": True,
            "source_frames": "hc/collection_frames.parquet",
            "subtask_index_scope": "collection" if annotated else None,
            "media_policy": "committed_frame_selection" if metadata.processor_version in {SELECTED_PROCESSOR, PREVIOUS_SELECTED_PROCESSOR, LEGACY_SELECTED_PROCESSOR} else "verified_byte_copy",
            "transcoded": any(op["transcoded"] for member in members for op in member.get("media_operations", [])),
            "requantized": False,
            "model_depth_training_support": "NOT_VALIDATED",
            "export_transforms": export_transforms,
        }
    for path, document in documents.items():
        write_json(root, path, document)
    manifest = {
        "format": metadata.processor_version,
        "reader_version": "lerobot/0.6.1",
        "modalities": modalities,
        "members": members,
        "total_frames": offset,
        "export_transforms": export_transforms,
        "files": [
            FileEntry(
                path=p.relative_to(root).as_posix(),
                size=p.stat().st_size,
                sha256=file_hash(p),
                media_type="application/octet-stream",
            ).model_dump(mode="json")
            for p in sorted(root.rglob("*"))
            if p.is_file()
        ],
    }
    if not clean_dataset:
        write_json(root, "hc/collection_manifest.json", manifest)
    return manifest, digest(manifest)


def uses_selected_views(selection, processor):
    if processor not in {SELECTED_PROCESSOR, PREVIOUS_SELECTED_PROCESSOR, LEGACY_SELECTED_PROCESSOR}:
        return False
    return (
        (processor == SELECTED_PROCESSOR and bool(selection.track and selection.track.annotation_ids))
        or processor == LEGACY_SELECTED_PROCESSOR
        or selection.annotation_file is None
        or selection.package.document("meta/info.json").get("hc.capture_contract", {}).get("algorithm") == "capture-structure/v3"
    )


@contextmanager
def collection_views(selection, parent, checkpoint, modalities, processor):
    if uses_selected_views(selection, processor):
        from .exports.normalized_lerobot import views
        yield views(selection, parent, checkpoint, modalities,
                    compact_invalid=processor != LEGACY_SELECTED_PROCESSOR,
                    split_annotations=processor == SELECTED_PROCESSOR)
    else:
        with prepared(selection, parent, checkpoint, compact_invalid=processor in {SELECTED_PROCESSOR, PREVIOUS_SELECTED_PROCESSOR}) as view:
            yield (view,)


def write_member(
    root,
    index,
    offset,
    subtask_offset,
    selection,
    view,
    modalities,
    tasks,
    info,
    numeric,
    videos,
    mapping,
    annotated,
    checkpoint,
    preserve_committed,
    strip_hc_columns=False,
    *,
    strip_diagnostic_columns=False,
    clean_dataset=False,
    cast_float64_to_float32=False,
    source_selected=None,
):
    parent = selection.package
    data = parent.receipt.data
    source_info, depth, excluded_columns = (
        source_selected
        if source_selected is not None
        else selected_info(
            parent,
            modalities,
            preserve_committed=preserve_committed,
            strip_hc_columns=strip_hc_columns,
            strip_diagnostic_columns=strip_diagnostic_columns,
            cast_float64_to_float32=cast_float64_to_float32,
        )
    )
    excluded = depth if modalities == "rgb" else set()
    attachment = f"hc/episodes/{index:06d}"
    local_info = view.document("meta/info.json")
    depth_paths = view.document("hc/modalities.json").get("depth", {})
    members = {e.path: e for e in view.manifest.files}
    if not clean_dataset:
        for entry in view.manifest.files:
            if entry.path.startswith("videos/") or entry.path.startswith("data/"):
                continue
            if entry.path.startswith(("source/", "raw/")) or Path(entry.path).suffix.lower() in {".mcap", ".zip"}:
                continue
            if any(entry.path.startswith(depth_paths[d]["evidence_path"] + "/") for d in excluded):
                continue
            copy_member(root, view, entry, f"{attachment}/{entry.path}", checkpoint)
        for name, document in (("parent_manifest", parent.manifest), ("parent_commit", parent.receipt)):
            write_json(root, f"{attachment}/{name}.json", document.model_dump(mode="json"))
    with view.file("meta/tasks.parquet") as path:
        task_map = {
            r["task_index"]: tasks.index(r["task"]) for r in pq.read_table(path).to_pylist()
        }
    segments = []
    if hasattr(view, "segments"):
        segments = [{**s, "episode_index": index, "source_subtask_index": s["subtask_index"],
                     "subtask_index": subtask_offset + s["subtask_index"]} for s in view.segments]
    elif selection.annotation_file is not None and selection.track.annotation_ids:
        with view.file("hc/subtasks.jsonl") as path:
            for line in path.read_bytes().splitlines():
                original = json.loads(line)
                segments.append(
                    {
                        **original,
                        "episode_index": index,
                        "source_subtask_index": original["subtask_index"],
                        "subtask_index": subtask_offset + original["subtask_index"],
                    }
                )
    episode_stats = {key: Moments() for key in numeric}
    relative_data = DATA_TEMPLATE.format(chunk_index=index // 1000, file_index=index % 1000)
    destination = root / relative_data
    destination.parent.mkdir(parents=True, exist_ok=True)
    seen, used_tasks = 0, set()
    with view.file(DATA_PATH) as path:
        parquet = pq.ParquetFile(path)
        schema = pa.schema([
            pa.field(
                f.name,
                _cast_float64_type(f.type) if cast_float64_to_float32 else f.type,
                nullable=f.nullable,
                metadata=f.metadata,
            )
            for f in parquet.schema_arrow
            if f.name not in excluded_columns
        ])
        if annotated and selection.annotation_file is None:
            schema = schema.append(pa.field("subtask_index", pa.int64()))
            if not strip_hc_columns:
                schema = schema.append(pa.field("hc.annotation.excluded", pa.bool_()))
        with pq.ParquetWriter(destination, schema) as output:
            for batch in parquet.iter_batches(batch_size=1024):
                checkpoint()
                raw_table = pa.Table.from_batches([batch])
                table = raw_table.select(
                    schema.names
                    if not (annotated and selection.annotation_file is None)
                    else [n for n in schema.names if n not in ANNOTATION_FEATURES]
                )
                frames = list(range(seen, seen + len(batch)))
                if table["frame_index"].to_pylist() != frames or table[
                    "episode_index"
                ].to_pylist() != [0] * len(batch):
                    raise ValueError("collection source is not an ordered independent Episode")
                replacements = {
                    "index": [offset + n for n in frames],
                    "episode_index": [index] * len(batch),
                    "task_index": [task_map[t] for t in table["task_index"].to_pylist()],
                }
                used_tasks.update(replacements["task_index"])
                if annotated:
                    original = (
                        table["subtask_index"].to_pylist()
                        if "subtask_index" in table.column_names
                        else [-1] * len(batch)
                    )
                    if any(s < -1 or s >= len(segments) for s in original):
                        raise ValueError("subtask index differs from selected track")
                    replacements["subtask_index"] = [
                        s + subtask_offset if s >= 0 else -1 for s in original
                    ]
                    if not strip_hc_columns and "hc.annotation.excluded" not in table.column_names:
                        replacements["hc.annotation.excluded"] = [False] * len(batch)
                for key, values in replacements.items():
                    values = pa.array(values, type=schema.field(key).type)
                    table = (
                        table.set_column(table.column_names.index(key), key, values)
                        if key in table.column_names
                        else table.append_column(key, values)
                    )
                if cast_float64_to_float32:
                    table = _cast_table_float64_to_float32(table, schema)
                output.write_table(table)
                for key in numeric:
                    values = table[key].to_pylist()
                    validity = "hc.valid." + key
                    if validity in raw_table.column_names:
                        values = [
                            value
                            for value, valid in zip(
                                values, raw_table[validity].to_pylist(), strict=True
                            )
                            if valid
                        ]
                    if values:
                        numeric[key].add(values)
                        episode_stats[key].add(values)
                if mapping is not None:
                    mapping.write_table(
                        pa.Table.from_arrays(
                            [
                                table["index"],
                                table["episode_index"],
                                table["frame_index"],
                                pa.array([data.data_version_id] * len(batch)),
                                pa.array([view.frames[n][1]["parent_frame_index"] for n in frames], type=pa.int64()) if hasattr(view, "frames") else table["frame_index"],
                                pa.array([view.frames[n][0] for n in frames], type=pa.int64()) if hasattr(view, "frames") else raw_table["hc.timestamp_ns"],
                            ],
                            schema=mapping.schema,
                        )
                    )
                seen += len(batch)
    if seen != local_info["total_frames"]:
        raise ValueError("collection source frame count differs from its receipt")
    outcome = selection_outcome(selection)
    episode = {
        **outcome,
        "episode_index": index,
        "tasks": [tasks[t] for t in sorted(used_tasks)],
        "length": seen,
        "data/chunk_index": index // 1000,
        "data/file_index": index % 1000,
        "meta/episodes/chunk_index": 0,
        "meta/episodes/file_index": 0,
        "dataset_from_index": offset,
        "dataset_to_index": offset + seen,
    }
    statistics = {
        key: moments.document() for key, moments in episode_stats.items() if moments.count
    }
    source_stats, media = view.document("meta/stats.json"), {}
    for feature in videos:
        original = VIDEO_PATH.format(video_key=feature, chunk_index=0, file_index=0)
        relative = VIDEO_PATH.format(
            video_key=feature, chunk_index=index // 1000, file_index=index % 1000
        )
        entry = members[original]
        copy_member(root, view, entry, relative, checkpoint)
        media_info = local_info["features"][feature].get("info", {})
        weight = media_info.get("hc.stats_valid_pixels", seen)
        if feature in source_stats:
            if weight <= 0:
                raise ValueError("media statistics claim measurements without valid pixels")
            statistics[feature] = source_stats[feature]
            videos[feature].append((statistics[feature], weight))
        elif not (
            media_info.get("is_depth_map")
            and media_info.get("hc.stats_status") == "NO_VALID_PIXELS"
            and weight == 0
        ):
            raise ValueError("media statistics are missing without an explicit absence contract")
        media[feature] = {
            "path": relative,
            "source_path": original,
            "sha256": entry.sha256,
            "evidence_path": f"{attachment}/{depth_paths[feature]['evidence_path']}"
            if feature in depth
            else None,
        }
        for key, value in {
            "chunk_index": index // 1000,
            "file_index": index % 1000,
            "from_timestamp": 0.0,
            "to_timestamp": local_info.get("hc.media_frame_count", seen) / info["fps"],
        }.items():
            episode[f"videos/{feature}/{key}"] = value
    for feature, values in statistics.items():
        for key, value in values.items():
            episode[f"stats/{feature}/{key}"] = value
    annotation = getattr(view, "annotation", None)
    member = {
        **outcome,
        "episode_index": index,
        "data": data.model_dump(mode="json"),
        "source_manifest_sha256": parent.receipt.manifest_sha256,
        "dataset_from_index": offset,
        "dataset_to_index": offset + seen,
        "data_path": relative_data,
        "attachments_root": attachment,
        "media": media,
        "excluded_depth_features": sorted(excluded),
        "annotation": annotation.subtasks.model_dump(mode="json") if annotation else None,
        "annotation_review": annotation.review.model_dump(mode="json") if annotation else None,
        "camera_mapping": {
            name: feature
            for name, feature in source_info.get("hc.feature_mapping", {}).items()
            if feature in videos
        },
    }
    if hasattr(view, "selection"):
        member["selection"] = view.selection
        member["media_operations"] = view.operations
    return member, episode, segments
