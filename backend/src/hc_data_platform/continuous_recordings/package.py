"""Authorized recording windows -> independent RGB-D package preparation.

Only committed recording assets enter this worker-local path. Publication uses
the Episode store; public READY authorization is never used to read input assets.
"""

import json
import math
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import copy_context
from datetime import datetime
from fractions import Fraction
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

import av

from hc_data_platform import recording_fields
from hc_data_platform.core.ingest_timing import dataset_episode_id, timed
from hc_data_platform.data_formats.depth_evidence import file_hash
from hc_data_platform.data_formats.feature_names import feature_names
from hc_data_platform.data_formats.holobrain_depth import ENCODER_PROFILE
from hc_data_platform.data_formats.rgb_video import RGB_PROFILES, WINDOW_RGB_PROFILE, RgbVideoWriter
from hc_data_platform.data_formats.video import RGB_STATISTICS_HISTOGRAM
from hc_data_platform.episode_store.bundle_models import FrozenObject
from hc_data_platform.episode_store.depth_window import VERSION as WINDOW_VERSION
from hc_data_platform.episode_store.depth_window import prepare_depth_window
from hc_data_platform.episode_store.frame_window import DepthWindow
from hc_data_platform.episode_store.models import EpisodeIdentity, FileEntry, PackageInput, digest
from hc_data_platform.episode_store.native_plan import NativeFile, NativeVideo
from hc_data_platform.episode_store.prepared_assets import PreparedAssets, PreparedVideo
from hc_data_platform.episode_store.recording_plan import (
    RecordingEpisodePlan,
    recording_request_hash,
)
from hc_data_platform.episode_store.validation import parquet_rows
from hc_data_platform.lance_catalog.models import DatasetSchemaSnapshot

from .action_labels import ALIGNED_ACTION_VERSION
from .asset_models import RecordingAsset, RecordingAssetRole, RecordingUpload
from .openarm_grid import frame_at, frame_time

VERSION = "continuous-episode-package/3"


def timestamp_ns(value: datetime):
    return int(value.timestamp()) * 1_000_000_000 + value.microsecond * 1000


def encoding_configuration(rgb_window=WINDOW_RGB_PROFILE):
    return {
        "depth_window": WINDOW_VERSION,
        "depth_encoder_profile": ENCODER_PROFILE,
        "rgb_window": rgb_window,
        "pyav": av.__version__,
        "ffmpeg": {key: list(value) for key, value in av.library_versions.items()},
        "depth_requantized": False,
    }


def inventory(request):
    return tuple(
        sorted(
            (
                NativeFile(
                    relative_path=item.relative_path,
                    object=FrozenObject(item.object_key, item.size_bytes, item.content_sha256),
                )
                for item in request.assets
            ),
            key=lambda item: item.relative_path,
        )
    )


