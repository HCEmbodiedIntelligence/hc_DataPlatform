"""Deterministic rule engine for timing, visual and robot-data quality."""

from __future__ import annotations

import hashlib
import math
import sqlite3
import tempfile
from collections import Counter
from collections.abc import Iterable, Mapping
from fractions import Fraction
from itertools import pairwise
from pathlib import Path
from typing import Any

from .boundaries import (
    BOUNDARY_ENGINE_VERSIONS,
    BOUNDARY_QUALITY_ENGINE_VERSION,
    ENHANCED_BOUNDARY_QUALITY_ENGINE_VERSION,
    EXTENDED_QUALITY_ENGINE_VERSION,
    active_topic_timing,
    common_window,
)
from .evidence import QcEvaluation
from .models import (
    NANOSECONDS_PER_SECOND,
    V6_DEFAULTS,
    FindingSeverity,
    JsonScalar,
    QcFinding,
    QcReportV1,
    QualityCode,
    QualityInputV1,
    QualityProfileV1,
    QualityStatus,
    QualityStreamObservationV1,
    QualitySummaryV1,
    TopicTimingMetricsV1,
    TopicTimingProfileV1,
)
from .policy import LEGACY_QUALITY_ENGINE_VERSION, approved_risk_findings
from .ports import MetadataSink, QualityPersistenceError, ReportSink
from .spooled import SpilledOffsets


