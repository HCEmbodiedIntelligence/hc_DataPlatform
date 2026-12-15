"""Platform HoloBrain writer over frozen, normalized, or unaligned X1 MCAPs."""

import hashlib
import io
import json
from bisect import bisect_right
from collections import Counter
from contextlib import ExitStack, closing
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pyarrow as pa
from mcap.reader import make_reader
from PIL import Image

from hc_data_platform.alignment.timing import JOINT_MATCH_MS
from hc_data_platform.continuous_recordings.joint_normalization import (
    HANDS,
    HAND_BIN_FIELD,
    HAND_SOURCE_FIELD,
    X1_CAMERA_NAMES,
    X1_CAMERAS,
    capture_time,
    nearest_index,
    reference,
)
from hc_data_platform.continuous_recordings.mcap_native import decoded
from hc_data_platform.episode_store.mcap_images import get_field
from hc_data_platform.verification.ports import McapRos2DecoderProbe

from .holobrain_report import ReferenceConversionReport
from .holobrain_schema import (
    JOINT_LAYOUTS,
    camera_columns,
    create_database,
    features_for,
    profile_name,
    resolve_holobrain_spec,
    schema,
    tensor,
)
from .models import canonical, digest
from .normalized_export import frame_selection, selected_source
from .original_export import copy_original, inventory
from .x1_aligned import (
    _package_has_file,
    detect_active_cameras,
    fast_cdr_compressed_image_bytes,
    fast_cdr_header_stamp,
    metadata_timestamp,
    parse_camera_info,
    parse_transform_stamped,
    resolve_mcap_source_and_frames,
)

RGB = X1_CAMERAS["head"]["color"]
DEPTH = X1_CAMERAS["head"]["depth"]
STATE = "/observation/joint_states"
ACTION = "/action/joint_states"
PARAMETERS = (X1_CAMERAS["head"]["camera_info"], X1_CAMERAS["head"]["extrinsics"])


def image_bytes(value, *, depth, expected_size=None):
    body = bytes(get_field(value, "data", b""))
    with Image.open(io.BytesIO(body)) as image:
        image.load()
        if expected_size is not None and image.size != tuple(expected_size):
            raise ValueError(
                f"HOLOBRAIN_IMAGE_PROFILE_MISMATCH: expected {tuple(expected_size)} JPEG / uint16 PNG, got {image.size}"
            )
        if image.size[0] <= 0 or image.size[1] <= 0 or image.format != ("PNG" if depth else "JPEG"):
            raise ValueError("HOLOBRAIN_IMAGE_PROFILE_MISMATCH: requires JPEG / uint16 PNG")
        if depth and (np.asarray(image).dtype != np.uint16 or len(image.getbands()) != 1):
            raise ValueError("HOLOBRAIN_DEPTH_DTYPE_INVALID: requires uint16")
        if not depth and image.mode != "RGB":
            raise ValueError("HOLOBRAIN_RGB_MODE_INVALID")
    return body


def _camera_static_fields(camera_info):
    info = parse_camera_info(camera_info)
    width, height = info["width"], info["height"]
    return {
        "width": width,
        "height": height,
        "image_shape": [height, width],
        "intrinsic_matrices": tensor(info["k"], [1, 3, 3]),
        "distortion": {
            "model": info["distortion_model"],
            "coefficients": tensor(info["d"], [len(info["d"])]),
        },
    }


def camera(value, stamp, topic, camera_info, transform, *, depth=False, prevalidated_body=None, static_info=None):
    is_depth = bool(depth or topic.endswith("/depth/compressed"))
    static = static_info if static_info is not None else _camera_static_fields(camera_info)
    if (
        isinstance(transform, dict)
        and "parent_frame_id" in transform
        and "rotation_wxyz" in transform
    ):
        tf = transform
    else:
        tf = parse_transform_stamped(transform)
    width, height = static["width"], static["height"]
    body = (
        prevalidated_body
        if prevalidated_body is not None
        else image_bytes(value, depth=is_depth, expected_size=(width, height))
    )
    return {
        "topic": topic,
        "frame_id": tf["child_frame_id"],
        "image_shape": static["image_shape"],
        "intrinsic_matrices": static["intrinsic_matrices"],
        "transform_matrices": None,
        "distortion": static["distortion"],
        "pose": {
            "xyz": tensor(tf["translation"], [1, 3]),
            "quat": tensor(tf["rotation_wxyz"], [1, 4]),
            "timestamps": [stamp],
            "parent_frame_id": tf["parent_frame_id"],
            "child_frame_id": tf["child_frame_id"],
        },
        "sensor_data": [body],
        "format": "png" if is_depth else "jpeg",
        "timestamps": [stamp],
    }


