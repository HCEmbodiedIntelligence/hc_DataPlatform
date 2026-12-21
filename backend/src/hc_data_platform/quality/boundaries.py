"""Separate normal recording boundaries from gaps inside an active topic."""

from collections.abc import Iterable
from dataclasses import dataclass
from fractions import Fraction

from .models import (
    V6_DEFAULTS,
    FindingSeverity,
    QcFinding,
    QcReportV1,
    QualityCode,
    QualityInputV1,
    TopicTimingMetricsV1,
    TopicTimingProfileV1,
)

BOUNDARY_QUALITY_ENGINE_VERSION = "be06-qc/3"
LEGACY_BOUNDARY_QUALITY_ENGINE_VERSION = "be06-qc/4"
ENHANCED_BOUNDARY_QUALITY_ENGINE_VERSION = "be06-qc/5"
EXTENDED_QUALITY_ENGINE_VERSION = "be06-qc/6"
BOUNDARY_ENGINE_VERSIONS = frozenset(
    {
        BOUNDARY_QUALITY_ENGINE_VERSION,
        LEGACY_BOUNDARY_QUALITY_ENGINE_VERSION,
        ENHANCED_BOUNDARY_QUALITY_ENGINE_VERSION,
        EXTENDED_QUALITY_ENGINE_VERSION,
    }
)


@dataclass(frozen=True, slots=True)
class EngineCapabilities:
    """Feature flags per engine version; be06-qc/6 is the single active execution path."""

    known: bool = False
    boundary: bool = False
    strict_thresholds: bool = False
    extended: bool = False
    full_policy: bool = False
    include_common_window_without_full_policy: bool = False


_ENGINE_CAPABILITIES: dict[str, EngineCapabilities] = {
    "be06-qc/1": EngineCapabilities(known=True, full_policy=True),
    "be06-qc/2": EngineCapabilities(known=True),
    BOUNDARY_QUALITY_ENGINE_VERSION: EngineCapabilities(
        known=True,
        boundary=True,
        include_common_window_without_full_policy=True,
    ),
    LEGACY_BOUNDARY_QUALITY_ENGINE_VERSION: EngineCapabilities(
        known=True,
        boundary=True,
        full_policy=True,
    ),
    ENHANCED_BOUNDARY_QUALITY_ENGINE_VERSION: EngineCapabilities(
        known=True,
        boundary=True,
        strict_thresholds=True,
        full_policy=True,
    ),
    EXTENDED_QUALITY_ENGINE_VERSION: EngineCapabilities(
        known=True,
        boundary=True,
        strict_thresholds=True,
        extended=True,
        full_policy=True,
    ),
}


def engine_capabilities(version: str) -> EngineCapabilities:
    """Return rule/boundary capabilities for active be06-qc/6 and archived 1..5."""
    return _ENGINE_CAPABILITIES.get(version, EngineCapabilities())
BOUNDARY_CODES = frozenset({QualityCode.LEADING_IDLE, QualityCode.TRAILING_IDLE})
_SECOND = 1_000_000_000


