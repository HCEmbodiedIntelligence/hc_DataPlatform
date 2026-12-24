from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from hc_data_platform.core.context import (
    RequestContext,
    bind_request_context,
    reset_request_context,
)
from hc_data_platform.episode_store.collection_delivery import CollectionDelivery
from hc_data_platform.episode_store.collection_delivery_models import (
    CollectionEpisodeSelection,
    RequestCollectionDelivery,
)
from hc_data_platform.episode_store.errors import PackageConflict
from hc_data_platform.episode_store.models import DataVersionRef, EpisodeIdentity
from hc_data_platform.security import AuthContext


def _make_ref(idx: int) -> DataVersionRef:
    return DataVersionRef(
        identity=EpisodeIdentity(
            organization_id="01",
            project_id="01",
            region_code="global",
            dataset_id="ds_scale",
            episode_id=f"ep_{idx:04d}",
            rollout_id=f"ro_{idx:04d}",
        ),
        data_version_id=f"dv_{idx:064x}",
        version=1,
        frame_count=10,
        storage_format="lerobot_v3",
        content_hash="c" * 64,
        schema_snapshot_id="ss_1",
        package_prefix=f"episodes/01/01/global/ds_scale/ep_{idx:04d}/v1",
    )


def _auth() -> AuthContext:
    return AuthContext(
        subject_id="tester",
        capabilities=frozenset(
            {"export.create", "export.read", "export.download", "annotation_task.read"}
        ),
        organization_ids=frozenset({"01"}),
        project_ids=frozenset({"01"}),
        region_codes=frozenset({"global"}),
        scope_pairs=frozenset({("01", "global")}),
        organization_scope_triples=frozenset({("01", "01", "global")}),
    )


def test_request_collection_allows_over_100_members() -> None:
    refs = [_make_ref(i) for i in range(105)]
    req = RequestCollectionDelivery(
        members=tuple(CollectionEpisodeSelection(data=r) for r in refs),
        modalities="rgbd",
        output_format="mcap",
    )
    assert len(req.members) == 105


