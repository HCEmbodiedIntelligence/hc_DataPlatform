from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from hc_data_platform.continuous_recordings.cache_lifecycle import enabled_policy, expired
from hc_data_platform.storage.models import LifecyclePolicyAction as Action
from hc_data_platform.storage.models import LifecyclePolicyState as State


def policy(days=7, state=State.ENABLED):
    return SimpleNamespace(
        minimum_age_days=days,
        state=state,
        action=Action.CLEAN_PROCESSING_CACHE,
        version=1,
        priority=100,
        policy_id="test",
    )


def test_cache_expiry_uses_completed_ingest_time_and_current_policy():
    now = datetime(2026, 11, 5, tzinfo=timezone.utc)
    assert not expired(policy(), now - timedelta(days=7) + timedelta(microseconds=1), now)
    assert expired(policy(), now - timedelta(days=7), now)
    assert not expired(policy(state=State.PAUSED), now - timedelta(days=30), now)
    assert not expired(policy(days=14), now - timedelta(days=8), now)
    assert not expired(policy(), None, now)
    assert not expired(None, now - timedelta(days=30), now)


def test_multiple_policies_keep_longest_retention_and_pause_is_effective():
    repo = SimpleNamespace(
        all_policies=lambda **kw: [policy(7), policy(14), policy(30, State.PAUSED)]
    )
    assert enabled_policy(repo, "project").minimum_age_days == 14
    repo.all_policies = lambda **kw: [policy(7, State.PAUSED)]
    assert enabled_policy(repo, "project") is None


def test_failed_cache_expiry_preserves_original_and_recent_failures():
    import hashlib
    from contextlib import contextmanager

    from hc_data_platform.continuous_recordings.cache_lifecycle import ProcessingCacheLifecycle
    from hc_data_platform.object_storage.memory import InMemoryObjectStorage

    now = datetime(2026, 11, 5, tzinfo=timezone.utc)
    ident = "a" * 64
    key = "derived-mcap/o/p/r/" + ident + "/partial.mp4"
    store = InMemoryObjectStorage()
    store.objects.update({"raw/original": b"original", key: b"cached"})
    original = {
        "object_key": "raw/original",
        "size": 8,
        "sha256": hashlib.sha256(b"original").hexdigest(),
    }
    age = [6]
    audits = []

    def execute(sql, params):
        if "pg_try" in sql:
            return SimpleNamespace(fetchone=lambda: (True,))
        if "SELECT processing_id" in sql:
            return SimpleNamespace(fetchall=lambda: [(ident,)])
        if "SELECT updated_at" in sql:
            return SimpleNamespace(fetchone=lambda: (now - timedelta(days=age[0]), original))
        if "SELECT status" in sql:
            return SimpleNamespace(fetchone=lambda: ("FAILED", None))
        return SimpleNamespace(fetchone=lambda: None)

    @contextmanager
    def connections():
        yield SimpleNamespace(execute=execute)

    repository = SimpleNamespace(all_policies=lambda **kw: [policy()], append_audit=audits.append)
    lifecycle = ProcessingCacheLifecycle(connections, store, repository, clock=lambda: now)
    lifecycle.retire_failed(("o", "p", "r"))
    assert key in store.objects and not audits
    age[0] = 8
    lifecycle.retire_failed(("o", "p", "r"))
    assert store.objects == {"raw/original": b"original"}
    assert len(audits) == 1 and audits[0].details["reclaimed_bytes"] == 6


def test_retire_failed_pushes_cutoff_to_sql_and_does_not_log_for_recent_rows(caplog) -> None:
    import logging
    from contextlib import contextmanager

    from hc_data_platform.continuous_recordings.cache_lifecycle import ProcessingCacheLifecycle
    from hc_data_platform.object_storage.memory import InMemoryObjectStorage

    now = datetime(2026, 11, 5, tzinfo=timezone.utc)
    seen_queries = []

    def execute(sql, params):
        seen_queries.append((sql, params))
        if "SELECT processing_id" in sql:
            return SimpleNamespace(fetchall=lambda: [("b" * 64,)])
        if "pg_try" in sql:
            return SimpleNamespace(fetchone=lambda: (True,))
        if "SELECT updated_at" in sql:
            # Simulate a row that became recent before lock acquisition.
            return SimpleNamespace(fetchone=lambda: (now - timedelta(days=2), {}))
        return SimpleNamespace(fetchone=lambda: None)

    @contextmanager
    def connections():
        yield SimpleNamespace(execute=execute)

    repository = SimpleNamespace(all_policies=lambda **kw: [policy(7)], append_audit=lambda *a: None)
    lifecycle = ProcessingCacheLifecycle(connections, InMemoryObjectStorage(), repository, clock=lambda: now)
    with caplog.at_level(logging.INFO):
        lifecycle.retire_failed(("o", "p", "r"))

    select_sql, select_params = next((s, p) for s, p in seen_queries if "SELECT processing_id" in s)
    assert "updated_at <= %s" in select_sql
    assert "LIMIT 50" not in select_sql
    assert select_params == ("o", "p", "r", now - timedelta(days=7))
    assert not caplog.records



