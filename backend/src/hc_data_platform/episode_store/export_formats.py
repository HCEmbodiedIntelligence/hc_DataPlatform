"""Versioned export adapters; upload format never selects the delivery writer.

Adding a format registers its contract and writer here. All adapters use the same
scoped selections, annotation snapshots, durable jobs, integrity checks and ZIP.
"""

import json
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass
from functools import partial

from .capture.frame_policy import POLICY as LEGACY_FRAME_POLICY
from .capture.frame_policy import PROCESSING_POLICY as DEFAULT_FRAME_POLICY


@dataclass(frozen=True)
class ExportTransformPolicy:
    """Explicit summary of implicit transforms applied by an export adapter."""

    float_downcast: str | None = None
    float_downcast_safe: bool | None = None
    strip_hc_columns: bool = False
    strip_diagnostic_columns: bool = False
    drop_invalid_frames: bool = True
    drop_excluded_frames: bool = True
    frame_policy: str = DEFAULT_FRAME_POLICY

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


DEFAULT_FRAME_FILTER_TRANSFORMS = ExportTransformPolicy()
CLEAN_LEROBOT_TRANSFORMS = ExportTransformPolicy(
    float_downcast="float64->float32", float_downcast_safe=False,
    strip_hc_columns=True, strip_diagnostic_columns=True,
)
LEGACY_NON_COMPACT_FRAME_TRANSFORMS = ExportTransformPolicy(frame_policy=LEGACY_FRAME_POLICY)
PRESERVE_RAW_TRANSFORMS = ExportTransformPolicy(
    drop_invalid_frames=False, drop_excluded_frames=False, frame_policy="preserve_raw_bytes/v1"
)


@dataclass(frozen=True)
class ExportFormat:
    name: str
    archive: str
    title: str
    homogeneous: bool
    writer: Callable
    originals: bool = False
    reader_version: str = "original-bytes/1"
    # Write dataset files at the ZIP root without platform delivery sidecars.
    standalone_dataset: bool = False
    supports_annotations: bool = True
    transforms: ExportTransformPolicy = DEFAULT_FRAME_FILTER_TRANSFORMS


MCAP_PAYLOAD_ARCHIVE = "mcap_collection_zip/16"
MCAP_PAYLOAD_ARCHIVES = {
    "mcap_collection_zip/7", "mcap_collection_zip/8", "mcap_collection_zip/9",
    "mcap_collection_zip/10", "mcap_collection_zip/11", "mcap_collection_zip/12",
    "mcap_collection_zip/13", "mcap_collection_zip/14", "mcap_collection_zip/15",
    MCAP_PAYLOAD_ARCHIVE,
}
CLEAN_LEROBOT_ARCHIVES = frozenset({
    "lerobot_collection_zip/3", "lerobot_collection_zip/4", "lerobot_collection_zip/5",
    "lerobot_rgbd_collection_zip/1", "lerobot_rgbd_collection_zip/2", "lerobot_rgbd_collection_zip/3",
})
TRAINING_LEROBOT_ARCHIVES = frozenset({
    "lerobot_collection_zip/4", "lerobot_collection_zip/5",
    "lerobot_rgbd_collection_zip/2", "lerobot_rgbd_collection_zip/3",
})
WAIST_SELECTABLE_LEROBOT_ARCHIVES = frozenset({
    "lerobot_collection_zip/5", "lerobot_rgbd_collection_zip/3",
})
_FORMATS: dict[str, ExportFormat] = {}


def register(adapter):
    if not re.fullmatch(r"[a-z][a-z0-9_]*", adapter.name) or not re.fullmatch(
        r"[a-z][a-z0-9_]*_collection_zip/[1-9][0-9]*", adapter.archive
    ):
        raise ValueError("export adapter requires a versioned archive contract")
    if adapter.name in _FORMATS or any(a.archive == adapter.archive for a in _FORMATS.values()):
        raise ValueError("duplicate export adapter")
    _FORMATS[adapter.name] = adapter


def get_format(name):
    try:
        return _FORMATS[name]
    except KeyError as exc:
        raise ValueError(f"unsupported export format: {name}") from exc


def from_archive(archive):
    if archive in _LEGACY_ARCHIVE_SPECS:
        return _LEGACY_ARCHIVE_SPECS[archive]
    for adapter in _FORMATS.values():
        if adapter.archive == archive:
            return adapter
    raise ValueError(f"unsupported export archive: {archive}")


