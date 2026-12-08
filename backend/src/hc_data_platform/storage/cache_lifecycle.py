"""Scoped, policy-controlled expiry of reconstructible preview and delivery caches."""

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from hc_data_platform.continuous_recordings.cache_lifecycle import ProcessingCacheLifecycle
from hc_data_platform.core.context import current_request_context
from hc_data_platform.episode_store.models import DataVersionRef, digest
from hc_data_platform.episode_store.service import EpisodePackageService
from hc_data_platform.object_storage.providers import OssObjectStorage

from .cache_policy import select_policy
from .local_cache import CacheRoutingBucket, cleanup_cache_for, unwrap_storage_target
from .models import LifecycleAuditEvent, LifecyclePolicyAction
from .superseded_batches import SupersededBatches

ACTIONS = {
    "recording-previews": LifecyclePolicyAction.CLEAN_RECORDING_PREVIEWS,
    "episode-previews": LifecyclePolicyAction.CLEAN_EPISODE_PREVIEWS,
    "episode-deliveries": LifecyclePolicyAction.CLEAN_EXPORT_ARCHIVES,
}
ORPHAN_SWEEP_ACTIONS = (
    LifecyclePolicyAction.CLEAN_PROCESSING_STAGING,
    LifecyclePolicyAction.CLEAN_RECORDING_PREVIEWS,
    LifecyclePolicyAction.CLEAN_EPISODE_PREVIEWS,
    LifecyclePolicyAction.CLEAN_EXPORT_ARCHIVES,
    LifecyclePolicyAction.CLEAN_PROCESSING_CACHE,
)
logger = logging.getLogger(__name__)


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


