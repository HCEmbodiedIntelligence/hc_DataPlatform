"""Resolve an ingest workflow from immutable upload and processing-plan facts."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import closing, suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import IO, Any, cast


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
from hc_data_platform.quality.models import (
    QualityInputV1,
    QualityStreamObservationV1,
)
from hc_data_platform.verification.ports import (
    DecoderProbe,
    ReadableObjectStorage,
)

from .ingest_dispatch import IngestWorkflowPlanBlocked
from .ingest_projection import (
    AUTO_ANNOTATION_SAMPLE_RATIO,
    PROJECTION_SCAN,
    PROJECTION_SOURCE_PASSES,
    _ArrowProjectionWriter,
    _blocked,
    _bounded_decoded_value,
    _file_sha256,
    _FrameSelectionSampler,
    _image_observation,
    _LocalProjectionSession,
    _projection_rows,
    _projection_sample_rows,
)
from .mcap_projection import build_projection, read_projection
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



__all__ = [
    "PostgresIngestWorkflowInputResolver",
    "_ArrowProjectionWriter",
    "_FrameSelectionSampler",
    "_image_observation",
    "_LocalProjectionSession",
]
