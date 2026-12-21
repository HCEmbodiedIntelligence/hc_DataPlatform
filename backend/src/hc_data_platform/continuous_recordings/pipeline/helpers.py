"""Shared error/port contracts, pure helpers, and recording QC reuse checks."""

from __future__ import annotations

import json
import math
from collections.abc import Iterator, Mapping, Sequence
from contextlib import closing
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path
from typing import Any, Protocol

from hc_data_platform.aligned_media.models import (
    AlignedMediaArtifactV1,
)
from hc_data_platform.alignment.models import (
    AlignmentInputV1,
    ModalityKind,
)
from hc_data_platform.dataset_registry.models import DatasetIngestViewerTarget
from hc_data_platform.data_formats.catalog_models import (
    DatasetVersionRef,
    DerivedReadyV1,
)
from hc_data_platform.security.audit import canonical_hash
from hc_data_platform.workflow.ingest_dispatch import IngestWorkflowPlanBlocked
from hc_data_platform.workflow.models import (
    AlignmentActivityInput,
    ContinuousEpisodeAssetV1,
    ContinuousEpisodeProjectionSourceV1,
    ContinuousEpisodeWorkflowInput,
)

from ..asset_models import (
    RecordingAssetRole,
    RecordingConfigurationV1,
    SensorTimestampMode,
)

_MAX_SENSOR_MESSAGES = 2_000_000


class ContinuousEpisodeProcessingError(RuntimeError):
    code = "CONTINUOUS_EPISODE_PROCESSING_FAILED"


class ContinuousEpisodeVersionConflict(ContinuousEpisodeProcessingError):
    code = "ALIGNED_MEDIA_VERSION_CONFLICT"


class FragmentWriterFactoryPort(Protocol):
    def create(self, request: AlignmentActivityInput) -> Any: ...


class CatalogFragmentAdapterPort(Protocol):
    def prepare_streaming(
        self,
        request: AlignmentActivityInput,
        manifest: Any,
        media_artifacts: Sequence[AlignedMediaArtifactV1] = (),
    ) -> tuple[Any, Sequence[Any]]: ...


class ContinuousDatasetProjectionPort(Protocol):
    def project_continuous_episode(
        self,
        *,
        source: ContinuousEpisodeProjectionSourceV1,
        alignment: AlignmentInputV1,
        schema_snapshot_id: str,
        frequency_hz: float,
        version: DatasetVersionRef,
        ready: DerivedReadyV1,
        media_artifacts: Sequence[AlignedMediaArtifactV1],
    ) -> DatasetIngestViewerTarget: ...



def _assets_for_role(
    assets: Sequence[ContinuousEpisodeAssetV1], role: RecordingAssetRole
) -> tuple[ContinuousEpisodeAssetV1, ...]:
    return tuple(item for item in assets if item.role is role)


def _only_role(
    assets: Sequence[ContinuousEpisodeAssetV1], role: RecordingAssetRole
) -> ContinuousEpisodeAssetV1:
    selected = _assets_for_role(assets, role)
    if len(selected) != 1:
        raise ContinuousEpisodeProcessingError(f"Episode requires exactly one {role.value}")
    return selected[0]


def _episode_messages(path, request):
    from ..action_labels import window_config, window_messages

    return window_messages(_mcap_messages(path), request.start_offset_ns, request.end_offset_ns,
                           window_config(getattr(request, "capture_snapshot", None), getattr(request, "capture_validation", None)))


def _mcap_messages(path: Path) -> Iterator[tuple[Any, Any, Any]]:
    try:
        from mcap.reader import make_reader
    except ImportError as exc:
        raise ContinuousEpisodeProcessingError("MCAP data dependencies are unavailable") from exc
    with path.open("rb") as stream:
        yield from make_reader(stream).iter_messages()


def _looks_like_jpeg_message(channel: Any, payload: bytes) -> bool:
    if payload.startswith(b"\xff\xd8\xff"):
        return True
    if "jpeg" in str(channel.message_encoding).lower():
        return True
    if channel.message_encoding != "json":
        return False
    try:
        value = json.loads(payload)
    except (UnicodeDecodeError, ValueError, TypeError):
        return False
    return isinstance(value, dict) and str(value.get("encoding", "")).lower() in {
        "jpeg",
        "jpg",
    }