def formats():
    return [
        {"id": a.name, "title": a.title, "archive_format": a.archive,
         "supports_annotations": a.supports_annotations, "requires_originals": a.originals,
         "default_transforms": a.transforms.to_dict()}
        for a in _FORMATS.values() if a.name != "hc_lerobot"
    ]


def lerobot(root, selections, *, storage, modalities, checkpoint, processor_version=None, work_dir=None):
    from .collection_export import write_collection
    return write_collection(root, selections, modalities=modalities,
                            checkpoint=checkpoint, processor_version=processor_version,
                            work_dir=work_dir)


def committed_lerobot(root, selections, *, storage, modalities, checkpoint, work_dir=None):
    from .exports.committed_lerobot import write_committed_collection
    return write_committed_collection(root, selections, checkpoint=checkpoint, work_dir=work_dir)


def clean_lerobot(root, selections, *, storage, modalities, checkpoint, work_dir=None):
    from .exports.committed_lerobot import write_committed_collection
    return write_committed_collection(
        root, selections, modalities=modalities, checkpoint=checkpoint,
        strip_hc_columns=True, clean_dataset=True, cast_float64_to_float32=True,
        work_dir=work_dir,
    )


def training_lerobot(root, selections, *, storage, modalities, checkpoint,
                     merge_gripper_into_action=True, include_waist=False,
                     val_split_ratio=None, work_dir=None):
    from .exports.committed_lerobot import write_committed_collection
    return write_committed_collection(
        root, selections, modalities=modalities, checkpoint=checkpoint,
        strip_hc_columns=True, clean_dataset=True, cast_float64_to_float32=True,
        strip_non_training_columns=True,
        merge_gripper_into_action=merge_gripper_into_action,
        include_waist=include_waist,
        pack_data_files=True,
        normalize_timestamps=True,
        val_split_ratio=val_split_ratio,
        work_dir=work_dir,
    )


def mcap(root, selections, *, storage, modalities, checkpoint, split_annotations=True,
         committed_rows=False, upload_names=False, legacy_sync=True,
         fast_png=False, hash_files=True, aligned_x1=False,
         normalize_legacy_x1=False, work_dir=None):
    from .normalized_export import write_mcap_collection
    return write_mcap_collection(
        root, selections, storage=storage, checkpoint=checkpoint,
        split_annotations=split_annotations, committed_rows=committed_rows,
        upload_names=upload_names, legacy_sync=legacy_sync,
        fast_png=fast_png, hash_files=hash_files, aligned_x1=aligned_x1,
        normalize_legacy_x1=normalize_legacy_x1, work_dir=work_dir,
    )


def legacy_mcap(root, selections, *, storage, modalities, checkpoint, work_dir=None):
    from .original_export import write_mcap_collection
    return write_mcap_collection(root, selections, storage=storage, checkpoint=checkpoint, work_dir=work_dir)


def legacy_selected_mcap(root, selections, *, storage, modalities, checkpoint, work_dir=None):
    from .normalized_export import write_mcap_collection
    return write_mcap_collection(
        root, selections, storage=storage, checkpoint=checkpoint,
        compact_invalid=False, split_annotations=False, legacy_sync=True,
        work_dir=work_dir,
    )


def holobrain(root, selections, *, storage, modalities, checkpoint, reference_layout=True,
              split_annotations=True, config_name=None, use_committed_actions=False,
              legacy_sync=True, single_arrow=False, include_conversion_report=True, work_dir=None):
    from .holobrain_export import write_collection
    manifest, _ = write_collection(
        root, selections, storage=storage, modalities=modalities, checkpoint=checkpoint,
        reference_report=reference_layout, split_annotations=split_annotations,
        config_name=config_name, use_committed_actions=use_committed_actions,
        legacy_sync=legacy_sync, single_arrow=single_arrow, work_dir=work_dir,
    )
    if reference_layout:
        state = json.loads((root / "state.json").read_bytes())
        required = {"dataset_info.json", "state.json", "meta_db.duckdb"}
        if include_conversion_report:
            required.add("conversion_report.json")
        required.update(entry["filename"] for entry in state["_data_files"])
        manifest = {**manifest, "files": [f for f in manifest["files"] if f["path"] in required]}
        if {f["path"] for f in manifest["files"]} != required:
            raise ValueError("HOLOBRAIN_DATASET_FILES_MISSING")
        if not include_conversion_report:
            for extra in ("conversion_report.json", "validation_report.json",
                          "alignment_provenance.jsonl"):
                (root / extra).unlink(missing_ok=True)
    return manifest, None


