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
    assert steps[0] == 15
    assert steps[-1] == 284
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


def test_l1_startup_tracking_mismatch_does_not_reject_and_allows_l2_rescue():
    from hc_data_platform.continuous_recordings.frame_trimming import (
        CANONICAL_DUAL_ARM_JOINTS,
        detect_static_trim_bounds,
    )

    n = 100
    states = np.zeros((n, 14), dtype=np.float64)
    actions = np.zeros((n, 14), dtype=np.float64)
    # Frames 0..44 (1.5s > 0.5s): stationary arm, VR controller offset by 0.8 rad
    actions[:45, 0] = 0.8
    # Frames 45..85: aligned motion
    ramp = np.linspace(0.05, 0.6, 41)
    states[45:86, 0] = ramp
    actions[45:86, 0] = ramp
    states[86:, 0] = 0.6
    actions[86:, 0] = 0.6

    l1 = evaluate_episode_l1_signals(
        states=states,
        actions=actions,
        timestamps=np.arange(n, dtype=np.float64) / 30.0,
        fps=30.0,
        joint_names=CANONICAL_DUAL_ARM_JOINTS,
        video_stats={},
        q_med=None,
        static_joint_indices=(),
        config=ModelQcConfig(dataset_ids=("ds-1",)),
    )
    assert l1.passed is True
    assert "l1_tracking_runaway" not in l1.hard_reject_reasons
    assert "startup_tracking_mismatch" in l1.flags

    det = detect_static_trim_bounds(
        states,
        actions=actions,
        fps=30.0,
        threshold_rad=0.02,
        head_buffer_frames=5,
        tail_buffer_frames=10,
        tracking_max_err_rad=0.25,
    )
    assert det.t_move == 45
    assert det.keep_start == 45
    assert det.exclusions[0] == (0, 45)


def test_l1_mid_episode_tracking_runaway_still_rejects():
    from hc_data_platform.continuous_recordings.frame_trimming import (
        CANONICAL_DUAL_ARM_JOINTS,
    )

    n = 100
    states = np.zeros((n, 14), dtype=np.float64)
    actions = np.zeros((n, 14), dtype=np.float64)
    ramp = np.linspace(0.05, 0.8, 80)
    states[10:90, 0] = ramp
    actions[10:90, 0] = ramp
    # Mid-episode runaway: 20 frames (0.67s > 0.5s)
    actions[40:60, 0] = states[40:60, 0] + 0.8
    states[90:, 0] = 0.8
    actions[90:, 0] = 0.8

    l1 = evaluate_episode_l1_signals(
        states=states,
        actions=actions,
        timestamps=np.arange(n, dtype=np.float64) / 30.0,
        fps=30.0,
        joint_names=CANONICAL_DUAL_ARM_JOINTS,
        video_stats={},
        q_med=None,
        static_joint_indices=(),
        config=ModelQcConfig(dataset_ids=("ds-1",)),
    )
    assert l1.passed is False
    assert "l1_tracking_runaway" in l1.hard_reject_reasons


