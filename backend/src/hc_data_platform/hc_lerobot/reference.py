"""HC recorder sampling contract, ported from middleware/core/lerobot_export.py.
Keep selection, clock fallback, joint layout and validity compatible with the device exporter.
Only the message decoder and RGB staging use platform libraries.
"""
from __future__ import annotations
import bisect
import json
import math
import re
from pathlib import Path
from typing import Any
from types import SimpleNamespace
from .inputs import Progress, decode_rgb, save_rgb, lerobot_snapshot, read_event, read_recording_metadata

from functools import lru_cache

from .recording_grips import (
    HAND_COMMANDS, SIDES, RecordingGrips, hand_selection, logical_grip_groups, logical_hand_selection,
)
from .recording_time import CAMERA_MAX_AGE_NS, JOINT_MAX_AGE_NS, epoch_grid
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
    from .capture_plan import UploadError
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


def prepare_mcap(source: Path, staging: Path, fps: int, task: str, robot_type: str,
                 progress: Progress | None = None, action_sources: list | None = None,
                 record_hands=None, *, logical_grip_targets: bool = True,
                 camera_max_age_ns: int = CAMERA_MAX_AGE_NS) -> Path:
    from mcap.reader import make_reader
    from mcap_ros2.decoder import DecoderFactory
    from .action_origins import ActionOriginIndex, append_origin_range
    from .action_origins import PROVENANCE_TOPIC
    metadata = read_recording_metadata(source)
    primary = None
    if metadata.get('capture_snapshot'):
        from .capture_plan import validate_snapshot
        primary = validate_snapshot(json.loads(metadata['capture_snapshot']), recording_id=metadata.get('recording_id'))
    snapshot = lerobot_snapshot(metadata)
    if snapshot:
        from .capture_plan import validate_snapshot
        expected_id = metadata.get('recording_id')
        if metadata.get('capture_snapshots'):
            expected_id += '-lerobot'
        validate_snapshot(snapshot, source_format='LEROBOT_V3', recording_id=expected_id)

    from .motion_capture_projection import MOTION_CAPTURE_KEY, MOTION_CAPTURE_VERSION, projection_for_capture
    motion_task = projection_for_capture(metadata, primary, snapshot)

    progress = progress or Progress()
    progress.update("读取 MCAP", 0, force=True)
    action_sources = [] if motion_task else (action_sources or [])
    action_map = {item["topic"]: item for item in action_sources}
    extra_keys = {topic: "action.source." + str(index) for index, topic in enumerate(action_map)}
    joint_keys = {'/observation/joint_states': 'observation.state', '/action/joint_states': 'action', **extra_keys}
    max_ages = {extra_keys[topic]: int(item["max_age_sec"]*1e9) for topic, item in action_map.items()}
    streams: dict[str, list] = {}
    names = None
    dimensions = {}
    source_topics = {}
    source_frame_ids = {}
    decoders = DecoderFactory()
    numeric_names = {}
    numeric_topics = {
        '/observation/left_arm/ee_pose': 'observation.left_arm.ee_pose',
        '/observation/right_arm/ee_pose': 'observation.right_arm.ee_pose',
        '/observation/headset/pose': 'observation.headset.pose',
        '/observation/base/pose': 'observation.base.pose',
        '/action/left_arm/ee_pose': 'action.left_arm.ee_pose',
        '/action/right_arm/ee_pose': 'action.right_arm.ee_pose',
        '/action/base/velocity': 'action.base.velocity',
    }
    raw_cameras = {}
    correction = None
    session = None
    session_sidecar = source.with_suffix('.session.json')
    if session_sidecar.is_file():
        session = json.loads(session_sidecar.read_text())
    sidecar = source.with_suffix('.correction.json')
    if sidecar.is_file():
        correction = json.loads(sidecar.read_text())
    profile = metadata.get('profile_id') or metadata.get('robot_name') or robot_type
    ordinary = not (motion_task or snapshot or session or correction or metadata.get('capture_mode'))
    if motion_task:
        joint_keys.pop('/action/joint_states', None)
        joint_keys.update({motion_task.state_topic: 'observation.state', motion_task.action_topic: 'action',
                           motion_task.grip_topic: 'motion_grips'})
    robot_info = json.loads(metadata.get('robot_api_info') or '{}') if ordinary else {}
    live_recording = _recording_body(robot_info)
    if live_recording:
        profile = robot_info.get('profile_id') or profile
    ordinary_x1 = profile == 'x1' and ordinary
    logical_topic = (robot_info.get('endpoints', {}).get('grip_targets')
                     if logical_grip_targets and live_recording else None)
    mapped_hands = {HAND_COMMANDS[t] for t in action_map if t in HAND_COMMANDS}
    if logical_topic:
        groups = logical_grip_groups(robot_info)
        requested_hands = logical_hand_selection(record_hands)
        if record_hands is None:
            sides = tuple(g.removesuffix('_hand') for g in live_recording.get('hands', groups)
                          if g in groups)
        else:
            sides = requested_hands
            unknown = [side + '_hand' for side in sides if side + '_hand' not in groups]
            if unknown:
                raise ValueError(f'Requested recording hand groups are not configured: {unknown}')
    else:
        requested_hands = hand_selection(record_hands)
        sides = (requested_hands if record_hands is not None else
                 tuple(side for side in SIDES if side in mapped_hands))
    grips = (RecordingGrips(sides, robot_info, profile, logical_topic=logical_topic)
             if sides and ordinary and (live_recording or ordinary_x1) else None)
    if requested_hands and ordinary and grips is None:
        raise ValueError('This recording has no verified hand calibration')
    public_body = _PublishedBody(robot_info) if live_recording else None
    public_command_topic = robot_info.get('endpoints', {}).get('commanded_joint_states')
    if live_recording and public_command_topic:
        joint_keys[public_command_topic] = 'public_command'
    published_topic = '/internal/recording/published_action'
    if live_recording and ordinary_x1:
        joint_keys[published_topic] = 'published'

    origin_index = ActionOriginIndex() if ordinary_x1 else None
    first_observations = {}
    header_stamps: dict[str, list[int | None]] = {}
    source_clocks: dict[str, str] = {}
    deferred_image_topics = {}
    recording_start = recording_end = None
    with source.open('rb') as handle:
        reader = make_reader(handle, validate_crcs=True)
        # Prefer compressed over raw when both versions of a camera are recorded.
        summary = reader.get_summary()
        topics = {channel.topic for channel in summary.channels.values()} if summary else set()
        message_total = summary.statistics.message_count if summary and summary.statistics else 0
        # Modern X1 files may carry both training labels and a byte-identical copy
        # of the target actually published. Decode the command once on that path.
        intervention_topics = {'/events/control/intervention', '/events/recording/sample_provenance'}
        defer_compressed = live_recording is not None and summary and not intervention_topics.intersection(topics)
        if ('published' in joint_keys.values() and published_topic in topics
                and not intervention_topics.intersection(topics)):
            joint_keys.pop('/action/joint_states')
        for message_index, (schema, channel, message) in enumerate(reader.iter_messages(log_time_order=True), 1):
            if recording_start is None:
                recording_start = message.log_time
            recording_end = message.log_time
            progress.update('读取 MCAP', 25 * message_index / max(1, message_total) if message_total else 0,
                            message_index, message_total, '条消息')
            topic = channel.topic
            if topic == PROVENANCE_TOPIC and origin_index is not None:
                origin_index.add_event(message.log_time, message.data, channel.message_encoding, schema.name if schema else '')
                continue
            if topic in ('/events/control/intervention', '/events/recording/sample_provenance'):
                event = read_event(message.data, channel.message_encoding, schema.name if schema else '')
                if event.get('kind') == 'session_close' and event.get('capture_mode') == 'full_session':
                    session = session or event
                elif event.get('kind') == 'manual_close' and event.get('capture_mode') != 'full_session':
                    correction = correction or event
                elif event.get('role') == 'initial_observation':
                    first_observations[event['topic']] = event
            if channel.message_encoding != 'cdr' or schema is None:
                continue
            kind = schema.name
            joint_key = joint_keys.get(topic)
            is_camera = kind in ('sensor_msgs/msg/Image', 'sensor_msgs/msg/CompressedImage') and 'depth' not in topic.lower()
            numeric_key = numeric_topics.get(topic)
            hand_tracks = grips.by_topic.get(topic, ()) if grips and kind == 'sensor_msgs/msg/JointState' else ()
            if joint_key is None and not is_camera and numeric_key is None and not hand_tracks:
                continue
            if is_camera and topic + '/compressed' in topics:
                continue
            if is_camera and defer_compressed and kind == 'sensor_msgs/msg/CompressedImage':
                from .recording_images import compressed_fields, rgb_shape
                key = camera_feature(topic)
                if key in source_topics and source_topics[key] != topic:
                    raise ValueError(f'Camera feature name collision: {topic}')
                frame_id, stamp, payload = compressed_fields(message.data)
                shape = rgb_shape(payload)
                if key not in dimensions:
                    (staging / key).mkdir(exist_ok=True)
                elif dimensions[key] != shape:
                    raise ValueError(f'Camera resolution changed: {topic}')
                if topic in source_frame_ids and source_frame_ids[topic] != frame_id:
                    raise ValueError(f'Reference frame changed during recording: {topic}')
                dimensions[key], source_frame_ids[topic] = shape, frame_id
                deferred_image_topics[key] = source_topics[key] = topic
                samples = streams.setdefault(key, [])
                samples.append((message.log_time, len(samples)))
                header_stamps.setdefault(key, []).append(stamp)
                continue
            decode = decoders.decoder_for(channel.message_encoding, schema)
            if decode is None:
                raise ValueError(f"Cannot decode {topic}: {kind}")
            decoded = decode(message.data)
            header = getattr(decoded, 'header', None)
            header_ns = header_stamp_ns(decoded)
            if motion_task and topic in (motion_task.state_topic, motion_task.action_topic, motion_task.grip_topic):
                if kind != 'sensor_msgs/msg/JointState':
                    raise ValueError(f'Expected JointState on {topic}')
                motion_task.observe(topic, message.log_time, header_ns, decoded.name, decoded.position)
                continue
            if hand_tracks:
                for track in hand_tracks:
                    track.observe(decoded, message.log_time, header_ns)
                if joint_key is None:
                    continue
            if joint_key == 'public_command':
                decoded = public_body.select(decoded)
                if decoded is None:  # e.g. left_grip only
                    continue
            if header is not None:
                frame_id = str(header.frame_id)
                previous_frame = source_frame_ids.get(topic)
                if kind == 'sensor_msgs/msg/JointState' and decoded.name:
                    # Older HC joint targets alternate between an omitted frame and base_link.
                    previous_frame = previous_frame or None
                    frame_id = frame_id or previous_frame or ''
                if previous_frame is not None and previous_frame != frame_id:
                    raise ValueError(f'Reference frame changed during recording: {topic}')
                source_frame_ids[topic] = frame_id
            if numeric_key:
                if kind == 'geometry_msgs/msg/PoseStamped':
                    pose = decoded.pose
                    values = [pose.position.x, pose.position.y, pose.position.z, pose.orientation.x, pose.orientation.y, pose.orientation.z, pose.orientation.w]
                    numeric_names[numeric_key] = ['x', 'y', 'z', 'qx', 'qy', 'qz', 'qw']
                elif kind == 'geometry_msgs/msg/TwistStamped':
                    twist = decoded.twist
                    values = [twist.linear.x, twist.linear.y, twist.linear.z, twist.angular.x, twist.angular.y, twist.angular.z]
                    numeric_names[numeric_key] = ['vx', 'vy', 'vz', 'wx', 'wy', 'wz']
                else:
                    raise ValueError(f'Unexpected numeric message type on {topic}: {kind}')
                if not all(math.isfinite(value) for value in values):
                    raise ValueError(f'Non-finite numeric observation: {topic}')
                streams.setdefault(numeric_key, []).append((message.log_time, values))
                header_stamps.setdefault(numeric_key, []).append(header_ns)
                source_topics[numeric_key] = topic
            elif joint_key:
                if kind != 'sensor_msgs/msg/JointState':
                    raise ValueError(f"Expected JointState on {topic}")
                if names is None and joint_key == 'observation.state':
                    names = list(decoded.name)
                    if not names:
                        raise ValueError('Feedback has no joint names')
                raw_cameras.setdefault(joint_key, []).append((message.log_time, decoded))
                header_stamps.setdefault(joint_key, []).append(header_ns)
                source_topics[joint_key] = topic
            else:
                key = camera_feature(topic)
                if key in source_topics and source_topics[key] != topic:
                    raise ValueError(f'Camera feature name collision: {topic}')
                image = decode_rgb(decoded, kind.endswith('CompressedImage'))
                shape = list(image.shape)
                if key in dimensions and dimensions[key] != shape:
                    raise ValueError(f"Camera resolution changed: {topic}")
                dimensions[key] = shape
                camera_dir = staging / key
                camera_dir.mkdir(exist_ok=True)
                filename = camera_dir / f'{len(streams.get(key, [])):09d}.png'
                if not save_rgb(filename, image):
                    raise RuntimeError(f'Cannot save staging image {filename}')
                streams.setdefault(key, []).append((message.log_time, str(filename)))
                header_stamps.setdefault(key, []).append(header_ns)
                source_topics[key] = topic
    # Re-time before aggregating partial actions: held values must follow
    # source order on the clock that is used for alignment.
    # A correction's range/actions use HC send time (log_time). Task snapshots
    # also freeze a PRESERVE contract: keep the original state log_time samples
    # and causal lookup clock instead of moving the first state before action.
    if session or correction:
        live_recording = None
    wire_actions = raw_cameras.pop('published', [])
    wire_headers = header_stamps.pop('published', [])
    source_topics.pop('published', None)
    public_actions = raw_cameras.pop('public_command', [])
    public_headers = header_stamps.pop('public_command', [])
    source_topics.pop('public_command', None)
    use_public = bool(live_recording and public_actions)
    use_wire = bool(live_recording and ordinary_x1 and (
        published_topic in topics or wire_actions or PROVENANCE_TOPIC in topics))
    if use_public:
        raw_cameras['action'], header_stamps['action'] = public_actions, public_headers
        source_topics['action'] = public_command_topic
    elif use_wire:
        raw_cameras['action'], header_stamps['action'] = wire_actions, wire_headers
        source_topics['action'] = published_topic
    elif live_recording and public_command_topic in topics:
        # Hand-only or empty public command channel documents no body target.
        raw_cameras['action'], header_stamps['action'] = [], []
        source_topics['action'] = public_command_topic
    elif live_recording:
        raw_cameras.setdefault('action', [])
        source_topics.setdefault('action', '/action/joint_states')
    original_actions = raw_cameras.get('action', ())
    motion_times = {}
    if motion_task:
        # Keep the task's original state frames. Source stamps belong to each
        # measured or published axis, including independent arm publications.
        names = motion_task.state_names
        streams['observation.state'], streams['action'] = [], []
        for stamp, state, action, measured, commanded in motion_task.rows_with_sources():
            streams['observation.state'].append((stamp, state))
            streams['action'].append((stamp, action))
            motion_times[stamp] = (measured, commanded)
        source_topics.update({'observation.state': motion_task.state_topic, 'action': motion_task.action_topic})
    for collection in (() if correction or snapshot or motion_task else (streams, raw_cameras)):
        for key in list(collection):
            source_clocks[key], collection[key] = apply_source_clock(
                collection[key], header_stamps.get(key, []), live=live_recording is not None)
    if snapshot:
        # Preserve required auxiliary numeric columns even when their device
        # source is entirely absent. The schema's presence_and_validity policy
        # encodes this as zero values with source_available/source_valid = 0.
        topic_by_numeric = {key: topic for topic, key in numeric_topics.items()}
        feature_sources = snapshot['effective_adapter']['feature_sources']
        for name, declaration in snapshot['output']['features'].items():
            key = feature_sources.get(name, name)
            topic = topic_by_numeric.get(key)
            if (topic and declaration.get('required', True)
                    and declaration.get('missing') == 'presence_and_validity'):
                streams.setdefault(key, [])
                numeric_names.setdefault(key, list(declaration.get('names') or []))
                source_topics.setdefault(key, topic)
    logical_startup = bool(grips and grips.logical_topic and live_recording)
    if logical_startup and not names:
        missing = ', '.join(live_recording['body']['model_names'])
        raise ValueError(f'Missing required MCAP sources: observation.state: {missing}')
    if not names or (not motion_task and live_recording is None and not raw_cameras.get('action')):
        raise ValueError('LeRobot requires recorded /observation/joint_states and /action/joint_states; missing grid samples are explicitly masked')
    # Legacy/native X1 telemetry has model names. Its public-name intervention
    # recordings and explicitly frozen capture contracts have separate layouts.
    tagged_x1 = (metadata.get('profile_id') or metadata.get('robot_name')) == 'x1'
    native_x1 = profile == 'x1' and (set(X1_BODY_JOINTS[:14]).issubset(names)
                                     or (tagged_x1 and not set(X1_BODY_JOINTS).isdisjoint(names)))
    canonical_x1 = ordinary_x1 and native_x1 and not (session or correction)
    fixed_body = live_recording is not None or canonical_x1
    if grips and not fixed_body:
        if requested_hands and ordinary and not (session or correction):
            raise ValueError('Unable to identify a native X1 hand layout in this recording')
        grips = None
    if fixed_body and mapped_hands:
        for topic in HAND_COMMANDS.keys() & action_map.keys():
            key = extra_keys.pop(topic)
            raw_cameras.pop(key, None)
            source_clocks.pop(key, None)
            source_topics.pop(key, None)
        action_sources = [source for source in action_sources if source['topic'] not in HAND_COMMANDS]
    if grips:
        grips.finish(lambda samples, headers: apply_source_clock(samples, headers, live=live_recording is not None))
    extra_names = [name for item in action_sources for name in item['names']]
    frozen = {}
    frozen_mask = False
    if snapshot:
        for feature, declaration in snapshot['output']['features'].items():
            key = feature_sources.get(feature, feature)
            if key == 'action.valid':
                frozen_mask = True
            if key in ('action', 'observation.state') and declaration.get('names'):
                if native_x1:
                    _check_x1_units(key, declaration, action_sources)
                frozen[key] = list(declaration['names'])

    if motion_task:
        action_names = motion_task.action_names
    elif fixed_body:
        names = list(live_recording['body']['model_names'] if live_recording else X1_BODY_JOINTS)
        action_names = names
    else:
        names = frozen.get('observation.state', names)
        if 'action' in frozen:
            if not set(extra_names).issubset(frozen['action']):
                raise ValueError('configured action sources are outside the frozen action feature')
            action_names = [name for name in frozen['action'] if name not in extra_names]
        else:
            observed = dict.fromkeys(name for _, msg in raw_cameras['action']
                                     for name, value in zip(msg.name, msg.position)
                                     if not correction or not math.isnan(value))
            if not observed:
                raise ValueError('Action has no commanded joint positions')
            state_set = set(names)
            action_names = [name for name in names if name in observed]
            action_names.extend(name for name in observed if name not in state_set)
    combined_names = action_names + extra_names
    if len(set(combined_names)) != len(combined_names):
        raise ValueError('action source joint names overlap')
    output_names = frozen.get('action', combined_names)
    output_order = (_joint_indices(tuple(combined_names), tuple(output_names))
                    if combined_names != output_names else None)
    axis_source_times = {key: [] for key in ('observation.state', 'action', *extra_keys.values())} if live_recording or grips else {}
    action_axis_samples = []
    state_axis_samples = []
    extra_axis_samples = {}
    for key, samples in raw_cameras.items():
        stream_names = (names if key == 'observation.state' else action_names if key == 'action'
                        else action_map[source_topics[key]]['names'])
        if key.startswith('action.source.'):
            numeric_names[key] = stream_names
        try:
            if key == 'action':
                streams[key], action_axis_samples = _project_joint_stream(samples, stream_names, correction, axis_source_times.get(key))
            elif fixed_body and key == 'observation.state':
                streams[key], state_axis_samples = _project_joint_stream(samples, stream_names, False, axis_source_times.get(key))
            elif fixed_body and key.startswith('action.source.'):
                streams[key], extra_axis_samples[key] = _project_joint_stream(samples, stream_names, False, axis_source_times.get(key))
            else:
                streams[key] = [(stamp, joint_vector(message, stream_names)) for stamp, message in samples]
        except ValueError as error:
            raise ValueError(f"{source_topics[key]}: {error}") from error
    for topic, key in extra_keys.items():
        if key not in streams:
            streams[key] = []
            source_topics[key] = topic
            numeric_names[key] = action_map[topic]['names']
    partial_action = (fixed_body or (not correction and any(not all(mask) for _, mask in action_axis_samples))
                      or frozen_mask)
    progress.update("对齐时间轴", 25, force=True)
    episodes = []
    origin = recording_start
    if correction:
        # Extra command sources are not final HC evidence. A correction export
        # must never append a public program target or fabricate a held axis.
        if action_sources:
            raise ValueError('correction export uses only final HC actions; disable extra action_sources for this session')
        recording_start = correction.get('quality', {}).get('first_action_ns')
        recording_end = correction['end_ns']-1
        if recording_start is None:
            raise ValueError('No final human action in this correction; source remains downloadable')
    keys = sorted(streams) if fixed_body else list(streams)
    audit = {'source_counts': {key: len(samples) for key, samples in streams.items()}}
    selected_cameras = {}
    first_grid_ns = None
    if logical_startup:
        selected_cameras = {camera['feature']: camera['topic'] for camera in live_recording.get('cameras', ())}
        # A recording without explicit camera declarations projects its actual RGB streams.
        if 'cameras' not in live_recording:
            selected_cameras = {key: source_topics[key] for key in dimensions}
        first_grid_ns, first_sources = first_logical_grid(
            grips, axis_source_times, (state_axis_samples, action_axis_samples), names, selected_cameras,
            streams, epoch_grid(recording_start, recording_end, fps))
        audit.update(first_required_source_ns=first_sources, startup_skipped_frames=0,
                     first_retained_grid_ns=first_grid_ns)
    placeholders = {}
    for key, shape in (dimensions.items() if not snapshot else []):
        if key in selected_cameras:
            continue
        import numpy as np
        filename = staging / key / 'missing.png'
        if not save_rgb(filename, np.zeros(shape, dtype=np.uint8)):
            raise RuntimeError(f'Cannot write masked camera placeholder: {key}')
        placeholders[key] = str(filename)
    for key in streams:
        if logical_startup and (key in selected_cameras or key in ('observation.state', 'action')):
            continue
        if key not in placeholders:
            placeholders[key] = [0.0] * (len(names) if key == 'observation.state' else len(action_names) if key == 'action' else len(numeric_names[key]))
    for key in streams:
        source_clocks.setdefault(key, 'log_time')
    audit['source_clocks'] = source_clocks
    if canonical_x1:
        aligned_origins = (dict.fromkeys((stamp for stamp, _ in streams['action']), 'published_action')
                           if use_public or use_wire else origin_index.align(original_actions, header_stamps.get('action', []),
                                                               source_clocks['action']))
        audit['primary_action_origin_ranges'] = []
    live_camera_keys = []
    if live_recording is not None:
        declared = [camera['feature'] for camera in live_recording.get('cameras', ())]
        live_camera_keys = [key for key in declared if key in dimensions] if declared else sorted(dimensions)
        audit['grid_clock'] = 'ros_epoch'
    max_ages.update(dict.fromkeys(dimensions, camera_max_age_ns))
    aligned = (preserved_episode(streams, fps, audit, camera_max_age_ns=camera_max_age_ns) if snapshot or motion_task else
               synchronized_episodes(streams, fps, audit, (recording_start, recording_end), max_ages,
                                     use_epoch_grid=live_recording is not None, first_grid_ns=first_grid_ns))
    if (snapshot or motion_task) and audit.get('source_frequency_hz'):
        # LeRobot uses an integer nominal rate; original timestamps remain in rows.
        fps = max(1, round(audit['source_frequency_hz']))
    for episode in aligned:
        rows = []
        if canonical_x1:
            origin_ranges = []
            audit['primary_action_origin_ranges'].append(origin_ranges)
        for stamp, selected in episode:
            values = {key: sample[1] if sample is not None else placeholders[key]
                      for key, sample in selected.items()}
            if extra_keys:
                values['action'] = values['action'] + [v for key in extra_keys.values() for v in values[key]]
            if output_order is not None:
                values['action'] = [values['action'][i] for i in output_order]
            ages = [(stamp - selected[key][0]) / 1e9 if selected[key] is not None else -1.0 for key in keys]
            row = {'values': values,
                         'source_times': [(selected[key][0] - origin) / 1e9 if selected[key] is not None else -1.0 for key in keys],
                         'source_available': [float(selected[key] is not None) for key in keys],
                         'source_valid': [float(selected[key] is not None and ages[i] <= max_ages.get(key, sample_max_age(key)) / 1e9) for i, key in enumerate(keys)],
                         'source_age': ages, 'grid_time': (stamp - origin) / 1e9}
            if motion_task:
                measured, commanded = motion_times[stamp]
                for feature, sources in (('observation.state', measured), ('action', commanded)):
                    index = keys.index(feature)
                    row['source_times'][index] = (max(sources) - origin) / 1e9
                    row['source_age'][index] = (stamp - max(sources)) / 1e9
                row['observation.state_time_ns'] = measured
                row['action.source_time_ns'] = commanded
                if frozen_mask:
                    row['action_valid'] = [True] * len(commanded)
            if fixed_body:
                state_axis = latest_sample(state_axis_samples, stamp, sample_max_age('observation.state'))
                row['state_valid'] = state_axis[1] if state_axis else [False] * len(names)
            if live_recording is not None or grips:
                row['observation.timestamp_ns'] = [stamp]
                row['observation.source_timestamp_ns'] = [
                    selected[key][0] if selected[key] is not None else -1 for key in keys]
                for key, field, width in (('observation.state', 'observation.state_time_ns', len(names)),
                                          ('action', 'action.source_time_ns', len(action_names))):
                    sample = latest_sample(axis_source_times[key], stamp, None)
                    row[field] = sample[1] if sample else [-1] * width
                if extra_keys:
                    times = list(row['action.source_time_ns'])
                    for topic, key in extra_keys.items():
                        sample = latest_sample(axis_source_times.get(key, ()), stamp, None)
                        times.extend(sample[1] if sample else [-1] * len(action_map[topic]['names']))
                    row['action.source_time_ns'] = times
                if live_camera_keys:
                    row['observation.camera_time_ns'] = [
                        selected[key][0] if selected[key] is not None else -1 for key in live_camera_keys]
                    row['observation.camera_valid'] = [
                        selected[key] is not None and stamp - selected[key][0] <= camera_max_age_ns
                        for key in live_camera_keys]
            if session:
                row['intervention'] = any(interval['start_ns'] <= stamp < interval.get('end_ns', session['end_ns'])
                                           for interval in session.get('interventions', []))
            if correction:
                axis_times = latest_sample(action_axis_samples, stamp, None)
                valid = [value >= 0 and 0 <= stamp-value <= sample_max_age('action')
                         for value in axis_times[1]] if axis_times else [False]*len(action_names)
                row['action_valid'] = valid
                row['source_valid'][keys.index('action')] *= float(all(valid))
                usable = all(row['source_valid'][index] for index, key in enumerate(keys) if required_stream(key))
                if not usable:
                    if rows:
                        episodes.append(rows)
                        rows = []
                    audit['rejected_frames'] += 1
                    audit['retained_frames'] -= 1
                    continue
            elif partial_action and not motion_task:
                axis_sample = latest_sample(action_axis_samples, stamp, sample_max_age('action'))
                row['action_valid'] = ([bool(value) for value in axis_sample[1]] if axis_sample
                                       else [False] * len(action_names))
                for topic, key in extra_keys.items():
                    if key in extra_axis_samples:
                        axis = latest_sample(extra_axis_samples[key], stamp, max_ages[key])
                        valid = axis[1] if axis else [False] * len(action_map[topic]['names'])
                    else:
                        valid = [bool(row['source_valid'][keys.index(key)])] * len(action_map[topic]['names'])
                    row['action_valid'].extend(valid)
                if output_order is not None:
                    row['action_valid'] = [row['action_valid'][i] for i in output_order]
            if canonical_x1:
                append_origin_range(origin_ranges, len(rows), selected['action'], aligned_origins)
            if grips:
                grips.append(row, stamp, LOGICAL_MAX_AGE_NS if grips.logical_topic else sample_max_age('action'))
                if grips.logical_topic:
                    source_times = row['observation.source_timestamp_ns']
                    for key, field in (('action', 'action.source_time_ns'),
                                       ('observation.state', 'observation.state_time_ns')):
                        source_times[keys.index(key)] = max(row[field])
            rows.append(row)
        if rows:
            episodes.append(rows)
    if not episodes:
        raise ValueError('No recording timeline samples; check recorded topics')
    if deferred_image_topics:
        from .recording_images import stage_selected_images
        audit['staged_compressed_frames'] = stage_selected_images(source, staging, deferred_image_topics, episodes)

    manifest = {'action_sources': action_sources, 'action_semantics': 'upstream_command_not_execution', 'action_axis_validity': bool(partial_action), 'fps': fps, 'task': task, 'robot_type': robot_type, 'joint_names': names, 'action_joint_names': output_names, 'dimensions': dimensions, 'numeric_names': numeric_names, 'source_keys': keys, 'source_topics': source_topics, 'source_frame_ids': source_frame_ids, 'sync_audit': audit, 'progress_path': str(progress.path) if progress.path else None, 'origin_log_time_ns': origin, 'episodes': episodes}
    if live_recording:
        manifest['live_camera_keys'] = live_camera_keys
        manifest['robot_type'] = profile
        manifest['robot_api_info'] = robot_info
        manifest['action_semantics'] = ('published pre-smoother target; measured state is observation.state'
                                        if use_public or (use_wire and wire_actions) else
                                        'no published target observed' if use_wire or source_topics['action'] == public_command_topic else
                                        'native published action target; measured state is observation.state')
    if fixed_body:
        body_units = live_recording['body']['units'] if live_recording else ['rad'] * len(names)
        manifest['state_axis_validity'] = True
        manifest['joint_units'] = {
            'observation.state': body_units,
            'action': body_units + [u for source in action_sources for u in source['units']],
        }
    if grips:
        if set(grips.names) & set(output_names):
            raise ValueError('binary hand names overlap another configured action source')
        manifest['binary_hand_sources'] = grips.sources
        if grips.logical_topic:
            manifest['grip_contract_version'] = 1
            manifest['binary_hand_groups'] = [side + '_hand' for side in sides]
            manifest['nullable_logical_grips'] = grips.names
        manifest['joint_names'] = names + grips.names
        manifest['action_joint_names'] = output_names + grips.names
        for key, units in manifest['joint_units'].items():
            manifest['joint_units'][key] = units + ['1'] * len(grips.names)
    if motion_task:
        manifest[MOTION_CAPTURE_KEY] = MOTION_CAPTURE_VERSION
        manifest['motion_grip_topic'] = motion_task.grip_topic
        manifest['action_semantics'] = 'published Motion targets sampled at measured state source times'
        audit['motion_sources'] = {'state': motion_task.state_topic, 'action': motion_task.action_topic,
                                   'logical_grips': motion_task.grip_topic}
        audit['source_clocks'].update({'observation.state': 'header', 'action': 'header'})
    if snapshot: manifest["capture_snapshot"] = snapshot
    if session:
        manifest['session'] = session
    if correction:
        manifest.update(correction=correction, initial_observations=first_observations,
                        action_semantics='HC final sent goal; measured feedback is observation.state; outcome unknown')
    path = staging / 'manifest.json'
    path.write_text(json.dumps(manifest), encoding='utf-8')
    progress.update("对齐完成", 30, sum(map(len, episodes)), sum(map(len, episodes)), "帧", force=True)
    return path


