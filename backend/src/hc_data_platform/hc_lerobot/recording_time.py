"""Integer ROS epoch grid shared by simultaneous online and offline recordings."""

from bisect import bisect_left, bisect_right

from hc_data_platform.data_formats.baselines import (
    CAMERA_CACHE_LIMIT_NS,
    CAMERA_MAX_AGE_NS,
    NANOSECONDS_PER_SECOND,
)
from hc_data_platform.data_formats.baselines import (
    JOINT_MAX_AGE_NS as JOINT_MAX_AGE_NS,
)

LEROBOT_RECORD_REPLAY_V1 = "lerobot-record-replay/1"
LEROBOT_RECORD_REPLAY = "lerobot-record-replay/2"
LEROBOT_RECORD_REPLAY_V3 = "lerobot-record-replay/3"
DEFAULT_TRAINING_ALIGNMENT = LEROBOT_RECORD_REPLAY_V3
PHYSICAL_REPLAY_VERSIONS = frozenset((LEROBOT_RECORD_REPLAY, LEROBOT_RECORD_REPLAY_V3))
REPLAY_VERSIONS = frozenset((LEROBOT_RECORD_REPLAY_V1, LEROBOT_RECORD_REPLAY, LEROBOT_RECORD_REPLAY_V3))
SOURCE_TIMING_FEATURES = ("observation.source_time", "observation.source_available",
                      "observation.source_valid", "observation.source_age", "observation.recording_time")
NSEC = NANOSECONDS_PER_SECOND


def causal_index(samples, stamp, max_age_ns=None, *, key=None):
    """Index of the latest source at or before stamp, optionally expiring stale samples."""
    index = bisect_right(samples, stamp, key=key) - 1
    if index < 0:
        return None
    if max_age_ns is not None:
        source_ns = key(samples[index]) if key else samples[index]
        if stamp - source_ns > max_age_ns:
            return None
    return index


def nearest_index(samples, stamp, max_error_ns=None, *, key=None):
    """Index of the sample closest to stamp (tie-breaking earlier), bounded by max_error_ns."""
    if not samples:
        return None
    pos = bisect_left(samples, stamp, key=key)
    candidates = [i for i in (pos - 1, pos) if 0 <= i < len(samples)]
    def _val(i):
        return key(samples[i]) if key else samples[i]
    best = min(candidates, key=lambda i: (abs(_val(i) - stamp), _val(i)))
    if max_error_ns is not None and abs(_val(best) - stamp) > max_error_ns:
        return None
    return best


class ReplayGrid:
    def __init__(self, start, end, fps, version):
        self.start, self.fps = start, fps
        # No configured FPS <= 240 produces an exact half-nanosecond tie.
        self.rounding = fps // 2 if version in PHYSICAL_REPLAY_VERSIONS else 0
        self.count = ((end - start + 1) * fps - 1 - self.rounding) // NSEC + 1

    def __len__(self):
        return self.count

    def __getitem__(self, index):
        if index < 0 or index >= self.count:
            raise IndexError(index)
        return self.start + (index * NSEC + self.rounding) // self.fps


def replay_grid(first_required_arrivals, last_relevant_arrival, fps, training_alignment=LEROBOT_RECORD_REPLAY):
    """LeRobot's nominal dataset clock, anchored at the first complete cached observation."""
    first = max(first_required_arrivals)
    if fps <= 0 or last_relevant_arrival < first:
        raise ValueError("MCAP_REPLAY_INVALID_WINDOW")
    # Include a tick exactly at the end even when the rational period is fractional.
    return ReplayGrid(first, last_relevant_arrival, fps, training_alignment)


def source_aligned_grid(first_required_sources, last_required_sources, fps, *, anchor_sources=None):
    """Uniform CFR grid over the common active source window, phase-locked to primary camera exposure."""
    window_start = max(first_required_sources)
    window_end = min(last_required_sources)
    if fps <= 0 or window_end < window_start:
        raise ValueError("MCAP_REPLAY_INVALID_WINDOW")
    start = window_start
    if anchor_sources:
        pos = bisect_left(anchor_sources, window_start)
        if pos < len(anchor_sources) and anchor_sources[pos] <= window_end:
            start = anchor_sources[pos]
    return ReplayGrid(start, window_end, fps, LEROBOT_RECORD_REPLAY_V3)


def replay_camera_timing(target, arrival, source, clock, policy):
    age = target - source if source is not None else None
    cache_age = target - arrival if arrival is not None else None
    timing = dict(target_time_ns=target, arrival_time_ns=arrival, source_timestamp_ns=source,
                  source_clock=clock, age_ns=age, cache_age_ns=cache_age,
                  limit_ns=CAMERA_MAX_AGE_NS, cache_limit_ns=CAMERA_CACHE_LIMIT_NS)
    cache_reasons, source_reasons = [], []
    if policy == "source-time-nearest/1":
        if arrival is None:
            cache_reasons.append("camera_cache_unavailable")
    elif cache_age is None or not 0 <= cache_age <= CAMERA_CACHE_LIMIT_NS:
        cache_reasons.append("camera_cache_unavailable" if arrival is None else "camera_cache_expired")
    if clock == "ros_header_clock_mismatch":
        source_reasons.append("image_source_clock_mismatch")
    if age is None or abs(age) > CAMERA_MAX_AGE_NS:
        source_reasons.append("image_source_missing" if source is None else "image_source_time_error")
    hard = cache_reasons + source_reasons if policy in {"source-age-strict/1", "source-time-nearest/1"} else cache_reasons
    failure = {**timing, "reasons": hard} if hard else None
    diagnostic = {**timing, "reasons": source_reasons} if source_reasons else None
    return timing, failure, diagnostic


def epoch_grid(start_ns, end_ns, fps):
    """Yield epoch-aligned sample times inside the closed capture window."""
    if fps <= 0:
        raise ValueError('recording fps must be positive')
    half = fps // 2
    first_index = -((half - start_ns * fps) // NSEC)
    last_index = ((end_ns + 1) * fps - half - 1) // NSEC
    for index in range(first_index, last_index + 1):
        yield (index * NSEC + half) // fps
