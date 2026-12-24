import random

import pytest
"""Tests for single-pass image_metrics and be06-qc/6 P0+P1 quality rules."""

import time

import numpy as np

from hc_data_platform.quality.boundaries import EXTENDED_QUALITY_ENGINE_VERSION
from hc_data_platform.quality.engine import QualityEngine
from hc_data_platform.quality.image_metrics import analyze_gray_array, analyze_rgb_array
from hc_data_platform.quality.models import (
    FindingSeverity,
    ImageObservation,
    QualityCode,
    QualityInputV1,
    QualityProfileV1,
    QualityStatus,
    QualityStreamObservationV1,
)

SECOND = 1_000_000_000


def _v6_profile(**overrides) -> QualityProfileV1:
    base = {
        "profile_id": "v6-test",
        "engine_version": EXTENDED_QUALITY_ENGINE_VERSION,
        "required_topics": {"/camera/front"},
        "default_timing": {
            "target_frequency_hz": 10,
            "minimum_frequency_hz_risk": 9.0,
            "minimum_frequency_hz_reject": 7.5,
            "minimum_coverage_ratio_risk": 0.95,
            "minimum_coverage_ratio_reject": 0.80,
            "maximum_drop_rate_risk": 0.001,
            "maximum_drop_rate_reject": 0.05,
        },
        "action": {
            "minimum_observation_count_risk": 0,
            "minimum_observation_count_reject": 0,
        },
    }
    base.update(overrides)
    return QualityProfileV1(**base)


def test_image_metrics_single_pass_speed_and_accuracy():
    # Sharp textured vs blurred vs solid vs overexposed vs underexposed
    rng = np.random.default_rng(42)
    textured = rng.integers(50, 200, (64, 64, 3), dtype=np.uint8)
    m_tex = analyze_rgb_array(textured)
    assert m_tex.blur_score > 100.0
    assert m_tex.solid_color_ratio < 0.25
    assert 40.0 < m_tex.roi_luma_mean < 210.0

    over = np.full((64, 64, 3), 252, dtype=np.uint8)
    m_over = analyze_rgb_array(over)
    assert m_over.luma_mean >= 245.0
    assert m_over.roi_luma_mean >= 245.0
    assert m_over.overexposed_pixel_ratio == 1.0
    assert m_over.solid_color_ratio == 1.0
    assert m_over.blur_score == 0.0

    under = np.full((64, 64, 3), 10, dtype=np.uint8)
    m_under = analyze_rgb_array(under)
    assert m_under.underexposed_pixel_ratio == 1.0

    m_same = analyze_rgb_array(over, prev_gray=m_over.gray_small)
    assert m_same.motion_score == 0.0

    # Performance budget: 200 frames must analyze in well under 200ms (< 1ms/frame)
    t0 = time.perf_counter()
    prev = None
    for _ in range(200):
        res = analyze_rgb_array(textured, prev_gray=prev)
        prev = res.gray_small
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 200.0, f"image_metrics took {elapsed_ms:.1f}ms for 200 frames"

    gray_res = analyze_gray_array(np.full((32, 32), 120, dtype=np.uint8))
    assert gray_res.luma_mean == 120.0
    assert gray_res.solid_color_ratio == 1.0


