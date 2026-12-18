"""Compare training tensors from two local datasets with the pinned upstream LeRobot reader.

    python compare_openarm_training_rows.py REFERENCE PLATFORM --output report.json
    python compare_openarm_training_rows.py REFERENCE PLATFORM --batch-size 8 --batch-index 2

Both DataLoaders use their standard collator and read all dataset columns. The default
compares every row. Exit codes are 0 for identical requested values, 1 for differences,
and 2 for an incompatible reader, unreadable dataset, or invalid request.
"""

import argparse
import hashlib
import importlib
import json
import os
from pathlib import Path

os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("HF_DATASETS_OFFLINE", "1")

import av
import torch
from torch.utils.data import DataLoader, Subset

UPSTREAM = "b07adcc5e3ce42c26a248236dbb3571f84c28c43"
BLOBS = {
    "lerobot_dataset": "d712f6339e0b7ecdf92f49f2a2978e14b5a2bcc8",
    "dataset_reader": "164b5f0497fc31fea7f8b217b9054b581612303b",
    "dataset_metadata": "ba498762c2345bc86c35a16b8fcc69d5ad9f6fcc",
    "io_utils": "dbc07008d8d60bd9723fe4fc9ee028c8bb0befaa",
    "video_utils": "cdc9b79857346277a3e0ceb93486bfd4993c2cf7",
}
VECTORS = ("observation.state", "action")


def check_reader():
    for module, expected in BLOBS.items():
        path = Path(importlib.import_module(f"lerobot.datasets.{module}").__file__)
        content = path.read_bytes()
        blob = hashlib.sha1(
            b"blob " + str(len(content)).encode() + b"\0" + content
        ).hexdigest()
        if blob != expected:
            raise ValueError(
                f"reader source differs from upstream {UPSTREAM}: {path} ({blob})"
            )


def read(root, label):
    from lerobot.datasets.lerobot_dataset import LeRobotDataset

    root = root.resolve(strict=True)
    if not (root / "meta/info.json").is_file():
        raise ValueError(f"expected a LeRobot dataset root with meta/info.json: {root}")
    return LeRobotDataset(
        f"local/{label}", root=root, video_backend="pyav", depth_output_unit="mm"
    )


def difference_stats(unit):
    return {
        "unit": unit,
        "frames": 0,
        "differing_frames": 0,
        "differing_elements": 0,
        "nonfinite_mismatches": 0,
        "shape_mismatch_frames": 0,
        "dtype_mismatch_frames": 0,
        "max_finite_abs_diff": None,
        "first_differing_dataset_index": None,
    }


def compare_tensor(ref, actual, stats, start, rgb=False, as_float32=False):
    stats["returned_dtypes"] = {
        "reference": str(ref.dtype),
        "platform": str(actual.dtype),
    }
    n = len(ref)
    stats["frames"] += n
    if ref.shape != actual.shape:
        stats["shape_mismatch_frames"] += n
        stats["differing_frames"] += n
        if stats["first_differing_dataset_index"] is None:
            stats["first_differing_dataset_index"] = start
        return
    dtype_diff = ref.dtype != actual.dtype
    stats["dtype_mismatch_frames"] += n if dtype_diff else 0
    if as_float32:
        ref, actual = ref.float(), actual.float()
    for j, (left, right) in enumerate(zip(ref, actual, strict=True)):
        # Compare the values the learner actually receives, with matching NaN masks.
        equal = left == right
        if left.is_floating_point() or right.is_floating_point():
            equal |= torch.isnan(left) & torch.isnan(right)
        different = int(torch.count_nonzero(~equal))
        stats["differing_elements"] += different
        if different or (dtype_diff and not as_float32):
            stats["differing_frames"] += 1
            if stats["first_differing_dataset_index"] is None:
                stats["first_differing_dataset_index"] = start + j
        finite = torch.isfinite(left) & torch.isfinite(right)
        stats["nonfinite_mismatches"] += int(torch.count_nonzero(~finite & ~equal))
        if finite.any():
            if finite.all():
                a, b = left, right
            else:
                a, b = left[finite], right[finite]
            maximum = float((a.to(torch.float64) - b.to(torch.float64)).abs().max())
            previous = stats["max_finite_abs_diff"]
            stats["max_finite_abs_diff"] = (
                maximum if previous is None else max(previous, maximum)
            )
            if rgb:
                stats["max_abs_diff_x255"] = 255 * stats["max_finite_abs_diff"]


def count_nan_axes(batch, audit):
    for key, values in batch.items():
        if (
            not torch.is_tensor(values)
            or not values.is_floating_point()
            or values.ndim != 2
        ):
            continue
        counts = torch.isnan(values).sum(dim=0)
        if counts.any():
            totals = audit.setdefault(key, [0] * len(counts))
            for axis, count in enumerate(counts.tolist()):
                totals[axis] += count


