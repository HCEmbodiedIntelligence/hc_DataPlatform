from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import pytest

from hc_data_platform.core.context import (
    RequestContext,
    bind_request_context,
    reset_request_context,
)
from hc_data_platform.episode_store.models import digest
from hc_data_platform.security.auth import AuthContext
from hc_data_platform.storage.models import (
    BusinessCapacityCategory,
    CreateLifecyclePolicy,
    LifecyclePolicy,
    LifecyclePolicyAction,
    LifecyclePolicyState,
    ObjectRole,
)
from hc_data_platform.storage.repository import InMemoryStorageRepository
from hc_data_platform.storage.retired_episode_cleanup import RetiredEpisodeCleanup
from hc_data_platform.storage.service import StorageGovernanceService

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
SCOPE = "org-a/proj-a/cn-east"


@dataclass
class FakeMeta:
    size: int


class FakeStorage:
    def __init__(self, objects: dict[str, int]) -> None:
        self.objects = dict(objects)
        self.deleted: list[str] = []

    def list_object_keys(self, prefix: str) -> tuple[str, ...]:
        return tuple(sorted(k for k in self.objects if k.startswith(prefix)))

    def head(self, key: str) -> FakeMeta | None:
        size = self.objects.get(key)
        return None if size is None else FakeMeta(size=size)

    def delete_object(self, key: str) -> None:
        if key not in self.objects:
            raise FileNotFoundError(key)
        del self.objects[key]
        self.deleted.append(key)


class FakeConnections:
    def __init__(self, rows: list[tuple[object, ...]]) -> None:
        self.rows = rows
        self.queries: list[tuple[str, tuple[object, ...]]] = []

    @contextmanager
    def __call__(self):
        yield self

    def execute(self, query: str, params: tuple[object, ...]):
        self.queries.append((query, params))
        cutoff = params[3]
        matching = [r for r in self.rows if r[6] <= cutoff]
        return type("Result", (), {"fetchall": staticmethod(lambda: matching)})()


def _enable_processing_policy(repo: InMemoryStorageRepository, *, days: int = 7) -> str:
    service = StorageGovernanceService(repo, clock=lambda: NOW)
    actor = AuthContext(
        subject_id="admin",
        capabilities=frozenset({"storage.lifecycle.manage", "storage.lifecycle.read"}),
        organization_ids=frozenset({"org-a"}),
        project_ids=frozenset({"proj-a"}),
        region_codes=frozenset({"cn-east"}),
        scope_pairs=frozenset({("proj-a", "cn-east")}),
        organization_scope_triples=frozenset({("org-a", "proj-a", "cn-east")}),
        organization_scoped_capabilities=frozenset(
            {
                ("org-a", "proj-a", "storage.lifecycle.manage"),
                ("org-a", "proj-a", "storage.lifecycle.read"),
            }
        ),
    )
    created = service.create_policy(
        project_id="proj-a",
        command=CreateLifecyclePolicy(
            name="Clean processing cache",
            business_category=BusinessCapacityCategory.PENDING_ANNOTATION,
            object_role=ObjectRole.REBUILDABLE_DERIVATIVE,
            action=LifecyclePolicyAction.CLEAN_PROCESSING_CACHE,
            minimum_age_days=days,
            priority=100,
        ),
        actor=actor,
        idempotency_key="create-1",
        request_id="req-1",
    )
    assert created.policy is not None
    enabled = service.enable_policy(
        project_id="proj-a",
        policy_id=created.policy.policy_id,
        actor=actor,
        if_match=created.policy.etag,
        idempotency_key="enable-1",
        request_id="req-2",
    )
    assert enabled.policy is not None
    return enabled.policy.policy_id


@pytest.fixture
def scoped_ctx():
    token = bind_request_context(
        RequestContext(
            organization_id="org-a",
            project_id="proj-a",
            region_code="cn-east",
            subject_id="worker",
            service_identity=True,
        )
    )
    try:
        yield
    finally:
        reset_request_context(token)


