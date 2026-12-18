"""Compare an original stock LeRobot dataset and a separately reopened dataset directory."""

import argparse
import hashlib
import json
from itertools import zip_longest
from pathlib import Path
from types import SimpleNamespace

import av
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from compare_openarm_training_rows import compare as compare_training_rows

COLUMNS = (
    "index",
    "frame_index",
    "episode_index",
    "task_index",
    "timestamp",
    "observation.state",
    "action",
)


def inventory(root):
    result = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError(f"Dataset includes a symlink: {path.relative_to(root)}")
        if path.is_file():
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            result[path.relative_to(root).as_posix()] = {
                "size": path.stat().st_size,
                "sha256": digest,
            }
    return result


def training_columns(root):
    paths = sorted((root / "data").rglob("*.parquet"))
    if not paths:
        raise ValueError("No data Parquet files")
    return pa.concat_tables(
        [pq.read_table(path, columns=list(COLUMNS)) for path in paths]
    )


def arrow_columns(a, b, infos):
    left, right = training_columns(a), training_columns(b)
    count = min(len(left), len(right))
    report = {}
    for key in COLUMNS:
        x, y = left[key], right[key]
        equal = x.type.equals(y.type) and x.equals(y)
        different = (
            0
            if equal
            else sum(
                not first.equals(second)
                for first, second in zip(
                    x.slice(0, count), y.slice(0, count), strict=True
                )
            )
        )
        same_feature = infos[0]["features"][key] == infos[1]["features"][key]
        report[key] = {
            "equal": equal and same_feature,
            "same_feature_definition": same_feature,
            "types": [str(x.type), str(y.type)],
            "different_common_rows": different,
        }
    return {
        "rows": [len(left), len(right)],
        "columns": report,
        "equal": len(left) == len(right)
        and all(item["equal"] for item in report.values()),
    }


def decoded_video_files(root, feature):
    paths = sorted((root / "videos" / feature).rglob("*.mp4"))
    if not paths:
        raise ValueError(f"Missing videos/{feature}")
    for path in paths:
        with av.open(str(path)) as container:
            for frame in container.decode(video=0):
                yield path.relative_to(root).as_posix(), frame


def compare_media(a, b, infos):
    def videos(info):
        return {key for key, val in info["features"].items() if val["dtype"] == "video"}

    keys = [videos(i) for i in infos]
    result = {}
    for key in sorted(keys[0] & keys[1]):
        spec = infos[0]["features"][key].get("info", {})
        depth = spec.get("is_depth_map") or spec.get("video.is_depth_map")
        counts = [0, 0]
        pixels = pts = pts_units = formats = 0
        first_diff = None
        for index, (x, y) in enumerate(
            zip_longest(decoded_video_files(a, key), decoded_video_files(b, key))
        ):
            counts[0] += x is not None
            counts[1] += y is not None
            if x is None or y is None:
                if first_diff is None:
                    first_diff = index
                continue
            lx, fx = x
            ly, fy = y
            if fx.pts is None or fy.pts is None:
                raise ValueError(f"{key} contains a frame without PTS")
            mismatch_format = fx.format.name != fy.format.name
            mismatch_time = lx != ly or fx.pts * fx.time_base != fy.pts * fy.time_base
            mismatch_pts_units = (fx.pts, fx.time_base) != (fy.pts, fy.time_base)
            px = fx.to_ndarray() if depth else fx.to_ndarray(format="rgb24")
            py = fy.to_ndarray() if depth else fy.to_ndarray(format="rgb24")
            mismatch_pixels = px.dtype != py.dtype or not np.array_equal(px, py)
            formats += mismatch_format
            pts += mismatch_time
            pts_units += mismatch_pts_units
            pixels += mismatch_pixels
            if first_diff is None and (
                mismatch_format
                or mismatch_time
                or mismatch_pts_units
                or mismatch_pixels
            ):
                first_diff = index
        complete = all(
            n == info["total_frames"] for n, info in zip(counts, infos, strict=True)
        )
        result[key] = {
            "frames": counts,
            "first_different_frame": first_diff,
            "pixel_difference_frames": pixels,
            "presentation_time_difference_frames": pts,
            "pts_or_timebase_difference_frames": pts_units,
            "pixel_format_difference_frames": formats,
            "matches_declared_count": complete,
            "equal": complete and counts[0] == counts[1] and first_diff is None,
        }
    return {
        "camera_keys": [sorted(s) for s in keys],
        "streams": result,
        "equal": keys[0] == keys[1] and all(v["equal"] for v in result.values()),
    }


def compare(reference, reopened, *, batch_size):
    a, b = (p.resolve(strict=True) for p in (reference, reopened))
    if a == b:
        raise ValueError("Use two distinct dataset roots")
    inventories = [inventory(r) for r in (a, b)]
    left, right = inventories
    common = set(left) & set(right)
    different = sorted(p for p in common if left[p] != right[p])
    shared_inodes = sorted(p for p in common if (a / p).samefile(b / p))
    files = {
        "reference": left,
        "reopened": right,
        "only_reference": sorted(set(left) - set(right)),
        "only_reopened": sorted(set(right) - set(left)),
        "different": different,
        "shared_inode_files": shared_inodes,
        "independent_files": not shared_inodes,
        "equal": left == right,
    }
    infos = [json.loads((r / "meta/info.json").read_bytes()) for r in (a, b)]
    arrow = arrow_columns(a, b, infos)
    tasks = [pq.read_table(r / "meta/tasks.parquet") for r in (a, b)]
    same_tasks = tasks[0].equals(tasks[1], check_metadata=True)
    videos = compare_media(a, b, infos)
    training = compare_training_rows(
        SimpleNamespace(
            reference=a,
            platform=b,
            batch_size=batch_size,
            batch_index=None,
            axes=infos[0]["features"]["action"]["shape"][0],
        )
    )
    equal = (
        files["equal"]
        and not shared_inodes
        and arrow["equal"]
        and same_tasks
        and videos["equal"]
        and training["status"] == "IDENTICAL"
    )
    return {
        "status": "IDENTICAL" if equal else "DIFFERENT",
        "files": files,
        "arrow": arrow,
        "task_table_equal": same_tasks,
        "videos": videos,
        "official_reader": training,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reference", type=Path)
    parser.add_argument("reopened", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--batch-size", type=int, default=4)
    args = parser.parse_args()
    reportpath = args.output.resolve()
    if any(
        reportpath.is_relative_to(p.resolve()) for p in (args.reference, args.reopened)
    ):
        parser.error("Write the comparison report outside both datasets")
    try:
        report = compare(args.reference, args.reopened, batch_size=args.batch_size)
    except Exception as e:  # noqa: BLE001 -- persist upstream reader errors in the report.
        report = {"status": "ERROR", "error_type": type(e).__name__, "error": str(e)}
    args.output.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")
    print(report["status"], reportpath)
    return {"IDENTICAL": 0, "DIFFERENT": 1, "ERROR": 2}[report["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
