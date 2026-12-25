"""Unit & integration tests for Plan 3 sharded Temporal adaptive export pipeline."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from hc_data_platform.episode_store.delivery import EpisodeDeliveryOutboxHandler
from hc_data_platform.episode_store.delivery_repository import EpisodeDeliveryBusy
from hc_data_platform.episode_store.export_concurrency import (
    _init_export_subprocess,
    adaptive_export_workers,
    run_adaptive_map,
)
from hc_data_platform.episode_store.export_workspace import (
    cleanup_job_workspace,
    hash_file_with_checkpoint,
    read_episode_checkpoint,
    sweep_stale_workspaces,
    write_episode_checkpoint,
)
from hc_data_platform.episode_store.original_export import (
    inventory,
    prebuild_original_episodes,
    write_original_collection,
)
from hc_data_platform.workflow.delivery_workflow import export_task_queue


def _probe_child_nice(x: int) -> tuple[int, int, int]:
    return x * 2, os.getpid(), os.nice(0)


def test_adaptive_export_workers_scales_up_idle_and_backs_off_busy(monkeypatch) -> None:
    monkeypatch.delenv("HC_EXPORT_MAX_WORKERS", raising=False)
    monkeypatch.setattr(os, "cpu_count", lambda: 12)
    monkeypatch.setattr(
        "hc_data_platform.episode_store.export_concurrency._read_available_memory_bytes",
        lambda: 20 * 1024**3,
    )

    # Idle 12-core box -> cpu_bound fills 8 workers, io_bound fills 16.
    monkeypatch.setattr(os, "getloadavg", lambda: (1.0, 1.0, 1.0))
    assert adaptive_export_workers(100, inflight=0, cpu_bound=True) == 8
    assert adaptive_export_workers(100, inflight=0, cpu_bound=False) == 16

    # Heavy QC load (load1=14, inflight=2 -> other_load=12) -> backs off to 2.
    monkeypatch.setattr(os, "getloadavg", lambda: (14.0, 12.0, 10.0))
    assert adaptive_export_workers(100, inflight=2, cpu_bound=True) == 2

    # Low memory caps concurrency safely.
    monkeypatch.setattr(os, "getloadavg", lambda: (0.5, 0.5, 0.5))
    monkeypatch.setattr(
        "hc_data_platform.episode_store.export_concurrency._read_available_memory_bytes",
        lambda: 1200 * 1024**2,
    )
    assert adaptive_export_workers(100, inflight=0, cpu_bound=True) == 2

    # Env override respected.
    monkeypatch.setenv("HC_EXPORT_MAX_WORKERS", "5")
    monkeypatch.setattr(
        "hc_data_platform.episode_store.export_concurrency._read_available_memory_bytes",
        lambda: 20 * 1024**3,
    )
    assert adaptive_export_workers(100, inflight=0, cpu_bound=True) == 5


def test_run_adaptive_map_spawn_subprocess_sets_nice_without_touching_parent(monkeypatch) -> None:
    monkeypatch.delenv("HC_EXPORT_DISABLE_SUBPROCESS", raising=False)
    monkeypatch.setenv("HC_EXPORT_MAX_WORKERS", "2")
    monkeypatch.setattr(os, "getloadavg", lambda: (0.1, 0.1, 0.1))
    parent_nice_before = os.nice(0)
    results = run_adaptive_map(
        [1, 2, 3, 4],
        thread_fn=lambda x: (x * 2, os.getpid(), os.nice(0)),
        process_fn=_probe_child_nice,
        process_items=[1, 2, 3, 4],
        cpu_bound=True,
    )
    assert [r[0] for r in results] == [2, 4, 6, 8]
    assert all(pid != os.getpid() for _, pid, _ in results)
    assert all(child_nice >= parent_nice_before + 10 for _, _, child_nice in results)
    assert os.nice(0) == parent_nice_before


def test_export_workspace_checkpoint_self_heal_and_hash(tmp_path: Path) -> None:
    ep_dir = tmp_path / "ep-000001"
    ep_dir.mkdir()
    data_file = ep_dir / "payload.bin"
    payload = b"plan3-checkpoint-data" * 100
    data_file.write_bytes(payload)
    done = tmp_path / "ep-000001.done.json"

    write_episode_checkpoint(done, {"files": [{"path": "payload.bin", "size": len(payload)}]})
    assert read_episode_checkpoint(done, ep_dir) is not None

    # Corrupt size -> self-heals by removing done marker and partial directory.
    data_file.write_bytes(b"short")
    assert read_episode_checkpoint(done, ep_dir, cleanup_dir=ep_dir) is None
    assert not done.exists()
    assert not ep_dir.exists()

    # Fast readinto SHA-256 matches hashlib.sha256 identically.
    big = tmp_path / "archive.bin"
    raw = b"abcdef0123456789" * 150_000
    big.write_bytes(raw)
    calls = 0

    def _cp():
        nonlocal calls
        calls += 1

    got = hash_file_with_checkpoint(big, _cp, chunk_size=1024 * 1024)
    assert got == hashlib.sha256(raw).hexdigest()
    assert calls >= 2

    # Stale sweep removes old job-* dirs and preserves fresh ones.
    old_job = tmp_path / "job-old-gen-1"
    fresh_job = tmp_path / "job-fresh-gen-1"
    old_job.mkdir()
    fresh_job.mkdir()
    os.utime(old_job, (1_000_000, 1_000_000))
    assert sweep_stale_workspaces(tmp_path, max_age_seconds=3600) == 1
    assert not old_job.exists()
    assert fresh_job.exists()
    cleanup_job_workspace(fresh_job)
    assert not fresh_job.exists()


def test_original_export_prebuild_and_resume_skips_redownload(tmp_path: Path) -> None:
    content = b"raw-mcap-bytes-12345"
    sha = hashlib.sha256(content).hexdigest()
    calls = {"reads": 0}

    class _FakeStorage:
        def read_chunks(self, key: str):
            calls["reads"] += 1
            yield content

    class _FakePkg:
        def __init__(self, vid: str):
            self.receipt = SimpleNamespace(
                data=SimpleNamespace(
                    data_version_id=vid,
                    model_dump=lambda mode="json": {"data_version_id": vid},
                )
            )
            self.manifest = SimpleNamespace(files=())

        def document(self, rel: str):
            return {
                "original_inventory": [
                    {
                        "relative_path": "source/original/a.mcap",
                        "object": {"key": "k/a.mcap", "size": len(content), "sha256": sha},
                    }
                ]
            }

    sel = SimpleNamespace(
        package=_FakePkg("dv_1"),
        annotation_file=None,
        review_document=None,
        outcome="success",
        episode_outcome="success",
    )
    work_dir = tmp_path / "ws"
    storage = _FakeStorage()

    # Prebuild downloads once into work_dir/shards/original.
    prebuild_original_episodes([sel], [0], storage=storage, work_dir=work_dir)
    assert calls["reads"] == 1

    # write_original_collection reuses the staged blob with 0 re-downloads!
    out = tmp_path / "out"
    manifest, _ = write_original_collection(out, [sel], storage=storage, work_dir=work_dir)
    assert calls["reads"] == 1
    assert manifest["format"] == "hc-original-collection/1"
    entry = next(f for f in manifest["files"] if f["path"].endswith("a.mcap"))
    assert entry["sha256"] == sha
    assert entry["size"] == len(content)


def test_inventory_uses_known_hashes_without_rereading(tmp_path: Path) -> None:
    p = tmp_path / "ep.mcap"
    p.write_bytes(b"hello")
    manifest, _ = inventory(tmp_path, [], "hc-mcap-collection/6", known_hashes={"ep.mcap": "a" * 64})
    assert manifest["files"][0]["sha256"] == "a" * 64


def test_lerobot_view_cache_hit_skips_live_materialization(tmp_path: Path) -> None:
    from hc_data_platform.episode_store.export_lerobot_cache import (
        _build_one_cached_view,
        open_cached_or_live_views,
    )

    class _FakePkg:
        receipt = SimpleNamespace(
            data=SimpleNamespace(data_version_id="dv_lr_1"),
            manifest_sha256="b" * 64,
        )
        manifest = SimpleNamespace(files=())

    sel = SimpleNamespace(
        package=_FakePkg(),
        annotation_file=None,
        track=None,
        approved_exclusions=(),
    )
    cache_dir = tmp_path / "lr-cache"
    cache_dir.mkdir()
    src_view_dir = tmp_path / "src-view"
    (src_view_dir / "meta").mkdir(parents=True)
    (src_view_dir / "meta/info.json").write_text('{"fps": 30}', encoding="utf-8")

    # Monkeypatch collection_views inside internal module for _build_one_cached_view.
    import contextlib

    import hc_data_platform.episode_store.internal.collection_export_member as cem

    orig = cem.collection_views

    @contextlib.contextmanager
    def _fake_views(*args, **kwargs):
        yield [SimpleNamespace(root=src_view_dir, frames=[], segments=[], operations=[], selection={})]

    cem.collection_views = _fake_views
    try:
        _build_one_cached_view(sel, cache_dir, lambda: None, "rgb", "hc-lerobot-collection/5", True)
    finally:
        cem.collection_views = orig

    called = {"live": 0}

    @contextlib.contextmanager
    def _must_not_run(*args, **kwargs):
        called["live"] += 1
        yield []

    with open_cached_or_live_views(
        sel,
        tmp_path,
        lambda: None,
        "rgb",
        "hc-lerobot-collection/5",
        clean_dataset=True,
        cache_dir=cache_dir,
        views_fn=_must_not_run,
    ) as views:
        assert len(views) == 1
        assert views[0].document("meta/info.json") == {"fps": 30}
    assert called["live"] == 0


def test_outbox_handler_dispatches_temporal_workflow_nonblockingly(monkeypatch) -> None:
    from hc_data_platform.core.context import RequestContext, bind_request_context, reset_request_context
    from temporalio.exceptions import WorkflowAlreadyStartedError

    token = bind_request_context(
        RequestContext(
            organization_id="01",
            project_id="01",
            region_code="global",
            subject_id="test",
            service_identity=True,
        )
    )
    try:
        gen_called = {"n": 0}
        service = SimpleNamespace(
            repository=SimpleNamespace(validate_event=lambda e: None),
            generate=lambda *a: gen_called.__setitem__("n", gen_called["n"] + 1),
        )
        client = MagicMock()
        client.start_workflow = AsyncMock(return_value=None)
        handler = EpisodeDeliveryOutboxHandler(
            service,
            temporal_client=client,
            task_queue=export_task_queue("hc-data-pipeline"),
        )
        event = SimpleNamespace(
            event_type=EpisodeDeliveryOutboxHandler.EVENT_TYPE,
            schema_version=1,
            aggregate_type="episode_delivery",
            aggregate_id="ed_test_1",
            organization_id="01",
            project_id="01",
            region_code="global",
            payload={"job_id": "ed_test_1", "generation": 2},
        )
        asyncio.run(handler(event))
        assert gen_called["n"] == 0
        assert client.start_workflow.await_count == 1
        kwargs = client.start_workflow.await_args.kwargs
        assert kwargs["task_queue"] == "hc-data-pipeline-export"
        assert kwargs["id"].endswith(":ed_test_1:g2")

        # Duplicate outbox delivery is idempotent.
        client.start_workflow = AsyncMock(
            side_effect=WorkflowAlreadyStartedError("dup", "EpisodeDeliveryWorkflow")
        )
        handler.temporal_client = client
        asyncio.run(handler(event))
    finally:
        reset_request_context(token)


def test_claim_or_rejoin_preserves_attempts_and_blocks_other_tokens() -> None:
    from datetime import datetime, timedelta, timezone

    from hc_data_platform.core.context import RequestContext, bind_request_context, reset_request_context
    from hc_data_platform.episode_store.delivery_repository import PostgresEpisodeDeliveries

    token_ctx = bind_request_context(
        RequestContext(
            organization_id="01",
            project_id="01",
            region_code="global",
            subject_id="test",
            service_identity=True,
        )
    )
    try:
        my_lease = uuid4()
        other_lease = uuid4()
        now = datetime.now(timezone.utc)
        state = {
            "job_id": "ed_1",
            "generation": 1,
            "status": "RUNNING",
            "lease_token": my_lease,
            "lease_expires_at": now + timedelta(minutes=5),
            "attempts": 1,
        }

        class _Cursor:
            def __init__(self):
                self._one = None

            def execute(self, sql, params=()):
                if sql.strip().startswith("SELECT clock_timestamp()"):
                    self._one = (now,)
                elif "UPDATE episode_store.delivery_jobs" in sql and "attempts=attempts+1" in sql:
                    state["attempts"] += 1
                    state["lease_token"] = params[0]

            def fetchone(self):
                return self._one

        class _CM:
            def __enter__(self):
                return _Cursor()

            def __exit__(self, *a):
                return False

        repo = PostgresEpisodeDeliveries.__new__(PostgresEpisodeDeliveries)
        repo.transaction = lambda: _CM()
        repo._get = lambda cursor, jid, lock=False: dict(state)

        rejoined = repo.claim_or_rejoin("ed_1", 1, lease_token=my_lease)
        assert rejoined["attempts"] == 1
        with pytest.raises(EpisodeDeliveryBusy):
            repo.claim_or_rejoin("ed_1", 1, lease_token=other_lease)
    finally:
        reset_request_context(token_ctx)