def _bounded_value(value: object) -> object:
    remaining = [10_000]

    def normalize(candidate: object, depth: int = 0) -> object:
        remaining[0] -= 1
        if remaining[0] < 0 or depth > 12:
            raise ContinuousEpisodeProcessingError("decoded sensor value is too complex")
        if candidate is None or isinstance(candidate, (bool, int, str)):
            return candidate
        if isinstance(candidate, float):
            if not math.isfinite(candidate):
                raise ContinuousEpisodeProcessingError("decoded sensor value is non-finite")
            return candidate
        if isinstance(candidate, Mapping):
            return {str(key): normalize(item, depth + 1) for key, item in candidate.items()}
        if isinstance(candidate, Sequence) and not isinstance(
            candidate, (str, bytes, bytearray, memoryview)
        ):
            return [normalize(item, depth + 1) for item in candidate]
        dump = getattr(candidate, "model_dump", None)
        if callable(dump):
            return normalize(dump(mode="json"), depth + 1)
        attributes = getattr(candidate, "__dict__", None)
        if isinstance(attributes, Mapping):
            return normalize(
                {key: item for key, item in attributes.items() if not str(key).startswith("_")},
                depth + 1,
            )
        slots = getattr(type(candidate), "__slots__", ())
        if isinstance(slots, str):
            slots = (slots,)
        if isinstance(slots, Sequence):
            values = {
                name: getattr(candidate, name)
                for name in slots
                if isinstance(name, str) and not name.startswith("_") and hasattr(candidate, name)
            }
            if len(values) == 1:
                return normalize(next(iter(values.values())), depth + 1)
            if values:
                return normalize(values, depth + 1)
        raise ContinuousEpisodeProcessingError("decoded sensor value is not JSON-compatible")

    result = normalize(value)
    if len(json.dumps(result, separators=(",", ":")).encode()) > 1024 * 1024:
        raise ContinuousEpisodeProcessingError("decoded sensor value exceeds one MiB")
    return result


def _episode_sensor_timestamp(
    raw_timestamp_ns: int, mode: SensorTimestampMode, request: ContinuousEpisodeWorkflowInput
) -> int | None:
    if request.recording_config.recorder_version in {
        "openarm-session/v2",
        "native-mcap-recording/1",
        "native-mcap-recording/2",
    }:
        from ..openarm_grid import slice_frame_time

        if mode is not SensorTimestampMode.RECORDING_OFFSET_NS:
            raise ContinuousEpisodeProcessingError("OpenArm grid requires recording offsets")
        try:
            relative = slice_frame_time(
                raw_timestamp_ns,
                request.start_offset_ns,
                request.end_offset_ns,
                request.alignment_profile.frequency_hz,
            )
        except ValueError as error:
            raise ContinuousEpisodeProcessingError(str(error)) from error
        return None if relative is None else _datetime_ns(request.projection.started_at) + relative
    return _sensor_timestamp(
        raw_timestamp_ns, mode, request.projection.started_at, request.start_offset_ns
    )


def _sensor_timestamp(
    raw_timestamp_ns: int,
    mode: SensorTimestampMode,
    episode_started_at: datetime,
    episode_start_offset_ns: int,
) -> int:
    if mode is SensorTimestampMode.ABSOLUTE_NS:
        return raw_timestamp_ns
    capture_start_ns = _datetime_ns(episode_started_at) - episode_start_offset_ns
    return capture_start_ns + raw_timestamp_ns


def _sensor_kind(topic: str) -> ModalityKind:
    lowered = topic.lower()
    if "action" in lowered or "command" in lowered:
        return ModalityKind.ACTION
    if "imu" in lowered:
        return ModalityKind.IMU
    if "force" in lowered or "wrench" in lowered:
        return ModalityKind.FORCE
    if "point" in lowered or "lidar" in lowered:
        return ModalityKind.POINT_CLOUD
    if "joint" in lowered or "state" in lowered:
        return ModalityKind.CONTINUOUS
    return ModalityKind.DISCRETE


