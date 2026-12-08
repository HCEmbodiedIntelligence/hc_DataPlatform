"""Policy-controlled physical reclamation of QC-retired episode packages and previews."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from hc_data_platform.core.context import current_request_context
from hc_data_platform.episode_store.models import digest
from hc_data_platform.object_storage.providers import OssObjectStorage, _not_found

from .cache_policy import select_policy
from .local_cache import CacheRoutingBucket, unwrap_storage_target
from .models import LifecycleAuditEvent, LifecyclePolicyAction

logger = logging.getLogger(__name__)
_ACTOR_ID = "storage-inventory-worker"


def _safe_prefix(value: str | None, *, required_root: str) -> str | None:
    if not value or not isinstance(value, str):
        return None
    normalized = value.strip().lstrip("/")
    if not normalized:
        return None
    normalized = normalized.rstrip("/") + "/"
    parts = [part for part in normalized.rstrip("/").split("/")]
    if not parts or parts[0] != required_root:
        return None
    if any(part in {"", ".", ".."} or "\\" in part for part in parts):
        return None
    return normalized


class RetiredEpisodeCleanup:
    def __init__(
        self,
        connections,
        storage,
        repository,
        *,
        clock=lambda: datetime.now(timezone.utc),
    ) -> None:
        self.connections = connections
        self.storage = storage
        self.repository = repository
        self.clock = clock



    def __call__(self, raw_scope: str) -> int:
        scope = tuple(raw_scope.split("/"))
        if len(scope) != 3 or not all(scope):
            raise ValueError("retired episode cleanup scope must be org/project/region")
        context = current_request_context()
        if scope != (context.organization_id, context.project_id, context.region_code):
            raise PermissionError("retired episode cleanup requires the exact scope")

        policy = select_policy(
            self.repository, scope[1], LifecyclePolicyAction.CLEAN_PROCESSING_CACHE
        )
        if policy is None:
            return 0

        grace_days = max(1, int(policy.minimum_age_days))
        cutoff = self.clock() - timedelta(days=grace_days)

        with self.connections() as db:
            rows = db.execute(
                """
                SELECT r.organization_id, r.project_id, r.region_code,
                       r.dataset_id, r.episode_id, r.data_version_id,
                       r.retired_at,
                       v.receipt_document->'data'->>'package_prefix' AS package_prefix
                FROM episode_store.qc_retired_versions r
                JOIN episode_store.versions v
                  USING (organization_id, project_id, region_code, data_version_id)
                WHERE r.organization_id = %s
                  AND r.project_id = %s
                  AND r.region_code = %s
                  AND r.retired_at <= %s
                  AND NOT EXISTS (
                      SELECT 1
                      FROM episode_store.delivery_jobs j
                      WHERE j.organization_id = r.organization_id
                        AND j.project_id = r.project_id
                        AND j.region_code = r.region_code
                        AND j.status IN ('PENDING', 'QUEUED', 'RUNNING', 'READY')
                        AND (
                            EXISTS (
                                SELECT 1
                                FROM jsonb_array_elements(
                                    COALESCE(j.plan->'members', '[]'::jsonb)
                                ) member
                                WHERE member->'data'->>'data_version_id' = r.data_version_id
                            )
                            OR j.plan->'binding'->'data'->>'data_version_id' = r.data_version_id
                        )
                  )
                ORDER BY r.retired_at, r.data_version_id
                """,
                (*scope, cutoff),
            ).fetchall()

        cleaned = 0
        for row in rows:
            (
                org,
                project,
                region,
                dataset_id,
                episode_id,
                data_version_id,
                _retired_at,
                raw_prefix,
            ) = row
            try:
                current = select_policy(
                    self.repository, scope[1], LifecyclePolicyAction.CLEAN_PROCESSING_CACHE
                )
                if current is None:
                    break
                prefixes = []
                pkg_prefix = _safe_prefix(raw_prefix, required_root="episodes")
                if pkg_prefix is not None:
                    prefixes.append(pkg_prefix)
                identity_digest = digest((org, project, region, dataset_id, episode_id))
                prefixes.append(f"episode-previews/{identity_digest}/{data_version_id}/")

                reclaimed_bytes = 0
                object_count = 0
                for prefix in prefixes:
                    bytes_deleted, files_deleted = self._delete_prefix(prefix)
                    reclaimed_bytes += bytes_deleted
                    object_count += files_deleted

                if object_count > 0:
                    self.repository.append_audit(
                        LifecycleAuditEvent(
                            audit_id=str(uuid4()),
                            project_id=project,
                            policy_id=current.policy_id,
                            actor_id=_ACTOR_ID,
                            action="storage.retired_episode.expired",
                            request_id=f"retire-episode-{data_version_id}",
                            details={
                                "data_version_id": str(data_version_id),
                                "reclaimed_bytes": reclaimed_bytes,
                                "object_count": object_count,
                                "minimum_age_days": max(1, int(current.minimum_age_days)),
                            },
                            occurred_at=self.clock(),
                        )
                    )
                    cleaned += 1
            except Exception:
                logger.exception(
                    "retired episode physical cleanup failed",
                    extra={"project_id": project, "data_version_id": data_version_id},
                )
        return cleaned

    def _delete_prefix(self, prefix: str) -> tuple[int, int]:
        reclaimed_bytes = 0
        object_count = 0
        target = unwrap_storage_target(self.storage)
        bucket = getattr(target, "_bucket", None)
        if isinstance(bucket, CacheRoutingBucket):
            stores = (OssObjectStorage(bucket.remote),)
            local_cache = bucket.cache
        else:
            stores = (target,)
            local_cache = None

        for store in stores:
            keys = tuple(
                key
                for key in store.list_object_keys(prefix)
                if key.startswith(prefix) and not key.endswith("/")
            )
            for key in keys:
                meta = store.head(key)
                if meta is None:
                    continue
                try:
                    store.delete_object(key)
                except FileNotFoundError:
                    continue
                except Exception as exc:
                    if _not_found(exc):
                        continue
                    raise
                reclaimed_bytes += int(meta.size)
                object_count += 1

        if local_cache is not None:
            local_keys = tuple(
                entry.key
                for entry in local_cache.listing(prefix, sweep=False)
                if entry.key.startswith(prefix) and not entry.key.endswith("/")
            )
            for key in local_keys:
                try:
                    head = local_cache.head_object(key)
                    local_cache.delete_object(key)
                except FileNotFoundError:
                    continue
                except Exception as exc:
                    if _not_found(exc):
                        continue
                    raise
                reclaimed_bytes += int(getattr(head, "content_length", 0) or 0)
                object_count += 1

        return reclaimed_bytes, object_count
