"""Unit tests for 3-layer model QC (L1 signals, L3 sampling/W-curve/tiering, batch report)."""

from __future__ import annotations

import numpy as np

from hc_data_platform.quality.model_qc import (
    L1EpisodeResult,
    L2EpisodeResult,
    L3ModelVerdict,
    ModelQcConfig,
    ModelQcEpisodeItem,
    apply_progress_curve_recovery_rule,
    build_batch_health_report,
    classify_episode_tier,
    compute_batch_joint_stats,
    evaluate_episode_l1_signals,
    select_l3_sample_steps,
)


def _cfg(**overrides) -> ModelQcConfig:
    return ModelQcConfig(dataset_ids=("ds-1",), **overrides)


def test_l1_rejects_nan_inf_mismatch_timestamp_dead_and_brightness():
    cfg = _cfg()
    states = np.zeros((30, 14), dtype=np.float64)
    states[5, 0] = np.nan
    ts = np.arange(30, dtype=np.float64) / 30.0
    ts[15:] = ts[15:] + 0.5  # > 2.5/30 gap while remaining strictly increasing

    res = evaluate_episode_l1_signals(
        states=states,
        actions=None,
        timestamps=ts,
        fps=30.0,
        joint_names=None,
        video_stats={
            "head": {"observed_frames": 28, "dead_frames": True, "brightness_issue": True}
        },
        q_med=None,
        config=cfg,
    )
    assert res.passed is False
    assert set(res.hard_reject_reasons) == {
        "l1_nan_inf",
        "l1_timestamp_gap",
        "l1_video_frame_mismatch",
        "l1_dead_frames",
        "l1_black_or_overexposed",
    }


def test_l1_startup_action_spike_is_flagged_not_rejected():
    cfg = _cfg()
    states = np.zeros((60, 14), dtype=np.float64)
    actions = np.zeros((60, 14), dtype=np.float64)
    # Action spikes at startup frame 4 (static zone); obs moves smoothly starting at frame 20.
    actions[4, 0] = 0.45
    states[20:, 0] = np.linspace(0.0, 0.4, 40)
    actions[20:, 0] = states[20:, 0]

    res = evaluate_episode_l1_signals(
        states=states,
        actions=actions,
        timestamps=np.arange(60, dtype=np.float64) / 30.0,
        fps=30.0,
        joint_names=None,
        video_stats={"head": {"observed_frames": 60, "dead_frames": False, "brightness_issue": False}},
        q_med=np.zeros(14),
        config=cfg,
    )
    assert res.passed is True
    assert "startup_action_spike" in res.flags


def test_l1_mid_jump_and_tracking_runaway_reject():
    cfg = _cfg()
    states = np.zeros((60, 14), dtype=np.float64)
    actions = np.zeros((60, 14), dtype=np.float64)
    states[20:, 0] = np.linspace(0.05, 0.3, 40)
    states[35, 0] += 0.45  # > 0.3 mid-task jump
    actions[25:50, 1] = 0.8  # > 0.5 rad error for 25 frames (> 0.5s @ 30fps)

    res = evaluate_episode_l1_signals(
        states=states,
        actions=actions,
        timestamps=np.arange(60, dtype=np.float64) / 30.0,
        fps=30.0,
        joint_names=None,
        video_stats={},
        q_med=None,
        config=cfg,
    )
    assert res.passed is False
    assert "l1_mid_joint_jump" in res.hard_reject_reasons
    assert "l1_tracking_runaway" in res.hard_reject_reasons


def test_batch_stats_detects_static_joints_and_start_pose_outlier():
    eps = [np.zeros((30, 16), dtype=np.float64) for _ in range(5)]
    for ep in eps:
        ep[:, 0] = np.linspace(0.0, 0.5, 30)
    # Dim 15 never moves (static dead axis); ep[4] starts with outlier on dim 0 without mid jump.
    eps[4][:, 0] = np.linspace(0.4, 0.6, 30)

    static_joints, static_idx, q_med = compute_batch_joint_stats(
        eps, [f"j{i}" for i in range(16)], static_joint_std_rad=1e-3
    )
    assert 15 in static_idx
    assert 0 not in static_idx
    assert any(j["name"] == "j15" for j in static_joints)

    res = evaluate_episode_l1_signals(
        states=eps[4],
        actions=None,
        timestamps=None,
        fps=30.0,
        joint_names=None,
        video_stats={},
        q_med=q_med,
        static_joint_indices=static_idx,
        config=_cfg(),
    )
    assert res.passed is True
    assert "start_pose_outlier" in res.flags


def test_l3_sampling_includes_anchors_and_gripper_transitions():
    grippers = np.zeros((300, 2), dtype=np.float64)
    grippers[80:, 0] = 1.0
    grippers[210:, 0] = 0.0
    steps = select_l3_sample_steps(
        total_frames=300,
        keep_start=15,
        keep_end=285,
        fps=30.0,
        grippers=grippers,
        sample_fps=1.5,
        min_frames=12,
        max_frames=24,
    )
    assert steps[0] == 0
    assert steps[-1] == 299
    assert 12 <= len(steps) <= 24
    assert 79 in steps or 81 in steps


