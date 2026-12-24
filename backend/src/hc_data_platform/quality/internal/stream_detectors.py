"""Timing, synchronization, joint/action/pointcloud, and stream checks."""

from __future__ import annotations

import math
import sqlite3
from array import array
from collections import Counter
from collections.abc import Iterable
from fractions import Fraction
from itertools import pairwise
from statistics import median

from ..boundaries import common_window
from ..models import (
    NANOSECONDS_PER_SECOND,
    FindingSeverity,
    QcFinding,
    QualityCode,
    QualityInputV1,
    QualityProfileV1,
    TopicTimingMetricsV1,
    TopicTimingProfileV1,
)
from ..spooled import SpilledOffsets
from .image_detectors import _v6_threshold


class _StreamQualityMixin:
    def _check_common_window(
        self,
        findings: list[QcFinding],
        data: QualityInputV1,
        profile: QualityProfileV1,
    ) -> None:
        caps = self._engine_capabilities(profile)
        if not caps.boundary:
            return
        start, end = common_window(data.start_ns, data.end_ns, findings)
        hz = profile.default_timing.target_frequency_hz
        step = ((start - data.start_ns) * hz + NANOSECONDS_PER_SECOND - 1) // NANOSECONDS_PER_SECOND
        if data.start_ns + step * NANOSECONDS_PER_SECOND // hz >= end:
            findings.append(
                self._finding(
                    QualityCode.NO_COMMON_WINDOW,
                    FindingSeverity.WARNING,
                    "required modalities have no common active frame; human review required",
                    "__multimodal_step__",
                    data.start_ns,
                    data.end_ns,
                    observed=False,
                    threshold="non-empty common active window",
                )
            )
            common_coverage = 0.0
        else:
            common_coverage = max(0.0, (end - start) / (data.end_ns - data.start_ns))
        if caps.extended and len(profile.required_topics) >= 2:
            cov_severity = self._lower_is_worse(
                common_coverage,
                profile.default_timing.minimum_coverage_ratio_risk,
                profile.default_timing.minimum_coverage_ratio_reject,
            )
            if cov_severity is not None:
                level, threshold = cov_severity
                findings.append(
                    self._finding(
                        QualityCode.COVERAGE_LOW,
                        level,
                        "multimodal common-window coverage is below the profile limit",
                        "__common_window__",
                        data.start_ns,
                        data.end_ns,
                        observed=self._rounded(common_coverage),
                        threshold=threshold,
                    )
                )


    def _online_timing(
        self,
        database: sqlite3.Connection,
        topic: str,
        state: dict[str, int | None],
        data: QualityInputV1,
        thresholds: TopicTimingProfileV1,
        expected_frames: int | None = None,
    ) -> tuple[TopicTimingMetricsV1, list[QcFinding]]:
        duration_ns = data.end_ns - data.start_ns
        rate = Fraction(str(thresholds.target_frequency_hz))
        expected = (
            expected_frames
            if expected_frames is not None
            else max(
                1,
                self._ceil_div(
                    duration_ns * rate.numerator,
                    NANOSECONDS_PER_SECOND * rate.denominator,
                ),
            )
        )
        timestamps = database.execute(
            "SELECT ts FROM timestamps WHERE topic = ? ORDER BY ts", (topic,)
        )
        first: int | None = None
        previous: int | None = None
        unique_count = 0
        maximum_gap = duration_ns
        gap_start, gap_end = data.start_ns, data.end_ns
        maximum_missing = expected
        missing_start, missing_end = data.start_ns, data.end_ns

        def slot(timestamp_ns: int) -> int:
            denominator = NANOSECONDS_PER_SECOND * rate.denominator
            return (
                (timestamp_ns - data.start_ns) * rate.numerator + denominator // 2
            ) // denominator

        for raw in timestamps:
            timestamp = int(raw[0])
            unique_count += 1
            if first is None:
                first = timestamp
                maximum_gap = timestamp - data.start_ns
                gap_start, gap_end = data.start_ns, timestamp
                maximum_missing = max(0, slot(timestamp))
                missing_start, missing_end = data.start_ns, timestamp
            if previous is not None:
                interval = timestamp - previous
                database.execute(
                    "INSERT INTO intervals (topic, value) VALUES (?, ?)", (topic, interval)
                )
                if interval > maximum_gap:
                    maximum_gap, gap_start, gap_end = interval, previous, timestamp
                missing = max(0, slot(timestamp) - slot(previous) - 1)
                if missing > maximum_missing:
                    maximum_missing = missing
                    missing_start, missing_end = previous, timestamp
            previous = timestamp
        if previous is not None:
            final_gap = data.end_ns - previous
            if final_gap > maximum_gap:
                maximum_gap, gap_start, gap_end = final_gap, previous, data.end_ns
            final_missing = max(0, expected - slot(previous) - 1)
            if final_missing > maximum_missing:
                maximum_missing = final_missing
                missing_start, missing_end = previous, data.end_ns
        database.commit()
        message_count = int(state.get("count") or 0)
        duplicates = int(state.get("duplicates") or 0)
        backward = int(state.get("backward") or 0)
        frequency = unique_count * NANOSECONDS_PER_SECOND / duration_ns
        coverage = min(1.0, unique_count / expected)
        result: list[QcFinding] = []

        checks = (
            (
                QualityCode.TIMESTAMP_DUPLICATE,
                self._higher_is_worse(
                    duplicates,
                    thresholds.maximum_duplicate_timestamps_risk,
                    thresholds.maximum_duplicate_timestamps_reject,
                ),
                "duplicate timestamps exceed the profile limit",
                int(state.get("duplicate_min") or data.start_ns),
                int(state.get("duplicate_max") or data.end_ns),
                duplicates,
            ),
            (
                QualityCode.FREQUENCY_LOW,
                self._lower_is_worse(
                    frequency,
                    thresholds.minimum_frequency_hz_risk,
                    thresholds.minimum_frequency_hz_reject,
                ),
                "topic frequency is below the profile limit",
                data.start_ns,
                data.end_ns,
                self._rounded(frequency),
            ),
            (
                QualityCode.GAP_EXCESSIVE,
                self._higher_is_worse(
                    maximum_gap,
                    thresholds.maximum_gap_ns_risk,
                    thresholds.maximum_gap_ns_reject,
                ),
                "maximum topic gap exceeds the profile limit",
                gap_start,
                gap_end,
                maximum_gap,
            ),
            (
                QualityCode.CONSECUTIVE_FRAMES_MISSING,
                self._higher_is_worse(
                    maximum_missing,
                    thresholds.maximum_consecutive_missing_risk,
                    thresholds.maximum_consecutive_missing_reject,
                ),
                "consecutive missing frames exceed the profile limit",
                missing_start,
                missing_end,
                maximum_missing,
            ),
            (
                QualityCode.COVERAGE_LOW,
                self._lower_is_worse(
                    coverage,
                    thresholds.minimum_coverage_ratio_risk,
                    thresholds.minimum_coverage_ratio_reject,
                ),
                "topic coverage is below the profile limit",
                data.start_ns,
                data.end_ns,
                self._rounded(coverage),
            ),
        )
        for code, severity, message, start, end, observed in checks:
            if severity is not None:
                level, threshold = severity
                result.append(
                    self._finding(
                        code,
                        level,
                        message,
                        topic,
                        start,
                        end,
                        observed=observed,
                        threshold=threshold,
                    )
                )
        if backward > thresholds.maximum_backward_timestamps_reject:
            result.append(
                self._finding(
                    QualityCode.TIMESTAMP_BACKWARD,
                    FindingSeverity.ERROR,
                    "timestamp order moves backwards",
                    topic,
                    int(state.get("backward_min") or data.start_ns),
                    int(state.get("backward_max") or data.end_ns),
                    observed=backward,
                    threshold=thresholds.maximum_backward_timestamps_reject,
                )
            )
        return (
            TopicTimingMetricsV1(
                topic=topic,
                message_count=message_count,
                unique_frame_count=unique_count,
                expected_frame_count=expected,
                duplicate_count=duplicates,
                backward_count=backward,
                actual_frequency_hz=self._rounded(frequency),
                interval_p50_ns=_sqlite_percentile(database, topic, 0.50),
                interval_p95_ns=_sqlite_percentile(database, topic, 0.95),
                interval_p99_ns=_sqlite_percentile(database, topic, 0.99),
                maximum_gap_ns=maximum_gap,
                maximum_consecutive_missing=maximum_missing,
                coverage_ratio=self._rounded(coverage),
            ),
            result,
        )


    def _timing(
        self,
        topic: str,
        timestamps: tuple[int, ...],
        data: QualityInputV1,
        thresholds: TopicTimingProfileV1,
        expected_frames: int | None = None,
    ) -> tuple[TopicTimingMetricsV1, list[QcFinding]]:
        duration_ns = data.end_ns - data.start_ns
        rate = Fraction(str(thresholds.target_frequency_hz))
        unique = sorted(set(timestamps))
        counts = Counter(timestamps)
        duplicate_timestamps = sorted(timestamp for timestamp, count in counts.items() if count > 1)
        duplicates = len(timestamps) - len(unique)
        backward_pairs = [
            (left, right)
            for left, right in zip(timestamps, timestamps[1:], strict=False)
            if right < left
        ]
        intervals = [right - left for left, right in zip(unique, unique[1:], strict=False)]
        expected = (
            expected_frames
            if expected_frames is not None
            else max(
                1,
                self._ceil_div(
                    duration_ns * rate.numerator,
                    NANOSECONDS_PER_SECOND * rate.denominator,
                ),
            )
        )
        frequency = len(unique) * NANOSECONDS_PER_SECOND / duration_ns
        coverage = min(1.0, len(unique) / expected)
        gap_start, gap_end, maximum_gap, missing_start, missing_end, missing = self._gap_metrics(
            unique,
            start_ns=data.start_ns,
            end_ns=data.end_ns,
            target_frequency_hz=thresholds.target_frequency_hz,
            expected_count=expected,
        )
        result: list[QcFinding] = []

        duplicate_severity = self._higher_is_worse(
            duplicates,
            thresholds.maximum_duplicate_timestamps_risk,
            thresholds.maximum_duplicate_timestamps_reject,
        )
        if duplicate_severity is not None:
            severity, threshold = duplicate_severity
            start_ns, end_ns = self._affected_range(
                duplicate_timestamps, data.start_ns, data.end_ns
            )
            result.append(
                self._finding(
                    QualityCode.TIMESTAMP_DUPLICATE,
                    severity,
                    "duplicate timestamps exceed the profile limit",
                    topic,
                    start_ns,
                    end_ns,
                    observed=duplicates,
                    threshold=threshold,
                )
            )

        if len(backward_pairs) > thresholds.maximum_backward_timestamps_reject:
            affected = [timestamp for pair in backward_pairs for timestamp in pair]
            start_ns, end_ns = self._affected_range(affected, data.start_ns, data.end_ns)
            result.append(
                self._finding(
                    QualityCode.TIMESTAMP_BACKWARD,
                    FindingSeverity.ERROR,
                    "timestamp order moves backwards",
                    topic,
                    start_ns,
                    end_ns,
                    observed=len(backward_pairs),
                    threshold=thresholds.maximum_backward_timestamps_reject,
                )
            )

        frequency_severity = self._lower_is_worse(
            frequency,
            thresholds.minimum_frequency_hz_risk,
            thresholds.minimum_frequency_hz_reject,
        )
        if frequency_severity is not None:
            severity, threshold = frequency_severity
            result.append(
                self._finding(
                    QualityCode.FREQUENCY_LOW,
                    severity,
                    "topic frequency is below the profile limit",
                    topic,
                    data.start_ns,
                    data.end_ns,
                    observed=self._rounded(frequency),
                    threshold=threshold,
                )
            )

        gap_severity = self._higher_is_worse(
            maximum_gap,
            thresholds.maximum_gap_ns_risk,
            thresholds.maximum_gap_ns_reject,
        )
        if gap_severity is not None:
            severity, threshold = gap_severity
            result.append(
                self._finding(
                    QualityCode.GAP_EXCESSIVE,
                    severity,
                    "maximum topic gap exceeds the profile limit",
                    topic,
                    gap_start,
                    gap_end,
                    observed=maximum_gap,
                    threshold=threshold,
                )
            )

        missing_severity = self._higher_is_worse(
            missing,
            thresholds.maximum_consecutive_missing_risk,
            thresholds.maximum_consecutive_missing_reject,
        )
        if missing_severity is not None:
            severity, threshold = missing_severity
            result.append(
                self._finding(
                    QualityCode.CONSECUTIVE_FRAMES_MISSING,
                    severity,
                    "consecutive missing frames exceed the profile limit",
                    topic,
                    missing_start,
                    missing_end,
                    observed=missing,
                    threshold=threshold,
                )
            )

        coverage_severity = self._lower_is_worse(
            coverage,
            thresholds.minimum_coverage_ratio_risk,
            thresholds.minimum_coverage_ratio_reject,
        )
        if coverage_severity is not None:
            severity, threshold = coverage_severity
            result.append(
                self._finding(
                    QualityCode.COVERAGE_LOW,
                    severity,
                    "topic coverage is below the profile limit",
                    topic,
                    data.start_ns,
                    data.end_ns,
                    observed=self._rounded(coverage),
                    threshold=threshold,
                )
            )

        return (
            TopicTimingMetricsV1(
                topic=topic,
                message_count=len(timestamps),
                unique_frame_count=len(unique),
                expected_frame_count=expected,
                duplicate_count=duplicates,
                backward_count=len(backward_pairs),
                actual_frequency_hz=self._rounded(frequency),
                interval_p50_ns=self._percentile(intervals, 0.50),
                interval_p95_ns=self._percentile(intervals, 0.95),
                interval_p99_ns=self._percentile(intervals, 0.99),
                maximum_gap_ns=maximum_gap,
                maximum_consecutive_missing=missing,
                coverage_ratio=self._rounded(coverage),
            ),
            result,
        )


    def _gap_metrics(
        self,
        unique: list[int],
        *,
        start_ns: int,
        end_ns: int,
        target_frequency_hz: int | float,
        expected_count: int,
    ) -> tuple[int, int, int, int, int, int]:
        if not unique:
            return start_ns, end_ns, end_ns - start_ns, start_ns, end_ns, expected_count

        rate = Fraction(str(target_frequency_hz))
        denominator = NANOSECONDS_PER_SECOND * rate.denominator

        def slot(timestamp_ns: int) -> int:
            offset = timestamp_ns - start_ns
            return (offset * rate.numerator + denominator // 2) // denominator

        gap_candidates: list[tuple[int, int, int]] = [
            (start_ns, unique[0], unique[0] - start_ns),
            *((left, right, right - left) for left, right in zip(unique, unique[1:], strict=False)),
            (unique[-1], end_ns, end_ns - unique[-1]),
        ]
        missing_candidates: list[tuple[int, int, int]] = [
            (start_ns, unique[0], max(0, slot(unique[0]))),
            *(
                (left, right, max(0, slot(right) - slot(left) - 1))
                for left, right in zip(unique, unique[1:], strict=False)
            ),
            (
                unique[-1],
                end_ns,
                max(0, expected_count - slot(unique[-1]) - 1),
            ),
        ]
        gap_start, gap_end, maximum_gap = max(
            gap_candidates, key=lambda item: (item[2], -item[0], -item[1])
        )
        missing_start, missing_end, maximum_missing = max(
            missing_candidates, key=lambda item: (item[2], -item[0], -item[1])
        )
        return (
            gap_start,
            gap_end,
            maximum_gap,
            missing_start,
            missing_end,
            maximum_missing,
        )


    def _joints(self, data: QualityInputV1, profile: QualityProfileV1) -> list[QcFinding]:
        result: list[QcFinding] = []
        severity = (
            FindingSeverity.ERROR
            if profile.joint_out_of_range_is_reject
            else FindingSeverity.WARNING
        )
        for observation in data.joints:
            for joint, value in sorted(observation.positions.items()):
                limits = profile.joint_limits.get(joint)
                if limits is not None and not limits[0] <= value <= limits[1]:
                    result.append(
                        self._finding(
                            QualityCode.JOINT_OUT_OF_RANGE,
                            severity,
                            f"joint {joint} is outside its profile limits",
                            profile.joint_topic,
                            observation.timestamp_ns,
                            observation.timestamp_ns,
                            observed=value,
                            threshold=f"{joint}:[{limits[0]},{limits[1]}]",
                        )
                    )
        return result


    def _actions(self, data: QualityInputV1, profile: QualityProfileV1) -> list[QcFinding]:
        result: list[QcFinding] = []
        thresholds = profile.action
        count_severity = self._lower_is_worse(
            len(data.actions),
            thresholds.minimum_observation_count_risk,
            thresholds.minimum_observation_count_reject,
        )
        if count_severity is not None:
            severity, threshold = count_severity
            result.append(
                self._finding(
                    QualityCode.ACTION_MISSING,
                    severity,
                    "action observation count is below the profile limit",
                    thresholds.topic,
                    data.start_ns,
                    data.end_ns,
                    observed=len(data.actions),
                    threshold=threshold,
                )
            )
        for left, right in pairwise(data.actions):
            start_ns, end_ns = sorted((left.timestamp_ns, right.timestamp_ns))
            if len(left.values) != len(right.values):
                result.append(
                    self._finding(
                        QualityCode.ACTION_JUMP,
                        (
                            FindingSeverity.ERROR
                            if thresholds.dimension_mismatch_is_reject
                            else FindingSeverity.WARNING
                        ),
                        "adjacent action vectors have different dimensions",
                        thresholds.topic,
                        start_ns,
                        end_ns,
                        observed="dimension_mismatch",
                        threshold="equal_vector_dimensions",
                    )
                )
                continue
            jump = math.sqrt(
                sum((a - b) ** 2 for i, (a, b) in enumerate(zip(left.values, right.values, strict=True))
                    if (left.validity is None or left.validity[i])
                    and (right.validity is None or right.validity[i]))
            )
            jump_severity = self._higher_is_worse(
                jump, thresholds.maximum_jump_risk, thresholds.maximum_jump_reject
            )
            if jump_severity is not None:
                severity, threshold = jump_severity
                result.append(
                    self._finding(
                        QualityCode.ACTION_JUMP,
                        severity,
                        "action-vector jump exceeds the profile limit",
                        thresholds.topic,
                        start_ns,
                        end_ns,
                        observed=self._rounded(jump),
                        threshold=threshold,
                    )
                )
        return result


    def _point_clouds(self, data: QualityInputV1, profile: QualityProfileV1) -> list[QcFinding]:
        result: list[QcFinding] = []
        for topic, clouds in sorted(data.point_clouds.items()):
            if not clouds:
                continue
            thresholds = profile.point_cloud_for(topic)
            empty = [item for item in clouds if item.point_count == 0]
            empty_ratio = len(empty) / len(clouds)
            empty_severity = self._higher_is_worse(
                empty_ratio,
                thresholds.maximum_empty_ratio_risk,
                thresholds.maximum_empty_ratio_reject,
            )
            if empty_severity is not None:
                severity, threshold = empty_severity
                start_ns, end_ns = self._affected_range(
                    [item.timestamp_ns for item in empty], data.start_ns, data.end_ns
                )
                result.append(
                    self._finding(
                        QualityCode.POINT_CLOUD_EMPTY,
                        severity,
                        "empty point-cloud ratio exceeds the profile limit",
                        topic,
                        start_ns,
                        end_ns,
                        observed=self._rounded(empty_ratio),
                        threshold=threshold,
                    )
                )

            if (
                thresholds.minimum_point_count is not None
                or thresholds.maximum_point_count is not None
            ):
                abnormal = [
                    item
                    for item in clouds
                    if (
                        thresholds.minimum_point_count is not None
                        and item.point_count < thresholds.minimum_point_count
                    )
                    or (
                        thresholds.maximum_point_count is not None
                        and item.point_count > thresholds.maximum_point_count
                    )
                ]
                abnormal_ratio = len(abnormal) / len(clouds)
                abnormal_severity = self._higher_is_worse(
                    abnormal_ratio,
                    thresholds.maximum_abnormal_count_ratio_risk,
                    thresholds.maximum_abnormal_count_ratio_reject,
                )
                if abnormal_severity is not None:
                    severity, threshold = abnormal_severity
                    start_ns, end_ns = self._affected_range(
                        [item.timestamp_ns for item in abnormal],
                        data.start_ns,
                        data.end_ns,
                    )
                    point_range = (
                        f"[{thresholds.minimum_point_count},{thresholds.maximum_point_count}]"
                    )
                    result.append(
                        self._finding(
                            QualityCode.POINT_COUNT_ABNORMAL,
                            severity,
                            "abnormal point-count ratio exceeds the profile limit",
                            topic,
                            start_ns,
                            end_ns,
                            observed=self._rounded(abnormal_ratio),
                            threshold=f"ratio<={threshold};points={point_range}",
                        )
                    )
        return result


    def _offsets(self, data: QualityInputV1, profile: QualityProfileV1) -> list[QcFinding]:
        result: list[QcFinding] = []
        for topic, values in sorted(data.modality_offsets_ns.items()):
            thresholds = profile.modality_offset_for(topic)
            p95 = (
                values.absolute_percentile(0.95)
                if isinstance(values, SpilledOffsets)
                else self._percentile((abs(value) for value in values), 0.95)
            )
            if p95 is None:
                continue
            severity_result = self._higher_is_worse(
                p95,
                thresholds.maximum_p95_offset_ns_risk,
                thresholds.maximum_p95_offset_ns_reject,
            )
            if severity_result is not None:
                severity, threshold = severity_result
                result.append(
                    self._finding(
                        QualityCode.MODALITY_OFFSET,
                        severity,
                        "modality offset p95 exceeds the profile limit",
                        topic,
                        data.start_ns,
                        data.end_ns,
                        observed=p95,
                        threshold=threshold,
                    )
                )
            if self._engine_capabilities(profile).extended:
                drift = _clock_drift_ms_per_min(values, data.end_ns - data.start_ns)
                if drift is not None:
                    drift_sev = self._higher_is_worse(
                        drift,
                        _v6_threshold(
                            thresholds.maximum_clock_drift_ms_per_min_risk,
                            "maximum_clock_drift_ms_per_min_risk",
                        ),
                        _v6_threshold(
                            thresholds.maximum_clock_drift_ms_per_min_reject,
                            "maximum_clock_drift_ms_per_min_reject",
                        ),
                    )
                    if drift_sev is not None:
                        level, threshold = drift_sev
                        result.append(
                            self._finding(
                                QualityCode.CLOCK_DRIFT_EXCESSIVE,
                                level,
                                "cross-modality clock drift rate exceeds the profile limit",
                                topic,
                                data.start_ns,
                                data.end_ns,
                                observed=self._rounded(drift),
                                threshold=threshold,
                            )
                        )
        return result


    def _complete_steps(self, data: QualityInputV1, profile: QualityProfileV1) -> list[QcFinding]:
        thresholds = profile.complete_step
        severity_result = self._lower_is_worse(
            data.complete_step_ratio,
            thresholds.minimum_ratio_risk,
            thresholds.minimum_ratio_reject,
        )
        if severity_result is None:
            return []
        severity, threshold = severity_result
        return [
            self._finding(
                QualityCode.COMPLETE_STEP_RATIO_LOW,
                severity,
                "complete multimodal-step ratio is below the profile limit",
                thresholds.topic,
                data.start_ns,
                data.end_ns,
                observed=self._rounded(data.complete_step_ratio),
                threshold=threshold,
            )
        ]



def _sqlite_percentile(database: sqlite3.Connection, topic: str, quantile: float) -> int | None:
    count = int(
        database.execute("SELECT count(*) FROM intervals WHERE topic = ?", (topic,)).fetchone()[0]
    )
    if count == 0:
        return None
    offset = max(0, math.ceil(quantile * count) - 1)
    row = database.execute(
        "SELECT value FROM intervals WHERE topic = ? ORDER BY value LIMIT 1 OFFSET ?",
        (topic, offset),
    ).fetchone()
    return None if row is None else int(row[0])



_CLOCK_DRIFT_MIN_DURATION_NS = 5_000_000_000
_CLOCK_DRIFT_MIN_T_STAT = 3.5


def _quantile_sorted(sorted_vals: list[float], q: float) -> float:
    idx = max(0, min(len(sorted_vals) - 1, math.ceil(q * len(sorted_vals)) - 1))
    return sorted_vals[idx]


def _is_bounded_periodic_nearest_neighbor_beat(raw_ms: array) -> bool:
    """Detect stationary zero-centered nearest-neighbor beat against a fixed sampling grid.

    For example, a healthy 100 Hz joint stream aligned to a fixed 30.0000 Hz grid forms
    a 3-lane sawtooth strictly bounded within [-5, +5] ms whose phase precesses under
    microsecond timer tolerances. Unwrapping that sawtooth turns normal beat into fake
    clock drift and amplifies single-packet jitter into +-10 ms slope errors.
    """
    n = len(raw_ms)
    if n < 20:
        return False
    s = sorted(raw_ms)
    lo_q = _quantile_sorted(s, 0.05)
    hi_q = _quantile_sorted(s, 0.95)
    span_q = hi_q - lo_q
    if span_q <= 0.5:
        return False
    if not (lo_q < 0.0 < hi_q):
        return False
    if abs(lo_q + hi_q) > 0.45 * span_q:
        return False
    if max(abs(lo_q), abs(hi_q)) > 20.0:
        return False
    half = n // 2
    p95_first = _quantile_sorted(sorted(abs(x) for x in raw_ms[:half]), 0.95)
    p95_second = _quantile_sorted(sorted(abs(x) for x in raw_ms[half:]), 0.95)
    if abs(p95_second - p95_first) > 2.5:
        return False

    med_1 = median(abs(raw_ms[i] - raw_ms[i - 1]) for i in range(1, n))
    best_k = 1
    best_med = med_1
    for k in range(2, 7):
        if n < 3 * k + 10:
            break
        mk = median(abs(raw_ms[i] - raw_ms[i - k]) for i in range(k, n))
        if mk < best_med * 0.9:
            best_med = mk
            best_k = k
    if best_k >= 2 and best_med <= 0.15 * span_q and med_1 >= 3.0 * max(best_med, 1e-6):
        return True

    # Single-lane wrapped sawtooth (e.g., 30/60/90 Hz against a 30 Hz grid).
    if med_1 <= 0.10 * span_q:
        jump_floor = max(1.5, 10.0 * med_1, 0.45 * span_q)
        jumps = [
            abs(raw_ms[i] - raw_ms[i - 1])
            for i in range(1, n)
            if abs(raw_ms[i] - raw_ms[i - 1]) >= jump_floor
        ]
        if jumps:
            period = median(jumps)
            consistent = sum(1 for j in jumps if 0.8 * period <= j <= 1.2 * period)
            if period <= 40.0 and consistent * 2 >= len(jumps):
                first_idx = next(
                    i for i in range(1, n) if abs(raw_ms[i] - raw_ms[i - 1]) >= jump_floor
                )
                pre_span = (
                    max(raw_ms[:first_idx]) - min(raw_ms[:first_idx]) if first_idx >= 2 else 0.0
                )
                post_span = (
                    max(raw_ms[first_idx:]) - min(raw_ms[first_idx:]) if n - first_idx >= 2 else 0.0
                )
                if max(pre_span, post_span) >= 0.05 * period:
                    return True
    return False


def _clock_drift_ms_per_min(values: Iterable[int], duration_ns: int) -> float | None:
    if duration_ns < _CLOCK_DRIFT_MIN_DURATION_NS:
        return None
    raw_ms = array("d", (value / 1_000_000.0 for value in values))
    n = len(raw_ms)
    if n < 10:
        return None
    if _is_bounded_periodic_nearest_neighbor_beat(raw_ms):
        return 0.0
    first = raw_ms[0]
    ms = array("d", (v - first for v in raw_ms))
    sum_y = sum(ms)
    sum_iy = sum(i * dy for i, dy in enumerate(ms))
    sum_yy = sum(dy * dy for dy in ms)
    mean_i = (n - 1) / 2.0
    s_xx = n * (n * n - 1) / 12.0
    if s_xx <= 0.0:
        return None
    s_xy = sum_iy - mean_i * sum_y
    slope_ms_per_step = s_xy / s_xx
    mean_y = sum_y / n
    s_yy = max(0.0, sum_yy - n * mean_y * mean_y)
    rss = max(0.0, s_yy - slope_ms_per_step * s_xy)
    if rss > 0.0:
        se_slope = math.sqrt((rss / (n - 2)) / s_xx)
        if se_slope > 0.0 and abs(slope_ms_per_step) / se_slope < _CLOCK_DRIFT_MIN_T_STAT:
            return 0.0
    total_drift_ms = abs(slope_ms_per_step) * (n - 1)
    duration_min = duration_ns / 60_000_000_000.0
    return total_drift_ms / duration_min

