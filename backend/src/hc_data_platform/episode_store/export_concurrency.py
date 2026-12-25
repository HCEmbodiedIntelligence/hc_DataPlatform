"""Load-aware adaptive multi-process export pool with low-priority OS scheduling."""

from __future__ import annotations

import multiprocessing
import os
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, ThreadPoolExecutor, wait
from contextvars import copy_context
from pathlib import Path
from typing import Any, TypeVar

T = TypeVar("T")
R = TypeVar("R")

_MEM_PER_WORKER_BYTES = 450 * 1024 * 1024
_SUBPROCESS_NICE = 10
_subprocess_state_lock = threading.Lock()
_subprocess_storage_cache: dict[tuple[str, str, str], tuple[Any, Any]] = {}


def _read_available_memory_bytes() -> int | None:
    try:
        with open("/proc/meminfo", encoding="ascii") as stream:
            for line in stream:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def _max_export_cap(cpus: int, *, cpu_bound: bool) -> int:
    raw = (os.getenv("HC_EXPORT_MAX_WORKERS") or "").strip()
    if raw:
        try:
            configured = int(raw)
            if configured > 0:
                return configured
        except ValueError:
            pass
    if cpu_bound:
        return max(2, min(cpus - 2, 8))
    return max(4, min(cpus + 4, 16))