def test_progress_curve_w_shape_promotes_recovery_instead_of_reject():
    success, recovery, triggered = apply_progress_curve_recovery_rule(
        task_success=None,
        has_recovery=False,
        progress_scores=[0.1, 0.45, 0.65, 0.30, 0.55, 0.92],
        end_threshold=0.85,
        recovery_drop_threshold=0.2,
    )
    assert success is True
    assert recovery is True
    assert triggered is True


def test_tier_classification_protects_recovery_and_flags_review():
    cfg = _cfg()
    l1_ok = L1EpisodeResult(passed=True)

    # Golden A-Recovery
    tier, _ = classify_episode_tier(
        l1=l1_ok,
        l2=None,
        l3=L3ModelVerdict(
            executed=True,
            task_success=True,
            confidence=0.92,
            has_recovery=True,
            start_scene_valid=True,
            visual_anomaly="none",
        ),
        config=cfg,
    )
    assert tier == "A-Recovery"

    # Uncertain confidence with recovery -> Review with explicit keep notice
    tier, reasons = classify_episode_tier(
        l1=l1_ok,
        l2=None,
        l3=L3ModelVerdict(
            executed=True,
            task_success=True,
            confidence=0.55,
            has_recovery=True,
            start_scene_valid=True,
            visual_anomaly="none",
        ),
        config=cfg,
    )
    assert tier == "Review"
    assert any("恢复" in r for r in reasons)

    # mid_stall -> Review
    tier, reasons = classify_episode_tier(
        l1=l1_ok,
        l2=L2EpisodeResult(
            repaired=True,
            total_frames=200,
            keep_start=10,
            keep_end=190,
            head_trimmed=10,
            tail_trimmed=10,
            kept_frames=180,
            mid_stall=True,
            mid_stall_span=(40, 150),
            status="WILL_TRIM",
        ),
        l3=None,
        config=cfg,
    )
    assert tier == "Review"
    assert "mid_stall" in reasons

    # Heavy occlusion -> Reject
    tier, reasons = classify_episode_tier(
        l1=l1_ok,
        l2=None,
        l3=L3ModelVerdict(
            executed=True,
            task_success=True,
            confidence=0.9,
            has_recovery=False,
            start_scene_valid=True,
            visual_anomaly="heavy_occlusion",
        ),
        config=cfg,
    )
    assert tier == "Reject"
    assert "l3_heavy_occlusion" in reasons


def test_batch_health_report_warnings_and_markdown():
    items = [
        ModelQcEpisodeItem(
            dataset_id="ds-1",
            episode_id=f"ep{i}",
            data_version_id=f"dv{i}",
            tier="A-Standard" if i < 8 else ("Reject" if i == 8 else "Review"),
            tier_reasons=("l1_dead_frames",) if i == 8 else (),
            l1=L1EpisodeResult(passed=(i != 8), hard_reject_reasons=("l1_dead_frames",) if i == 8 else ()),
            l2=L2EpisodeResult(
                repaired=(i < 5),
                total_frames=100,
                keep_start=10 if i < 5 else 0,
                keep_end=95 if i < 5 else 100,
                head_trimmed=10 if i < 5 else 0,
                tail_trimmed=5 if i < 5 else 0,
                kept_frames=85 if i < 5 else 100,
                status="WILL_TRIM" if i < 5 else "NO_TRIM_NEEDED",
            ),
            l3=L3ModelVerdict(
                executed=True,
                task_success=(i != 8),
                confidence=0.9,
                has_recovery=False,
                visual_anomaly="none",
                object_cluster="红袋" if i < 8 else "蓝袋",
            ),
        )
        for i in range(10)
    ]
    report = build_batch_health_report(
        items=items,
        static_joints=[{"index": 14, "name": "leg_1", "std_rad": 0.0}],
        recovery_ratio_warn_threshold=0.15,
    )
    assert report.total_episodes == 10
    assert report.l2_repaired_count == 5
    assert report.recovery_warning is not None
    assert "蓝袋" in report.long_tail_clusters
    assert report.top_reject_reasons == ({"reason": "l1_dead_frames", "count": 1},)
    assert "批次模型质检体检报表" in report.markdown
    assert "leg_1" in report.markdown


def test_model_qc_scheme_store_crud_and_conflict():
    from hc_data_platform.core.errors import ProblemException
    from hc_data_platform.quality.model_qc import ModelQcScheme
    from hc_data_platform.quality.model_qc_router import ModelQcSchemeStore

    store = ModelQcSchemeStore(None, "org-t1", "proj-t1")
    initial = store.list()
    assert len(initial) == 1
    assert initial[0].is_default is True

    created = store.save(
        ModelQcScheme(
            name="自定义质检方案",
            revision=0,
            model_name="qwen-vl-max",
            instructions="说明",
            prompt="提示词",
        )
    )
    assert created.revision == 1
    assert created.model_name == "qwen-vl-max"
    assert created.is_default is False

    # Stale revision -> 409
    try:
        store.save(created.model_copy(update={"revision": 0}))
        raise AssertionError("expected conflict")
    except ProblemException as exc:
        assert exc.problem.status == 409

    updated = store.save(created.model_copy(update={"prompt": "新提示词"}))
    assert updated.revision == 2
    assert store.list()[0].prompt == "新提示词"

    store.delete("自定义质检方案")
    assert store.list()[0].is_default is True