def test_model_qc_job_store_persists_across_memory_clear():
    from contextlib import contextmanager
    from hc_data_platform.quality.model_qc import BatchHealthReport
    from hc_data_platform.quality.model_qc_router import (
        ModelQcJobStatus,
        ModelQcJobStore,
        _JOB_LOCK,
        _JOBS,
    )

    rows: dict[str, tuple] = {}

    class _FakeCursor:
        def __init__(self):
            self._one = None
            self._many = []

        def execute(self, sql, params=None):
            s = " ".join(sql.split())
            if s.startswith("INSERT INTO quality.model_qc_jobs"):
                (
                    job_id, org_id, proj_id, region_code,
                    status, created_at, updated_at,
                    processed, total, error,
                    cfg_j, items_j, rep_j,
                ) = params
                rows[job_id] = (
                    job_id, org_id, proj_id, region_code,
                    status, created_at, updated_at,
                    processed, total, error,
                    cfg_j.obj, items_j.obj, rep_j.obj if rep_j is not None else None,
                )
            elif "FROM quality.model_qc_jobs WHERE job_id =" in s:
                jid, org, proj, reg = params
                r = rows.get(jid)
                if r and r[1:4] == (org, proj, reg):
                    self._one = (r[0], *r[4:])
                else:
                    self._one = None
            elif "FROM quality.model_qc_jobs WHERE organization_id =" in s:
                org, proj, reg, lim = params
                matched = [r for r in rows.values() if r[1:4] == (org, proj, reg)]
                matched.sort(key=lambda r: r[5], reverse=True)
                self._many = [(r[0], *r[4:]) for r in matched[:lim]]
            elif s.startswith("UPDATE quality.model_qc_jobs"):
                now, jid, org, proj, reg = params
                r = rows.get(jid)
                if r and r[1:4] == (org, proj, reg) and r[4] in ("queued", "running"):
                    nr = (*r[:4], "cancelled", r[5], now, *r[7:])
                    rows[jid] = nr
                    self._one = (nr[0], *nr[4:])
                else:
                    self._one = None

        def fetchone(self):
            return self._one

        def fetchall(self):
            return self._many

    class _FakeRepo:
        @contextmanager
        def transaction(self):
            yield _FakeCursor()

    store = ModelQcJobStore(_FakeRepo(), "org-1", "proj-1", "cn-1")
    cfg = ModelQcConfig(dataset_ids=("ds-1",))
    report = BatchHealthReport(
        total_episodes=1,
        tier_counts={"A-Standard": 1, "A-Recovery": 0, "Review": 0, "Reject": 0},
        tier_ratios={"A-Standard": 1.0, "A-Recovery": 0.0, "Review": 0.0, "Reject": 0.0},
        l2_repaired_count=0,
        top_reject_reasons=(),
        static_joints=(),
        recovery_ratio=0.0,
        recovery_warning="A-Recovery ratio < 15%",
        object_cluster_distribution=(),
        long_tail_clusters=(),
        markdown="# report",
    )
    snap = ModelQcJobStatus(
        job_id="mqc_persist_01",
        status="done",
        created_at=100.0,
        updated_at=105.0,
        processed_episodes=1,
        total_episodes=1,
        error=None,
        config=cfg,
        items=(),
        report=report,
    )
    store.upsert(snap)
    with _JOB_LOCK:
        _JOBS.clear()

    loaded = store.get("mqc_persist_01")
    assert loaded is not None
    assert loaded.status == "done"
    assert loaded.report is not None
    assert loaded.report.recovery_warning == "A-Recovery ratio < 15%"
    listed = store.list_recent(limit=10)
    assert [j.job_id for j in listed] == ["mqc_persist_01"]


def test_sync_auto_approve_l2_trim_only_approves_non_reject():
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from hc_data_platform.annotation.models import (
        AnnotationActor,
        AnnotationStatus,
        SelfReviewPolicy,
    )
    from hc_data_platform.annotation.service import InMemoryAnnotationService
    from hc_data_platform.episode_store.models import DataVersionRef, EpisodeIdentity
    from hc_data_platform.quality.model_qc import (
        L1EpisodeResult,
        L2EpisodeResult,
        ModelQcEpisodeItem,
        ModelQcSyncRequest,
    )
    from hc_data_platform.quality.model_qc_router import sync_qc_items_to_annotation

    def _ref(eid: str, dv: str):
        ident = EpisodeIdentity(
            organization_id="org-1",
            project_id="proj-1",
            region_code="cn-1",
            dataset_id="ds-1",
            episode_id=eid,
            rollout_id=f"r-{eid}",
        )
        return DataVersionRef(
            identity=ident,
            data_version_id=dv,
            version=1,
            content_hash="a" * 64,
            schema_snapshot_id="ss_1",
            frame_count=60,
            storage_format="lerobot_v3",
            package_prefix=f"pkg/{eid}",
        )

    r_std = _ref("ep_std", "dv_" + "c" * 64)
    r_rej = _ref("ep_rej", "dv_" + "d" * 64)
    packages = SimpleNamespace(
        collections=SimpleNamespace(
            current=lambda ds_id, project_id=None: SimpleNamespace(
                version=1, episodes=(r_std, r_rej)
            )
        ),
        repository=None,
    )
    service = InMemoryAnnotationService(
        clock=lambda: datetime(2026, 12, 23, tzinfo=timezone.utc),
        self_review_policy=SelfReviewPolicy.ALLOW,
    )
    actor = AnnotationActor(
        actor_id="reviewer-1",
        project_ids=frozenset({"proj-1"}),
        capabilities=frozenset(
            {
                "annotation_task.read",
                "annotation_task.claim",
                "annotation_task.assign",
                "annotation.save",
                "annotation.submit",
                "annotation.review",
            }
        ),
    )
    items = (
        ModelQcEpisodeItem(
            dataset_id="ds-1",
            episode_id="ep_std",
            data_version_id=r_std.data_version_id,
            tier="A-Standard",
            l1=L1EpisodeResult(passed=True),
            l2=L2EpisodeResult(
                total_frames=60,
                keep_start=15,
                keep_end=55,
                head_trimmed=15,
                tail_trimmed=5,
                kept_frames=40,
                status="WILL_TRIM",
                exclusions=((0, 15), (55, 60)),
                repaired=True,
            ),
        ),
        ModelQcEpisodeItem(
            dataset_id="ds-1",
            episode_id="ep_rej",
            data_version_id=r_rej.data_version_id,
            tier="Reject",
            tier_reasons=("l1_black_screen",),
            l1=L1EpisodeResult(passed=False, hard_reject_reasons=("l1_black_screen",)),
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
            tag_recovery=False,
            submit_reject_deletion=True,
            auto_approve_l2_trim=True,
        ),
    )
    assert resp.trimmed_count == 1
    assert resp.auto_approved_count == 1
    assert resp.deletion_submitted_count == 1
    assert resp.failed_count == 0

    std_task = service.read_task(f"trim_{r_std.data_version_id[:24]}", actor)
    assert std_task.status is AnnotationStatus.APPROVED
    assert std_task.approved_review_id is not None

    rej_task = service.read_task(f"mqc_{r_rej.data_version_id[:24]}", actor)
    assert rej_task.status is AnnotationStatus.SUBMITTED


