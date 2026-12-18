"""Recording preview rebuild eligibility helpers for cache lifecycle sweeping."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from datetime import datetime, timezone
from typing import Any

from hc_data_platform.episode_store.errors import PackageConflict
from hc_data_platform.episode_store.models import digest
from hc_data_platform.object_storage.providers import OssObjectStorage, _not_found

from ..local_cache import CacheRoutingBucket, unwrap_storage_target

MAX_SWEEP_DELETIONS_PER_KIND = 400


def _is_delivery_part_key(key: str) -> bool:
    parts = key.split("/")
    return len(parts) >= 4 and parts[0] == "episode-deliveries" and parts[2] == "parts"


def _owner_matches_scope(meta: dict, scope: tuple[str, str, str]) -> bool:
    owner = meta.get("scope")
    if owner:
        return tuple(owner) == scope
    key = meta["key"]
    if _is_delivery_part_key(key):
        return key.split("/")[1] == digest(scope)
    return tuple(key.split("/")[1:4]) == scope


def _epoch_seconds(value: object) -> float | None:
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    if isinstance(value, (int, float)) and value > 0:
        return float(value)
    return None


def _is_missing_episode_error(exc: Exception) -> bool:
    if isinstance(exc, (KeyError, FileNotFoundError)):
        return True
    if isinstance(exc, PackageConflict) and "manifest missing" in str(exc):
        return True
    if _not_found(exc):
        return True
    return getattr(exc, "code", None) in {"404", "NoSuchKey", "NotFound"}


def _slice_with_cursor(
    items: list,
    cursors: dict[tuple[tuple[str, str, str], str], int],
    cursor_key: tuple[tuple[str, str, str], str],
    limit: int = MAX_SWEEP_DELETIONS_PER_KIND,
) -> tuple[list, int]:
    if len(items) <= limit:
        return items, 0
    start = cursors.get(cursor_key, 0) % len(items)
    ordered = items[start:] + items[:start]
    return ordered[:limit], start


def _advance_cursor(
    cursors: dict[tuple[tuple[str, str, str], str], int],
    cursor_key: tuple[tuple[str, str, str], str],
    total: int,
    batch_len: int,
    start: int,
    deleted: int,
    limit: int = MAX_SWEEP_DELETIONS_PER_KIND,
) -> None:
    if total <= limit:
        cursors[cursor_key] = 0
        return
    remaining = total - deleted
    if remaining <= 0:
        cursors[cursor_key] = 0
        return
    retained = batch_len - deleted
    cursors[cursor_key] = (start + retained) % remaining


class _RecordingEligibilityState:
    def __init__(
        self,
        resolvers: dict[str, Callable[[], bool]],
        unmapped_rows: list[tuple[str, str, object, bool]],
        target: object,
        scope: tuple[str, str, str],
        is_raw_ok: Callable[[object], bool],
        is_batch_empty: Callable[[str], bool],
    ) -> None:
        self._resolvers = resolvers
        self._unmapped_rows = unmapped_rows
        self._target = target
        self._scope = scope
        self._is_raw_ok = is_raw_ok
        self._is_batch_empty = is_batch_empty
        self._values: dict[str, bool] = {}
        self._unmapped_loaded = False
        self._receiptless_dead_pids: list[str] = []
        self._has_unregistered_active = False

    def ensure_unmapped_loaded(self) -> None:
        if self._unmapped_loaded:
            return
        self._unmapped_loaded = True
        from ..superseded_batches import batch_prefix, old_previews, receipt

        for pid, p_status, src_doc, is_dead in self._unmapped_rows:
            parsed_receipt = None
            try:
                parsed_receipt = receipt(self._target, batch_prefix(self._scope, pid))
            except Exception:
                parsed_receipt = None
            if parsed_receipt is not None:

                def _eval_receipt(
                    src_doc: object = src_doc,
                    pid: str = pid,
                    is_dead: bool = is_dead,
                ) -> bool:
                    return (
                        self._is_raw_ok(src_doc) or self._is_batch_empty(pid)
                        if is_dead
                        else False
                    )

                for pkey in old_previews(parsed_receipt):
                    self._resolvers.setdefault(pkey.removesuffix(".json"), _eval_receipt)
            elif is_dead:
                self._receiptless_dead_pids.append(pid)
            elif p_status != "READY":
                self._has_unregistered_active = True

    def allow_unmapped_dead(self) -> bool:
        self.ensure_unmapped_loaded()
        if self._has_unregistered_active:
            return False
        return any(self._is_batch_empty(pid) for pid in self._receiptless_dead_pids)

    def contains_key(self, key: str) -> bool:
        if key in self._values or key in self._resolvers:
            return True
        self.ensure_unmapped_loaded()
        return key in self._resolvers

    def get_value(self, key: str) -> bool:
        if key in self._values:
            return self._values[key]
        resolver = self._resolvers.get(key)
        if resolver is None:
            self.ensure_unmapped_loaded()
            resolver = self._resolvers.get(key)
        if resolver is None:
            raise KeyError(key)
        value = bool(resolver())
        self._values[key] = value
        return value

    def all_keys(self) -> Iterator[str]:
        self.ensure_unmapped_loaded()
        return iter(self._resolvers)

    def key_count(self) -> int:
        self.ensure_unmapped_loaded()
        return len(self._resolvers)


class _LazyEligibilityMap(Mapping[str, bool]):
    def __init__(self, state: _RecordingEligibilityState) -> None:
        self._state = state

    def __getitem__(self, key: str) -> bool:
        return self._state.get_value(key)

    def __contains__(self, key: object) -> bool:
        if not isinstance(key, str):
            return False
        return self._state.contains_key(key)

    def __iter__(self) -> Iterator[str]:
        return self._state.all_keys()

    def __len__(self) -> int:
        return self._state.key_count()


class _LazyAllowUnmapped:
    def __init__(self, state: _RecordingEligibilityState) -> None:
        self._state = state

    def __bool__(self) -> bool:
        return self._state.allow_unmapped_dead()


def load_recording_preview_eligibility(connections: Any, storage: Any, scope: tuple[str, str, str]) -> tuple[Any, Any]:
    from uuid import NAMESPACE_URL, uuid5

    from hc_data_platform.continuous_recordings.asset_models import (
        RecordingAsset,
        RecordingUpload,
    )
    from hc_data_platform.continuous_recordings.previews import preview_key

    from ..superseded_batches import batch_prefix

    if connections is None:
        return {}, False

    with connections() as db:
        uploads_rows = db.execute(
            """SELECT upload_id::text, upload_document
            FROM ingest.recording_uploads
            WHERE organization_id=%s AND project_id=%s AND region_code=%s""",
            scope,
        ).fetchall()
        asset_rows = db.execute(
            """SELECT upload_id::text, asset_document
            FROM ingest.recording_upload_assets
            WHERE organization_id=%s AND project_id=%s AND region_code=%s
              AND status='COMMITTED'""",
            scope,
        ).fetchall()
        rec_rows = db.execute(
            """SELECT recording_id, recording_upload_id::text, status,
                   superseded_by_processing_id
            FROM ingest.continuous_recordings
            WHERE organization_id=%s AND project_id=%s AND region_code=%s""",
            scope,
        ).fetchall()
        proc_rows = db.execute(
            """SELECT processing_id, raw_source_id, recording_id, status,
                   config_reference IS NOT NULL, source_document, created_at
            FROM ingest.mcap_processing_files
            WHERE organization_id=%s AND project_id=%s AND region_code=%s""",
            scope,
        ).fetchall()
        ret_rows = db.execute(
            """SELECT processing_id, plan, completed_at IS NOT NULL
            FROM ingest.mcap_batch_retirements
            WHERE organization_id=%s AND project_id=%s AND region_code=%s""",
            scope,
        ).fetchall()

    target = unwrap_storage_target(storage)
    bucket = getattr(target, "_bucket", None)
    batch_store = (
        OssObjectStorage(bucket.remote)
        if isinstance(bucket, CacheRoutingBucket)
        else target
    )
    head_cache: dict[str, int | None] = {}
    empty_cache: dict[str, bool] = {}

    def _head_ok(object_key: str | None, expected_size: int | None) -> bool:
        if not object_key or expected_size is None:
            return False
        if object_key not in head_cache:
            head = storage.head(object_key)
            head_cache[object_key] = None if head is None else int(head.size)
        return head_cache[object_key] == int(expected_size)

    def _raw_ok(source_doc: object) -> bool:
        if not isinstance(source_doc, dict):
            return False
        return _head_ok(source_doc.get("object_key"), source_doc.get("size"))

    retirements_by_id = {
        pid: (plan, bool(completed)) for pid, plan, completed in ret_rows
    }

    def _batch_empty(pid: str) -> bool:
        if pid in empty_cache:
            return empty_cache[pid]
        if retirements_by_id.get(pid, (None, False))[1]:
            empty_cache[pid] = True
            return True
        prefix = batch_prefix(scope, pid)
        empty_cache[pid] = not any(batch_store.list_object_keys(prefix))
        return empty_cache[pid]

    assets_by_upload: dict[str, list[RecordingAsset]] = {}
    for upload_id, asset_doc in asset_rows:
        assets_by_upload.setdefault(upload_id, []).append(
            RecordingAsset.model_validate(asset_doc)
        )

    rec_by_upload: dict[str, tuple[str, str, str | None]] = {}
    for rec_id, rec_upload_id, rec_status, superseded_by in rec_rows:
        if rec_upload_id:
            rec_by_upload[rec_upload_id] = (rec_id, rec_status, superseded_by)

    latest_ready_by_raw: dict[str, tuple[object, str]] = {}
    for pid, raw_id, _rec_id, p_status, _has_cfg, _src, created_at in proc_rows:
        if raw_id and p_status == "READY":
            rank = (created_at, pid)
            if raw_id not in latest_ready_by_raw or rank > latest_ready_by_raw[raw_id]:
                latest_ready_by_raw[raw_id] = rank

    superseded_pids: set[str] = set(retirements_by_id)
    proc_by_rec: dict[str, list[tuple[str, str, bool, object, bool]]] = {}
    proc_by_uid: dict[str, tuple[str, str, bool, object, bool]] = {}
    for pid, raw_id, rec_id, p_status, has_cfg, src_doc, created_at in proc_rows:
        is_superseded = pid in retirements_by_id
        if raw_id and raw_id in latest_ready_by_raw:
            best_created, best_pid = latest_ready_by_raw[raw_id]
            if pid != best_pid and (created_at, pid) < (best_created, best_pid):
                is_superseded = True
        if is_superseded:
            superseded_pids.add(pid)
        entry = (pid, p_status, bool(has_cfg), src_doc, is_superseded)
        if rec_id:
            proc_by_rec.setdefault(rec_id, []).append(entry)
        uid_guess = str(uuid5(NAMESPACE_URL, "native-mcap:" + pid))
        proc_by_uid[uid_guess] = entry

    resolvers: dict[str, Callable[[], bool]] = {}
    seen_uploads: set[str] = set()
    for uid_str, doc in uploads_rows:
        seen_uploads.add(uid_str)
        upload = RecordingUpload.model_validate(doc)
        u_assets = assets_by_upload.get(uid_str, ())
        rec_info = rec_by_upload.get(uid_str)
        procs = list(proc_by_rec.get(rec_info[0], ())) if rec_info else []
        if not procs and uid_str in proc_by_uid:
            procs = [proc_by_uid[uid_str]]

        is_dead = False
        if rec_info is not None:
            _, rec_status, superseded_by = rec_info
            if rec_status == "QC_FAILED" or superseded_by is not None:
                is_dead = True
        if any(p_status == "FAILED" or is_sup for _, p_status, _, _, is_sup in procs):
            is_dead = True

        def _eval_upload(
            is_dead: bool = is_dead,
            u_assets: list[RecordingAsset] | tuple = u_assets,
            procs: list[tuple[str, str, bool, object, bool]] = procs,
        ) -> bool:
            if is_dead:
                all_assets_ok = bool(u_assets) and all(
                    _head_ok(a.object_key, a.manifest.size) for a in u_assets
                )
                return (
                    any(_raw_ok(src_doc) for _, _, _, src_doc, _ in procs)
                    or all_assets_ok
                    or any(_batch_empty(pid) for pid, _, _, _, _ in procs)
                )
            if procs:
                ready_cfgs = [
                    src_doc
                    for _, p_status, has_cfg, src_doc, is_sup in procs
                    if p_status == "READY" and has_cfg and not is_sup
                ]
                if ready_cfgs:
                    return any(_raw_ok(src_doc) for src_doc in ready_cfgs)
                if all(p_status != "READY" for _, p_status, _, _, _ in procs):
                    return False
                return bool(u_assets) and all(
                    _head_ok(a.object_key, a.manifest.size) for a in u_assets
                )
            return bool(u_assets) and all(
                _head_ok(a.object_key, a.manifest.size) for a in u_assets
            )

        for asset in u_assets:
            if asset.manifest.role != "RAW_VIDEO":
                continue
            for selected in (True, False):
                base = preview_key(upload, asset, u_assets, selected=selected)
                resolvers[base] = _eval_upload

    src_by_pid = {p: s for p, _, _, _, _, s, _ in proc_rows}
    for pid, plan, completed in ret_rows:
        if not isinstance(plan, list):
            continue
        src_doc = src_by_pid.get(pid)

        def _eval_retirement(
            completed: bool = completed,
            src_doc: object = src_doc,
            pid: str = pid,
        ) -> bool:
            return bool(completed) or _raw_ok(src_doc) or _batch_empty(pid)

        for item in plan:
            if isinstance(item, dict) and isinstance(item.get("key"), str):
                item_key = item["key"]
                if item_key.startswith("recording-previews/"):
                    resolvers[item_key.removesuffix(".json")] = _eval_retirement

    unmapped_rows: list[tuple[str, str, object, bool]] = []
    for pid, _raw_id, rec_id, p_status, _has_cfg, src_doc, _created in proc_rows:
        uid_guess = str(uuid5(NAMESPACE_URL, "native-mcap:" + pid))
        if uid_guess in seen_uploads and rec_id is not None:
            continue
        is_dead = p_status == "FAILED" or pid in superseded_pids
        unmapped_rows.append((pid, p_status, src_doc, is_dead))

    state = _RecordingEligibilityState(
        resolvers=resolvers,
        unmapped_rows=unmapped_rows,
        target=target,
        scope=scope,
        is_raw_ok=_raw_ok,
        is_batch_empty=_batch_empty,
    )
    return _LazyEligibilityMap(state), _LazyAllowUnmapped(state)
