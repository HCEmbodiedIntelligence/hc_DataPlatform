"""Reference hc_tj report layout, measured from the normalized MCAP inputs.

The normalized inputs are complete MCAPs without the legacy payload tails.
For selections producing multiple episodes, examined RGB frames are assigned to
the preceding output episode; leading excluded frames belong to the first one.
This counts every candidate once while preserving actual per-episode output sizes.
"""

from bisect import bisect_right
from collections import Counter
from pathlib import Path

import numpy as np

from hc_data_platform.alignment.timing import JOINT_MATCH_MS
from hc_data_platform.continuous_recordings.joint_normalization import X1_CAMERAS


def _report_hand_streams(spec):
    if spec is None:
        return (
            ("right_finger_command", "/action/right_hand/joint_states"),
            ("left_finger_command", "/action/left_hand/joint_states"),
        )
    entries = []
    for joint, (topic, _) in spec.hand_sources.items():
        if joint == "right_gripper":
            entries.append(("right_finger_command", topic))
        elif joint == "left_gripper":
            entries.append(("left_finger_command", topic))
        else:
            entries.append((f"{joint}_command", topic))
    return tuple(entries)


def streams_for(
    active_cameras=("head",),
    *,
    joint_match_ms=JOINT_MATCH_MS,
    camera_specs=None,
    state_topic="/observation/joint_states",
    action_topic="/action/joint_states",
    hand_topics=None,
    anchor_camera=None,
):
    specs = camera_specs if camera_specs is not None else X1_CAMERAS
    anchor = anchor_camera or (active_cameras[0] if active_cameras else "head")
    depth_name = "depth" if anchor == "head" else f"{anchor}_depth"
    streams = [(depth_name, specs[anchor]["depth"], 50)]
    for cam in active_cameras:
        if cam == anchor:
            continue
        streams.append((f"{cam}_color", specs[cam]["color"], 50))
        streams.append((f"{cam}_depth", specs[cam]["depth"], 50))
    streams.extend([
        ("joint_state", state_topic, joint_match_ms),
        ("joint_command", action_topic, joint_match_ms),
    ])
    resolved_hands = (
        (("right_finger_command", "/action/right_hand/joint_states"), ("left_finger_command", "/action/left_hand/joint_states"))
        if hand_topics is None else hand_topics
    )
    for name, topic in resolved_hands:
        streams.append((name, topic, 150))
    return tuple(streams)


STREAMS = streams_for(("head",))