def test_retired_episode_cleanup_noop_when_policy_disabled(scoped_ctx) -> None:
    repo = InMemoryStorageRepository()
    storage = FakeStorage({"episodes/org-a/proj-a/cn-east/dv_1/data.parquet": 100})
    conns = FakeConnections(
        [
            (
                "org-a",
                "proj-a",
                "cn-east",
                "ds-1",
                "ep-1",
                "dv_1",
                NOW - timedelta(days=30),
                "episodes/org-a/proj-a/cn-east/dv_1",
            )
        ]
    )
    cleanup = RetiredEpisodeCleanup(conns, storage, repo, clock=lambda: NOW)
    assert cleanup(SCOPE) == 0
    assert not storage.deleted
    assert not conns.queries


def test_retired_episode_cleanup_respects_min_1_day_grace_and_deletes_idempotently(
    scoped_ctx,
) -> None:
    repo = InMemoryStorageRepository()
    policy_id = _enable_processing_policy(repo, days=1)
    id_digest = digest(("org-a", "proj-a", "cn-east", "ds-1", "ep-1"))
    pkg_key = "episodes/org-a/proj-a/cn-east/dv_old/data.parquet"
    preview_key = f"episode-previews/{id_digest}/dv_old/video.mp4"
    recent_key = "episodes/org-a/proj-a/cn-east/dv_recent/data.parquet"
    storage = FakeStorage({pkg_key: 1024, preview_key: 256, recent_key: 512})
    conns = FakeConnections(
        [
            (
                "org-a",
                "proj-a",
                "cn-east",
                "ds-1",
                "ep-1",
                "dv_old",
                NOW - timedelta(days=2),
                "episodes/org-a/proj-a/cn-east/dv_old",
            ),
            (
                "org-a",
                "proj-a",
                "cn-east",
                "ds-1",
                "ep-2",
                "dv_recent",
                NOW - timedelta(hours=12),
                "episodes/org-a/proj-a/cn-east/dv_recent",
            ),
        ]
    )
    cleanup = RetiredEpisodeCleanup(conns, storage, repo, clock=lambda: NOW)
    assert cleanup(SCOPE) == 1
    assert set(storage.deleted) == {pkg_key, preview_key}
    assert recent_key in storage.objects

    # SQL guard checks active delivery_jobs statuses
    query_sql = conns.queries[0][0]
    assert "episode_store.delivery_jobs" in query_sql
    assert "'QUEUED'" in query_sql
    assert "'RUNNING'" in query_sql
    assert "'READY'" in query_sql

    audits = repo.list_audit(project_id="proj-a", anchor_audit_id=None, before=False, limit=10)
    expired = [a for a in audits if a.action == "storage.retired_episode.expired"]
    assert len(expired) == 1
    assert expired[0].policy_id == policy_id
    assert expired[0].details == {
        "data_version_id": "dv_old",
        "reclaimed_bytes": 1280,
        "object_count": 2,
        "minimum_age_days": 1,
    }

    # Re-running after deletion is idempotent and does not emit duplicate audits
    assert cleanup(SCOPE) == 0
    audits_after = repo.list_audit(
        project_id="proj-a", anchor_audit_id=None, before=False, limit=10
    )
    assert len([a for a in audits_after if a.action == "storage.retired_episode.expired"]) == 1


def test_retired_episode_cleanup_rejects_mismatched_scope(scoped_ctx) -> None:
    cleanup = RetiredEpisodeCleanup(
        FakeConnections([]), FakeStorage({}), InMemoryStorageRepository()
    )
    with pytest.raises(PermissionError):
        cleanup("org-other/proj-a/cn-east")


