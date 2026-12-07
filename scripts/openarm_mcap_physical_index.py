"""Link recorded numeric references to MCAP file-order identities without replaying an episode."""

import json
from collections import Counter, defaultdict
from pathlib import Path

from mcap.reader import NonSeekingReader
from mcap_ros2.decoder import DecoderFactory


NUMERIC_TOPICS = (
    "/observation/joint_states",
    "/action/joint_states",
    "/action/left_hand/joint_states",
    "/action/right_hand/joint_states",
)
KEY_FIELDS = ("topic", "sequence", "arrival_ns", "header_ns")


def _field(obj, name):
    return obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)


def _header_ns(payload):
    stamp = _field(_field(payload, "header"), "stamp")
    sec, ns = _field(stamp, "sec"), _field(stamp, "nanosec")
    if type(sec) is not int or type(ns) is not int or sec < 0 or not 0 <= ns < 10**9:
        return None
    return sec * 10**9 + ns


def independently_index_sources(raw_path, topics=None):
    """Scan every MCAP Message in physical order; decode headers only for requested topics.

    Both ordinals are zero-based. The global count includes unrelated channels. A topic
    ordinal includes all messages with that topic name, even if channel IDs change.
    Values are lists so duplicate observations of the same four-field identity survive.
    """
    selected = set(NUMERIC_TOPICS if topics is None else topics)
    per_topic = Counter()
    matches = defaultdict(list)
    decoder_factory = DecoderFactory()
    decoders = {}
    with Path(raw_path).open("rb") as stream:
        reader = NonSeekingReader(stream, validate_crcs=True)
        for global_index, (schema, channel, msg) in enumerate(reader.iter_messages(log_time_order=False)):
            topic = channel.topic
            if topic not in selected:
                continue
            if channel.message_encoding == "json":
                payload = json.loads(msg.data)
            else:
                if channel.id not in decoders:
                    decode = decoder_factory.decoder_for(channel.message_encoding, schema)
                    if decode is None:
                        raise ValueError(f"Unsupported numeric message encoding on {topic}: {channel.message_encoding}")
                    decoders[channel.id] = decode
                payload = decoders[channel.id](msg.data)
            source = {
                "topic": topic, "sequence": msg.sequence, "arrival_ns": msg.log_time,
                "header_ns": _header_ns(payload), "publish_ns": msg.publish_time,
                "message_index": global_index, "topic_index": per_topic[topic],
            }
            per_topic[topic] += 1
            key = tuple(source[name] for name in KEY_FIELDS)
            matches[key].append(source)
    return dict(matches)


def match_reference_source(index, source):
    """Resolve a prior gold row without treating its arrival-order topic_index as a file ordinal."""
    key = tuple(source[name] for name in KEY_FIELDS)
    candidates = index.get(key, [])
    if not candidates:
        return {"status": "missing", "candidates": []}
    return {"status": "unique" if len(candidates) == 1 else "ambiguous", "candidates": candidates}

