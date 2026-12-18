"""Reconstruct ROS message caches and explicitly identified paired camera framesets."""
from collections import defaultdict, deque
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class CameraArrival:
    arrival: int
    source: int | None
    clock: str
    ordinal: int
    sequence: int
    frame_id: str


def camera_updates(events, declared, *, pair_devices, index_by_source=False):
    """Map cache publication or source times to original messages. Equal-time keys retain file order."""
    def _event_key(row):
        if index_by_source and row.source is not None and row.clock != "ros_header_clock_mismatch":
            return row.source
        return row.arrival

    updates = {topic: {_event_key(row): row for row in rows} for topic, rows in events.items()}
    models = {
        topic: {
            "mode": "independent_ros_topic",
            **({"indexing": "source_timestamp_ns"} if index_by_source else {}),
        }
        for topic in events
    }
    if not pair_devices:
        return updates, models
    by_id = {camera.camera_id: topic for topic, camera in declared.items() if topic in events}
    for name, rgb in by_id.items():
        depth = by_id.get(name + "_depth")
        if not depth or declared[rgb].kind != "rgb" or declared[depth].kind != "depth":
            continue
        # A configured camera name identifies the device. A matching nonzero ROS
        # header and frame_id identify a single frame pair on that device.
        pending = {rgb: defaultdict(deque), depth: defaultdict(deque)}
        paired = {rgb: {}, depth: {}}
        batches = 0
        arrivals = sorted(((row, topic) for topic in (rgb, depth) for row in events[topic]),
                          key=lambda item: (item[0].arrival, item[0].ordinal))
        for row, topic in arrivals:
            if not row.frame_id or row.source is None:
                continue
            identity = row.frame_id, row.source
            other = depth if topic == rgb else rgb
            matches = pending[other].get(identity)
            if matches:
                partner = matches.popleft()
                if not matches:
                    del pending[other][identity]
                key = row.source if index_by_source else row.arrival
                paired[topic][key] = row
                paired[other][key] = partner
                batches += 1
            else:
                pending[topic][identity].append(row)
        if batches:
            for topic in (rgb, depth):
                updates[topic] = paired[topic]
                models[topic] = dict(mode="realsense_frameset_replay", camera_id=name,
                                     matching="exact_header_stamp_and_frame_id", framesets=batches,
                                     unpaired_messages=len(events[topic]) - batches,
                                     **({"indexing": "source_timestamp_ns"} if index_by_source else {}))
    return updates, models