def legacy_holobrain(root, selections, *, storage, modalities, checkpoint, work_dir=None):
    from .holobrain_export import write_collection
    return write_collection(
        root, selections, storage=storage, modalities=modalities, checkpoint=checkpoint,
        compact_invalid=False, split_annotations=False, config_name="19dof",
        legacy_sync=True, single_arrow=False, work_dir=work_dir,
    )


def original(root, selections, *, storage, modalities, checkpoint, work_dir=None):
    from .original_export import write_original_collection
    return write_original_collection(root, selections, storage=storage, checkpoint=checkpoint, work_dir=work_dir)


def hc_lerobot(root, selections, **kwargs):
    from hc_data_platform.hc_lerobot.collection import write_collection
    return write_collection(root, selections, **kwargs)


register(ExportFormat("lerobot", "lerobot_collection_zip/5", "LeRobot（RGB）", False, training_lerobot,
                      reader_version="lerobot/0.7.2", standalone_dataset=True,
                      transforms=CLEAN_LEROBOT_TRANSFORMS))
register(ExportFormat("lerobot_rgbd", "lerobot_rgbd_collection_zip/3", "LeRobot（RGB-D）", False,
                      training_lerobot, reader_version="lerobot/0.7.2", standalone_dataset=True,
                      transforms=CLEAN_LEROBOT_TRANSFORMS))
register(ExportFormat("mcap", MCAP_PAYLOAD_ARCHIVE, "MCAP", False,
                      partial(mcap, aligned_x1=True, committed_rows=True,
                              upload_names=True, legacy_sync=False,
                              split_annotations=False,
                              normalize_legacy_x1=True),
                      reader_version="hc-x1-aligned-mcap/1"))
register(ExportFormat("original", "original_collection_zip/1", "原始文件", False, original, True,
                      transforms=PRESERVE_RAW_TRANSFORMS))
register(ExportFormat("holobrain", "holobrain_collection_zip/10", "HoloBrain（双臂和夹爪）", False,
                      partial(holobrain, config_name=None, use_committed_actions=True,
                              legacy_sync=False, single_arrow=True,
                              include_conversion_report=False),
                      reader_version="hc_robo_orchard_0.1.0/v3", standalone_dataset=True))
register(ExportFormat("hc_lerobot", "hc_lerobot_collection_zip/3", "LeRobot（原始 MCAP，HC 对齐）",
                      False, hc_lerobot, originals=True, reader_version="hc-raw-lerobot/3",
                      standalone_dataset=True, supports_annotations=False))

_M5 = {"committed_rows": True}
_M6 = {**_M5, "upload_names": True}
_M8 = {**_M6, "legacy_sync": False}
_M9 = {**_M8, "fast_png": True}
_M10 = {**_M8, "aligned_x1": True}
_M11 = {**_M10, "split_annotations": False}
_H5 = {"config_name": "16dof"}
_H6 = {**_H5, "use_committed_actions": True}
_H7 = {**_H6, "legacy_sync": False}
_H8 = {**_H7, "single_arrow": True}
_H9 = {**_H8, "include_conversion_report": False}
_HB16, _HB16_V1 = "HoloBrain（16维，双臂和夹爪）", "hc_tj_16dof_robo_orchard_0.1.0/v1"
_HB19_V1 = "hc_tj_19dof_robo_orchard_0.1.0/v1"

