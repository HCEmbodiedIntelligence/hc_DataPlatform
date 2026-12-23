"""Tests for stratified SKU+Episode val split, task truth source, model QC inheritance & preflight."""

from __future__ import annotations

import json
from types import SimpleNamespace

import numpy as np
import pyarrow.parquet as pq
import pytest
from pydantic import ValidationError

from hc_data_platform.collection_tasks.models import (
    CollectionTarget,
    CreateCollectionTask,
    SkuQuotaItem,
    UpdateCollectionTask,
    format_bilingual_task_instruction,
    resolve_tasks_parquet_instruction,
)
from hc_data_platform.collection_tasks.service import CollectionTaskService
from hc_data_platform.episode_store.collection_delivery_models import (
    CollectionDeliveryMember,
    CollectionDeliveryPlan,
    CollectionEpisodeSelection,
    RequestCollectionDelivery,
)
from hc_data_platform.episode_store.export_preflight import (
    RequestExportPreflightPreview,
    compute_export_preflight_preview,
)
from hc_data_platform.episode_store.exports.val_split import (
    SplitMemberSpec,
    assign_stratified_val_split,
)
from hc_data_platform.episode_store.models import EpisodeIdentity, DataVersionRef
from hc_data_platform.quality.model_qc import (
    DEFAULT_GENERIC_TASK_PROMPT,
    DEFAULT_MODEL_QC_SCHEME,
    ModelQcConfig,
    TaskQcContext,
    apply_task_qc_defaults,
)


def _ref(episode_id: str, version_id: str, frames: int = 30) -> DataVersionRef:
    return DataVersionRef(
        identity=EpisodeIdentity(
            organization_id="org_1",
            project_id="proj_1",
            region_code="cn-bj",
            dataset_id="ds_1",
            episode_id=episode_id,
            rollout_id=f"roll_{episode_id}",
        ),
        data_version_id=version_id,
        version=1,
        content_hash="a" * 64,
        storage_format="lerobot_v3",
        schema_snapshot_id="snap_1",
        package_prefix="pkg/prefix",
        frame_count=frames,
    )


def test_collection_target_sku_quotas_recovery_and_fingerprint() -> None:
    target = CollectionTarget(
        sku_quotas=(
            SkuQuotaItem(sku="box-red", target_episodes=50, notes="glossy"),
            SkuQuotaItem(sku="box-blue", target_episodes=30),
        ),
        a_recovery_target_ratio=0.25,
        scene_fingerprint="  x1l-siteA-v1  ",
    )
    assert target.scene_fingerprint == "x1l-siteA-v1"
    assert len(target.sku_quotas) == 2

    # Duplicate SKU (case-insensitive) must fail validation.
    with pytest.raises(ValidationError):
        CollectionTarget(
            sku_quotas=(
                SkuQuotaItem(sku="Box-Red", target_episodes=10),
                SkuQuotaItem(sku="box-red", target_episodes=20),
            )
        )

    # Empty target with whitespace-only fingerprint must fail validation.
    with pytest.raises(ValidationError):
        CollectionTarget(scene_fingerprint="   ")


def test_instruction_resolution_helpers() -> None:
    assert (
        resolve_tasks_parquet_instruction(
            model_instruction_en="Flip the box",
            model_instruction_zh="翻转箱子",
            description="legacy",
            name="task-name",
        )
        == "Flip the box"
    )
    assert (
        resolve_tasks_parquet_instruction(
            model_instruction_en=" ",
            model_instruction_zh="翻转箱子",
            description="legacy",
            name="task-name",
        )
        == "翻转箱子"
    )
    assert (
        format_bilingual_task_instruction(
            model_instruction_en="Flip the box",
            model_instruction_zh="翻转箱子",
        )
        == "翻转箱子 / Flip the box"
    )