def test_replay_excluded_frames_and_data_version_filter() -> None:
    from hc_data_platform.quality.model_qc_router import _replay_excluded_frames

    assert _replay_excluded_frames(
        [(1, "EXCLUDE", 0, 15), (1, "EXCLUDE", 50, 60), (2, "RESTORE", 5, 10)],
        max_revision=2,
    ) == 20
    assert _replay_excluded_frames(
        [(1, "EXCLUDE", 0, 15), (3, "EXCLUDE", 20, 30)],
        max_revision=2,
    ) == 15

    cfg = ModelQcConfig(
        dataset_ids=("ds-1",),
        data_version_ids=("dv_only",),
        enable_l1=True,
        enable_l2=False,
        enable_l3=False,
    )
    assert cfg.data_version_ids == ("dv_only",)
    assert cfg.enable_l2 is False


def test_keep_window_from_exclusions_variants() -> None:
    from types import SimpleNamespace

    from hc_data_platform.quality.model_qc import keep_window_from_exclusions

    assert keep_window_from_exclusions(100, ()) == (0, 100)
    assert keep_window_from_exclusions(0, [(0, 10)]) == (0, 0)
    # Head trim only
    assert keep_window_from_exclusions(100, [(0, 20)]) == (20, 100)
    # Tail trim only
    assert keep_window_from_exclusions(100, [SimpleNamespace(start_step=80, end_step=100)]) == (0, 80)
    # Head + tail + middle (middle does not shrink outer window)
    assert keep_window_from_exclusions(
        100,
        [{"start_step": 0, "end_step": 15}, (40, 50), (85, 100)],
    ) == (15, 85)
    # Overlapping & adjacent head spans merged
    assert keep_window_from_exclusions(100, [(0, 10), (10, 25), (20, 30)]) == (30, 100)
    # Full exclusion falls back to full episode
    assert keep_window_from_exclusions(100, [(0, 60), (60, 100)]) == (0, 100)


