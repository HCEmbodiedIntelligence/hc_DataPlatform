"""Worker-ephemeral local projection session, Arrow writer, and image decoders."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import os
import tempfile
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from contextlib import closing, suppress
from io import BytesIO
from pathlib import Path
from typing import IO, Any, cast

from PIL import Image, ImageStat, UnidentifiedImageError

from hc_data_platform.alignment.models import (
    AlignmentInputV1,
    TimedSampleV1,
)
from hc_data_platform.annotation.sampling import (
    FrameSelectionSampler,
    FrameSelectionSamplerPort,
    SamplerFactory,
)
from hc_data_platform.ingest.models import ManifestPreflightResultV1
from hc_data_platform.ingest.projection_metadata import (
    AlignmentMetadataBuilder,
    build_alignment_metadata,
)
from hc_data_platform.ingest.projection_metadata import datetime_ns as _datetime_ns
from hc_data_platform.object_storage.artifacts import StagedArtifactStore
from hc_data_platform.quality.image_metrics import analyze_pil_image, analyze_rgb_array
from hc_data_platform.quality.models import (
    ImageObservation,
    QualityInputV1,
    QualityStreamObservationV1,
)
from hc_data_platform.verification.ports import (
    DecoderProbe,
    ReadableObjectStorage,
)

from .ingest_dispatch import IngestWorkflowPlanBlocked

from prometheus_client import Counter, Gauge

PROJECTION_SCAN = Counter("projection_scan_total", "Raw ingest projection scans.")
PROJECTION_SOURCE_PASSES = Gauge(
    "projection_source_passes",
    "Sequential source passes made by ingest projection.",
)
AUTO_ANNOTATION_SAMPLE_RATIO = Gauge(
    "auto_annotation_sample_ratio",
    "Selected auto-annotation frames divided by source camera frames.",
)

from .mcap_projection import ProjectionRow, build_projection, read_projection
from .models import (
    FrameSelectionManifestRefV1,
    IngestProjectionSourceV1,
)


class _LocalProjectionSession:
    """Worker-ephemeral Raw session shared by verification, QC, and alignment."""

    _COPY_CHUNK_BYTES = 8 * 1024 * 1024

    def __init__(
        self,
        *,
        source: IngestProjectionSourceV1,
        preflight: ManifestPreflightResultV1,
        storage: ReadableObjectStorage,
        decoder: DecoderProbe | None,
        maximum_messages: int,
        staging_root: Path,
        artifact_store: StagedArtifactStore | None,
        sampler_factory: SamplerFactory = FrameSelectionSampler,
        metadata_builder: AlignmentMetadataBuilder = build_alignment_metadata,
    ) -> None:
        self.source = source
        self.preflight = preflight
        self.quality_data = QualityInputV1(
            rollout_id=source.rollout_id,
            source_sha256=source.source_sha256,
            start_ns=_datetime_ns(preflight.manifest.start_time),
            end_ns=_datetime_ns(preflight.manifest.end_time),
            topic_timestamps_ns={},
        )
        self.alignment_data = metadata_builder(source.rollout_id, source.source_sha256, preflight)
        self._sampler_factory = sampler_factory
        self._storage = storage
        self._decoder = decoder
        self._maximum_messages = maximum_messages
        self._staging_root = staging_root
        self._artifact_store = artifact_store
        self._path: Path | None = None
        self._task_view = None
        self._task_view_path: Path | None = None
        self._frame_selection: FrameSelectionManifestRefV1 | None = None
        self._decoded_path: Path | None = None
        self.package_images = False
        self.camera_contracts: dict[str, dict[str, Any]] = {}

    def enable_package_images(self) -> None:
        """Opt in only for a newly frozen package workflow, never for legacy replay."""
        self._require_path()
        self.package_images = True

    def _package_camera(self, schema: Any, channel: Any, message: Any, index: int) -> Any:
        from hc_data_platform.data_formats.depth_source import profile_hash
        from hc_data_platform.episode_store.mcap_images import decode_camera

        frame = decode_camera(schema, channel, message, self._decoder)
        # MCAP message.sequence may be unset (all zero). A stable per-topic
        # ordinal identifies the selected image; the actual sequence is also
        # retained, so repeated-frame detection does not treat every zero as one.
        frame.source["source_frame_index"] = index
        camera = self.camera_contracts.setdefault(
            channel.topic,
            {
                "kind": frame.kind,
                "shape": list(frame.pixels.shape),
                "source_profiles": {},
            },
        )
        if camera["kind"] != frame.kind or camera["shape"] != list(frame.pixels.shape):
            raise ValueError("MCAP camera shape/modality changes within a single Episode")
        if frame.profile is not None:
            camera["source_profiles"][profile_hash(frame.profile)] = frame.profile
            if len(camera["source_profiles"]) > 64:
                raise ValueError("MCAP camera exceeds 64 source profile versions")
        return frame

    def __enter__(self) -> _LocalProjectionSession:
        self._staging_root.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f"raw-{self.source.source_sha256[:16]}-",
            suffix=".mcap.part",
            dir=self._staging_root,
        )
        os.close(descriptor)
        path = Path(temporary_name)
        digest = hashlib.sha256()
        PROJECTION_SOURCE_PASSES.inc()
        try:
            with (
                closing(self._storage.open_reader(self.source.object_key)) as source_stream,
                path.open("wb") as destination,
            ):
                while chunk := source_stream.read(self._COPY_CHUNK_BYTES):
                    if not isinstance(chunk, bytes):
                        raise TypeError("object storage reader must return bytes")
                    digest.update(chunk)
                    destination.write(chunk)
                destination.flush()
                os.fsync(destination.fileno())
            if digest.hexdigest() != self.source.source_sha256:
                raise _blocked("localized Raw SHA-256 differs from the committed Manifest")
        except Exception:
            with suppress(OSError):
                path.unlink()
            raise
        self._path = path
        if self.source.capture_snapshot is not None:
            from hc_data_platform.capture_schemes.models import OutputContract
            from hc_data_platform.capture_schemes.processing import validate_mcap_output
            from hc_data_platform.continuous_recordings.mcap_native import (
                McapProcessingConfig,
                prepare,
            )

            frozen = self.source.capture_snapshot
            try:
                with tempfile.TemporaryDirectory(prefix="capture-validation-") as directory:
                    config = frozen["effective_adapter"]["configuration"]
                    from hc_data_platform.continuous_recordings.motion_task_input import motion_task_input

                    self._task_view = motion_task_input(path, McapProcessingConfig.model_validate(config), frozen)
                    self._task_view_path = self._task_view.__enter__()
                    _, evidence = prepare(self._task_view_path, Path(directory) / "recording", config)
                    validate_mcap_output(
                        OutputContract.model_validate(frozen["output"]),
                        McapProcessingConfig.model_validate(config),
                        evidence,
                    )
            except Exception:
                self.__exit__()
                raise
        return self

    def __exit__(self, *_args: object) -> None:
        if self._task_view is not None:
            self._task_view.__exit__(None, None, None)
            self._task_view = self._task_view_path = None
        if self._decoded_path is not None:
            with suppress(OSError):
                self._decoded_path.unlink()
            self._decoded_path = None
        path = self._path
        self._path = None
        if path is not None:
            with suppress(OSError):
                path.unlink()

    def open_reader(self) -> IO[bytes]:
        path = self._require_path()
        return path.open("rb")

    def _package_quality_observations(self) -> Iterator[QualityStreamObservationV1]:
        camera_topics = {camera.topic for camera in self.preflight.manifest.cameras}
        seen_topics: set[str] = set()
        topic_counts: dict[str, int] = defaultdict(int)
        for schema, channel, message in self._messages():
            topic = str(channel.topic)
            timestamp_ns = int(message.log_time)
            seen_topics.add(topic)
            topic_counts[topic] += 1
            if topic in camera_topics:
                if self.package_images:
                    frame = self._package_camera(schema, channel, message, topic_counts[topic] - 1)
                    visual = (
                        analyze_rgb_array(frame.pixels, compute_fingerprint=False)
                        if frame.kind == "rgb"
                        else None
                    )
                    yield QualityStreamObservationV1(
                        topic=topic,
                        timestamp_ns=timestamp_ns,
                        is_camera=True,
                        corrupt=False,
                        # RGB appearance tests have no physical meaning for raw
                        # depth counts. Source contract/decode errors fail above;
                        # pixel validity/saturation are measured before quantizing.
                        luma_mean=visual.luma_mean if visual is not None else None,
                        fingerprint=hashlib.sha256(frame.pixels.tobytes()).hexdigest()
                        if frame.kind == "rgb"
                        else None,
                        roi_luma_mean=visual.roi_luma_mean if visual is not None else None,
                        overexposed_pixel_ratio=(
                            visual.overexposed_pixel_ratio if visual is not None else None
                        ),
                        underexposed_pixel_ratio=(
                            visual.underexposed_pixel_ratio if visual is not None else None
                        ),
                        blur_score=visual.blur_score if visual is not None else None,
                        solid_color_ratio=visual.solid_color_ratio if visual is not None else None,
                    )
                    continue
                if channel.message_encoding != "json":
                    raise _blocked(
                        f"camera topic {topic!r} must use the supported JSON/JPEG message encoding"
                    )
                observation, _image, _perceptual_hash = _decode_image_projection(
                    message.data,
                    timestamp_ns=timestamp_ns,
                )
                yield QualityStreamObservationV1(
                    topic=topic,
                    timestamp_ns=timestamp_ns,
                    is_camera=True,
                    luma_mean=observation.luma_mean,
                    fingerprint=observation.fingerprint,
                    corrupt=observation.corrupt,
                    roi_luma_mean=observation.roi_luma_mean,
                    overexposed_pixel_ratio=observation.overexposed_pixel_ratio,
                    underexposed_pixel_ratio=observation.underexposed_pixel_ratio,
                    blur_score=observation.blur_score,
                    solid_color_ratio=observation.solid_color_ratio,
                )
            else:
                yield QualityStreamObservationV1(
                    topic=topic,
                    timestamp_ns=timestamp_ns,
                    is_camera=False,
                )
        self._validate_topic_inventory(seen_topics, topic_counts)

    def _package_alignment_samples(self) -> Iterator[tuple[str, TimedSampleV1]]:
        sampler = self._sampler_factory()
        camera_topics = {camera.topic for camera in self.preflight.manifest.cameras}
        seen_topics: set[str] = set()
        topic_counts: dict[str, int] = defaultdict(int)
        last_alignment_timestamp: dict[str, int] = {}
        for schema, channel, message in self._messages(task_values=True):
            topic = str(channel.topic)
            timestamp_ns = int(message.log_time)
            seen_topics.add(topic)
            topic_counts[topic] += 1
            accepted = timestamp_ns > last_alignment_timestamp.get(topic, -1)
            if accepted:
                last_alignment_timestamp[topic] = timestamp_ns
            if topic in camera_topics:
                if self.package_images:
                    frame = self._package_camera(schema, channel, message, topic_counts[topic] - 1)
                    sampler.observe_camera(
                        topic, timestamp_ns, luma_mean=None, perceptual_hash=None, corrupt=False
                    )
                    if accepted:
                        yield (
                            topic,
                            TimedSampleV1(
                                timestamp_ns=timestamp_ns, value=frame.projection_value()
                            ),
                        )
                    continue
                if channel.message_encoding != "json":
                    raise _blocked(
                        f"camera topic {topic!r} must use the supported JSON/JPEG message encoding"
                    )
                observation, image, perceptual_hash = _decode_image_projection(
                    message.data,
                    timestamp_ns=timestamp_ns,
                )
                sampler.observe_camera(
                    topic,
                    timestamp_ns,
                    luma_mean=observation.luma_mean,
                    perceptual_hash=perceptual_hash,
                    corrupt=observation.corrupt,
                )
                value: object = b"" if image is None else image
            else:
                if schema is None or self._decoder is None:
                    raise _blocked(f"topic {topic!r} has no configured value decoder")
                if not self._decoder.supports(channel.message_encoding, schema.encoding):
                    raise _blocked(f"topic {topic!r} has no supported value decoder")
                value = _bounded_decoded_value(
                    self._decoder.probe(
                        message_encoding=channel.message_encoding,
                        schema_encoding=schema.encoding,
                        schema_name=schema.name,
                        schema_data=schema.data,
                        message_data=message.data,
                    )
                )
                sampler.observe_signal(topic, timestamp_ns, value)
            if accepted:
                yield topic, TimedSampleV1(timestamp_ns=timestamp_ns, value=value)
        self._validate_topic_inventory(seen_topics, topic_counts)
        self._frame_selection = self._publish_frame_selection(sampler, camera_topics)

    def frame_selection(self) -> FrameSelectionManifestRefV1:
        if self._frame_selection is None:
            raise RuntimeError("alignment stream was not completely consumed")
        return self._frame_selection

    def _messages(self, *, task_values: bool = False) -> Iterator[tuple[Any, Any, Any]]:
        try:
            from mcap.reader import make_reader
        except ImportError as exc:
            raise _blocked("the production MCAP data dependency is not installed") from exc
        PROJECTION_SCAN.inc()
        source = self._task_view_path if task_values else None
        with (source.open("rb") if source else self.open_reader()) as stream:
            messages = make_reader(stream).iter_messages(log_time_order=self.package_images)
            for count, item in enumerate(messages, start=1):
                if count > self._maximum_messages:
                    raise _blocked("the MCAP message count exceeds the ingest processing limit")
                yield item

    def _publish_frame_selection(
        self,
        sampler: FrameSelectionSamplerPort,
        camera_topics: set[str],
    ) -> FrameSelectionManifestRefV1:
        if self._artifact_store is None:
            raise _blocked("the frame-selection artifact store is not configured")
        camera_set = tuple(sorted(camera_topics))
        selection = sampler.manifest(
            source_sha256=self.source.source_sha256,
            camera_topics=camera_set,
        )
        project_component = hashlib.sha256(self.source.project_id.encode()).hexdigest()[:24]
        selection_key = (
            f"derived/frame-selections/{project_component}/{self.source.source_sha256}/"
            "adaptive-2fps-v1.json"
        )
        selection_sha256, selection_size = self._artifact_store.publish_json(
            selection_key, selection
        )
        source_frames = sampler.source_frame_count
        selected_groups = len(cast(list[object], selection["groups"]))
        AUTO_ANNOTATION_SAMPLE_RATIO.set(
            0 if source_frames == 0 else selected_groups / source_frames
        )
        return FrameSelectionManifestRefV1(
            object_key=selection_key,
            content_sha256=selection_sha256,
            size_bytes=selection_size,
            source_frame_count=source_frames,
            selected_group_count=selected_groups,
            camera_set=camera_set,
        )

    def _validate_topic_inventory(
        self,
        seen_topics: set[str],
        topic_counts: Mapping[str, int],
    ) -> None:
        expected_topics = set(self.preflight.manifest.actual_topics)
        if seen_topics != expected_topics or any(
            topic_counts.get(name, 0) < 1 for name in expected_topics
        ):
            raise _blocked("the MCAP topic inventory differs from the committed Manifest")

    def _require_path(self) -> Path:
        if self._path is None:
            raise RuntimeError("local ingest projection session is not active")
        return self._path

    def numeric_quality_input(self, profile):
        from .mcap_quality import numeric_quality_input

        if self._task_view_path is None or self._task_view_path == self._path:
            return numeric_quality_input(self.quality_data, profile, self._messages(), self._decoder)
        # Numeric QC sees actual writes and their two original clocks. The package
        # projection combines writes on state frames only when building training rows.
        from dataclasses import replace
        from hc_data_platform.hc_lerobot.motion_capture_projection import COMMAND, STATE
        def raw_signals():
            for schema, channel, message in self._messages():
                if channel.topic == COMMAND:
                    yield schema, replace(channel, topic=profile.action.topic), message
                elif channel.topic == STATE:
                    yield schema, replace(channel, topic=profile.joint_topic), message
        return numeric_quality_input(self.quality_data, profile, raw_signals(), self._decoder)

    def quality_observations(self) -> Iterator[QualityStreamObservationV1]:
        if self.package_images:
            yield from self._package_quality_observations()
            return
        for row in self._decoded_rows(include_images=False):
            yield QualityStreamObservationV1(
                topic=row.topic,
                timestamp_ns=row.timestamp_ns,
                is_camera=row.is_camera,
                luma_mean=row.luma_mean,
                fingerprint=row.fingerprint,
                corrupt=row.corrupt,
                roi_luma_mean=row.roi_luma_mean,
                overexposed_pixel_ratio=row.overexposed_pixel_ratio,
                underexposed_pixel_ratio=row.underexposed_pixel_ratio,
                blur_score=row.blur_score,
                solid_color_ratio=row.solid_color_ratio,
            )

    def alignment_samples(self) -> Iterator[tuple[str, TimedSampleV1]]:
        if self.package_images:
            yield from self._package_alignment_samples()
            return
        sampler = self._sampler_factory()
        camera_topics = {camera.topic for camera in self.preflight.manifest.cameras}
        last_alignment_timestamp: dict[str, int] = {}
        for row in self._decoded_rows():
            topic, timestamp_ns = row.topic, row.timestamp_ns
            accepted = timestamp_ns > last_alignment_timestamp.get(topic, -1)
            if accepted:
                last_alignment_timestamp[topic] = timestamp_ns
            if row.is_camera:
                sampler.observe_camera(
                    topic,
                    timestamp_ns,
                    luma_mean=row.luma_mean,
                    perceptual_hash=row.perceptual_hash,
                    corrupt=row.corrupt,
                )
                value: object = b"" if row.image is None else row.image
            else:
                value = json.loads(row.value_json or b"null")
                sampler.observe_signal(topic, timestamp_ns, value)
            if accepted:
                yield topic, TimedSampleV1(timestamp_ns=timestamp_ns, value=value)
        self._frame_selection = self._publish_frame_selection(sampler, camera_topics)

    def _decoded_rows(self, *, include_images: bool = True) -> Iterator[ProjectionRow]:
        if self._decoded_path is None:
            path = self._require_path().with_suffix(".decoded.sqlite3")
            try:
                build_projection(
                    path,
                    self._messages(task_values=True),
                    camera_topics={camera.topic for camera in self.preflight.manifest.cameras},
                    expected_topics=set(self.preflight.manifest.actual_topics),
                    decoder=self._decoder,
                    normalize_value=_bounded_decoded_value,
                )
            except Exception:
                with suppress(OSError):
                    path.unlink()
                raise
            self._decoded_path = path
        yield from read_projection(self._decoded_path, include_images=include_images)


class _ArrowProjectionWriter:
    """Arrow batches bounded by rows and bytes, independent of rollout duration."""

    _BATCH_ROWS = 4_096
    _BATCH_BYTES = 48 * 1024 * 1024

    def __init__(self, path: Path, *, source_sha256: str) -> None:
        import pyarrow as pa
        import pyarrow.ipc as ipc

        self._pa = pa
        self._sink = pa.OSFile(str(path), "wb")
        self._schema = pa.schema(
            [
                pa.field("topic", pa.string(), nullable=False),
                pa.field("timestamp_ns", pa.int64(), nullable=False),
                pa.field("is_camera", pa.bool_(), nullable=False),
                pa.field("alignment_accepted", pa.bool_(), nullable=False),
                pa.field("value_json", pa.binary()),
                pa.field("image", pa.binary()),
                pa.field("luma_mean", pa.float32()),
                pa.field("fingerprint", pa.string()),
                pa.field("perceptual_hash", pa.string()),
                pa.field("corrupt", pa.bool_(), nullable=False),
                pa.field("roi_luma_mean", pa.float32()),
                pa.field("overexposed_pixel_ratio", pa.float32()),
                pa.field("underexposed_pixel_ratio", pa.float32()),
                pa.field("blur_score", pa.float32()),
                pa.field("solid_color_ratio", pa.float32()),
            ],
            metadata={
                b"hc.schema": b"ingest-projection/arrow-v1",
                b"hc.source_sha256": source_sha256.encode(),
            },
        )
        self._writer = ipc.new_file(self._sink, self._schema)
        self._columns: dict[str, list[object]] = {field.name: [] for field in self._schema}
        self._buffered_bytes = 0
        self.peak_buffered_bytes = 0
        self._closed = False

    def append(self, **row: object) -> None:
        if self._closed:
            raise RuntimeError("projection writer is closed")
        if set(row) != set(self._columns):
            raise ValueError("projection row does not match its Arrow schema")
        row_bytes = sum(_projection_value_size(value) for value in row.values())
        if self._columns["topic"] and self._buffered_bytes + row_bytes > self._BATCH_BYTES:
            self._flush()
        for name in self._columns:
            self._columns[name].append(row[name])
        self._buffered_bytes += row_bytes
        self.peak_buffered_bytes = max(self.peak_buffered_bytes, self._buffered_bytes)
        if (
            len(self._columns["topic"]) >= self._BATCH_ROWS
            or self._buffered_bytes >= self._BATCH_BYTES
        ):
            self._flush()

    def close(self) -> None:
        if self._closed:
            return
        self._flush()
        self._writer.close()
        self._sink.close()
        self._pa.default_memory_pool().release_unused()
        self._closed = True

    def abort(self) -> None:
        if self._closed:
            return
        with suppress(Exception):
            self._writer.close()
        with suppress(Exception):
            self._sink.close()
        self._closed = True

    def _flush(self) -> None:
        if not self._columns["topic"]:
            return
        batch = self._pa.record_batch(
            [self._columns[field.name] for field in self._schema], schema=self._schema
        )
        self._writer.write_batch(batch)
        del batch
        self._columns = {field.name: [] for field in self._schema}
        self._buffered_bytes = 0
        self._pa.default_memory_pool().release_unused()


def _projection_value_size(value: object) -> int:
    if value is None:
        return 1
    if isinstance(value, bytes):
        return len(value)
    if isinstance(value, str):
        return len(value.encode())
    return 8


def _projection_rows(
    path: Path,
    *,
    columns: Sequence[str],
    optional_columns: Sequence[str] = (),
):  # type: ignore[no-untyped-def]
    """Yield Python rows one bounded record batch at a time; never read_all()."""

    import pyarrow as pa
    import pyarrow.ipc as ipc

    optional = set(optional_columns)
    with pa.memory_map(str(path), "r") as source:
        reader = ipc.open_file(source)
        if (reader.schema.metadata or {}).get(b"hc.schema") != b"ingest-projection/arrow-v1":
            raise ValueError("projection artifact schema marker is invalid")
        available = set(reader.schema.names)
        selected = [col for col in columns if col not in optional or col in available]
        for index in range(reader.num_record_batches):
            batch = reader.get_batch(index).select(selected)
            yield from batch.to_pylist()


def _projection_sample_rows(
    path: Path,
) -> Iterator[tuple[str, int, bool, bool, bytes | None, bytes | None]]:
    """Read JPEG projection columns scalar-by-scalar without batch.to_pylist()."""

    import pyarrow as pa
    import pyarrow.ipc as ipc

    columns = (
        "topic",
        "timestamp_ns",
        "is_camera",
        "alignment_accepted",
        "value_json",
        "image",
    )
    with pa.memory_map(str(path), "r") as source:
        reader = ipc.open_file(source)
        if (reader.schema.metadata or {}).get(b"hc.schema") != b"ingest-projection/arrow-v1":
            raise ValueError("projection artifact schema marker is invalid")
        for batch_index in range(reader.num_record_batches):
            batch = reader.get_batch(batch_index).select(columns)
            arrays = {name: batch.column(name) for name in columns}
            for row_index in range(batch.num_rows):
                raw_value = arrays["value_json"][row_index].as_py()
                raw_image = arrays["image"][row_index].as_py()
                yield (
                    str(arrays["topic"][row_index].as_py()),
                    int(arrays["timestamp_ns"][row_index].as_py()),
                    bool(arrays["is_camera"][row_index].as_py()),
                    bool(arrays["alignment_accepted"][row_index].as_py()),
                    None if raw_value is None else bytes(raw_value),
                    None if raw_image is None else bytes(raw_image),
                )


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(8 * 1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _bounded_decoded_value(value: object) -> object:
    """Normalize a decoder result into bounded JSON without persisting object locators."""

    remaining = [10_000]

    def normalize(candidate: object, depth: int = 0) -> object:
        remaining[0] -= 1
        if remaining[0] < 0 or depth > 12:
            raise ValueError("decoded message exceeds the structural limit")
        if candidate is None or isinstance(candidate, (bool, int)):
            return candidate
        if isinstance(candidate, float):
            if not math.isfinite(candidate):
                raise ValueError("decoded message contains a non-finite number")
            return candidate
        if isinstance(candidate, str):
            if len(candidate) > 65_536:
                raise ValueError("decoded message string exceeds the size limit")
            return candidate
        if isinstance(candidate, Mapping):
            if len(candidate) > 4096:
                raise ValueError("decoded message object exceeds the field limit")
            normalized: dict[str, object] = {}
            for key, item in candidate.items():
                if not isinstance(key, str) or not key or len(key) > 512:
                    raise ValueError("decoded message contains an invalid field name")
                normalized[key] = normalize(item, depth + 1)
            return normalized
        if isinstance(candidate, Sequence) and not isinstance(
            candidate, (bytes, bytearray, memoryview)
        ):
            if len(candidate) > 150_000:
                raise ValueError("decoded message array exceeds the item limit")
            return [normalize(item, depth + 1) for item in candidate]
        model_dump = getattr(candidate, "model_dump", None)
        if callable(model_dump):
            return normalize(model_dump(mode="json"), depth + 1)
        slot_names: list[str] = []
        for candidate_type in type(candidate).__mro__:
            declared_slots = candidate_type.__dict__.get("__slots__", ())
            if isinstance(declared_slots, str):
                declared_slots = (declared_slots,)
            if not isinstance(declared_slots, Sequence):
                continue
            for name in declared_slots:
                if (
                    isinstance(name, str)
                    and name
                    and not name.startswith("_")
                    and name not in slot_names
                ):
                    slot_names.append(name)
        if slot_names:
            if len(slot_names) > 4096:
                raise ValueError("decoded message object exceeds the field limit")
            slot_values = {
                name: getattr(candidate, name) for name in slot_names if hasattr(candidate, name)
            }
            # The canonical data streams are field values, not decoder-library
            # wrapper objects. Preserve structure for multi-field messages while
            # projecting a single-field ROS message directly as its scalar/vector.
            if len(slot_values) == 1:
                return normalize(next(iter(slot_values.values())), depth + 1)
            return normalize(slot_values, depth + 1)
        attributes = getattr(candidate, "__dict__", None)
        if isinstance(attributes, Mapping):
            return normalize(
                {key: item for key, item in attributes.items() if not key.startswith("_")},
                depth + 1,
            )
        raise ValueError(
            f"decoded message type {type(candidate).__name__!r} is not JSON-compatible"
        )

    normalized = normalize(value)
    encoded = json.dumps(normalized, ensure_ascii=False, separators=(",", ":")).encode()
    if len(encoded) > 1024 * 1024:
        raise ValueError("decoded message exceeds the one MiB value limit")
    return normalized


def _image_observation(message_data: bytes, *, timestamp_ns: int) -> ImageObservation:
    """Decode the platform JSON/JPEG camera envelope into bounded QC facts."""

    observation, _encoded_image = _decode_image_observation(
        message_data,
        timestamp_ns=timestamp_ns,
    )
    return observation


def _decode_image_observation(
    message_data: bytes,
    *,
    timestamp_ns: int,
) -> tuple[ImageObservation, bytes | None]:
    """Return both QC facts and the verified JPEG bytes used by alignment/media."""

    observation, encoded_image, _perceptual_hash = _decode_image_projection(
        message_data,
        timestamp_ns=timestamp_ns,
    )
    return observation, encoded_image


def _decode_image_projection(
    message_data: bytes,
    *,
    timestamp_ns: int,
) -> tuple[ImageObservation, bytes | None, str | None]:
    """Decode JPEG once and derive QC plus low-cost perceptual sampling facts."""

    try:
        payload = json.loads(message_data)
        if not isinstance(payload, dict) or payload.get("encoding") != "jpeg":
            raise ValueError("camera message is not a JSON/JPEG envelope")
        encoded_value = payload.get("data_base64")
        if not isinstance(encoded_value, str):
            raise ValueError("camera message omits data_base64")
        encoded_image = base64.b64decode(encoded_value, validate=True)
        fingerprint = hashlib.sha256(encoded_image).hexdigest()
        if payload.get("jpeg_sha256") != fingerprint:
            raise ValueError("camera JPEG hash does not match its envelope")
        with Image.open(BytesIO(encoded_image)) as image:
            image.load()
            if (
                image.format != "JPEG"
                or image.width != payload.get("width")
                or image.height != payload.get("height")
            ):
                raise ValueError("camera JPEG properties do not match its envelope")
            visual = analyze_pil_image(image, compute_fingerprint=False)
            luma = image.convert("L")
            luma_mean = float(ImageStat.Stat(luma).mean[0])
            reduced = luma.resize((9, 8), Image.Resampling.BILINEAR)
            pixels = list(reduced.getdata())
            bits = 0
            for row in range(8):
                offset = row * 9
                for column in range(8):
                    bits = (bits << 1) | int(pixels[offset + column] > pixels[offset + column + 1])
            perceptual_hash = f"{bits:016x}"
    except (
        binascii.Error,
        json.JSONDecodeError,
        KeyError,
        OSError,
        TypeError,
        UnidentifiedImageError,
        ValueError,
    ):
        return ImageObservation(timestamp_ns=timestamp_ns, corrupt=True), None, None
    return (
        ImageObservation(
            timestamp_ns=timestamp_ns,
            luma_mean=luma_mean,
            fingerprint=fingerprint,
            roi_luma_mean=visual.roi_luma_mean,
            overexposed_pixel_ratio=visual.overexposed_pixel_ratio,
            underexposed_pixel_ratio=visual.underexposed_pixel_ratio,
            blur_score=visual.blur_score,
            solid_color_ratio=visual.solid_color_ratio,
        ),
        encoded_image,
        perceptual_hash,
    )


def _blocked(detail: str) -> IngestWorkflowPlanBlocked:
    return IngestWorkflowPlanBlocked(detail)


# Compatibility for old callers; production paths consume owned helpers above.
_FrameSelectionSampler = FrameSelectionSampler


def _alignment_metadata(
    source: IngestProjectionSourceV1, preflight: ManifestPreflightResultV1
) -> AlignmentInputV1:
    return build_alignment_metadata(source.rollout_id, source.source_sha256, preflight)