@contextmanager
def recording_files(request, connections, storage):
    """Recheck full tenant + finalized slice + committed upload before localization."""
    source = request.projection
    from hc_data_platform.core.context import current_request_context

    context = current_request_context()
    scope = (source.organization_id, source.project_id, source.region_code)
    if scope != (context.organization_id, context.project_id, context.region_code) or not (
        context.service_identity
    ):
        raise PermissionError("recording preparation requires its exact worker scope")
    connection = connections()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """SELECT u.upload_document,p.start_offset_ns,p.end_offset_ns
                FROM ingest.recording_uploads u
                JOIN ingest.continuous_recordings r ON r.organization_id=u.organization_id
                  AND r.project_id=u.project_id AND r.region_code=u.region_code
                  AND r.recording_upload_id=u.upload_id
                JOIN ingest.recording_episode_processing p ON p.organization_id=r.organization_id
                  AND p.project_id=r.project_id AND p.region_code=r.region_code
                  AND p.recording_id=r.recording_id
                WHERE u.organization_id=%s AND u.project_id=%s AND u.region_code=%s
                  AND u.upload_id=%s AND r.recording_id=%s AND p.episode_id=%s
                  AND u.status='COMMITTED'""",
                (*scope, source.recording_upload_id, source.recording_id, source.episode_id),
            )
            row = cursor.fetchone()
            if row is None or (row[1], row[2]) != (request.start_offset_ns, request.end_offset_ns):
                raise PermissionError("recording window differs from committed source ledger")
            upload = RecordingUpload.model_validate(row[0])
            if (
                upload.command.recording_config != request.recording_config
                or upload.command.robot_id != source.robot_id
                or upload.command.collection_task_id != source.collection_task_id
            ):
                raise PermissionError("recording identity/configuration differs from workflow")
            cursor.execute(
                """SELECT asset_document FROM ingest.recording_upload_assets
                WHERE organization_id=%s AND project_id=%s AND region_code=%s
                  AND upload_id=%s AND status='COMMITTED' ORDER BY asset_path""",
                (*scope, source.recording_upload_id),
            )
            assets = [RecordingAsset.model_validate(item[0]) for item in cursor.fetchall()]
    finally:
        connection.close()
    expected = {
        (
            str(item.asset_id),
            item.manifest.path,
            item.manifest.role,
            item.manifest.camera_id,
            item.manifest.media_type,
            item.object_key,
            item.manifest.size,
            item.manifest.sha256,
        )
        for item in assets
    }
    actual = {
        (
            item.asset_id,
            item.relative_path,
            item.role,
            item.camera_id,
            item.media_type,
            item.object_key,
            item.size_bytes,
            item.content_sha256,
        )
        for item in request.assets
    }
    if expected != actual or len(expected) != len(request.assets):
        raise PermissionError("recording assets differ from complete committed upload")
    frozen = inventory(request)  # Validates every path, including unread originals.
    roles = {item.relative_path: item.role for item in request.assets}
    from hc_data_platform.storage.local_cache import local_cache_for

    cache = local_cache_for(storage)
    # Under the cache's own filesystem, cached inputs are hard links, not copies.
    work = None
    if getattr(cache, "root", None) is not None:
        work = cache.root / ".work"
        work.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="recording-package-", dir=work) as temporary:
        root = Path(temporary)
        # Each file is localized on first read; a stage that does not read the
        # selected MCAP or a camera never copies it to the temporary directory.
        paths = LocalizedFiles()
        from .derived_cache import DerivedCache

        derived = DerivedCache(storage, connections, scope, root)
        for file in frozen:
            # Originals stay immutable in Raw. The selected provenance file is
            # copied below; robot archives and whole MCAP are not new primaries.
            if (
                request.recording_config.recorder_version
                in {
                    "openarm-session/v2",
                    "native-mcap-recording/1",
                    "native-mcap-recording/2",
                    "native-mcap-recording/3",
                    "native-mcap-recording/4",
                }
                and roles[file.relative_path] is RecordingAssetRole.AUXILIARY
                and file.relative_path.startswith("source/original/")
            ):
                continue
            if (
                request.recording_config.recorder_version.startswith("native-mcap-recording/")
                and file.relative_path == "source/selected.mcap"
            ):
                # Only export consumes this rebuildable intermediate. Slice preparation
                # reads the videos, sensors and frame map, including for legacy receipts.
                continue
            paths.add(
                file.relative_path,
                partial(
                    derived.localize,
                    file.object.key,
                    file.relative_path,
                    file.object.size,
                    file.object.sha256,
                    root / file.relative_path,
                ),
            )
        if "mcap-provenance.json" in paths:
            provenance = read_json(paths["mcap-provenance.json"])
            if provenance.get("selected_mcap"):
                from hc_data_platform.episode_store.selected_cache import selected_reference

                selected = next(
                    (f for f in frozen if f.relative_path == "source/selected.mcap"), None
                )
                if selected is None:
                    selected = selected_reference(provenance)
                # Only episode-native-capture/1 plans read these bytes; newer
                # plans freeze a reference to them, so they are never copied.
                paths.add(
                    "source/selected.mcap",
                    partial(
                        derived.localize,
                        selected.object.key,
                        selected.relative_path,
                        selected.object.size,
                        selected.object.sha256,
                        root / "source/selected.mcap",
                    ),
                )
        yield upload, paths


class LocalizedFiles(Mapping):
    """Relative path -> local file, localized when first read."""

    def __init__(self):
        self._loaders, self._paths = {}, {}

    def add(self, relative, loader):
        self._loaders[relative] = loader

    def __contains__(self, relative):
        return relative in self._loaders

    def __getitem__(self, relative):
        if relative not in self._paths:
            self._paths[relative] = self._loaders[relative]()
        return self._paths[relative]

    def __iter__(self):
        return iter(self._loaders)

    def __len__(self):
        return len(self._loaders)


def read_json(path):
    if path.stat().st_size > 16 * 1024 * 1024:
        raise ValueError("recording JSON evidence exceeds the bounded document limit")
    return json.loads(path.read_bytes())


