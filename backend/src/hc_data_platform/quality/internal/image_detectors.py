"""Image metric accumulators and visual quality checks for QualityEngine."""

from __future__ import annotations

from typing import Any

from ..boundaries import EXTENDED_QUALITY_ENGINE_VERSION
from ..models import (
    V6_DEFAULTS,
    FindingSeverity,
    QcFinding,
    QualityCode,
    QualityInputV1,
    QualityProfileV1,
)


class _ImageQualityMixin:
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

