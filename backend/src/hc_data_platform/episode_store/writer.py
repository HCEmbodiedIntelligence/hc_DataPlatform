"""Bounded-memory single-Episode v3 writer, sharing existing exporter contracts."""

from __future__ import annotations

import io
import pickle
import shutil
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from pathlib import Path
from tempfile import SpooledTemporaryFile
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from PIL import Image

from hc_data_platform.core.ingest_timing import timed
from hc_data_platform.data_formats.arrow import feature_type, lerobot_value
from hc_data_platform.data_formats.feature_names import feature_names
from hc_data_platform.data_formats.lerobot_layout import (
    DATA_PATH,
    EPISODES_PATH,
    VIDEO_PATH,
)
from hc_data_platform.data_formats.video import inspect_depth_video, inspect_video

from .models import PackageInput, canonical
from .prepared_assets import PreparedAssets
from .scope import assert_scope
from .statistics import Moments as Moments
from .validation import parquet_rows, validate_package


def write_json(root, path, value):
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_bytes(canonical(value))


def capture_value(value, enabled):
    if (
        enabled
        and isinstance(value, dict)
        and set(value)
        <= {"values", "names", "units", "source_origins", "validity", "source_timestamp_ns",
            "nearest_source_timestamp_ns", "alignment_reference_timestamp_ns", "source_topic",
            "arrival_time_ns", "available_time_ns",
            "action_origin", "source_frame", "state_reference_timestamp_ns"}
        and isinstance(value.get("values"), list)
        and value["values"]
        and all(v is None or (type(v) in (int, float) and np.isfinite(v)) for v in value["values"])
    ):
        return value["values"], {
            "encoding": "vector",
            "value_key": "values",
            "names": value.get("names"),
            "units": value.get("units"),
        }
    return lerobot_value(value)


def capture_type(value, encoding, name, enabled):
    if (
        enabled
        and name in {"/observation/state", "/action"}
        and encoding
        and encoding.get("encoding") == "vector"
    ):
        return pa.list_(pa.float64(), len(value)), "float64", (len(value),)
    if enabled and name == "source.timestamp_ns" and value is None:
        return pa.int64(), "int64", ()
    return feature_type(value, pa)


def missing_value(value):
    return (
        value is None
        or isinstance(value, (list, tuple))
        and any(missing_value(item) for item in value)
    )


def typed_stream(steps, contract, capture_values, cameras, camera_topics):
    """Infer absent initial scalars/vectors without retaining a long gap in RAM.

    The first yielded record is a schema prototype only. Subsequent records are
    the original rows, including the unavailable prefix, for audit/media mapping.
    The private spool contains objects written by this function, never input files.
    """
    iterator = iter(steps)
    first = next(iterator, None)
    if first is None:
        return
    mapping = feature_names(sorted(first.modalities), camera_topics=camera_topics)
    missing = {name for name, value in first.modalities.items()
               if mapping[name] not in cameras and not contract.get("features", {}).get(mapping[name])
               and missing_value(capture_value(value, capture_values)[0])}
    if not missing:
        yield first
        yield first
        yield from iterator
        return
    values = dict(first.modalities)
    with SpooledTemporaryFile(max_size=1024**2) as spool:
        pickle.dump(first, spool)
        for row in iterator:
            pickle.dump(row, spool)
            for name in tuple(missing):
                value = row.modalities.get(name)
                if row.valid.get(name, False) and not missing_value(capture_value(value, capture_values)[0]):
                    values[name] = value
                    missing.remove(name)
            if not missing:
                break
        if missing:
            raise ValueError(f"no usable values to infer feature types: {sorted(missing)}")
        yield first.model_copy(update={"modalities": values})
        spool.seek(0)
        while True:
            try:
                row = pickle.load(spool)
            except EOFError:
                break
            yield row
        yield from iterator