def active_topic_timing(
    *,
    topic: str,
    timestamps: Iterable[int],
    data: QualityInputV1,
    thresholds: TopicTimingProfileV1,
    metrics: TopicTimingMetricsV1,
    findings: list[QcFinding],
    required: bool,
    strict_thresholds: bool = False,
    check_coverage: bool = False,
    check_drop_rate: bool = False,
    expected_frames: int | None = None,
) -> tuple[TopicTimingMetricsV1, list[QcFinding]]:
    """Consume sorted unique timestamps once; retain every significant interior gap."""
    first = previous = None
    maximum_gap = maximum_missing = 0
    gap_start = gap_end = data.start_ns
    result = [
        f
        for f in findings
        if f.code
        not in {
            QualityCode.CONSECUTIVE_FRAMES_MISSING,
            QualityCode.GAP_EXCESSIVE,
            QualityCode.FREQUENCY_LOW,
            QualityCode.COVERAGE_LOW,
            QualityCode.VIDEO_DROP_RATE,
        }
    ]
    rate = Fraction(str(thresholds.target_frequency_hz))
    step_num = rate.numerator
    step_den = _SECOND * rate.denominator
    period = (step_den + step_num - 1) // step_num

    def slot(stamp: int) -> int:
        return ((stamp - data.start_ns) * step_num + step_den // 2) // step_den

    for stamp in timestamps:
        if first is None:
            first = stamp
            gap_start = gap_end = stamp
        if previous is not None:
            interval = stamp - previous
            if interval > maximum_gap:
                maximum_gap = interval
                gap_start, gap_end = previous, stamp
            missing = max(0, slot(stamp) - slot(previous) - 1)
            maximum_missing = max(maximum_missing, missing)
            if strict_thresholds and missing > thresholds.maximum_consecutive_missing_reject:
                result.append(
                    QcFinding(
                        code=QualityCode.CONSECUTIVE_FRAMES_MISSING,
                        severity=FindingSeverity.ERROR,
                        message="interior missing samples exceed the profile reject limit",
                        topic=topic,
                        start_ns=previous,
                        end_ns=stamp,
                        observed=missing,
                        threshold=thresholds.maximum_consecutive_missing_reject,
                    )
                )
            elif missing > thresholds.maximum_consecutive_missing_risk:
                result.append(
                    QcFinding(
                        code=QualityCode.CONSECUTIVE_FRAMES_MISSING,
                        severity=FindingSeverity.WARNING,
                        message=(
                            "interior missing samples require human review; no automatic removal"
                        ),
                        topic=topic,
                        start_ns=previous,
                        end_ns=stamp,
                        observed=missing,
                        threshold=thresholds.maximum_consecutive_missing_risk,
                    )
                )
        previous = stamp
    if first is None or previous is None:
        return metrics, result
    coverage_end = min(data.end_ns, previous + period)
    if required:
        for code, start, end in (
            (QualityCode.LEADING_IDLE, data.start_ns, first),
            (QualityCode.TRAILING_IDLE, coverage_end, data.end_ns),
        ):
            if end > start:
                result.append(
                    QcFinding(
                        code=code,
                        severity=FindingSeverity.INFO,
                        message=(
                            "normal recording boundary; "
                            "trim all modalities to the common active window"
                        ),
                        topic=topic,
                        start_ns=start,
                        end_ns=end,
                        observed=end - start,
                        threshold="duration_ns; synchronized boundary trim",
                    )
                )
    duration = coverage_end - first
    frequency = metrics.unique_frame_count * _SECOND / duration
    # Guard against <=2 ns overshoot from ceil(1s / hz) period rounding + 1 ns integer timestamp truncation
    # (e.g., 596 uniform 30 Hz frames -> duration=19,866,666,667 ns -> duration*30 = 596e9 + 10 ns -> false 597).
    expected = (
        expected_frames
        if expected_frames is not None
        else max(1, (max(0, duration - 2) * step_num + step_den - 1) // step_den)
    )
    if strict_thresholds:
        if maximum_gap > thresholds.maximum_gap_ns_reject:
            result.append(
                QcFinding(
                    code=QualityCode.GAP_EXCESSIVE,
                    severity=FindingSeverity.ERROR,
                    message="maximum active-window topic gap exceeds the profile reject limit",
                    topic=topic,
                    start_ns=gap_start,
                    end_ns=gap_end,
                    observed=maximum_gap,
                    threshold=thresholds.maximum_gap_ns_reject,
                )
            )
        elif maximum_gap > thresholds.maximum_gap_ns_risk:
            result.append(
                QcFinding(
                    code=QualityCode.GAP_EXCESSIVE,
                    severity=FindingSeverity.WARNING,
                    message="maximum active-window topic gap exceeds the profile limit",
                    topic=topic,
                    start_ns=gap_start,
                    end_ns=gap_end,
                    observed=maximum_gap,
                    threshold=thresholds.maximum_gap_ns_risk,
                )
            )
    if strict_thresholds and frequency < thresholds.minimum_frequency_hz_reject:
        result.append(
            QcFinding(
                code=QualityCode.FREQUENCY_LOW,
                severity=FindingSeverity.ERROR,
                message="topic frequency inside its active window is below the profile reject limit",
                topic=topic,
                start_ns=first,
                end_ns=coverage_end,
                observed=round(frequency, 9),
                threshold=thresholds.minimum_frequency_hz_reject,
            )
        )
    elif frequency < thresholds.minimum_frequency_hz_risk:
        result.append(
            QcFinding(
                code=QualityCode.FREQUENCY_LOW,
                severity=FindingSeverity.WARNING,
                message="topic frequency inside its active window is below the profile limit",
                topic=topic,
                start_ns=first,
                end_ns=coverage_end,
                observed=round(frequency, 9),
                threshold=thresholds.minimum_frequency_hz_risk,
            )
        )
    coverage = round(min(1.0, metrics.unique_frame_count / expected), 9)
    if check_coverage:
        if coverage < thresholds.minimum_coverage_ratio_reject:
            result.append(
                QcFinding(
                    code=QualityCode.COVERAGE_LOW,
                    severity=FindingSeverity.ERROR,
                    message="topic active coverage ratio is below the profile reject limit",
                    topic=topic,
                    start_ns=first,
                    end_ns=coverage_end,
                    observed=round(coverage, 6),
                    threshold=thresholds.minimum_coverage_ratio_reject,
                )
            )
        elif coverage < thresholds.minimum_coverage_ratio_risk:
            result.append(
                QcFinding(
                    code=QualityCode.COVERAGE_LOW,
                    severity=FindingSeverity.WARNING,
                    message="topic active coverage ratio is below the profile risk limit",
                    topic=topic,
                    start_ns=first,
                    end_ns=coverage_end,
                    observed=round(coverage, 6),
                    threshold=thresholds.minimum_coverage_ratio_risk,
                )
            )
    if check_drop_rate and expected > 0:
        drop_rate = max(0.0, 1.0 - metrics.unique_frame_count / expected)
        drop_risk = (
            thresholds.maximum_drop_rate_risk
            if thresholds.maximum_drop_rate_risk is not None
            else float(V6_DEFAULTS["maximum_drop_rate_risk"])
        )
        drop_reject = (
            thresholds.maximum_drop_rate_reject
            if thresholds.maximum_drop_rate_reject is not None
            else float(V6_DEFAULTS["maximum_drop_rate_reject"])
        )
        if drop_rate >= drop_reject:
            result.append(
                QcFinding(
                    code=QualityCode.VIDEO_DROP_RATE,
                    severity=FindingSeverity.ERROR,
                    message="total frame drop rate exceeds the profile reject limit",
                    topic=topic,
                    start_ns=first,
                    end_ns=coverage_end,
                    observed=round(drop_rate, 6),
                    threshold=drop_reject,
                )
            )
        elif drop_rate >= drop_risk:
            result.append(
                QcFinding(
                    code=QualityCode.VIDEO_DROP_RATE,
                    severity=FindingSeverity.WARNING,
                    message="total frame drop rate exceeds the profile risk limit",
                    topic=topic,
                    start_ns=first,
                    end_ns=coverage_end,
                    observed=round(drop_rate, 6),
                    threshold=drop_risk,
                )
            )
    return metrics.model_copy(
        update={
            "actual_frequency_hz": round(frequency, 9),
            "expected_frame_count": expected,
            "coverage_ratio": coverage,
            "maximum_gap_ns": maximum_gap,
            "maximum_consecutive_missing": maximum_missing,
        }
    ), result


def common_window(start_ns: int, end_ns: int, findings: Iterable[QcFinding]) -> tuple[int, int]:
    for finding in findings:
        if finding.code == QualityCode.LEADING_IDLE:
            start_ns = max(start_ns, finding.end_ns)
        elif finding.code == QualityCode.TRAILING_IDLE:
            end_ns = min(end_ns, finding.start_ns)
    return start_ns, end_ns


def conversion_window(report: QcReportV1, frequency_hz: int) -> tuple[int, int]:
    """Keep the original grid phase while starting derived step/frame indices at zero."""
    if report.engine_version not in BOUNDARY_ENGINE_VERSIONS:
        return report.start_ns, report.end_ns
    start, end = common_window(report.start_ns, report.end_ns, report.findings)
    first_step = ((start - report.start_ns) * frequency_hz + _SECOND - 1) // _SECOND
    start = report.start_ns + (first_step * _SECOND) // frequency_hz
    if start >= end:
        raise ValueError("required modalities have no common conversion frame")
    return start, end