def test_run_model_qc_batch_uses_approved_exclusions_for_l3_when_l2_disabled(monkeypatch) -> None:
    from types import SimpleNamespace

    import hc_data_platform.quality.model_qc as model_qc_mod
    from hc_data_platform.episode_store.models import DataVersionRef, EpisodeIdentity

    ref = DataVersionRef(
        identity=EpisodeIdentity(
            organization_id="org-1",
            project_id="proj-1",
            region_code="cn-1",
            dataset_id="ds-1",
            episode_id="ep_1",
            rollout_id="roll_1",
        ),
        data_version_id="dv_" + "c" * 64,
        version=1,
        content_hash="c" * 64,
        schema_snapshot_id="ss_1",
        frame_count=120,
        storage_format="lerobot_v3",
        package_prefix="pkg/ep_1",
    )
    states = np.zeros((120, 14), dtype=np.float64)
    states[:, 0] = np.linspace(0.0, 1.0, 120)
    fake_signals = {
        "info": {"fps": 30.0, "features": {}},
        "fps": 30.0,
        "joint_names": tuple(f"j{i}" for i in range(14)),
        "states": states,
        "actions": states.copy(),
        "timestamps": np.arange(120, dtype=np.float64) / 30.0,
        "grippers": None,
        "rgb_cameras": (),
    }
    captured_steps: list[tuple[int, ...]] = []

    monkeypatch.setattr(model_qc_mod, "load_episode_signals", lambda _pkg: fake_signals)
    monkeypatch.setattr(
        "hc_data_platform.episode_store.collection_delivery._resolve_approved_exclusions",
        lambda _repo, _scope, _refs: {
            ref.data_version_id: (
                SimpleNamespace(start_step=0, end_step=40),
                SimpleNamespace(start_step=90, end_step=120),
            )
        },
    )
    monkeypatch.setattr(
        "hc_data_platform.continuous_recordings.frame_trimming._resolve_source_file_names",
        lambda _pkgs, _vids: {},
    )
    monkeypatch.setattr(
        "hc_data_platform.continuous_recordings.frame_trimming._lookup_existing_tasks",
        lambda *_a, **_kw: {},
    )

    def _fake_l3(*, sample_steps, **_kw):
        captured_steps.append(tuple(sample_steps))
        return model_qc_mod.L3ModelVerdict(executed=True, task_success=True, confidence=0.9)

    monkeypatch.setattr(model_qc_mod, "run_l3_vlm_qc", _fake_l3)

    packages = SimpleNamespace(
        repository=object(),
        collections=SimpleNamespace(current=lambda _ds, project_id=None: SimpleNamespace(episodes=(ref,))),
        files=SimpleNamespace(open=lambda _ident, _vid: object()),
    )
    items, _report = model_qc_mod.run_model_qc_batch(
        packages=packages,
        annotation_service=None,
        auth=None,
        organization_id="org-1",
        project_id="proj-1",
        region_code="cn-1",
        config=ModelQcConfig(
            dataset_ids=("ds-1",),
            enable_l1=False,
            enable_l2=False,
            enable_l3=True,
            sample_fps=1.0,
            min_sample_frames=2,
            max_sample_frames=24,
        ),
        model_config=object(),
        api_key="sk-test",
    )
    assert len(items) == 1
    assert items[0].l2 is None
    assert len(captured_steps) == 1
    steps = captured_steps[0]
    # Keep window is [40, 90): ALL sampled frames (no 0 or 119 leak) stay strictly inside [40, 90).
    assert steps
    assert 0 not in steps
    assert 119 not in steps
    assert all(40 <= s < 90 for s in steps)


