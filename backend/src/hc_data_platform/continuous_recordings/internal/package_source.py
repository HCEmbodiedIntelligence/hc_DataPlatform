"""Source context localization and inventory loaders for continuous packages."""

import json
from collections.abc import Mapping
from contextlib import contextmanager
from datetime import datetime
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

import av

from hc_data_platform import recording_fields
from hc_data_platform.data_formats.holobrain_depth import ENCODER_PROFILE
from hc_data_platform.data_formats.rgb_video import WINDOW_RGB_PROFILE
from hc_data_platform.episode_store.bundle_models import FrozenObject
from hc_data_platform.episode_store.depth_window import VERSION as WINDOW_VERSION
from hc_data_platform.episode_store.models import FileEntry
from hc_data_platform.episode_store.native_plan import NativeFile

from ..asset_models import RecordingAsset, RecordingAssetRole, RecordingUpload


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
        from ..derived_cache import DerivedCache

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

