"""Validate standalone v3 packages before publication, with bounded frame memory."""

from __future__ import annotations

import hashlib
import io
import json
import math
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import av
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from PIL import Image

from hc_data_platform.core.ingest_timing import timed
from hc_data_platform.data_formats.depth_evidence import file_hash, missing_measurement_status
from hc_data_platform.data_formats.depth_source import ENCODINGS, profile_hash
from hc_data_platform.data_formats.holobrain_depth import DepthProfile, parallel_decode
from hc_data_platform.data_formats.lerobot_layout import DATA_PATH, EPISODES_PATH, VIDEO_PATH

from .models import CommitReceipt, FileEntry, PackageInput, PackageManifest
from .validation_cache import reuse_verified_package


def package_file(root: Path, relative: str, *, receipt=False) -> Path:
    # Reuse the manifest's canonical-path validator without weakening it for reads.
    if receipt:
        if relative not in {"hc/manifest.json", "hc/commit.json"}:
            raise ValueError("unknown package receipt")
    else:
        FileEntry(path=relative, size=1, sha256="0" * 64, media_type="application/octet-stream")
    path = root / relative
    if not path.is_file() or path.is_symlink() or root.resolve() not in path.resolve().parents:
        raise ValueError(f"missing/unsafe package file: {relative}")
    if any(p.is_symlink() for p in path.parents if p != root.parent):
        raise ValueError(f"symlink in package path: {relative}")
    return path


def document(root: Path, relative: str) -> dict:
    path = package_file(root, relative)
    if path.stat().st_size > 16 * 1024 * 1024:
        raise ValueError(f"package JSON exceeds limit: {relative}")
    value = json.loads(
        path.read_bytes(),
        parse_constant=lambda s: (_ for _ in ()).throw(ValueError(f"nonfinite JSON: {s}")),
    )
    if not isinstance(value, dict):
        raise ValueError(f"package JSON must be an object: {relative}")
    return value


def parquet_rows(path: Path):
    for batch in pq.ParquetFile(path).iter_batches(batch_size=128):
        yield from batch.to_pylist()