def test_retired_episode_cleanup_enforces_minimum_1_day_even_for_zero_day_policy(
    scoped_ctx,
) -> None:
    repo = InMemoryStorageRepository()
    zero_policy = LifecyclePolicy.model_construct(
        policy_id="p-zero",
        project_id="proj-a",
        name="zero",
        business_category=BusinessCapacityCategory.PENDING_ANNOTATION,
        object_role=ObjectRole.REBUILDABLE_DERIVATIVE,
        action=LifecyclePolicyAction.CLEAN_PROCESSING_CACHE,
        minimum_age_days=0,
        priority=1,
        state=LifecyclePolicyState.ENABLED,
        version=1,
        etag='"v1"',
        created_at=NOW,
        updated_at=NOW,
    )
    repo._policies[("proj-a", "p-zero")] = zero_policy
    recent_key = "episodes/org-a/proj-a/cn-east/dv_recent/data.parquet"
    storage = FakeStorage({recent_key: 512})
    conns = FakeConnections(
        [
            (
                "org-a",
                "proj-a",
                "cn-east",
                "ds-1",
                "ep-2",
                "dv_recent",
                NOW - timedelta(hours=12),
                "episodes/org-a/proj-a/cn-east/dv_recent",
            )
        ]
    )
    cleanup = RetiredEpisodeCleanup(conns, storage, repo, clock=lambda: NOW)
    assert cleanup(SCOPE) == 0
    assert recent_key in storage.objects



def test_retired_episode_cleanup_handles_cache_routing_bucket_without_list_objects_v2(
    tmp_path, monkeypatch, scoped_ctx
) -> None:
    from types import SimpleNamespace

    from hc_data_platform.object_storage.providers import OssObjectStorage
    from hc_data_platform.storage.local_cache import CacheRoutingBucket, LocalCacheBucket

    remote_objects: dict[str, bytes] = {}
    id_digest = digest(("org-a", "proj-a", "cn-east", "ds-1", "ep-1"))
    pkg_key = "episodes/org-a/proj-a/cn-east/dv_old/data.parquet"
    preview_key = f"episode-previews/{id_digest}/dv_old/video.mp4"
    remote_objects[pkg_key] = b"ep-data"
    remote_objects[preview_key] = b"pv-data"

    class FakeRemoteBucket:
        bucket_name = "test-bucket"
        key_prefix = ""

        def list_objects_v2(self, prefix="", continuation_token=None, max_keys=1000, **_kw):
            matched = [
                SimpleNamespace(key=k, size=len(v))
                for k, v in sorted(remote_objects.items())
                if k.startswith(prefix)
            ]
            return SimpleNamespace(
                object_list=matched,
                prefix_list=[],
                is_truncated=False,
                next_continuation_token=None,
            )

        def head_object(self, key):
            if key not in remote_objects:
                raise FileNotFoundError(key)
            return SimpleNamespace(
                content_length=len(remote_objects[key]),
                etag="e",
                last_modified=None,
                headers={"content-length": str(len(remote_objects[key]))},
            )

        get_object_meta = head_object

        def delete_object(self, key):
            remote_objects.pop(key, None)
            return SimpleNamespace(request_id="del")

    monkeypatch.setenv("HC_CACHE_OSS_OVERFLOW_ROOT", str(tmp_path / "overflow"))
    cache = LocalCacheBucket(tmp_path / "cache", "test-key-32-bytes-long-secret-01")
    cache.put_object(preview_key, b"local-pv")
    routing = CacheRoutingBucket(FakeRemoteBucket(), cache, remote_only=True)
    storage = OssObjectStorage(routing)

    repo = InMemoryStorageRepository()
    _enable_processing_policy(repo, days=1)
    conns = FakeConnections(
        [
            (
                "org-a",
                "proj-a",
                "cn-east",
                "ds-1",
                "ep-1",
                "dv_old",
                NOW - timedelta(days=2),
                "episodes/org-a/proj-a/cn-east/dv_old",
            )
        ]
    )
    cleanup = RetiredEpisodeCleanup(conns, storage, repo, clock=lambda: NOW)
    assert cleanup(SCOPE) == 1
    assert pkg_key not in remote_objects
    assert preview_key not in remote_objects
    assert cache.listing("episode-previews/") == []
