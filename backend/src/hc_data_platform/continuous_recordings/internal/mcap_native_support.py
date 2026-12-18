"""Shared constants, timing helpers, decoders, and spill cache for mcap_native."""

import json
import sqlite3

import numpy as np

from hc_data_platform.hc_lerobot.recording_time import (
    JOINT_MAX_AGE_NS,
)

from ..mcap_contracts import CameraMapping as CameraMapping
from ..mcap_contracts import McapProcessingConfig as McapProcessingConfig
from ..mcap_selection import ros_type

VERSION = "native-mcap-recording/4"
TOPICS = ("/observation/state", "/action", "/openarm/capture_validity", "source.timestamp_ns")
RGB_KEYFRAME_INTERVAL = 30
DEPTH_ENCODER_POOLS = 4


def replay_timing_values(stamp, start, samples, camera_timing, camera_failures, source_diagnostics, *, source_aligned=False):
    keys = list(samples)
    times = list(samples.values())
    available, valid = [], []
    for key, source in samples.items():
        timing = camera_timing.get(key)
        if timing is None:
            available.append(source is not None)
            if source is None:
                valid.append(False)
            else:
                delta = abs(stamp - source) if source_aligned else (stamp - source)
                valid.append(0 <= delta <= JOINT_MAX_AGE_NS)
        else:
            available.append(timing["arrival_time_ns"] is not None)
            valid.append(timing["topic"] not in camera_failures and timing["topic"] not in source_diagnostics)
    return {
        "observation.source_time": dict(names=keys, values=[
            (source - start) / 1e9 if source is not None else -1.0 for source in times
        ]),
        "observation.source_available": dict(names=keys, values=list(map(float, available))),
        "observation.source_valid": dict(names=keys, values=list(map(float, valid))),
        "observation.source_age": dict(names=keys, values=[
            (stamp - source) / 1e9 if source is not None else -1.0 for source in times
        ]),
        "observation.recording_time": dict(names=["seconds_since_first_log_time"], values=[(stamp - start) / 1e9]),
    }



def replay_source_stamp(value, message, *, camera=False):
    from ..joint_normalization import capture_time

    try:
        stamp = capture_time(value, message, verify_domain=False)
    except ValueError:
        stamp = None
    if stamp:
        if abs(stamp - message.log_time) <= 2_000_000_000:
            return stamp, "ros_header_stamp"
        if camera:
            return stamp, "ros_header_clock_mismatch"
    if camera:
        return None, "unavailable"
    return message.log_time, "mcap_log_time_fallback"



def capture_stamp(schema, channel, message, decoder, cfg, value=None):
    if cfg.normalization:
        from ..joint_normalization import capture_time

        return capture_time(value if value is not None else decoded(schema, channel, message, decoder), message)
    return message.log_time



def decoded(schema, channel, message, decoder):
    if channel.message_encoding == "json":
        return json.loads(message.data)
    return decoder.probe(
        message_encoding=channel.message_encoding,
        schema_encoding=schema.encoding,
        schema_name=ros_type(schema.name),
        schema_data=schema.data,
        message_data=message.data,
    )



def depth_contract(encoding, scale):
    return {
        "schema_version": "hc-depth-source/1",
        "encoding": encoding,
        "unit": "m" if scale == 1 else "mm" if scale == 0.001 else "source_unit",
        "scale_m_per_unit": scale,
        "invalid_values": [0],
        "invalid_nonfinite": True,
        "registered_to_rgb": None,
        "registration_evidence": "",
        "evidence": {
            "kind": "explicit_configuration",
            "reference": "robot MCAP processing configuration",
            "version": VERSION,
        },
    }



def short_gap_fills(timeline, samples, sample_times, nearest):
    """Return sparse per-frame repairs. Only aligned input values can be endpoints."""
    fills = {}
    last = {}
    for right, target in enumerate(timeline):
        pos = nearest(sample_times, target)
        if pos is None:
            continue
        source_stamp, sample = samples[pos]
        for axis, right_value in sample.items():
            previous = last.get(axis)
            last[axis] = (right, right_value, source_stamp)
            if previous is None:
                continue
            left, left_value, left_stamp = previous
            if not 1 <= right - left - 1 <= 2:
                continue
            for frame in range(left + 1, right):
                weight = (timeline[frame] - timeline[left]) / (target - timeline[left])
                value = (1.0 - weight) * left_value + weight * right_value
                evidence = {
                    "source": "linear_interpolation",
                    "left_frame": left,
                    "right_frame": right,
                    "left_source_timestamp_ns": left_stamp,
                    "right_source_timestamp_ns": source_stamp,
                }
                fills.setdefault(frame, {})[axis] = (value, evidence)
    return fills



class AlignedCameraFrames:
    """Keep small recordings in RAM and put excess pixels in an indexed scratch file."""

    def __init__(self, path, max_bytes=768 * 1024**2):
        self.path = path
        self.remaining = max_bytes
        self.memory = {}
        self.db = None

    def add(self, topic, stamp, sequence, pixels):
        key = (topic, stamp)
        if key in self.memory:
            return
        cost = pixels.nbytes + len(topic.encode()) + 256
        if self.db is None and cost <= self.remaining:
            owned = pixels.copy(order="C")
            owned.setflags(write=False)
            self.memory[key] = (sequence, owned)
            self.remaining -= cost
            return
        if self.db is None:
            self.db = sqlite3.connect(self.path)
            self.db.execute("CREATE TABLE frames(topic TEXT, stamp INTEGER, seq INTEGER, data BLOB, shape TEXT, dtype TEXT)")
        self.db.execute("INSERT INTO frames VALUES(?,?,?,?,?,?)", (
            topic, stamp, sequence, pixels.tobytes(), json.dumps(pixels.shape), pixels.dtype.str,
        ))

    def finish_writes(self):
        if self.db is not None:
            self.db.execute("CREATE INDEX frame_time ON frames(topic,stamp)")
            self.db.commit()

    def get(self, topic, stamp):
        cached = self.memory.get((topic, stamp))
        if cached is not None or self.db is None:
            return cached
        row = self.db.execute("SELECT seq,data,shape,dtype FROM frames WHERE topic=? AND stamp=? ORDER BY rowid LIMIT 1",
                              (topic, stamp)).fetchone()
        if row is None:
            return None
        seq, body, shape, dtype = row
        return seq, np.frombuffer(body, dtype=dtype).reshape(json.loads(shape))

    def release_memory(self):
        self.memory.clear()

    def close(self):
        self.release_memory()
        if self.db is not None:
            self.db.close()