def test_retire_failed_batches_multiple_and_retire_qc_failed_preserves_raw():
    from contextlib import contextmanager
    from hc_data_platform.continuous_recordings.cache_lifecycle import ProcessingCacheLifecycle
    from hc_data_platform.object_storage.memory import InMemoryObjectStorage

    now = datetime(2026, 12, 7, tzinfo=timezone.utc)
    ident_f1, ident_f2 = "1" * 64, "2" * 64
    ident_qc = "3" * 64
    ident_qc_recent = "4" * 64
    store = InMemoryObjectStorage()
    store.objects = {
        "raw/orig1": b"raw1",
        "raw/orig2": b"raw2",
        "raw/orig3": b"raw3",
        f"derived-mcap/o/p/r/{ident_f1}/a.mp4": b"fail1",
        f"derived-mcap/o/p/r/{ident_f2}/a.mp4": b"fail2",
        f"derived-mcap/o/p/r/{ident_qc}/videos/head.mp4": b"qcold",
        f"derived-mcap/o/p/r/{ident_qc}/restored.mcap": b"qcold2",
        f"derived-mcap/o/p/r/{ident_qc_recent}/videos/head.mp4": b"qcfresh",
    }
    audits = []
    updated_map = {
        ident_f1: (now - timedelta(days=10), {"object_key": "raw/orig1", "size": 4, "sha256": "0" * 64}),
        ident_f2: (now - timedelta(days=10), {"object_key": "raw/orig2", "size": 4, "sha256": "0" * 64}),
        "rec-qc-old": (now - timedelta(days=10), {"object_key": "raw/orig3", "size": 4, "sha256": "0" * 64}),
        "rec-qc-fresh": (now - timedelta(days=1), {"object_key": "raw/orig3", "size": 4, "sha256": "0" * 64}),
    }

    def execute(sql, params=()):
        if "pg_try_advisory_lock" in sql:
            return SimpleNamespace(fetchone=lambda: (True,))
        if "SELECT processing_id FROM ingest.mcap_processing_files" in sql:
            return SimpleNamespace(fetchall=lambda: [(ident_f1,), (ident_f2,)])
        if "SELECT updated_at, source_document" in sql:
            return SimpleNamespace(fetchone=lambda: updated_map[params[3]])
        if "SELECT status,recording_id FROM ingest.mcap_processing_files" in sql:
            return SimpleNamespace(fetchone=lambda: ("FAILED", None))
        if "SELECT r.recording_id, m.processing_id, m.source_document" in sql:
            return SimpleNamespace(
                fetchall=lambda: [
                    ("rec-qc-old", ident_qc, updated_map["rec-qc-old"][1]),
                    ("rec-qc-fresh", ident_qc_recent, updated_map["rec-qc-fresh"][1]),
                ]
            )
        if "FROM ingest.continuous_recordings" in sql and "status='QC_FAILED'" in sql:
            rec_id = params[3]
            return SimpleNamespace(fetchone=lambda: (updated_map[rec_id][0],))
        return SimpleNamespace(fetchone=lambda: None, fetchall=lambda: [])

    @contextmanager
    def connections():
        yield SimpleNamespace(execute=execute)

    repository = SimpleNamespace(all_policies=lambda **kw: [policy(7)], append_audit=audits.append)
    lifecycle = ProcessingCacheLifecycle(connections, store, repository, clock=lambda: now)
    lifecycle.retire_failed(("o", "p", "r"))
    lifecycle.retire_qc_failed(("o", "p", "r"))

    # Both failed batches and expired QC_FAILED derived-mcap were purged; raw/ and recent QC_FAILED remain
    assert f"derived-mcap/o/p/r/{ident_f1}/a.mp4" not in store.objects
    assert f"derived-mcap/o/p/r/{ident_f2}/a.mp4" not in store.objects
    assert f"derived-mcap/o/p/r/{ident_qc}/videos/head.mp4" not in store.objects
    assert f"derived-mcap/o/p/r/{ident_qc}/restored.mcap" not in store.objects
    assert f"derived-mcap/o/p/r/{ident_qc_recent}/videos/head.mp4" in store.objects
    assert {"raw/orig1", "raw/orig2", "raw/orig3"} <= set(store.objects)
    assert any(a.action == "storage.qc_failed_cache.expired" and a.details["reclaimed_bytes"] == 11 for a in audits)
    assert sum(1 for a in audits if a.action == "storage.failed_processing_cache.expired") == 2


