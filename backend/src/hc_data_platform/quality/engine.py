"""Deterministic rule engine for timing, visual and robot-data quality."""

from __future__ import annotations

import hashlib
import math
import sqlite3
import tempfile
from collections.abc import Iterable, Mapping
from pathlib import Path

from .boundaries import (
    BOUNDARY_ENGINE_VERSIONS,
    ENHANCED_BOUNDARY_QUALITY_ENGINE_VERSION,
    EXTENDED_QUALITY_ENGINE_VERSION,
    active_topic_timing,
)
from .evidence import QcEvaluation
from .internal.image_detectors import (
    _accumulate_image_observation,
    _expand_range,
    _ImageQualityMixin,
    _new_image_state,
)
from .internal.policy import LEGACY_QUALITY_ENGINE_VERSION, approved_risk_findings
from .internal.stream_detectors import _StreamQualityMixin
from .models import (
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
)
from .ports import MetadataSink, QualityPersistenceError, ReportSink


class QualityEngine(_ImageQualityMixin, _StreamQualityMixin):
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