# Declarative archive contract table for historical frozen jobs (replaces legacy if-chains).
_LEGACY_ARCHIVE_SPECS: dict[str, ExportFormat] = {
    "lerobot_collection_zip/1": ExportFormat(
        "lerobot", "lerobot_collection_zip/1", "LeRobot", True, lerobot,
        reader_version="lerobot/0.6.1"),
    "lerobot_collection_zip/2": ExportFormat(
        "lerobot", "lerobot_collection_zip/2", "LeRobot（历史完整包）", False, committed_lerobot,
        reader_version="lerobot/0.6.1", standalone_dataset=True),
    "lerobot_collection_zip/3": ExportFormat(
        "lerobot", "lerobot_collection_zip/3", "LeRobot（RGB）", False, clean_lerobot,
        reader_version="lerobot/0.7.1", standalone_dataset=True,
        transforms=CLEAN_LEROBOT_TRANSFORMS),
    "lerobot_collection_zip/4": ExportFormat(
        "lerobot", "lerobot_collection_zip/4", "LeRobot（RGB）", False,
        partial(training_lerobot, include_waist=True),
        reader_version="lerobot/0.7.2", standalone_dataset=True,
        transforms=CLEAN_LEROBOT_TRANSFORMS),
    "lerobot_rgbd_collection_zip/1": ExportFormat(
        "lerobot_rgbd", "lerobot_rgbd_collection_zip/1", "LeRobot（RGB-D）", False, clean_lerobot,
        reader_version="lerobot/0.7.1", standalone_dataset=True,
        transforms=CLEAN_LEROBOT_TRANSFORMS),
    "lerobot_rgbd_collection_zip/2": ExportFormat(
        "lerobot_rgbd", "lerobot_rgbd_collection_zip/2", "LeRobot（RGB-D）", False,
        partial(training_lerobot, include_waist=True),
        reader_version="lerobot/0.7.2", standalone_dataset=True,
        transforms=CLEAN_LEROBOT_TRANSFORMS),
    "mcap_collection_zip/1": ExportFormat(
        "mcap", "mcap_collection_zip/1", "MCAP（历史原话题）", False, legacy_mcap, True,
        "mcap/1", transforms=PRESERVE_RAW_TRANSFORMS),
    "mcap_collection_zip/2": ExportFormat(
        "mcap", "mcap_collection_zip/2", "MCAP（历史断段策略）", False, legacy_selected_mcap,
        reader_version="hc-selected-mcap/2", transforms=LEGACY_NON_COMPACT_FRAME_TRANSFORMS),
    "holobrain_collection_zip/1": ExportFormat(
        "holobrain", "holobrain_collection_zip/1", "HoloBrain（历史断段策略）", False,
        legacy_holobrain, reader_version=_HB19_V1, transforms=LEGACY_NON_COMPACT_FRAME_TRANSFORMS),
    **{f"hc_lerobot_collection_zip/{v}": ExportFormat(
        "hc_lerobot", f"hc_lerobot_collection_zip/{v}", get_format("hc_lerobot").title, False,
        partial(hc_lerobot, archive_version=v), originals=True,
        reader_version=f"hc-raw-lerobot/{v}", standalone_dataset=True,
        supports_annotations=False) for v in (1, 2)},
    **{f"mcap_collection_zip/{v}": ExportFormat(
        "mcap", f"mcap_collection_zip/{v}", "MCAP", False,
        partial(mcap, **kw) if kw else mcap, reader_version=rv)
        for v, rv, kw in (
            (3, "hc-selected-mcap/2", {"split_annotations": False}), (4, "hc-selected-mcap/2", {}),
            (5, "hc-selected-mcap/3", _M5), (6, "hc-selected-mcap/3", _M6),
            (7, "hc-selected-mcap/3", _M6), (8, "hc-selected-mcap/3", _M8),
            (9, "hc-selected-mcap/3", _M9),
            (10, "hc-x1-aligned-mcap/1", _M10),
            (11, "hc-x1-aligned-mcap/1", _M11),
            (12, "hc-x1-aligned-mcap/1", _M11),
            (13, "hc-x1-aligned-mcap/1", _M11),
            (14, "hc-x1-aligned-mcap/1", _M11),
            (15, "hc-x1-aligned-mcap/1", _M11))},
    **{f"holobrain_collection_zip/{v}": ExportFormat(
        "holobrain", f"holobrain_collection_zip/{v}", title, False,
        partial(holobrain, **kw), reader_version=rv, standalone_dataset=sd)
        for v, title, rv, sd, kw in (
            (2, "HoloBrain（历史附加报告）", _HB19_V1, False,
             {"reference_layout": False, "split_annotations": False, "config_name": "19dof"}),
            (3, "HoloBrain", _HB19_V1, True, {"split_annotations": False, "config_name": "19dof"}),
            (4, "HoloBrain（19维，含腰部）", _HB19_V1, True, {"config_name": "19dof"}),
            (5, _HB16, _HB16_V1, True, _H5), (6, _HB16, _HB16_V1, True, _H6),
            (7, _HB16, _HB16_V1, True, _H7), (8, _HB16, _HB16_V1, True, _H8),
            (9, _HB16, "hc_tj_16dof_robo_orchard_0.1.0/v2", True, _H9))},
}