def _joint_indices(value, required, error):
    names = list(get_field(value, "name", []))
    if any(names.count(name) != 1 for name in required):
        raise ValueError(error)
    return {name: names.index(name) for name in required}


def _hand_gripper_index(value, preferred_fields=None) -> int:
    names = list(get_field(value, "name", []))
    candidates = preferred_fields or (HAND_SOURCE_FIELD, HAND_BIN_FIELD)
    for field in candidates:
        if names.count(field) > 1:
            raise ValueError("HOLOBRAIN_HAND_SOURCE_INVALID")
    for field in candidates:
        if names.count(field) == 1:
            return names.index(field)
    raise ValueError("HOLOBRAIN_HAND_SOURCE_INVALID")


def joints(sample, hands, missing, joint_names=JOINT_LAYOUTS["16dof"], *, hand_preferred_fields=None):
    value, ref = sample
    hand_joint_set = set(hand_preferred_fields.keys()) if hand_preferred_fields is not None else set(HANDS.values())
    body_joints = tuple(name for name in joint_names if name not in hand_joint_set)
    indices = _joint_indices(
        value, body_joints,
        "HOLOBRAIN_NORMALIZATION_REQUIRED: requires each selected body joint exactly once",
    )
    hand_indices = {
        joint: _hand_gripper_index(hands[joint][0], (hand_preferred_fields or {}).get(joint))
        for joint in hand_joint_set
        if joint in hands
    }
    result = {"names": list(joint_names), "timestamps": [ref["capture_time_ns"]]}
    for field in ("position", "velocity", "effort"):
        values = list(get_field(value, field, []))
        if (field == "position" or values) and any(i >= len(values) for i in indices.values()):
            raise ValueError("HOLOBRAIN_POSITION_REQUIRED" if field == "position"
                             else f"HOLOBRAIN_TENSOR_INVALID: incomplete {field}")
        mapping = {name: values[i] for name, i in indices.items()} if values else {}
        for joint, index in hand_indices.items():
            hand_values = list(get_field(hands[joint][0], field, []))
            if field == "position" or hand_values:
                if index >= len(hand_values):
                    raise ValueError("HOLOBRAIN_HAND_COMMAND_REQUIRED" if field == "position"
                                     else f"HOLOBRAIN_TENSOR_INVALID: incomplete hand {field}")
                mapping[joint] = hand_values[index]
        if field == "position" and set(mapping) != set(joint_names):
            raise ValueError("HOLOBRAIN_HAND_COMMAND_REQUIRED")
        missing.update(field + "." + name for name in joint_names if name not in mapping)
        result[field] = tensor([mapping.get(name, 0.0) for name in joint_names], [1, len(joint_names)])
    return result


def committed_action_labels(package, frames, *, state_topic=STATE):
    """Recover only selected, state-derived action labels from this immutable Episode."""
    import pyarrow.parquet as pq
    from hc_data_platform.data_formats.lerobot_layout import DATA_PATH

    if not _package_has_file(package, DATA_PATH):
        return {}
    with package.file(DATA_PATH) as path:
        parquet = pq.ParquetFile(path)
        origin_column = "hc.action_source_origins"
        if origin_column not in parquet.schema_arrow.names:
            return {}
        origins = parquet.read(columns=[origin_column])[origin_column].to_pylist()
        fills = {}
        for stamp, frame in frames.items():
            index = frame["parent_frame_index"]
            origin = json.loads(origins[index]) if origins[index] else {}
            if origin.get("origin") in {"next_frame_state", "terminal_state"}:
                fills[stamp] = (index, origin)
        if not fills:
            return {}
        table = parquet.read(columns=["action", "hc.valid.action", "hc.axis_validity.action"])

    names = package.document("meta/info.json")["features"]["action"]["names"]
    labels = {}
    for stamp, (index, origin) in fills.items():
        if (not table["hc.valid.action"][index].as_py()
                or origin.get("source_topic") != state_topic
                or type(origin.get("source_timestamp_ns")) is not int):
            raise ValueError("HOLOBRAIN_INVALID_COMMITTED_ACTION")
        mask = json.loads(table["hc.axis_validity.action"][index].as_py())
        positions = table["action"][index].as_py()
        valid = [(name, value) for name, value, ok in zip(names, positions, mask, strict=True) if ok]
        sample = {"name": [name for name, _ in valid], "position": [value for _, value in valid]}
        labels[stamp] = (sample, {**origin, "capture_time_ns": origin["source_timestamp_ns"]})
    return labels