def test_parent_task_lineage_validation_rejects_missing_and_cycles() -> None:
    service = CollectionTaskService()
    root = service.create(
        organization_id="org_1",
        project_id="proj_1",
        command=CreateCollectionTask(
            name="Baseline",
            scenario="table",
            model_instruction_zh="抓取水杯",
            model_instruction_en="Pick up the cup",
            qc_criteria="必须完整抓取并放置",
            target=CollectionTarget(
                a_recovery_target_ratio=0.2,
                scene_fingerprint="calib-202612",
            ),
        ),
        idempotency_key="k-root",
    ).record
    child = service.create(
        organization_id="org_1",
        project_id="proj_1",
        command=CreateCollectionTask(
            name="DAgger R1",
            scenario="table",
            parent_task_spec_id=root.collection_task_id,
        ),
        idempotency_key="k-child",
    ).record
    assert child.parent_task_spec_id == root.collection_task_id

    # Missing parent -> 422
    with pytest.raises(Exception) as exc_info:
        service.create(
            organization_id="org_1",
            project_id="proj_1",
            command=CreateCollectionTask(
                name="Orphan",
                scenario="table",
                parent_task_spec_id="nonexistent_parent",
            ),
            idempotency_key="k-orphan",
        )
    assert "COLLECTION_TASK_PARENT_NOT_FOUND" in str(exc_info.value)

    # Cycle root -> child -> root -> 422
    with pytest.raises(Exception) as cycle_exc:
        service.update(
            organization_id="org_1",
            project_id="proj_1",
            collection_task_id=root.collection_task_id,
            command=UpdateCollectionTask(parent_task_spec_id=child.collection_task_id),
            if_match=service.etag(root),
        )
    assert "COLLECTION_TASK_PARENT_CYCLE" in str(cycle_exc.value)


def test_model_qc_defaults_inherit_task_context_without_hardcoded_x1l() -> None:
    assert "X1L" not in DEFAULT_MODEL_QC_SCHEME.prompt
    assert DEFAULT_MODEL_QC_SCHEME.prompt == ""

    cfg = ModelQcConfig(dataset_ids=("ds_1",))
    assert cfg.task_prompt == ""
    resolved_no_task, _ = apply_task_qc_defaults(cfg, None)
    assert resolved_no_task.task_prompt == DEFAULT_GENERIC_TASK_PROMPT

    task_ctx = TaskQcContext(
        collection_task_id="t1",
        task_code="00000042",
        task_name="Pick Cup",
        task_prompt="抓取水杯 / Pick up the cup",
        qc_criteria="掉落重抓标 A-Recovery",
        a_recovery_target_ratio=0.22,
        scene_fingerprint="fp-a",
    )
    resolved, meta = apply_task_qc_defaults(cfg, task_ctx)
    assert resolved.task_prompt == "抓取水杯 / Pick up the cup"
    assert "掉落重抓标 A-Recovery" in resolved.instructions
    assert resolved.recovery_ratio_warn_threshold == pytest.approx(0.22)
    assert meta["source_task_code"] == "00000042"


def test_stratified_val_split_is_deterministic_and_keeps_multi_ep_skus_in_train() -> None:
    members = [
        SplitMemberSpec(index=i, data_version_id=f"dv_{i:02d}", episode_id=f"ep_{i:02d}", sku=sku)
        for i, sku in enumerate(
            ["skuA"] * 10 + ["skuB"] * 10 + ["skuC"] * 2 + ["skuSingleton"]
        )
    ]
    r1 = assign_stratified_val_split(members, val_split_ratio=0.1)
    r2 = assign_stratified_val_split(members, val_split_ratio=0.1)
    assert r1 == r2
    assert r1.splits == {"train": "0:21", "val": "21:23"}
    assert len(r1.train_indices) == 21
    assert len(r1.val_indices) == 2
    by_sku = {row["sku"]: row for row in r1.per_sku}
    assert by_sku["skuA"]["train"] >= 1 and by_sku["skuA"]["val"] == 1
    assert by_sku["skuB"]["train"] >= 1 and by_sku["skuB"]["val"] == 1
    assert by_sku["skuSingleton"] == {"sku": "skuSingleton", "total": 1, "train": 1, "val": 0}