def source_context(request, upload, paths):
    config_asset = next(
        item for item in request.assets if item.role is RecordingAssetRole.RECORDING_CONFIG
    )
    if (
        type(request.recording_config).model_validate(read_json(paths[config_asset.relative_path]))
        != request.recording_config
    ):
        raise ValueError("recording config bytes differ from committed command")
    origin = timestamp_ns(upload.command.capture_started_at)
    if request.recording_config.recorder_version in {"native-mcap-recording/3", "native-mcap-recording/4"}:
        origin = read_json(paths["mcap-provenance.json"])["source_origin_ns"]
    facts = {
        "capture_started_at": upload.command.capture_started_at.isoformat(),
        "recording_origin_ns": origin,
    }
    media = {}
    if "recording-media.json" in paths:
        declaration = read_json(paths["recording-media.json"])
        if not isinstance(declaration, dict) or declaration.get("format") != "hc-recording-media/1":
            raise ValueError("unsupported recording media declaration")
        media = declaration.get("cameras")
        if not isinstance(media, dict) or set(media) != {
            camera.camera_id for camera in request.recording_config.cameras
        }:
            raise ValueError("recording media declaration requires every configured camera")
        facts["media_contract"] = "recording-media.json"
    elif request.recording_config.recorder_version == "openarm-session/v2":
        provenance = read_json(paths["capture-provenance.json"])
        if provenance["processor_version"] not in {
            "openarm-raw-platform/3",
            "openarm-raw-platform/4",
            "openarm-raw-platform/5",
            "openarm-raw-platform/6",
            "openarm-raw-platform/7",
            "openarm-raw-platform/8",
            "openarm-raw-platform/9",
            "openarm-raw-platform/10",
            "openarm-raw-platform/11",
        }:
            raise ValueError("recording derivation requires an explicit media contract")
        originals = {item.relative_path: item for item in request.assets}
        if (
            originals["source/original/manifest.json"].content_sha256
            != provenance["original_manifest_sha256"]
        ):
            raise ValueError("recording grid provenance differs from original manifest")
        origin = provenance["source_t0_ns"]
        if provenance.get("timeline_mode") == "primary_camera":
            # Version 9 associates against actual primary exposures, then writes
            # a CFR export starting at the first exposure. The record-button
            # timestamp is no longer the origin of that export grid. Read its
            # exact integer origin from the already hash-verified frame trace.
            if provenance["processor_version"] not in {
                "openarm-raw-platform/9",
                "openarm-raw-platform/10",
                "openarm-raw-platform/11",
            }:
                raise ValueError("unsupported primary-camera media contract")
            with paths["source/frames.jsonl"].open() as stream:
                first_line = stream.readline(16 * 1024 * 1024 + 1)
            if len(first_line) > 16 * 1024 * 1024:
                raise ValueError("recording frame evidence exceeds the bounded document limit")
            first = json.loads(first_line)
            origin = first["row"]["export_grid_origin_ns"]
            if (
                type(origin) is not int
                or not provenance["source_t0_ns"] <= origin < provenance["source_end_ns"]
                or first["source_frame"] != 0
                or first["offset_ns"] != 0
                or first["row"]["export_target_time_ns"] != origin
                or first["row"]["target_time_ns"] != origin
            ):
                raise ValueError("recording primary-camera grid differs from frame evidence")
            facts["timeline_mode"] = "primary_camera"
        if type(origin) is not int or not 0 <= origin < 2**63:
            raise ValueError("recording source grid requires exact integer nanoseconds")
        facts.update(
            source_grid_origin_ns=origin,
            capture_to_source_grid_offset_ns=origin - facts["recording_origin_ns"],
            grid_provenance="capture-provenance.json",
        )
        # This adapter follows the versioned producer's exact topic contract.
        # It does not infer depth from HEVC alone or from a camera name suffix.
        for camera in request.recording_config.cameras:
            for source_id in provenance["depth_sources"]:
                if camera.modality_key == recording_fields.image_key(source_id, True):
                    media[camera.camera_id] = {
                        "kind": "depth",
                        "video_path": f"videos/{source_id}_depth.mp4",
                        "evidence_path": f"hc/depth/{source_id}",
                    }
    videos = {
        item.camera_id: item.relative_path
        for item in request.assets
        if item.role is RecordingAssetRole.RAW_VIDEO
    }
    for camera, item in media.items():
        if (
            not isinstance(item, dict)
            or item.get("kind") not in {"rgb", "depth"}
            or item.get("video_path") != videos.get(camera)
        ):
            raise ValueError("recording media declaration differs from committed camera assets")
        if item["kind"] == "depth":
            prefix = item.get("evidence_path")
            if not isinstance(prefix, str):
                raise ValueError("depth declaration requires a committed HC evidence directory")
            FileEntry(
                path=prefix + "/profile.json",
                size=1,
                sha256="0" * 64,
                media_type="application/json",
            )
            if any(
                prefix + "/" + name not in paths
                for name in (
                    "profile.json",
                    "report.json",
                    "frames.parquet",
                    "validity/flags.parquet",
                )
            ):
                raise ValueError("depth declaration omits required committed evidence")
    return origin, facts, media