class QualityEngine:
    """Evaluate a decoded rollout and optionally persist its report and summary."""

    def __init__(
        self,
        report_sink: ReportSink | None = None,
        metadata_sink: MetadataSink | None = None,
        *,
        engine_version: str | None = None,
    ) -> None:
        if (report_sink is None) != (metadata_sink is None):
            raise ValueError("report_sink and metadata_sink must be configured together")
        if engine_version is not None and not engine_version:
            raise ValueError("engine_version must not be empty")
        self._report_sink = report_sink
        self._metadata_sink = metadata_sink
        self._engine_version = engine_version

    def reuse_evaluation(
        self,
        evaluation: QcEvaluation,
        *,
        rollout_id: str,
        source_sha256: str,
        profile: QualityProfileV1,
    ) -> QcEvaluation | None:
        """Publish already verified observations under the Episode source identity."""
        previous = evaluation.report
        if (
            previous.engine_version != (self._engine_version or profile.engine_version)
            or previous.profile_sha256 != profile.content_sha256()
        ):
            return None
        identity = {"rollout_id": rollout_id, "source_sha256": source_sha256}
        report = previous.model_copy(update=identity)
        report = report.model_copy(
            update={"content_sha256": hashlib.sha256(report.content_bytes()).hexdigest()}
        )
        evidence = evaluation.evidence.model_copy(
            update={**identity, "report_sha256": report.content_sha256}
        )
        evidence = evidence.model_copy(
            update={"content_sha256": hashlib.sha256(evidence.content_bytes()).hexdigest()}
        )
        rebound = QcEvaluation.model_validate(
            {
                "report": report.model_dump(mode="json"),
                "evidence": evidence.model_dump(mode="json"),
            }
        )
        self._persist(rebound.report)
        return rebound

    def evaluate_with_evidence(self, data, profile, *, observations=None, expected_frames=None):
        from .evidence import RuleEvidenceCollector

        collector = RuleEvidenceCollector(data, profile, streaming=observations is not None)
        report = (
            self.evaluate(data, profile, _evidence=collector, expected_frames=expected_frames)
            if observations is None
            else self.evaluate_stream(
                data, observations, profile, _evidence=collector, expected_frames=expected_frames
            )
        )
        return QcEvaluation(report=report, evidence=collector.result)

    def evaluate(
        self,
        data: QualityInputV1,
        profile: QualityProfileV1,
        *,
        _evidence=None,
        expected_frames: Mapping[str, int] | None = None,
    ) -> QcReportV1:
        expected_frames = _frozen_frame_counts(expected_frames)
        findings: list[QcFinding] = []
        metrics: list[TopicTimingMetricsV1] = []
        missing_required = profile.required_topics - data.topic_timestamps_ns.keys()
        for topic in sorted(missing_required):
            findings.append(
                self._finding(
                    QualityCode.REQUIRED_TOPIC_MISSING,
                    FindingSeverity.ERROR,
                    "required topic is absent",
                    topic,
                    data.start_ns,
                    data.end_ns,
                    observed=False,
                    threshold="required=true",
                )
            )

        evaluated_topics = set(data.topic_timestamps_ns) | set(profile.required_topics)
        for topic in sorted(evaluated_topics):
            topic_metrics, topic_findings = self._timing(
                topic,
                data.topic_timestamps_ns.get(topic, ()),
                data,
                profile.timing_for(topic),
                expected_frames.get(topic),
            )
            engine_ver = self._engine_version or profile.engine_version
            if engine_ver in BOUNDARY_ENGINE_VERSIONS:
                topic_metrics, topic_findings = active_topic_timing(
                    topic=topic,
                    timestamps=sorted(set(data.topic_timestamps_ns.get(topic, ()))),
                    data=data,
                    thresholds=profile.timing_for(topic),
                    metrics=topic_metrics,
                    findings=topic_findings,
                    required=topic in profile.required_topics,
                    strict_thresholds=engine_ver
                    in {ENHANCED_BOUNDARY_QUALITY_ENGINE_VERSION, EXTENDED_QUALITY_ENGINE_VERSION},
                    check_coverage=engine_ver == EXTENDED_QUALITY_ENGINE_VERSION,
                    check_drop_rate=engine_ver == EXTENDED_QUALITY_ENGINE_VERSION,
                    expected_frames=expected_frames.get(topic),
                )
            metrics.append(topic_metrics)
            findings.extend(topic_findings)

        findings.extend(self._images(data, profile))
        findings.extend(self._joints(data, profile))
        findings.extend(self._actions(data, profile))
        findings.extend(self._point_clouds(data, profile))
        findings.extend(self._offsets(data, profile))
        findings.extend(self._complete_steps(data, profile))
        self._check_common_window(findings, data, profile)
        raw_findings = tuple(findings) if _evidence is not None else ()
        findings = self._apply_policy(findings, profile)
        findings.sort(key=self._finding_key)

        report = QcReportV1.build(
            rollout_id=data.rollout_id,
            source_sha256=data.source_sha256,
            profile_id=profile.profile_id,
            profile_version=profile.profile_version,
            profile_sha256=profile.content_sha256(),
            engine_version=self._engine_version or profile.engine_version,
            start_ns=data.start_ns,
            end_ns=data.end_ns,
            status=self._status(findings),
            topic_metrics=tuple(metrics),
            findings=tuple(findings),
        )
        if _evidence is not None:
            _evidence.finish(report, raw_findings)
        self._persist(report)
        return report

    def evaluate_stream(
        self,
        data: QualityInputV1,
        observations: Iterable[QualityStreamObservationV1],
        profile: QualityProfileV1,
        *,
        _evidence=None,
        expected_frames: Mapping[str, int] | None = None,
    ) -> QcReportV1:
        """Evaluate ingest facts online with exact timestamp state spilled to SQLite."""

        expected_frames = _frozen_frame_counts(expected_frames)
        findings: list[QcFinding] = []
        metrics: list[TopicTimingMetricsV1] = []
        order: dict[str, dict[str, int | None]] = {}
        images: dict[str, dict[str, object]] = {}
        if _evidence is not None:
            observations = _evidence.observe(observations)
        with tempfile.TemporaryDirectory(prefix="hc-quality-online-") as directory:
            database = sqlite3.connect(str(Path(directory) / "quality.sqlite3"))
            try:
                database.execute(
                    "CREATE TABLE timestamps (topic TEXT NOT NULL, ts INTEGER NOT NULL, "
                    "PRIMARY KEY (topic, ts)) WITHOUT ROWID"
                )
                database.execute(
                    "CREATE TABLE intervals (topic TEXT NOT NULL, value INTEGER NOT NULL)"
                )
                for observation in observations:
                    if not data.start_ns <= observation.timestamp_ns < data.end_ns:
                        raise ValueError("quality stream timestamp is outside the rollout window")
                    state = order.setdefault(
                        observation.topic,
                        {
                            "count": 0,
                            "last": None,
                            "backward": 0,
                            "backward_min": None,
                            "backward_max": None,
                            "duplicates": 0,
                            "duplicate_min": None,
                            "duplicate_max": None,
                        },
                    )
                    state["count"] = int(state["count"] or 0) + 1
                    last = state["last"]
                    if isinstance(last, int) and observation.timestamp_ns < last:
                        state["backward"] = int(state["backward"] or 0) + 1
                        _expand_range(state, "backward", last)
                        _expand_range(state, "backward", observation.timestamp_ns)
                    state["last"] = observation.timestamp_ns
                    cursor = database.execute(
                        "INSERT OR IGNORE INTO timestamps (topic, ts) VALUES (?, ?)",
                        (observation.topic, observation.timestamp_ns),
                    )
                    if cursor.rowcount == 0:
                        state["duplicates"] = int(state["duplicates"] or 0) + 1
                        _expand_range(state, "duplicate", observation.timestamp_ns)
                    if observation.is_camera:
                        img_thresholds = profile.image_for(observation.topic)
                        image = images.setdefault(
                            observation.topic,
                            _new_image_state(),
                        )
                        _accumulate_image_observation(image, observation, img_thresholds)
                database.commit()
                topics = set(order) | set(profile.required_topics)
                for topic in sorted(topics):
                    if topic not in order:
                        findings.append(
                            self._finding(
                                QualityCode.REQUIRED_TOPIC_MISSING,
                                FindingSeverity.ERROR,
                                "required topic is absent",
                                topic,
                                data.start_ns,
                                data.end_ns,
                                observed=False,
                                threshold="required=true",
                            )
                        )
                    topic_metrics, topic_findings = self._online_timing(
                        database,
                        topic,
                        order.get(topic, {}),
                        data,
                        profile.timing_for(topic),
                        expected_frames.get(topic),
                    )
                    engine_ver = self._engine_version or profile.engine_version
                    if engine_ver in BOUNDARY_ENGINE_VERSIONS:
                        topic_metrics, topic_findings = active_topic_timing(
                            topic=topic,
                            timestamps=(
                                int(row[0])
                                for row in database.execute(
                                    "SELECT ts FROM timestamps WHERE topic=? ORDER BY ts", (topic,)
                                )
                            ),
                            data=data,
                            thresholds=profile.timing_for(topic),
                            metrics=topic_metrics,
                            findings=topic_findings,
                            required=topic in profile.required_topics,
                            strict_thresholds=engine_ver
                            in {
                                ENHANCED_BOUNDARY_QUALITY_ENGINE_VERSION,
                                EXTENDED_QUALITY_ENGINE_VERSION,
                            },
                            check_coverage=engine_ver == EXTENDED_QUALITY_ENGINE_VERSION,
                            check_drop_rate=engine_ver == EXTENDED_QUALITY_ENGINE_VERSION,
                            expected_frames=expected_frames.get(topic),
                        )
                    metrics.append(topic_metrics)
                    findings.extend(topic_findings)
                findings.extend(self._online_images(images, data, profile))
            finally:
                database.close()

        # Numeric facts can be immutable tuples or validated disk-backed streams.
        findings.extend(self._joints(data, profile))
        findings.extend(self._actions(data, profile))
        findings.extend(self._point_clouds(data, profile))
        findings.extend(self._offsets(data, profile))
        findings.extend(self._complete_steps(data, profile))
        self._check_common_window(findings, data, profile)
        raw_findings = tuple(findings) if _evidence is not None else ()
        findings = self._apply_policy(findings, profile)
        findings.sort(key=self._finding_key)
        report = QcReportV1.build(
            rollout_id=data.rollout_id,
            source_sha256=data.source_sha256,
            profile_id=profile.profile_id,
            profile_version=profile.profile_version,
            profile_sha256=profile.content_sha256(),
            engine_version=self._engine_version or profile.engine_version,
            start_ns=data.start_ns,
            end_ns=data.end_ns,
            status=self._status(findings),
            topic_metrics=tuple(metrics),
            findings=tuple(findings),
        )
        if _evidence is not None:
            _evidence.finish(report, raw_findings)
        self._persist(report)
        return report

    def _check_common_window(
        self,
        findings: list[QcFinding],
        data: QualityInputV1,
        profile: QualityProfileV1,
    ) -> None:
        engine_ver = self._engine_version or profile.engine_version
        if engine_ver not in BOUNDARY_ENGINE_VERSIONS:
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
        if engine_ver == EXTENDED_QUALITY_ENGINE_VERSION and len(profile.required_topics) >= 2:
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

    def _apply_policy(
        self,
        findings: list[QcFinding],
        profile: QualityProfileV1,
    ) -> list[QcFinding]:
        if profile.enabled_codes is not None:
            enabled = set(profile.enabled_codes)
            findings = [finding for finding in findings if finding.code in enabled]
        # Archived v1 profiles remain reproducible for historical workflow replay.
        if (self._engine_version or profile.engine_version) in {
            LEGACY_QUALITY_ENGINE_VERSION,
            "be06-qc/4",
            ENHANCED_BOUNDARY_QUALITY_ENGINE_VERSION,
            EXTENDED_QUALITY_ENGINE_VERSION,
        }:
            return findings
        return approved_risk_findings(findings, profile)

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

    def _online_images(
        self,
        images: dict[str, dict[str, object]],
        data: QualityInputV1,
        profile: QualityProfileV1,
    ) -> list[QcFinding]:
        result: list[QcFinding] = []
        for topic, state in sorted(images.items()):
            count = _required_state_int(state["count"], "count")
            thresholds = profile.image_for(topic)
            definitions = (
                (
                    "black",
                    QualityCode.IMAGE_BLACK,
                    "black or underexposed frame ratio exceeds the profile limit",
                    thresholds.maximum_black_frame_ratio_risk,
                    thresholds.maximum_black_frame_ratio_reject,
                    count,
                ),
                (
                    "repeated",
                    QualityCode.IMAGE_REPEATED,
                    "consecutive repeated-frame ratio exceeds the profile limit",
                    thresholds.maximum_repeated_frame_ratio_risk,
                    thresholds.maximum_repeated_frame_ratio_reject,
                    max(1, count - 1),
                ),
                (
                    "corrupt",
                    QualityCode.IMAGE_CORRUPT,
                    "corrupt image-frame ratio exceeds the profile limit",
                    thresholds.maximum_corrupt_frame_ratio_risk,
                    thresholds.maximum_corrupt_frame_ratio_reject,
                    count,
                ),
            )
            for name, code, message, risk, reject, denominator in definitions:
                ratio = _required_state_int(state[name], name) / denominator
                severity = self._higher_is_worse(ratio, risk, reject)
                if severity is None:
                    continue
                level, threshold = severity
                result.append(
                    self._finding(
                        code,
                        level,
                        message,
                        topic,
                        _optional_state_int(state.get(f"{name}_min"), data.start_ns, name),
                        _optional_state_int(state.get(f"{name}_max"), data.end_ns, name),
                        observed=self._rounded(ratio),
                        threshold=threshold,
                    )
                )
            if (self._engine_version or profile.engine_version) == EXTENDED_QUALITY_ENGINE_VERSION:
                result.extend(self._extended_image_findings(topic, state, thresholds, data))
        return result

    def _extended_image_findings(
        self,
        topic: str,
        state: dict[str, Any],
        thresholds: Any,
        data: QualityInputV1,
    ) -> list[QcFinding]:
        result: list[QcFinding] = []
        roi_count = _required_state_int(state["roi_luma_count"], "roi_luma_count")
        roi_suffix = (
            f" (ROI 亮度均值 {state['roi_luma_sum'] / roi_count:.1f})" if roi_count > 0 else ""
        )
        exposure_count = _required_state_int(state["exposure_count"], "exposure_count")
        if exposure_count > 0:
            over_ratio = _required_state_int(state["overexposed"], "overexposed") / exposure_count
            over_sev = self._higher_is_worse(
                over_ratio,
                _v6_threshold(
                    thresholds.maximum_overexposed_frame_ratio_risk,
                    "maximum_overexposed_frame_ratio_risk",
                ),
                _v6_threshold(
                    thresholds.maximum_overexposed_frame_ratio_reject,
                    "maximum_overexposed_frame_ratio_reject",
                ),
            )
            if over_sev is not None:
                level, threshold = over_sev
                result.append(
                    self._finding(
                        QualityCode.IMAGE_OVEREXPOSED,
                        level,
                        f"overexposed frame ratio exceeds the profile limit{roi_suffix}",
                        topic,
                        _optional_state_int(state.get("overexposed_min"), data.start_ns, "overexposed"),
                        _optional_state_int(state.get("overexposed_max"), data.end_ns, "overexposed"),
                        observed=self._rounded(over_ratio),
                        threshold=threshold,
                    )
                )
            under_ratio = (
                _required_state_int(state["underexposed"], "underexposed") / exposure_count
            )
            under_sev = self._higher_is_worse(
                under_ratio,
                _v6_threshold(
                    thresholds.maximum_underexposed_frame_ratio_risk,
                    "maximum_underexposed_frame_ratio_risk",
                ),
                _v6_threshold(
                    thresholds.maximum_underexposed_frame_ratio_reject,
                    "maximum_underexposed_frame_ratio_reject",
                ),
            )
            if under_sev is not None:
                level, threshold = under_sev
                result.append(
                    self._finding(
                        QualityCode.IMAGE_UNDEREXPOSED,
                        level,
                        f"underexposed frame ratio exceeds the profile limit{roi_suffix}",
                        topic,
                        _optional_state_int(
                            state.get("underexposed_min"), data.start_ns, "underexposed"
                        ),
                        _optional_state_int(
                            state.get("underexposed_max"), data.end_ns, "underexposed"
                        ),
                        observed=self._rounded(under_ratio),
                        threshold=threshold,
                    )
                )

        blur_count = _required_state_int(state["blur_count"], "blur_count")
        if blur_count > 0:
            blur_ratio = _required_state_int(state["blur"], "blur") / blur_count
            blur_sev = self._higher_is_worse(
                blur_ratio,
                _v6_threshold(
                    thresholds.maximum_blur_frame_ratio_risk, "maximum_blur_frame_ratio_risk"
                ),
                thresholds.maximum_blur_frame_ratio_reject,
            )
            max_blur_run_ns = _required_state_int(state["max_blur_run_ns"], "max_blur_run_ns")
            max_blur_occ_ns = _v6_threshold(
                thresholds.maximum_blur_occlusion_ns_risk, "maximum_blur_occlusion_ns_risk"
            )
            if blur_sev is not None:
                level, threshold = blur_sev
                result.append(
                    self._finding(
                        QualityCode.IMAGE_BLUR_OCCLUSION,
                        level,
                        "blur or lens occlusion frame ratio exceeds the profile limit",
                        topic,
                        _optional_state_int(state.get("blur_min"), data.start_ns, "blur"),
                        _optional_state_int(state.get("blur_max"), data.end_ns, "blur"),
                        observed=self._rounded(blur_ratio),
                        threshold=threshold,
                    )
                )
            elif max_blur_occ_ns is not None and max_blur_run_ns > max_blur_occ_ns:
                result.append(
                    self._finding(
                        QualityCode.IMAGE_BLUR_OCCLUSION,
                        FindingSeverity.WARNING,
                        "continuous blur or lens occlusion duration exceeds the profile limit",
                        topic,
                        _optional_state_int(
                            state.get("max_blur_run_start"), data.start_ns, "blur_run"
                        ),
                        _optional_state_int(state.get("max_blur_run_end"), data.end_ns, "blur_run"),
                        observed=max_blur_run_ns,
                        threshold=max_blur_occ_ns,
                    )
                )

        solid_count = _required_state_int(state["solid_count"], "solid_count")
        if solid_count > 0:
            solid_ratio = _required_state_int(state["solid_bg"], "solid_bg") / solid_count
            solid_sev = self._higher_is_worse(
                solid_ratio,
                _v6_threshold(
                    thresholds.maximum_solid_background_frame_ratio_risk,
                    "maximum_solid_background_frame_ratio_risk",
                ),
                thresholds.maximum_solid_background_frame_ratio_reject,
            )
            if solid_sev is not None:
                level, threshold = solid_sev
                result.append(
                    self._finding(
                        QualityCode.SOLID_BACKGROUND_EXCESSIVE,
                        level,
                        "dominant solid-color background frame ratio exceeds the profile limit",
                        topic,
                        _optional_state_int(state.get("solid_bg_min"), data.start_ns, "solid_bg"),
                        _optional_state_int(state.get("solid_bg_max"), data.end_ns, "solid_bg"),
                        observed=self._rounded(solid_ratio),
                        threshold=threshold,
                    )
                )

        motion_count = _required_state_int(state["motion_count"], "motion_count")
        if motion_count > 0:
            max_static_ns = _required_state_int(state["max_static_run_ns"], "max_static_run_ns")
            static_sev = self._higher_is_worse(
                max_static_ns,
                _v6_threshold(
                    thresholds.maximum_static_pause_ns_risk, "maximum_static_pause_ns_risk"
                ),
                thresholds.maximum_static_pause_ns_reject,
            )
            if static_sev is not None:
                level, threshold = static_sev
                result.append(
                    self._finding(
                        QualityCode.STATIC_PAUSE_EXCESSIVE,
                        level,
                        "continuous static pause duration exceeds the profile limit",
                        topic,
                        _optional_state_int(
                            state.get("max_static_run_start"), data.start_ns, "static_run"
                        ),
                        _optional_state_int(
                            state.get("max_static_run_end"), data.end_ns, "static_run"
                        ),
                        observed=max_static_ns,
                        threshold=threshold,
                    )
                )
        return result

    def _persist(self, report: QcReportV1) -> None:
        if self._report_sink is None or self._metadata_sink is None:
            return
        try:
            self._report_sink.put_immutable(report)
        except Exception as error:
            raise QualityPersistenceError(
                "report", "failed to persist immutable QC report"
            ) from error
        try:
            self._metadata_sink.put_summary(QualitySummaryV1.from_report(report))
        except Exception as error:
            raise QualityPersistenceError(
                "metadata", "failed to update QC metadata summary"
            ) from error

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

    def _images(self, data: QualityInputV1, profile: QualityProfileV1) -> list[QcFinding]:
        result: list[QcFinding] = []
        for topic, images in sorted(data.images.items()):
            if not images:
                continue
            thresholds = profile.image_for(topic)
            black_frames = [
                item
                for item in images
                if item.luma_mean is not None and item.luma_mean <= thresholds.black_luma_threshold
            ]
            corrupt_frames = [item for item in images if item.corrupt]
            repeated_pairs = [
                (left, right)
                for left, right in zip(images, images[1:], strict=False)
                if left.fingerprint is not None and left.fingerprint == right.fingerprint
            ]
            black_ratio = len(black_frames) / len(images)
            corrupt_ratio = len(corrupt_frames) / len(images)
            repeated_ratio = len(repeated_pairs) / max(1, len(images) - 1)
            black_severity = self._higher_is_worse(
                black_ratio,
                thresholds.maximum_black_frame_ratio_risk,
                thresholds.maximum_black_frame_ratio_reject,
            )
            if black_severity is not None:
                severity, threshold = black_severity
                start_ns, end_ns = self._affected_range(
                    [item.timestamp_ns for item in black_frames], data.start_ns, data.end_ns
                )
                result.append(
                    self._finding(
                        QualityCode.IMAGE_BLACK,
                        severity,
                        "black or underexposed frame ratio exceeds the profile limit",
                        topic,
                        start_ns,
                        end_ns,
                        observed=self._rounded(black_ratio),
                        threshold=threshold,
                    )
                )
            repeated_severity = self._higher_is_worse(
                repeated_ratio,
                thresholds.maximum_repeated_frame_ratio_risk,
                thresholds.maximum_repeated_frame_ratio_reject,
            )
            if repeated_severity is not None:
                severity, threshold = repeated_severity
                affected = [item.timestamp_ns for pair in repeated_pairs for item in pair]
                start_ns, end_ns = self._affected_range(affected, data.start_ns, data.end_ns)
                result.append(
                    self._finding(
                        QualityCode.IMAGE_REPEATED,
                        severity,
                        "consecutive repeated-frame ratio exceeds the profile limit",
                        topic,
                        start_ns,
                        end_ns,
                        observed=self._rounded(repeated_ratio),
                        threshold=threshold,
                    )
                )
            corrupt_severity = self._higher_is_worse(
                corrupt_ratio,
                thresholds.maximum_corrupt_frame_ratio_risk,
                thresholds.maximum_corrupt_frame_ratio_reject,
            )
            if corrupt_severity is not None:
                severity, threshold = corrupt_severity
                start_ns, end_ns = self._affected_range(
                    [item.timestamp_ns for item in corrupt_frames], data.start_ns, data.end_ns
                )
                result.append(
                    self._finding(
                        QualityCode.IMAGE_CORRUPT,
                        severity,
                        "corrupt image-frame ratio exceeds the profile limit",
                        topic,
                        start_ns,
                        end_ns,
                        observed=self._rounded(corrupt_ratio),
                        threshold=threshold,
                    )
                )
            if (self._engine_version or profile.engine_version) == EXTENDED_QUALITY_ENGINE_VERSION:
                state = _new_image_state()
                for item in images:
                    _accumulate_image_observation(state, item, thresholds)
                result.extend(self._extended_image_findings(topic, state, thresholds, data))
        return result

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
            if (self._engine_version or profile.engine_version) == EXTENDED_QUALITY_ENGINE_VERSION:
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

    @staticmethod
    def _higher_is_worse(
        observed: int | float,
        risk_threshold: int | float | None,
        reject_threshold: int | float | None,
    ) -> tuple[FindingSeverity, int | float] | None:
        if reject_threshold is not None and observed > reject_threshold:
            return FindingSeverity.ERROR, reject_threshold
        if risk_threshold is not None and observed > risk_threshold:
            return FindingSeverity.WARNING, risk_threshold
        return None

    @staticmethod
    def _lower_is_worse(
        observed: int | float,
        risk_threshold: int | float | None,
        reject_threshold: int | float | None,
    ) -> tuple[FindingSeverity, int | float] | None:
        if reject_threshold is not None and observed < reject_threshold:
            return FindingSeverity.ERROR, reject_threshold
        if risk_threshold is not None and observed < risk_threshold:
            return FindingSeverity.WARNING, risk_threshold
        return None

    @staticmethod
    def _percentile(values: Iterable[int], quantile: float) -> int | None:
        ordered = sorted(values)
        if not ordered:
            return None
        index = max(0, math.ceil(quantile * len(ordered)) - 1)
        return ordered[index]

    @staticmethod
    def _status(findings: list[QcFinding]) -> QualityStatus:
        if any(item.severity == FindingSeverity.ERROR for item in findings):
            return QualityStatus.REJECT
        if any(item.severity == FindingSeverity.WARNING for item in findings):
            return QualityStatus.RISK
        return QualityStatus.PASS

    @staticmethod
    def _finding(
        code: QualityCode,
        severity: FindingSeverity,
        message: str,
        topic: str,
        start_ns: int,
        end_ns: int,
        *,
        observed: JsonScalar,
        threshold: JsonScalar,
    ) -> QcFinding:
        return QcFinding(
            code=code,
            severity=severity,
            message=message,
            topic=topic,
            start_ns=start_ns,
            end_ns=end_ns,
            observed=observed,
            threshold=threshold,
        )

    @staticmethod
    def _finding_key(item: QcFinding) -> tuple[str, str, int, int, str, str, str]:
        return (
            item.code.value,
            item.topic,
            item.start_ns,
            item.end_ns,
            item.severity.value,
            str(item.observed),
            str(item.threshold),
        )

    @staticmethod
    def _affected_range(
        timestamps: Iterable[int], default_start_ns: int, default_end_ns: int
    ) -> tuple[int, int]:
        values = tuple(timestamps)
        if not values:
            return default_start_ns, default_end_ns
        return min(values), max(values)

    @staticmethod
    def _rounded(value: float) -> float:
        return round(value, 6)

    @staticmethod
    def _ceil_div(dividend: int, divisor: int) -> int:
        return (dividend + divisor - 1) // divisor