@timed("PACKAGE_WRITE")
def write_episode(
    root: Path, source: PackageInput, steps, assets: PreparedAssets, *, fps: float, metadata: dict
):
    assert_scope(source.identity)
    if not np.isfinite(fps) or fps <= 0:
        raise ValueError("Episode frequency must be finite and positive")
    capture = metadata.get("capture") or {}
    shared_projection = (
        capture.get("effective_adapter", {}).get("configuration", {}).get("semantic_output")
    )
    # Legacy captures need extra vector decoding. Row selection below applies to
    # every ingress, including semantic schemes and imported LeRobot packages.
    capture_masking = bool(metadata.get("quality", {}).get("capture_quality")) and not bool(
        shared_projection
    )
    from .capture_validity import apply_validity

    contract = (metadata.get("capture") or {}).get("output", {})
    mcap_source = metadata.get("source", {}).get("mcap", {})
    hc_features = mcap_source.get("output_features", {}) if mcap_source.get("training_alignment") else {}
    recorded_floats = {
        name for name, feature in hc_features.items()
        if name.startswith("recorded.") and feature["dtype"] in {"float32", "float64"}
    } if (mcap_source.get("training_alignment") in {"lerobot-record-replay/2", "lerobot-record-replay/3"}
          and mcap_source.get("training_joint_values") == "recorded_positions_by_name/v1") else set()
    grips = set(mcap_source.get("hc_reference", {}).get("nullable_logical_grips", ()))
    logical_axes = {name: [i for i, axis in enumerate(hc_features.get(name, {}).get("names", ())) if axis in grips]
                    for name in ("observation.state", "action")} if grips else {}
    capture_values = capture_masking or bool(contract) or bool(hc_features)
    types_contract = {"features": {**hc_features, **contract.get("features", {})}}
    iterator = typed_stream(apply_validity(steps, metadata), types_contract, capture_values,
                            set(assets.videos), metadata.get("camera_topics"))
    first = next(iterator, None)
    if first is None:
        raise ValueError("cannot write an empty Episode")
    mapping = feature_names(sorted(first.modalities), camera_topics=metadata.get("camera_topics"))
    cameras = set(assets.videos)
    if not cameras.issubset(mapping.values()):
        raise ValueError("prepared camera lacks an aligned modality")
    root = Path(root)
    root.mkdir(parents=True, exist_ok=False)
    (root / DATA_PATH).parent.mkdir(parents=True)
    (root / EPISODES_PATH).parent.mkdir(parents=True)
    (root / "hc").mkdir()
    features, types, encodings, source_types, source_shapes = {}, {}, {}, {}, {}
    for name, target in mapping.items():
        value, encoding = capture_value(first.modalities[name], capture_values)
        if target in cameras:
            column, value, encoding = (
                "hc.source_ref." + target,
                canonical(first.modalities[name]).decode(),
                None,
            )
        else:
            column = target
        declaration = contract.get("features", {}).get(target) or hc_features.get(target)
        if declaration and target not in cameras:
            # The frozen definition supplies the type even when the first
            # frame precedes a source's first sample. Preserve nulls and their
            # validity instead of inferring a type from an absent value.
            dtype, shape = declaration["dtype"], tuple(declaration["shape"])
            if shape == (1,) and not isinstance(value, (list, tuple)):
                shape = ()
            arrow_type = pa.from_numpy_dtype(dtype)
            for width in reversed(shape):
                arrow_type = pa.list_(arrow_type, width)
        else:
            arrow_type, dtype, shape = capture_type(value, encoding, name, capture_masking)
        source_types[target], source_shapes[target] = arrow_type, list(shape)
        # Official LeRobot treats shape=(1,) as a scalar Parquet column. Keep
        # the source shape separately so platform reads reconstruct [value].
        if shape == (1,):
            arrow_type = arrow_type.value_type
        types[column] = arrow_type
        # Never inherit the legacy exporter's blanket float32 downcast.
        features[column] = {
            "dtype": dtype,
            "shape": list(shape or (1,)),
            "names": (encoding or {}).get("names"),
        }
        if declaration and target not in cameras:
            features[column].update(
                names=declaration.get("names"), units=declaration.get("units", [])
            )
            if target in hc_features:
                features[column].update({k: v for k, v in hc_features[target].items() if k.startswith("hc.")})
        if target in recorded_floats:
            features[column]["hc.missing_value"] = "ieee_nan"
        if encoding:
            encodings[target] = encoding
            if "units" in encoding and not declaration:
                features[column]["units"] = encoding["units"]
        for suffix, kind, type_ in (
            ("source_timestamps_ns", "string", pa.string()),
            ("time_error_ns", "string", pa.string()),
            ("valid", "bool", pa.bool_()),
            ("repeated", "bool", pa.bool_()),
            *(((("axis_validity", "string", pa.string()),)) if contract else ()),
        ):
            key = f"hc.{suffix}.{target}"
            types[key] = type_
            features[key] = {"dtype": kind, "shape": [1], "names": None}
    for key, dtype, type_ in (
        ("index", "int64", pa.int64()),
        ("frame_index", "int64", pa.int64()),
        ("episode_index", "int64", pa.int64()),
        ("task_index", "int64", pa.int64()),
        ("timestamp", "float32", pa.float32()),
        ("hc.timestamp_ns", "int64", pa.int64()),
        ("hc.sample_valid", "bool", pa.bool_()),
    ):
        if key in types:
            raise ValueError(f"source modality conflicts with standard index: {key}")
        types[key] = type_
        features[key] = {"dtype": dtype, "shape": [1], "names": None}
    mcap_evidence = metadata.get("source", {}).get("mcap", {})
    from hc_data_platform.continuous_recordings.action_labels import ALIGNED_ACTION_VERSION

    label_trace = bool(mcap_evidence.get("action_gap_fill") or mcap_evidence.get("short_gap_interpolation")
                       or source.processor_version == ALIGNED_ACTION_VERSION)
    if capture_masking or label_trace:
        types["hc.action_source_origins"] = pa.string()
        features["hc.action_source_origins"] = {"dtype": "string", "shape": [1], "names": None}
    schema = pa.schema(list(types.items()))
    frame_schema = pa.schema(
        [
            ("frame_index", pa.int64()),
            ("timestamp_ns", pa.int64()),
            ("source_timestamps_ns", pa.string()),
            ("time_error_ns", pa.string()),
            ("valid", pa.string()),
            ("repeated", pa.string()),
        ]
    )
    moments = {
        key: Moments() for key, f in features.items() if f["dtype"] not in {"string", "binary"}
    }
    count = 0
    invalid_count = 0
    pending, source_rows = [], []
    training_indices = []

    def flush(data_writer, frame_writer):
        table = pa.Table.from_pylist(pending, schema=schema)
        data_writer.write_table(table)
        for key, statistics in moments.items():
            values = table[key].to_pylist()
            mask_key = "hc.valid." + key
            if mask_key in table.column_names:
                values = [
                    v for v, valid in zip(values, table[mask_key].to_pylist(), strict=True) if valid
                ]
            if values:
                statistics.add(values)
        frame_writer.write_table(pa.Table.from_pylist(source_rows, schema=frame_schema))
        pending.clear()
        source_rows.clear()

    with (
        pq.ParquetWriter(root / DATA_PATH, schema) as output,
        pq.ParquetWriter(root / "hc/source_frames.parquet", frame_schema) as source_output,
    ):
        for step in iterator:
            invalid_count += not step.sample_valid
            if (
                step.step_index != count
                or step.rollout_id != source.identity.rollout_id
                or set(step.modalities) != set(mapping)
            ):
                raise ValueError("aligned step identity/schema/order differs from frozen input")
            row: dict[str, Any] = {
                "index": count,
                "frame_index": count,
                "episode_index": 0,
                "task_index": 0,
                "timestamp": count / fps,
                "hc.timestamp_ns": step.timestamp_ns,
                "hc.sample_valid": step.sample_valid,
            }
            for name, target in mapping.items():
                if target in cameras:
                    row["hc.source_ref." + target] = canonical(step.modalities[name]).decode()
                else:
                    value, encoding = capture_value(step.modalities[name], capture_values)
                    if encoding != encodings.get(target):
                        raise ValueError("numeric semantics changed within Episode")
                    if (
                        not types_contract["features"].get(target)
                        and not (missing_value(value) and not step.valid.get(name, False))
                        and capture_type(value, encoding, name, capture_masking)[0]
                        != source_types[target]
                    ):
                        raise ValueError("numeric dtype/shape changed within Episode")
                    if capture_masking and missing_value(value) and step.valid.get(name, False):
                        raise ValueError("missing numerical value is marked valid")
                    if contract.get("features", {}).get(target):
                        axes = value if isinstance(value, (list, tuple)) else [value]
                        mask = step.axis_validity[name]
                        if len(axes) != len(mask) or any(
                            valid and missing_value(axis)
                            for axis, valid in zip(axes, mask, strict=True)
                        ):
                            raise ValueError(
                                f"missing numerical value is marked valid or shape differs: {target} at frame {count}, "
                                f"{len(axes)} values for {len(mask)} axes"
                            )
                    if target in recorded_floats:
                        # A torch tensor can carry IEEE NaN, but not an Arrow null.
                        # Record the original validity mask before encoding missing measurements.
                        if value is None:
                            shape = source_shapes[target]
                            value = [np.nan] * shape[0] if shape else np.nan
                        elif isinstance(value, (list, tuple)):
                            value = [np.nan if axis is None else axis for axis in value]
                    if target in logical_axes:
                        value = list(value)
                        for i in logical_axes[target]:
                            if value[i] is None:
                                value[i] = np.nan  # HC LeRobot stores masked logical targets as IEEE NaN.
                    row[target] = value[0] if value is not None and source_shapes[target] == [1] else value
                # Unknown stays unknown in the trace; never infer validity from absent evidence.
                row[f"hc.source_timestamps_ns.{target}"] = canonical(
                    step.source_timestamps_ns.get(name, ())
                ).decode()
                row[f"hc.time_error_ns.{target}"] = canonical(step.time_error_ns.get(name)).decode()
                row[f"hc.valid.{target}"] = step.valid.get(name, False)
                row[f"hc.repeated.{target}"] = step.repeated.get(name, False)
                if contract:
                    row[f"hc.axis_validity.{target}"] = canonical(
                        step.axis_validity.get(name, ())
                    ).decode()
            if label_trace:
                action = step.modalities[next(name for name, target in mapping.items() if target == "action")]
                row["hc.action_source_origins"] = canonical({
                    "origin": action.get("action_origin", "recorded_command" if action.get("source_timestamp_ns") is not None else "missing"),
                    **{k: action[k] for k in ("source_topic", "source_frame", "source_timestamp_ns",
                                              "state_reference_timestamp_ns", "source_origins") if k in action},
                }).decode()
            elif capture_masking:
                action = step.modalities.get("/action", {})
                row["hc.action_source_origins"] = canonical(
                    action.get("source_origins", {})
                ).decode()
            if capture_masking:
                if step.sample_valid:
                    training_indices.append(count)
            pending.append(row)
            source_rows.append(
                {
                    "frame_index": count,
                    "timestamp_ns": step.timestamp_ns,
                    **{
                        key: canonical(getattr(step, key)).decode()
                        for key in ("source_timestamps_ns", "time_error_ns", "valid", "repeated")
                    },
                }
            )
            count += 1
            if len(pending) == 1024:
                flush(output, source_output)
        if pending:
            flush(output, source_output)
    if capture_masking:
        write_json(
            root,
            "hc/training_selection.json",
            {
                "schema_version": "hc-training-selection/v1",
                "row_count": count,
                "selected_frame_indices": training_indices,
                "policy": "drop_invalid_rows_preserve_source_time/v1",
            },
        )
    stats = {key: item.document() for key, item in moments.items() if item.count}
    task = metadata.get("task") or "unknown"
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
    depth_paths, media_receipts = {}, []
    # Row compaction re-selects and re-inspects every video, replacing these
    # features and statistics, so decoding the unselected media is skipped.
    compacting = bool(capture_masking or invalid_count)
    media_by_key = [(key, assets.video(source.identity, key)) for key in sorted(cameras)]
    rgb_stats_method = metadata.get("rgb_statistics", "legacy")

    def _prepare_camera(key, media):
        relative = VIDEO_PATH.format(video_key=key, chunk_index=0, file_index=0)
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(media.path, path)
        depth_info = media.feature.get("info", {})
        depth_entry = None
        if depth_info.get("is_depth_map"):
            if media.evidence_root is None or not media.evidence_files:
                raise ValueError("encoded depth requires frozen profile/masks/source evidence")
            evidence_path = "hc/depth/" + key
            for file in media.evidence_files:
                target = root / evidence_path / file.path
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(media.evidence_root / file.path, target)
            depth_entry = {"evidence_path": evidence_path}

            def valid_masks(mask_path=root / evidence_path / "validity/flags.parquet"):
                for record in parquet_rows(mask_path):
                    with Image.open(io.BytesIO(record["flags_png"])) as image:
                        yield np.asarray(image) & 1 != 0

            if compacting:
                # compact_capture_media re-inspects the selected frames; only
                # the declared geometry/profile is needed until then.
                height, width = media.feature["shape"][:2]
                feature = {
                    "dtype": "video",
                    "shape": [height, width, 1],
                    "names": ["height", "width", "channels"],
                    "info": {
                        **depth_info, "video.fps": fps, "video.height": height,
                        "video.width": width,
                    },
                }
                statistics = None
            else:
                feature, statistics = inspect_depth_video(
                    path, frame_count=count, fps=fps, info=depth_info, masks=valid_masks()
                )
        elif compacting:
            feature = {"dtype": "video", "names": ["height", "width", "channels"],
                       "info": {"video.fps": fps, "is_depth_map": False, "has_audio": False},
                       **media.feature}
            statistics = None
        else:
            feature, statistics = inspect_video(
                path, frame_count=count, fps=fps,
                statistics_method=rgb_stats_method,
            )
        if feature["shape"] != media.feature["shape"]:
            raise ValueError("prepared media dimensions differ from frozen source")
        receipt = {
            "feature": key,
            "source_sha256": media.sha256,
            "operation": "byte_copy",
            "requantized": False,
            "transcoded": False,
        }
        return key, feature, statistics, depth_entry, receipt

    if len(media_by_key) <= 1:
        prepared_cameras = [_prepare_camera(key, media) for key, media in media_by_key]
    else:
        with ThreadPoolExecutor(max_workers=min(6, len(media_by_key)), thread_name_prefix="pkg-write-cam") as pool:
            futures = [
                pool.submit(copy_context().run, _prepare_camera, key, media)
                for key, media in media_by_key
            ]
            prepared_cameras = [future.result() for future in futures]

    for key, feature, statistics, depth_entry, receipt in prepared_cameras:
        if depth_entry is not None:
            depth_paths[key] = depth_entry
        features[key] = feature
        if statistics:
            stats[key] = statistics
        media_receipts.append(receipt)
        for suffix, value in {
            "chunk_index": 0,
            "file_index": 0,
            "from_timestamp": 0.0,
            "to_timestamp": count / fps,
        }.items():
            episode[f"videos/{key}/{suffix}"] = value
    for key, statistics in stats.items():
        for field, value in statistics.items():
            episode[f"stats/{key}/{field}"] = value
    pq.write_table(pa.Table.from_pylist([episode]), root / EPISODES_PATH)
    from hc_data_platform.data_formats.lerobot_format import make_task_table

    pq.write_table(make_task_table([task]), root / "meta/tasks.parquet")
    info = {
        "codebase_version": "v3.0",
        "fps": fps,
        "features": features,
        "total_episodes": 1,
        "total_frames": count,
        "total_tasks": 1,
        "chunks_size": 1000,
        "data_files_size_in_mb": 100,
        "video_files_size_in_mb": 500,
        "data_path": "data/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet",
        "video_path": VIDEO_PATH if cameras else None,
        "splits": {"train": "0:1"},
        "robot_type": metadata.get("robot_type", "unknown"),
        "hc.feature_mapping": mapping,
        "hc.structured_features": encodings,
        "hc.source_shapes": source_shapes,
        "hc.package_version": "hc-episode-package/1",
        **(
            {
                "hc.capture_contract": contract,
                "hc.capture_presence": metadata.get("capture_validation", {}).get("presence", {}),
            }
            if contract
            else {}
        ),
        **(
            {"hc.training_policy": "drop_invalid_rows_preserve_source_time/v1"}
            if capture_masking
            else {}
        ),
    }
    if (mcap_source.get("training_joint_values") == "recorded_positions_by_name/v1"
        and any(key.startswith("recorded.") for key in features)):
        from .statistics import RECORDED_AXIS_STATS, write_recorded_axis_statistics

        info["hc.recorded_axis_statistics"] = RECORDED_AXIS_STATS
        write_recorded_axis_statistics(root, features)
    for relative, value in {
        "meta/info.json": info,
        "meta/stats.json": stats,
        "hc/source.json": {
            **metadata.get("source", {}),
            "identity": source.identity.model_dump(mode="json"),
            "source_sha256": source.source_sha256,
        },
        "hc/modalities.json": {**metadata.get("modalities", {}), "depth": depth_paths},
        "hc/calibration.json": metadata.get("calibration", {"status": "unknown"}),
        "hc/quality.json": metadata.get("quality", {"status": "UNKNOWN", "rules": []}),
        "hc/conversion_report.json": {
            "processor_version": source.processor_version,
            "media": media_receipts,
            "numeric_policy": "preserve inferred source precision",
            "timestamp_policy": "official float32 seconds; exact hc.timestamp_ns",
            "numeric_stats": "streaming min/max/mean/std; no quantiles claimed",
        },
    }.items():
        write_json(root, relative, value)
    if metadata.get("robot_binding") is not None:
        from hc_data_platform.robotics.scene_models import FrozenRobotBinding, scene_hash

        binding = FrozenRobotBinding.model_validate(metadata["robot_binding"])
        if binding.robot_id != source.robot_id or binding.calibration_sha256 != scene_hash(
            metadata.get("calibration", {"status": "unknown"})
        ):
            raise ValueError("robot binding differs from the frozen package source")
        write_json(root, "hc/robot_binding.json", binding.model_dump(mode="json"))
    elif metadata.get("robot_scene") is not None:
        from hc_data_platform.robotics.scene_models import FrozenRobotScene

        scene = FrozenRobotScene.model_validate(metadata["robot_scene"])
        if scene.robot_id != source.robot_id or scene.calibration != metadata.get(
            "calibration", {"status": "unknown"}
        ):
            raise ValueError("robot scene differs from the frozen package source")
        write_json(root, "hc/robot_scene.json", scene.model_dump(mode="json"))
    if metadata.get("quality_rules") is not None:
        from hc_data_platform.quality.evidence import QcRuleEvidence
        from hc_data_platform.quality.models import QcReportV1

        evidence = QcRuleEvidence.model_validate(metadata["quality_rules"])
        quality = metadata["quality"]
        report = QcReportV1.model_validate(quality.get("quality_report", quality))
        evidence.validate_report(report)
        if (
            evidence.source_sha256 != source.source_sha256
            or evidence.rollout_id != source.identity.rollout_id
        ):
            raise ValueError("QC rule evidence belongs to another Episode source")
        write_json(root, "hc/quality_rules.json", evidence.model_dump(mode="json"))
    for entry in assets.auxiliary_files:
        # Selected recording provenance is an HC extension. It cannot replace
        # numeric/video/official metadata or the writer's own evidence files.
        from .validation import package_file

        if assets.auxiliary_root is None or not entry.path.startswith("hc/recording/"):
            raise ValueError("prepared auxiliary files require their recording evidence root")
        origin = package_file(assets.auxiliary_root, entry.path)
        # The receipt was hashed when the attempt prepared this file, and
        # validate_package hashes every package file again below.
        if origin.stat().st_size != entry.size:
            raise ValueError("prepared recording evidence differs from its frozen receipt")
        target = root / entry.path
        if target.exists():
            raise ValueError("recording evidence cannot overwrite an Episode file")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(origin, target)
    if capture_masking or invalid_count:
        from .capture_selection import compact_capture_rows

        media_selections = {
            key: assets.videos[key].source_frame_indices
            for key in sorted(cameras)
            if assets.videos[key].source_frame_indices is not None
        }
        compact_capture_rows(
            root,
            rgb_statistics=metadata.get("capture_rgb_statistics", "legacy"),
            media_selections=media_selections or None,
        )
    return validate_package(root, source)