def timeline(request, origin):
    if request.recording_config.recorder_version in {
        "openarm-session/v2",
        "native-mcap-recording/1",
        "native-mcap-recording/2",
    }:
        first, stop = (
            frame_at(request.start_offset_ns, request.alignment_profile.frequency_hz),
            frame_at(request.end_offset_ns, request.alignment_profile.frequency_hz),
        )
        if first >= stop:
            raise ValueError("recording slice has no canonical frames")
        return origin + frame_time(first, request.alignment_profile.frequency_hz), frame_time(
            stop - first, request.alignment_profile.frequency_hz
        )
    return origin + request.start_offset_ns, request.end_offset_ns - request.start_offset_ns


def preserved_frames(request, paths):
    """Original row index and MCAP offset, never inferred from nominal FPS."""
    if request.recording_config.recorder_version not in {"native-mcap-recording/3", "native-mcap-recording/4"}:
        return None
    result = []
    with paths["source/frames.jsonl"].open() as stream:
        for line in stream:
            row = json.loads(line)
            if request.start_offset_ns <= row["offset_ns"] < request.end_offset_ns:
                result.append((row["source_frame"], row["offset_ns"]))
    if not result:
        raise ValueError("selected window has no source frames")
    return result


def _infer_robot_type(snapshot, mcap_provenance, robot_id: str) -> str:
    snapshot = snapshot or {}
    adapter_cfg = snapshot.get("effective_adapter", {}).get("configuration", {})
    output = snapshot.get("output", {})
    for candidate in (
        snapshot.get("robot_type"),
        adapter_cfg.get("robot_type"),
        output.get("robot_type"),
    ):
        if isinstance(candidate, str) and candidate.strip() and candidate != "unknown":
            return candidate.strip()
    timeline = str((mcap_provenance or {}).get("training_timeline") or "")
    if timeline.startswith("x1-"):
        return "hc_x1"
    features = output.get("features", {})
    state_names = set((features.get("observation.state") or {}).get("names") or ())
    if {"Joint1_R", "leg_1", "zhi"}.issubset(state_names):
        return "hc_x1"
    if robot_id and robot_id.strip() and robot_id != "unknown":
        if "openarm" in robot_id.lower():
            return "openarm"
        if "x1" in robot_id.lower():
            return "hc_x1"
        return robot_id.strip()
    return "unknown"


