"""Materialize a frozen selected MCAP in job-local storage, never another primary."""

import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory

from .native_plan import NativeFile

RETENTION = "rebuild-on-demand/v1"
SELECTED_PATH = "source/selected.mcap"
AUDIT_PATH = "source/normalization.json"


def freeze_selection(provenance, prefix):
    selected = provenance.get("selected_mcap")
    if selected:
        selected["retention"] = RETENTION
        selected["object_key"] = f"{prefix}/{selected['sha256']}/{SELECTED_PATH}"


def selected_reference(provenance):
    selected = provenance["selected_mcap"]
    if selected.get("retention") != RETENTION or selected.get("path") != SELECTED_PATH:
        raise ValueError("MCAP_SELECTION_REQUIRED: no frozen reconstruction recipe")
    return NativeFile.model_validate(
        {
            "relative_path": SELECTED_PATH,
            "object": {
                "key": selected["object_key"],
                "size": selected["size_bytes"],
                "sha256": selected["sha256"],
            },
        }
    )


def original_reference(provenance):
    original = provenance["source_object"]
    if original["sha256"] != provenance["selected_mcap"]["source_sha256"]:
        raise ValueError("MCAP_REBUILD_SOURCE_MISMATCH")
    return NativeFile.model_validate(
        {
            "relative_path": "source/original/source.mcap",
            "object": {
                "key": original["object_key"],
                "size": original["size"],
                "sha256": original["sha256"],
            },
        }
    )


def materialize_selected(
    storage, file, provenance, destination, checkpoint=lambda: None, *, rebuild=False
):
    from hc_data_platform.continuous_recordings.mcap_contracts import McapProcessingConfig
    from hc_data_platform.continuous_recordings.mcap_selection import select_mcap

    from .original_export import copy_original

    destination = Path(destination)
    destination.with_suffix(".audit.json").unlink(missing_ok=True)
    if not rebuild and storage.head(file.object.key) is not None:
        try:
            copy_original(storage, file, destination, checkpoint)
            return
        except Exception:
            if storage.head(file.object.key) is not None:
                raise
            destination.unlink(missing_ok=True)
    selected = provenance["selected_mcap"]
    if (file.relative_path, file.object.sha256, file.object.size) != (
        SELECTED_PATH,
        selected["sha256"],
        selected["size_bytes"],
    ):
        raise ValueError("MCAP_REBUILD_SELECTION_MISMATCH")
    original = original_reference(provenance)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="mcap-rebuild-", dir=destination.parent) as directory:
        raw = Path(directory) / "original.mcap"
        copy_original(storage, original, raw, checkpoint)
        cfg = McapProcessingConfig.model_validate(provenance["config"])
        from hc_data_platform.continuous_recordings.motion_task_input import motion_task_input
        if provenance.get("training_timeline") in {"x1-lerobot-record-replay/v1", "x1-lerobot-record-replay/v2", "x1-lerobot-record-replay/v3"}:
            from hc_data_platform.continuous_recordings.x1_replay import rebuild
            rebuild(raw, destination, provenance, checkpoint)
        else:
            frozen = provenance["capture_snapshot"] if provenance.get("motion_capture") else None
            with motion_task_input(raw, cfg, frozen, checkpoint, record_replay=selected.get("record_replay", False)) as view:
                select_mcap(
                    view,
                    destination,
                    cfg,
                    checkpoint,
                    metadata_output=selected.get("format_metadata_output"),
                    preserve_depth_profiles=selected.get("preserve_depth_profiles", False),
                    record_replay=selected.get("record_replay", False),
                    # Reproduce previously accepted tails under their frozen selection hash.
                    legacy_tail=not (selected.get("normalization") or {}).get("action_tail"),
                )
    h = hashlib.sha256()
    with destination.open("rb") as stream:
        for block in iter(lambda: stream.read(1024**2), b""):
            checkpoint()
            h.update(block)
    if destination.stat().st_size != file.object.size or h.hexdigest() != file.object.sha256:
        destination.unlink()
        raise ValueError("MCAP_REBUILD_HASH_MISMATCH: frozen parser output changed")


def _matches_object(path, descriptor, checkpoint=lambda: None) -> bool:
    if path.stat().st_size != descriptor.size:
        return False
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024**2), b""):
            checkpoint()
            h.update(block)
    return h.hexdigest() == descriptor.sha256


def materialize_audit(
    storage,
    audit,
    file,
    provenance,
    selected_path,
    destination,
    checkpoint=lambda: None,
):
    """Materialize a frozen normalization audit, reusing or rebuilding it if evicted."""
    from .original_export import copy_original

    destination = Path(destination)
    sibling = Path(selected_path).with_suffix(".audit.json")
    is_evictable = (
        getattr(audit, "relative_path", None) == AUDIT_PATH
        and getattr(audit, "object", None) is not None
    )
    if is_evictable and sibling.is_file() and _matches_object(sibling, audit.object, checkpoint):
        destination.parent.mkdir(parents=True, exist_ok=True)
        sibling.replace(destination)
        return
    if not is_evictable or storage.head(audit.object.key) is not None:
        try:
            copy_original(storage, audit, destination, checkpoint)
            return
        except Exception:
            if not is_evictable or storage.head(audit.object.key) is not None:
                raise
            destination.unlink(missing_ok=True)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="audit-rebuild-", dir=destination.parent) as directory:
        rebuilt_selected = Path(directory) / "selected.mcap"
        materialize_selected(
            storage, file, provenance, rebuilt_selected, checkpoint, rebuild=True
        )
        rebuilt_audit = rebuilt_selected.with_suffix(".audit.json")
        if not rebuilt_audit.is_file() or not _matches_object(
            rebuilt_audit, audit.object, checkpoint
        ):
            rebuilt_audit.unlink(missing_ok=True)
            raise ValueError("MCAP_REBUILD_AUDIT_MISMATCH: frozen parser audit changed")
        rebuilt_audit.replace(destination)
