"""Pure HC recorder stream sampling and clock-projection helpers."""

from __future__ import annotations

import bisect
import math
import re
from functools import lru_cache
from types import SimpleNamespace
from typing import Any

from ..recording_time import CAMERA_MAX_AGE_NS, JOINT_MAX_AGE_NS, epoch_grid

X1_BODY_JOINTS = tuple(f'Joint{i}_{side}' for side in ('R', 'L') for i in range(1, 8)) + (
    'leg_1', 'leg_2', 'zhi',
)

def camera_feature(topic):
    return 'observation.images.' + re.sub(r'[^a-zA-Z0-9_]', '_', topic.strip('/').removesuffix('/compressed'))


@lru_cache(maxsize=256)
def _joint_indices(source: tuple[str, ...], target: tuple[str, ...]) -> tuple[int, ...]:
    by_name = {name: idx for idx, name in enumerate(source)}
    if len(by_name) != len(source):
        raise ValueError("JointState names/positions malformed")
    return tuple(by_name.get(name, -1) for name in target)


def joint_vector(message: Any, names: list[str]) -> list[float]:
    if len(message.name) != len(message.position):
        raise ValueError("JointState names/positions malformed")
    indices = _joint_indices(tuple(message.name), tuple(names))
    if -1 in indices:
        raise ValueError("JointState changed its joint set")
    result = [float(message.position[i]) for i in indices]
    if not all(math.isfinite(value) for value in result):
        raise ValueError("JointState contains non-finite positions")
    return result


def _recording_body(info):
    recording = info.get('recording')
    if not recording or 'body' not in recording:
        return None
    if recording.get('schema') != 'hc-servoj-recording/v1':
        raise ValueError('Unsupported recorded ServoJ data contract')
    body = recording['body']
    model, public, units = (body.get(k, []) for k in ('model_names', 'joint_names', 'units'))
    if (not model or len(model) != len(public) or len(model) != len(units)
            or len(set(model)) != len(model) or len(set(public)) != len(public)
            or any(not isinstance(n, str) or not n for n in (*model, *public))
            or any(u not in ('rad', 'm') for u in units)):
        raise ValueError('Recorded ServoJ body names and units do not form a one-to-one mapping')
    return recording


class _PublishedBody:
    """Translate recorded public command snapshots into the frozen model-name layout."""
    def __init__(self, info):
        body = info['recording']['body']
        joints = {j['public_name']: j for j in info['joints']}
        self.mapping = {}
        self.layouts = {}
        for name, model in zip(body['joint_names'], body['model_names']):
            j = joints[name]
            if j['model_name'] != model:
                raise ValueError(f'{name}: inconsistent captured public/model mapping')
            self.mapping[name] = model, j['scale'], j['offset']

    def select(self, message):
        names = tuple(message.name)
        if len(names) != len(message.position):
            raise ValueError('Malformed recorded commanded JointState')
        if names not in self.layouts:
            if len(set(names)) != len(names):
                raise ValueError('Duplicate recorded commanded JointState axis')
            entries = [(i, *self.mapping[n]) for i, n in enumerate(names) if n in self.mapping]
            self.layouts[names] = (tuple(m for _, m, _, _ in entries), entries,
                                   len(entries) == len(names) and all(s == 1 and b == 0 for _, _, s, b in entries))
        model, entries, direct = self.layouts[names]
        if not model:
            return None
        positions = message.position if direct else [s*message.position[i]+b for i, _, s, b in entries]
        return SimpleNamespace(name=model, position=positions)


def _check_x1_units(feature, declaration, action_sources):
    units = declaration.get('units')
    if not units:
        return
    names = declaration['names']
    if len(units) != len(names):
        raise ValueError(f'{feature}: joint names and units have different lengths')
    known = dict.fromkeys(X1_BODY_JOINTS, 'rad')
    if feature == 'action':
        for source in action_sources:
            known.update(zip(source['names'], source['units']))
    aliases = {'radian': 'rad', 'radians': 'rad', 'meter': 'm', 'meters': 'm',
               'metre': 'm', 'metres': 'm', '1': 'unitless', 'dimensionless': 'unitless'}
    for name, unit in zip(names, units):
        if name in known and aliases.get(unit, unit) != known[name]:
            raise ValueError(f'{feature}.{name}: X1 source uses {known[name]}, frozen schema declares {unit}')