def freeze_plan(request, alignment, manifest, staging, upload, paths, quality, *, schemas=None):
    source = request.projection
    files = {file.relative_path: file for file in inventory(request)}
    origin, clock, declared = source_context(request, upload, paths)
    preserved = preserved_frames(request, paths)
    if alignment.data.start_ns != timeline(request, origin)[0]:
        raise ValueError("recording alignment uses a different source clock")
    mapping = feature_names(sorted(request.alignment_profile.required_modalities))
    cameras = {camera.camera_id: camera for camera in request.recording_config.cameras}
    videos, windows = {}, {}
    for asset in request.assets:
        if asset.role is not RecordingAssetRole.RAW_VIDEO:
            continue
        camera = cameras[asset.camera_id]
        target = mapping[camera.modality_key]
        source_file = files[asset.relative_path]
        with av.open(str(paths[asset.relative_path])) as container:
            stream = container.streams.video[0]
            fps = Fraction(stream.average_rate)
            width, height = stream.width, stream.height
            pix_fmt, codec, count = (
                stream.codec_context.format.name,
                stream.codec_context.name,
                stream.frames,
            )
        if (
            fps != Fraction(str(camera.fps))
            or width != camera.width
            or height != camera.height
            or codec != camera.codec
            or count <= 0
        ):
            raise ValueError("recording video header differs from frozen camera configuration")
        declaration = declared.get(camera.camera_id)
        evidence = {}
        info = {
            "video.fps": float(fps),
            "video.codec": codec,
            "video.pix_fmt": pix_fmt,
            "video.channels": 3,
            "has_audio": False,
        }
        if declaration is not None and declaration["kind"] == "depth":
            if declaration["video_path"] != asset.relative_path:
                raise ValueError("depth contract names a different committed video")
            prefix = declaration["evidence_path"] + "/"
            evidence = {
                name[len(prefix) :]: file for name, file in files.items() if name.startswith(prefix)
            }
            report = read_json(paths[prefix + "report.json"])
            profile = read_json(paths[prefix + "profile.json"])
            if (
                report["video_encoding"]["video_sha256"] != source_file.object.sha256
                or not report.get("source_contract_required")
                or not report.get("source_profiles")
            ):
                raise ValueError("recording depth requires verified source units and video binding")
            info = profile["feature_info"]
        elif pix_fmt.startswith("gray"):
            raise ValueError("recording grayscale depth requires an explicit HC media contract")
        feature = {
            "dtype": "video",
            "shape": [height, width, info["video.channels"]],
            "names": ["height", "width", "channels"],
            "info": info,
        }
        videos[target] = NativeVideo(source=source_file, feature=feature, evidence=evidence)
        offset = request.start_offset_ns - camera.capture_start_offset_ns
        stop = request.end_offset_ns - camera.capture_start_offset_ns
        if offset < 0 or stop <= offset:
            raise ValueError("recording camera does not cover the selected window")
        first = preserved[0][0] if preserved else round(Fraction(offset, 1_000_000_000) * fps)
        windows[target] = DepthWindow(
            first,
            preserved[-1][0] + 1
            if preserved
            else min(count, round(Fraction(stop, 1_000_000_000) * fps)),
            manifest.row_count,
            request.alignment_profile.frequency_hz,
            alignment.data.start_ns,
            source_start_offset_ns=offset,
            source_frames=tuple(i for i, _ in preserved) if preserved else None,
            target_timestamps_ns=tuple(origin + stamp for _, stamp in preserved)
            if preserved
            else None,
        )
    ident = EpisodeIdentity(
        organization_id=source.organization_id,
        project_id=source.project_id,
        region_code=source.region_code,
        dataset_id=request.dataset_id,
        episode_id=dataset_episode_id(source.rollout_id),
        rollout_id=source.rollout_id,
    )
    schema = DatasetSchemaSnapshot.create(
        project_id=source.project_id,
        dataset_id=request.dataset_id,
        schema_snapshot_id=request.schema_snapshot_id,
        frequency_hz=request.alignment_profile.frequency_hz,
        fields={key: "json" for key in mapping},
    )
    if request.capture_snapshot is not None:
        from hc_data_platform.capture_schemes.schema import semantic_schema

        schema = semantic_schema(
            source.project_id,
            request.dataset_id,
            request.capture_snapshot["output"],
            {key: "json" for key in mapping},
            frequency_hz=request.alignment_profile.frequency_hz,
            training_alignment=(request.capture_validation or {}).get("training_alignment"),
        )
        if schemas is not None:
            # Resolve against the immutable server receipt again at packaging.
            # A caller-supplied legacy ID alone never authorizes schema reuse.
            schema = schemas.resolve_capture_schema(schema)
    metadata = {
        "frequency_hz": request.alignment_profile.frequency_hz,
        "capture": request.capture_snapshot,
        "capture_validation": request.capture_validation,
        "task": (request.task_labels[0] if request.task_labels else None)
        or (request.capture_snapshot or {}).get("task_instruction")
        or source.collection_task_id,
        **({"task_labels": list(request.task_labels)} if request.task_labels is not None else {}),
        "source": {
            "recording_id": source.recording_id,
            "recording_upload_id": source.recording_upload_id,
            "slice_id": source.episode_id,
            "start_offset_ns": request.start_offset_ns,
            "end_offset_ns": request.end_offset_ns,
            "clock": clock,
            "inventory": [file.model_dump(mode="json") for file in files.values()],
        },
        "quality": quality,
        **({"quality_rules": quality["rule_evidence"]} if quality.get("rule_evidence") else {}),
        "calibration": {"status": "UNKNOWN", "reason": "no validated calibration declared"},
    }
    if request.alignment_profile.converter_version in {
        "continuous-episode-package/5",
        "continuous-episode-package/6",
        ALIGNED_ACTION_VERSION,
    }:
        # The algorithm belongs to the immutable plan; old in-flight packages
        # retain their original floating-point statistics on retries.
        metadata["rgb_statistics"] = RGB_STATISTICS_HISTOGRAM
    if request.alignment_profile.converter_version in {"continuous-episode-package/6", ALIGNED_ACTION_VERSION}:
        # /6 also uses histogram statistics after selected-row compaction.
        metadata["capture_rgb_statistics"] = RGB_STATISTICS_HISTOGRAM
    if "mcap-provenance.json" in paths:
        metadata["source"]["mcap"] = read_json(paths["mcap-provenance.json"])
    metadata["robot_type"] = _infer_robot_type(
        request.capture_snapshot,
        metadata["source"].get("mcap"),
        source.robot_id,
    )
    recording_evidence = []
    if "source/frames.jsonl" in files:
        recording_evidence.append("hc/recording/source_frames.jsonl")
    calibration = [
        item.relative_path for item in request.assets if item.role is RecordingAssetRole.CALIBRATION
    ]
    if calibration:
        metadata["calibration"] = {
            "status": "PROVIDED_UNVERIFIED",
            "files": ["hc/recording/calibration/" + name for name in calibration],
            "validation": "original declaration preserved; calibration correctness not inferred",
        }
        recording_evidence.extend(metadata["calibration"]["files"])
    metadata["source"]["recording_evidence"] = recording_evidence
    plan = RecordingEpisodePlan.freeze(
        input=PackageInput(
            identity=ident,
            source_sha256=source.source_sha256,
            processor_version=request.alignment_profile.converter_version,
            configuration_sha256="0" * 64,
            schema_snapshot_id=request.schema_snapshot_id,
            required_features=tuple(sorted(mapping.values())),
            required_depth_features=tuple(
                sorted(key for key, video in videos.items() if video.evidence)
            ),
            robot_id=source.robot_id,
            task_id=source.collection_task_id,
            recording_date=upload.command.capture_started_at.date().isoformat(),
        ),
        schema_snapshot=schema,
        metadata=metadata,
        alignment_sha256=staging.content_sha256,
        alignment_version=staging.alignment_version,
        alignment_profile=request.alignment_profile,
        frame_count=manifest.row_count,
        feature_mapping={
            camera.modality_key: mapping[camera.modality_key] for camera in cameras.values()
        },
        videos=videos,
        request_sha256=recording_request_hash(request),
        inventory=tuple(files.values()),
        windows=windows,
        encoding={
            **encoding_configuration(),
            **(
                {"native_capture": "episode-native-reference/1"}
                if "source/selected.mcap" in paths
                else {}
            ),
        },
    )
    plan.validate_recording_bundle(request, alignment, manifest, staging)
    return plan