def _frozen_frame_counts(value):
    """Optional exact target-grid counts supplied by a frozen Episode selection.

    Raw ingest keeps duration-based expectations. A committed/selected frame
    grid already establishes its count; nanosecond end rounding must not add a
    phantom frame. This is an internal evaluator input, not a policy threshold.
    """
    if value is None:
        return {}
    result = dict(value)
    if any(
        not isinstance(topic, str) or not topic.strip() or type(count) is not int or count <= 0
        for topic, count in result.items()
    ):
        raise ValueError("frozen expected frame counts require nonempty topics and positive ints")
    return result


def _required_state_int(value: object, name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError(f"quality stream state {name!r} must be an integer")
    return value


def _optional_state_int(value: object, default: int, name: str) -> int:
    if value is None:
        return default
    return _required_state_int(value, name)


def _expand_range(state: dict[str, Any], name: str, timestamp: int) -> None:
    minimum = state.get(f"{name}_min")
    maximum = state.get(f"{name}_max")
    state[f"{name}_min"] = timestamp if minimum is None else min(int(minimum), timestamp)
    state[f"{name}_max"] = timestamp if maximum is None else max(int(maximum), timestamp)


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


def _v6_threshold(value: Any, key: str) -> Any:
    return value if value is not None else V6_DEFAULTS[key]


def _new_image_state() -> dict[str, Any]:
    return {
        "count": 0,
        "black": 0,
        "black_min": None,
        "black_max": None,
        "corrupt": 0,
        "corrupt_min": None,
        "corrupt_max": None,
        "repeated": 0,
        "repeated_min": None,
        "repeated_max": None,
        "last_fingerprint": None,
        "last_timestamp": None,
        "roi_luma_sum": 0.0,
        "roi_luma_count": 0,
        "exposure_count": 0,
        "overexposed": 0,
        "overexposed_min": None,
        "overexposed_max": None,
        "underexposed": 0,
        "underexposed_min": None,
        "underexposed_max": None,
        "blur_count": 0,
        "blur": 0,
        "blur_min": None,
        "blur_max": None,
        "blur_run_start": None,
        "max_blur_run_ns": 0,
        "max_blur_run_start": None,
        "max_blur_run_end": None,
        "solid_count": 0,
        "solid_bg": 0,
        "solid_bg_min": None,
        "solid_bg_max": None,
        "motion_count": 0,
        "static_run_start": None,
        "static_run_last": None,
        "max_static_run_ns": 0,
        "max_static_run_start": None,
        "max_static_run_end": None,
    }


def _accumulate_image_observation(state: dict[str, Any], observation: Any, thresholds: Any) -> None:
    ts = observation.timestamp_ns
    state["count"] = _required_state_int(state["count"], "count") + 1
    if observation.luma_mean is not None and observation.luma_mean <= thresholds.black_luma_threshold:
        state["black"] = _required_state_int(state["black"], "black") + 1
        _expand_range(state, "black", ts)
    if observation.corrupt:
        state["corrupt"] = _required_state_int(state["corrupt"], "corrupt") + 1
        _expand_range(state, "corrupt", ts)
    prior_fingerprint = state["last_fingerprint"]
    prior_timestamp = state["last_timestamp"]
    if observation.fingerprint is not None and observation.fingerprint == prior_fingerprint:
        state["repeated"] = _required_state_int(state["repeated"], "repeated") + 1
        if isinstance(prior_timestamp, int):
            _expand_range(state, "repeated", prior_timestamp)
        _expand_range(state, "repeated", ts)

    roi_luma = getattr(observation, "roi_luma_mean", None)
    if roi_luma is not None:
        state["roi_luma_sum"] += float(roi_luma)
        state["roi_luma_count"] += 1

    over_px_obs = getattr(observation, "overexposed_pixel_ratio", None)
    under_px_obs = getattr(observation, "underexposed_pixel_ratio", None)
    if over_px_obs is not None or under_px_obs is not None or observation.luma_mean is not None:
        state["exposure_count"] += 1
        over_luma = _v6_threshold(thresholds.overexposed_luma_threshold, "overexposed_luma_threshold")
        over_px = _v6_threshold(
            thresholds.overexposed_pixel_ratio_threshold, "overexposed_pixel_ratio_threshold"
        )
        under_luma = _v6_threshold(
            thresholds.underexposed_luma_threshold, "underexposed_luma_threshold"
        )
        under_px = _v6_threshold(
            thresholds.underexposed_pixel_ratio_threshold, "underexposed_pixel_ratio_threshold"
        )
        if (over_px_obs is not None and over_px_obs >= over_px) or (
            observation.luma_mean is not None and observation.luma_mean >= over_luma
        ):
            state["overexposed"] += 1
            _expand_range(state, "overexposed", ts)
        elif (
            observation.luma_mean is None or observation.luma_mean > thresholds.black_luma_threshold
        ) and (
            (under_px_obs is not None and under_px_obs >= under_px)
            or (observation.luma_mean is not None and observation.luma_mean <= under_luma)
        ):
            state["underexposed"] += 1
            _expand_range(state, "underexposed", ts)

    blur_obs = getattr(observation, "blur_score", None)
    if blur_obs is not None:
        state["blur_count"] += 1
        blur_limit = _v6_threshold(thresholds.blur_score_threshold, "blur_score_threshold")
        if blur_obs < blur_limit:
            state["blur"] += 1
            _expand_range(state, "blur", ts)
            if state["blur_run_start"] is None or (
                isinstance(prior_timestamp, int) and ts < prior_timestamp
            ):
                state["blur_run_start"] = ts
            run_ns = ts - int(state["blur_run_start"])
            if run_ns > int(state["max_blur_run_ns"]):
                state["max_blur_run_ns"] = run_ns
                state["max_blur_run_start"] = state["blur_run_start"]
                state["max_blur_run_end"] = ts
        else:
            state["blur_run_start"] = None

    solid_obs = getattr(observation, "solid_color_ratio", None)
    if solid_obs is not None:
        state["solid_count"] += 1
        solid_limit = _v6_threshold(
            thresholds.solid_background_area_threshold, "solid_background_area_threshold"
        )
        if solid_obs >= solid_limit:
            state["solid_bg"] += 1
            _expand_range(state, "solid_bg", ts)

    motion_obs = getattr(observation, "motion_score", None)
    if motion_obs is not None:
        state["motion_count"] += 1
        motion_limit = _v6_threshold(thresholds.static_motion_threshold, "static_motion_threshold")
        if motion_obs <= motion_limit:
            if state["static_run_start"] is None or (
                isinstance(state["static_run_last"], int) and ts < state["static_run_last"]
            ):
                state["static_run_start"] = (
                    prior_timestamp
                    if isinstance(prior_timestamp, int) and prior_timestamp <= ts
                    else ts
                )
            state["static_run_last"] = ts
            run_ns = ts - int(state["static_run_start"])
            if run_ns > int(state["max_static_run_ns"]):
                state["max_static_run_ns"] = run_ns
                state["max_static_run_start"] = state["static_run_start"]
                state["max_static_run_end"] = ts
        else:
            state["static_run_start"] = None
            state["static_run_last"] = None

    state["last_fingerprint"] = observation.fingerprint
    state["last_timestamp"] = ts


_CLOCK_DRIFT_MIN_DURATION_NS = 5_000_000_000
_CLOCK_DRIFT_MIN_T_STAT = 3.5


def _clock_drift_ms_per_min(values: Iterable[int], duration_ns: int) -> float | None:
    if duration_ns < _CLOCK_DRIFT_MIN_DURATION_NS:
        return None
    n = 0
    y0 = 0
    sum_y = 0.0
    sum_iy = 0.0
    sum_yy = 0.0
    for i, value in enumerate(values):
        if n == 0:
            y0 = value
        dy = (value - y0) / 1_000_000.0
        sum_y += dy
        sum_iy += i * dy
        sum_yy += dy * dy
        n += 1
    if n < 10:
        return None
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
