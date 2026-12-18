"""Bind physical ROS inputs to a raw LeRobot observation/action contract."""

import math
from collections import defaultdict

from hc_data_platform.episode_store.mcap_images import get_field


def physical_topics(cfg, aliases):
    """Use physical names only at the reader boundary. The stored scheme keeps its own names."""
    actual = {logical: physical for physical, logical in aliases.items()}

    def source(topic):
        return actual.get(topic, topic)

    cameras = tuple(c.model_copy(update={"topic": source(c.topic)}) for c in cfg.cameras)
    numeric = {
        k: m.model_copy(update={"topic": source(m.topic)}) for k, m in cfg.numeric_sources.items()
    }
    return cfg.model_copy(
        update={
            "state_topic": source(cfg.state_topic),
            "action_topic": source(cfg.action_topic),
            "primary_camera": source(cfg.primary_camera),
            "cameras": cameras,
            "numeric_sources": numeric,
            "normalization": None,
            "postprocessing_rules": None,
            "derive_action_from_next_state": False,
        }
    )


def physical_message_identity(topic, message, value, *, message_index, topic_index, source_ns, clock):
    from ..joint_normalization import capture_time

    try:
        header_ns = capture_time(value, message, verify_domain=False)
    except ValueError:
        header_ns = None
    return {
        "topic": topic,
        "arrival_ns": message.log_time,
        "header_ns": header_ns,
        "sequence": message.sequence,
        "message_index": message_index,
        "topic_index": topic_index,
        "source_timestamp_ns": source_ns,
        "source_clock": clock,
    }


class RecordedJointFields:
    """Keep the other measured axes and optional ROS arrays alongside each mapped JointState."""

    def __init__(self, cfg):
        self.selected = {
            "observation.state": set(cfg.layout("state")[0]),
            "action": set(cfg.layout("action")[0]),
        }
        for name, mapping in cfg.numeric_sources.items():
            if mapping.message_type.endswith("/JointState"):
                self.selected[name] = {
                    path.split(".", 1)[1] for path in mapping.fields if path.startswith("position.")
                }
        self.samples = defaultdict(list)
        self.axes = defaultdict(dict)

    def observe(self, name, value):
        if name not in self.selected:
            return
        names = get_field(value, "name", [])
        row = {}
        for field in ("position", "velocity", "effort"):
            values = get_field(value, field, [])
            if len(values) == 0:
                continue
            if len(values) != len(names):
                raise ValueError(f"MCAP_RAW_JOINT_FIELD_LAYOUT: {name}.{field}")
            extra = {}
            for axis, item in zip(names, values, strict=True):
                if field == "position" and axis in self.selected[name]:
                    continue
                extra[axis] = float(item) if item is not None and math.isfinite(item) else None
            if extra:
                key = f"recorded.{name}.{field}"
                self.axes[key].update(dict.fromkeys(extra))
                row[key] = extra
        self.samples[name].append(row)

    def definitions(self):
        return {
            key: dict(dtype="float64", shape=[len(names)], names=list(names))
            for key, names in self.axes.items()
        }

    def at(self, selected):
        for name, rows in self.samples.items():
            pos = selected[name]
            for field in ("position", "velocity", "effort"):
                key = f"recorded.{name}.{field}"
                if key not in self.axes:
                    continue
                sample = rows[pos].get(key, {}) if pos >= 0 else {}
                yield key, [sample.get(axis) for axis in self.axes[key]]