def replay_anchors(package, frames, *, anchor_camera="head"):
    """Recover the selected camera exposure for each committed replay tick."""
    anchors, selected_ticks = [], set()
    with package.file("hc/recording/source_frames.jsonl") as path, path.open("rb") as stream:
        for line in stream:
            row = json.loads(line)["row"]
            tick = row["target_time_ns"]
            rgb = row["camera_timing"][anchor_camera]
            arrival, source = rgb["arrival_time_ns"], rgb["source_timestamp_ns"]
            if type(tick) is not int or (anchors and tick <= anchors[-1][0]):
                raise ValueError("HOLOBRAIN_REPLAY_TICK_ORDER_INVALID")
            if type(arrival) is not int or type(source) is not int:
                if tick in frames:
                    raise ValueError("HOLOBRAIN_REPLAY_CAMERA_EVIDENCE_INVALID")
                continue
            anchors.append((tick, arrival, source))
            if tick in frames:
                selected_ticks.add(tick)
    if len(selected_ticks) != len(frames):
        raise ValueError("HOLOBRAIN_REPLAY_CAMERA_EVIDENCE_MISSING")
    return anchors


def synchronized(path, temporary, report, checkpoint, reference_report=None, *, joint_names=JOINT_LAYOUTS["16dof"],
                 action_labels=None, legacy_sync=False, anchors=None, on_cameras=None, selected_frames=None, spec=None):
    """Two-pass synchronization: index timestamps first, then decode/validate only retained images once."""
    del temporary  # Kept for signature compatibility with existing callers.
    joint_match_ns = (20 if legacy_sync else JOINT_MATCH_MS) * 1_000_000
    action_labels = action_labels or {}
    decoder = McapRos2DecoderProbe()

    state_topic = spec.state_topic if spec is not None else STATE
    action_topic = spec.action_topic if spec is not None else ACTION
    hand_topic_to_joint = (
        {topic: joint for joint, (topic, _) in spec.hand_sources.items()}
        if spec is not None else HANDS
    )
    hand_preferred_fields = (
        {joint: fields for joint, (_, fields) in spec.hand_sources.items()}
        if spec is not None else None
    )
    camera_specs = spec.camera_specs if spec is not None else X1_CAMERAS
    anchor_camera = spec.anchor_camera if spec is not None else "head"
    anchor_rgb_topic = camera_specs[anchor_camera]["color"]
    if spec is not None:
        joint_names = spec.joint_names

    numeric = {topic: [] for topic in (state_topic, action_topic, *hand_topic_to_joint)}
    camera_topics = {
        camera_specs[cam][role]: (cam, role)
        for cam in camera_specs
        for role in ("color", "depth", "camera_info", "extrinsics")
    }
    topic_counts = Counter()
    camera_infos = {cam: [] for cam in camera_specs}
    extrinsics_streams = {cam: [] for cam in camera_specs}
    image_seq = Counter()
    image_index = {}

    # Pass 1: validate CRCs, decode numeric/metadata streams, and index image timestamps via fast CDR header read.
    with Path(path).open("rb") as stream:
        for ordinal, (s, c, m) in enumerate(make_reader(stream, validate_crcs=True).iter_messages(log_time_order=False)):
            checkpoint()
            if reference_report is not None:
                reference_report.messages[c.topic] += 1
            if c.topic not in numeric and c.topic not in camera_topics:
                continue
            if c.topic in camera_topics:
                cam, role = camera_topics[c.topic]
                topic_counts[c.topic] += 1
                if role == "camera_info":
                    camera_infos[cam].append(parse_camera_info(decoded(s, c, m, decoder)))
                    continue
                if role == "extrinsics":
                    value = decoded(s, c, m, decoder)
                    stamp = metadata_timestamp(value, m)
                    extrinsics_streams[cam].append((stamp, ordinal, parse_transform_stamped(value)))
                    continue
                stamp = fast_cdr_header_stamp(s, c, m, decoder)
                ref = reference(m, stamp, ordinal)
                seq_id = image_seq[(cam, role)]
                image_seq[(cam, role)] += 1
                image_index.setdefault((cam, role), []).append((stamp, int(m.log_time), seq_id, ref))
                continue
            value = decoded(s, c, m, decoder)
            stamp = capture_time(value, m)
            ref = reference(m, stamp, ordinal)
            numeric[c.topic].append((value, ref))

    active_cameras = detect_active_cameras(
        topic_counts,
        require_rgbd_metadata=True,
        camera_specs=camera_specs,
        anchor_camera=anchor_camera,
    )
    report["active_cameras"] = list(active_cameras)
    if reference_report is not None:
        reference_report.configure_cameras(active_cameras)
    if on_cameras is not None:
        on_cameras(active_cameras)

    for cam in active_cameras:
        infos = camera_infos[cam]
        if not infos or any(v != infos[0] for v in infos):
            raise ValueError(f"HOLOBRAIN_CALIBRATION_CHANGED_OR_MISSING: {camera_specs[cam]['camera_info']}")
        if not extrinsics_streams[cam]:
            raise ValueError(f"HOLOBRAIN_CALIBRATION_CHANGED_OR_MISSING: {camera_specs[cam]['extrinsics']}")

    static_cameras = {cam: _camera_static_fields(camera_infos[cam][0]) for cam in active_cameras}

    empty = [topic for topic, values in numeric.items()
             if not values and not (topic == action_topic and action_labels)]
    for cam in active_cameras:
        for role in ("color", "depth"):
            if not image_index.get((cam, role)):
                empty.append(camera_specs[cam][role])
    if empty:
        raise ValueError(f"HOLOBRAIN_EMPTY_REQUIRED_MODALITY: {', '.join(empty)}")

    for values in numeric.values():
        values.sort(key=lambda item: item[1]["capture_time_ns"])
    times = {topic: [r["capture_time_ns"] for _, r in values] for topic, values in numeric.items()}

    ordered_images = {}
    for cam in active_cameras:
        for role in ("color", "depth"):
            if (cam, role) == (anchor_camera, "color"):
                continue
            entries = sorted(image_index[(cam, role)], key=lambda item: (item[0], item[2]))
            ordered_images[(cam, role)] = entries
            times[camera_specs[cam][role]] = [item[0] for item in entries]

    for topic, stamps in times.items():
        if len(set(stamps)) != len(stamps):
            raise ValueError(f"HOLOBRAIN_DUPLICATE_ACQUISITION_TIME: {topic}")

    if anchors is None:
        anchor_entries = sorted(image_index[(anchor_camera, "color")], key=lambda item: (item[0], item[2]))
        anchor_stamps = [item[0] for item in anchor_entries]
        if len(set(anchor_stamps)) != len(anchor_stamps):
            raise ValueError(f"HOLOBRAIN_DUPLICATE_ACQUISITION_TIME: {anchor_rgb_topic}")
        candidates = [(stamp, stamp, seq_id, ref) for stamp, _, seq_id, ref in anchor_entries]
    else:
        by_arrival_stamp = {}
        for stamp, arrival, seq_id, ref in image_index[(anchor_camera, "color")]:
            by_arrival_stamp.setdefault((arrival, stamp), (seq_id, ref))
        candidates = []
        for tick, arrival, source in anchors:
            found = by_arrival_stamp.get((arrival, source))
            if found is None:
                raise ValueError("HOLOBRAIN_REPLAY_CAMERA_SOURCE_MISSING")
            candidates.append((tick, source, found[0], found[1]))

    extrinsics_times = {}
    extrinsics_values = {}
    extrinsics_static = {}
    for cam in active_cameras:
        stream_items = sorted(extrinsics_streams[cam], key=lambda item: (item[0], item[1]))
        extrinsics_times[cam] = [item[0] for item in stream_items]
        extrinsics_values[cam] = [item[2] for item in stream_items]
        extrinsics_static[cam] = all(tf == extrinsics_values[cam][0] for tf in extrinsics_values[cam])

    report["calibration"] = {
        cam: {
            "camera_info": camera_infos[cam][0],
            "extrinsics_count": len(extrinsics_values[cam]),
        }
        for cam in active_cameras
    }

    numeric_keys = list(numeric)
    base_candidates = report["candidate_frames"]
    kept_plans = []
    needed_images = set()

    for cand_idx, (selected_tick, stamp, rgb_id, rgb_ref) in enumerate(candidates):
        checkpoint()
        chosen = {
            topic: nearest_index(times[topic], stamp, 150_000_000 if topic in hand_topic_to_joint else joint_match_ns)
            for topic in numeric_keys
        }
        matched_images = {}
        for cam in active_cameras:
            for role in ("color", "depth"):
                if (cam, role) == (anchor_camera, "color"):
                    continue
                topic = camera_specs[cam][role]
                matched_images[(cam, role)] = nearest_index(times[topic], stamp, 50_000_000)

        matched_extrinsics = {}
        for cam in active_cameras:
            ex_idx = nearest_index(extrinsics_times[cam], stamp, joint_match_ns)
            if ex_idx is None and extrinsics_static[cam]:
                pos = bisect_right(extrinsics_times[cam], stamp) - 1
                ex_idx = pos if pos >= 0 else 0
            matched_extrinsics[cam] = ex_idx

        label = action_labels.get(selected_tick) if legacy_sync or chosen[action_topic] is None else None
        if label is not None:
            del chosen[action_topic]

        if reference_report is not None:
            observe_matches = {
                topic: times[topic][index] if index is not None else None
                for topic, index in chosen.items()
            }
            for (cam, role), idx in matched_images.items():
                topic = camera_specs[cam][role]
                observe_matches[topic] = times[topic][idx] if idx is not None else None
            reference_report.observe(stamp, observe_matches, state_label=label is not None, selection_time=selected_tick)

        missing = (
            [topic for topic, index in chosen.items() if index is None]
            + [camera_specs[cam][role] for (cam, role), idx in matched_images.items() if idx is None]
            + [camera_specs[cam]["extrinsics"] for cam, idx in matched_extrinsics.items() if idx is None]
        )
        if missing:
            report["sync_drops"].append({"rgb_time_ns": stamp, "missing": missing})
            continue

        stamp_key = selected_tick if anchors is not None else stamp
        if selected_frames is not None and stamp_key not in selected_frames:
            report["selection_excluded_frames"] = report.get("selection_excluded_frames", 0) + 1
            continue

        needed_images.add((anchor_camera, "color", rgb_id))
        for (cam, role), idx in matched_images.items():
            needed_images.add((cam, role, ordered_images[(cam, role)][idx][2]))
        kept_plans.append((cand_idx, selected_tick, stamp, rgb_id, rgb_ref, chosen, label, matched_images, matched_extrinsics))

    # Pass 2: read only retained image payloads once (without rechecking CRCs) and decode/validate with PIL once.
    validated_images = {}
    if needed_images:
        pass2_seq = Counter()
        with Path(path).open("rb") as stream:
            for s, c, m in make_reader(stream, validate_crcs=False).iter_messages(log_time_order=False):
                checkpoint()
                cam_role = camera_topics.get(c.topic)
                if cam_role is None:
                    continue
                cam, role = cam_role
                if role not in ("color", "depth"):
                    continue
                seq_id = pass2_seq[(cam, role)]
                pass2_seq[(cam, role)] += 1
                key = (cam, role, seq_id)
                if key not in needed_images:
                    continue
                raw_body = fast_cdr_compressed_image_bytes(s, c, m, decoder, depth=(role == "depth"))
                static = static_cameras[cam]
                validated_images[key] = image_bytes(
                    {"data": raw_body},
                    depth=(role == "depth"),
                    expected_size=(static["width"], static["height"]),
                )
                if len(validated_images) == len(needed_images):
                    break

    for cand_idx, selected_tick, stamp, rgb_id, rgb_ref, chosen, label, matched_images, matched_extrinsics in kept_plans:
        checkpoint()
        report["candidate_frames"] = base_candidates + cand_idx + 1
        samples = {topic: numeric[topic][index] for topic, index in chosen.items()}
        if label is not None:
            samples[action_topic] = label
        hand_samples = {joint: samples[topic] for topic, joint in hand_topic_to_joint.items()}
        missing_zero = Counter()

        row = {
            "joints": joints(
                samples[state_topic],
                hand_samples,
                missing_zero,
                joint_names,
                hand_preferred_fields=hand_preferred_fields,
            ),
            "actions": joints(
                samples[action_topic],
                hand_samples,
                missing_zero,
                joint_names,
                hand_preferred_fields=hand_preferred_fields,
            ),
        }
        refs = {topic: ref for topic, (_, ref) in samples.items()}
        refs[anchor_rgb_topic] = rgb_ref
        cam_stamps = [stamp]

        for cam in active_cameras:
            cam_info = camera_infos[cam][0]
            cam_static = static_cameras[cam]
            cam_tf = extrinsics_values[cam][matched_extrinsics[cam]]
            if cam == anchor_camera:
                row[cam] = camera(
                    None,
                    stamp,
                    anchor_rgb_topic,
                    cam_info,
                    cam_tf,
                    depth=False,
                    prevalidated_body=validated_images[(anchor_camera, "color", rgb_id)],
                    static_info=cam_static,
                )
            else:
                col_topic = camera_specs[cam]["color"]
                col_stamp, _, col_id, col_ref = ordered_images[(cam, "color")][matched_images[(cam, "color")]]
                row[cam] = camera(
                    None,
                    col_stamp,
                    col_topic,
                    cam_info,
                    cam_tf,
                    depth=False,
                    prevalidated_body=validated_images[(cam, "color", col_id)],
                    static_info=cam_static,
                )
                refs[col_topic] = col_ref
                cam_stamps.append(col_stamp)

            depth_topic = camera_specs[cam]["depth"]
            dep_stamp, _, dep_id, dep_ref = ordered_images[(cam, "depth")][matched_images[(cam, "depth")]]
            row[f"{cam}_depth"] = camera(
                None,
                dep_stamp,
                depth_topic,
                cam_info,
                cam_tf,
                depth=True,
                prevalidated_body=validated_images[(cam, "depth", dep_id)],
                static_info=cam_static,
            )
            refs[depth_topic] = dep_ref
            cam_stamps.append(dep_stamp)

        row["timestamp_min"] = min(cam_stamps)
        row["timestamp_max"] = max(cam_stamps)

        trace = {
            "rgb_time_ns": stamp,
            "sources": refs,
            "missing_zero": dict(missing_zero),
            "hand_state": "command_proxy" if hand_topic_to_joint else "none",
            "all_modalities_min_ns": min(r["capture_time_ns"] for r in refs.values()),
            "all_modalities_max_ns": max(r["capture_time_ns"] for r in refs.values()),
            "image_sha256": {
                col: hashlib.sha256(row[col]["sensor_data"][0]).hexdigest()
                for col in camera_columns(active_cameras)
            },
        }
        if anchors is not None:
            trace["training_tick_ns"] = selected_tick
        yield row, trace

    report["candidate_frames"] = base_candidates + len(candidates)