def _strategy_for(topic: str, config: RecordingConfigurationV1) -> Any:
    from hc_data_platform.alignment.models import AlignmentStrategy

    if topic in {camera.modality_key for camera in config.cameras}:
        return AlignmentStrategy.NEAREST
    kind = _sensor_kind(topic)
    return {
        ModalityKind.ACTION: AlignmentStrategy.CAUSAL,
        ModalityKind.IMU: AlignmentStrategy.WINDOW_MEAN,
        ModalityKind.FORCE: AlignmentStrategy.WINDOW_MEAN,
        ModalityKind.POINT_CLOUD: AlignmentStrategy.NEAREST,
        ModalityKind.CONTINUOUS: AlignmentStrategy.LINEAR,
        ModalityKind.DISCRETE: AlignmentStrategy.RECENT,
    }[kind]


def _rate_matches(raw: str, expected: float) -> bool:
    try:
        observed = float(Fraction(raw))
    except (ValueError, ZeroDivisionError):
        return False
    return abs(observed - expected) <= 1e-6


def _absolute_time(started_at: datetime, offset_ns: int) -> datetime:
    return started_at.astimezone(timezone.utc) + timedelta(microseconds=offset_ns // 1000)


def _datetime_ns(value: datetime) -> int:
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    delta = value.astimezone(timezone.utc) - epoch
    return (delta.days * 86_400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1000


def _blocked(detail: str, *, code: str | None = None) -> IngestWorkflowPlanBlocked:
    error = IngestWorkflowPlanBlocked(detail)
    if code is not None:
        error.code = code
    return error


def scan_fingerprint(request):
    source = request.projection
    return canonical_hash(
        {
            "scan_version": 3 if request.recording_config.recorder_version in {
                "native-mcap-recording/3", "native-mcap-recording/4"
            } and request.recording_config.cameras else 2,
            "recording_upload_id": source.recording_upload_id,
            "manifest": source.manifest_fingerprint,
            "start_offset_ns": request.start_offset_ns,
            "end_offset_ns": request.end_offset_ns,
            "started_at": source.started_at.isoformat(),
            "ended_at": source.ended_at.isoformat(),
            "assets": [asset.model_dump(mode="json") for asset in request.assets],
            "recording_config": request.recording_config.model_dump(mode="json"),
            "capture_snapshot": request.capture_snapshot,
            "quality_profile": request.quality_profile.content_sha256(),
            "frequency_hz": request.alignment_profile.frequency_hz,
            "required_modalities": sorted(request.alignment_profile.required_modalities),
            "storage_format": request.storage_format,
        }
    )


def matching_recording_report(request, connection_factory):
    source = request.projection
    if request.start_offset_ns != 0 or request.storage_format != "lerobot_v3":
        return None
    with closing(connection_factory()) as connection, connection.cursor() as cursor:
        cursor.execute(
            """SELECT q.report_id, q.report_document
               FROM ingest.continuous_recordings r
               JOIN ingest.recording_quality_reports q
                 USING (organization_id, project_id, region_code, recording_id)
               WHERE (r.organization_id, r.project_id, r.region_code, r.recording_id)
                     = (%s, %s, %s, %s)
                 AND r.recording_upload_id = %s AND r.duration_ns = %s
                 AND q.report_id = r.recording_document->'quality_summary'->>'report_id'""",
            (
                source.organization_id,
                source.project_id,
                source.region_code,
                source.recording_id,
                source.recording_upload_id,
                request.end_offset_ns,
            ),
        )
        row = cursor.fetchone()
    if row is None:
        return None
    report_id, document = row
    if (
        document.get("schema_version") == "continuous-recording-qc/v1"
        and document.get("status") == "PASS"
        and document.get("scan_fingerprint") == scan_fingerprint(request)
        and report_id == "recording_qc_" + canonical_hash(document)
    ):
        return document
    return None

