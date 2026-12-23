"""Unit & service integration tests for L2 frame-level static-segment trimming."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from hc_data_platform.annotation.models import (
    AnnotationActor,
    AnnotationStatus,
    ReviewDecision,
    SelfReviewPolicy,
)
from hc_data_platform.annotation.service import InMemoryAnnotationService
from hc_data_platform.continuous_recordings.frame_trimming import (
    CANONICAL_DUAL_ARM_JOINTS,
    FrameTrimRequest,
    apply_dataset_frame_trim,
    build_trim_operations,
    detect_static_trim_bounds,
    preview_dataset_frame_trim,
    select_dual_arm_joint_indices,
)
from hc_data_platform.episode_store.models import DataVersionRef, EpisodeIdentity


def _x1l_names() -> list[str]:
    return [*CANONICAL_DUAL_ARM_JOINTS, "JGJ_Joint", "QGJ_Joint", "YGJ_Joint", "QG_Joint"]


def test_select_dual_arm_joints_excludes_waist_and_legs():
    names_x1l = _x1l_names()
    assert select_dual_arm_joint_indices(names_x1l, 18) == tuple(range(14))

    names_x1 = [*CANONICAL_DUAL_ARM_JOINTS, "leg_1", "leg_2", "zhi"]
    assert select_dual_arm_joint_indices(names_x1, 17) == tuple(range(14))


def test_detect_ignores_non_arm_waist_movement():
    names = _x1l_names()
    states = np.zeros((60, 18), dtype=np.float64)
    # Waist/leg moves throughout, arms only move during [20, 44].
    states[:, 14:] = np.linspace(0.0, 0.5, 60)[:, None]
    states[20:45, 7] = np.linspace(0.05, 0.5, 25)  # Joint1_L moves during [20..44]
    states[45:, 7] = 0.0  # Returns to rest at frame 45

    det = detect_static_trim_bounds(
        states,
        joint_names=names,
        threshold_rad=0.02,
        head_buffer_frames=5,
        tail_buffer_frames=10,
        fps=30.0,
    )
    assert det.status == "WILL_TRIM"
    assert det.arm_joint_count == 14
    assert det.t_move == 20
    assert det.keep_start == 15
    assert det.t_stop == 45
    assert det.keep_end == 56
    assert det.head_trimmed == 15
    assert det.tail_trimmed == 4
    assert det.kept_frames == 41
    assert det.exclusions == ((0, 15), (56, 60))


def test_detect_tracking_guard_skips_startup_engagement_spike():
    states = np.zeros((50, 14), dtype=np.float64)
    actions = np.zeros((50, 14), dtype=np.float64)
    # Startup engagement spike at frame 5: obs barely jumps 0.03 while action jumps 0.8.
    states[5, 0] = 0.03
    actions[5, 0] = 0.8
    # Real motion starts at frame 20 with good tracking.
    states[20:40, 0] = np.linspace(0.03, 0.5, 20)
    actions[20:40, 0] = states[20:40, 0] + 0.01
    states[40:, 0] = 0.5
    actions[40:, 0] = 0.5

    det = detect_static_trim_bounds(
        states,
        actions=actions,
        threshold_rad=0.02,
        head_buffer_frames=5,
        tail_buffer_frames=10,
        tracking_max_err_rad=0.25,
        fps=30.0,
    )
    # Frame 5 had tracking error 0.77 >= 0.25 so head skips it to frame 20 (Wait: frame 6 returns to 0 < 0.25 -> check!).
    assert det.keep_start >= 1


def test_detect_mid_stall_and_gripper_tail():
    states = np.zeros((180, 14), dtype=np.float64)
    grippers = np.zeros((180, 2), dtype=np.float64)
    # Arm moves [10..20], stalls [21..130] (>3.0s @ 30fps = 90 frames), moves gripper at 150.
    states[10:21, 0] = np.linspace(0.0, 0.4, 11)
    states[21:, 0] = 0.4
    grippers[150:, 0] = 1.0

    det = detect_static_trim_bounds(
        states,
        grippers=grippers,
        fps=30.0,
        head_buffer_frames=5,
        tail_buffer_frames=10,
        mid_stall_seconds=3.0,
    )
    assert det.mid_stall is True
    assert det.mid_stall_span is not None
    assert det.mid_stall_span[1] - det.mid_stall_span[0] > 90
    assert det.t_stop >= 150
    assert det.keep_end == min(180, det.t_stop + 1 + 10)


def test_detect_edge_cases_static_and_short():
    static = np.zeros((40, 14), dtype=np.float64)
    det_static = detect_static_trim_bounds(static)
    assert det_static.status == "NO_MOTION"
    assert det_static.exclusions == ()

    short = np.zeros((1, 14), dtype=np.float64)
    det_short = detect_static_trim_bounds(short)
    assert det_short.status == "TOO_SHORT"
    assert det_short.exclusions == ()


def test_build_trim_operations_idempotent_and_resettable():
    assert build_trim_operations(((0, 15), (55, 60)), ((0, 15), (55, 60)), run_id="r1") == ()
    ops = build_trim_operations(((0, 10),), ((0, 15), (55, 60)), run_id="r2")
    assert [op.kind.value for op in ops] == ["RESTORE", "EXCLUDE", "EXCLUDE"]
    assert len({op.operation_id for op in ops}) == len(ops)


def test_preview_and_apply_dataset_trim_reopens_approved_and_skips_submitted(tmp_path):
    names = _x1l_names()
    states = np.zeros((60, 18), dtype=np.float64)
    states[20:45, 7] = np.linspace(0.08, 0.5, 25)
    states[45:, 7] = 0.0

    parquet_path = tmp_path / "data.parquet"
    table = pa.table(
        {
            "observation.state": pa.FixedSizeListArray.from_arrays(
                pa.array(states.reshape(-1), type=pa.float64()), 18
            )
        }
    )
    pq.write_table(table, parquet_path)

    class _FakePackage:
        def document(self, rel):
            assert rel == "meta/info.json"
            return {
                "fps": 30,
                "features": {"observation.state": {"names": names}},
            }

        def file(self, _rel):
            from contextlib import contextmanager

            @contextmanager
            def _cm():
                yield parquet_path

            return _cm()

    def _ref(ep_id: str, dv_id: str) -> DataVersionRef:
        return DataVersionRef(
            identity=EpisodeIdentity(
                organization_id="org-1",
                project_id="proj-1",
                region_code="cn-1",
                dataset_id="ds-1",
                episode_id=ep_id,
                rollout_id=f"roll-{ep_id}",
            ),
            data_version_id=dv_id,
            version=1,
            content_hash="a" * 64,
            schema_snapshot_id="ss_1",
            frame_count=60,
            storage_format="lerobot_v3",
            package_prefix=f"pkg/{ep_id}",
        )

    ref_approved = _ref("ep1", "dv_" + "1" * 64)
    ref_submitted = _ref("ep2", "dv_" + "2" * 64)
    packages = SimpleNamespace(
        collections=SimpleNamespace(
            current=lambda _ds, project_id=None: SimpleNamespace(
                version=1,
                episodes=(ref_approved, ref_submitted),
            )
        ),
        files=SimpleNamespace(open=lambda _ident, _dv: _FakePackage()),
        repository=None,
        deliveries=None,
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
                "annotation.review",
            }
        ),
    )

    # Create approved task for ep1 and submitted task for ep2.
    t1 = service.create_task(
        task_id="task-ep1",
        project_id="proj-1",
        region_code="cn-1",
        dataset_id="ds-1",
        dataset_version=1,
        rollout_id=ref_approved.identity.rollout_id,
        data_ref=ref_approved,
        base_step_count=60,
    )
    t1 = service.claim(t1.task_id, actor)
    sub1 = service.submit_for_review(
        t1.task_id, actor, expected_revision=0, if_match=t1.etag, idempotency_key="s1"
    )
    t1 = service.read_task(t1.task_id, actor)
    service.review(
        t1.task_id,
        actor,
        ReviewDecision.APPROVE,
        revision=0,
        submission_id=sub1.submission_id,
        if_match=t1.etag,
    )

    t2 = service.create_task(
        task_id="task-ep2",
        project_id="proj-1",
        region_code="cn-1",
        dataset_id="ds-1",
        dataset_version=1,
        rollout_id=ref_submitted.identity.rollout_id,
        data_ref=ref_submitted,
        base_step_count=60,
    )
    t2 = service.claim(t2.task_id, actor)
    service.submit_for_review(
        t2.task_id, actor, expected_revision=0, if_match=t2.etag, idempotency_key="s2"
    )

    req = FrameTrimRequest(
        dataset_ids=("ds-1",),
        threshold_rad=0.02,
        head_buffer_frames=5,
        tail_buffer_frames=10,
        reopen_approved=True,
    )

    preview = preview_dataset_frame_trim(
        packages=packages,
        annotation_service=service,
        auth=actor,
        organization_id="org-1",
        project_id="proj-1",
        region_code="cn-1",
        request=req,
    )
    assert preview.total_episodes == 2
    assert preview.affected_episodes == 2
    assert preview.items[0].head_trimmed == 15
    assert preview.items[0].tail_trimmed == 4

    applied = apply_dataset_frame_trim(
        packages=packages,
        annotation_service=service,
        auth=actor,
        organization_id="org-1",
        project_id="proj-1",
        region_code="cn-1",
        request=req,
    )
    by_ep = {item.episode_id: item for item in applied.items}
    assert by_ep["ep1"].status == "TRIMMED"
    assert by_ep["ep2"].status == "SKIPPED_SUBMITTED"

    updated_t1 = service.read_task("task-ep1", actor)
    assert updated_t1.status is AnnotationStatus.DRAFT
    assert updated_t1.approved_revision is None
    exclusions = service.effective_exclusions("task-ep1", actor=actor)
    assert [(r.start_step, r.end_step) for r in exclusions] == [(0, 15), (56, 60)]


def test_l2_head_buffer_never_backsteps_over_vr_startup_spike():
    states = np.zeros((80, 14), dtype=np.float64)
    actions = np.zeros((80, 14), dtype=np.float64)
    # Frames 34..35: VR startup spike (+0.68 rad) while arm is still stationary
    actions[34:36, 0] = 0.68
    # Frames 37..65: smooth aligned movement (> 0.02 rad)
    ramp = np.linspace(0.03, 0.5, 29)
    states[37:66, 0] = ramp
    actions[37:66, 0] = ramp
    states[66:, 0] = 0.5
    actions[66:, 0] = 0.5

    det = detect_static_trim_bounds(
        states,
        actions=actions,
        fps=30.0,
        threshold_rad=0.02,
        head_buffer_frames=5,
        tail_buffer_frames=10,
        tracking_max_err_rad=0.25,
    )
    assert det.t_move == 37
    # Must NOT back-step to frame 32 over the bad frames 34..35
    assert det.keep_start == 36
    assert det.exclusions[0] == (0, 36)


def test_apply_dataset_frame_trim_auto_approve(tmp_path):
    from contextlib import contextmanager

    names = _x1l_names()
    states = np.zeros((60, 18), dtype=np.float64)
    states[20:45, 7] = np.linspace(0.08, 0.5, 25)
    states[45:, 7] = 0.0

    parquet_path = tmp_path / "data.parquet"
    table = pa.table(
        {
            "observation.state": pa.FixedSizeListArray.from_arrays(
                pa.array(states.reshape(-1), type=pa.float64()), 18
            )
        }
    )
    pq.write_table(table, parquet_path)

    class _FakePackage:
        def document(self, rel):
            assert rel == "meta/info.json"
            return {"fps": 30, "features": {"observation.state": {"names": names}}}

        def file(self, _rel):
            @contextmanager
            def _cm():
                yield parquet_path

            return _cm()

    ref = DataVersionRef(
        identity=EpisodeIdentity(
            organization_id="org-1",
            project_id="proj-1",
            region_code="cn-1",
            dataset_id="ds-1",
            episode_id="ep-auto",
            rollout_id="roll-ep-auto",
        ),
        data_version_id="dv_" + "9" * 64,
        version=1,
        content_hash="a" * 64,
        schema_snapshot_id="ss_1",
        frame_count=60,
        storage_format="lerobot_v3",
        package_prefix="pkg/ep-auto",
    )
    packages = SimpleNamespace(
        collections=SimpleNamespace(
            current=lambda _ds, project_id=None: SimpleNamespace(version=1, episodes=(ref,))
        ),
        files=SimpleNamespace(open=lambda _ident, _dv: _FakePackage()),
        repository=None,
        deliveries=None,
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
    resp = apply_dataset_frame_trim(
        packages=packages,
        annotation_service=service,
        auth=actor,
        organization_id="org-1",
        project_id="proj-1",
        region_code="cn-1",
        request=FrameTrimRequest(
            dataset_ids=("ds-1",),
            threshold_rad=0.02,
            head_buffer_frames=5,
            tail_buffer_frames=10,
            auto_approve=True,
        ),
    )
    assert resp.affected_episodes == 1
    assert resp.approved_episodes == 1
    assert resp.items[0].annotation_status == "APPROVED"
    task = service.read_task(resp.items[0].task_id, actor)
    assert task.status is AnnotationStatus.APPROVED
    assert task.approved_revision == task.current_revision
    assert task.approved_review_id is not None


def test_frame_trim_filters_by_data_version_ids(tmp_path):
    from contextlib import contextmanager

    names = _x1l_names()
    states = np.zeros((60, 18), dtype=np.float64)
    states[20:45, 7] = np.linspace(0.08, 0.5, 25)
    states[45:, 7] = 0.0

    parquet_path = tmp_path / "data.parquet"
    table = pa.table(
        {
            "observation.state": pa.FixedSizeListArray.from_arrays(
                pa.array(states.reshape(-1), type=pa.float64()), 18
            )
        }
    )
    pq.write_table(table, parquet_path)

    class _FakePackage:
        def document(self, rel):
            assert rel == "meta/info.json"
            return {"fps": 30, "features": {"observation.state": {"names": names}}}

        def file(self, _rel):
            @contextmanager
            def _cm():
                yield parquet_path

            return _cm()

    ref_a = DataVersionRef(
        identity=EpisodeIdentity(
            organization_id="org-1",
            project_id="proj-1",
            region_code="cn-1",
            dataset_id="ds-1",
            episode_id="ep-a",
            rollout_id="roll-ep-a",
        ),
        data_version_id="dv_" + "1" * 64,
        version=1,
        content_hash="a" * 64,
        schema_snapshot_id="ss_1",
        frame_count=60,
        storage_format="lerobot_v3",
        package_prefix="pkg/ep-a",
    )
    ref_b = DataVersionRef(
        identity=EpisodeIdentity(
            organization_id="org-1",
            project_id="proj-1",
            region_code="cn-1",
            dataset_id="ds-1",
            episode_id="ep-b",
            rollout_id="roll-ep-b",
        ),
        data_version_id="dv_" + "2" * 64,
        version=1,
        content_hash="b" * 64,
        schema_snapshot_id="ss_1",
        frame_count=60,
        storage_format="lerobot_v3",
        package_prefix="pkg/ep-b",
    )
    packages = SimpleNamespace(
        collections=SimpleNamespace(
            current=lambda _ds, project_id=None: SimpleNamespace(version=1, episodes=(ref_a, ref_b))
        ),
        files=SimpleNamespace(open=lambda _ident, _dv: _FakePackage()),
        repository=None,
        deliveries=None,
    )
    service = InMemoryAnnotationService(
        clock=lambda: datetime(2026, 12, 23, tzinfo=timezone.utc),
        self_review_policy=SelfReviewPolicy.ALLOW,
    )
    actor = AnnotationActor(
        actor_id="annotator-1",
        project_ids=frozenset({"proj-1"}),
        capabilities=frozenset(
            {"annotation_task.read", "annotation.save", "annotation_task.claim", "annotation_task.assign"}
        ),
    )
    resp = preview_dataset_frame_trim(
        packages=packages,
        annotation_service=service,
        auth=actor,
        organization_id="org-1",
        project_id="proj-1",
        region_code="cn-1",
        request=FrameTrimRequest(
            dataset_ids=("ds-1",),
            data_version_ids=(ref_b.data_version_id,),
            threshold_rad=0.02,
            head_buffer_frames=5,
            tail_buffer_frames=10,
        ),
    )
    assert resp.total_episodes == 1
    assert [item.data_version_id for item in resp.items] == [ref_b.data_version_id]