def _write_arrow_batch(writer, rows, arrow_schema):
    table = pa.Table.from_pylist(rows, schema=arrow_schema)
    writer.write_table(table)
    rows.clear()
    return table.nbytes


def write_dataset(root, sources, *, checkpoint=lambda: None, compact_invalid=True,
                  reference_report=False, config_name=None, legacy_sync=False, single_arrow=True):
    """Write validated IPC streams/official DuckDB metadata before publication."""
    from .episode_outcome import outcome_fields

    root = Path(root)
    root.mkdir(parents=True, exist_ok=False)
    reports, episodes, tasks, shards = [], [], [], []
    reference_episodes = []
    total, logical_bytes = 0, 0
    dataset_spec = None
    dataset_cameras = None
    dataset_features = None
    arrow_schema = None
    frame_policy = (
        "drop_invalid_compact_indices_preserve_source_time/v1"
        if compact_invalid else "drop_invalid_split_at_source_gaps/v1"
    )
    writer, batch = None, []

    def lock_cameras(active_cameras):
        nonlocal dataset_cameras, dataset_features, arrow_schema
        if dataset_cameras is None:
            dataset_cameras = active_cameras
            dataset_features = features_for(dataset_cameras)
            arrow_schema = schema(dataset_cameras)
        elif active_cameras != dataset_cameras:
            raise ValueError("HOLOBRAIN_CAMERA_SET_MISMATCH")

    with (root / "alignment_provenance.jsonl").open("wb") as trace_file, ExitStack() as streams:
        for source_index, source in enumerate(sources):
            outcome = outcome_fields(source["episode_outcome"]) if "episode_outcome" in source else {}
            provenance = source["provenance"]
            spec = resolve_holobrain_spec(provenance.get("config") or {}, config_name=config_name)
            if dataset_spec is None:
                dataset_spec = spec
            elif (
                spec.joint_names != dataset_spec.joint_names
                or spec.hand_proxy_indices != dataset_spec.hand_proxy_indices
                or spec.anchor_camera != dataset_spec.anchor_camera
                or spec.config_name != dataset_spec.config_name
            ):
                raise ValueError("HOLOBRAIN_JOINT_LAYOUT_MISMATCH")
            profile = profile_name(dataset_spec.config_name)
            reference_rep = (
                ReferenceConversionReport(source, joint_match_ms=20 if legacy_sync else JOINT_MATCH_MS, spec=spec)
                if reference_report else None
            )
            report = {
                "source_sha256": provenance["selected_mcap"]["source_sha256"],
                "selected_sha256": provenance["selected_mcap"]["sha256"],
                "configuration_sha256": digest(provenance["config"]),
                "selection_sha256": digest(source.get("frames", {"task": source.get("task")})),
                "identity": source.get("identity"),
                "normalization": provenance["selected_mcap"].get("normalization"),
                "candidate_frames": 0,
                "sync_drops": [],
                "missing_zero": Counter(),
                "selected_frames": 0,
                "selection_excluded_frames": 0,
            }
            reports.append(report)

            action_audit = None
            if report["normalization"] is not None:
                audit_candidate = source.get("audit_path", Path(source["path"]).parent / "normalization.json")
                if audit_candidate is not None:
                    audit_path = Path(audit_candidate)
                    expected_audit = report["normalization"]["audit"]["sha256"]
                    body = audit_path.read_bytes()
                    if hashlib.sha256(body).hexdigest() != expected_audit:
                        raise ValueError("HOLOBRAIN_NORMALIZATION_AUDIT_MISMATCH")
                    audit_rows = json.loads(body)["messages"]
                    action_audit = {
                        (r["action"]["log_time_ns"], r["action"]["sequence"]): r
                        for r in audit_rows if r.get("topic") == spec.action_topic and "action" in r
                    }

            current_segment, episode = None, None
            for row, trace in synchronized(
                source["path"], None, report, checkpoint, reference_rep,
                joint_names=spec.joint_names, action_labels=source.get("action_labels"),
                legacy_sync=legacy_sync, anchors=source.get("replay_anchors"),
                on_cameras=lock_cameras, selected_frames=source.get("frames"), spec=spec,
            ):
                stamp = trace.get("training_tick_ns", trace["rgb_time_ns"])
                selected = source.get("frames")
                frame = selected.get(stamp) if selected is not None else {
                    "task": source["task"], "segment": 0, "parent_frame_index": report["candidate_frames"] - 1,
                }
                if frame is None:
                    report["selection_excluded_frames"] += 1
                    continue
                report["missing_zero"].update(trace["missing_zero"])
                ref = trace["sources"][spec.action_topic]
                if "origin" in ref or action_audit is None:
                    trace["action_normalization"] = ref
                else:
                    trace["action_normalization"] = action_audit[(ref["log_time_ns"], ref["sequence"])]
                segment = frame["segment"]
                if segment != current_segment:
                    task = frame["task"]
                    if not task or task == "unknown":
                        raise ValueError("HOLOBRAIN_TASK_TEXT_REQUIRED")
                    if task not in tasks:
                        tasks.append(task)
                    episode = {
                        **outcome,
                        "index": len(episodes),
                        "task_index": tasks.index(task),
                        "begin": total,
                        "frames": 0,
                        "truncated": selected is not None,
                        "info": {
                            **outcome,
                            "target_profile": profile,
                            "joint_names": list(spec.joint_names),
                            "hand_proxy_indices": list(spec.hand_proxy_indices),
                            "anchor_camera": spec.anchor_camera,
                            "source_sha256": report["source_sha256"],
                            "source_selection": source.get("identity"),
                            "camera_mode": "calibrated",
                            "active_cameras": list(dataset_cameras),
                            "hand_state": "command_proxy" if spec.hand_proxy_indices else "none",
                            "velocity_effort": "missing_zero",
                            "frame_policy": frame_policy,
                            "normalization": report["normalization"],
                            "task": task,
                            **({"annotation_id": frame["annotation_id"]} if "annotation_id" in frame else {}),
                        },
                    }
                    episodes.append(episode)
                    if writer is None or not single_arrow:
                        if batch:
                            logical_bytes += _write_arrow_batch(writer, batch, arrow_schema)
                        streams.close()
                        path = root / f"part-{len(shards):05d}.arrow"
                        sink = streams.enter_context(path.open("wb"))
                        writer = streams.enter_context(pa.ipc.new_stream(sink, arrow_schema))
                        shards.append(path)
                    current_segment = segment
                row.update(
                    index=total,
                    episode_index=episode["index"],
                    frame_index=episode["frames"],
                    task_index=episode["task_index"],
                    robot_index=0,
                    instruction_index=episode["task_index"],
                )
                batch.append(row)
                trace_file.write(canonical({
                    **trace,
                    "index": total,
                    "episode_index": episode["index"],
                    "frame_index": episode["frames"],
                    "source_index": source_index,
                    "parent_frame_index": frame["parent_frame_index"],
                }) + b"\n")
                episode["frames"] += 1
                if reference_rep is not None:
                    reference_rep.select(stamp, episode["index"], action_origin=ref.get("origin"))
                report["selected_frames"] += 1
                total += 1
                if len(batch) >= 32:
                    logical_bytes += _write_arrow_batch(writer, batch, arrow_schema)
            if reference_rep is not None:
                reference_episodes.extend(reference_rep.finish())
        if batch:
            logical_bytes += _write_arrow_batch(writer, batch, arrow_schema)
    if not total:
        raise ValueError("HOLOBRAIN_NO_VALID_FRAMES")
    files = []
    for index, path in enumerate(shards):
        name = f"data-{index:05d}-of-{len(shards):05d}.arrow"
        path.rename(root / name)
        files.append({"filename": name})
    profile = profile_name(dataset_spec.config_name)
    create_database(root / "meta_db.duckdb", dataset_spec.robot_name, tasks, episodes)
    info = {
        "features": dataset_features,
        "builder_name": "hc_tj",
        "config_name": dataset_spec.config_name,
        "version": {"version_str": "0.1.0", "major": 0, "minor": 1, "patch": 0},
        "dataset_size": logical_bytes,
        "size_in_bytes": logical_bytes,
        "download_size": 0,
        "splits": {
            "train": {
                "name": "train",
                "num_bytes": logical_bytes,
                "num_examples": total,
                "shard_lengths": [total] if single_arrow else [e["frames"] for e in episodes],
                "dataset_name": "hc_tj",
            }
        },
    }
    if reference_report:
        info.update(description="", citation="", homepage="", license="", dataset_name="hc_tj")
    conversion = {
        "target_profile": profile,
        "dataset_format_version": "0.1.0",
        "joint_names": list(dataset_spec.joint_names),
        "hand_proxy_indices": list(dataset_spec.hand_proxy_indices),
        "anchor_camera": dataset_spec.anchor_camera,
        "sources": reports,
        "frame_policy": frame_policy,
        "tasks": tasks,
        "episode_frame_counts": [e["frames"] for e in episodes],
        "frames": total,
        "episodes": len(episodes),
        "hand_proxy_values": total * len(dataset_spec.hand_proxy_indices),
        "hand_state": "command_proxy" if dataset_spec.hand_proxy_indices else "none",
        "camera_mode": "calibrated",
        "active_cameras": list(dataset_cameras),
        "unverified_geometry": [],
        "sync": {
            "anchor": "RGB",
            "method": "nearest_earlier_tie",
            "state_action_ms": 20 if legacy_sync else JOINT_MATCH_MS,
            "depth_ms": 50,
            "hand_ms": 150,
        },
        "timestamp_min_max": "RGB/depth only",
        "originals_included": False,
    }
    state = {
        "_data_files": files,
        "_fingerprint": digest(conversion),
        "_format_columns": None,
        "_format_kwargs": {},
        "_format_type": None,
        "_output_all_columns": False,
        "_split": "train",
        "robo_orchard_state": {"dataset_format_version": "0.1.0"},
    }
    if reference_report:
        conversion = {
            "episode_count": len(reference_episodes),
            "episodes": reference_episodes,
            "total_frames": total,
        }
    for name, body in (("dataset_info.json", info), ("state.json", state), ("conversion_report.json", conversion)):
        (root / name).write_bytes(canonical(body))
    from .holobrain_validation import validate
    validation = validate(root, checkpoint=checkpoint, trust_decoded_images=True)
    (root / "validation_report.json").write_bytes(canonical(validation))
    return inventory(root, episodes, f"hc-holobrain-collection/{2 if compact_invalid else 1}")