def test_v6_extended_visual_and_drop_rate_checks():
    # 10s @ 10Hz = 100 expected frames; supply 98 frames (2% drop rate -> > 0.1% risk, < 5% reject)
    stamps = tuple(i * (SECOND // 10) for i in range(100) if i not in (20, 50))
    observations = []
    for idx, ts in enumerate(stamps):
        is_bad = idx < 12  # 12/98 = 12.2% (> 5% risk, < 20% reject)
        observations.append(
            QualityStreamObservationV1(
                topic="/camera/front",
                timestamp_ns=ts,
                is_camera=True,
                luma_mean=240.0 if is_bad else 120.0,
                roi_luma_mean=238.0 if is_bad else 120.0,
                overexposed_pixel_ratio=0.6 if is_bad else 0.0,
                underexposed_pixel_ratio=0.0,
                blur_score=2.0 if idx < 15 else 80.0,  # 15.3% blur (> 10% -> RISK)
                solid_color_ratio=0.80 if idx < 60 else 0.10,  # 61% solid bg (> 50% -> RISK)
                motion_score=0.2 if 20 <= idx <= 45 else 15.0,  # >2.5s static pause -> RISK
                fingerprint=f"fp-{idx}",
                corrupt=False,
            )
        )

    data = QualityInputV1(
        rollout_id="v6-visual",
        source_sha256="a" * 64,
        start_ns=0,
        end_ns=10 * SECOND,
        topic_timestamps_ns={},
    )
    evaluation = QualityEngine().evaluate_with_evidence(
        data, _v6_profile(), observations=observations
    )
    by_code = {f.code: f for f in evaluation.report.findings}
    assert QualityCode.IMAGE_OVEREXPOSED in by_code
    assert by_code[QualityCode.IMAGE_OVEREXPOSED].severity == FindingSeverity.WARNING
    assert "ROI" in by_code[QualityCode.IMAGE_OVEREXPOSED].message
    assert QualityCode.IMAGE_BLUR_OCCLUSION in by_code
    assert by_code[QualityCode.IMAGE_BLUR_OCCLUSION].severity == FindingSeverity.WARNING
    assert QualityCode.SOLID_BACKGROUND_EXCESSIVE in by_code
    assert by_code[QualityCode.SOLID_BACKGROUND_EXCESSIVE].severity == FindingSeverity.WARNING
    assert QualityCode.STATIC_PAUSE_EXCESSIVE in by_code
    assert by_code[QualityCode.STATIC_PAUSE_EXCESSIVE].severity == FindingSeverity.WARNING
    assert QualityCode.VIDEO_DROP_RATE in by_code
    assert by_code[QualityCode.VIDEO_DROP_RATE].severity == FindingSeverity.WARNING
    assert evaluation.report.status == QualityStatus.RISK
    assert evaluation.evidence.engine_version == EXTENDED_QUALITY_ENGINE_VERSION


def test_v6_underexposed_and_common_window_coverage():
    # camera covers 0..10s, action covers 3..10s -> common window is 70% < 80% reject
    cam_stamps = tuple(i * (SECOND // 10) for i in range(100))
    act_stamps = tuple(3 * SECOND + i * (SECOND // 10) for i in range(70))
    images = {
        "/camera/front": tuple(
            ImageObservation(
                timestamp_ns=ts,
                luma_mean=20.0 if i < 25 else 125.0,
                roi_luma_mean=18.0 if i < 25 else 125.0,
                overexposed_pixel_ratio=0.0,
                underexposed_pixel_ratio=0.80 if i < 25 else 0.0,
                blur_score=60.0,
                solid_color_ratio=0.10,
                fingerprint=f"fp-{i}",
            )
            for i, ts in enumerate(cam_stamps)
        )
    }
    data = QualityInputV1(
        rollout_id="v6-cov",
        source_sha256="b" * 64,
        start_ns=0,
        end_ns=10 * SECOND,
        topic_timestamps_ns={"/camera/front": cam_stamps, "/action": act_stamps},
        images=images,
    )
    profile = _v6_profile(required_topics={"/camera/front", "/action"})
    evaluation = QualityEngine().evaluate_with_evidence(data, profile)
    codes = {(f.code, f.topic): f for f in evaluation.report.findings}
    assert (QualityCode.IMAGE_UNDEREXPOSED, "/camera/front") in codes
    assert (
        codes[(QualityCode.IMAGE_UNDEREXPOSED, "/camera/front")].severity
        == FindingSeverity.ERROR
    )
    assert (QualityCode.COVERAGE_LOW, "__common_window__") in codes
    assert (
        codes[(QualityCode.COVERAGE_LOW, "__common_window__")].severity == FindingSeverity.ERROR
    )
    assert evaluation.report.status == QualityStatus.REJECT


def test_v6_clock_drift_ols_risk_and_reject():
    # 120 seconds, 121 samples (every 1s)
    # 0.80 ms/min drift over 2 min = 1.6 ms total drift -> RISK (> 0.60, <= 1.50)
    stamps = tuple(i * SECOND for i in range(120))
    offsets_risk = tuple(round(i * (1_600_000 / 120)) for i in range(120))
    data_risk = QualityInputV1(
        rollout_id="v6-drift-risk",
        source_sha256="c" * 64,
        start_ns=0,
        end_ns=120 * SECOND,
        topic_timestamps_ns={"/camera/front": stamps},
        modality_offsets_ns={"/action": offsets_risk},
    )
    eval_risk = QualityEngine().evaluate_with_evidence(data_risk, _v6_profile())
    drift_findings = [
        f for f in eval_risk.report.findings if f.code == QualityCode.CLOCK_DRIFT_EXCESSIVE
    ]
    assert len(drift_findings) == 1
    assert drift_findings[0].severity == FindingSeverity.WARNING
    assert 0.75 <= float(drift_findings[0].observed) <= 0.85

    # 2.0 ms/min drift -> REJECT (> 1.50)
    offsets_rej = tuple(round(i * (4_000_000 / 120)) for i in range(120))
    data_rej = QualityInputV1(
        rollout_id="v6-drift-rej",
        source_sha256="d" * 64,
        start_ns=0,
        end_ns=120 * SECOND,
        topic_timestamps_ns={"/camera/front": stamps},
        modality_offsets_ns={"/action": offsets_rej},
    )
    eval_rej = QualityEngine().evaluate_with_evidence(data_rej, _v6_profile())
    drift_rej = [f for f in eval_rej.report.findings if f.code == QualityCode.CLOCK_DRIFT_EXCESSIVE]
    assert len(drift_rej) == 1
    assert drift_rej[0].severity == FindingSeverity.ERROR
def test_v6_clock_drift_ignores_short_clip_quantization_noise():
    # 13.2s clip at 30 Hz (396 frames) with +-5 ms nearest-neighbor quantization jitter
    # and a non-significant ~0.9 ms wobble so raw OLS > 3.0 ms/min while |t_stat| < 3.5.
    rng = random.Random(42)
    step_ns = 33_333_333
    stamps = tuple(i * step_ns for i in range(396))
    offsets = tuple(
        rng.randint(-5_000_000, 5_000_000) + round(i * (900_000 / 396))
        for i in range(396)
    )
    data = QualityInputV1(
        rollout_id="v6-drift-short-noise",
        source_sha256="e" * 64,
        start_ns=0,
        end_ns=13_200_000_000,
        topic_timestamps_ns={"/camera/front": stamps},
        modality_offsets_ns={"/action": offsets},
    )
    evaluation = QualityEngine().evaluate_with_evidence(data, _v6_profile())
    drift_findings = [
        f for f in evaluation.report.findings if f.code == QualityCode.CLOCK_DRIFT_EXCESSIVE
    ]
    assert drift_findings == []


def test_v6_clock_drift_catches_real_drift_under_quantization_noise():
    # 60s clip at 30 Hz (1800 frames) with +-5 ms quantization jitter + real 2.2 ms/min drift.
    rng = random.Random(7)
    step_ns = 33_333_333
    stamps = tuple(i * step_ns for i in range(1800))
    offsets = tuple(
        rng.randint(-5_000_000, 5_000_000) + round(i * (2_200_000 / 1800))
        for i in range(1800)
    )
    data = QualityInputV1(
        rollout_id="v6-drift-real-noisy",
        source_sha256="f" * 64,
        start_ns=0,
        end_ns=60 * SECOND,
        topic_timestamps_ns={"/camera/front": stamps},
        modality_offsets_ns={"/action": offsets},
    )
    evaluation = QualityEngine().evaluate_with_evidence(data, _v6_profile())
    drift_findings = [
        f for f in evaluation.report.findings if f.code == QualityCode.CLOCK_DRIFT_EXCESSIVE
    ]
    assert len(drift_findings) == 1
    assert drift_findings[0].severity == FindingSeverity.ERROR


def _wrapped_100hz_on_30hz_offsets(
    duration_s: float, drift_ms_per_min: float, phase0_ms: float = -4.77
) -> tuple[int, ...]:
    n = int(duration_s * 30)
    vals: list[int] = []
    for i in range(n):
        t_min = (i / 30.0) / 60.0
        raw_ms = phase0_ms - i * (10.0 / 3.0) + drift_ms_per_min * t_min
        wrapped_ms = ((raw_ms + 5.0) % 10.0) - 5.0
        vals.append(round(wrapped_ms * 1_000_000))
    return tuple(vals)


def test_v6_clock_drift_ignores_periodic_nearest_neighbor_phase_wrap():
    dur_ns = 16_400_000_000
    step_ns = 33_333_333
    offsets = _wrapped_100hz_on_30hz_offsets(16.4, -1.25, phase0_ms=-4.77)
    stamps = tuple(i * step_ns for i in range(len(offsets)))
    data = QualityInputV1(
        rollout_id="v6-drift-periodic-wrap-benign",
        source_sha256="1" * 64,
        start_ns=0,
        end_ns=dur_ns,
        topic_timestamps_ns={"/camera/front": stamps},
        modality_offsets_ns={"/action": offsets},
    )
    evaluation = QualityEngine().evaluate_with_evidence(data, _v6_profile())
    drift_findings = [
        f for f in evaluation.report.findings if f.code == QualityCode.CLOCK_DRIFT_EXCESSIVE
    ]
    assert drift_findings == []


def test_v6_clock_drift_ignores_100hz_on_30hz_beat_with_rate_offset_and_jitter():
    step_ns = 33_333_333
    for beat_ms_per_min in (-2.5, 2.4, 12.8):
        offsets = list(_wrapped_100hz_on_30hz_offsets(40.0, beat_ms_per_min, phase0_ms=3.47))
        # Inject a single-frame 20 ms scheduling jitter spike like fail_014 / fail_020.
        offsets[len(offsets) // 3] += 20_000_000
        stamps = tuple(i * step_ns for i in range(len(offsets)))
        data = QualityInputV1(
            rollout_id=f"v6-drift-beat-{beat_ms_per_min}",
            source_sha256="2" * 64,
            start_ns=0,
            end_ns=40 * SECOND,
            topic_timestamps_ns={"/camera/front": stamps},
            modality_offsets_ns={"/observation/state": tuple(offsets)},
        )
        evaluation = QualityEngine().evaluate_with_evidence(data, _v6_profile())
        drift_findings = [
            f for f in evaluation.report.findings if f.code == QualityCode.CLOCK_DRIFT_EXCESSIVE
        ]
        assert drift_findings == []


def test_v6_clock_drift_catches_real_unbounded_drift_over_periodic_beat():
    dur_s = 60.0
    step_ns = 33_333_333
    base_offsets = _wrapped_100hz_on_30hz_offsets(dur_s, 0.0, phase0_ms=-4.77)
    n = len(base_offsets)
    # Genuine unbounded +8.0 ms/min cross-modality clock drift shifts offsets out of [-5, +5] ms.
    offsets = tuple(
        base + round(i * (8_000_000 / max(1, n - 1))) for i, base in enumerate(base_offsets)
    )
    stamps = tuple(i * step_ns for i in range(n))
    data = QualityInputV1(
        rollout_id="v6-drift-unbounded-over-beat",
        source_sha256="4" * 64,
        start_ns=0,
        end_ns=int(dur_s * SECOND),
        topic_timestamps_ns={"/camera/front": stamps},
        modality_offsets_ns={"/observation/state": offsets},
    )
    evaluation = QualityEngine().evaluate_with_evidence(data, _v6_profile())
    drift_findings = [
        f for f in evaluation.report.findings if f.code == QualityCode.CLOCK_DRIFT_EXCESSIVE
    ]
    assert len(drift_findings) == 1
    assert drift_findings[0].severity == FindingSeverity.ERROR
    assert 7.0 <= float(drift_findings[0].observed) <= 9.0


def test_v6_clock_drift_does_not_unwrap_flat_clock_step():
    offsets = tuple([0] * 300 + [20_000_000] * 300)
    step_ns = 33_333_333
    stamps = tuple(i * step_ns for i in range(len(offsets)))
    data = QualityInputV1(
        rollout_id="v6-drift-flat-step",
        source_sha256="3" * 64,
        start_ns=0,
        end_ns=20 * SECOND,
        topic_timestamps_ns={"/camera/front": stamps},
        modality_offsets_ns={"/action": offsets},
    )
    evaluation = QualityEngine().evaluate_with_evidence(data, _v6_profile())
    drift_findings = [
        f for f in evaluation.report.findings if f.code == QualityCode.CLOCK_DRIFT_EXCESSIVE
    ]
    assert len(drift_findings) == 1
    assert drift_findings[0].severity == FindingSeverity.ERROR


@pytest.mark.parametrize("n_frames", [595, 596, 597, 600])
@pytest.mark.parametrize("rounding", ["floor", "round"])
@pytest.mark.parametrize("streamed", [False, True])
def test_v6_drop_rate_no_false_positive_on_30hz_sub_ns_quantization(
    n_frames, rounding, streamed
):
    start_ns = 1_797_314_813_606_872_000
    if rounding == "floor":
        stamps = tuple(start_ns + (i * SECOND) // 30 for i in range(n_frames))
    else:
        stamps = tuple(start_ns + round(i * SECOND / 30) for i in range(n_frames))
    end_ns = start_ns + (n_frames * SECOND + 29) // 30
    profile = _v6_profile(
        default_timing={
            "target_frequency_hz": 30,
            "minimum_frequency_hz_risk": 28.5,
            "minimum_frequency_hz_reject": 22.5,
            "minimum_coverage_ratio_risk": 0.95,
            "minimum_coverage_ratio_reject": 0.80,
            "maximum_drop_rate_risk": 0.001,
            "maximum_drop_rate_reject": 0.05,
        }
    )
    data = QualityInputV1(
        rollout_id=f"v6-30hz-quant-{n_frames}-{rounding}",
        source_sha256="b" * 64,
        start_ns=start_ns,
        end_ns=end_ns,
        topic_timestamps_ns={} if streamed else {"/camera/front": stamps},
    )
    engine = QualityEngine()
    if streamed:
        obs = tuple(QualityStreamObservationV1(topic="/camera/front", timestamp_ns=t) for t in stamps)
        evaluation = engine.evaluate_with_evidence(data, profile, observations=obs)
    else:
        evaluation = engine.evaluate_with_evidence(data, profile)
    metric = evaluation.report.topic_metrics[0]
    assert metric.expected_frame_count == n_frames
    assert all(f.code != QualityCode.VIDEO_DROP_RATE for f in evaluation.report.findings)
    assert evaluation.report.status == QualityStatus.PASS


def test_v6_drop_rate_still_detects_real_single_frame_drop_on_596_grid():
    start_ns = 1_797_314_813_606_872_000
    full_stamps = tuple(start_ns + round(i * SECOND / 30) for i in range(596))
    stamps = full_stamps[:300] + full_stamps[301:]
    end_ns = start_ns + (596 * SECOND + 29) // 30
    profile = _v6_profile(
        default_timing={
            "target_frequency_hz": 30,
            "minimum_frequency_hz_risk": 28.5,
            "minimum_frequency_hz_reject": 22.5,
            "minimum_coverage_ratio_risk": 0.95,
            "minimum_coverage_ratio_reject": 0.80,
            "maximum_drop_rate_risk": 0.001,
            "maximum_drop_rate_reject": 0.05,
        }
    )
    data = QualityInputV1(
        rollout_id="v6-30hz-real-drop",
        source_sha256="c" * 64,
        start_ns=start_ns,
        end_ns=end_ns,
        topic_timestamps_ns={"/camera/front": stamps},
    )
    evaluation = QualityEngine().evaluate_with_evidence(data, profile)
    metric = evaluation.report.topic_metrics[0]
    assert metric.expected_frame_count == 596
    drop_findings = [f for f in evaluation.report.findings if f.code == QualityCode.VIDEO_DROP_RATE]
    assert len(drop_findings) == 1
    assert drop_findings[0].severity == FindingSeverity.WARNING