@timed("RGB_WINDOW")
def prepare_rgb_window(media, window, destination, profile=WINDOW_RGB_PROFILE):
    """Copy an identical whole stream or use the existing RGB clip encoder."""
    fps = Fraction(str(media.feature["info"]["video.fps"]))
    if window.source_frame(0, fps) != window.first_source_frame:
        raise ValueError("RGB window origin differs from frozen frame selection")
    with av.open(str(media.path)) as container:
        stream = container.streams.video[0]
        count = stream.frames
        whole = (
            window.first_source_frame == 0
            and window.stop_source_frame == count
            and window.frame_count == count
            and Fraction(str(window.frequency_hz)) == fps
            and window.source_start_offset_ns in (None, 0)
        )
        if (
            window.stop_source_frame > count
            or window.source_frame(window.frame_count - 1, fps) >= window.stop_source_frame
        ):
            raise ValueError("RGB frame selection extends beyond its frozen source window")
        writer = (
            None
            if whole
            else RgbVideoWriter(
                destination, window.frequency_hz, media.feature["shape"], **RGB_PROFILES[profile]
            )
        )
        index = 0
        try:
            observed = 0
            # A whole stream is copied, not decoded: its packets carry the grid.
            # Without B-frames the demux order is the presentation order.
            frames = (
                (packet for packet in container.demux(stream) if packet.size)
                if whole and not stream.codec_context.has_b_frames
                else container.decode(stream)
            )
            for frame in frames:
                if frame.pts is None or abs(
                    Fraction(frame.pts) * frame.time_base - Fraction(observed) / fps
                ) > Fraction(1, 1_000_000):
                    raise ValueError("RGB video is outside its declared constant frame grid")
                while index < window.frame_count and window.source_frame(index, fps) == observed:
                    if writer is not None:
                        writer.write(frame.to_ndarray(format="rgb24"))
                    index += 1
                observed += 1
            if observed != count or index != window.frame_count:
                raise ValueError("RGB video did not supply every selected frame")
        finally:
            if writer is not None:
                writer.close()
    if whole:
        return media
    feature = {
        **media.feature,
        "info": {
            **media.feature["info"],
            "video.codec": "h264",
            "video.pix_fmt": "yuv420p",
            "video.fps": window.frequency_hz,
        },
    }
    return PreparedVideo(destination, file_hash(destination), destination.stat().st_size, feature)


