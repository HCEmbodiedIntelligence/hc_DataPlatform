"""Summarize the physical timing of rows selected by the OpenArm MCAP replay."""

import argparse
import json
import math
from collections import Counter
from pathlib import Path


def distribution(samples):
    if not samples:
        return {"samples": 0}
    values = sorted(samples)

    def percentile(fraction):
        rank = (len(values) - 1) * fraction
        lower, upper = math.floor(rank), math.ceil(rank)
        return round((values[lower] + (values[upper] - values[lower]) * (rank - lower)) / 1e6, 6)

    return {
        "samples": len(values),
        "p50_ms": percentile(0.50),
        "p95_ms": percentile(0.95),
        "max_ms": percentile(1.00),
        "over_50ms": sum(value > 50_000_000 for value in values),
    }


def summarize(directory):
    report = json.loads((directory / "report.json").read_bytes())
    samples = {"exposure_to_tick": [], "exposure_to_state_abs": [], "exposure_to_action_abs": []}
    first = None
    first_row_by_channel = {}
    counts = Counter()
    with (directory / "rows.jsonl").open() as stream:
        for index, line in enumerate(stream):
            row = json.loads(line)
            if row["frame_index"] != index:
                raise ValueError(f"Unexpected frame_index in {directory}, row {index}")
            tick = row["tick_ns"]
            sources = row["channels"]
            if any(packet["arrival_ns"] > tick for packet in sources.values()):
                raise ValueError(f"Source arrives after tick in {directory}, row {index}")
            if any(ready > tick for ready in row["ready_ns"].values()):
                raise ValueError(f"Camera buffer updated after tick in {directory}, row {index}")
            if report.get("start_policy") == "native":
                expected_elapsed = round(index * 1_000_000_000 / report["fps"])
                if abs(tick - report["start_ns"] - expected_elapsed) > 1:
                    raise ValueError(f"Native replay changed start or skipped a tick in {directory}, row {index}")
            for kind in sources:
                first_row_by_channel.setdefault(kind, index)
            for kind in ("left_hand", "right_hand"):
                if kind not in sources:
                    counts[f"rows_without_{kind}"] += 1
            counts["rows"] += 1
            exposure = sources["rgb"]["header_ns"]
            if exposure <= 0:
                counts["missing_rgb_header"] += 1
                continue
            age = tick - exposure
            samples["exposure_to_tick"].append(age)
            first_row = {"frame_index": index, "tick_ns": tick, "rgb_header_ns": exposure,
                         "exposure_to_tick_ms": age / 1e6}
            for kind in ("state", "action"):
                stamp = sources[kind]["header_ns"]
                if stamp <= 0:
                    counts[f"missing_{kind}_header"] += 1
                    continue
                delta = stamp - exposure
                samples[f"exposure_to_{kind}_abs"].append(abs(delta))
                first_row[f"{kind}_header_ns"] = stamp
                first_row[f"{kind}_minus_exposure_ms"] = delta / 1e6
            if index == 0:
                first = first_row
    if counts["rows"] != report["rows"]:
        raise ValueError(f"Trace and report row counts differ in {directory}")
    return {
        "start_ns": report["start_ns"],
        "first_tick_ns": report["first_tick_ns"],
        "last_tick_ns": report["last_tick_ns"],
        "counts": dict(counts),
        "first_row": first,
        "first_row_by_channel": first_row_by_channel,
        "timing": {key: distribution(values) for key, values in samples.items()},
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directories", nargs="+", type=Path)
    args = parser.parse_args()
    print(json.dumps([{"directory": str(path), **summarize(path)} for path in args.directories], indent=2))