def test_collection_delivery_freeze_runs_concurrently_and_passes_parent_manifest(
    monkeypatch,
) -> None:
    refs = [_make_ref(i) for i in range(12)]
    # Reverse input order to verify deterministic sorting by data_version_id.
    body = RequestCollectionDelivery(
        members=tuple(
            CollectionEpisodeSelection(
                data=r,
                annotation={
                    "task_id": f"task_{r.identity.episode_id}",
                    "revision": 0,
                    "track": {"track_id": "subtask", "label": "subtask", "annotation_ids": ()},
                },
            )
            for r in reversed(refs)
        ),
        modalities="rgbd",
        output_format="mcap",
    )

    active = 0
    max_active = 0
    lock = threading.Lock()
    passed_manifests: dict[str, str | None] = {}

    class FakePackage:
        def __init__(self, ref: DataVersionRef):
            self.receipt = SimpleNamespace(data=ref, manifest_sha256="a" * 64)

        def document(self, rel: str):
            if rel == "hc/modalities.json":
                return {"depth": {}}
            raise KeyError(rel)

    class FakeFiles:
        def open(self, identity, version_id):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            try:
                time.sleep(0.02)
                idx = int(identity.episode_id.split("_")[1])
                return FakePackage(refs[idx])
            finally:
                with lock:
                    active -= 1

    class FakeAnnotations:
        def authorize(self, task_id, auth, *, metadata_only=False):
            idx = int(task_id.split("_")[2])
            return SimpleNamespace(data_ref=refs[idx], current_revision=0)

        def freeze_selection(self, task_id, req, auth, *, parent_manifest_sha256=None):
            with lock:
                passed_manifests[task_id] = parent_manifest_sha256
            idx = int(task_id.split("_")[2])
            plan = SimpleNamespace(
                binding=SimpleNamespace(
                    task_id=task_id,
                    data=refs[idx],
                    revision=0,
                    track=SimpleNamespace(annotation_ids=()),
                ),
                parent_manifest_sha256=parent_manifest_sha256,
            )
            return SimpleNamespace(plan=plan)

    # Patch external helpers used inside freeze() so this runs purely in-memory.
    monkeypatch.setattr(
        "hc_data_platform.episode_store.collection_delivery.episode_records",
        lambda repo, scope, data_refs, export_filter: {},
    )
    monkeypatch.setattr(
        "hc_data_platform.episode_store.collection_delivery._resolve_approved_exclusions",
        lambda repo, scope, data_refs: {},
    )
    monkeypatch.setattr(
        "hc_data_platform.episode_store.normalized_export.selected_source",
        lambda package, holobrain=False, storage=None: None,
    )
    monkeypatch.setattr(
        "hc_data_platform.episode_store.original_export.originals",
        lambda package, storage=None: None,
    )
    monkeypatch.setattr(
        "hc_data_platform.episode_store.collection_delivery.selected_info",
        lambda package, modalities: ({}, set(), set()),
    )

    # Bypass CollectionDeliveryMember validation for our lightweight fake annotation plan.
    monkeypatch.setattr(
        "hc_data_platform.episode_store.collection_delivery.CollectionDeliveryMember",
        lambda **kwargs: SimpleNamespace(**kwargs),
    )
    monkeypatch.setattr(
        "hc_data_platform.episode_store.collection_delivery.CollectionDeliveryPlan",
        lambda **kwargs: SimpleNamespace(**kwargs),
    )

    owner = SimpleNamespace(
        repository=None,
        storage=None,
        packages=SimpleNamespace(files=FakeFiles()),
        annotations=FakeAnnotations(),
    )
    service = CollectionDelivery(owner)
    token = bind_request_context(
        RequestContext(organization_id="01", project_id="01", region_code="global")
    )
    try:
        plan, total_files, total_bytes = service.freeze(body, _auth())
    finally:
        reset_request_context(token)

    assert total_files is None and total_bytes is None
    assert [m.data.data_version_id for m in plan.members] == sorted(r.data_version_id for r in refs)
    assert max_active > 1
    assert len(passed_manifests) == len(refs)
    assert all(val == "a" * 64 for val in passed_manifests.values())


def test_collection_delivery_authorize_batches_query_and_detects_mismatch() -> None:
    refs = [_make_ref(1), _make_ref(2)]
    members = tuple(
        SimpleNamespace(
            data=r,
            annotation=SimpleNamespace(binding=SimpleNamespace(task_id=f"task_{i}")),
        )
        for i, r in enumerate(refs, start=1)
    )
    plan = SimpleNamespace(members=members)

    executed: list[tuple[str, tuple]] = []
    returned_rows = [
        ("task_1", refs[0].model_dump(mode="json")),
        ("task_2", refs[1].model_dump(mode="json")),
    ]

    class FakeCursor:
        def execute(self, sql, params=()):
            executed.append((sql, params))

        def fetchall(self):
            return returned_rows

    class FakeTx:
        def __enter__(self):
            return FakeCursor()

        def __exit__(self, *args):
            return False

    class FakeAnnotations:
        files = object()

        def authorize(self, task_id, auth, *, metadata_only=False):
            raise AssertionError("single-row authorize should not run when batch succeeds")

    owner = SimpleNamespace(
        repository=SimpleNamespace(transaction=lambda: FakeTx()),
        annotations=FakeAnnotations(),
    )
    service = CollectionDelivery(owner)
    token = bind_request_context(
        RequestContext(organization_id="01", project_id="01", region_code="global")
    )
    try:
        service.authorize(plan, _auth(), metadata_only=True)
        assert len(executed) == 1
        assert "FROM annotation.annotation_tasks" in executed[0][0]
        assert executed[0][1][3] == ["task_1", "task_2"]

        returned_rows[1] = ("task_2", refs[0].model_dump(mode="json"))
        with pytest.raises(PackageConflict):
            service.authorize(plan, _auth(), metadata_only=True)
    finally:
        reset_request_context(token)
