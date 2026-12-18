"""Compare how two native runs group original MCAP messages, irrespective of output frame index."""

import argparse
import json
from collections import Counter
from pathlib import Path

STREAMS = ("rgb", "depth", "state", "action")


def source_rows(root):
    run = json.loads((root / "run.json").read_bytes())
    rows = []
    with (root / "rows.jsonl").open() as trace:
        for index, line in enumerate(trace):
            entry = json.loads(line)
            if entry["frame_index"] != index:
                raise ValueError("Non-contiguous native frame indices")
            # topic_index identifies the occurrence in this exact raw MCAP even when
            # the publisher repeats a sequence or sends identical bytes twice.
            rows.append(tuple((channel["topic"], channel["topic_index"]) for channel in
                              (entry["channels"][k] for k in STREAMS)))
    if run.get("input_error") is not None or len(rows) != run["rows"] or not rows:
        raise ValueError("Incomplete native run")
    return run["raw_sha256"], rows


def matches(original, accelerated):
    def counted(rows, indices):
        return Counter(tuple(row[k] for k in indices) for row in rows)
    def overlap(indices):
        return sum((counted(original, indices) & counted(accelerated, indices)).values())
    return {
        "reference_rows": len(original),
        "comparison_rows": len(accelerated),
        "common_rows_by_index": min(len(original), len(accelerated)),
        "identical_four_sources_at_same_index": sum(left == right for left, right in zip(original, accelerated)),
        "rgbd_source_pairs_in_both_runs_at_any_index": overlap((0, 1)),
        "four_sources_in_both_runs_at_any_index": overlap((0, 1, 2, 3)),
        "per_stream_matches_at_any_index": {key: overlap((i,)) for i, key in enumerate(STREAMS)},
    }


def compare_dirs(reference, comparison):
    origin, original = source_rows(reference)
    other, accelerated = source_rows(comparison)
    if origin != other:
        raise ValueError("Both native recordings must use the same original MCAP")
    return matches(original, accelerated)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reference", type=Path)
    parser.add_argument("comparison", type=Path)
    args = parser.parse_args()
    print(json.dumps(compare_dirs(args.reference, args.comparison), indent=2))
