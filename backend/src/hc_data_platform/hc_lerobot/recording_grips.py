"""Project optional binary hands from independent measured and commanded MCAP sources."""
import re
from bisect import bisect_right

from .binary_grip import BinaryGrip

SIDES = ('left', 'right')
HAND_COMMANDS = {f'/action/{side}_hand/joint_states': side for side in SIDES}


def hand_selection(value):
    if value is True or value == 'both':
        return SIDES
    if value is False or value is None or value == 'none':
        return ()
    if isinstance(value, (list, tuple)):
        groups = {str(item).removesuffix('_hand') for item in value}
        if groups <= set(SIDES) and len(groups) == len(value):
            return tuple(side for side in SIDES if side in groups)
    if value in SIDES:
        return (value,)
    raise ValueError('record_hands must be none, left, right or both')


def logical_hand_selection(value):
    if value is True or value == 'both':
        return SIDES
    if value is False or value is None or value == 'none':
        return ()
    items = value.split(',') if isinstance(value, str) else value
    if not isinstance(items, (list, tuple)):
        raise ValueError('record_hands must select configured hand groups')
    sides = []
    for item in items:
        if not isinstance(item, str):
            raise ValueError('Invalid recording hand group')
        group = item.strip()
        if group not in SIDES and not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*_hand', group):
            raise ValueError(f'Invalid recording hand group: {group!r}')
        side = group.removesuffix('_hand')
        if side in sides:
            raise ValueError(f'Duplicate recording hand group: {group!r}')
        sides.append(side)
    if set(sides) <= set(SIDES):
        return tuple(side for side in SIDES if side in sides)
    return tuple(sides)


def logical_grip_groups(info):
    return {group_name: group['joint_names'][0]
            for group_name, group in info.get('groups', {}).items()
            if group.get('command_semantics') == 'binary_grasp'}


class GripTrack:
    def __init__(self, topic, *, bit=None, calibration=None, marker=False, logical=False):
        self.topic, self.bit = topic, bit
        self.calibration, self.marker = calibration, marker
        self.logical = logical
        self.samples, self.headers = [], []

    def observe(self, message, log_ns, header_ns):
        names, positions = message.name, message.position
        if self.logical:
            # The logical sample belongs to its ROS control tick, even after receive backlog.
            if header_ns is None or header_ns <= 0 or header_ns - log_ns > 20_000_000:
                return
            if len(names) == len(positions) and names.count(self.bit) == 1:
                value = positions[names.index(self.bit)]
                bit = float(value) if value in (0., 1.) else None
            else:
                bit = None
            self.samples.append((header_ns, bit))
            return
        if self.bit:
            if self.bit not in names or len(names) != len(positions):
                return
            value = positions[names.index(self.bit)]
            bit = float(value) if value in (0., 1.) else None
        else:
            # Shared publishers can carry the opposite hand, or only the arms.
            if not any(n in names for n in self.calibration.command_names):
                return
            bit = self.calibration.decode(names, positions, use_marker=self.marker)
        self.samples.append((log_ns, bit))
        self.headers.append(header_ns)


class RecordingGrips:
    def __init__(self, sides, info, profile, *, logical_topic=None):
        self.logical_topic = logical_topic
        groups = logical_grip_groups(info) if logical_topic else {}
        self.names = [groups[side+'_hand'] if logical_topic else side+'_grip' for side in sides]
        self.candidates = {}
        self.by_topic = {}
        for side, name in zip(sides, self.names, strict=True):
            group = info.get('groups', {}).get(side+'_hand', {})
            cal = group.get('grip_calibration')
            calibration = BinaryGrip.from_description(name, cal) if cal and not logical_topic else None
            if not logical_topic and calibration is None and profile != 'x1':
                raise ValueError(f'{name}: recording has no verified hand calibration')
            for kind in ('observation.state', 'action'):
                state = kind == 'observation.state'
                tracks = []
                if logical_topic:
                    field = name + ('.state' if state else '.action')
                    tracks.append(GripTrack(logical_topic, bit=field, logical=True))
                elif calibration:
                    public = (group.get('joint_states') if state else group.get('commanded_joint_states'))
                    if public:
                        tracks.append(GripTrack(public, bit=name))
                    topic = group['native_state_topic' if state else 'native_command_topic']
                    tracks.append(GripTrack(topic, calibration=calibration, marker=not state))
                elif not state:
                    # The historical X1 dedicated hand command carried a binary marker.
                    # The same name on the main arm command is a simulated angle.
                    tracks.append(GripTrack(f'/action/{side}_hand/joint_states', bit=side[0].upper()+'_ban'))
                self.candidates[kind, name] = tracks
                for track in tracks:
                    self.by_topic.setdefault(track.topic, []).append(track)

    def finish(self, clock):
        self.timeline, self.sources = {}, {}
        for (kind, name), candidates in self.candidates.items():
            track = next((t for t in candidates if t.logical or any(v is not None for _, v in t.samples)), None)
            self.sources.setdefault(kind, {})[name] = track.topic if track else None
            samples = self.timeline[kind, name] = []
            if track:
                if track.logical:
                    retimed = sorted(track.samples, key=lambda sample: sample[0])
                else:
                    _, retimed = clock(track.samples, track.headers)
                last, value = -1, 0.
                for stamp, bit in retimed:
                    if bit is not None:
                        last, value = stamp, bit
                    samples.append((stamp, (value, last, bit is not None)))

    def logical_ready(self, stamp, max_age_ns):
        for history in self.timeline.values():
            i = bisect_right(history, stamp, key=lambda sample: sample[0]) - 1
            if i < 0:
                return False
            _, last, active = history[i][1]
            if not active or stamp - last > max_age_ns:
                return False
        return True

    def append(self, row, stamp, max_age_ns):
        for kind, mask, times in (('observation.state', 'state_valid', 'observation.state_time_ns'),
                                  ('action', 'action_valid', 'action.source_time_ns')):
            values, validity, stamps = [], [], []
            for name in self.names:
                samples = self.timeline[kind, name]
                idx = bisect_right(samples, stamp, key=lambda sample: sample[0]) - 1
                value, last, active = samples[idx][1] if idx >= 0 else (0., -1, False)
                valid = active and 0 <= stamp-last <= max_age_ns
                values.append(value if valid or not self.logical_topic else None)
                validity.append(valid)
                stamps.append(last)
            row['values'][kind] = row['values'][kind] + values
            row[mask] = row[mask] + validity
            row[times] = row[times] + stamps