def test_cache_lifecycle_preserves_processing_cursor_across_runs(monkeypatch):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from hc_data_platform.core.context import RequestContext, bind_request_context, reset_request_context
    from hc_data_platform.storage.cache_lifecycle import CacheLifecycle

    seen_calls = []

    class FakeProcessing:
        def __init__(self, connections, storage, repository, *, clock=None):
            self.cursor = 0

        def __call__(self, raw_scope):
            self.cursor += 1
            seen_calls.append((id(self), self.cursor, raw_scope))

    import hc_data_platform.storage.cache_lifecycle as cl_mod
    monkeypatch.setattr(cl_mod, "ProcessingCacheLifecycle", FakeProcessing)
    monkeypatch.setattr(cl_mod, "SupersededBatches", lambda *a, **kw: SimpleNamespace(sweep=lambda s: None))
    monkeypatch.setattr(cl_mod, "cleanup_cache_for", lambda s: None)
    monkeypatch.setattr(cl_mod.CacheLifecycle, "_sweep_remote", lambda self, s: None)
    monkeypatch.setattr(cl_mod.CacheLifecycle, "test_copies", lambda self, s: None)

    lc = CacheLifecycle(None, SimpleNamespace(), SimpleNamespace(), clock=lambda: datetime.now(timezone.utc))
    tok = bind_request_context(RequestContext(organization_id="o", project_id="p", region_code="r"))
    try:
        lc("o/p/r")
        lc("o/p/r")
    finally:
        reset_request_context(tok)
    assert len(seen_calls) == 2
    assert seen_calls[0][0] == seen_calls[1][0]
    assert seen_calls[1][1] == 2