@timed("DEPTH_VALIDATION")
def validate_depth(
    root: Path,
    evidence_path: str,
    video: Path,
    feature: dict,
    frame_count: int,
    fps: float,
    *,
    target_rows,
    feature_key: str,
    allow_missing_reference: bool = False,
    select_codes=None,
    decode: bool = True,
) -> dict[str, int]:
    """Verify depth evidence. ``select_codes=(indices, hasher)`` also feeds the
    decoded codes of the given nondecreasing source frames, repeats included,
    into ``hasher`` during the same decode pass.

    ``decode=False`` checks every row, mask and PTS from demuxed packets only.
    Callers use it when the pictures are byte copies of an already decoded and
    verified source, so the codes and their mask consistency are already known.
    """
    if not decode and select_codes is not None:
        raise ValueError("selected depth codes require a decode pass")
    selected = Counter(select_codes[0]) if select_codes is not None else None
    declaration = document(root, f"{evidence_path}/profile.json")
    profile = DepthProfile(
        **{
            key: declaration[key]
            for key in ("depth_min", "depth_max", "shift", "use_log", "version")
        }
    )
    if (
        declaration.get("profile_sha256") != profile.sha256
        or {k: v for k, v in declaration.items() if k not in {"profile_sha256", "feature_info"}}
        != profile.document()
    ):
        raise ValueError("depth profile hash/parameters mismatch")
    expected_info = {**profile.metadata(), "video.fps": fps}
    if declaration["feature_info"] != expected_info or any(
        feature["info"].get(key) != value for key, value in expected_info.items()
    ):
        raise ValueError("official depth metadata does not match frozen profile")
    report = document(root, f"{evidence_path}/report.json")
    encoding = report["video_encoding"]
    if "encoder_profile" in encoding or "encoder_configuration_sha256" in encoding:
        configuration = {
            key: encoding.get(key)
            for key in ("encoder_profile", "pyav_version", "ffmpeg_libraries", "encoder_options")
        }
        actual = hashlib.sha256(
            json.dumps(configuration, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        if (
            not isinstance(configuration["encoder_profile"], str)
            or not configuration["encoder_profile"]
            or encoding.get("encoder_configuration_sha256") != actual
        ):
            raise ValueError("depth encoder configuration hash mismatch")
    source_profiles = report.get("source_profiles", {})
    if (
        not isinstance(source_profiles, dict)
        or len(source_profiles) > 64
        or type(report.get("source_contract_required", False)) is not bool
    ):
        raise ValueError("invalid depth source profile inventory")
    for digest, source_profile in source_profiles.items():
        if digest != profile_hash(source_profile):
            raise ValueError("depth source profile hash mismatch")
    if (
        report["profile_sha256"] != profile.sha256
        or report["frames"] != frame_count
        or report["video_encoding"]["video_sha256"] != file_hash(video)
        or report["video_encoding"]["lossless_codes"] is not True
        or report["quantization"]["half_cell_bound_passed"] is not True
    ):
        raise ValueError("depth encoding evidence mismatch")
    rows = parquet_rows(package_file(root, f"{evidence_path}/frames.parquet"))
    masks = parquet_rows(package_file(root, f"{evidence_path}/validity/flags.parquet"))
    observed, count, with_source = hashlib.sha256(), 0, False
    previous_source = None
    previous_source_ts = None
    totals = dict.fromkeys(
        (
            "pixels",
            "valid_pixels",
            "invalid_pixels",
            "saturated_low_pixels",
            "saturated_high_pixels",
            "unclipped_pixels",
            "missing_frames",
            "repeated_frames",
        ),
        0,
    )
    maximum_error = None
    with av.open(str(video)) as container:
        stream = container.streams.video[0]
        parallel_decode(stream)
        if (stream.codec_context.name, stream.codec_context.format.name) != ("hevc", "gray12le"):
            raise ValueError("depth requires HEVC gray12le")
        if report["video_encoding"]["codec_profile"] != stream.codec_context.profile:
            raise ValueError("depth codec profile differs from actual stream")
        frames = (
            container.decode(stream)
            if decode
            else (packet for packet in container.demux(stream) if packet.size)
        )
        for frame in frames:
            row, mask = next(rows, None), next(masks, None)
            target = next(target_rows, None)
            if (
                row is None
                or mask is None
                or target is None
                or row["frame_index"] != count
                or mask["frame_index"] != count
                or row["profile_sha256"] != profile.sha256
                or hashlib.sha256(mask["flags_png"]).hexdigest() != row["mask_sha256"]
            ):
                raise ValueError("depth video/source/mask frame mapping mismatch")
            if row["target_timestamp_ns"] != target["hc.timestamp_ns"]:
                raise ValueError("depth source mapping targets a different Episode time grid")
            # Raw RGB/depth evidence has no reference exposure when both images
            # are missing. Only source verification may accept that explicit
            # absence; every final Episode still requires its integer grid time.
            absent_reference = (
                allow_missing_reference
                and row["missing"] is True
                and row["target_timestamp_ns"] is None
            )
            if type(row["missing"]) is not bool or (
                type(row["target_timestamp_ns"]) is not int and not absent_reference
            ):
                raise ValueError("depth temporal status has an invalid timestamp/missing flag")
            undated = row.get("source_clock") == "unavailable"
            if undated and (row["missing"] or row["source_timestamp_ns"] is not None):
                raise ValueError("unavailable depth source clock conflicts with source evidence")
            if not row["missing"] and (
                (type(row["source_timestamp_ns"]) is not int and not undated)
                or type(row["source_seq"]) is not int
                or not isinstance(row["source_id"], str)
                or not row["source_id"]
            ):
                raise ValueError("depth source unit/identity missing")
            identity = None if row["missing"] else (row["source_id"], row["source_seq"])
            identity_ts = (
                None
                if row["missing"]
                else (row["source_id"], row["source_seq"], row["source_timestamp_ns"])
            )
            error = (
                None if row["missing"] or undated else row["source_timestamp_ns"] - row["target_timestamp_ns"]
            )
            threshold = row["max_time_error_ns"]
            association_target = row.get(
                "association_target_timestamp_ns", row["target_timestamp_ns"]
            )
            if not row["missing"] and type(association_target) is not int:
                raise ValueError("depth association reference is absent")
            threshold_error = (
                None if row["missing"] or undated else row["source_timestamp_ns"] - association_target
            )
            expected_repeated = identity is not None and identity == previous_source
            zero_seq_distinct_ts = (
                expected_repeated
                and row["source_seq"] == 0
                and not undated
                and identity_ts != previous_source_ts
            )
            repeated_mismatch = (
                False
                if zero_seq_distinct_ts
                else row["repeated"] != expected_repeated
            )
            if (
                row["time_error_ns"] != error
                or threshold is not None
                and (type(threshold) is not int or threshold < 0)
                or row["time_threshold_exceeded"]
                != (
                    undated or (threshold_error is not None
                    and threshold is not None and abs(threshold_error) > threshold)
                )
                or repeated_mismatch
            ):
                raise ValueError("depth temporal status differs from original source identity/time")
            previous_source = identity
            previous_source_ts = identity_ts
            expected_source = () if row["missing"] or undated else (row["source_timestamp_ns"],)
            for kind, expected in (
                ("source_timestamps_ns", list(expected_source)),
                ("time_error_ns", row["time_error_ns"]),
                ("repeated", row["repeated"]),
            ):
                column = f"hc.{kind}.{feature_key}"
                if column in target:
                    actual = (
                        json.loads(target[column])
                        if isinstance(target[column], str)
                        else target[column]
                    )
                    if actual != expected:
                        raise ValueError("depth and aligned step source evidence differ")
            with Image.open(io.BytesIO(mask["flags_png"])) as image:
                flags = np.asarray(image)
            pixels = frame.to_ndarray(format="gray12le") if decode else None
            if (
                flags.dtype != np.uint8
                or flags.shape != tuple(feature["shape"][:2])
                or pixels is not None and pixels.shape != flags.shape
                or np.any(flags > 7)
                or np.any((flags & 6 != 0) & (flags & 1 == 0))
                or np.any(flags & 6 == 6)
            ):
                raise ValueError("depth mask flags/shape invalid")
            if pixels is not None and (
                np.any(pixels[flags & 1 == 0] != 0)
                or np.any(pixels[flags & 2 != 0] != 0)
                or np.any(pixels[flags & 4 != 0] != 4095)
            ):
                raise ValueError("depth invalid/saturated codes differ from mask flags")
            counts = dict(
                pixels=flags.size,
                valid_pixels=int((flags & 1 != 0).sum()),
                invalid_pixels=int((flags & 1 == 0).sum()),
                saturated_low_pixels=int((flags & 2 != 0).sum()),
                saturated_high_pixels=int((flags & 4 != 0).sum()),
                unclipped_pixels=int((flags == 1).sum()),
            )
            if (
                any(row[key] != value for key, value in counts.items())
                or row["half_cell_bound_passed"] is not True
            ):
                raise ValueError("depth per-frame validity/error report differs from stored masks")
            for key, value in counts.items():
                totals[key] += value
            totals["missing_frames"] += int(row["missing"])
            totals["repeated_frames"] += int(row["repeated"])
            value = row["unclipped_max_error_m"]
            if counts["unclipped_pixels"]:
                percentiles = [
                    row[f"unclipped_p{percentile}_error_m"] for percentile in (50, 95, 99)
                ]
                if any(
                    type(v) not in (int, float) or not math.isfinite(v) or v < 0
                    for v in [*percentiles, value]
                ) or [*percentiles, value] != sorted([*percentiles, value]):
                    raise ValueError("depth quantization error statistics are inconsistent")
                maximum_error = value if maximum_error is None else max(maximum_error, value)
            elif any(
                row[key] is not None
                for key in (
                    "unclipped_max_error_m",
                    "unclipped_p50_error_m",
                    "unclipped_p95_error_m",
                    "unclipped_p99_error_m",
                )
            ):
                raise ValueError("depth error report claims measurements for absent valid pixels")
            if row["missing"]:
                if (
                    flags.any()
                    or pixels is not None and pixels.any()
                    or target.get(f"hc.valid.{feature_key}", False) is not False
                    or row.get("source_profile_sha256") is not None
                    or any(
                        row[k] is not None
                        for k in (
                            "source_seq",
                            "source_timestamp_ns",
                            "depth_scale_m_per_unit",
                            "source_dtype",
                        )
                    )
                ):
                    raise ValueError("missing depth frame claims measurement/source")
            else:
                scale = row["depth_scale_m_per_unit"]
                if (
                    scale is None
                    or not math.isfinite(scale)
                    or scale <= 0
                ):
                    raise ValueError("depth source unit/identity missing")
                with_source = True
                source_digest = row.get("source_profile_sha256")
                if source_digest is not None or report.get("source_contract_required"):
                    source_profile = source_profiles.get(source_digest)
                    if source_profile is None:
                        raise ValueError("depth frame source profile missing")
                    dtype = np.dtype(row["source_dtype"])
                    if (
                        source_profile["scale_m_per_unit"] != scale
                        or (dtype.kind, dtype.itemsize) != ENCODINGS[source_profile["encoding"]]
                    ):
                        raise ValueError("depth frame units/dtype differ from source profile")
            if frame.pts is None or abs(float(frame.pts * frame.time_base) - count / fps) > 1e-6:
                raise ValueError("depth PTS mismatch")
            if pixels is None:
                count += 1
                continue
            codes = pixels.astype("<u2").tobytes()
            observed.update(codes)
            if selected is not None:
                for _ in range(selected.get(count, 0)):
                    select_codes[1].update(codes)
            count += 1
    if (
        count != frame_count
        or next(rows, None) is not None
        or next(masks, None) is not None
        or not with_source
        and report.get("measurement_status") != "NO_SOURCE_FRAMES"
        or decode and observed.hexdigest() != report["video_encoding"]["codes_sha256"]
        or report["totals"] != totals
        or report["quantization"]["unclipped_max_error_m"] != maximum_error
    ):
        raise ValueError("depth completeness/code hash mismatch")
    expected_status = missing_measurement_status(totals, count).get("measurement_status")
    if "measurement_status" in report and report["measurement_status"] != expected_status:
        raise ValueError("depth measurement status differs from actual masks/source frames")
    if "hc.stats_status" in feature["info"] and (
        feature["info"]["hc.stats_status"] != "NO_VALID_PIXELS"
        or totals["valid_pixels"] != 0
        or feature["info"].get("hc.stats_valid_pixels") != 0
    ):
        raise ValueError("depth statistics availability differs from actual valid pixels")
    return totals


@reuse_verified_package
@timed("PACKAGE_VALIDATION")
def validate_package(root: Path, source: PackageInput) -> PackageManifest:
    root = Path(root)
    info = document(root, "meta/info.json")
    if info.get("codebase_version") != "v3.0" or info.get("total_episodes") != 1:
        raise ValueError("primary package must be one independent LeRobot v3 Episode")
    frames, fps = info["total_frames"], info["fps"]
    if not isinstance(frames, int) or frames <= 0 or not math.isfinite(fps) or fps <= 0:
        raise ValueError("invalid frame count/frequency")
    features = info["features"]
    sparse = info.get("hc.training_policy") == "drop_invalid_rows_preserve_source_time/v1"
    media_frames = info.get("hc.media_frame_count", frames) if sparse else frames
    compacted = info.get("hc.media_selection") == "selected-rows-cfr/v1"
    if compacted and (not sparse or media_frames != frames):
        raise ValueError("compacted media must contain exactly one frame per retained sample")
    if not set(source.required_features).issubset(features):
        raise ValueError("declared source modality missing from complete package")
    depths = {key for key, f in features.items() if f.get("info", {}).get("is_depth_map")}
    if depths != set(source.required_depth_features):
        raise ValueError("collected depth features differ from complete package")
    origin = document(root, "hc/source.json")
    if (
        origin.get("identity") != source.identity.model_dump(mode="json")
        or origin.get("source_sha256") != source.source_sha256
    ):
        raise ValueError("package provenance differs from frozen source")
    modalities = document(root, "hc/modalities.json")
    for path in (
        "meta/stats.json",
        "hc/calibration.json",
        "hc/conversion_report.json",
        "hc/quality.json",
    ):
        document(root, path)
    if (root / "hc/quality_rules.json").exists():
        from hc_data_platform.quality.evidence import QcRuleEvidence
        from hc_data_platform.quality.models import QcReportV1

        evidence = QcRuleEvidence.model_validate(document(root, "hc/quality_rules.json"))
        quality = document(root, "hc/quality.json")
        report = QcReportV1.model_validate(quality.get("quality_report", quality))
        evidence.validate_report(report)
        if (
            evidence.source_sha256 != source.source_sha256
            or evidence.rollout_id != source.identity.rollout_id
        ):
            raise ValueError("QC rule evidence belongs to another Episode source")
        if (
            quality.get("rule_evidence") is not None
            and QcRuleEvidence.model_validate(quality["rule_evidence"]) != evidence
        ):
            raise ValueError("recording and package rule evidence differ")
    tasks = list(parquet_rows(package_file(root, "meta/tasks.parquet")))
    episodes = list(parquet_rows(package_file(root, EPISODES_PATH)))
    if (
        len(episodes) != 1
        or len(tasks) != info["total_tasks"]
        or not tasks
        or {t["task_index"] for t in tasks} != set(range(len(tasks)))
    ):
        raise ValueError("episode/task metadata mismatch")
    episode = episodes[0]
    if any(
        episode.get(key) != value
        for key, value in {
            "episode_index": 0,
            "length": frames,
            "dataset_from_index": 0,
            "dataset_to_index": frames,
            "data/chunk_index": 0,
            "data/file_index": 0,
        }.items()
    ):
        raise ValueError("independent Episode offsets/indexes invalid")
    parquet = pq.ParquetFile(package_file(root, DATA_PATH))
    if parquet.metadata.num_rows != frames:
        raise ValueError("numerical row count mismatch")
    for key, feature in features.items():
        if feature["dtype"] == "video":
            continue
        shape = feature.get("shape")
        if not shape or any(not isinstance(n, int) or n < 1 for n in shape):
            raise ValueError("invalid numerical feature shape")
        expected = pa.type_for_alias(feature["dtype"])
        if shape != [1]:
            for width in reversed(shape):
                expected = pa.list_(expected, width)
        if (
            key not in parquet.schema_arrow.names
            or parquet.schema_arrow.field(key).type != expected
        ):
            raise ValueError(f"numerical feature dtype/shape differs from official metadata: {key}")
    offset = 0
    previous_stamp = previous_media = None
    for batch in parquet.iter_batches(batch_size=4096):
        columns = batch.to_pydict()
        count = batch.num_rows
        index = list(range(offset, offset + count))
        if (
            columns.get("index") != index
            or columns.get("frame_index") != index
            or columns.get("episode_index") != [0] * count
            or any(t not in range(len(tasks)) for t in columns["task_index"])
            or (
                not sparse
                and not np.allclose(
                    columns["timestamp"],
                    np.asarray(index) / fps,
                    rtol=0,
                    atol=max(1e-6, frames / fps * 1.2e-7),
                )
            )
        ):
            raise ValueError("data indexes/timestamps invalid")
        if sparse:
            for row in batch.to_pylist():
                stamp, media_index = row["hc.timestamp_ns"], row["hc.video_frame_index"]
                if (
                    not row["hc.sample_valid"]
                    or type(stamp) is not int
                    or previous_stamp is not None
                    and stamp <= previous_stamp
                    or type(media_index) is not int
                    or not 0 <= media_index < media_frames
                    or previous_media is not None
                    and media_index <= previous_media
                    or abs(row["timestamp"] - (stamp - info["hc.time_origin_ns"]) / 1e9) > 1e-9
                    or abs(row["hc.video_timestamp"] - media_index / fps) > 1e-9
                ):
                    raise ValueError("invalid sparse capture timestamp/media reference")
                previous_stamp, previous_media = stamp, media_index
        for key, feature in features.items():
            if feature["dtype"] != "video" and key not in columns:
                raise ValueError(f"missing declared numerical feature: {key}")
        offset += count
    if sparse:
        from .capture.selection_validation import validate_capture_selection

        validate_capture_selection(root, info)
    def check_video(key, feature):
        if "/" in key or "\\" in key:
            raise ValueError("unsafe video feature key")
        relative = VIDEO_PATH.format(video_key=key, chunk_index=0, file_index=0)
        video = package_file(root, relative)
        if any(
            episode.get(f"videos/{key}/{suffix}") != value
            for suffix, value in {
                "chunk_index": 0,
                "file_index": 0,
                "from_timestamp": 0.0,
                "to_timestamp": media_frames / fps,
            }.items()
        ):
            raise ValueError("video offset mismatch")
        if key in depths:
            # Each camera thread reads the Parquet evidence through its own handle.
            data = pq.ParquetFile(package_file(root, DATA_PATH))
            if "hc.timestamp_ns" not in data.schema_arrow.names:
                raise ValueError("depth reuse requires exact Episode timestamp evidence")
            target_columns = ["hc.timestamp_ns"] + [
                f"hc.{kind}.{key}"
                for kind in ("source_timestamps_ns", "time_error_ns", "repeated", "valid")
                if f"hc.{kind}.{key}" in data.schema_arrow.names
            ]
            evidence_parquet = (
                pq.ParquetFile(package_file(root, "hc/recording/aligned_rows.parquet"))
                if sparse
                else data
            )
            if compacted:
                # Media is dense; depth association evidence retains the original grid time.
                evidence_columns = list(dict.fromkeys([*target_columns, "hc.alignment_timestamp_ns"]))
                target_rows = (
                    {**row, "hc.timestamp_ns": row["hc.alignment_timestamp_ns"]}
                    for batch in data.iter_batches(
                        batch_size=128, columns=evidence_columns
                    )
                    for row in batch.to_pylist()
                )
            else:
                target_rows = (
                    row
                    for batch in evidence_parquet.iter_batches(
                        batch_size=128, columns=target_columns
                    )
                    for row in batch.to_pylist()
                )
            depth_totals = validate_depth(
                root,
                modalities["depth"][key]["evidence_path"],
                video,
                feature,
                media_frames,
                fps,
                target_rows=target_rows,
                feature_key=key,
            )
            depth_info = feature["info"]
            if (
                "hc.stats_valid_pixels" in depth_info
                and depth_info["hc.stats_valid_pixels"] != depth_totals["valid_pixels"]
            ):
                raise ValueError("depth statistics valid-pixel count differs from masks")
            if depth_totals["valid_pixels"] == 0 and (
                depth_info.get("hc.stats_status") != "NO_VALID_PIXELS"
                or depth_info.get("hc.stats_valid_pixels") != 0
                or key in document(root, "meta/stats.json")
                or any(column.startswith(f"stats/{key}/") for column in episode)
            ):
                raise ValueError("depth statistics claim measurements for absent valid pixels")
        else:
            # RGB pixels are not compared with any evidence here; the writer's
            # inspect_video decoded every frame. Packet timestamps and the
            # stream geometry give the same count/time-grid/shape checks.
            count = 0
            with av.open(str(video)) as container:
                stream = container.streams.video[0]
                if [stream.codec_context.height, stream.codec_context.width, 3] != feature["shape"]:
                    raise ValueError("RGB dimensions/time grid mismatch")
                stamps = []
                for packet in container.demux(stream):
                    if not packet.size:
                        continue
                    if packet.pts is None:
                        raise ValueError("RGB dimensions/time grid mismatch")
                    stamps.append(packet.pts)
                # Presentation order; without B-frames it equals decode order.
                stamps.sort()
                for count, pts in enumerate(stamps):
                    if abs(float(pts * stream.time_base) - count / fps) > 1e-6:
                        raise ValueError("RGB dimensions/time grid mismatch")
                count = len(stamps)
            if count != media_frames:
                raise ValueError("RGB frame count mismatch")

    videos = [(key, feature) for key, feature in features.items() if feature["dtype"] == "video"]
    with ThreadPoolExecutor(max_workers=max(1, min(4, len(videos)))) as pool:
        for future in [pool.submit(check_video, key, feature) for key, feature in videos]:
            future.result()
    files = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            if path.is_symlink():
                raise ValueError("package symlink forbidden")
            continue
        relative = path.relative_to(root).as_posix()
        if relative in {"hc/manifest.json", "hc/commit.json"}:
            package_file(root, relative, receipt=True)
            continue
        package_file(root, relative)
        media_type = {
            ".json": "application/json",
            ".mp4": "video/mp4",
            ".parquet": "application/vnd.apache.parquet",
        }.get(path.suffix, "application/octet-stream")
        files.append(
            FileEntry(
                path=relative,
                size=path.stat().st_size,
                sha256=file_hash(path),
                media_type=media_type,
            )
        )
    manifest = PackageManifest(input=source, frame_count=frames, files=tuple(files))
    if any((root / name).exists() for name in ("hc/manifest.json", "hc/commit.json")):
        # Downloaded packages include these two self-excluding receipts. Verify
        # their complete content contract; never silently omit a forged receipt.
        manifest_path = package_file(root, "hc/manifest.json", receipt=True)
        receipt_path = package_file(root, "hc/commit.json", receipt=True)
        if manifest_path.stat().st_size > 16 * 1024**2 or receipt_path.stat().st_size > 1024**2:
            raise ValueError("package receipt exceeds size limit")
        saved = PackageManifest.model_validate_json(manifest_path.read_bytes())
        receipt = CommitReceipt.model_validate_json(receipt_path.read_bytes())
        data = receipt.data
        if (
            saved != manifest
            or receipt.manifest_sha256 != file_hash(manifest_path)
            or receipt.idempotency_key != source.idempotency_key
            or data.identity != source.identity
            or data.data_version_id != source.data_version_id
            or data.content_hash != manifest.content_hash
            or data.schema_snapshot_id != source.schema_snapshot_id
            or data.package_prefix != source.package_prefix
            or data.frame_count != frames
        ):
            raise ValueError("downloaded package receipt/manifest/content mismatch")
    return manifest