class ReferenceConversionReport:
    """Collect source message counts, RGB alignment errors and exported frames."""

    def __init__(self, source, *, joint_match_ms=JOINT_MATCH_MS, active_cameras=("head",), spec=None):
        from ..exports.outcome import outcome_fields

        self.outcome = outcome_fields(source["episode_outcome"]) if "episode_outcome" in source else {}
        self.path = Path(source["path"])
        selected = source["provenance"]["selected_mcap"]
        self.source = {"path": selected["path"], "sha256": selected["sha256"],
                       "size_bytes": selected["size_bytes"]}
        self.joint_match_ms = joint_match_ms
        self.camera_specs = spec.camera_specs if spec is not None else X1_CAMERAS
        self.state_topic = spec.state_topic if spec is not None else "/observation/joint_states"
        self.action_topic = spec.action_topic if spec is not None else "/action/joint_states"
        self.hand_topics = _report_hand_streams(spec)
        self.anchor_camera = spec.anchor_camera if spec is not None else (active_cameras[0] if active_cameras else "head")
        self.streams = streams_for(
            active_cameras,
            joint_match_ms=joint_match_ms,
            camera_specs=self.camera_specs,
            state_topic=self.state_topic,
            action_topic=self.action_topic,
            hand_topics=self.hand_topics,
            anchor_camera=self.anchor_camera,
        )
        self.messages = Counter()
        self.samples = []
        self.outputs = {}
        self.starts = {}
        self.action_origins = {}

    def configure_cameras(self, active_cameras):
        self.streams = streams_for(
            active_cameras,
            joint_match_ms=self.joint_match_ms,
            camera_specs=self.camera_specs,
            state_topic=self.state_topic,
            action_topic=self.action_topic,
            hand_topics=self.hand_topics,
            anchor_camera=self.anchor_camera,
        )

    def observe(self, stamp, matches, *, state_label=False, selection_time=None):
        errors, reason = {}, None
        # Match the reference's stream order and first-failure accounting.
        for name, topic, _ in self.streams:
            if name == "joint_command" and state_label:
                continue
            matched = matches.get(topic)
            if matched is None:
                reason = name + "_outside_tolerance"
                break
            errors[name] = abs(matched - stamp) / 1_000_000
        self.samples.append((stamp if selection_time is None else selection_time, errors, reason))

    def select(self, stamp, episode_index, *, action_origin=None):
        if action_origin:
            self.action_origins.setdefault(episode_index, Counter())[action_origin] += 1
        self.outputs[stamp] = episode_index
        self.starts.setdefault(episode_index, stamp)

    def finish(self):
        if not self.starts:
            return []
        # Count top-level records by seeking, without loading the image payloads.
        size, records, chunks = self.path.stat().st_size, 0, 0
        magic = b"\x89MCAP0\r\n"
        with self.path.open("rb") as stream:
            if stream.read(8) != magic:
                raise ValueError("HOLOBRAIN_REPORT_MCAP_INVALID")
            while stream.tell() < size - 8:
                header = stream.read(9)
                if len(header) != 9:
                    raise ValueError("HOLOBRAIN_REPORT_MCAP_TRUNCATED")
                end = stream.tell() + int.from_bytes(header[1:], "little")
                if end > size - 8:
                    raise ValueError("HOLOBRAIN_REPORT_MCAP_TRUNCATED")
                records += 1
                chunks += header[0] == 6
                stream.seek(end)
            if stream.read(8) != magic:
                raise ValueError("HOLOBRAIN_REPORT_MCAP_TRUNCATED")
        recovery = {"recovered": False, "complete_records": records,
                    "complete_chunks": chunks, "recovery_offset": None, "discarded_bytes": 0}
        episode_indexes, starts = zip(*self.starts.items(), strict=True)
        buckets = {index: [] for index in episode_indexes}
        for sample in self.samples:
            index = episode_indexes[max(0, bisect_right(starts, sample[0]) - 1)]
            buckets[index].append(sample)
        reports = []
        for episode_index, samples in buckets.items():
            errors = {name: [] for name, _, _ in self.streams}
            drops, output = Counter(), 0
            for stamp, measured, reason in samples:
                for name, value in measured.items():
                    if name in errors:
                        errors[name].append(value)
                if stamp in self.outputs:
                    output += 1
                else:
                    drops[reason or "excluded_by_selection"] += 1
            statistics = {}
            for name, _, tolerance in self.streams:
                values = np.asarray(errors[name], dtype=np.float64)
                statistics[name] = {
                    "max": float(values.max()) if len(values) else None,
                    "mean": float(values.mean()) if len(values) else None,
                    "p95": float(np.percentile(values, 95)) if len(values) else None,
                    "tolerance": float(tolerance),
                }
            reports.append({
                **self.outcome,
                "source": self.source, "recovery": recovery, "messages": dict(self.messages),
                "joint_command_zero_tail_messages": 0, "finger_command_trimmed_tail_messages": 0,
                "frames": {"candidate_rgb_frames": len(samples), "output_frames": output,
                           "dropped_frames": len(samples) - output,
                           "dropped_by_reason": dict(drops),
                           "nearest_neighbor_error_ms": statistics,
                           **({"state_derived_actions": dict(self.action_origins[episode_index])}
                              if episode_index in self.action_origins else {})},
            })
        return reports