def encode_episode_mp4(image_dir: Path, destination: Path, fps: int, on_frame=None) -> None:
    """Encode exact frame-grid timestamps, without B-frame DTS reordering.

    LeRobot 0.4.3 concatenates episode MP4s using stream copy. Its default
    H.264 B-frame delay produces overlapping DTS at very short boundaries.
    Each independent episode here starts at PTS=DTS=0, has no reorder delay,
    and every packet lasts exactly one frame. No frames are padded or dropped.
    """
    import av
    from fractions import Fraction
    from PIL import Image

    files = image_dir
    if not files:
        raise ValueError(f"No episode images in {image_dir}")
    with Image.open(files[0]) as image:
        width, height = image.size
    destination.parent.mkdir(parents=True, exist_ok=True)
    with av.open(str(destination), "w", options={"movflags": "faststart"}) as output:
        stream = output.add_stream("libx264", rate=fps,
                                   options={"bf": "0", "preset": "fast", "crf": "23",
                                            "tune": "zerolatency"})
        stream.width, stream.height = width, height
        stream.pix_fmt = "yuv420p" if width % 2 == 0 and height % 2 == 0 else "yuv444p"
        stream.codec_context.max_b_frames = 0
        stream.codec_context.thread_count = 1
        stream.codec_context.gop_size = fps
        stream.codec_context.time_base = Fraction(1, fps)
        for index, filename in enumerate(files):
            with Image.open(filename) as image:
                if image.size != (width, height):
                    raise ValueError("Camera dimensions changed within an episode")
                frame = av.VideoFrame.from_image(image.convert("RGB"))
            frame.pts, frame.time_base = index, Fraction(1, fps)
            for packet in stream.encode(frame):
                packet.duration = 1
                output.mux(packet)
            if on_frame is not None:
                on_frame(index + 1, len(files))
        for packet in stream.encode():
            packet.duration = 1
            output.mux(packet)
