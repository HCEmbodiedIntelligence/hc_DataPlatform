"""Media preview authorization and sensor window access for continuous recordings."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from hc_data_platform.core.errors import problem
from hc_data_platform.ingest.models import (
    utc_now,
)
from hc_data_platform.object_storage.ports import ObjectStoragePort
from hc_data_platform.security.auth import AuthContext
from hc_data_platform.verification.ports import DecoderProbe

from ..asset_models import (
    EpisodeVideoSource,
    EpisodeVideoSourceEnvelope,
    RecordingAssetRole,
    RecordingAssetStatus,
    RecordingSensorSample,
    RecordingSensorWindow,
    RecordingUpload,
    RecordingVideoSource,
    RecordingVideoSourceEnvelope,
    SensorTimestampMode,
)
from ..asset_repository import (
    RecordingAssetRepository,
)
from ..media.raw_sensor import (
    DecodedSensorSample,
    RangeReadableObjectStorage,
    RawSensorReadError,
    read_sensor_asset_window,
)
from ..pipeline.helpers import _datetime_ns
from ..previews import is_depth, read_preview
from ..repository import (
    ContinuousRecordingRepository,
)


class _RecordingMediaMixin:
    _repository: ContinuousRecordingRepository
    _assets: RecordingAssetRepository | None
    _storage: ObjectStoragePort
    _playback_ttl: int
    _decoder: DecoderProbe | None
    _authorize: Any
    _not_found: Any
    _require_recording: Any

    def authorize_episode_videos(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        recording_id: str,
        episode_id: str,
    ) -> EpisodeVideoSourceEnvelope:
        scope = self._authorize(
            auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            capabilities=("upload.read", "role.collector"),
        )
        recording = self._require_recording(scope, recording_id)
        auth.require_upload_read(recording.collection_task_id, project_id, organization_id)
        if recording.recording_upload_id is None or recording.finalized_revision is None:
            raise problem(
                status=409,
                code="ORIGINAL_VIDEO_PREVIEW_UNAVAILABLE",
                title="Original video preview is unavailable",
                detail=(
                    "Direct time-window preview requires a finalized v2 multi-object recording."
                ),
            )
        revision = self._repository.get_revision(scope, recording_id, recording.finalized_revision)
        episode = (
            None
            if revision is None
            else next((item for item in revision.slices if item.episode_id == episode_id), None)
        )
        if episode is None:
            raise problem(
                status=404,
                code="RECORDING_EPISODE_NOT_FOUND",
                title="Recording Episode not found",
                detail="The finalized recording does not contain this Episode.",
            )
        asset_repository = self._require_asset_repository()
        upload = asset_repository.get_upload(scope, recording.recording_upload_id)
        if upload is None:
            self._upload_not_found()
        cameras = {camera.camera_id: camera for camera in upload.command.recording_config.cameras}
        expires_at = utc_now() + timedelta(seconds=self._preview_ttl)
        assets = asset_repository.list_assets(scope, recording.recording_upload_id)
        sources = tuple(
            EpisodeVideoSource(
                recording_id=recording_id,
                episode_id=episode.episode_id,
                asset_id=asset.asset_id,
                camera_id=asset.manifest.camera_id or "missing-camera",
                **self._video_media(
                    upload, asset, assets, cameras[asset.manifest.camera_id or ""], episode=True
                ),
                start_offset_ns=episode.start_offset_ns,
                end_offset_ns=episode.end_offset_ns,
                fps=cameras[asset.manifest.camera_id or ""].fps,
                expires_at=expires_at,
            )
            for asset in assets
            if asset.manifest.role is RecordingAssetRole.RAW_VIDEO
            and asset.status is RecordingAssetStatus.COMMITTED
        )
        if not sources and upload.command.recording_config.collection_mode != "JOINT_ONLY":
            raise problem(
                status=409,
                code="RECORDING_VIDEO_ASSETS_MISSING",
                title="Recording video assets are missing",
                detail="No committed original video can be authorized for this Episode.",
            )
        return EpisodeVideoSourceEnvelope(sources=sources)

    def authorize_recording_videos(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        recording_id: str,
        original_rgb: bool = False,
    ) -> RecordingVideoSourceEnvelope:
        """Authorize original videos before Episodes exist; never materializes a preview."""
        scope = self._authorize(
            auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            capabilities=("upload.read", "role.collector"),
        )
        recording = self._require_recording(scope, recording_id)
        auth.require_upload_read(recording.collection_task_id, project_id, organization_id)
        if recording.recording_upload_id is None:
            raise problem(
                status=409,
                code="ORIGINAL_VIDEO_PREVIEW_UNAVAILABLE",
                title="Original video preview is unavailable",
                detail="The slice editor requires a v2 multi-object recording.",
            )
        asset_repository = self._require_asset_repository()
        upload = asset_repository.get_upload(scope, recording.recording_upload_id)
        if upload is None:
            self._upload_not_found()
        cameras = {camera.camera_id: camera for camera in upload.command.recording_config.cameras}
        expires_at = utc_now() + timedelta(seconds=self._preview_ttl)
        assets = asset_repository.list_assets(scope, recording.recording_upload_id)
        sources = tuple(
            RecordingVideoSource(
                recording_id=recording_id,
                asset_id=asset.asset_id,
                camera_id=asset.manifest.camera_id or "missing-camera",
                **self._video_media(
                    upload,
                    asset,
                    assets,
                    cameras[asset.manifest.camera_id or ""],
                    original_rgb=original_rgb,
                ),
                duration_ns=recording.duration_ns,
                fps=cameras[asset.manifest.camera_id or ""].fps,
                expires_at=expires_at,
            )
            for asset in assets
            if asset.manifest.role is RecordingAssetRole.RAW_VIDEO
            and asset.status is RecordingAssetStatus.COMMITTED
            and (not original_rgb or not is_depth(cameras[asset.manifest.camera_id or ""]))
        )
        if (
            not original_rgb
            and not sources
            and upload.command.recording_config.collection_mode != "JOINT_ONLY"
        ):
            raise problem(
                status=409,
                code="RECORDING_VIDEO_ASSETS_MISSING",
                title="Recording video assets are missing",
                detail="No committed original video can be authorized for this recording.",
            )
        return RecordingVideoSourceEnvelope(sources=sources)

    def _committed_episode_video_fallback(self, upload, camera) -> str | None:
        connections = getattr(self._assets, "_connection_factory", None)
        if connections is None:
            return None
        from hc_data_platform.data_formats.feature_names import feature_names
        from hc_data_platform.data_formats.lerobot_layout import VIDEO_PATH

        all_cams = sorted(c.modality_key for c in upload.command.recording_config.cameras)
        feature = feature_names(all_cams or [camera.modality_key]).get(camera.modality_key)
        if not feature:
            return None
        with connections() as db:
            rows = db.execute(
                """SELECT e.status, e.data_ref
                   FROM ingest.recording_episode_processing e
                   WHERE e.organization_id=%s AND e.project_id=%s AND e.region_code=%s
                     AND e.recording_id=%s""",
                (
                    upload.scope.organization_id,
                    upload.scope.project_id,
                    upload.scope.region_code,
                    upload.command.recording_id,
                ),
            ).fetchall()
        if len(rows) != 1 or rows[0][0] != "READY" or not rows[0][1]:
            return None
        prefix = rows[0][1].get("package_prefix")
        if not prefix:
            return None
        candidate = f"{prefix}/{VIDEO_PATH.format(video_key=feature, chunk_index=0, file_index=0)}"
        return candidate if self._storage.head(candidate) is not None else None

    def _video_media(self, upload, asset, assets, camera, *, episode=False, original_rgb=False):
        depth = is_depth(camera)
        selected_preview = not original_rgb and any(
            a.manifest.path == "source/frames.jsonl" for a in assets
        )
        preview = (
            read_preview(self._storage, upload, asset, assets)
            if depth or selected_preview
            else None
        )
        if (depth or selected_preview) and preview is None:
            from .preview_cache import restore_preview
            restore_preview(self._storage, upload, asset, assets,
                getattr(self._assets, "_connection_factory", None))
            preview = read_preview(self._storage, upload, asset, assets)
        selected_preview = selected_preview and preview is not None
        if depth and preview is None:
            # Historical recording views stay available until a versioned
            # selected preview is published. They retain their original label.
            preview = read_preview(self._storage, upload, asset, assets, selected=False)
        playback = preview
        if playback is None and not depth:
            from .preview_cache import cache_original_video
            playback = cache_original_video(
                self._storage,
                upload,
                asset,
                assets,
                getattr(self._assets, "_connection_factory", None),
            )
            if playback is None and self._storage.head(asset.object_key) is None:
                playback = self._committed_episode_video_fallback(upload, camera)
        return {
            "modality": "depth" if depth else "rgb",
            "preview_status": "UNAVAILABLE" if depth and not preview else "READY",
            "media_type": "video/mp4" if (preview or playback) else asset.manifest.media_type,
            "source_url": self._storage.presign_read(
                playback or asset.object_key, self._preview_ttl
            ),
            "codec": "h264" if preview else camera.codec,
            "materialization": (
                ("PROCESSED_PREVIEW_TIME_WINDOW" if episode else "PROCESSED_PREVIEW")
                if selected_preview
                else ("DEPTH_PREVIEW_TIME_WINDOW" if episode else "DEPTH_PREVIEW")
            )
            if preview
            else ("ORIGINAL_VIDEO_TIME_WINDOW" if episode else "ORIGINAL_RECORDING"),
        }

    def read_recording_sensor_window(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        recording_id: str,
        topic: str | None,
        start_offset_ns: int,
        end_offset_ns: int,
        maximum_samples: int,
    ) -> RecordingSensorWindow:
        """Read original SENSOR_DATA on the recording clock before Episodes exist."""

        scope = self._authorize(
            auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            capabilities=("upload.read", "role.collector"),
        )
        recording = self._require_recording(scope, recording_id)
        auth.require_upload_read(recording.collection_task_id, project_id, organization_id)
        if recording.recording_upload_id is None:
            raise problem(
                status=409,
                code="RAW_SENSOR_WINDOW_UNAVAILABLE",
                title="Raw sensor window is unavailable",
                detail="Raw sensor playback requires a v2 multi-object recording.",
            )
        if (
            start_offset_ns < 0
            or end_offset_ns <= start_offset_ns
            or end_offset_ns > recording.duration_ns
        ):
            raise problem(
                status=422,
                code="RAW_SENSOR_WINDOW_INVALID",
                title="Raw sensor window is invalid",
                detail="The requested half-open window must stay inside the recording.",
            )
        if end_offset_ns - start_offset_ns > 30_000_000_000:
            raise problem(
                status=422,
                code="RAW_SENSOR_WINDOW_TOO_LARGE",
                title="Raw sensor window is too large",
                detail="One raw sensor request may cover at most 30 seconds.",
            )
        if not 1 <= maximum_samples <= 10_000:
            raise problem(
                status=422,
                code="RAW_SENSOR_SAMPLE_LIMIT_INVALID",
                title="Raw sensor sample limit is invalid",
                detail="maximum_samples must be between 1 and 10000.",
            )
        asset_repository = self._require_asset_repository()
        upload = asset_repository.get_upload(scope, recording.recording_upload_id)
        if upload is None:
            self._upload_not_found()
        resolved_topic, timestamp_mode = self._resolve_sensor_topic(upload, topic)
        if self._decoder is None or not isinstance(self._storage, RangeReadableObjectStorage):
            raise problem(
                status=503,
                code="RAW_SENSOR_READER_NOT_CONFIGURED",
                title="Raw sensor reader is not configured",
                detail="The API runtime has no indexed MCAP reader or decoder.",
            )
        assets = tuple(
            asset
            for asset in asset_repository.list_assets(scope, recording.recording_upload_id)
            if asset.manifest.role is RecordingAssetRole.SENSOR_DATA
            and asset.status is RecordingAssetStatus.COMMITTED
            and (
                "mcap" in asset.manifest.media_type.casefold()
                or asset.manifest.path.casefold().endswith(".mcap")
            )
        )
        if not assets:
            raise problem(
                status=409,
                code="RAW_SENSOR_ASSETS_MISSING",
                title="Raw sensor assets are missing",
                detail="No committed MCAP SENSOR_DATA asset is available for this recording.",
            )

        capture_start_ns = _datetime_ns(recording.capture_started_at)
        timestamps_are_offsets = timestamp_mode.value == "RECORDING_OFFSET_NS"
        source_start_ns = (
            start_offset_ns if timestamps_are_offsets else capture_start_ns + start_offset_ns
        )
        source_end_ns = (
            end_offset_ns if timestamps_are_offsets else capture_start_ns + end_offset_ns
        )
        decoded_samples: list[DecodedSensorSample] = []
        topic_found = False
        read_errors: list[str] = []
        for asset in assets:
            try:
                window = read_sensor_asset_window(
                    storage=self._storage,
                    object_key=asset.object_key,
                    object_size=asset.manifest.size,
                    topic=resolved_topic,
                    source_start_ns=source_start_ns,
                    source_end_ns=source_end_ns,
                    capture_start_ns=capture_start_ns,
                    timestamps_are_offsets=timestamps_are_offsets,
                    decoder=self._decoder,
                    maximum_samples=maximum_samples,
                )
            except RawSensorReadError as exc:
                read_errors.append(str(exc))
                continue
            topic_found = topic_found or window.topic_found
            decoded_samples.extend(window.samples)
        if not topic_found:
            detail = (
                read_errors[0]
                if read_errors
                else f"Configured topic {resolved_topic!r} was not found in committed MCAP assets."
            )
            raise problem(
                status=409,
                code="RAW_SENSOR_TOPIC_UNAVAILABLE",
                title="Raw sensor topic is unavailable",
                detail=detail,
            )
        decoded_samples.sort(key=lambda sample: sample.offset_ns)
        truncated = len(decoded_samples) > maximum_samples
        selected = decoded_samples[:maximum_samples]
        return RecordingSensorWindow(
            recording_id=recording_id,
            topic=resolved_topic,
            start_offset_ns=start_offset_ns,
            end_offset_ns=end_offset_ns,
            samples=tuple(
                RecordingSensorSample(
                    offset_ns=sample.offset_ns,
                    source_timestamp_ns=sample.source_timestamp_ns,
                    value=sample.value,
                )
                for sample in selected
            ),
            truncated=truncated,
        )

    @staticmethod
    def _resolve_sensor_topic(
        upload: RecordingUpload, requested: str | None
    ) -> tuple[str, SensorTimestampMode]:
        sensors = upload.command.recording_config.sensors
        if requested is not None:
            sensor = next((item for item in sensors if item.topic == requested), None)
            if sensor is None:
                raise problem(
                    status=422,
                    code="RAW_SENSOR_TOPIC_NOT_CONFIGURED",
                    title="Raw sensor topic is not configured",
                    detail="The requested topic is not declared by this recording.",
                )
            return sensor.topic, sensor.timestamp_mode
        if upload.command.recording_config.recorder_version in {
            "openarm-session/v2",
            "native-mcap-recording/1",
            "native-mcap-recording/2",
            "native-mcap-recording/3",
            "native-mcap-recording/4",
        }:
            state = next(
                (sensor for sensor in sensors if sensor.topic == "/observation/state"), None
            )
            if state is not None:
                return state.topic, state.timestamp_mode
        joint_sensors = tuple(sensor for sensor in sensors if "joint" in sensor.topic.casefold())
        if not joint_sensors:
            raise problem(
                status=409,
                code="RAW_JOINT_TOPIC_MISSING",
                title="Raw joint topic is missing",
                detail="The recording config declares no joint-state sensor topic.",
            )
        preferred = next(
            (
                sensor
                for name in ("/robot/joint_states", "/joint_states", "joint_state")
                for sensor in joint_sensors
                if sensor.topic == name
            ),
            None,
        )
        if preferred is not None:
            return preferred.topic, preferred.timestamp_mode
        if len(joint_sensors) > 1:
            raise problem(
                status=422,
                code="RAW_JOINT_TOPIC_AMBIGUOUS",
                title="Raw joint topic is ambiguous",
                detail="Pass an explicit topic because multiple joint-state topics are configured.",
            )
        return joint_sensors[0].topic, joint_sensors[0].timestamp_mode