def test_delivery_plan_omits_null_val_split_ratio_to_preserve_historical_job_id() -> None:
    ref = _ref("ep_1", "dv_1")
    req_without = RequestCollectionDelivery(
        members=(CollectionEpisodeSelection(data=ref),),
        output_format="lerobot",
    )
    req_zero = RequestCollectionDelivery(
        members=(CollectionEpisodeSelection(data=ref),),
        output_format="lerobot",
        val_split_ratio=0.0,
    )
    assert req_zero.val_split_ratio is None
    assert req_without.request_sha256 == req_zero.request_sha256

    plan = CollectionDeliveryPlan(
        members=(
            CollectionDeliveryMember(
                data=ref,
                manifest_sha256="b" * 64,
                selected_depth_profiles={},
                excluded_depth_features=(),
            ),
        ),
        modalities="rgb",
        archive_format="lerobot_collection_zip/5",
        contract_sha256="c" * 64,
        processor_version="hc-lerobot-collection/1",
        reader_version="lerobot/0.7.2",
        merge_gripper_into_action=True,
        include_waist=False,
    )
    dumped = plan.model_dump(mode="json")
    assert "val_split_ratio" not in dumped


def test_preflight_preview_reports_dims_static_joints_and_val_split(tmp_path) -> None:
    import contextlib
    import pyarrow as pa

    # Create a tiny synthetic 18d X1L package where the 4 waist joints are constant (dead axes).
    arm_names = [f"Joint{i}_{s}" for s in ("R", "L") for i in range(1, 8)]
    waist_names = ["JGJ_Joint", "QGJ_Joint", "YGJ_Joint", "QG_Joint"]
    state_names = arm_names + waist_names
    pq_path = tmp_path / "ep.parquet"
    t = np.linspace(0.0, 1.0, 10, dtype=np.float32)
    rng = np.random.default_rng(7)
    arr = np.zeros((10, 18), dtype=np.float32)
    arr[:, :14] = rng.normal(0.0, 0.3, size=(10, 14)).astype(np.float32)
    arr[:, 14:] = 0.0  # waist dead axes
    table = pa.table(
        {
            "observation.state": pa.FixedSizeListArray.from_arrays(pa.array(arr.ravel(), pa.float32()), 18),
            "action": pa.FixedSizeListArray.from_arrays(pa.array(arr.ravel(), pa.float32()), 18),
            "timestamp": pa.array(t, pa.float32()),
            "episode_index": pa.array([0] * 10, pa.int64()),
            "frame_index": pa.array(list(range(10)), pa.int64()),
            "index": pa.array(list(range(10)), pa.int64()),
            "task_index": pa.array([0] * 10, pa.int64()),
        }
    )
    pq.write_table(table, pq_path)

    info = {
        "codebase_version": "v3.0",
        "robot_type": "x1l",
        "fps": 30,
        "total_episodes": 1,
        "total_frames": 10,
        "features": {
            "observation.state": {"dtype": "float32", "shape": [18], "names": state_names},
            "action": {"dtype": "float32", "shape": [18], "names": state_names},
            "action.hand.left": {"dtype": "float32", "shape": [1], "names": ["gripper_bin"]},
            "action.hand.right": {"dtype": "float32", "shape": [1], "names": ["gripper_bin"]},
            "timestamp": {"dtype": "float32", "shape": [1], "names": None},
            "episode_index": {"dtype": "int64", "shape": [1], "names": None},
            "frame_index": {"dtype": "int64", "shape": [1], "names": None},
            "index": {"dtype": "int64", "shape": [1], "names": None},
            "task_index": {"dtype": "int64", "shape": [1], "names": None},
        },
    }

    class FakePackage:
        def __init__(self):
            self.manifest = SimpleNamespace(input=SimpleNamespace(robot_id="robot_x1l"))

        def document(self, rel):
            if rel == "meta/info.json":
                return json.loads(json.dumps(info))
            if rel == "hc/modalities.json":
                return {"depth": {}}
            raise KeyError(rel)

        @contextlib.contextmanager
        def file(self, rel):
            yield pq_path

    fake_pkg = FakePackage()
    service = SimpleNamespace(
        repository=None,
        packages=SimpleNamespace(files=SimpleNamespace(open=lambda *_a: fake_pkg)),
    )
    refs = (_ref("ep_1", "dv_1", 10), _ref("ep_2", "dv_2", 10))

    # Default: include_waist=False -> 14/16 dims, 4 waist axes stripped, ZERO dead axes!
    res_arms = compute_export_preflight_preview(
        service,
        RequestExportPreflightPreview(
            members=refs,
            output_format="lerobot",
            include_waist=False,
            merge_gripper_into_action=True,
            val_split_ratio=0.1,
        ),
        ("org_1", "proj_1", "cn-bj"),
    )
    assert res_arms.state_dim == 14
    assert res_arms.action_dim == 16
    assert set(res_arms.stripped_waist_joints) == set(waist_names)
    assert len(res_arms.static_joints) == 0
    assert res_arms.split_preview is not None
    assert res_arms.split_preview.train_count == 1
    assert res_arms.split_preview.val_count == 1

    # include_waist=True -> 18/20 dims, hits all 4 static waist joint warnings!
    res_waist = compute_export_preflight_preview(
        service,
        RequestExportPreflightPreview(
            members=refs,
            output_format="lerobot",
            include_waist=True,
            merge_gripper_into_action=True,
        ),
        ("org_1", "proj_1", "cn-bj"),
    )
    assert res_waist.state_dim == 18
    assert res_waist.action_dim == 20
    assert {j.name for j in res_waist.static_joints} == set(waist_names)


