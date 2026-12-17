"""Versioned export adapters; upload format never selects the delivery writer.

Adding a format registers its contract and writer here. All adapters use the same
scoped selections, annotation snapshots, durable jobs, integrity checks and ZIP.
"""

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial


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


MCAP_PAYLOAD_ARCHIVE = "mcap_collection_zip/10"
MCAP_PAYLOAD_ARCHIVES = {"mcap_collection_zip/7", "mcap_collection_zip/8", "mcap_collection_zip/9", MCAP_PAYLOAD_ARCHIVE}
CLEAN_LEROBOT_ARCHIVES = frozenset({"lerobot_collection_zip/3", "lerobot_rgbd_collection_zip/1"})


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
    if archive == "lerobot_collection_zip/1":
        return ExportFormat("lerobot", archive, "LeRobot", True, lerobot, reader_version="lerobot/0.6.1")
    if archive == "lerobot_collection_zip/2":
        return ExportFormat("lerobot", archive, "LeRobot（历史完整包）", False, committed_lerobot, reader_version="lerobot/0.6.1", standalone_dataset=True)
    if archive in {"hc_lerobot_collection_zip/1", "hc_lerobot_collection_zip/2"}:
        version = int(archive.rsplit("/", 1)[1])
        return ExportFormat(
            "hc_lerobot", archive, get_format("hc_lerobot").title, False,
            partial(hc_lerobot, archive_version=version), originals=True,
            reader_version=f"hc-raw-lerobot/{version}", standalone_dataset=True, supports_annotations=False,
        )
    if archive == "mcap_collection_zip/1":
        return ExportFormat("mcap", archive, "MCAP（历史原话题）", False, legacy_mcap, True, "mcap/1")
    if archive == "mcap_collection_zip/2":
        return ExportFormat("mcap", archive, "MCAP（历史断段策略）", False, legacy_selected_mcap,
                            reader_version="hc-selected-mcap/2")
    if archive == "mcap_collection_zip/3":
        return ExportFormat("mcap", archive, "MCAP", False,
                            partial(mcap, split_annotations=False),
                            reader_version="hc-selected-mcap/2")
    if archive == "mcap_collection_zip/4":
        return ExportFormat("mcap", archive, "MCAP", False, mcap, reader_version="hc-selected-mcap/2")
    if archive == "mcap_collection_zip/5":
        return ExportFormat("mcap", archive, "MCAP", False, partial(mcap, committed_rows=True),
                            reader_version="hc-selected-mcap/3")
    if archive in {"mcap_collection_zip/6", "mcap_collection_zip/7"}:
        return ExportFormat("mcap", archive, "MCAP", False,
                            partial(mcap, committed_rows=True, upload_names=True),
                            reader_version="hc-selected-mcap/3")
    if archive == "mcap_collection_zip/8":
        return ExportFormat("mcap", archive, "MCAP", False,
                            partial(mcap, committed_rows=True, upload_names=True, legacy_sync=False),
                            reader_version="hc-selected-mcap/3")
    if archive == "mcap_collection_zip/9":
        return ExportFormat("mcap", archive, "MCAP", False,
                            partial(mcap, committed_rows=True, upload_names=True, legacy_sync=False, fast_png=True),
                            reader_version="hc-selected-mcap/3")
    if archive == "holobrain_collection_zip/9":
        return ExportFormat("holobrain", archive, "HoloBrain（16维，双臂和夹爪）", False,
                            partial(holobrain, config_name="16dof", use_committed_actions=True,
                                    legacy_sync=False, single_arrow=True, include_conversion_report=False),
                            reader_version="hc_tj_16dof_robo_orchard_0.1.0/v2", standalone_dataset=True)
    if archive == "holobrain_collection_zip/8":
        return ExportFormat("holobrain", archive, "HoloBrain（16维，双臂和夹爪）", False,
                            partial(holobrain, config_name="16dof", use_committed_actions=True, legacy_sync=False, single_arrow=True),
                            reader_version="hc_tj_16dof_robo_orchard_0.1.0/v1", standalone_dataset=True)
    if archive == "holobrain_collection_zip/7":
        return ExportFormat("holobrain", archive, "HoloBrain（16维，双臂和夹爪）", False,
                            partial(holobrain, config_name="16dof", use_committed_actions=True, legacy_sync=False),
                            reader_version="hc_tj_16dof_robo_orchard_0.1.0/v1", standalone_dataset=True)
    if archive == "holobrain_collection_zip/6":
        return ExportFormat("holobrain", archive, "HoloBrain（16维，双臂和夹爪）", False,
                            partial(holobrain, config_name="16dof", use_committed_actions=True),
                            reader_version="hc_tj_16dof_robo_orchard_0.1.0/v1", standalone_dataset=True)
    if archive == "holobrain_collection_zip/5":
        return ExportFormat("holobrain", archive, "HoloBrain（16维，双臂和夹爪）", False,
                            partial(holobrain, config_name="16dof"),
                            reader_version="hc_tj_16dof_robo_orchard_0.1.0/v1", standalone_dataset=True)
    if archive == "holobrain_collection_zip/4":
        return ExportFormat("holobrain", archive, "HoloBrain（19维，含腰部）", False,
                            partial(holobrain, config_name="19dof"),
                            reader_version="hc_tj_19dof_robo_orchard_0.1.0/v1", standalone_dataset=True)
    if archive == "holobrain_collection_zip/3":
        return ExportFormat("holobrain", archive, "HoloBrain", False,
                            partial(holobrain, split_annotations=False, config_name="19dof"),
                            reader_version="hc_tj_19dof_robo_orchard_0.1.0/v1",
                            standalone_dataset=True)
    if archive == "holobrain_collection_zip/1":
        return ExportFormat("holobrain", archive, "HoloBrain（历史断段策略）", False, legacy_holobrain,
                            reader_version="hc_tj_19dof_robo_orchard_0.1.0/v1")
    if archive == "holobrain_collection_zip/2":
        return ExportFormat("holobrain", archive, "HoloBrain（历史附加报告）", False,
                            partial(holobrain, reference_layout=False, split_annotations=False, config_name="19dof"),
                            reader_version="hc_tj_19dof_robo_orchard_0.1.0/v1")
    for adapter in _FORMATS.values():
        if adapter.archive == archive:
            return adapter
    raise ValueError(f"unsupported export archive: {archive}")