def test_sync_qc_items_to_annotation_trim_recovery_tag_and_reject_delete():
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from hc_data_platform.annotation.models import (
        AnnotationActor,
        AnnotationStatus,
        SelfReviewPolicy,
        SubmissionKind,
    )
    from hc_data_platform.annotation.service import InMemoryAnnotationService
    from hc_data_platform.episode_store.models import DataVersionRef, EpisodeIdentity
    from hc_data_platform.quality.model_qc import ModelQcSyncRequest
    from hc_data_platform.quality.model_qc_router import (
        RECOVERY_TAG_LABEL,
        sync_qc_items_to_annotation,
    )

    def _ref(ep: str, dv: str) -> DataVersionRef:
        return DataVersionRef(
            identity=EpisodeIdentity(
                organization_id="org-1",
                project_id="proj-1",
                region_code="cn-1",
                dataset_id="ds-1",
                episode_id=ep,
                rollout_id=f"roll-{ep}",
            ),
            data_version_id=dv,
            version=1,
            content_hash="a" * 64,
            schema_snapshot_id="ss_1",
            frame_count=60,
            storage_format="lerobot_v3",
            package_prefix=f"pkg/{ep}",
        )

    r_rec = _ref("ep_rec", "dv_" + "a" * 64)
    r_rej = _ref("ep_rej", "dv_" + "b" * 64)
    packages = SimpleNamespace(
        collections=SimpleNamespace(
            current=lambda _ds, project_id=None: SimpleNamespace(version=1, episodes=(r_rec, r_rej))
        ),
        repository=None,
    )
    service = InMemoryAnnotationService(
        clock=lambda: datetime(2026, 12, 23, tzinfo=timezone.utc),
        self_review_policy=SelfReviewPolicy.ALLOW,
    )
    actor = AnnotationActor(
        actor_id="user-1",
        project_ids=frozenset({"proj-1"}),
        capabilities=frozenset(
            {
                "annotation_task.read",
                "annotation_task.claim",
                "annotation_task.assign",
                "annotation.save",
                "annotation.submit",
            }
        ),
    )

    items = (
        ModelQcEpisodeItem(
            dataset_id="ds-1",
            episode_id="ep_rec",
            data_version_id=r_rec.data_version_id,
            tier="A-Recovery",
            tier_reasons=("l3_has_recovery",),
            l1=L1EpisodeResult(passed=True),
            l2=L2EpisodeResult(
                repaired=True,
                total_frames=60,
                keep_start=15,
                keep_end=55,
                head_trimmed=15,
                tail_trimmed=5,
                kept_frames=40,
                exclusions=((0, 15), (55, 60)),
                status="WILL_TRIM",
            ),
            l3=L3ModelVerdict(executed=True, task_success=True, has_recovery=True, confidence=0.9),
        ),
        ModelQcEpisodeItem(
            dataset_id="ds-1",
            episode_id="ep_rej",
            data_version_id=r_rej.data_version_id,
            tier="Reject",
            tier_reasons=("l1_dead_frames",),
            l1=L1EpisodeResult(passed=False, hard_reject_reasons=("l1_dead_frames",)),
        ),
    )

    resp = sync_qc_items_to_annotation(
        packages=packages,
        annotation_service=service,
        auth=actor,
        organization_id="org-1",
        project_id="proj-1",
        region_code="cn-1",
        dataset_ids=("ds-1",),
        items=items,
        request=ModelQcSyncRequest(
            apply_l2_trim=True,
            tag_recovery=True,
            submit_reject_deletion=True,
        ),
    )
    assert resp.trimmed_count == 1
    assert resp.recovery_tagged_count == 1
    assert resp.deletion_submitted_count == 1
    assert resp.failed_count == 0

    rec_task_id = f"trim_{r_rec.data_version_id[:24]}"
    rec_excl = service.effective_exclusions(rec_task_id, actor=actor)
    assert [(r.start_step, r.end_step) for r in rec_excl] == [(0, 15), (55, 60)]
    rec_rev = service.get_revision(rec_task_id, 1, actor)
    assert any(t.label == RECOVERY_TAG_LABEL for t in rec_rev.tags)

    rej_task_id = f"mqc_{r_rej.data_version_id[:24]}"
    rej_task = service.read_task(rej_task_id, actor)
    assert rej_task.status is AnnotationStatus.SUBMITTED
    rej_sub = service.get_submission(rej_task_id, rej_task.current_submission_id, actor)
    assert rej_sub.submission_kind is SubmissionKind.DELETE_DATA