def test_write_committed_collection_overrides_task_instruction_and_writes_split_manifest(tmp_path) -> None:
    from hc_data_platform.episode_store.collection_export import CollectionSource
    from hc_data_platform.episode_store.exports.committed_lerobot import write_committed_collection
    from tests.episode_store.test_lerobot_v3_training_export import _build_synthetic_episode

    arm_names = [f"Joint{i}_{s}" for s in ("R", "L") for i in range(1, 8)]
    waist_names = ["JGJ_Joint", "QGJ_Joint", "YGJ_Joint", "QG_Joint"]
    body_names = arm_names + waist_names

    sources = []
    for idx, sku in enumerate(("sku_a", "sku_a", "sku_b", "sku_b")):
        pkg, *_ = _build_synthetic_episode(
            tmp_path / "src",
            episode_id=f"ep_{idx:02d}",
            n_frames=10,
            robot_type="x1l",
            robot_id="robot_x1l",
            body_names=body_names,
            hand_left_names=["gripper_bin"],
            hand_right_names=["gripper_bin"],
            task="raw legacy task",
            fps=30,
        )
        sources.append(
            CollectionSource(
                pkg,
                robot_type="x1l",
                task_instruction="Pick and flip the box",
                sku_key=sku,
            )
        )

    from tests.episode_store.test_commit_services import scoped

    out_dir = tmp_path / "out"
    with scoped(sources[0].package.receipt.data):
        manifest, _ = write_committed_collection(
            out_dir,
            sources,
            modalities="rgb",
            checkpoint=lambda: None,
            strip_hc_columns=True,
            clean_dataset=True,
            cast_float64_to_float32=True,
            strip_non_training_columns=True,
            merge_gripper_into_action=True,
            include_waist=False,
            pack_data_files=True,
            normalize_timestamps=True,
            val_split_ratio=0.25,
        )
    info = json.loads((out_dir / "meta/info.json").read_text(encoding="utf-8"))
    assert info["splits"] == {"train": "0:3", "val": "3:4"}
    assert info["total_episodes"] == 4
    tasks_rows = pq.read_table(out_dir / "meta/tasks.parquet").to_pylist()
    assert [r["task"] for r in tasks_rows] == ["Pick and flip the box"]

    split_manifest_path = out_dir / "meta/split_manifest.json"
    assert split_manifest_path.is_file()
    sm = json.loads(split_manifest_path.read_text(encoding="utf-8"))
    assert sm["format"] == "hc-episode-split/1"
    assert sm["train_count"] == 3
    assert sm["val_count"] == 1
    assert sm["train_episode_indices"] == [0, 1, 2]
    assert sm["val_episode_indices"] == [3]
    assert sm["lerobot_train_episodes_arg"] == "--dataset.episodes=[0,1,2]"
    assert sm["lerobot_exclude_val_episodes_arg"] == "--dataset.exclude_episodes=[3]"
    assert "lerobot-train" in sm["lerobot_train_note"]
    assert "0.7.2" in sm["lerobot_train_note"]
    assert len(sm["episodes"]) == 4
    assert {r["sku"] for r in sm["per_sku"]} == {"sku_a", "sku_b"}
    assert any(f["path"] == "meta/split_manifest.json" for f in manifest["files"])