def formats():
    return [
        {
            "id": a.name,
            "title": a.title,
            "archive_format": a.archive,
            "supports_annotations": a.supports_annotations,
            "requires_originals": a.originals,
        }
        for a in _FORMATS.values() if a.name != "hc_lerobot"
    ]


def lerobot(root, selections, *, storage, modalities, checkpoint, processor_version=None):
    from .collection_export import write_collection

    return write_collection(
        root,
        selections,
        modalities=modalities,
        checkpoint=checkpoint,
        processor_version=processor_version,
    )


def committed_lerobot(root, selections, *, storage, modalities, checkpoint):
    from .committed_lerobot_export import write_committed_collection

    return write_committed_collection(root, selections, checkpoint=checkpoint)


def clean_lerobot(root, selections, *, storage, modalities, checkpoint):
    from .committed_lerobot_export import write_committed_collection

    return write_committed_collection(
        root,
        selections,
        modalities=modalities,
        checkpoint=checkpoint,
        strip_hc_columns=True,
        clean_dataset=True,
        cast_float64_to_float32=True,
    )


def mcap(root, selections, *, storage, modalities, checkpoint, split_annotations=True, committed_rows=False, upload_names=False, legacy_sync=True, fast_png=False, hash_files=True, aligned_x1=False):
    from .normalized_export import write_mcap_collection

    return write_mcap_collection(root, selections, storage=storage, checkpoint=checkpoint,
                                 split_annotations=split_annotations, committed_rows=committed_rows, upload_names=upload_names, legacy_sync=legacy_sync, fast_png=fast_png, hash_files=hash_files, aligned_x1=aligned_x1)


def legacy_mcap(root, selections, *, storage, modalities, checkpoint):
    from .original_export import write_mcap_collection
    return write_mcap_collection(root, selections, storage=storage, checkpoint=checkpoint)


def legacy_selected_mcap(root, selections, *, storage, modalities, checkpoint):
    from .normalized_export import write_mcap_collection
    return write_mcap_collection(root, selections, storage=storage, checkpoint=checkpoint,
                                 compact_invalid=False, split_annotations=False, legacy_sync=True)


def holobrain(root, selections, *, storage, modalities, checkpoint, reference_layout=True,
              split_annotations=True, config_name=None, use_committed_actions=False, legacy_sync=True, single_arrow=False,
              include_conversion_report=True):
    from .holobrain_export import write_collection
    manifest, _ = write_collection(
        root, selections, storage=storage, modalities=modalities, checkpoint=checkpoint,
        reference_report=reference_layout, split_annotations=split_annotations, config_name=config_name,
        use_committed_actions=use_committed_actions, legacy_sync=legacy_sync, single_arrow=single_arrow,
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
            for extra in ("conversion_report.json", "validation_report.json", "alignment_provenance.jsonl"):
                (root / extra).unlink(missing_ok=True)
    return manifest, None


def legacy_holobrain(root, selections, *, storage, modalities, checkpoint):
    from .holobrain_export import write_collection
    return write_collection(root, selections, storage=storage, modalities=modalities,
                            checkpoint=checkpoint, compact_invalid=False, split_annotations=False, config_name="19dof", legacy_sync=True, single_arrow=False)


def original(root, selections, *, storage, modalities, checkpoint):
    from .original_export import write_original_collection

    return write_original_collection(root, selections, storage=storage, checkpoint=checkpoint)


register(
    ExportFormat(
        "lerobot",
        "lerobot_collection_zip/3",
        "LeRobot（RGB）",
        False,
        clean_lerobot,
        reader_version="lerobot/0.6.1",
        standalone_dataset=True,
    )
)
register(
    ExportFormat(
        "lerobot_rgbd",
        "lerobot_rgbd_collection_zip/1",
        "LeRobot（RGB-D）",
        False,
        clean_lerobot,
        reader_version="lerobot/0.6.1",
        standalone_dataset=True,
    )
)
register(
    ExportFormat(
        "mcap",
        MCAP_PAYLOAD_ARCHIVE,
        "MCAP",
        False,
        partial(mcap, aligned_x1=True, committed_rows=True, upload_names=True, legacy_sync=False),
        reader_version="hc-x1-aligned-mcap/1",
    )
)
register(ExportFormat("original", "original_collection_zip/1", "原始文件", False, original, True))
register(ExportFormat("holobrain", "holobrain_collection_zip/10", "HoloBrain（双臂和夹爪）", False,
                      partial(holobrain, config_name=None, use_committed_actions=True, legacy_sync=False,
                              single_arrow=True, include_conversion_report=False),
                      reader_version="hc_robo_orchard_0.1.0/v3", standalone_dataset=True))


def hc_lerobot(root, selections, **kwargs):
    from hc_data_platform.hc_lerobot.collection import write_collection
    return write_collection(root, selections, **kwargs)


register(ExportFormat("hc_lerobot", "hc_lerobot_collection_zip/3", "LeRobot（原始 MCAP，HC 对齐）", False,
                      hc_lerobot, originals=True, reader_version="hc-raw-lerobot/3",
                      standalone_dataset=True, supports_annotations=False))
