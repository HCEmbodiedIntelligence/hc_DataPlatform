"""Temporal evidence measured from the original HC task MCAP, independent of training rows."""

from array import array
from collections import defaultdict

from mcap.reader import make_reader

from hc_data_platform.episode_store.mcap_images import get_field
from hc_data_platform.hc_lerobot.motion_capture_projection import COMMAND, GRIPS, STATE
from hc_data_platform.quality.models import (
    ActionObservation,
    JointObservation,
    QualityStreamObservationV1,
)
from hc_data_platform.verification.ports import McapRos2DecoderProbe

from ..mcap_native import decoded


def _clock(stamps):
    if not stamps:
        return {"count": 0}
    ordered = sorted(stamps)
    gaps = [b - a for a, b in zip(ordered, ordered[1:], strict=False)]
    return {
        "count": len(ordered),
        "first_ns": ordered[0],
        "last_ns": ordered[-1],
        "max_gap_ns": max(gaps, default=0),
        "gaps_gt_30ms": sum(dt > 30_000_000 for dt in gaps),
        "duplicate_stamps": sum(dt == 0 for dt in gaps),
        "backward_stamps": sum(b < a for a, b in zip(stamps, stamps[1:], strict=False)),
    }


class RawTaskTiming:
    def __init__(self, original, frozen, start=None, end=None, *, numeric=False):
        import json

        from ..mcap_contracts import McapProcessingConfig

        self.logs = {topic: array("q") for topic in (STATE, COMMAND, GRIPS)}
        self.headers = {topic: array("q") for topic in self.logs}
        self.axes = {topic: defaultdict(lambda: array("q")) for topic in self.logs}
        self.required = {}
        self.joints, self.actions = [], []
        self.largest_action_jumps = {}
        previous = {}
        decoder = McapRos2DecoderProbe()
        with original.open("rb") as stream:
            reader = make_reader(stream, validate_crcs=True)
            (session,) = [
                r.metadata for r in reader.iter_metadata() if r.name == "hc_teleop.session"
            ]
            snapshot = json.loads(session["capture_snapshot"])
            if snapshot.get("snapshot_sha256") != frozen.get("snapshot_sha256"):
                raise ValueError(
                    "MCAP_MOTION_CAPTURE_MISMATCH: raw timing belongs to a different task"
                )
            cfg = McapProcessingConfig.model_validate(
                snapshot["effective_adapter"]["configuration"]
            )
            from hc_data_platform.hc_lerobot.motion_capture_projection import projection_for_capture

            proj = projection_for_capture(session, frozen)
            for role, raw_topic in (("state", STATE), ("action", COMMAND)):
                names = cfg.required_axes(role) or getattr(proj, role + "_names")
                public = {proj.body[name] for name in names if name in proj.body}
                self.required[raw_topic] = (
                    {axis for axis, target in proj.state_input.items() if target in public}
                    if role == "state"
                    else public
                )
            self.required[GRIPS] = {
                name + "." + role
                for role in ("state", "action")
                for name in (cfg.required_axes(role) or getattr(proj, role + "_names"))
                if name in proj.hands
            }
            for schema, channel, msg in reader.iter_messages(topics=list(self.logs)):
                # Earlier samples are needed to resolve the first state in a slice.
                topic = channel.topic
                data = decoded(schema, channel, msg, decoder)
                stamp = get_field(get_field(data, "header", {}), "stamp", {})
                header = get_field(stamp, "sec", 0) * 10**9 + get_field(stamp, "nanosec", 0)
                names = get_field(data, "name", ())
                proj.observe(topic, msg.log_time, header, names, get_field(data, "position", ()))
                if (start is not None and msg.log_time < start) or (
                    end is not None and msg.log_time >= end
                ):
                    continue
                self.logs[topic].append(msg.log_time)
                self.headers[topic].append(header)
                for axis in names:
                    self.axes[topic][axis].append(header)
                if numeric and topic in (STATE, COMMAND):
                    raw = dict(zip(names, get_field(data, "position", ()), strict=True))
                    measured = topic == STATE
                    layout = proj.state_names if measured else proj.action_names
                    values = {}
                    for axis in layout:
                        public = proj.body.get(axis)
                        if public is None:
                            continue
                        model, scale, offset = proj.public[public]
                        source = model if measured and proj.native_state else public
                        if source not in raw:
                            continue
                        value = raw[source]
                        if measured and proj.native_state and axis != model:
                            value = (value - offset) / scale
                        elif not (measured and proj.native_state) and axis == model:
                            value = value * scale + offset
                        values[axis] = value
                    if measured:
                        self.joints.append(JointObservation(timestamp_ns=header, positions=values))
                    elif values:
                        for axis, value in values.items():
                            if axis in previous:
                                delta = abs(value - previous[axis])
                                self.largest_action_jumps[axis] = max(
                                    self.largest_action_jumps.get(axis, 0), delta
                                )
                            previous[axis] = value
                        # QualityInput supports sparse vectors with an explicit validity mask.
                        # Only actual named writes participate in its pairwise checks.
                        axes = [axis for axis in layout if axis in proj.body]
                        self.actions.append(
                            ActionObservation(
                                timestamp_ns=header,
                                values=tuple(values.get(axis, 0.0) for axis in axes),
                                validity=tuple(axis in values for axis in axes),
                            )
                        )
        self.offsets = {"/action": [], "/observation/state": []}
        for state_row, (_, state_header, _) in zip(
            proj.rows_with_sources(), proj.states, strict=True
        ):
            log, _, _, state_stamps, action_stamps = state_row
            if (start is not None and log < start) or (end is not None and log >= end):
                continue
            for topic, stamps in (("/observation/state", state_stamps), ("/action", action_stamps)):
                self.offsets[topic].extend(stamp - state_header for stamp in stamps)

    def report(self):
        result, failures = {}, []
        for topic, stamps in self.headers.items():
            axes = {axis: _clock(times) for axis, times in self.axes[topic].items()}
            mandatory = self.required[topic]
            missing = sorted(mandatory - axes.keys())
            gaps = sorted(axis for axis in mandatory & axes.keys() if axes[axis]["gaps_gt_30ms"])
            if missing or gaps:
                failures.append(
                    {"topic": topic, "missing_axes": missing, "axes_with_gap_gt_30ms": gaps}
                )
            result[topic] = {
                "header": _clock(stamps),
                "log": _clock(self.logs[topic]),
                "axes": axes,
            }
        return {"source": "original_mcap", "topics": result, "axis_issues": failures}

    def observations(self, profile, start=None, end=None):
        for topic, projected_name in (
            (STATE, profile.joint_topic),
            (COMMAND, profile.action.topic),
        ):
            for stamp in self.headers[topic]:
                if (start is not None and stamp < start) or (end is not None and stamp >= end):
                    continue
                yield QualityStreamObservationV1(
                    topic=projected_name, timestamp_ns=stamp, is_camera=False
                )

    def numeric(self, start, end):
        return tuple(x for x in self.joints if start <= x.timestamp_ns < end), tuple(
            x for x in self.actions if start <= x.timestamp_ns < end
        )
