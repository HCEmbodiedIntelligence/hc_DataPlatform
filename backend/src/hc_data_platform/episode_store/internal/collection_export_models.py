"""Types, transforms, compatibility checks, and preflight for collection exports."""

from __future__ import annotations

import copy
import json
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from hc_data_platform.data_formats.depth_evidence import file_hash
from hc_data_platform.data_formats.lerobot_layout import DATA_PATH

from ..annotated_delivery import write_annotated_delivery
from ..capture.frame_policy import describe_frame_policy
from ..exports.collection_metadata import NORMALIZED_PROCESSOR, normalize_capture_metadata
from ..exports.normalized_lerobot import LEGACY_PROCESSOR as LEGACY_SELECTED_PROCESSOR
from ..exports.normalized_lerobot import PREVIOUS_PROCESSOR as PREVIOUS_SELECTED_PROCESSOR
from ..exports.normalized_lerobot import PROCESSOR as SELECTED_PROCESSOR
from ..models import FileEntry
from ..scope import assert_scope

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
    strip_non_training_columns: bool = False,
    merge_gripper_into_action: bool = False,
    include_waist: bool = True,
    pack_data_files: bool = False,
    normalize_timestamps: bool = False,
) -> dict[str, object]:
    """Build an explicit summary of data transforms applied during collection export."""
    effective_strip_hc = bool(strip_hc_columns or clean_dataset)
    effective_strip_diag = bool(strip_diagnostic_columns or clean_dataset)
    summary: dict[str, object] = {
        "clean_dataset": bool(clean_dataset),
        "strip_hc_columns": effective_strip_hc,
        "strip_diagnostic_columns": effective_strip_diag,
        "float_downcast": "float64->float32" if cast_float64_to_float32 else None,
        "float_downcast_safe": False if cast_float64_to_float32 else None,
        "frame_policy": describe_frame_policy(compact_invalid=compact_invalid),
    }
    if strip_non_training_columns:
        summary["strip_non_training_columns"] = True
        summary["include_waist"] = bool(include_waist)
    if merge_gripper_into_action:
        summary["merge_gripper_into_action"] = True
    if pack_data_files:
        summary["pack_data_files"] = True
    if normalize_timestamps:
        summary["normalize_timestamps"] = True
    return summary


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
    robot_type: str | None = None
    approved_exclusions: tuple[tuple[int, int], ...] = ()
    task_instruction: str | None = None
    sku_key: str | None = None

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




def contract(info, *, clean_dataset: bool = False):
    fields = (
        ("fps", "features", "robot_type")
        if clean_dataset
        else (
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
    clean_dataset=False,
    strip_non_training_columns=False,
    merge_gripper_into_action=False,
    include_waist=True,
    preselected=None,
    assert_scope_fn=None,
    selected_info_fn=None,
):
    scope_checker = assert_scope if assert_scope_fn is None else assert_scope_fn
    if selected_info_fn is None:
        raise ValueError("selected_info_fn is required")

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
        scope_checker(selection.package.receipt.data.identity)
    preselected = preselected or {}
    extra_opts = {}
    if clean_dataset:
        extra_opts["clean_dataset"] = True
    if strip_non_training_columns:
        extra_opts["strip_non_training_columns"] = True
    if merge_gripper_into_action:
        extra_opts["merge_gripper_into_action"] = True
    if not include_waist:
        extra_opts["include_waist"] = False
    selected = [
        preselected[id(s.package)]
        if id(s.package) in preselected
        else selected_info_fn(
            s.package,
            modalities,
            preserve_committed=preserve_committed,
            strip_hc_columns=strip_hc_columns,
            strip_diagnostic_columns=strip_diagnostic_columns,
            cast_float64_to_float32=cast_float64_to_float32,
            **({**extra_opts, "robot_type": s.robot_type} if clean_dataset else extra_opts),
        )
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
                        from ..capture.frame_policy import usable_row
                        needs_selection |= any(not usable_row(row) for row in pq.read_table(path, columns=columns).to_pylist())
        if needs_selection:
            processor_version = SELECTED_PROCESSOR
    normalization = None
    if not clean_dataset and (
        processor_version == NORMALIZED_PROCESSOR
        or (
            processor_version in {SELECTED_PROCESSOR, PREVIOUS_SELECTED_PROCESSOR, LEGACY_SELECTED_PROCESSOR}
            and selected_capture
        )
        or (
            processor_version is None
            and len(infos) > 1
            and (first_contract := contract(infos[0])) is not None
            and any(contract(info) != first_contract for info in infos[1:])
        )
    ):
        normalization = normalize_capture_metadata(sources, infos)
        if processor_version == NORMALIZED_PROCESSOR and normalization is None:
            raise CollectionIncompatible("metadata normalization evidence")
    processor_version = processor_version or (NORMALIZED_PROCESSOR if normalization else PROCESSOR)
    baseline, profiles, tasks = None, None, set()
    for selection, (info, depth, _) in zip(sources, selected, strict=True):
        current = contract(info, clean_dataset=clean_dataset)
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
