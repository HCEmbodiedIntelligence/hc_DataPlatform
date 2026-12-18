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

from .cache.recording_eligibility import (
    _advance_cursor,
    _epoch_seconds,
    _is_delivery_part_key,
    _is_missing_episode_error,
    _owner_matches_scope,
    _slice_with_cursor,
    load_recording_preview_eligibility,
)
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
        self._cycle_episode_available: dict[tuple[str, str, str, str, str], bool] | None = None
        self._local_sweep_cursor: dict[tuple[tuple[str, str, str], str], int] = {}
        self._remote_sweep_cursor: dict[tuple[tuple[str, str, str], str], int] = {}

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
        self._cycle_episode_available = {}
        try:
            cache = cleanup_cache_for(self.storage)
            if cache is not None:
                for kind, action in ACTIONS.items():
                    policy = select_policy(self.repository, scope[1], action)
                    if policy is None:
                        continue
                    cutoff = self.clock().timestamp() - policy.minimum_age_days * 86400
                    local_candidates: list[tuple[float, Path, dict]] = []
                    for path in (cache.root / kind).glob("*/meta.json"):
                        try:
                            meta = json.loads(path.read_text())
                            if (
                                not _owner_matches_scope(meta, scope)
                                or cache.directory(meta["key"]) != path.parent
                            ):
                                continue
                            mtime = path.stat().st_mtime
                            if mtime > cutoff:
                                continue
                            local_candidates.append((mtime, path, meta))
                        except FileNotFoundError:
                            continue
                        except Exception:
                            logger.exception("cache retained: lifecycle or rebuild guard failed")
                    local_candidates.sort(key=lambda item: item[0])
                    cursor_key = (scope, kind)
                    batch, start = _slice_with_cursor(
                        local_candidates, self._local_sweep_cursor, cursor_key
                    )
                    deleted = 0
                    for _mtime, path, meta in batch:
                        try:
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
                                deleted += 1
                        except FileNotFoundError:
                            continue
                        except Exception:
                            logger.exception("cache retained: lifecycle or rebuild guard failed")
                    _advance_cursor(
                        self._local_sweep_cursor,
                        cursor_key,
                        len(local_candidates),
                        len(batch),
                        start,
                        deleted,
                    )
                self._sweep_orphans(scope, cache)
            self._sweep_remote(scope)
            self.test_copies(scope)
        finally:
            self._cycle_recording_previews = None
            self._cycle_episode_available = None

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

    def _package_list_bucket(self):
        target = unwrap_storage_target(self.storage)
        bucket = getattr(target, "_bucket", None)
        if isinstance(bucket, CacheRoutingBucket):
            bucket = bucket.remote
        if bucket is not None and hasattr(bucket, "list_objects_v2"):
            return bucket
        return None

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
        kind_batches: list[
            tuple[str, LifecyclePolicyAction, object, list[tuple[str, int, float | None]]]
        ] = []

        rec_policy = select_policy(
            self.repository, scope[1], LifecyclePolicyAction.CLEAN_RECORDING_PREVIEWS
        )
        if rec_policy is not None:
            rec_items = list(
                self._list_remote(remote_bucket, f"recording-previews/{scope_prefix}/")
            )
            kind_batches.append(
                (
                    "recording-previews",
                    LifecyclePolicyAction.CLEAN_RECORDING_PREVIEWS,
                    rec_policy,
                    rec_items,
                )
            )

        del_policy = select_policy(
            self.repository, scope[1], LifecyclePolicyAction.CLEAN_EXPORT_ARCHIVES
        )
        if del_policy is not None:
            del_items = list(
                self._list_remote(remote_bucket, f"episode-deliveries/{digest(scope)}/")
            )
            kind_batches.append(
                (
                    "episode-deliveries",
                    LifecyclePolicyAction.CLEAN_EXPORT_ARCHIVES,
                    del_policy,
                    del_items,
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
            ep_by_key: dict[str, float | None] = {}
            for key, updated_at in rows:
                if key and key not in ep_by_key:
                    ep_by_key[key] = _epoch_seconds(updated_at)
            ep_items: list[tuple[str, int, float | None]] = []
            if ep_by_key:
                for key, size, modified in self._list_remote(remote_bucket, "episode-previews/"):
                    if key not in ep_by_key:
                        continue
                    eff_modified = modified if modified is not None else ep_by_key[key]
                    ep_items.append((key, size, eff_modified))
            kind_batches.append(
                (
                    "episode-previews",
                    LifecyclePolicyAction.CLEAN_EPISODE_PREVIEWS,
                    ep_policy,
                    ep_items,
                )
            )

        for kind, action, policy, items in kind_batches:
            cutoff = self.clock().timestamp() - policy.minimum_age_days * 86400
            expired = [
                (key, size, modified)
                for key, size, modified in items
                if modified is not None and modified <= cutoff
            ]
            expired.sort(key=lambda item: item[2])
            cursor_key = (scope, kind)
            batch, start = _slice_with_cursor(
                expired, self._remote_sweep_cursor, cursor_key
            )
            deleted = 0
            for key, size, modified in batch:
                try:
                    current = select_policy(self.repository, scope[1], action)
                    if current is None:
                        continue
                    if not self.rebuildable(scope, kind, key):
                        continue
                    current = select_policy(self.repository, scope[1], action)
                    if current is None:
                        continue
                    remote_store.delete_object(key)
                    self.audit(scope, current, key, size, modified)
                    deleted += 1
                except Exception:
                    logger.exception("remote cache retained: lifecycle or rebuild guard failed")
            _advance_cursor(
                self._remote_sweep_cursor,
                cursor_key,
                len(expired),
                len(batch),
                start,
                deleted,
            )

    def _check_available(self, packages, data) -> bool:
        package = packages.files.open(data.identity, data.data_version_id)
        from hc_data_platform.episode_store.native_reference import ready

        if package.receipt.data != data or not ready(package, self.storage):
            return False
        prefix = data.package_prefix.rstrip("/")
        list_bucket = self._package_list_bucket()
        if list_bucket is not None:
            listed_sizes = {
                key: size for key, size, _ in self._list_remote(list_bucket, f"{prefix}/")
            }
            if listed_sizes:
                all_present = all(
                    listed_sizes.get(f"{prefix}/{entry.path.lstrip('/')}") == entry.size
                    for entry in package.entries.values()
                )
                if all_present:
                    return True
                raw_bucket = getattr(unwrap_storage_target(self.storage), "_bucket", None)
                if not (
                    isinstance(raw_bucket, CacheRoutingBucket) and not raw_bucket.remote_only
                ):
                    return False
        return all(
            (head := self.storage.head(f"{data.package_prefix}/{entry.path}")) is not None
            and head.size == entry.size
            for entry in package.entries.values()
        )

    def available(self, packages, data):
        cache = self._cycle_episode_available
        cache_key = (
            data.identity.organization_id,
            data.identity.project_id,
            data.identity.region_code,
            data.identity.dataset_id,
            data.data_version_id,
        )
        if cache is not None and cache_key in cache:
            return cache[cache_key]
        try:
            ok = self._check_available(packages, data)
        except Exception as exc:
            if not _is_missing_episode_error(exc):
                raise
            ok = False
        if cache is not None:
            cache[cache_key] = ok
        return ok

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
                    seen_dvs: dict[tuple[str, str, str, str, str], DataVersionRef] = {}
                    for (receipt_doc,) in rows:
                        ref = DataVersionRef.model_validate(receipt_doc["data"])
                        dedup_key = (
                            ref.identity.organization_id,
                            ref.identity.project_id,
                            ref.identity.region_code,
                            ref.identity.dataset_id,
                            ref.data_version_id,
                        )
                        seen_dvs.setdefault(dedup_key, ref)
                    return bool(seen_dvs) and all(
                        self.available(packages, ref) for ref in seen_dvs.values()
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
                    "last_used_at": datetime.fromtimestamp(last_use, tz=timezone.utc).isoformat(),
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
            cutoff_ts = self.clock().timestamp()
            if (
                current is None
                or created.timestamp() > cutoff_ts - current.minimum_age_days * 86400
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
        return load_recording_preview_eligibility(self.connections, self.storage, scope)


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
        return bool(allow_unmapped_dead)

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
