"""Reconstruct the input available at each actual device read of a recorded CLI run."""
from bisect import bisect_right
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path

from mcap.reader import make_reader

from hc_data_platform.data_formats.depth_evidence import file_hash


SCHEMA = "native-cli-device-read-times/1"
TOPICS = {
    "state": "/observation/joint_states",
    "action": "/action/joint_states",
    "rgb": "/observation/cameras/head/color/compressed",
    "depth": "/observation/cameras/head/depth/compressed",
    "left_hand": "/action/left_hand/joint_states",
    "right_hand": "/action/right_hand/joint_states",
}
DEVICE_ORDER = ("state", "rgb", "depth", "action")


@dataclass
class CliReads:
    # Auxiliary hand evidence is sampled at the leader's call in this experiment.
    read_ns: dict
    cutoffs: dict

    def cutoff(self, topic):
        return self.cutoffs[topic]


@dataclass
class NativeCliTiming:
    rows: list
    evidence: dict
    raw_arrivals: list
    cache_updates: list

    def check_layout(self, cfg):
        if (cfg.state_topic != TOPICS["state"] or cfg.action_topic != TOPICS["action"]
                or {c.topic: c.kind for c in cfg.cameras} != {TOPICS[k]: k for k in ("rgb", "depth")}
                or any(list(cfg.layout(k)[0]) != self.evidence["axes"] for k in ("state", "action"))):
            raise ValueError("MCAP configuration differs from the recorded native CLI device layout")

    def delivered_ns(self, arrival):
        position = bisect_right(self.raw_arrivals, arrival) - 1
        if position < 0 or self.raw_arrivals[position] != arrival:
            raise ValueError("Camera cache publication is missing from the CLI delivery log")
        return self.cache_updates[position]

    @classmethod
    def load(cls, directory, raw, fps):
        directory = Path(directory)
        manifest_path = directory / "run.json"
        deliveries_path = directory / "deliveries.jsonl"
        reads_path = directory / "rows.jsonl"
        manifest = json.loads(manifest_path.read_bytes())
        digest = file_hash(raw)
        if manifest["raw_sha256"] != digest or manifest["fps"] != fps or manifest["frameset"] != "paired":
            raise ValueError("Native CLI receipt has a different MCAP, fps, or camera mode")
        if (manifest.get("schema") != "native-mcap-cli/v1" or manifest.get("input_error") is not None
                or manifest.get("upstream") != "b07adcc5e3ce42c26a248236dbb3571f84c28c43"):
            raise ValueError("Unsupported or incomplete native CLI recording")
        kinds = {topic: kind for kind, topic in TOPICS.items()}
        counts = dict.fromkeys(TOPICS, 0)
        raw_arrivals, updates = [], []
        with open(raw, "rb") as stream, deliveries_path.open() as deliveries:
            original = make_reader(stream, validate_crcs=True).iter_messages(topics=list(kinds))
            for (_, channel, msg), line in zip(original, deliveries, strict=True):
                receipt = json.loads(line)
                topic = channel.topic
                key = kinds[topic]
                identity = (key, topic, counts[key], msg.sequence, msg.log_time)
                if identity != tuple(receipt[k] for k in ("kind", "topic", "topic_index", "sequence", "arrival_ns")):
                    raise ValueError("Native CLI delivery differs from the ordered raw MCAP")
                counts[key] += 1
                published = receipt["mapped_ns"]
                if type(published) is not int or published < msg.log_time or (updates and published < updates[-1]):
                    raise ValueError("Invalid native CLI delivery time")
                raw_arrivals.append(msg.log_time)
                updates.append(published)
        if not all(counts[k] for k in DEVICE_ORDER):
            raise ValueError("Incomplete native CLI device inputs")
        rows = []
        trace_hash = hashlib.sha256()
        with reads_path.open() as lines:
            for index, line in enumerate(lines):
                entry = json.loads(line)
                clocks = entry["read_ns"]
                instants = [clocks[k] for k in DEVICE_ORDER]
                if (entry["frame_index"] != index or any(type(t) is not int for t in instants)
                        or instants != sorted(instants) or (rows and instants[0] <= rows[-1].read_ns["action"])):
                    raise ValueError("Invalid native CLI device read order")
                cutoffs = {}
                for kind, topic in TOPICS.items():
                    read = clocks[kind if kind in DEVICE_ORDER else "action"]
                    pos = bisect_right(updates, read) - 1
                    if pos < 0:
                        raise ValueError("A recorded native CLI row precedes the first device delivery")
                    if updates[pos] == read:
                        raise ValueError("Read and delivery tie requires an explicit event order")
                    if pos + 1 < len(updates) and raw_arrivals[pos] == raw_arrivals[pos+1]:
                        raise ValueError("Read splits simultaneous raw messages; replay cannot resolve this cutoff")
                    cutoffs[topic] = raw_arrivals[pos]
                rows.append(CliReads(dict(zip(DEVICE_ORDER, instants, strict=True)), cutoffs))
                trace_hash.update(json.dumps([index, *instants], separators=(",", ":")).encode() + b"\n")
        if len(updates) != manifest["delivery_count"] or len(rows) != manifest["rows"]:
            raise ValueError("Native CLI receipt counts differ from the run manifest")
        if not rows:
            raise ValueError("Native CLI receipt has no successfully recorded rows")
        evidence = dict(schema=SCHEMA, raw_sha256=digest, manifest_sha256=file_hash(manifest_path),
                        deliveries_sha256=file_hash(deliveries_path), read_instants_sha256=trace_hash.hexdigest(),
                        upstream=manifest["upstream"], axes=manifest["axes"], fps=fps,
                        frameset="paired", rows=len(rows), message_counts=counts)
        return cls(rows, evidence, raw_arrivals, updates)