@contextmanager
def prepared_recording_assets(request, plan, paths, attempt_id):
    type(plan).model_validate(plan.model_dump(mode="json"))
    profile = plan.encoding.get("rgb_window")
    if (
        profile not in RGB_PROFILES
        or plan.request_sha256 != recording_request_hash(request)
        or plan.inventory != inventory(request)
        or {k: v for k, v in plan.encoding.items() if k != "native_capture"}
        != encoding_configuration(profile)
    ):
        raise ValueError("recording asset preparation differs from frozen source/encoding version")
    with TemporaryDirectory(prefix="recording-window-") as temporary:
        root = Path(temporary)
        videos = {}
        will_compact = bool(plan.metadata.get("quality", {}).get("capture_quality")) and not bool(
            (plan.metadata.get("capture") or {})
            .get("effective_adapter", {})
            .get("configuration", {})
            .get("semantic_output")
        )
        preserve_assoc = bool(plan.metadata.get("quality", {}).get("capture_quality"))

        def _prepare_feature_window(feature, descriptor):
            entries = tuple(
                FileEntry(
                    path=relative,
                    size=file.object.size,
                    sha256=file.object.sha256,
                    media_type="application/octet-stream",
                )
                for relative, file in descriptor.evidence.items()
            )
            evidence_roots = {
                paths[file.relative_path].as_posix().removesuffix(relative)
                for relative, file in descriptor.evidence.items()
            }
            if len(evidence_roots) > 1:
                raise ValueError("recording depth evidence must share one source directory")
            media = PreparedVideo(
                paths[descriptor.source.relative_path],
                descriptor.source.object.sha256,
                descriptor.source.object.size,
                descriptor.feature,
                Path(next(iter(evidence_roots))) if evidence_roots else None,
                entries,
            )
            window = plan.windows[feature]
            destination = root / digest(feature)
            if entries:
                return feature, prepare_depth_window(
                    media,
                    window,
                    destination,
                    preserve_association_reference=preserve_assoc,
                )
            if will_compact:
                deferred = None
                fps = Fraction(str(media.feature["info"]["video.fps"]))
                if window.source_frame(0, fps) == window.first_source_frame:
                    with av.open(str(media.path)) as container:
                        stream = container.streams.video[0]
                        stream_frames = stream.frames
                        whole = (
                            window.first_source_frame == 0
                            and window.stop_source_frame == stream_frames
                            and window.frame_count == stream_frames
                            and Fraction(str(window.frequency_hz)) == fps
                            and window.source_start_offset_ns in (None, 0)
                        )
                        if not whole and stream_frames > 0 and window.stop_source_frame <= stream_frames:
                            window_indices = tuple(
                                window.source_frame(i, fps) for i in range(window.frame_count)
                            )
                            deferred = PreparedVideo(
                                media.path,
                                media.sha256,
                                media.size,
                                {
                                    **media.feature,
                                    "info": {**media.feature["info"], "video.fps": window.frequency_hz},
                                },
                                source_frame_indices=window_indices,
                            )
                return feature, (
                    deferred
                    if deferred is not None
                    else prepare_rgb_window(media, window, destination / "rgb.mp4", profile)
                )
            return feature, prepare_rgb_window(media, window, destination / "rgb.mp4", profile)

        items = list(plan.videos.items())
        if len(items) <= 1:
            for feature, descriptor in items:
                key, prepared = _prepare_feature_window(feature, descriptor)
                videos[key] = prepared
        else:
            with ThreadPoolExecutor(max_workers=min(6, len(items)), thread_name_prefix="pkg-window") as pool:
                futures = [
                    pool.submit(copy_context().run, _prepare_feature_window, feature, descriptor)
                    for feature, descriptor in items
                ]
                for future in futures:
                    key, prepared = future.result()
                    videos[key] = prepared
        extra = []
        for relative in plan.metadata["source"]["recording_evidence"]:
            output = root / relative
            output.parent.mkdir(parents=True, exist_ok=True)
            if relative == "hc/recording/source_frames.jsonl":
                first, stop = (
                    frame_at(request.start_offset_ns, request.alignment_profile.frequency_hz),
                    frame_at(request.end_offset_ns, request.alignment_profile.frequency_hz),
                )
                source_frames = preserved_frames(request, paths)
                if source_frames:
                    first, stop = source_frames[0][0], source_frames[-1][0] + 1
                count = 0
                with (
                    paths["source/frames.jsonl"].open("rb") as original,
                    output.open("xb") as target,
                ):
                    for index, line in enumerate(original):
                        if len(line) > 16 * 1024 * 1024:
                            raise ValueError("recording source frame evidence row is too large")
                        document = json.loads(line)
                        if document["source_frame"] != index:
                            raise ValueError("recording source frame trace is not contiguous")
                        if first <= index < stop:
                            target.write(line)
                            count += 1
                        if index >= stop:
                            break
                if count != plan.frame_count:
                    raise ValueError("recording trace does not cover every Episode frame")
            else:
                import shutil

                original = relative.removeprefix("hc/recording/calibration/")
                shutil.copyfile(paths[original], output)
            extra.append(
                FileEntry(
                    path=relative,
                    size=output.stat().st_size,
                    sha256=file_hash(output),
                    media_type="application/octet-stream",
                )
            )
        if plan.encoding.get("native_capture") == "episode-native-reference/1":
            from hc_data_platform.episode_store.native_reference import build_reference

            provenance = read_json(paths["mcap-provenance.json"])
            origin = provenance["source_origin_ns"]
            extra.append(
                build_reference(
                    root,
                    provenance,
                    origin + request.start_offset_ns,
                    origin + request.end_offset_ns,
                )
            )
        if plan.encoding.get("native_capture") == "episode-native-capture/1":
            from hc_data_platform.episode_store.native_capture import build_native

            provenance = read_json(paths["mcap-provenance.json"])
            origin = provenance["source_origin_ns"]
            extra.extend(
                build_native(
                    root,
                    paths["source/selected.mcap"],
                    provenance,
                    origin + request.start_offset_ns,
                    origin + request.end_offset_ns,
                    audit=paths.get("source/normalization.json"),
                )
            )
        yield PreparedAssets(plan.input.identity, attempt_id, videos, root, tuple(extra))


