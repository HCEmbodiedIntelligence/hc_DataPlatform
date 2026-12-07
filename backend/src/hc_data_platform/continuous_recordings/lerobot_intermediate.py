"""Materialize a whole prepared recording as a single standard LeRobot v3 dataset."""

import errno
import hashlib
import io
import json
import os
import shutil
import tempfile
from contextlib import ExitStack
from itertools import groupby
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from mcap.reader import make_reader
from PIL import Image

from hc_data_platform.capture_schemes.schema import native_topic
from hc_data_platform.data_formats.feature_names import feature_names
from hc_data_platform.data_formats.lerobot_format import make_task_table
from hc_data_platform.data_formats.lerobot_layout import DATA_PATH, EPISODES_PATH, VIDEO_PATH
from hc_data_platform.data_formats.video import (
    RGB_STATISTICS_HISTOGRAM,
    inspect_depth_video,
    inspect_video,
)
from hc_data_platform.episode_store.models import canonical
from hc_data_platform.episode_store.statistics import (
    RECORDED_AXIS_STATS,
    Moments,
    write_recorded_axis_statistics,
)
from hc_data_platform.episode_store.validation import parquet_rows

VERSION = "hc-lerobot-intermediate/v1"
STANDARD = {
    "index": "int64",
    "frame_index": "int64",
    "episode_index": "int64",
    "task_index": "int64",
    "timestamp": "float32",
    "hc.timestamp_ns": "int64",
    "hc.sample_valid": "bool",
}


def _json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(canonical(value))