def test_retire_cursors_break_head_of_line_starvation_and_skip_empty_batches(tmp_path) -> None:
    import hashlib
    from contextlib import contextmanager

    from hc_data_platform.continuous_recordings.cache_lifecycle import ProcessingCacheLifecycle
    from hc_data_platform.core.config import Settings
    from hc_data_platform.core.context import (
        RequestContext,
        bind_request_context,
        reset_request_context,
    )
    from hc_data_platform.object_storage.providers import OssObjectStorage
    from hc_data_platform.platform_ops.object_store_config import organization_storage_key
    from hc_data_platform.storage.local_cache import (
        CacheError,
        CacheRoutingBucket,
        LocalCacheBucket,
    )
    from hc_data_platform.storage.organization_storage import (
        OrganizationStorage,
        ScopedObjectStore,
    )
    from hc_data_platform.storage.oss_prefix import PrefixedOssBucket
    from tests.storage.test_oss_client import FakeOssBucket

    class RemoteBucket(FakeOssBucket):
        def head_object(self, key):
            if key not in self.objects:
                raise CacheError(404, "NoSuchKey")
            return super().head_object(key)

        def get_object_meta(self, key):
            return self.head_object(key)

        def list_objects_v2(self, *, prefix="", **kw):
            return SimpleNamespace(
                object_list=[
                    SimpleNamespace(key=k, size=len(v[0]), last_modified=0.0)
                    for k, v in sorted(self.objects.items())
                    if k.startswith(prefix)
                ],
                prefix_list=[],
                is_truncated=False,
                next_continuation_token="",
            )

        def delete_object(self, key):
            self.objects.pop(key, None)

    now = datetime(2026, 12, 8, tzinfo=timezone.utc)
    raw = RemoteBucket()
    cache = LocalCacheBucket(tmp_path / "cache", "secret")
    routing = CacheRoutingBucket(PrefixedOssBucket(raw, "site"), cache, remote_only=True)
    oss_store = OssObjectStorage(routing)
    boot = Settings(
        environment="local",
        object_store_owner_organization_id="o",
        object_store_bucket="unconfigured",
    )
    stored = SimpleNamespace(
        revision=1,
        settings_updates=lambda: {
            "object_store_provider": "oss",
            "object_store_bucket": "b",
            "object_store_prefix": "site",
            "object_store_cache_root": None,
        },
    )
    repo_cfg = SimpleNamespace(
        current=lambda key: stored
        if key == organization_storage_key(boot.platform_environment_id, "o")
        else None
    )
    directory = OrganizationStorage(
        boot,
        repo_cfg,
        lambda _p: "o",
        lambda _cfg: (None, None, oss_store, None, None),
    )
    scoped_storage = ScopedObjectStore(directory, 2)

    orig_bytes = b"raw-bytes"
    orig_doc = {
        "object_key": "raw/orig.mcap",
        "size": len(orig_bytes),
        "sha256": hashlib.sha256(orig_bytes).hexdigest(),
    }
    raw.objects["site/raw/orig.mcap"] = (orig_bytes, {})

    failed_ids = [f"{i:064x}" for i in range(1, 355)]
    qc_rows = [(f"rec-{i}", f"{1000 + i:064x}", orig_doc) for i in range(1, 355)]

    f_target = failed_ids[319]
    sha_hex = "a" * 64
    raw.objects[f"site/derived-mcap/o/p/r/{f_target}/temp.mp4"] = (b"fail-remote", {})
    cache.put_object(f"derived-mcap/o/p/r/{f_target}/{sha_hex}/videos/fail.mp4", b"fail-local")
    q_target = qc_rows[319][1]
    raw.objects[f"site/derived-mcap/o/p/r/{q_target}/videos/head.mp4"] = (b"qc-remote", {})

    locked_ids = []

    def execute(sql, params=()):
        if "SELECT processing_id FROM ingest.mcap_processing_files" in sql:
            return SimpleNamespace(fetchall=lambda: [(ident,) for ident in failed_ids])
        if "SELECT r.recording_id, m.processing_id, m.source_document" in sql:
            return SimpleNamespace(fetchall=lambda: qc_rows)
        if "pg_try_advisory_lock" in sql:
            locked_ids.append(params[0])
            return SimpleNamespace(fetchone=lambda: (True,))
        if "SELECT updated_at, source_document" in sql:
            return SimpleNamespace(fetchone=lambda: (now - timedelta(days=10), orig_doc))
        if "SELECT status,recording_id FROM ingest.mcap_processing_files" in sql:
            return SimpleNamespace(fetchone=lambda: ("FAILED", None))
        if "FROM ingest.continuous_recordings" in sql and "status='QC_FAILED'" in sql:
            return SimpleNamespace(fetchone=lambda: (now - timedelta(days=10),))
        return SimpleNamespace(fetchone=lambda: None, fetchall=lambda: [])

    @contextmanager
    def connections():
        yield SimpleNamespace(execute=execute)

    audits = []
    repo = SimpleNamespace(all_policies=lambda **kw: [policy(7)], append_audit=audits.append)
    lifecycle = ProcessingCacheLifecycle(connections, scoped_storage, repo, clock=lambda: now)

    tok = bind_request_context(
        RequestContext(organization_id="o", project_id="p", region_code="r")
    )
    try:
        lifecycle.retire_failed(("o", "p", "r"))
        lifecycle.retire_qc_failed(("o", "p", "r"))
        assert f"site/derived-mcap/o/p/r/{f_target}/temp.mp4" in raw.objects
        assert f"site/derived-mcap/o/p/r/{q_target}/videos/head.mp4" in raw.objects

        lifecycle.retire_failed(("o", "p", "r"))
        lifecycle.retire_qc_failed(("o", "p", "r"))
        assert f"site/derived-mcap/o/p/r/{f_target}/temp.mp4" not in raw.objects
        local_fail_key = f"derived-mcap/o/p/r/{f_target}/{sha_hex}/videos/fail.mp4"
        with pytest.raises(CacheError):
            cache.head_object(local_fail_key)
        assert f"site/derived-mcap/o/p/r/{q_target}/videos/head.mp4" not in raw.objects

        before_locks = len(locked_ids)
        lifecycle.retire_failed(("o", "p", "r"))
        lifecycle.retire_qc_failed(("o", "p", "r"))
        assert len(locked_ids) == before_locks
        assert any(a.action == "storage.failed_processing_cache.expired" for a in audits)
        assert any(a.action == "storage.qc_failed_cache.expired" for a in audits)
    finally:
        reset_request_context(tok)