def write_collection(root, selections, *, storage, modalities, checkpoint=lambda: None,
                     compact_invalid=True, reference_report=False, split_annotations=True, config_name=None,
                     use_committed_actions=False, legacy_sync=False, single_arrow=True):
    if modalities != "rgbd":
        raise ValueError("HOLOBRAIN_REQUIRES_RGBD")
    from .episode_outcome import selection_outcome

    def sources():
        for selected in selections:
            with TemporaryDirectory(dir=Path(root).parent) as temporary:
                outcome = selection_outcome(selected)
                resolved = resolve_mcap_source_and_frames(
                    selected,
                    storage,
                    temporary,
                    checkpoint,
                    compact_invalid=compact_invalid,
                    split_annotations=split_annotations,
                    require_holobrain=True,
                )
                identity = {**selected.package.receipt.data.model_dump(mode="json"), **outcome}
                if selected.annotation_file is not None:
                    identity.update(
                        annotation_revision=selected.annotation_file.file.revision,
                        annotation_file_sha256=selected.annotation_file.file.content_sha256,
                        subtask_track=selected.track.model_dump(mode="json"),
                    )
                yield {
                    **outcome,
                    "path": resolved.path,
                    "audit_path": resolved.audit_path,
                    "provenance": resolved.provenance,
                    "frames": resolved.frames,
                    "replay_anchors": resolved.replay_anchors,
                    "action_labels": committed_action_labels(
                        selected.package,
                        resolved.frames,
                        state_topic=(resolved.provenance.get("config") or {}).get("state_topic") or STATE,
                    ) if use_committed_actions else {},
                    "identity": identity,
                }

    with closing(sources()) as prepared:
        return write_dataset(root, prepared, checkpoint=checkpoint, compact_invalid=compact_invalid,
                             reference_report=reference_report, config_name=config_name, legacy_sync=legacy_sync,
                             single_arrow=single_arrow)
