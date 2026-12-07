"""Compare a prepared MCAP recording and its committed training rows to an independent reference."""
import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np
import pyarrow.parquet as pq
from mcap.reader import make_reader


def read_rows(path):
    with path.open() as stream:
        return [json.loads(line) for line in stream]


def verify(reference, prepared, package=None, raw=None):
    ref = read_rows(reference / "rows.jsonl")
    contract = json.loads((reference / "report.json").read_bytes())
    axes, fps = contract["axes"], contract["fps"]
    indexed = None
    if raw is not None:
        from openarm_mcap_physical_index import independently_index_sources, match_reference_source

        numeric = {"state", "action", "left_hand", "right_hand"}
        topics = {source["topic"] for row in ref for key, source in row["channels"].items() if key in numeric}
        indexed = independently_index_sources(raw, topics)
    actual = read_rows(prepared / "source/frames.jsonl")
    vectors = defaultdict(dict)
    vector_keys = {"/action": "action", "/observation/state": "observation.state"}
    with (prepared / "sensors/robot.mcap").open("rb") as stream:
        for _, channel, msg in make_reader(stream, validate_crcs=True).iter_messages(topics=list(vector_keys)):
            key = vector_keys[channel.topic]
            if key in vectors[msg.sequence]:
                raise ValueError(f"Duplicate vector for frame {msg.sequence} topic {channel.topic}")
            vectors[msg.sequence][key] = json.loads(msg.data)
    faults, checks, examples = Counter(), Counter(), {}
    def check(name, index, matches):
        checks[name] += 1
        if not matches:
            faults[name] += 1
            if len(examples.setdefault(name, [])) < 5:
                examples[name].append(index)

    check("number_of_rows", -1, len(ref) == len(actual) == len(vectors))
    for index, (row, frame) in enumerate(zip(ref, actual)):
        capture = frame["row"]
        check("frame_index", index, row["frame_index"] == index == frame["source_frame"])
        check("target_time", index, row["tick_ns"] == capture["target_time_ns"])
        for kind, camera in (("rgb", "head"), ("depth", "head_depth")):
            src = row["channels"][kind]
            meta = capture["camera_timing"][camera]
            fields = (("topic", "topic"), ("frame_id", "frame_id"), ("source_sequence", "sequence"),
                      ("arrival_time_ns", "arrival_ns"), ("source_timestamp_ns", "header_ns"))
            check(kind + "_source", index, all(meta.get(k) == src[v] for k, v in fields))
            check(kind + "_cache_ready", index, meta["cache_ready_time_ns"] == row["ready_ns"][kind])
            check(kind + "_pixels", index, meta["source_pixel_sha256"] == row["pixel_sha256"][kind])
        for key, kind in (("action", "action"), ("observation.state", "state")):
            src = row["channels"][kind]
            value = vectors[index][key]
            check(kind + "_source", index, (value.get("source_topic"), value.get("arrival_time_ns"), value.get("source_timestamp_ns")) ==
                  (src["topic"], src["arrival_ns"], src["header_ns"]))
            check(kind + "_axis_names", index, value["names"] == axes)
            check(kind + "_values", index, np.array_equal(value["values"], row[key]))
    if package is not None:
        definitions = json.loads((package / "meta/info.json").read_bytes())["features"]
        files = sorted((package / "data").rglob("*.parquet"))
        disk = (r for file in files for batch in pq.ParquetFile(file).iter_batches(batch_size=16) for r in batch.to_pylist())
        wrote = 0
        for index, saved in enumerate(disk):
            wrote += 1
            if index >= len(ref):
                continue
            row = ref[index]
            check("dataset_index", index, saved["frame_index"] == index)
            check("dataset_timestamp", index, abs(saved["timestamp"] - index / fps) < 1e-5)
            for key, kind in (("action", "action"), ("observation.state", "state")):
                check("dataset_" + kind, index, np.array_equal(np.asarray(saved[key], dtype=np.float32), np.asarray(row[key], dtype=np.float32)))
                check("dataset_" + kind + "_source_precision", index, np.array_equal(saved[key], row[key]))
            physical = json.loads(saved["hc.source.metadata.source"])["physical_numeric_sources"]
            for key, kind in (("action", "action"), ("observation.state", "state"),
                              ("action.hand.left", "left_hand"), ("action.hand.right", "right_hand")):
                source = row["channels"].get(kind)
                if source is None:
                    continue
                selected = physical[key]
                identity = ("topic", "arrival_ns", "header_ns", "sequence")
                check("dataset_" + kind + "_selected_message", index,
                      all(selected[field] == source[field] for field in identity))
                if indexed is not None:
                    found = match_reference_source(indexed, source)
                    unique = found["status"] == "unique"
                    check("raw_" + kind + "_identity_unique", index, unique)
                    if unique:
                        original = found["candidates"][0]
                        check("raw_" + kind + "_file_indices", index,
                              all(selected[k] == original[k] for k in ("message_index", "topic_index")))
            for side, axis in (("left", "L_ban"), ("right", "R_ban")):
                hand = row["channels"].get(side + "_hand")
                if hand is None:
                    continue
                expected = dict(zip(hand["names"], hand["values"], strict=True))
                check("dataset_" + side + "_hand", index, np.array_equal(np.asarray(saved["action.hand." + side]).reshape(-1), [expected[axis]]))
                feature = "recorded.action.hand." + side + ".position"
                if feature in saved:
                    finger_axes = definitions[feature]["names"]
                    check("dataset_" + side + "_hand_extra", index, saved[feature] == [expected[name] for name in finger_axes])
        check("dataset_count", -1, wrote == len(ref))
    result = {"rows": len(ref), "prepared_rows": len(actual), "checks": dict(checks),
              "mismatches": dict(faults), "example_indices": examples}
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reference", type=Path)
    parser.add_argument("prepared", type=Path)
    parser.add_argument("--package", type=Path)
    parser.add_argument("--raw", type=Path, help="original MCAP for checking physical message indices")
    args = parser.parse_args()
    result = verify(args.reference, args.prepared, args.package, args.raw)
    print(json.dumps(result, sort_keys=True))
    raise SystemExit(bool(result["mismatches"]))