def adaptive_export_workers(
    total_items: int,
    *,
    inflight: int = 0,
    cpu_bound: bool = True,
) -> int:
    """Compute live export worker budget: fill idle cores, yield automatically under QC load."""
    if total_items <= 1:
        return max(1, total_items)
    cpus = os.cpu_count() or 4
    max_cap = _max_export_cap(cpus, cpu_bound=cpu_bound)
    min_workers = min(2, total_items)

    avail = _read_available_memory_bytes()
    mem_cap = max(min_workers, avail // _MEM_PER_WORKER_BYTES) if avail is not None else max_cap

    try:
        load1 = float(os.getloadavg()[0])
    except (OSError, AttributeError):
        load1 = 0.0
    other_load = max(0.0, load1 - max(0.0, float(inflight)))
    cpu_budget = int(round(cpus * 0.85 - other_load))
    if not cpu_bound:
        cpu_budget *= 2
    return max(min_workers, min(total_items, max_cap, mem_cap, max(min_workers, cpu_budget)))


def _init_export_subprocess(nice_delta: int = _SUBPROCESS_NICE) -> None:
    """Lower child scheduling priority so API/ingest/QC preempt export workers automatically."""
    try:
        os.nice(nice_delta)
    except (OSError, AttributeError):
        pass
    for var in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        os.environ.setdefault(var, "1")


def extract_storage_spec(storage: Any) -> dict[str, Any] | None:
    """Return a secret-free descriptor allowing spawn workers to rebuild production storage."""
    if storage is None or (os.getenv("HC_EXPORT_DISABLE_SUBPROCESS") or "").strip().lower() in {"1", "true", "yes"}:
        return None
    if "read_chunks" in vars(storage):
        return None
    cls_name = type(storage).__name__
    module = type(storage).__module__
    if cls_name not in {"ScopedObjectStore", "OssObjectStorage", "S3ObjectStorage"}:
        return None
    if not module.startswith("hc_data_platform."):
        return None
    from hc_data_platform.core.context import current_request_context

    ctx = current_request_context()
    if ctx is None or not ctx.organization_id or not ctx.project_id or not ctx.region_code:
        return None
    return {
        "kind": "runtime",
        "scope": (ctx.organization_id, ctx.project_id, ctx.region_code),
    }


def get_subprocess_runtime(spec: dict[str, Any]) -> tuple[Any, Any]:
    """Build or reuse a process-local (storage, VerifiedFileCache) bound to exact tenant scope."""
    from hc_data_platform.core.config import get_settings
    from hc_data_platform.core.context import RequestContext, bind_request_context
    from hc_data_platform.core.internal.runtime_storage import _object_store_clients
    from hc_data_platform.platform_ops.object_store_config import (
        load_persisted_object_store_settings,
    )

    from .files import VerifiedFileCache

    scope = tuple(spec["scope"])
    org, proj, region = scope
    bind_request_context(
        RequestContext(
            organization_id=org,
            project_id=proj,
            region_code=region,
            subject_id="collection-delivery-worker",
            service_identity=True,
        )
    )
    with _subprocess_state_lock:
        cached = _subprocess_storage_cache.get(scope)
        if cached is not None:
            return cached
        settings, _ = load_persisted_object_store_settings(get_settings())
        _, _, storage = _object_store_clients(settings)
        cache_dir = Path(os.getenv("TMPDIR") or "/var/tmp") / "hc-export-child-cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        # Child processes keep metadata in the 64 MiB RAM LRU and avoid disk cache bloat.
        cache = VerifiedFileCache(cache_dir, capacity_bytes=0)
        _subprocess_storage_cache[scope] = (storage, cache)
        return storage, cache


def serialize_collection_source(selected: Any) -> dict[str, Any]:
    """Serialize a CollectionSource without pickling live sockets or file caches."""
    package = selected.package
    ann = selected.annotation_file
    ann_payload = None
    if ann is not None:
        ann_payload = {
            "content": ann.content,
            "file": ann.file.model_dump(mode="json"),
            "approved": bool(ann.approved),
            "review_id": ann.review_id,
            "submission_id": ann.submission_id,
            "object_key": ann.object_key,
        }
    return {
        "receipt": package.receipt.model_dump(mode="json"),
        "manifest": package.manifest.model_dump(mode="json"),
        "annotation_file": ann_payload,
        "track": selected.track.model_dump(mode="json") if selected.track is not None else None,
        "review_document": selected.review_document,
        "camera_calibration": (
            selected.camera_calibration.model_dump(mode="json")
            if selected.camera_calibration is not None
            else None
        ),
        "robot_type": selected.robot_type,
        "approved_exclusions": [list(span) for span in getattr(selected, "approved_exclusions", ())],
        "task_instruction": getattr(selected, "task_instruction", None),
        "sku_key": getattr(selected, "sku_key", None),
    }


def deserialize_collection_source(payload: dict[str, Any], storage: Any, cache: Any) -> Any:
    """Reconstruct a CollectionSource inside a spawned export subprocess."""
    from hc_data_platform.annotation.revision_models import (
        AnnotationRevisionFile,
        RevisionFileDownload,
    )
    from hc_data_platform.annotation.selection_models import ExportTrackSelection

    from .collection_delivery_models import ExportCameraCalibration
    from .collection_export import CollectionSource
    from .files import AuthorizedPackage
    from .models import CommitReceipt, PackageManifest

    receipt = CommitReceipt.model_validate(payload["receipt"])
    manifest = PackageManifest.model_validate(payload["manifest"])
    package = AuthorizedPackage(receipt, manifest, storage, cache)
    ann = None
    if payload.get("annotation_file") is not None:
        af = payload["annotation_file"]
        ann = RevisionFileDownload(
            content=af["content"],
            file=AnnotationRevisionFile.model_validate(af["file"]),
            approved=bool(af["approved"]),
            review_id=af["review_id"],
            submission_id=af["submission_id"],
            object_key=af.get("object_key"),
        )
    track = (
        ExportTrackSelection.model_validate(payload["track"])
        if payload.get("track") is not None
        else None
    )
    calibration = (
        ExportCameraCalibration.model_validate(payload["camera_calibration"])
        if payload.get("camera_calibration") is not None
        else None
    )
    return CollectionSource(
        package,
        ann,
        track,
        payload.get("review_document"),
        calibration,
        robot_type=payload.get("robot_type"),
        approved_exclusions=tuple(tuple(s) for s in payload.get("approved_exclusions", ())),
        task_instruction=payload.get("task_instruction"),
        sku_key=payload.get("sku_key"),
    )


def _use_subprocess_pool(
    total: int,
    process_fn: Callable[..., R] | None,
    process_items: Sequence[Any] | None,
) -> bool:
    if total < 2 or process_fn is None or process_items is None:
        return False
    if (os.getenv("HC_EXPORT_DISABLE_SUBPROCESS") or "").strip().lower() in {"1", "true", "yes"}:
        return False
    return True


def run_adaptive_map(
    items: Sequence[T],
    *,
    thread_fn: Callable[[T], R],
    process_fn: Callable[[Any], R] | None = None,
    process_items: Sequence[Any] | None = None,
    cpu_bound: bool = True,
    checkpoint: Callable[[], None] = lambda: None,
    max_tasks_per_child: int = 48,
    thread_name_prefix: str = "export-work",
) -> list[R]:
    """Run items in a sliding window that scales up on idle cores and yields under load."""
    total = len(items)
    if total == 0:
        return []
    if total == 1:
        checkpoint()
        return [thread_fn(items[0])]

    cpus = os.cpu_count() or 4
    pool_cap = min(total, _max_export_cap(cpus, cpu_bound=cpu_bound))
    def _drain(submit_one, executor):
        results: list[Any] = [None] * total
        inflight: dict[Any, int] = {}
        next_idx = 0
        try:
            with executor:
                while next_idx < total or inflight:
                    checkpoint()
                    budget = adaptive_export_workers(
                        total, inflight=len(inflight), cpu_bound=cpu_bound
                    )
                    while next_idx < total and len(inflight) < budget:
                        fut = submit_one(executor, next_idx)
                        inflight[fut] = next_idx
                        next_idx += 1
                    if not inflight:
                        break
                    done, _ = wait(inflight.keys(), timeout=0.5, return_when=FIRST_COMPLETED)
                    for fut in done:
                        idx = inflight.pop(fut)
                        results[idx] = fut.result()
        except BaseException:
            for fut in inflight:
                fut.cancel()
            raise
        return results

    if _use_subprocess_pool(total, process_fn, process_items):
        assert process_fn is not None and process_items is not None
        proc_executor = ProcessPoolExecutor(
            max_workers=pool_cap,
            mp_context=multiprocessing.get_context("spawn"),
            initializer=_init_export_subprocess,
            max_tasks_per_child=max_tasks_per_child,
        )
        return _drain(lambda ex, idx: ex.submit(process_fn, process_items[idx]), proc_executor)

    thread_executor = ThreadPoolExecutor(
        max_workers=pool_cap, thread_name_prefix=thread_name_prefix
    )
    return _drain(
        lambda ex, idx: ex.submit(copy_context().run, thread_fn, items[idx]), thread_executor
    )