def test_task_instruction_lang_hash_stability_and_resolution() -> None:
    from hc_data_platform.collection_tasks.models import resolve_tasks_parquet_instruction
    from hc_data_platform.episode_store.collection_delivery_models import (
        CollectionEpisodeSelection,
        RequestCollectionDelivery,
    )
    from hc_data_platform.episode_store.models import DataVersionRef, EpisodeIdentity

    assert (
        resolve_tasks_parquet_instruction(
            model_instruction_en="Pick up the box",
            model_instruction_zh="抓起箱子",
            preferred_lang="en",
        )
        == "Pick up the box"
    )
    assert (
        resolve_tasks_parquet_instruction(
            model_instruction_en="Pick up the box",
            model_instruction_zh="抓起箱子",
            preferred_lang="zh",
        )
        == "抓起箱子"
    )
    assert (
        resolve_tasks_parquet_instruction(
            model_instruction_en="Pick up the box",
            model_instruction_zh="",
            preferred_lang="zh",
        )
        == "Pick up the box"
    )

    ref = DataVersionRef(
        identity=EpisodeIdentity(
            organization_id="org-1",
            project_id="proj-1",
            region_code="cn-1",
            dataset_id="ds-1",
            episode_id="ep_lang",
            rollout_id="roll_lang",
        ),
        data_version_id="dv_" + "f" * 64,
        version=1,
        content_hash="f" * 64,
        schema_snapshot_id="ss_1",
        frame_count=10,
        storage_format="lerobot_v3",
        package_prefix="pkg/ep_lang",
    )
    req_default = RequestCollectionDelivery(
        members=(CollectionEpisodeSelection(data=ref),),
        output_format="lerobot",
        modalities="auto",
    )
    req_en = RequestCollectionDelivery(
        members=(CollectionEpisodeSelection(data=ref),),
        output_format="lerobot",
        modalities="auto",
        task_instruction_lang="en",
    )
    req_zh = RequestCollectionDelivery(
        members=(CollectionEpisodeSelection(data=ref),),
        output_format="lerobot",
        modalities="auto",
        task_instruction_lang="zh",
    )
    assert req_default.request_sha256 == req_en.request_sha256
    assert req_default.request_sha256 != req_zh.request_sha256


def test_preflight_warns_on_pending_deletion_and_latest_model_qc_reject(monkeypatch) -> None:
    from types import SimpleNamespace

    import hc_data_platform.episode_store.export_preflight as ep_mod
    from hc_data_platform.episode_store.models import DataVersionRef, EpisodeIdentity

    ref = DataVersionRef(
        identity=EpisodeIdentity(
            organization_id="org-1",
            project_id="proj-1",
            region_code="cn-1",
            dataset_id="ds-1",
            episode_id="ep_risk",
            rollout_id="roll_risk",
        ),
        data_version_id="dv_" + "1" * 64,
        version=1,
        content_hash="1" * 64,
        schema_snapshot_id="ss_1",
        frame_count=10,
        storage_format="lerobot_v3",
        package_prefix="pkg/ep_risk",
    )
    monkeypatch.setattr(ep_mod, "_resolve_approved_exclusions", lambda *_a, **_kw: {})
    monkeypatch.setattr(
        ep_mod,
        "_resolve_task_metadata_for_versions",
        lambda *_a, preferred_lang="en", **_kw: {
            ref.data_version_id: {
                "task_instruction": "抓起箱子" if preferred_lang == "zh" else "Pick up the box",
                "scene_fingerprint": None,
                "sku_quotas": (),
            }
        },
    )
    monkeypatch.setattr(ep_mod, "_count_pending_deletion_episodes", lambda *_a, **_kw: 2)
    monkeypatch.setattr(ep_mod, "_count_latest_model_qc_reject_episodes", lambda *_a, **_kw: 1)

    svc = SimpleNamespace(repository=None, packages=None)
    preview = ep_mod.compute_export_preflight_preview(
        svc,
        ep_mod.RequestExportPreflightPreview(
            members=(ref,),
            output_format="lerobot",
            modalities="auto",
            task_instruction_lang="zh",
        ),
        ("org-1", "proj-1", "cn-1"),
    )
    assert preview.resolved_task_instructions == ("抓起箱子",)
    assert preview.pending_deletion_episode_count == 2
    assert preview.latest_model_qc_reject_episode_count == 1
    assert any("DELETE_DATA" in w for w in preview.warnings)
    assert any("Reject" in w for w in preview.warnings)
