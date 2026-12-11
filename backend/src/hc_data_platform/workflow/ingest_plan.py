"""Resolve an ingest workflow from immutable upload and processing-plan facts."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import os
import tempfile
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import closing, suppress
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from typing import IO, Any, cast

from PIL import Image, ImageStat, UnidentifiedImageError

from hc_data_platform.alignment.models import (
    AlignmentInputV1,
    AlignmentProfileV1,
    TimedSampleV1,
)
from hc_data_platform.annotation.ingest_queries import (
    DatasetSchemaTargetsQuery,
    dataset_schema_targets,
)
from hc_data_platform.annotation.sampling import (
    FrameSelectionSampler,
    FrameSelectionSamplerPort,
    SamplerFactory,
)
from hc_data_platform.collection_tasks.ingest_queries import TaskDatasetQuery, task_dataset
from hc_data_platform.core.context import current_request_context
from hc_data_platform.core.errors import ProblemException
from hc_data_platform.core.events import DomainEventEnvelope
from hc_data_platform.ingest.models import ManifestPreflightResultV1
from hc_data_platform.ingest.projection_metadata import (
    AlignmentMetadataBuilder,
    build_alignment_metadata,
)
from hc_data_platform.ingest.projection_metadata import datetime_ns as _datetime_ns
from hc_data_platform.ingest.schema_planning import DatasetSchemaBuilder, build_dataset_schema
from hc_data_platform.lance_catalog.ports import LanceCatalogPort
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
from .ingest_metrics import (
    AUTO_ANNOTATION_SAMPLE_RATIO,
    PROJECTION_SCAN,
    PROJECTION_SOURCE_PASSES,
)
from .mcap_projection import ProjectionRow, build_projection, read_projection
from .models import (
    AlignmentActivityInput,
    FrameSelectionManifestRefV1,
    IngestProjectionSourceV1,
    IngestRolloutWorkflowInput,
    ManifestActivityInput,
    ProjectionMaterializationV1,
    QualityActivityInput,
    VerificationActivityInput,
)


class PostgresIngestWorkflowInputResolver:
    """Build a bounded workflow input from exact, tenant-scoped persisted facts.

    The capture receipt fixes structure and cadence. Annotation rules are consumed
    only after data commit. Historical workflow inputs remain directly replayable.
    """

    def __init__(
        self,
        connection_factory: Callable[[], Any],
        storage: ReadableObjectStorage,
        catalog: LanceCatalogPort,
        *,
        decoder: DecoderProbe | None = None,
        maximum_messages: int = 250_000,
        projection_store: StagedArtifactStore | None = None,
        projection_staging_root: Path = Path("/tmp/hc-data/projection-staging"),
        projection_ttl: timedelta = timedelta(hours=24),
        package_schemas: Any = None,
        task_datasets: TaskDatasetQuery = task_dataset,
        schema_targets: DatasetSchemaTargetsQuery = dataset_schema_targets,
        schema_builder: DatasetSchemaBuilder = build_dataset_schema,
        sampler_factory: SamplerFactory = FrameSelectionSampler,
        metadata_builder: AlignmentMetadataBuilder = build_alignment_metadata,
    ) -> None:
        if maximum_messages < 1:
            raise ValueError("maximum_messages must be positive")
        self._connection_factory = connection_factory
        self._storage = storage
        self._catalog = catalog
        self._decoder = decoder
        self._maximum_messages = maximum_messages
        self._projection_store = projection_store
        self._projection_staging_root = projection_staging_root.resolve()
        self._projection_ttl = projection_ttl
        self._package_schemas = package_schemas
        # Retain runtime factory argument compatibility. Capture snapshots now
        # supply the dataset and schema; annotation bindings cannot select them.
        del task_datasets, schema_targets, schema_builder
        self._sampler_factory = sampler_factory
        self._metadata_builder = metadata_builder

    def record_plan_failure(self, event: DomainEventEnvelope, error: ProblemException) -> object:
        from .models import JobRecord, JobStatus, WorkflowJobPersistenceActivityInput
        from .postgres import PostgresWorkflowJobRepository

        terminal = self.terminal_result(event)
        if terminal is not None:
            return terminal
        job = JobRecord(
            workflow_id=str(event.payload["workflow_id"]),
            job_type="IngestRolloutWorkflow",
            project_id=event.project_id,
            resource_id=str(event.payload["rollout_id"]),
            status=JobStatus.TECHNICAL_FAILED,
            stage="capture_configuration",
            error_code=error.problem.code,
            error_message=error.problem.detail,
            result={"retryable": False, "data_readable": False},
        )
        if event.organization_id is None or event.region_code is None:
            raise ValueError("capture rejection requires exact scope")
        PostgresWorkflowJobRepository(self._connection_factory).put_job(
            WorkflowJobPersistenceActivityInput(
                organization_id=event.organization_id, region_code=event.region_code, job=job
            ),
            only_before_start=True,
        )
        return self.terminal_result(event) or {
            "workflow_id": job.workflow_id,
            "status": "DISPATCHED",
        }

    def terminal_result(self, event: DomainEventEnvelope) -> object | None:
        """Validate the durable trigger before launch or terminal redelivery."""
        context = current_request_context()
        if not context.service_identity or (
            context.organization_id,
            context.project_id,
            context.region_code,
        ) != (event.organization_id, event.project_id, event.region_code):
            raise _blocked("ingest event differs from its Worker scope")
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """SELECT trigger.workflow_id, trigger.event_id, job.status, job.result
                    FROM ingest.upload_sessions session
                    JOIN ingest.workflow_triggers trigger
                      ON trigger.organization_id=session.organization_id
                     AND trigger.session_id=session.session_id
                     AND trigger.project_id=session.project_id
                     AND trigger.region_code=session.region_code
                    LEFT JOIN workflow.jobs job
                      ON job.organization_id=session.organization_id
                     AND job.project_id=session.project_id
                     AND job.resource_id=session.rollout_id
                     AND job.workflow_id=trigger.workflow_id
                    WHERE session.organization_id=%s AND session.project_id=%s
                      AND session.region_code=%s AND session.session_id=%s
                      AND session.rollout_id=%s AND session.data_package_id=%s
                      AND session.status='RAW_COMMITTED'""",
                    (
                        event.organization_id,
                        event.project_id,
                        event.region_code,
                        event.payload["session_id"],
                        event.payload["rollout_id"],
                        event.payload["data_package_id"],
                    ),
                )
                row = cursor.fetchone()
                if (
                    row is None
                    or str(row[0]) != event.payload["workflow_id"]
                    or str(row[1]) != str(event.event_id)
                ):
                    raise _blocked("ingest event differs from its persisted scoped trigger")
                from .models import TERMINAL_JOB_STATUSES, JobStatus

                if row[2] is not None and JobStatus(row[2]) in TERMINAL_JOB_STATUSES:
                    return {"workflow_id": str(row[0]), "status": str(row[2]), "result": row[3]}
                return None
        finally:
            connection.close()

    def resolve(
        self,
        *,
        project_id: str,
        region_code: str,
        session_id: str,
        rollout_id: str,
        data_package_id: str,
    ) -> IngestRolloutWorkflowInput:
        organization_id = current_request_context().organization_id
        if organization_id is None:
            raise _blocked("the ingest workflow requires an exact organization scope")
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT object.object_key, object.manifest_key, object.source_sha256,
                           discovery.manifest_fingerprint, discovery.preflight_json
                    FROM ingest.upload_sessions session
                    JOIN ingest.rollout_objects object
                      ON object.organization_id = session.organization_id
                     AND object.project_id = session.project_id
                     AND object.region_code = session.region_code
                     AND object.rollout_id = session.rollout_id
                    JOIN ingest.manifest_discoveries discovery
                      ON discovery.organization_id = session.organization_id
                     AND discovery.session_id = session.session_id
                     AND discovery.project_id = session.project_id
                     AND discovery.region_code = session.region_code
                    WHERE session.session_id = %s AND session.project_id = %s
                      AND session.region_code = %s AND session.rollout_id = %s
                      AND session.data_package_id = %s
                      AND session.organization_id = %s
                      AND session.status = 'RAW_COMMITTED'
                    """,
                    (
                        session_id,
                        project_id,
                        region_code,
                        rollout_id,
                        data_package_id,
                        organization_id,
                    ),
                )
                raw = cursor.fetchone()
                if raw is None:
                    raise _blocked("the committed upload facts are missing or cross scope")
                object_key = str(raw[0])
                manifest_key = str(raw[1])
                source_sha256 = str(raw[2])
                manifest_fingerprint = str(raw[3])
                preflight = ManifestPreflightResultV1.model_validate(raw[4])
                self._validate_manifest_lineage(
                    preflight,
                    project_id=project_id,
                    rollout_id=rollout_id,
                    data_package_id=data_package_id,
                    source_sha256=source_sha256,
                    manifest_fingerprint=manifest_fingerprint,
                )
                frozen = self._capture_snapshot(
                    cursor, (organization_id, project_id, region_code), preflight
                )
                dataset_id = frozen["dataset_id"]
        finally:
            connection.close()

        from hc_data_platform.capture_schemes.common import reject
        from hc_data_platform.capture_schemes.schema import semantic_schema
        from hc_data_platform.data_formats.feature_names import feature_names

        if self._package_schemas is None:
            reject("CAPTURE_STORAGE_INCOMPATIBLE", "共享方案需要原生 Episode 包")
        mapping = feature_names(
            sorted(preflight.manifest.actual_topics),
            camera_topics=[c.topic for c in preflight.manifest.cameras],
        )
        from hc_data_platform.capture_schemes.quality import from_snapshot

        profile = from_snapshot(frozen, frozenset(preflight.manifest.expected_topics),
                                frozen["output"].get("frequency_hz") or 30,
                                feature_topics={name: topic for topic, name in mapping.items()})
        required = {
            name for name, feature in frozen["output"]["features"].items() if feature["required"]
        }
        if not required.issubset(mapping.values()):
            reject(
                "CAPTURE_STORAGE_INCOMPATIBLE",
                "该历史上传入口无法表达映射，请使用 Raw MCAP 标准处理入口",
            )
        snapshot = semantic_schema(
            project_id,
            dataset_id,
            frozen["output"],
            {topic: "json" for topic in preflight.manifest.actual_topics},
            frequency_hz=profile.default_timing.target_frequency_hz,
        )
        snapshot = self._package_schemas.resolve_capture_schema(snapshot)
        self._package_schemas.register_schema(snapshot)
        schema_snapshot_id = snapshot.schema_snapshot_id
        source = IngestProjectionSourceV1(
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            session_id=session_id,
            rollout_id=rollout_id,
            data_package_id=data_package_id,
            object_key=object_key,
            manifest_key=manifest_key,
            manifest_fingerprint=manifest_fingerprint,
            source_sha256=source_sha256,
            capture_snapshot=frozen,
        )
        frequency_hz = int(profile.default_timing.target_frequency_hz)
        alignment_profile = AlignmentProfileV1(
            profile_id=f"dataset-schema:{snapshot.schema_snapshot_id}",
            converter_version="mcap-episode-package/2"
            if self._package_schemas is not None
            else "mcap-source-reference/1",
            frequency_hz=frequency_hz,
            required_modalities=frozenset(preflight.manifest.actual_topics),
            default_tolerance_ns=max(1, 1_000_000_000 // frequency_hz),
        )
        return IngestRolloutWorkflowInput(
            parallel_preparation=True,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            dataset_id=dataset_id,
            rollout_id=rollout_id,
            media_task_queue=os.getenv("HC_MEDIA_TEMPORAL_TASK_QUEUE", "hc-media-pipeline"),
            manifest=ManifestActivityInput(
                project_id=project_id,
                region_code=region_code,
                rollout_id=rollout_id,
                data_package_id=data_package_id,
                manifest_key=manifest_key,
                manifest_fingerprint=manifest_fingerprint,
                source_sha256=source_sha256,
            ),
            verification=VerificationActivityInput(
                organization_id=organization_id,
                project_id=project_id,
                region_code=region_code,
                rollout_id=rollout_id,
                object_key=object_key,
                source_sha256=source_sha256,
                required_topics=frozenset(preflight.manifest.expected_topics),
                known_optional_topics=frozenset(
                    set(preflight.manifest.actual_topics) - set(preflight.manifest.expected_topics)
                ),
            ),
            quality=QualityActivityInput(
                numeric_projection_revision="mcap-numeric-quality/1"
                if self._package_schemas is not None
                else None,
                organization_id=organization_id,
                project_id=project_id,
                region_code=region_code,
                source=source,
                profile=profile,
            ),
            alignment=AlignmentActivityInput(
                organization_id=organization_id,
                project_id=project_id,
                region_code=region_code,
                dataset_id=dataset_id,
                schema_snapshot_id=schema_snapshot_id,
                source=source,
                profile=alignment_profile,
                storage_format="lerobot_v3" if self._package_schemas is not None else "lance",
            ),
        )

    def project_quality(self, source: IngestProjectionSourceV1) -> QualityInputV1:
        del source
        raise _blocked(
            "bulk quality projection is disabled; materialize once and use online aggregation"
        )

    def open_local_session(self, source: IngestProjectionSourceV1) -> _LocalProjectionSession:
        """Localize Raw once; no projection Arrow object is created or uploaded."""

        preflight = self._reload_projection_source(source)
        return _LocalProjectionSession(
            source=source,
            preflight=preflight,
            storage=self._storage,
            decoder=self._decoder,
            maximum_messages=self._maximum_messages,
            staging_root=self._projection_staging_root,
            artifact_store=self._projection_store,
            sampler_factory=self._sampler_factory,
            metadata_builder=self._metadata_builder,
        )

    def project_alignment_metadata(self, source: IngestProjectionSourceV1) -> AlignmentInputV1:
        return self._metadata_builder(
            source.rollout_id, source.source_sha256, self._reload_projection_source(source)
        )

    def validate_package_source(self, source: IngestProjectionSourceV1, plan: Any) -> None:
        from hc_data_platform.episode_store.models import digest

        preflight = self._reload_projection_source(source)
        if (
            not current_request_context().service_identity
            or digest(source.model_dump(mode="json")) != plan.source_locator_sha256
            or preflight.manifest.file_size != plan.source.size
            or preflight.manifest.sha256 != plan.source.sha256
            or set(plan.feature_mapping) != {camera.topic for camera in preflight.manifest.cameras}
        ):
            raise _blocked("MCAP package source differs from its committed upload contract")

    def project_quality_stream(
        self, source: IngestProjectionSourceV1
    ) -> tuple[QualityInputV1, Iterable[QualityStreamObservationV1]]:
        preflight = self._reload_projection_source(source)
        if source.materialization is None:
            raise _blocked("streaming quality requires a materialized projection")
        metadata = QualityInputV1(
            rollout_id=source.rollout_id,
            source_sha256=source.source_sha256,
            start_ns=_datetime_ns(preflight.manifest.start_time),
            end_ns=_datetime_ns(preflight.manifest.end_time),
            topic_timestamps_ns={},
        )
        return metadata, self._iter_materialized_quality(source)

    def _iter_materialized_quality(
        self, source: IngestProjectionSourceV1
    ) -> Iterator[QualityStreamObservationV1]:
        materialization = source.materialization
        if materialization is None or self._projection_store is None:
            raise _blocked("the quality projection materialization is unavailable")
        with self._projection_store.local_file(
            materialization.object_key,
            expected_sha256=materialization.content_sha256,
            expected_size=materialization.size_bytes,
        ) as path:
            optional_cols = (
                "roi_luma_mean",
                "overexposed_pixel_ratio",
                "underexposed_pixel_ratio",
                "blur_score",
                "solid_color_ratio",
            )
            for row in _projection_rows(
                path,
                columns=(
                    "topic",
                    "timestamp_ns",
                    "is_camera",
                    "luma_mean",
                    "fingerprint",
                    "corrupt",
                    *optional_cols,
                ),
                optional_columns=optional_cols,
            ):
                yield QualityStreamObservationV1(
                    topic=str(row["topic"]),
                    timestamp_ns=int(row["timestamp_ns"]),
                    is_camera=bool(row["is_camera"]),
                    luma_mean=(None if row["luma_mean"] is None else float(row["luma_mean"])),
                    fingerprint=(None if row["fingerprint"] is None else str(row["fingerprint"])),
                    corrupt=bool(row["corrupt"]),
                    roi_luma_mean=(
                        None if row.get("roi_luma_mean") is None else float(row["roi_luma_mean"])
                    ),
                    overexposed_pixel_ratio=(
                        None
                        if row.get("overexposed_pixel_ratio") is None
                        else float(row["overexposed_pixel_ratio"])
                    ),
                    underexposed_pixel_ratio=(
                        None
                        if row.get("underexposed_pixel_ratio") is None
                        else float(row["underexposed_pixel_ratio"])
                    ),
                    blur_score=(None if row.get("blur_score") is None else float(row["blur_score"])),
                    solid_color_ratio=(
                        None
                        if row.get("solid_color_ratio") is None
                        else float(row["solid_color_ratio"])
                    ),
                )

    def project_alignment(self, source: IngestProjectionSourceV1) -> AlignmentInputV1:
        del source
        raise _blocked(
            "bulk alignment projection is disabled; materialize once and stream to Arrow"
        )

    def project_alignment_stream(
        self, source: IngestProjectionSourceV1
    ) -> tuple[AlignmentInputV1, Iterable[tuple[str, TimedSampleV1]]]:
        """Return bounded stream metadata plus a lazy Arrow sample iterator."""

        preflight = self._reload_projection_source(source)
        if source.materialization is None:
            raise _blocked("streaming alignment requires a materialized projection")
        expected_topics = tuple(sorted(preflight.manifest.actual_topics))
        metadata = self._metadata_builder(source.rollout_id, source.source_sha256, preflight)
        return metadata, self._iter_materialized_alignment(source, expected_topics)

    def _iter_materialized_alignment(
        self,
        source: IngestProjectionSourceV1,
        expected_topics: Sequence[str],
    ) -> Iterator[tuple[str, TimedSampleV1]]:
        materialization = source.materialization
        if materialization is None or self._projection_store is None:
            raise _blocked("the alignment projection materialization is unavailable")
        seen: set[str] = set()
        with self._projection_store.local_file(
            materialization.object_key,
            expected_sha256=materialization.content_sha256,
            expected_size=materialization.size_bytes,
        ) as path:
            for row in _projection_sample_rows(path):
                if not row[3]:
                    continue
                topic, timestamp_ns, is_camera, _accepted, value_json, image = row
                seen.add(topic)
                if is_camera:
                    value: object = b"" if image is None else image
                else:
                    if value_json is None:
                        raise _blocked("a materialized non-camera value is missing")
                    value = json.loads(value_json)
                yield topic, TimedSampleV1(timestamp_ns=timestamp_ns, value=value)
        if seen != set(expected_topics):
            raise _blocked("the projection artifact topic inventory is incomplete")

    def materialize(self, source: IngestProjectionSourceV1) -> IngestProjectionSourceV1:
        """Scan the committed MCAP exactly once into a short-lived Arrow artifact."""

        if source.materialization is not None:
            return source
        if self._projection_store is None:
            raise _blocked("the ingest projection artifact store is not configured")
        preflight = self._reload_projection_source(source)
        materialization = self._materialize_mcap(source, preflight)
        return source.model_copy(update={"materialization": materialization})

    def cleanup(self, source: IngestProjectionSourceV1) -> None:
        """Delete only the short-lived Arrow object; preserve frame selection."""

        if source.materialization is None:
            return
        if self._projection_store is None:
            raise _blocked("the ingest projection artifact store is not configured")
        self._projection_store.delete(source.materialization.object_key)

    def _reload_projection_source(
        self,
        source: IngestProjectionSourceV1,
    ) -> ManifestPreflightResultV1:
        context = current_request_context()
        if (
            context.organization_id != source.organization_id
            or context.project_id != source.project_id
            or context.region_code != source.region_code
        ):
            raise _blocked("the projection source does not match the Worker scope")
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT object.object_key, object.manifest_key, object.source_sha256,
                           discovery.manifest_fingerprint, discovery.preflight_json
                    FROM ingest.upload_sessions session
                    JOIN ingest.rollout_objects object
                      ON object.organization_id = session.organization_id
                     AND object.project_id = session.project_id
                     AND object.region_code = session.region_code
                     AND object.rollout_id = session.rollout_id
                    JOIN ingest.manifest_discoveries discovery
                      ON discovery.organization_id = session.organization_id
                     AND discovery.session_id = session.session_id
                     AND discovery.project_id = session.project_id
                     AND discovery.region_code = session.region_code
                    WHERE session.session_id = %s AND session.project_id = %s
                      AND session.region_code = %s AND session.rollout_id = %s
                      AND session.data_package_id = %s
                      AND session.organization_id = %s
                      AND session.status = 'RAW_COMMITTED'
                    """,
                    (
                        source.session_id,
                        source.project_id,
                        source.region_code,
                        source.rollout_id,
                        source.data_package_id,
                        source.organization_id,
                    ),
                )
                raw = cursor.fetchone()
                if raw is None:
                    raise _blocked("the committed projection source is missing or cross scope")
                preflight = ManifestPreflightResultV1.model_validate(raw[4])
                persisted = (
                    str(raw[0]),
                    str(raw[1]),
                    str(raw[2]),
                    str(raw[3]),
                )
                expected = (
                    source.object_key,
                    source.manifest_key,
                    source.source_sha256,
                    source.manifest_fingerprint,
                )
                if persisted != expected:
                    raise _blocked("the committed projection source changed after dispatch")
                self._validate_manifest_lineage(
                    preflight,
                    project_id=source.project_id,
                    rollout_id=source.rollout_id,
                    data_package_id=source.data_package_id,
                    source_sha256=source.source_sha256,
                    manifest_fingerprint=source.manifest_fingerprint,
                )
                return preflight
        finally:
            connection.close()

    @staticmethod
    def _validate_manifest_lineage(
        preflight: ManifestPreflightResultV1,
        *,
        project_id: str,
        rollout_id: str,
        data_package_id: str,
        source_sha256: str,
        manifest_fingerprint: str,
    ) -> None:
        manifest = preflight.manifest
        if (
            manifest.project_id != project_id
            or manifest.rollout_id != rollout_id
            or manifest.data_package_id != data_package_id
            or manifest.sha256 != source_sha256
            or preflight.manifest_fingerprint != manifest_fingerprint
        ):
            raise _blocked("the persisted Manifest lineage does not match the outbox event")


    @staticmethod
    def _capture_snapshot(
        cursor: Any, scope: tuple[str, str, str], preflight: ManifestPreflightResultV1
    ) -> dict[str, Any]:
        from hc_data_platform.capture_schemes.processing import require_snapshot, validate_snapshot

        manifest = preflight.manifest
        cursor.execute(
            """SELECT document FROM ingest.capture_recording_snapshots
            WHERE organization_id=%s AND project_id=%s AND region_code=%s
            AND robot_id=%s AND recording_id=%s""",
            (*scope, manifest.robot_id, manifest.recording_request_id),
        )
        row = cursor.fetchone()
        frozen = require_snapshot(
            row[0]
            if row
            else {"error": "CAPTURE_PLAN_REQUIRED", "detail": "历史上传入口缺少冻结录制方案"}
        )
        return require_snapshot(
            validate_snapshot(
                frozen,
                scope,
                {
                    "dataset_id": frozen["dataset_id"],
                    "collection_task_id": manifest.task_id,
                    "robot_id": manifest.robot_id,
                    "source_format": "MCAP",
                    "recording_id": manifest.recording_request_id,
                },
            )
        )

    def _materialize_mcap(
        self,
        source: IngestProjectionSourceV1,
        preflight: ManifestPreflightResultV1,
    ) -> ProjectionMaterializationV1:
        try:
            from mcap.reader import make_reader
        except ImportError as exc:
            raise _blocked("the production MCAP data dependency is not installed") from exc

        assert self._projection_store is not None
        self._projection_staging_root.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f"projection-{source.source_sha256[:16]}-",
            suffix=".arrow.part",
            dir=self._projection_staging_root,
        )
        os.close(descriptor)
        temporary = Path(temporary_name)
        writer = _ArrowProjectionWriter(temporary, source_sha256=source.source_sha256)
        sampler = self._sampler_factory()
        camera_topics = {camera.topic for camera in preflight.manifest.cameras}
        last_alignment_timestamp: dict[str, int] = {}
        decoded_path = temporary.with_suffix(".decoded.sqlite3")
        PROJECTION_SCAN.inc()
        PROJECTION_SOURCE_PASSES.inc()
        try:
            with closing(self._storage.open_reader(source.object_key)) as stream:

                def bounded_messages() -> Iterator[tuple[Any, Any, Any]]:
                    for count, item in enumerate(
                        make_reader(cast(IO[bytes], stream)).iter_messages(log_time_order=False), 1
                    ):
                        if count > self._maximum_messages:
                            raise _blocked(
                                "MCAP message count exceeds the projection materialization limit"
                            )
                        yield item

                build_projection(
                    decoded_path,
                    bounded_messages(),
                    camera_topics=camera_topics,
                    expected_topics=set(preflight.manifest.actual_topics),
                    decoder=self._decoder,
                    normalize_value=_bounded_decoded_value,
                )
            for row in read_projection(decoded_path):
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
                else:
                    sampler.observe_signal(
                        topic, timestamp_ns, json.loads(row.value_json or b"null")
                    )
                writer.append(
                    topic=topic,
                    timestamp_ns=timestamp_ns,
                    is_camera=row.is_camera,
                    alignment_accepted=accepted,
                    value_json=row.value_json,
                    image=row.image,
                    luma_mean=row.luma_mean,
                    fingerprint=row.fingerprint,
                    perceptual_hash=row.perceptual_hash,
                    corrupt=row.corrupt,
                    roi_luma_mean=row.roi_luma_mean,
                    overexposed_pixel_ratio=row.overexposed_pixel_ratio,
                    underexposed_pixel_ratio=row.underexposed_pixel_ratio,
                    blur_score=row.blur_score,
                    solid_color_ratio=row.solid_color_ratio,
                )
            writer.close()
            content_sha256 = _file_sha256(temporary)
            project_component = hashlib.sha256(source.project_id.encode()).hexdigest()[:24]
            prefix = (
                f"staging/projections/{project_component}/{source.source_sha256}/"
                "arrow-projection-v1"
            )
            object_key = f"{prefix}.arrow"
            size_bytes = self._projection_store.publish_file(
                object_key, temporary, sha256=content_sha256
            )
            selection = sampler.manifest(
                source_sha256=source.source_sha256,
                camera_topics=tuple(sorted(camera_topics)),
            )
            selection_key = (
                f"derived/frame-selections/{project_component}/{source.source_sha256}/"
                "adaptive-2fps-v2.json"
            )
            selection_sha256, selection_size = self._projection_store.publish_json(
                selection_key, selection
            )
            source_frames = sampler.source_frame_count
            selected_groups = len(cast(list[object], selection["groups"]))
            AUTO_ANNOTATION_SAMPLE_RATIO.set(
                0 if source_frames == 0 else selected_groups / source_frames
            )
            now = datetime.now(timezone.utc)
            return ProjectionMaterializationV1(
                object_key=object_key,
                content_sha256=content_sha256,
                size_bytes=size_bytes,
                created_at=now,
                expires_at=now + self._projection_ttl,
                frame_selection=FrameSelectionManifestRefV1(
                    sampling_version="adaptive-2fps-v2",
                    object_key=selection_key,
                    content_sha256=selection_sha256,
                    size_bytes=selection_size,
                    source_frame_count=source_frames,
                    selected_group_count=selected_groups,
                    camera_set=tuple(sorted(camera_topics)),
                ),
            )
        except IngestWorkflowPlanBlocked:
            writer.abort()
            raise
        except Exception as exc:
            writer.abort()
            raise _blocked(
                "the committed MCAP could not be materialized into bounded Arrow batches"
            ) from exc
        finally:
            with suppress(OSError):
                temporary.unlink()
            with suppress(OSError):
                decoded_path.unlink()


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