def test_sync_preserves_approved_trim_when_tagging_recovery_and_sku() -> None:
    """P0-1 & P0-2: Approved trim must stay APPROVED after label-only sync, and SKU tags must be written."""
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from hc_data_platform.annotation.models import (
        AnnotationActor,
        AnnotationStatus,
        SelfReviewPolicy,
    )
    from hc_data_platform.annotation.service import InMemoryAnnotationService
    from hc_data_platform.episode_store.models import DataVersionRef, EpisodeIdentity
    from hc_data_platform.quality.model_qc import (
        L1EpisodeResult,
        L2EpisodeResult,
        L3ModelVerdict,
        ModelQcEpisodeItem,
        ModelQcSyncRequest,
    )
    from hc_data_platform.quality.model_qc_router import sync_qc_items_to_annotation

    ref = DataVersionRef(
        identity=EpisodeIdentity(
            organization_id="org-1",
            project_id="proj-1",
            region_code="cn-1",
            dataset_id="ds-1",
            episode_id="ep_trim",
            rollout_id="r-ep_trim",
        ),
        data_version_id="dv_" + "e" * 64,
        version=1,
        content_hash="e" * 64,
        schema_snapshot_id="ss_1",
        frame_count=100,
        storage_format="lerobot_v3",
        package_prefix="pkg/ep_trim",
    )
    packages = SimpleNamespace(
        collections=SimpleNamespace(
            current=lambda _ds, project_id=None: SimpleNamespace(version=1, episodes=(ref,))
        ),
        repository=None,
    )
    service = InMemoryAnnotationService(
        clock=lambda: datetime(2026, 12, 23, tzinfo=timezone.utc),
        self_review_policy=SelfReviewPolicy.ALLOW,
    )
    reviewer = AnnotationActor(
        actor_id="reviewer-1",
        project_ids=frozenset({"proj-1"}),
        capabilities=frozenset(
            {
                "annotation_task.read",
                "annotation_task.claim",
                "annotation_task.assign",
                "annotation.save",
                "annotation.submit",
                "annotation.review",
            }
        ),
    )
    annotator_only = AnnotationActor(
        actor_id="annotator-1",
        project_ids=frozenset({"proj-1"}),
        capabilities=frozenset(
            {
                "annotation_task.read",
                "annotation_task.claim",
                "annotation_task.assign",
                "annotation.save",
            }
        ),
    )

    # Step 1: Trim and auto-approve (APPROVED with [0, 15) and [85, 100) excluded).
    trim_item = ModelQcEpisodeItem(
        dataset_id="ds-1",
        episode_id="ep_trim",
        data_version_id=ref.data_version_id,
        tier="A-Standard",
        l1=L1EpisodeResult(passed=True),
        l2=L2EpisodeResult(
            total_frames=100,
            keep_start=15,
            keep_end=85,
            head_trimmed=15,
            tail_trimmed=15,
            kept_frames=70,
            status="WILL_TRIM",
            exclusions=((0, 15), (85, 100)),
            repaired=True,
        ),
    )
    r1 = sync_qc_items_to_annotation(
        packages=packages,
        annotation_service=service,
        auth=reviewer,
        organization_id="org-1",
        project_id="proj-1",
        region_code="cn-1",
        dataset_ids=("ds-1",),
        items=(trim_item,),
        request=ModelQcSyncRequest(apply_l2_trim=True, tag_recovery=False, auto_approve=True),
    )
    assert r1.trimmed_count == 1
    assert r1.auto_approved_count == 1
    task_id = r1.items[0].task_id
    assert task_id is not None

    # Step 2a: Annotator without review permission must NOT demote APPROVED trim back to DRAFT.
    qc_item = ModelQcEpisodeItem(
        dataset_id="ds-1",
        episode_id="ep_trim",
        data_version_id=ref.data_version_id,
        tier="A-Recovery",
        l1=L1EpisodeResult(passed=True),
        l2=None,
        l3=L3ModelVerdict(
            executed=True,
            task_success=True,
            confidence=0.95,
            has_recovery=True,
            object_cluster="box_red",
        ),
    )
    r_no_perm = sync_qc_items_to_annotation(
        packages=packages,
        annotation_service=service,
        auth=annotator_only,
        organization_id="org-1",
        project_id="proj-1",
        region_code="cn-1",
        dataset_ids=("ds-1",),
        items=(qc_item,),
        request=ModelQcSyncRequest(
            apply_l2_trim=False,
            tag_recovery=True,
            tag_sku=True,
            reopen_approved=True,
            auto_approve=False,
        ),
    )
    assert r_no_perm.items[0].action == "skipped_approved_no_review_perm"
    assert service.read_task(task_id, reviewer).status is AnnotationStatus.APPROVED

    # Step 2b: Reviewer running with apply_l2_trim=False and auto_approve_l2_trim=False
    # still keeps APPROVED status and writes both a_recovery and sku:box_red tags while preserving trim exclusions.
    r2 = sync_qc_items_to_annotation(
        packages=packages,
        annotation_service=service,
        auth=reviewer,
        organization_id="org-1",
        project_id="proj-1",
        region_code="cn-1",
        dataset_ids=("ds-1",),
        items=(qc_item,),
        request=ModelQcSyncRequest(
            apply_l2_trim=False,
            tag_recovery=True,
            tag_sku=True,
            reopen_approved=True,
            auto_approve_l2_trim=False,
        ),
    )
    assert r2.recovery_tagged_count == 1
    assert r2.sku_tagged_count == 1
    assert r2.auto_approved_count == 1
    task_after = service.read_task(task_id, reviewer)
    assert task_after.status is AnnotationStatus.APPROVED
    assert task_after.approved_revision == task_after.current_revision
    rev = service.get_revision(task_id, task_after.approved_revision, reviewer)
    tag_ids = {t.tag_id for t in rev.tags}
    assert "a_recovery" in tag_ids
    assert "sku:box_red" in tag_ids
    exclusions = service.effective_exclusions(task_id, actor=reviewer)
    assert [(e.start_step, e.end_step) for e in exclusions] == [(0, 15), (85, 100)]


def test_format_sku_quota_prompt_and_canonicalization() -> None:
    from hc_data_platform.quality.model_qc import _format_sku_quota_prompt

    empty_block, empty_lookup = _format_sku_quota_prompt(())
    assert empty_block == ""
    assert empty_lookup == {}

    block, lookup = _format_sku_quota_prompt(
        [
            {"sku": "Box_Red", "target_episodes": 10, "notes": "红色纸箱"},
            {"sku": "Bag_Blue", "target_episodes": 10, "notes": ""},
            {"sku": "Bottle_Green", "target_episodes": 10},
        ]
    )
    assert "标准 SKU 候选清单" in block
    assert "Box_Red（红色纸箱）" in block
    assert "Bag_Blue" in block
    assert "Bottle_Green" in block
    assert "other:<简短描述>" in block
    assert lookup["box_red"] == "Box_Red"
    assert lookup["bag_blue"] == "Bag_Blue"
    assert lookup["bottle_green"] == "Bottle_Green"