class CacheLifecycle:
    def __init__(
        self, connections, storage, repository, *, clock=lambda: datetime.now(timezone.utc)
    ):
        self.connections, self.storage, self.repository, self.clock = (
            connections,
            storage,
            repository,
            clock,
        )
        self._processing_lifecycle = ProcessingCacheLifecycle(
            connections, storage, repository, clock=clock
        )
        self._cycle_recording_previews = None

    def __call__(self, raw_scope):
        scope = tuple(raw_scope.split("/"))
        context = current_request_context()
        if scope != (context.organization_id, context.project_id, context.region_code):
            raise PermissionError("cache retention requires the exact scope")
        # Inventory workers bind the tenant before constructing storage-specific cleaners.
        SupersededBatches(self.connections, self.storage, self.repository, clock=self.clock).sweep(
            scope
        )
        self._processing_lifecycle(raw_scope)
        self._cycle_recording_previews = {}
        try:
            cache = cleanup_cache_for(self.storage)
            if cache is not None:
                for kind, action in ACTIONS.items():
                    policy = select_policy(self.repository, scope[1], action)
                    if policy is None:
                        continue
                    for path in (cache.root / kind).glob("*/meta.json"):
                        try:
                            meta = json.loads(path.read_text())
                            if (
                                not _owner_matches_scope(meta, scope)
                                or cache.directory(meta["key"]) != path.parent
                            ):
                                continue
                            cutoff = self.clock().timestamp() - policy.minimum_age_days * 86400
                            if path.stat().st_mtime > cutoff:
                                continue
                            if not self.rebuildable(scope, kind, meta["key"]):
                                continue
                            with cache.lock(meta["key"]):
                                current = select_policy(self.repository, scope[1], action)
                                if (
                                    current is None
                                    or path.stat().st_mtime
                                    > self.clock().timestamp() - current.minimum_age_days * 86400
                                ):
                                    continue
                                last_use = path.stat().st_mtime
                                if meta.get("remote"):
                                    self.storage.delete_object(meta["key"])
                                cache.remove_directory(path.parent)
                                self.audit(scope, current, meta["key"], meta["size"], last_use)
                        except FileNotFoundError:
                            continue
                        except Exception:
                            logger.exception("cache retained: lifecycle or rebuild guard failed")
                self._sweep_orphans(scope, cache)
            self._sweep_remote(scope)
            self.test_copies(scope)
        finally:
            self._cycle_recording_previews = None

    def _sweep_orphans(self, scope, cache) -> None:
        policy = next(
            (
                p
                for action in ORPHAN_SWEEP_ACTIONS
                if (p := select_policy(self.repository, scope[1], action)) is not None
            ),
            None,
        )
        if policy is None or not hasattr(cache, "sweep_orphans"):
            return
        try:
            stats = cache.sweep_orphans()
        except OSError as exc:
            logger.warning("cache orphan sweep skipped (%s)", type(exc).__name__)
            return
        if (
            stats.get("orphan_overflow_bytes", 0) > 0
            or stats.get("orphan_overflow_files", 0) > 0
            or stats.get("orphan_uploads", 0) > 0
            or stats.get("orphan_work_dirs", 0) > 0
        ):
            self.repository.append_audit(
                LifecycleAuditEvent(
                    audit_id=str(uuid4()),
                    project_id=scope[1],
                    policy_id=policy.policy_id,
                    actor_id="storage-inventory-worker",
                    action="storage.cache_orphans.expired",
                    request_id=str(uuid4()),
                    details={
                        "cache_action": policy.action.value,
                        "reclaimed_bytes": stats.get("orphan_overflow_bytes", 0),
                        "policy_version": policy.version,
                        **stats,
                    },
                )
            )

    def _remote_target(self):
        target = unwrap_storage_target(self.storage)
        bucket = getattr(target, "_bucket", None)
        if isinstance(bucket, CacheRoutingBucket):
            if not bucket.remote_only:
                return None, None
            return bucket.remote, OssObjectStorage(bucket.remote)
        if bucket is not None and hasattr(bucket, "list_objects_v2"):
            return bucket, target
        return None, None

    def _list_remote(self, remote_bucket, prefix: str):
        token = ""
        while True:
            page = remote_bucket.list_objects_v2(
                prefix=prefix, continuation_token=token, max_keys=1000
            )
            for item in getattr(page, "object_list", ()):
                key = getattr(item, "key", "")
                if not key or key.endswith("/"):
                    continue
                yield key, int(getattr(item, "size", 0)), _epoch_seconds(
                    getattr(item, "last_modified", None)
                )
            if not getattr(page, "is_truncated", False):
                break
            next_token = getattr(page, "next_continuation_token", "")
            if not next_token or next_token == token:
                break
            token = next_token

    def _sweep_remote(self, scope: tuple[str, str, str]) -> None:
        remote_bucket, remote_store = self._remote_target()
        if remote_bucket is None or remote_store is None:
            return
        scope_prefix = "/".join(scope)
        candidates: list[tuple[str, LifecyclePolicyAction, str, int, float | None]] = []

        rec_policy = select_policy(
            self.repository, scope[1], LifecyclePolicyAction.CLEAN_RECORDING_PREVIEWS
        )
        if rec_policy is not None:
            for key, size, modified in self._list_remote(
                remote_bucket, f"recording-previews/{scope_prefix}/"
            ):
                candidates.append(
                    (
                        "recording-previews",
                        LifecyclePolicyAction.CLEAN_RECORDING_PREVIEWS,
                        key,
                        size,
                        modified,
                    )
                )

        del_policy = select_policy(
            self.repository, scope[1], LifecyclePolicyAction.CLEAN_EXPORT_ARCHIVES
        )
        if del_policy is not None:
            for key, size, modified in self._list_remote(
                remote_bucket, f"episode-deliveries/{digest(scope)}/"
            ):
                candidates.append(
                    (
                        "episode-deliveries",
                        LifecyclePolicyAction.CLEAN_EXPORT_ARCHIVES,
                        key,
                        size,
                        modified,
                    )
                )

        ep_policy = select_policy(
            self.repository, scope[1], LifecyclePolicyAction.CLEAN_EPISODE_PREVIEWS
        )
        if ep_policy is not None and self.connections is not None:
            with self.connections() as db:
                rows = db.execute(
                    """SELECT receipt->>'object_key', updated_at
                    FROM episode_store.media_previews
                    WHERE organization_id=%s AND project_id=%s AND region_code=%s
                      AND status='READY' AND receipt->>'object_key' IS NOT NULL""",
                    scope,
                ).fetchall()
            seen_ep: set[str] = set()
            for key, updated_at in rows:
                if not key or key in seen_ep:
                    continue
                seen_ep.add(key)
                head = remote_store.head(key)
                if head is None:
                    continue
                modified = None
                try:
                    raw_meta = remote_bucket.get_object_meta(key)
                    modified = _epoch_seconds(getattr(raw_meta, "last_modified", None))
                except Exception:
                    modified = None
                if modified is None:
                    modified = _epoch_seconds(updated_at)
                candidates.append(
                    (
                        "episode-previews",
                        LifecyclePolicyAction.CLEAN_EPISODE_PREVIEWS,
                        key,
                        int(head.size),
                        modified,
                    )
                )

        for kind, action, key, size, modified in candidates:
            try:
                current = select_policy(self.repository, scope[1], action)
                if current is None or modified is None:
                    continue
                cutoff = self.clock().timestamp() - current.minimum_age_days * 86400
                if modified > cutoff:
                    continue
                if not self.rebuildable(scope, kind, key):
                    continue
                current = select_policy(self.repository, scope[1], action)
                if current is None:
                    continue
                remote_store.delete_object(key)
                self.audit(scope, current, key, size, modified)
            except Exception:
                logger.exception("remote cache retained: lifecycle or rebuild guard failed")

    def available(self, packages, data):
        package = packages.files.open(data.identity, data.data_version_id)
        from hc_data_platform.episode_store.native_reference import ready

        if package.receipt.data != data or not ready(package, self.storage):
            return False
        return all(
            (head := self.storage.head(f"{data.package_prefix}/{entry.path}")) is not None
            and head.size == entry.size
            for entry in package.entries.values()
        )

    def _has_active_delivery_job(self, scope: tuple[str, str, str]) -> bool:
        with self.connections() as db:
            row = db.execute(
                """SELECT 1 FROM episode_store.delivery_jobs
                WHERE organization_id=%s AND project_id=%s AND region_code=%s
                  AND status IN ('PENDING', 'QUEUED', 'RUNNING')
                LIMIT 1""",
                scope,
            ).fetchone()
        return row is not None

    def rebuildable(self, scope, kind, key):
        if kind == "recording-previews":
            return self.recording_rebuildable(scope, key)
        if kind == "episode-deliveries" and _is_delivery_part_key(key):
            if key.split("/")[1] != digest(scope):
                return False
            return not self._has_active_delivery_job(scope)
        with TemporaryDirectory(prefix="lifecycle-verify-") as temp:
            packages = EpisodePackageService(self.connections, self.storage, Path(temp))
            try:
                if kind == "episode-deliveries":
                    from hc_data_platform.episode_store.delivery_repository import public_job

                    row = packages.deliveries.repository.get_job(key.split("/")[2])
                    if row["status"] != "READY" or row["artifact_key"] != key:
                        return False
                    plan = public_job(row).plan
                    return self.annotations_available(packages, plan) and all(
                        self.available(packages, m.data) for m in plan.members
                    )
                if kind == "episode-previews":
                    with self.connections() as db:
                        rows = db.execute(
                            """SELECT receipt FROM episode_store.media_previews
                            WHERE organization_id=%s AND project_id=%s AND region_code=%s
                            AND data_version_id=%s AND status='READY' """,
                            (*scope, key.split("/")[2]),
                        ).fetchall()
                    return bool(rows) and all(
                        self.available(packages, DataVersionRef.model_validate(r[0]["data"]))
                        for r in rows
                    )
                return self.recording_rebuildable(scope, key)

            finally:
                packages.close()

    def audit(self, scope, policy, key, size, last_use):
        self.repository.append_audit(
            LifecycleAuditEvent(
                audit_id=str(uuid4()),
                project_id=scope[1],
                policy_id=policy.policy_id,
                actor_id="storage-inventory-worker",
                action="storage.cache.expired",
                request_id=str(uuid4()),
                details={
                    "cache_action": policy.action.value,
                    "object_key": key,
                    "reclaimed_bytes": size,
                    "policy_version": policy.version,
                    "minimum_age_days": policy.minimum_age_days,
                    "last_used_at": datetime.fromtimestamp(last_use, timezone.utc).isoformat(),
                    "source_available": True,
                },
            )
        )

    def test_copies(self, scope):
        policy = select_policy(
            self.repository, scope[1], LifecyclePolicyAction.CLEAN_OSS_TEST_COPIES
        )
        if policy is None:
            return
        from hc_data_platform.object_storage.immutable import verify_object

        with self.connections() as db:
            rows = db.execute(
                """SELECT object_key,original_key,size_bytes,sha256,created_at
                FROM storage.cache_test_copies
                WHERE organization_id=%s AND project_id=%s AND region_code=%s
                AND deleted_at IS NULL""",
                scope,
            ).fetchall()
        for key, original, size, checksum, created in rows:
            current = select_policy(
                self.repository, scope[1], LifecyclePolicyAction.CLEAN_OSS_TEST_COPIES
            )
            if (
                current is None
                or created.timestamp() > self.clock().timestamp() - current.minimum_age_days * 86400
            ):
                continue
            if not key.startswith("oss-smoke/") or not original.startswith("raw/"):
                continue
            verify_object(self.storage, original, size, checksum)
            if self.storage.head(key) is not None:
                verify_object(self.storage, key, size, checksum)
                current = select_policy(
                    self.repository, scope[1], LifecyclePolicyAction.CLEAN_OSS_TEST_COPIES
                )
                if (
                    current is None
                    or created.timestamp()
                    > self.clock().timestamp() - current.minimum_age_days * 86400
                ):
                    continue
                self.storage.delete_object(key)
            with self.connections() as db:
                db.execute(
                    """UPDATE storage.cache_test_copies SET deleted_at=now()
                    WHERE organization_id=%s AND project_id=%s
                      AND region_code=%s AND object_key=%s""",
                    (*scope, key),
                )
            self.audit(scope, current, key, size, created.timestamp())

    def _load_recording_preview_eligibility(self, scope):
        from uuid import NAMESPACE_URL, uuid5

        from hc_data_platform.continuous_recordings.asset_models import (
            RecordingAsset,
            RecordingUpload,
        )
        from hc_data_platform.continuous_recordings.previews import preview_key

        from .superseded_batches import batch_prefix, old_previews, receipt

        if self.connections is None:
            return {}, False

        with self.connections() as db:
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

        target = unwrap_storage_target(self.storage)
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
                head = self.storage.head(object_key)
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

        eligibility: dict[str, bool] = {}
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

            if is_dead:
                all_assets_ok = bool(u_assets) and all(
                    _head_ok(a.object_key, a.manifest.size) for a in u_assets
                )
                eligible = (
                    any(_raw_ok(src_doc) for _, _, _, src_doc, _ in procs)
                    or all_assets_ok
                    or any(_batch_empty(pid) for pid, _, _, _, _ in procs)
                )
            elif procs:
                ready_cfgs = [
                    src_doc
                    for _, p_status, has_cfg, src_doc, is_sup in procs
                    if p_status == "READY" and has_cfg and not is_sup
                ]
                if ready_cfgs:
                    eligible = any(_raw_ok(src_doc) for src_doc in ready_cfgs)
                elif all(p_status != "READY" for _, p_status, _, _, _ in procs):
                    eligible = False
                else:
                    eligible = bool(u_assets) and all(
                        _head_ok(a.object_key, a.manifest.size) for a in u_assets
                    )
            else:
                eligible = bool(u_assets) and all(
                    _head_ok(a.object_key, a.manifest.size) for a in u_assets
                )

            for asset in u_assets:
                if asset.manifest.role != "RAW_VIDEO":
                    continue
                for selected in (True, False):
                    base = preview_key(upload, asset, u_assets, selected=selected)
                    eligibility[base] = eligible

        src_by_pid = {p: s for p, _, _, _, _, s, _ in proc_rows}
        for pid, plan, completed in ret_rows:
            if not isinstance(plan, list):
                continue
            src_doc = src_by_pid.get(pid)
            plan_ok = bool(completed) or _raw_ok(src_doc) or _batch_empty(pid)
            for item in plan:
                if isinstance(item, dict) and isinstance(item.get("key"), str):
                    item_key = item["key"]
                    if item_key.startswith("recording-previews/"):
                        eligibility[item_key.removesuffix(".json")] = plan_ok

        has_retired_receiptless_dead = False
        has_unregistered_active = False
        for pid, _raw_id, rec_id, p_status, _has_cfg, src_doc, _created in proc_rows:
            uid_guess = str(uuid5(NAMESPACE_URL, "native-mcap:" + pid))
            if uid_guess in seen_uploads and rec_id is not None:
                continue
            is_dead = p_status == "FAILED" or pid in superseded_pids
            parsed_receipt = None
            try:
                parsed_receipt = receipt(target, batch_prefix(scope, pid))
            except Exception:
                parsed_receipt = None
            if parsed_receipt is not None:
                p_ok = (_raw_ok(src_doc) or _batch_empty(pid)) if is_dead else False
                for pkey in old_previews(parsed_receipt):
                    eligibility.setdefault(pkey.removesuffix(".json"), p_ok)
            elif is_dead and _batch_empty(pid):
                has_retired_receiptless_dead = True
            elif not is_dead and p_status != "READY":
                has_unregistered_active = True

        allow_unmapped_dead = has_retired_receiptless_dead and not has_unregistered_active
        return eligibility, allow_unmapped_dead

    def recording_rebuildable(self, scope, key):
        scope_key = tuple(scope)
        cache = self._cycle_recording_previews
        if cache is not None:
            if scope_key not in cache:
                cache[scope_key] = self._load_recording_preview_eligibility(scope_key)
            eligibility, allow_unmapped_dead = cache[scope_key]
        else:
            eligibility, allow_unmapped_dead = self._load_recording_preview_eligibility(scope_key)
        base = key.removesuffix(".json")
        if base in eligibility:
            return eligibility[base]
        return allow_unmapped_dead

    def annotations_available(self, packages, plan):
        selections = [getattr(member, "annotation", None) for member in plan.members]
        selections = [selected for selected in selections if selected is not None]
        if not selections:
            return True
        from hc_data_platform.annotation.postgres import PostgresAnnotationRepository
        from hc_data_platform.annotation.revision_files import (
            AnnotationRevisionFileService,
            PostgresRevisionFiles,
        )
        from hc_data_platform.annotation.selections import AnnotationSelections
        from hc_data_platform.annotation.service import AnnotationService
        from hc_data_platform.security import AuthContext

        context = current_request_context()
        org, project, region = context.organization_id, context.project_id, context.region_code
        auth = AuthContext(
            subject_id="cache-lifecycle-worker",
            service_identity=True,
            capabilities=frozenset({"annotation_task.read", "export.download"}),
            organization_ids=frozenset({org}),
            project_ids=frozenset({project}),
            region_codes=frozenset({region}),
            scope_pairs=frozenset({(project, region)}),
            organization_scope_triples=frozenset({(org, project, region)}),
        )
        files = AnnotationRevisionFileService(
            AnnotationService(PostgresAnnotationRepository(self.connections)),
            PostgresRevisionFiles(self.connections),
            self.storage,
        )
        service = AnnotationSelections(files, packages.files)
        for selected in selections:
            service.snapshot_for_plan(selected, auth)
        return True

    def upload_assets_available(self, scope, key):
        from hc_data_platform.continuous_recordings.asset_models import (
            RecordingAsset,
            RecordingUpload,
        )
        from hc_data_platform.continuous_recordings.previews import preview_key

        with self.connections() as db:
            uploads = db.execute(
                """SELECT upload_id,upload_document FROM ingest.recording_uploads
                WHERE organization_id=%s AND project_id=%s AND region_code=%s""",
                scope,
            ).fetchall()
            for ident, document in uploads:
                upload = RecordingUpload.model_validate(document)
                assets = [
                    RecordingAsset.model_validate(r[0])
                    for r in db.execute(
                        """SELECT asset_document FROM ingest.recording_upload_assets
                    WHERE organization_id=%s AND project_id=%s AND region_code=%s AND upload_id=%s
                    AND status='COMMITTED'""",
                        (*scope, ident),
                    ).fetchall()
                ]
                if any(
                    key.removesuffix(".json")
                    == preview_key(upload, asset, assets, selected=selected)
                    for asset in assets
                    if asset.manifest.role == "RAW_VIDEO"
                    for selected in (True, False)
                ):
                    return bool(assets) and all(
                        (h := self.storage.head(a.object_key)) is not None
                        and h.size == a.manifest.size
                        for a in assets
                    )
        return False