def compare(args):
    check_reader()
    torch.set_num_threads(1)
    gold, candidate = (
        read(args.reference, "official-reference"),
        read(args.platform, "platform-episode"),
    )
    sources = {"reference": gold, "platform": candidate}
    lengths = {name: len(ds) for name, ds in sources.items()}
    n = min(lengths.values())
    if n < 1 or args.batch_size < 1 or args.axes < 1:
        raise ValueError(
            "datasets, batch size and expected number of axes must be nonempty and positive"
        )
    start = args.batch_size * args.batch_index if args.batch_index is not None else 0
    if not 0 <= start < n:
        raise ValueError(
            f"batch index {args.batch_index} outside common range of {n} rows"
        )
    stop = min(start + args.batch_size, n) if args.batch_index is not None else n
    cams = {name: set(ds.meta.camera_keys) for name, ds in sources.items()}
    depths = {name: set(ds.meta.depth_keys) for name, ds in sources.items()}
    schema_issues = []
    if (
        cams["reference"] != cams["platform"]
        or depths["reference"] != depths["platform"]
    ):
        schema_issues.append("camera names or depth declarations differ")
    axes = {key: {} for key in VECTORS}
    vector_storage = {key: {} for key in VECTORS}
    for key in VECTORS:
        for name, ds in sources.items():
            feature = ds.meta.features[key]
            axes[key][name] = feature.get("names")
            vector_storage[key][name] = feature["dtype"]
            if tuple(feature["shape"]) != (args.axes,) or feature["dtype"] not in {
                "float32",
                "float64",
            }:
                schema_issues.append(
                    f"{name} {key}: expected {args.axes} floating axes"
                )

        def physical(names):
            return (
                [n.removesuffix(".pos") for n in names]
                if isinstance(names, list)
                else names
            )

        if physical(axes[key]["reference"]) != physical(axes[key]["platform"]):
            schema_issues.append(f"{key} axis order/names differ")
    common = sorted(cams["reference"] & cams["platform"])
    units = {
        "episode_index": "index",
        "frame_index": "index",
        "timestamp": "seconds",
        "observation.state": "float32 recorded units",
        "action": "float32 recorded units",
    }
    units.update(
        {k: "mm" if k in depths["reference"] else "RGB tensor 0..1" for k in common}
    )
    stats = {key: difference_stats(unit) for key, unit in units.items()}
    audit = {name: {} for name in sources}
    loaders = [
        DataLoader(
            Subset(ds, range(start, stop)),
            batch_size=args.batch_size,
            shuffle=False,
            num_workers=0,
        )
        for ds in sources.values()
    ]
    pos = start
    for reference, platform in zip(*loaders, strict=True):
        for name, batch in (("reference", reference), ("platform", platform)):
            count_nan_axes(batch, audit[name])
        for key in units:
            compare_tensor(
                reference[key],
                platform[key],
                stats[key],
                pos,
                rgb=key in common and key not in depths["reference"],
                as_float32=key in VECTORS,
            )
        pos += len(reference["frame_index"])
    if pos != stop:
        raise ValueError(f"expected to finish at row {stop}, reader stopped at {pos}")
    different = (
        lengths["reference"] != lengths["platform"]
        or schema_issues
        or any(field["differing_frames"] for field in stats.values())
    )
    return {
        "status": "DIFFERENT" if different else "IDENTICAL",
        "reader_commit": UPSTREAM,
        "torch": str(torch.__version__),
        "pyav": av.__version__,
        "backend": "pyav",
        "depth_output_unit": "mm",
        "batch_size": args.batch_size,
        "roots": {k: str(ds.root) for k, ds in sources.items()},
        "total_rows": lengths,
        "checked_dataset_range": [start, stop],
        "checked_rows": stop - start,
        "unpaired_rows": {name: count - n for name, count in lengths.items()},
        "camera_keys": {k: sorted(v) for k, v in cams.items()},
        "axes": axes,
        "vector_storage_dtypes": vector_storage,
        "schema_issues": schema_issues,
        "fields": stats,
        "nan_counts_by_axis": audit,
    }


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("reference", type=Path)
    parser.add_argument("platform", type=Path)
    parser.add_argument(
        "--output", type=Path, help="also write the JSON report to this path"
    )
    parser.add_argument("--batch-size", type=int, default=4)
    parser.add_argument(
        "--batch-index", type=int, help="compare just this zero-based batch"
    )
    parser.add_argument(
        "--axes",
        type=int,
        default=17,
        help="required state and action width (default 17)",
    )
    args = parser.parse_args()
    try:
        report = compare(args)
    except Exception as exc:  # noqa: BLE001 -- preserve upstream reader and collator errors in JSON
        report = {
            "status": "ERROR",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
    result = json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    if args.output:
        args.output.write_text(result, encoding="utf-8")
    print(result, end="")
    return {"IDENTICAL": 0, "DIFFERENT": 1, "ERROR": 2}[report["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