def _project_joint_stream(samples, names, correction, axis_times=None):
    target = tuple(names)
    held = [0.0] * len(target)
    last_observed = [-1] * len(target) if axis_times is not None else None
    last_sent = [-1] * len(target)
    values, validity = [], []
    for stamp, message in samples:
        if len(message.name) != len(message.position):
            raise ValueError("JointState names/positions malformed")
        indices = _joint_indices(tuple(message.name), target)
        present = [False] * len(target)
        for i, index in enumerate(indices):
            if index < 0:
                continue
            position = message.position[index]
            if math.isnan(position):
                # An explicit inactive axis revokes a preceding correction command.
                last_sent[i] = -1
                continue
            if not math.isfinite(position):
                raise ValueError("JointState contains infinite positions")
            held[i] = position
            present[i] = True
            if last_observed is not None:
                last_observed[i] = stamp
            if correction:
                last_sent[i] = stamp
        if axis_times is not None:
            axis_times.append((stamp, last_observed.copy()))
        values.append((stamp, held.copy()))
        validity.append((stamp, last_sent.copy() if correction else present))
    return values, validity


def first_logical_grid(grips, axis_times, presence, body_names, cameras, streams, grid):
    """Locate the first usable grid tick. Later source gaps stay on the timeline."""
    missing = []
    first_sources = {}
    for role in ('observation.state', 'action'):
        samples = axis_times[role]
        last = samples[-1][1] if samples else [-1] * len(body_names)
        absent = [name for name, stamp in zip(body_names, last, strict=True) if stamp < 0]
        if absent:
            missing.append(f"{role}: {', '.join(absent)}")
        else:
            first_sources[role] = next(stamp for stamp, times in samples if all(t >= 0 for t in times))
    for (role, name), history in grips.timeline.items():
        label = f'{name}.{"state" if role == "observation.state" else "action"}'
        first = next((stamp for stamp, (_, _, active) in history if active), None)
        if first is None:
            missing.append(f'{grips.logical_topic}: {label}')
        else:
            first_sources[label] = first
    for key, topic in cameras.items():
        history = streams.get(key)
        if not history:
            missing.append(f'{key} ({topic})')
        else:
            first_sources[key] = history[0][0]
    if missing:
        raise ValueError('Missing required MCAP sources: ' + '; '.join(missing))

    ready = max(first_sources.values())
    for stamp in grid:
        if stamp < ready:
            continue
        # Every selected numeric field must be present and fresh on this first
        # grid. Any preceding real camera image is usable regardless of age.
        if not all((sample := latest_sample(samples, stamp, LOGICAL_MAX_AGE_NS)) and all(sample[1])
                   for samples in presence):
            continue
        if grips.logical_ready(stamp, LOGICAL_MAX_AGE_NS):
            return stamp, first_sources
    raise ValueError('No initial grid with available cameras and complete body/hand state and action '
                     'within 30 ms before the end of this MCAP')


def latest_sample(samples: list[tuple[int, Any]], stamp: int, max_age_ns: int | None):
    index = bisect.bisect_right(samples, stamp, key=lambda sample: sample[0]) - 1
    if index < 0 or (max_age_ns is not None and stamp - samples[index][0] > max_age_ns):
        return None
    return samples[index]


# A header stamp may trail its MCAP receive time by queueing/transport delay,
# but must not lead it by more than clock jitter.
LOGICAL_MAX_AGE_NS = 30_000_000
HEADER_CLOCK_MAX_LAG_NS = 2_000_000_000
HEADER_CLOCK_MAX_LEAD_NS = 20_000_000


def header_stamp_ns(message: Any) -> int | None:
    stamp = getattr(getattr(message, 'header', None), 'stamp', None)
    if stamp is None:
        return None
    return int(stamp.sec) * 1_000_000_000 + int(stamp.nanosec) or None


def apply_source_clock(samples: list[tuple[int, Any]], headers: list[int | None], *, live=False):
    """Re-time one stream on its sensor header clock, or keep MCAP log_time.

    Receive time carries each subscriber's queueing jitter (tens of ms on X1),
    which misaligns color frames with joint states. The header clock is used for
    a whole stream only if every message has a stamp consistent with its receive
    time, so one stream never mixes clocks.
    """
    if live and samples and len(headers) == len(samples):
        # A running collector cannot retroactively switch an entire stream
        # to arrival time when just one input has a bad header.
        result = []
        fallback = 0
        for (received, value), header in zip(samples, headers):
            valid = header is not None and -HEADER_CLOCK_MAX_LEAD_NS <= received - header <= HEADER_CLOCK_MAX_LAG_NS
            fallback += not valid
            result.append((header if valid else received, value))
        # Python's stable sort preserves input order for equal source stamps.
        result.sort(key=lambda item: item[0])
        clock = 'log_time' if fallback == len(samples) else ('mixed' if fallback else 'header')
        return clock, result
    if not samples or len(headers) != len(samples) or any(
            header is None or not -HEADER_CLOCK_MAX_LEAD_NS <= log_time - header <= HEADER_CLOCK_MAX_LAG_NS
            for (log_time, _), header in zip(samples, headers)):
        return 'log_time', samples
    retimed = [(header, value) for (_, value), header in zip(samples, headers)]
    retimed.sort(key=lambda sample: sample[0])
    if any(b[0] <= a[0] for a, b in zip(retimed, retimed[1:])):
        # Repeated stamps are republished/merged messages, not distinct samples.
        return 'log_time', samples
    return 'header', retimed


