"""Lifecycle-configured expiry of verified, reconstructible processing caches."""

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from hc_data_platform.core.context import current_request_context
from hc_data_platform.episode_store.service import EpisodePackageService
from hc_data_platform.storage.models import (
    LifecycleAuditEvent,
    LifecyclePolicyAction,
    LifecyclePolicyState,
)

from .retention import retire_recording

MAX_SLICED_RETIRE_BATCH = 40
logger = logging.getLogger(__name__)


def enabled_policy(repository, project_id):
    policies = [
        p
        for p in repository.all_policies(project_id=project_id)
        if p.action is LifecyclePolicyAction.CLEAN_PROCESSING_CACHE
        and p.state is LifecyclePolicyState.ENABLED
    ]
    return max(policies, key=lambda p: (p.minimum_age_days, p.priority, p.policy_id), default=None)


def expired(policy, completed_at, now):
    return (
        policy is not None
        and policy.state is LifecyclePolicyState.ENABLED
        and policy.action is LifecyclePolicyAction.CLEAN_PROCESSING_CACHE
        and completed_at is not None
        and completed_at <= now - timedelta(days=policy.minimum_age_days)
    )


class ProcessingCacheLifecycle:
    def __init__(
        self, connections, storage, repository, *, clock=lambda: datetime.now(timezone.utc)
    ):
        self.connections, self.storage, self.repository, self.clock = (
            connections,
            storage,
            repository,
            clock,
        )
        self._cursor = {}
        self._failed_cursor = {}
        self._qc_failed_cursor = {}
        self._empty_retired = set()
        self.sliced_batch_size = MAX_SLICED_RETIRE_BATCH

    def authorize(self, scope, recording_id):
        context = current_request_context()
        if tuple(scope) != (context.organization_id, context.project_id, context.region_code):
            raise PermissionError("processing cache policy requires the exact scope")
        policy = enabled_policy(self.repository, scope[1])
        if policy is None:
            return None
        with self.connections() as db:
            row = db.execute(
                """SELECT max(e.updated_at)
                FROM ingest.continuous_recordings r
                JOIN ingest.recording_episode_processing e
                USING (organization_id,project_id,region_code,recording_id)
                WHERE r.organization_id=%s AND r.project_id=%s AND r.region_code=%s
                AND r.recording_id=%s AND r.status='SLICED'
                AND r.current_revision=r.finalized_revision
                GROUP BY r.recording_id
                HAVING bool_and(e.status='READY' AND e.data_ref IS NOT NULL)""",
                (*scope, recording_id),
            ).fetchone()
        if row is None or not expired(policy, row[0], self.clock()):
            return None
        return {
            "policy_id": policy.policy_id,
            "policy_version": policy.version,
            "minimum_age_days": policy.minimum_age_days,
            "completed_at": row[0].isoformat(),
        }

    def __call__(self, raw_scope):
        scope = tuple(raw_scope.split("/"))
        if enabled_policy(self.repository, scope[1]) is None:
            return
        with self.connections() as db:
            rows = db.execute(
                """SELECT r.recording_id FROM ingest.continuous_recordings r
                WHERE r.organization_id=%s AND r.project_id=%s AND r.region_code=%s
                AND r.status='SLICED'
                AND EXISTS (
                    SELECT 1 FROM ingest.recording_upload_assets a
                    WHERE a.organization_id=r.organization_id
                      AND a.project_id=r.project_id
                      AND a.region_code=r.region_code
                      AND a.upload_id=r.recording_upload_id
                      AND a.status='COMMITTED'
                      AND a.multipart_upload_id='platform-derived'
                      AND (
                          a.asset_path IN (
                              'source/selected.mcap',
                              'source/normalization.json',
                              'restored.mcap'
                          )
                          OR (
                              starts_with(a.asset_path, 'videos/')
                              AND right(a.asset_path, 4) = '.mp4'
                          )
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM ingest.recording_cache_retirements c
                          WHERE (c.organization_id,c.project_id,c.region_code,c.object_key)
                              = (a.organization_id,a.project_id,a.region_code,a.object_key)
                      )
                )
                ORDER BY r.recording_id""",
                scope,
            ).fetchall()
        ids = [
            row[0]
            for row in rows
            if ("sliced_retained", *scope, row[0]) not in self._empty_retired
        ]
        self.retire_failed(scope)
        self.retire_qc_failed(scope)
        if not ids:
            self._cursor.pop(raw_scope, None)
            return
        start = self._cursor.get(raw_scope, 0) % len(ids)
        batch_size = min(self.sliced_batch_size, len(ids))
        newly_skipped: set[str] = set()
        for offset in range(batch_size):
            recording_id = ids[(start + offset) % len(ids)]
            try:
                if self.authorize(scope, recording_id) is None:
                    continue
                with TemporaryDirectory(prefix="cache-lifecycle-") as temporary:
                    packages = EpisodePackageService(
                        self.connections, self.storage, Path(temporary)
                    )
                    try:
                        retired = retire_recording(
                            self.connections,
                            self.storage,
                            packages,
                            scope,
                            recording_id,
                            authorize=self.authorize,
                            on_deleted=lambda item: self.audit(scope, item),
                        )
                    finally:
                        packages.close()
                if not retired:
                    self._empty_retired.add(("sliced_retained", *scope, recording_id))
                    newly_skipped.add(recording_id)
            except ValueError as exc:
                self._empty_retired.add(("sliced_retained", *scope, recording_id))
                newly_skipped.add(recording_id)
                logger.debug(
                    "processing cache retained (%s)",
                    exc,
                    extra={"recording_id": recording_id},
                )
            except Exception:
                logger.exception(
                    "processing cache retained: verification or policy guard did not pass",
                    extra={"recording_id": recording_id},
                )
        next_idx = (start + batch_size) % len(ids)
        self._cursor[raw_scope] = sum(1 for i in range(next_idx) if ids[i] not in newly_skipped)

    def audit(self, scope, item):
        policy = item["lifecycle"]
        self.repository.append_audit(
            LifecycleAuditEvent(
                audit_id=str(uuid4()),
                project_id=scope[1],
                policy_id=policy["policy_id"],
                actor_id="storage-inventory-worker",
                action=item.get("audit_action", "storage.processing_cache.expired"),
                request_id=str(uuid4()),
                details={
                    "recording_id": item["recording_id"],
                    "object_key": item["key"],
                    "reclaimed_bytes": item["size"],
                    "policy_version": policy["policy_version"],
                    "minimum_age_days": policy["minimum_age_days"],
                    "rebuild_verified": item.get("rebuild_verified", True),
                    "raw_verified": True,
                },
            )
        )

    def retire_failed(self, scope):
        """Unregistered failures expire from their last failure time, preserving Raw."""
        from types import SimpleNamespace

        from hc_data_platform.lerobot_imports.mcap_retention import purge_failed
        from hc_data_platform.object_storage.providers import OssObjectStorage
        from hc_data_platform.storage.local_cache import (
            CacheRoutingBucket,
            cleanup_cache_for,
            unwrap_storage_target,
        )
        from hc_data_platform.storage.superseded_batches import old_previews, receipt

        policy = enabled_policy(self.repository, scope[1])
        if policy is None:
            return
        cutoff = self.clock() - timedelta(days=policy.minimum_age_days)
        with self.connections() as db:
            rows = db.execute(
                """SELECT processing_id FROM ingest.mcap_processing_files
                WHERE organization_id=%s AND project_id=%s AND region_code=%s
                AND status IN ('FAILED', 'DISCARDED') AND recording_id IS NULL
                AND updated_at <= %s
                ORDER BY updated_at, processing_id""",
                (*scope, cutoff),
            ).fetchall()
        rows = [
            row
            for row in rows
            if ("failed", *scope, row[0]) not in self._empty_retired
        ]
        if not rows:
            self._failed_cursor.pop(scope, None)
            return

        target = unwrap_storage_target(self.storage)
        bucket = getattr(target, "_bucket", None)
        remote_store = (
            OssObjectStorage(bucket.remote)
            if isinstance(bucket, CacheRoutingBucket)
            else target
        )
        local_cache = cleanup_cache_for(target)

        start = self._failed_cursor.get(scope, 0) % len(rows)
        batch_size = min(300, len(rows))
        batch = [rows[(start + offset) % len(rows)] for offset in range(batch_size)]
        newly_retired: set[str] = set()

        for (ident,) in batch:
            with self.connections() as lock:
                token = "mcap:" + ident
                if not lock.execute(
                    "SELECT pg_try_advisory_lock(hashtextextended(%s,0))", (token,)
                ).fetchone()[0]:
                    continue
                try:

                    def check_eligible(ident=ident):
                        current_policy = enabled_policy(self.repository, scope[1])
                        if current_policy is None:
                            return None
                        with self.connections() as db:
                            row = db.execute(
                                """SELECT updated_at, source_document
                                FROM ingest.mcap_processing_files
                                WHERE organization_id=%s AND project_id=%s AND region_code=%s
                                AND processing_id=%s AND status IN ('FAILED', 'DISCARDED')
                                AND recording_id IS NULL""",
                                (*scope, ident),
                            ).fetchone()
                        if row is None or not expired(current_policy, row[0], self.clock()):
                            return None
                        return current_policy, row[1]

                    def checkpoint(ident=ident):
                        result = check_eligible(ident)
                        if result is None:
                            raise ValueError(
                                "failed cache is inside retention or its lifecycle policy is paused"
                            )
                        return result

                    eligible = check_eligible()
                    if eligible is None:
                        continue
                    current_policy, original = eligible
                    prefix = "/".join(("derived-mcap", *scope, ident)) + "/"
                    parsed_receipt = None
                    try:
                        parsed_receipt = receipt(target, prefix)
                    except Exception:
                        parsed_receipt = None
                    preview_keys = old_previews(parsed_receipt)
                    has_remote = any(remote_store.list_object_keys(prefix))
                    local_keys = (
                        [item.key for item in local_cache.listing(prefix, sweep=False)]
                        if (local_cache is not None and local_cache is not bucket)
                        else []
                    )
                    if local_cache is not None and local_cache is not bucket:
                        for pkey in preview_keys:
                            if pkey not in local_keys:
                                try:
                                    if local_cache.head_object(pkey) is not None:
                                        local_keys.append(pkey)
                                except Exception:
                                    pass
                    if not has_remote and not local_keys:
                        self._empty_retired.add(("failed", *scope, ident))
                        newly_retired.add(ident)
                        continue
                    orig_head = target.head(original["object_key"])
                    if orig_head is None or orig_head.size != original["size"]:
                        raise ValueError("original raw source unavailable or size mismatch")
                    reclaimed = 0
                    if has_remote:
                        reclaimed += purge_failed(
                            SimpleNamespace(connections=self.connections, storage=remote_store),
                            scope,
                            ident,
                            checkpoint=checkpoint,
                        )
                    if local_cache is not None and local_cache is not bucket:
                        for key in dict.fromkeys(local_keys):
                            if key.startswith("raw/"):
                                continue
                            checkpoint()
                            try:
                                meta = local_cache.head_object(key)
                            except Exception:
                                meta = None
                            if meta is not None:
                                local_cache.delete_object(key)
                                reclaimed += int(meta.content_length)
                    self._empty_retired.add(("failed", *scope, ident))
                    newly_retired.add(ident)
                    if reclaimed:
                        self.audit(
                            scope,
                            {
                                "recording_id": None,
                                "key": prefix,
                                "size": reclaimed,
                                "rebuild_verified": False,
                                "audit_action": "storage.failed_processing_cache.expired",
                                "lifecycle": {
                                    "policy_id": current_policy.policy_id,
                                    "policy_version": current_policy.version,
                                    "minimum_age_days": current_policy.minimum_age_days,
                                },
                            },
                        )
                except Exception:
                    logger.warning(
                        "failed processing cache purge deferred",
                        extra={"processing_id": ident},
                        exc_info=True,
                    )
                finally:
                    lock.execute("SELECT pg_advisory_unlock(hashtextextended(%s,0))", (token,))

        next_idx = (start + batch_size) % len(rows)
        self._failed_cursor[scope] = sum(
            1 for i in range(next_idx) if rows[i][0] not in newly_retired
        )

    def retire_qc_failed(self, scope):
        """Expire derived caches of old QC_FAILED recordings while keeping raw/ and DB rows."""
        from hc_data_platform.object_storage.providers import OssObjectStorage
        from hc_data_platform.storage.local_cache import (
            CacheRoutingBucket,
            cleanup_cache_for,
            unwrap_storage_target,
        )
        from hc_data_platform.storage.superseded_batches import old_previews, receipt

        policy = enabled_policy(self.repository, scope[1])
        if policy is None:
            return
        cutoff = self.clock() - timedelta(days=policy.minimum_age_days)
        with self.connections() as db:
            rows = db.execute(
                """SELECT r.recording_id, m.processing_id, m.source_document
                FROM ingest.continuous_recordings r
                JOIN ingest.mcap_processing_files m
                  USING (organization_id, project_id, region_code, recording_id)
                WHERE r.organization_id=%s AND r.project_id=%s AND r.region_code=%s
                  AND r.status='QC_FAILED'
                  AND r.updated_at <= %s
                  AND NOT EXISTS (
                      SELECT 1 FROM ingest.recording_episode_processing e
                      WHERE (e.organization_id,e.project_id,e.region_code,e.recording_id)
                          = (r.organization_id,r.project_id,r.region_code,r.recording_id)
                        AND (e.status NOT IN ('FAILED', 'DISCARDED') OR e.data_ref IS NOT NULL)
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM annotation.annotation_tasks a
                      WHERE (a.organization_id,a.project_id,a.region_code)
                          = (r.organization_id,r.project_id,r.region_code)
                        AND split_part(a.rollout_id, ':', 1) = r.recording_id
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM episode_store.versions v
                      WHERE (v.organization_id,v.project_id,v.region_code)
                          = (r.organization_id,r.project_id,r.region_code)
                        AND split_part(
                          v.input_document->'identity'->>'rollout_id', ':', 1
                      ) = r.recording_id
                  )
                ORDER BY r.updated_at, r.recording_id""",
                (*scope, cutoff),
            ).fetchall()
        rows = [
            row
            for row in rows
            if ("qc_failed", *scope, row[1]) not in self._empty_retired
        ]
        if not rows:
            self._qc_failed_cursor.pop(scope, None)
            return

        target = unwrap_storage_target(self.storage)
        bucket = getattr(target, "_bucket", None)
        remote_store = (
            OssObjectStorage(bucket.remote)
            if isinstance(bucket, CacheRoutingBucket)
            else target
        )
        local_cache = cleanup_cache_for(target)

        start = self._qc_failed_cursor.get(scope, 0) % len(rows)
        batch_size = min(300, len(rows))
        batch = [rows[(start + offset) % len(rows)] for offset in range(batch_size)]
        newly_retired: set[str] = set()

        for recording_id, ident, original in batch:
            with self.connections() as lock:
                token = "mcap:" + ident
                if not lock.execute(
                    "SELECT pg_try_advisory_lock(hashtextextended(%s,0))", (token,)
                ).fetchone()[0]:
                    continue
                try:
                    current_policy = enabled_policy(self.repository, scope[1])
                    if current_policy is None:
                        continue
                    with self.connections() as db:
                        row = db.execute(
                            """SELECT updated_at FROM ingest.continuous_recordings
                            WHERE organization_id=%s AND project_id=%s AND region_code=%s
                              AND recording_id=%s AND status='QC_FAILED' """,
                            (*scope, recording_id),
                        ).fetchone()
                    if row is None or not expired(current_policy, row[0], self.clock()):
                        continue
                    prefix = "/".join(("derived-mcap", *scope, ident)) + "/"
                    parsed_receipt = None
                    try:
                        parsed_receipt = receipt(target, prefix)
                    except Exception:
                        parsed_receipt = None
                    preview_keys = old_previews(parsed_receipt)
                    remote_keys = list(remote_store.list_object_keys(prefix))
                    for pkey in preview_keys:
                        if pkey not in remote_keys:
                            remote_keys.append(pkey)
                    local_keys = (
                        [item.key for item in local_cache.listing(prefix, sweep=False)]
                        if (local_cache is not None and local_cache is not bucket)
                        else []
                    )
                    if local_cache is not None and local_cache is not bucket:
                        for pkey in preview_keys:
                            if pkey not in local_keys:
                                local_keys.append(pkey)
                    existing_remote = []
                    for key in dict.fromkeys(remote_keys):
                        if key.startswith("raw/"):
                            continue
                        head = remote_store.head(key)
                        if head is not None:
                            existing_remote.append((key, head.size))
                    existing_local = []
                    if local_cache is not None and local_cache is not bucket:
                        for key in dict.fromkeys(local_keys):
                            if key.startswith("raw/"):
                                continue
                            try:
                                meta = local_cache.head_object(key)
                            except Exception:
                                meta = None
                            if meta is not None:
                                existing_local.append((key, int(meta.content_length)))
                    if not existing_remote and not existing_local:
                        self._empty_retired.add(("qc_failed", *scope, ident))
                        newly_retired.add(ident)
                        continue
                    if isinstance(original, dict) and original.get("object_key"):
                        orig_head = target.head(original["object_key"])
                        if orig_head is None or orig_head.size != original.get("size"):
                            continue
                    reclaimed = 0
                    for key, size in existing_remote:
                        remote_store.delete_object(key)
                        reclaimed += size
                    for key, size in existing_local:
                        local_cache.delete_object(key)
                        reclaimed += size
                    self._empty_retired.add(("qc_failed", *scope, ident))
                    newly_retired.add(ident)
                    if reclaimed > 0:
                        self.audit(
                            scope,
                            {
                                "recording_id": recording_id,
                                "key": prefix,
                                "size": reclaimed,
                                "rebuild_verified": False,
                                "audit_action": "storage.qc_failed_cache.expired",
                                "lifecycle": {
                                    "policy_id": current_policy.policy_id,
                                    "policy_version": current_policy.version,
                                    "minimum_age_days": current_policy.minimum_age_days,
                                },
                            },
                        )
                except Exception:
                    logger.warning(
                        "qc_failed processing cache purge deferred",
                        extra={"recording_id": recording_id, "processing_id": ident},
                        exc_info=True,
                    )
                finally:
                    lock.execute("SELECT pg_advisory_unlock(hashtextextended(%s,0))", (token,))

        next_idx = (start + batch_size) % len(rows)
        self._qc_failed_cursor[scope] = sum(
            1 for i in range(next_idx) if rows[i][1] not in newly_retired
        )