def _copy(src, dst):
    if not src.is_file() or src.is_symlink():
        raise ValueError(f"Missing or unsafe prepared asset {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(src, dst)
    except OSError as exc:
        if exc.errno not in (errno.EXDEV, errno.EPERM, errno.EOPNOTSUPP, errno.EACCES):
            raise
        shutil.copyfile(src, dst)


def _inside(root, relative):
    path = root / relative
    if (
        not Path(relative).is_relative_to(".")
        or ".." in Path(relative).parts
        or not path.resolve().is_relative_to(root.resolve())
    ):
        raise ValueError(f"Unsafe prepared asset path {relative}")
    return path


def _source_mapping(config, definitions):
    topics = {s["topic"] for s in config["sensors"]}
    mapping = {}
    for name, spec in definitions.items():
        if spec["dtype"] == "video":
            continue
        candidates = [native_topic(name), name]
        if name == "observation.state":
            candidates.append("/observation/state")
        elif name == "action":
            candidates.append("/action")
        topic = next((t for t in candidates if t in topics), None)
        if topic is None:
            raise ValueError(f"Prepared numerical feature has no declared sensor topic: {name}")
        mapping[name] = topic
    return mapping


def _numeric(value, spec):
    values = value.get("values") if isinstance(value, dict) else value
    axes = list(values) if isinstance(values, (list, tuple)) else [values]
    width = spec["shape"][0]
    if len(axes) != width or len(spec["shape"]) != 1:
        raise ValueError(f"Prepared value shape differs from {spec}")
    mask = value.get("validity") if isinstance(value, dict) else None
    valid = list(mask) if mask is not None else [v is not None for v in axes]
    if len(valid) != width:
        raise ValueError("Axis validity length differs from prepared value")
    # Floating missing values are readable by the stock torch collator; retain
    # an explicit per-axis mask to distinguish them from true zeroes.
    for index, item in enumerate(axes):
        if item is None:
            valid[index] = False
            if spec["dtype"].startswith("float"):
                axes[index] = np.nan
            elif spec["dtype"] == "bool":
                axes[index] = False
            else:
                axes[index] = 0
    return (axes[0] if width == 1 else axes), [bool(v) for v in valid]


def _native_positions(provenance):
    cfg = provenance["config"]
    definitions = provenance["output_features"]
    state, action = (definitions.get(name, {}) for name in ("observation.state", "action"))
    return (
        provenance.get("training_alignment") in {"lerobot-record-replay/2", "lerobot-record-replay/3"}
        and provenance.get("training_joint_values") == "recorded_positions_by_name/v1"
        and cfg.get("fps") == 30
        and cfg.get("state_topic") == "/observation/joint_states"
        and cfg.get("action_topic") == "/action/joint_states"
        and cfg.get("primary_camera") == "/observation/cameras/head/color/compressed"
        and {c.get("topic") for c in cfg.get("cameras", [])}
        == {
            "/observation/cameras/head/color/compressed",
            "/observation/cameras/head/depth/compressed",
        }
        and state.get("dtype") in {"float32", "float64"}
        and state.get("dtype") == action.get("dtype")
        and bool(state.get("names"))
        and state.get("names") == action.get("names")
        and len(set(state["names"])) == len(state["names"])
        and state["shape"] == action.get("shape") == [len(state["names"])]
    )


def _write_data(output, stage, config, provenance, checkpoint):
    declared = provenance["output_features"]
    numeric = _source_mapping(config, declared)
    features = {k: {**v, "names": v.get("names")} for k, v in declared.items()}
    physical_schema = {}
    if _native_positions(provenance):
        for name in ("observation.state", "action"):
            vec = features[name]
            width = vec["shape"][0]
            base_type = pa.from_numpy_dtype(vec["dtype"])
            physical_schema[name] = base_type if width == 1 else pa.list_(base_type, width)
            features[name] = {
                "dtype": "float32",
                "shape": [width],
                "names": [f"{axis}.pos" for axis in vec["names"]],
            }
    types = {}
    for name in numeric:
        spec = features[name]
        scalar = pa.from_numpy_dtype(spec["dtype"])
        types[name] = scalar if spec["shape"] == [1] else pa.list_(scalar, spec["shape"][0])
        if name.startswith("recorded.") and spec["dtype"].startswith("float"):
            spec["hc.missing_value"] = "ieee_nan"
        for key, dtype in ((f"hc.axis_validity.{name}", "string"), (f"hc.valid.{name}", "bool")):
            types[key] = pa.string() if dtype == "string" else pa.bool_()
            features[key] = dict(dtype=dtype, shape=[1], names=None)
    topics = {s["topic"] for s in config["sensors"]}
    audit = {
        t: feature_names([t])[t]
        for t in ("/metadata/source", "/openarm/capture_validity")
        if t in topics
    }
    for name in audit.values():
        features[name] = dict(dtype="string", shape=[1], names=None)
        types[name] = pa.string()
    for name, dtype in STANDARD.items():
        if name in features:
            raise ValueError(f"Prepared feature conflicts with standard column {name}")
        features[name] = dict(dtype=dtype, shape=[1], names=None)
        types[name] = pa.from_numpy_dtype(dtype)
    schema = pa.schema(list(types.items()))
    dest = stage / DATA_PATH
    dest.parent.mkdir(parents=True)
    moments = {k: Moments() for k in types if features[k]["dtype"] != "string"}
    rows = []

    def flush(writer):
        if not rows:
            return
        if physical_schema:
            original_writer.write_table(
                pa.Table.from_pylist(rows, schema=pa.schema(physical_schema))
            )
        batch = pa.Table.from_pylist(rows, schema=schema)
        writer.write_table(batch)
        for name, measure in moments.items():
            mask = (
                batch[f"hc.valid.{name}"].to_pylist()
                if name in numeric
                else [True] * batch.num_rows
            )
            values = [v for ok, v in zip(mask, batch[name].to_pylist(), strict=True) if ok]
            if values:
                measure.add(values)
        rows.clear()

    count = 0
    fps = provenance["config"]["fps"]
    with (
        (output / "sensors/robot.mcap").open("rb") as sensor,
        (output / "source/frames.jsonl").open() as trace,
        pq.ParquetWriter(dest, schema) as writer,
        ExitStack() as writers,
    ):
        if physical_schema:
            companion = stage / "hc/source_joint_values.parquet"
            companion.parent.mkdir(exist_ok=True)
            original_writer = writers.enter_context(
                pq.ParquetWriter(companion, pa.schema(physical_schema))
            )
        messages = make_reader(sensor, validate_crcs=True).iter_messages(
            topics=sorted(set(numeric.values()) | set(audit)), log_time_order=False
        )
        groups = groupby(messages, key=lambda member: member[2].sequence)
        for (index, group), line in zip(groups, trace, strict=True):
            checkpoint()
            entry = json.loads(line)
            if index != count or entry["source_frame"] != count:
                raise ValueError("Prepared sensor messages and source trace differ in frame order")
            values = {}
            for _, ch, msg in group:
                if ch.topic in values or msg.log_time != entry["offset_ns"]:
                    raise ValueError("Duplicate or mistimed prepared sensor field")
                values[ch.topic] = json.loads(msg.data)
            row = dict(
                index=index, frame_index=index, timestamp=index / fps, task_index=0, episode_index=0
            )
            # The HC timeline is an epoch; the acquisition/read times remain
            # independent columns and source receipts (real cycles may overrun).
            row["hc.timestamp_ns"] = provenance["source_origin_ns"] + entry["offset_ns"]
            row["hc.sample_valid"] = entry["valid"]
            for name, topic in numeric.items():
                row[name], mask = _numeric(values[topic], features[name])
                has_evidence = name not in {
                    "observation.source_time",
                    "observation.source_age",
                    "observation.source_valid",
                    "observation.source_available",
                    "observation.recording_time",
                }
                row[f"hc.axis_validity.{name}"] = canonical(mask if has_evidence else []).decode()
                row[f"hc.valid.{name}"] = all(mask)
            for topic, name in audit.items():
                row[name] = canonical(values[topic]).decode()
            rows.append(row)
            count += 1
            if len(rows) == 512:
                flush(writer)
        flush(writer)
    if not count or count != provenance["frames"]:
        raise ValueError("Prepared training frame count differs from the MCAP provenance")
    return features, {k: v.document() for k, v in moments.items() if v.count}


def _write_videos(output, stage, config, features, stats, episode, count, fps, checkpoint):
    media = (
        json.loads((output / "recording-media.json").read_bytes())["cameras"]
        if config.get("cameras")
        else {}
    )
    depth_records = {}
    seen = set()
    for camera in config.get("cameras", []):
        checkpoint()
        cid = camera["camera_id"]
        feature = feature_names([camera["topic"]], camera_topics=[camera["topic"]])[camera["topic"]]
        declaration = features[feature]
        item = media[cid]
        source = _inside(output, item["video_path"])
        dest = _inside(stage, VIDEO_PATH.format(video_key=feature, chunk_index=0, file_index=0))
        _copy(source, dest)
        if item["kind"] == "depth":
            prefix = _inside(output, item["evidence_path"])
            relative = f"hc/depth/{feature}"
            for src in prefix.rglob("*"):
                if src.is_file():
                    _copy(src, stage / relative / src.relative_to(prefix))
            profile = json.loads((prefix / "profile.json").read_text())["feature_info"]

            def masks(path=prefix / "validity/flags.parquet"):
                for row in parquet_rows(path):
                    with Image.open(io.BytesIO(row["flags_png"])) as image:
                        yield np.asarray(image) & 1 != 0

            actual, measured = inspect_depth_video(
                dest, frame_count=count, fps=fps, info=profile, masks=masks()
            )
            depth_records[feature] = {"evidence_path": relative}
        elif item["kind"] == "rgb":
            actual, measured = inspect_video(
                dest, frame_count=count, fps=fps, statistics_method=RGB_STATISTICS_HISTOGRAM
            )
        else:
            raise ValueError(f"Unsupported prepared camera kind {item['kind']}")
        if actual["shape"] != declaration["shape"]:
            raise ValueError(f"Encoded dimensions differ from prepared feature {feature}")
        features[feature] = {
            **declaration,
            **actual,
            "info": {**declaration.get("info", {}), **actual["info"]},
        }
        stats[feature] = measured
        for k, v in (
            ("chunk_index", 0),
            ("file_index", 0),
            ("from_timestamp", 0.0),
            ("to_timestamp", count / fps),
        ):
            episode[f"videos/{feature}/{k}"] = v
        seen.add(feature)
    if seen != {k for k, v in features.items() if v["dtype"] == "video"}:
        raise ValueError("Prepared recording did not supply every declared video feature")
    if depth_records:
        _json(stage / "hc/modalities.json", {"depth": depth_records})


def materialize_lerobot_intermediate(
    output: Path,
    config: dict,
    provenance: dict,
    *,
    checkpoint=lambda: None,
    task: str,
    robot_type: str,
) -> dict:
    """Build a v3 root from the already selected rows and already encoded videos."""
    output = Path(output)
    destination = output / "lerobot"
    count, fps = provenance["frames"], provenance["config"]["fps"]
    input_provenance = {k: v for k, v in provenance.items() if k != "lerobot_intermediate"}
    fingerprint = hashlib.sha256(
        canonical([config, input_provenance, task, robot_type])
    ).hexdigest()
    descriptor = dict(
        schema=VERSION,
        root="lerobot",
        format="lerobot_v3",
        frames=count,
        fps=fps,
        input_fingerprint=fingerprint,
    )
    if _native_positions(provenance):
        descriptor["joint_features"] = {
            "layout": "lerobot-openarm-position/v1",
            "source_values": "hc/source_joint_values.parquet",
            "source_features": {
                key: provenance["output_features"][key] for key in ("observation.state", "action")
            },
        }
    if destination.exists():
        if json.loads((destination / "hc/intermediate.json").read_bytes()) != descriptor:
            raise ValueError("Existing intermediate belongs to a different preparation")
        return descriptor
    checkpoint()
    with tempfile.TemporaryDirectory(prefix=".lerobot-", dir=output) as tmp:
        stage = Path(tmp) / "dataset"
        stage.mkdir()
        features, stats = _write_data(output, stage, config, provenance, checkpoint)
        episode = {
            "episode_index": 0,
            "tasks": [task],
            "length": count,
            "data/chunk_index": 0,
            "data/file_index": 0,
            "meta/episodes/chunk_index": 0,
            "meta/episodes/file_index": 0,
            "dataset_from_index": 0,
            "dataset_to_index": count,
        }
        _write_videos(output, stage, config, features, stats, episode, count, fps, checkpoint)
        for key, summary in stats.items():
            episode.update({f"stats/{key}/{field}": value for field, value in summary.items()})
        episodes = stage / EPISODES_PATH
        episodes.parent.mkdir(parents=True)
        pq.write_table(pa.Table.from_pylist([episode]), episodes)
        pq.write_table(make_task_table([task]), stage / "meta/tasks.parquet")
        info = {
            "codebase_version": "v3.0",
            "robot_type": robot_type,
            "fps": fps,
            "features": features,
            "total_episodes": 1,
            "total_frames": count,
            "total_tasks": 1,
            "chunks_size": 1000,
            "data_files_size_in_mb": 100,
            "video_files_size_in_mb": 500,
            "splits": {"train": "0:1"},
            "data_path": "data/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet",
            "video_path": VIDEO_PATH if config.get("cameras") else None,
        }
        _copy(output / "source/frames.jsonl", stage / "hc/recording/source_frames.jsonl")
        if any(k.startswith("recorded.") for k in features):
            write_recorded_axis_statistics(stage, features)
            info["hc.recorded_axis_statistics"] = RECORDED_AXIS_STATS
        _json(stage / "meta/stats.json", stats)
        _json(stage / "meta/info.json", info)
        _json(stage / "hc/intermediate.json", descriptor)
        checkpoint()
        stage.rename(destination)
    return descriptor