def required_stream(key: str) -> bool:
    return key in ('observation.state', 'action') or key.startswith('observation.images.')


def sample_max_age(key: str, camera_max_age_ns: int = CAMERA_MAX_AGE_NS) -> int:
    return camera_max_age_ns if key.startswith('observation.images.') else JOINT_MAX_AGE_NS


def synchronized_episodes(streams: dict[str, list], fps: int, audit: dict | None = None,
                          time_range: tuple[int, int] | None = None, max_ages: dict | None = None,
                          *, use_epoch_grid: bool = False, first_grid_ns=None):
    """One recording, one episode: retain every grid point, with causal values.

    Missing and stale values are represented by validity/availability/age fields
    in the manifest. Never borrow future samples or delete time to close a gap.
    """
    required = {key: samples for key, samples in streams.items() if required_stream(key)}
    if not required or any(not samples for key, samples in required.items()
                           if not (use_epoch_grid and key == 'action')):
        raise ValueError('No required state/action/camera samples')
    nonempty = [samples for samples in streams.values() if samples]
    start, end = time_range or (min(samples[0][0] for samples in nonempty),
                                max(samples[-1][0] for samples in nonempty))
    if end < start:
        raise ValueError('Invalid recording time range')
    if audit is not None:
        audit.update({'required_keys': list(required), 'grid_start_log_time_ns': start,
                      'grid_end_log_time_ns': end, 'candidate_frames': 0,
                      'retained_frames': 0, 'rejected_frames': 0, 'rejected_by_stream': {},
                      'invalid_frames': 0, 'invalid_required_frames': 0, 'invalid_by_stream': {}})
    def grid_rows():
        ticks = (epoch_grid(start, end, fps) if use_epoch_grid else
                 (start + round(i * 1_000_000_000 / fps)
                  for i in range((end - start) * fps // 1_000_000_000 + 1)))
        # Samples are already sorted on their selected clock. Only move indices
        # forward; each grid row references the existing joint/image sample.
        indices = dict.fromkeys(streams, -1)
        for stamp in ticks:
            if first_grid_ns is not None and stamp < first_grid_ns:
                if audit is not None:
                    audit['candidate_frames'] += 1
                    audit['startup_skipped_frames'] += 1
                continue
            selected = {}
            for key, samples in streams.items():
                i = indices[key]
                while i + 1 < len(samples) and samples[i + 1][0] <= stamp:
                    i += 1
                indices[key] = i
                selected[key] = samples[i] if i >= 0 else None
            invalid = [key for key, sample in selected.items()
                       if sample is None or stamp - sample[0] > (max_ages or {}).get(key, sample_max_age(key))]
            if audit is not None:
                audit['candidate_frames'] += 1
                audit['retained_frames'] += 1
                audit['invalid_frames'] += bool(invalid)
                audit['invalid_required_frames'] += any(key in required for key in invalid)
                for key in invalid:
                    audit['invalid_by_stream'][key] = audit['invalid_by_stream'].get(key, 0) + 1
            yield stamp, selected

    yield grid_rows() if use_epoch_grid else list(grid_rows())


def preserved_episode(streams, fps, audit, *, camera_max_age_ns=CAMERA_MAX_AGE_NS):
    """Shared plans preserve source state timestamps/count; never synthesize frames."""
    from ..capture_plan import UploadError
    timeline = streams['observation.state']
    stamps = [sample[0] for sample in timeline]
    if any(b <= a for a, b in zip(stamps, stamps[1:])):
        raise UploadError('CAPTURE_STRUCTURE_MISMATCH', '状态时间戳不是严格递增')
    if len(stamps) > 1:
        actual_hz = (len(stamps) - 1) * 1e9 / (stamps[-1] - stamps[0])
        audit['source_frequency_hz'] = actual_hz
    rows = []
    for stamp, _ in timeline:
        selected = {
            key: latest_sample(samples, stamp, sample_max_age(key, camera_max_age_ns))
            for key, samples in streams.items()
        }
        missing = [key for key, value in selected.items()
                   if value is None and (streams[key] or required_stream(key))]
        if missing:
            raise UploadError('CAPTURE_SOURCE_GAPS_UNSUPPORTED', '当前 LeRobot 导出无法无损表达这些字段的帧内缺失：' + ', '.join(missing) + '；原始 MCAP 已保留')
        rows.append((stamp, selected))
    audit.update(candidate_frames=len(rows), retained_frames=len(rows), rejected_frames=0,
                 invalid_frames=0, invalid_required_frames=0, invalid_by_stream={},
                 frequency_policy='PRESERVE', timeline='original_state_log_time')
    return [rows]