def capture_frame_rows(assets):
    path = assets.auxiliary_root / "hc/recording/source_frames.jsonl"
    with path.open() as stream:
        for line in stream:
            yield json.loads(line)


def recording_steps(steps, plan, assets):
    """Bind numeric rows to selected physical depth evidence, preserving source refs."""
    traces = {
        feature: iter(parquet_rows(media.evidence_root / "frames.parquet"))
        for feature, media in assets.videos.items()
        if media.evidence_root is not None
    }
    capture = (
        iter(capture_frame_rows(assets))
        if assets.auxiliary_root is not None
        and (assets.auxiliary_root / "hc/recording/source_frames.jsonl").is_file()
        else None
    )
    from hc_data_platform.hc_lerobot.recording_time import LEROBOT_RECORD_REPLAY

    source = (getattr(plan, "metadata", {}) or {}).get("source", {}).get("mcap", {})
    cache_policy = (source.get("training_alignment") == LEROBOT_RECORD_REPLAY
                    and source.get("camera_quality_policy") == "lerobot-cache/1")
    count = 0
    for step in steps:
        if step.step_index != count or count >= plan.frame_count:
            raise ValueError("recording alignment rows differ from frozen Episode window")
        updates = {
            name: dict(getattr(step, name))
            for name in ("modalities", "source_timestamps_ns", "time_error_ns", "valid", "repeated")
        }
        capture_valid = True
        if capture is not None:
            document = next(capture, None)
            if document is None:
                raise ValueError("capture validity trace ended early")
            capture_valid = document["valid"]
            row = document["row"]
            for topic, value in step.modalities.items():
                valid = updates["valid"].get(topic, False)
                if topic in {"/observation/state", "/action"}:
                    valid = (
                        valid
                        and isinstance(value, dict)
                        and bool(value.get("values"))
                        and all(
                            type(v) in (int, float) and math.isfinite(v)
                            for v in value.get("values", [])
                        )
                    )
                elif topic == "source.timestamp_ns":
                    valid = valid and type(value) is int
                elif isinstance(value, dict) and "camera_id" in value:
                    camera_id = value["camera_id"]
                    stream = "depth" if camera_id.endswith("_depth") else "rgb"
                    camera_id = camera_id.removesuffix("_depth")
                    # Native MCAP IDs are declared by the instance. Only old
                    # OpenArm traces use camera_hand for the head video.
                    source_id = (
                        "camera_hand"
                        if camera_id == "head" and camera_id not in row["images"]
                        else camera_id
                    )
                    valid = valid and stream in row["images"].get(source_id, {})
                updates["valid"][topic] = bool(valid)
        for topic, feature in plan.feature_mapping.items():
            window, video = plan.windows[feature], plan.videos[feature]
            selected = window.source_frame(count, Fraction(str(video.feature["info"]["video.fps"])))
            value = step.modalities[topic]
            if (
                step.timestamp_ns != window.target_time(count)
                or not isinstance(value, dict)
                or value.get("source_frame_index") != selected
            ):
                raise ValueError("recording alignment camera selection differs from package window")
            if feature in traces:
                row = next(traces[feature], None)
                if (
                    row is None
                    or row["frame_index"] != count
                    or row["target_timestamp_ns"] != step.timestamp_ns
                ):
                    raise ValueError("depth provenance differs from the aligned Episode frame")
                source_time = row["source_timestamp_ns"]
                if not row["missing"] and source_time is None and not (
                    cache_policy and row.get("source_clock") == "unavailable"
                ):
                    raise ValueError("present depth without exposure time requires an explicit unavailable clock and cache policy")
                updates["source_timestamps_ns"][topic] = () if source_time is None else (source_time,)
                updates["time_error_ns"][topic] = row["time_error_ns"]
                updates["repeated"][topic] = row["repeated"]
                updates["valid"][topic] = (
                    updates["valid"].get(topic, False)
                    and not row["missing"]
                    and (cache_policy or not row["time_threshold_exceeded"])
                )
                updates["modalities"][topic] = {
                    **value,
                    "depth_source_id": row["source_id"],
                    "depth_source_seq": row["source_seq"],
                }
        yield step.model_copy(
            update={
                **updates,
                "sample_valid": capture_valid
                and step.sample_valid
                and all(updates["valid"].values()),
            }
        )
        count += 1
    if count != plan.frame_count or any(next(rows, None) is not None for rows in traces.values()):
        raise ValueError("recording alignment/provenance frame count mismatch")
