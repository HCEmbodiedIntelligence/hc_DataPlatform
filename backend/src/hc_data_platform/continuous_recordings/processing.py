"""Worker-only QC, sensor alignment, and commit adapters for soft Episodes."""

from __future__ import annotations

import hashlib
import heapq
import json
import logging
import math
import subprocess
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from contextvars import copy_context
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote, unquote, urlparse

from pydantic import TypeAdapter, ValidationError

from hc_data_platform.core.ingest_timing import dataset_episode_id, episode_stage, span, timed
from hc_data_platform.aligned_media.models import (
    AlignedMediaArtifactStatus,
    AlignedMediaArtifactV1,
    AlignedMediaScopeV1,
    AlignmentStagingArtifactV1,
)
from hc_data_platform.aligned_media.ports import AlignedMediaRepositoryPort
from hc_data_platform.alignment.models import (
    AlignmentInputV1,
    AlignmentProfileV1,
    ModalityKind,
    ModalityStreamV1,
    TimedSampleV1,
)
from hc_data_platform.alignment.ports import AlignmentPort
from hc_data_platform.core.errors import ProblemException
from hc_data_platform.core.structured_logging import log_event
from hc_data_platform.data_formats.feature_names import feature_names
from hc_data_platform.dataset_registry.models import DatasetId, DatasetIngestViewerTarget
from hc_data_platform.ingest.models import (
    ManifestCameraV1,
    ManifestDiscoveryV1,
    ManifestTopicV1,
)
from hc_data_platform.lance_catalog.models import (
    DatasetVersionRef,
    DerivedReadyV1,
)
from hc_data_platform.lance_catalog.ports import LanceCatalogPort
from hc_data_platform.object_storage.artifacts import ArtifactWorkspace
from hc_data_platform.object_storage.ports import ObjectStoragePort
from hc_data_platform.quality.evidence import QcEvaluation
from hc_data_platform.quality.models import (
    QualityInputV1,
    QualityStatus,
    QualityStreamObservationV1,
)
from hc_data_platform.quality.ports import QualityEvaluationPort
from hc_data_platform.security.audit import canonical_hash
from hc_data_platform.verification.ports import DecoderProbe
from hc_data_platform.workflow.ingest_dispatch import IngestWorkflowPlanBlocked
from hc_data_platform.workflow.models import (
    AlignedBundleCommitActivityOutput,
    AlignmentActivityInput,
    ContinuousEpisodeAlignmentActivityOutput,
    ContinuousEpisodeAssetV1,
    ContinuousEpisodeProjectionSourceV1,
    ContinuousEpisodeQcActivityOutput,
    ContinuousEpisodeStateActivityInput,
    ContinuousEpisodeStateActivityOutput,
    ContinuousEpisodeWorkflowInput,
)

from hc_data_platform.hc_lerobot.recording_time import PHYSICAL_REPLAY_VERSIONS

from .action_labels import ALIGNED_ACTION_VERSION, aligned_left_action, left_action_axes
from .asset_models import (
    EpisodeProcessingStatus,
    RecordingAsset,
    RecordingAssetRole,
    RecordingConfigurationV1,
    RecordingUpload,
    SensorTimestampMode,
)
from .models import ContinuousRecording, RecordingScope
from .quality_reuse import matching_recording_report, scan_fingerprint
from .repository import ContinuousRecordingRepository

_DATASET_ID = TypeAdapter(DatasetId)
_COPY_CHUNK_BYTES = 8 * 1024 * 1024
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


class PostgresContinuousEpisodeManifestDiscovery:
    """Project recording-config cameras into the existing P08 Manifest contract."""

    def __init__(self, connection_factory: Callable[[], Any]) -> None:
        self._connection_factory = connection_factory

    def find(
        self, *, project_id: str, region_code: str, rollout_id: str
    ) -> ManifestDiscoveryV1 | None:
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT upload.upload_document, recording.robot_id
                      FROM ingest.recording_episode_processing processing
                      JOIN ingest.continuous_recordings recording
                        ON recording.organization_id = processing.organization_id
                       AND recording.project_id = processing.project_id
                       AND recording.region_code = processing.region_code
                       AND recording.recording_id = processing.recording_id
                      JOIN ingest.recording_uploads upload
                        ON upload.organization_id = recording.organization_id
                       AND upload.project_id = recording.project_id
                       AND upload.region_code = recording.region_code
                       AND upload.upload_id = recording.recording_upload_id
                     WHERE processing.project_id = %s AND processing.region_code = %s
                       AND processing.recording_id || ':' || processing.episode_id = %s
                       AND upload.status = 'COMMITTED'
                    """,
                    (project_id, region_code, rollout_id),
                )
                row = cursor.fetchone()
                if row is None:
                    return None
                upload = RecordingUpload.model_validate(row[0])
                config = upload.command.recording_config
                return ManifestDiscoveryV1(
                    robot_id=str(row[1]),
                    cameras=tuple(
                        ManifestCameraV1(
                            camera_id=camera.modality_key,
                            topic=camera.modality_key,
                            encoding=camera.codec,
                        )
                        for camera in config.cameras
                    ),
                    topics=tuple(
                        [
                            ManifestTopicV1(name=camera.modality_key, required=True)
                            for camera in config.cameras
                        ]
                        + [
                            ManifestTopicV1(name=sensor.topic, required=sensor.required)
                            for sensor in config.sensors
                        ]
                    ),
                )
        finally:
            connection.close()


class PostgresContinuousEpisodeWorkflowInputResolver:
    """Resolve only persisted immutable facts after an Outbox event is claimed."""

    def __init__(
        self,
        connection_factory: Callable[[], Any],
        catalog: LanceCatalogPort,
        *,
        media_task_queue: str = "hc-media-pipeline",
        package_schemas: Any = None,
    ) -> None:
        self._connection_factory = connection_factory
        self._catalog = catalog
        self._media_task_queue = media_task_queue
        self._package_schemas = package_schemas

    def terminal_result(
        self,
        *,
        organization_id: str,
        project_id: str,
        region_code: str,
        recording_id: str,
        episode_id: str,
        finalized_revision: int,
        expected_workflow_id: str,
    ) -> Any:
        """Acknowledge a redelivered event only against its exact durable terminal ledger."""
        from .asset_models import EpisodeProcessing

        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """SELECT episode_document FROM ingest.recording_episode_processing
                    WHERE organization_id=%s AND project_id=%s AND region_code=%s
                      AND recording_id=%s AND episode_id=%s""",
                    (organization_id, project_id, region_code, recording_id, episode_id),
                )
                row = cursor.fetchone()
                if row is None:
                    return None
                value = EpisodeProcessing.model_validate(row[0])
                if (
                    value.workflow_id != expected_workflow_id
                    or value.finalized_revision != finalized_revision
                    or value.scope
                    != RecordingScope(
                        organization_id=organization_id,
                        project_id=project_id,
                        region_code=region_code,
                    )
                    or value.recording_id != recording_id
                    or value.episode_id != episode_id
                ):
                    raise _blocked("redelivered recording event differs from its scoped ledger")
                if value.status not in {
                    EpisodeProcessingStatus.READY,
                    EpisodeProcessingStatus.QC_FAILED,
                    EpisodeProcessingStatus.DISCARDED,
                } and not (
                    value.status is EpisodeProcessingStatus.FAILED
                    and (value.failure_code or "").startswith("CAPTURE_")
                ):
                    return None
                return value.model_dump(mode="json")
        finally:
            connection.close()

    def record_plan_failure(self, error: ProblemException, **scope: Any) -> object:
        from .repository import PostgresContinuousRecordingRepository

        terminal = self.terminal_result(**scope)
        if terminal is not None:
            return terminal
        repository = PostgresContinuousRecordingRepository(self._connection_factory)
        target = RecordingScope(
            **{k: scope[k] for k in ("organization_id", "project_id", "region_code")}
        )
        current = repository.get_episode_processing(
            target, scope["recording_id"], scope["episode_id"]
        )
        if current is None or current.workflow_id != scope["expected_workflow_id"]:
            raise _blocked("capture rejection lost its scoped processing attempt")
        failed = current.model_copy(
            update={
                "status": EpisodeProcessingStatus.FAILED,
                "failure_code": error.problem.code,
                "failure_stage": "capture_configuration",
                "updated_at": datetime.now(timezone.utc),
            }
        )
        return repository.save_episode_processing(
            failed, expected_status=current.status
        ).model_dump(mode="json")

    def resolve_recording(self, **scope):
        return self.resolve(
            **scope, episode_id="recording-quality", finalized_revision=0, recording_quality=True
        )

    def resolve(
        self,
        *,
        organization_id: str,
        project_id: str,
        region_code: str,
        recording_id: str,
        episode_id: str,
        finalized_revision: int,
        expected_workflow_id: str | None = None,
        recording_quality: bool = False,
    ) -> ContinuousEpisodeWorkflowInput:
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                if recording_quality:
                    from types import SimpleNamespace

                    cursor.execute(
                        """SELECT r.recording_document,u.upload_document
                        FROM ingest.continuous_recordings r JOIN ingest.recording_uploads u
                        ON (u.organization_id,u.project_id,u.region_code,u.upload_id)=
                           (r.organization_id,r.project_id,r.region_code,r.recording_upload_id)
                        WHERE r.organization_id=%s AND r.project_id=%s AND r.region_code=%s
                        AND r.recording_id=%s AND u.status='COMMITTED'""",
                        (organization_id, project_id, region_code, recording_id),
                    )
                    row = cursor.fetchone()
                    if row is None:
                        raise _blocked("the committed recording quality input is missing")
                    recording = ContinuousRecording.model_validate(row[0])
                    upload = RecordingUpload.model_validate(row[1])
                    processing = SimpleNamespace(
                        start_offset_ns=0, end_offset_ns=recording.duration_ns
                    )
                    task_labels = None
                    cursor.execute(
                        """SELECT asset_document FROM ingest.recording_upload_assets
                        WHERE organization_id=%s AND project_id=%s AND region_code=%s
                        AND upload_id=%s AND status='COMMITTED' ORDER BY asset_path""",
                        (organization_id, project_id, region_code, recording.recording_upload_id),
                    )
                    raw_assets = tuple(RecordingAsset.model_validate(item[0])
                                       for item in cursor.fetchall())
                else:
                    cursor.execute(
                        """
                        SELECT processing.episode_document, recording.recording_document,
                               upload.upload_document, slice.episode_document
                          FROM ingest.recording_episode_processing processing
                          JOIN ingest.continuous_recordings recording
                            ON recording.organization_id = processing.organization_id
                           AND recording.project_id = processing.project_id
                           AND recording.region_code = processing.region_code
                           AND recording.recording_id = processing.recording_id
                          JOIN ingest.recording_uploads upload
                            ON upload.organization_id = recording.organization_id
                           AND upload.project_id = recording.project_id
                           AND upload.region_code = recording.region_code
                           AND upload.upload_id = recording.recording_upload_id
                          JOIN ingest.recording_episode_slices slice
                            ON slice.organization_id = processing.organization_id
                           AND slice.project_id = processing.project_id
                           AND slice.region_code = processing.region_code
                           AND slice.recording_id = processing.recording_id
                           AND slice.episode_id = processing.episode_id
                           AND slice.revision = processing.finalized_revision
                         WHERE processing.organization_id = %s AND processing.project_id = %s
                           AND processing.region_code = %s AND processing.recording_id = %s
                           AND processing.episode_id = %s AND upload.status = 'COMMITTED'
                        """,
                        (organization_id, project_id, region_code, recording_id, episode_id),
                    )
                    row = cursor.fetchone()
                    if row is None:
                        raise _blocked("the finalized continuous Episode input is missing")
                    from .asset_models import EpisodeProcessing

                    processing = EpisodeProcessing.model_validate(row[0])
                    if (
                        expected_workflow_id is not None
                        and processing.workflow_id != expected_workflow_id
                    ):
                        raise _blocked(
                            "the continuous Episode workflow differs from its scoped ledger"
                        )
                    recording = ContinuousRecording.model_validate(row[1])
                    upload = RecordingUpload.model_validate(row[2])
                    from .models import EpisodeSlice

                    saved_slice = EpisodeSlice.model_validate(row[3])
                    task_labels = saved_slice.task_labels
                    if task_labels is None and saved_slice.task_label:
                        task_labels = (saved_slice.task_label,)
                    if processing.finalized_revision != finalized_revision:
                        raise _blocked("the continuous Episode finalized revision has changed")
                    if processing.status in {
                        EpisodeProcessingStatus.QC_FAILED,
                        EpisodeProcessingStatus.READY,
                        EpisodeProcessingStatus.DISCARDED,
                    }:
                        raise _blocked("the continuous Episode is already terminal")
                    cursor.execute(
                        """
                        SELECT asset.asset_document
                          FROM ingest.recording_episode_asset_windows asset_window
                          JOIN ingest.recording_upload_assets asset
                            ON asset.organization_id = asset_window.organization_id
                           AND asset.project_id = asset_window.project_id
                           AND asset.region_code = asset_window.region_code
                           AND asset.upload_id = asset_window.upload_id
                           AND asset.asset_id = asset_window.asset_id
                         WHERE asset_window.organization_id = %s AND asset_window.project_id = %s
                           AND asset_window.region_code = %s AND asset_window.recording_id = %s
                           AND asset_window.episode_id = %s AND asset.status = 'COMMITTED'
                         ORDER BY asset.asset_path
                        """,
                        (organization_id, project_id, region_code, recording_id, episode_id),
                    )
                    raw_assets = tuple(
                        RecordingAsset.model_validate(item[0]) for item in cursor.fetchall()
                    )
                resume_converter = None
                if not recording_quality and ":retry:" in (processing.workflow_id or ""):
                    # A publication retry must reconstruct the already committed plan.
                    cursor.execute(
                        """SELECT v.input_document->>'processor_version'
                        FROM core.outbox_events e JOIN episode_store.versions v
                          ON (v.organization_id,v.project_id,v.region_code)=
                             (e.organization_id,e.project_id,e.region_code)
                         AND v.data_version_id=e.envelope->'payload'->>'resume_data_version_id'
                        WHERE e.event_id=%s AND (e.organization_id,e.project_id,e.region_code)=(%s,%s,%s)
                          AND v.status='COMMITTED'
                          AND v.input_document->'identity'->>'rollout_id'=%s""",
                        (processing.event_id, organization_id, project_id, region_code,
                         f"{recording_id}:{episode_id}"),
                    )
                    pinned = cursor.fetchone()
                    if pinned:
                        resume_converter = pinned[0]
                configuration = upload.command.recording_config
                modality_keys = frozenset(
                    [camera.modality_key for camera in configuration.cameras]
                    + [sensor.topic for sensor in configuration.sensors]
                )
                if not configuration.sensors:
                    raise _blocked(
                        "recording config must enumerate SENSOR_DATA topics for worker QC"
                    )
                from hc_data_platform.capture_schemes.processing import (
                    require_snapshot,
                    resolve_raw_snapshot,
                    validate_snapshot,
                )
                from hc_data_platform.capture_schemes.schema import semantic_schema

                cursor.execute(
                    """SELECT raw_source_id, config_reference, channel_inventory, source_document->>'training_alignment',
                    source_document->>'training_fps'
                    FROM ingest.mcap_processing_files
                    WHERE organization_id=%s AND project_id=%s AND region_code=%s
                    AND recording_id=%s AND status='READY' ORDER BY created_at LIMIT 1""",
                    (organization_id, project_id, region_code, recording_id),
                )
                receipt = cursor.fetchone()
                scope = (organization_id, project_id, region_code)
                if receipt:
                    from hc_data_platform.capture_schemes.reprocess import execution_snapshot
                    frozen = execution_snapshot(cursor, scope, receipt[0], receipt[1])
                else:
                    cursor.execute(
                        """SELECT document FROM ingest.capture_recording_snapshots
                        WHERE organization_id=%s AND project_id=%s AND region_code=%s
                        AND robot_id=%s AND recording_id=%s""",
                        (*scope, recording.robot_id, recording_id),
                    )
                    stored = cursor.fetchone()
                    if not stored:
                        cursor.execute(
                            """SELECT upload_id, raw_source_id FROM ingest.robot_ingest_uploads
                            WHERE organization_id=%s AND project_id=%s AND region_code=%s
                            AND upload_document->'manifest'->'format_metadata'->>'recording_id'=%s
                            AND authenticated_robot_id=%s AND source_format='CAPTURE_BUNDLE'""",
                            (*scope, recording_id, recording.robot_id),
                        )
                        from hc_data_platform.robot_ingest.recording_bridge import (
                            recording_upload_id,
                        )

                        bundle = next(
                            (
                                row
                                for row in cursor.fetchall()
                                if str(recording_upload_id(row[0])) == str(upload.upload_id)
                            ),
                            None,
                        )
                        if bundle:
                            stored = (resolve_raw_snapshot(cursor, scope, bundle[1]),)
                    frozen = require_snapshot(
                        stored[0]
                        if stored
                        else {"error": "CAPTURE_PLAN_REQUIRED", "detail": "录制缺少冻结采集快照"}
                    )
                    frozen = require_snapshot(
                        validate_snapshot(
                            frozen,
                            scope,
                            {
                                "dataset_id": frozen["dataset_id"],
                                "collection_task_id": recording.collection_task_id,
                                "robot_id": recording.robot_id,
                                "source_format": frozen["source_format"],
                                "recording_id": frozen["recording_id"],
                            },
                        )
                    )
                from hc_data_platform.capture_schemes.schema import recording_modalities
                from hc_data_platform.data_formats.feature_names import native_feature_topic
                from hc_data_platform.hc_lerobot.recording_time import DEFAULT_TRAINING_ALIGNMENT

                if receipt:
                    training_alignment = receipt[3] if len(receipt) > 3 else None
                elif (
                    any(
                        s.topic == native_feature_topic("observation.source_time")
                        for s in configuration.sensors
                    )
                    and "observation.source_time" not in frozen["output"]["features"]
                ):
                    training_alignment = DEFAULT_TRAINING_ALIGNMENT
                else:
                    training_alignment = None
                dataset_id = _DATASET_ID.validate_python(frozen["dataset_id"])
                modality_keys = recording_modalities(configuration, frozen, training_alignment)
                from hc_data_platform.capture_schemes.plans import check_dataset

                check_dataset(
                    cursor,
                    scope,
                    dataset_id,
                    recording.collection_task_id,
                    frozen["output"],
                    freeze=True,
                )
                # Use this recording's observed clock, including old 15 Hz schemes.
                frequency_hz = round(configuration.cameras[0].fps) if configuration.cameras else 30
                if receipt and len(receipt) > 2:
                    adapter = frozen["effective_adapter"].get("configuration", {})
                    clock = adapter.get(
                        "primary_camera"
                        if adapter.get("time_source") == "RGB_LOG_TIME"
                        else "state_topic"
                    )
                    observed = (receipt[2] or {}).get(clock, {})
                    first, last = (
                        observed.get("first_log_time_ns"),
                        observed.get("last_log_time_ns"),
                    )
                    if first is not None and last is not None and last > first:
                        frequency_hz = max(
                            1, round((observed["message_count"] - 1) * 1e9 / (last - first))
                        )
                if receipt and len(receipt) > 4 and receipt[4] is not None:
                    frequency_hz = int(receipt[4])
                snapshot = semantic_schema(
                    project_id,
                    dataset_id,
                    frozen["output"],
                    {topic: "json" for topic in modality_keys},
                    frequency_hz=frequency_hz, training_alignment=training_alignment,
                )
                from hc_data_platform.capture_schemes.quality import from_snapshot

                quality_profile = from_snapshot(frozen, modality_keys, frequency_hz, training_alignment=training_alignment)
                connection.commit()
        finally:
            connection.close()

        schemas = self._package_schemas or self._catalog
        if not recording_quality and self._package_schemas is not None and frozen is not None:
            snapshot = schemas.resolve_capture_schema(snapshot)
        if not recording_quality:
            schemas.register_schema(snapshot)
        source_sha256 = canonical_hash(
            {
                "pipeline": "continuous-episode-package/3"
                if self._package_schemas is not None
                else "continuous-recording-episode/v1",
                "recording_id": recording_id,
                "episode_id": episode_id,
                **({"training_alignment": training_alignment} if training_alignment in PHYSICAL_REPLAY_VERSIONS else {}),
                "start_offset_ns": processing.start_offset_ns,
                "end_offset_ns": processing.end_offset_ns,
                "config": configuration.model_dump(mode="json"),
                "assets": [
                    {
                        "asset_id": str(asset.asset_id),
                        "role": asset.manifest.role.value,
                        "sha256": asset.manifest.sha256,
                    }
                    for asset in raw_assets
                ],
            }
        )
        camera_keys = tuple(camera.modality_key for camera in configuration.cameras)
        config_by_camera = {camera.camera_id: camera for camera in configuration.cameras}
        assets = tuple(
            ContinuousEpisodeAssetV1(
                asset_id=str(asset.asset_id),
                relative_path=asset.manifest.path,
                role=asset.manifest.role,
                camera_id=asset.manifest.camera_id,
                modality_key=(
                    None
                    if asset.manifest.camera_id is None
                    else config_by_camera[asset.manifest.camera_id].modality_key
                ),
                media_type=asset.manifest.media_type,
                object_key=asset.object_key,
                size_bytes=asset.manifest.size,
                content_sha256=asset.manifest.sha256,
            )
            for asset in raw_assets
        )
        expected_version = (
            None
            if recording_quality or self._package_schemas is not None
            else self._reserve_dataset_version(
                organization_id=organization_id,
                project_id=project_id,
                region_code=region_code,
                recording_id=recording_id,
                episode_id=episode_id,
                workflow_id=processing.workflow_id or "",
                dataset_id=dataset_id,
            )
        )
        projection = ContinuousEpisodeProjectionSourceV1(
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            recording_id=recording_id,
            recording_upload_id=str(recording.recording_upload_id),
            episode_id=episode_id,
            rollout_id=f"{recording_id}:{episode_id}",
            data_package_id=recording.data_package_id,
            collection_task_id=recording.collection_task_id,
            robot_id=recording.robot_id,
            source_sha256=source_sha256,
            manifest_fingerprint=recording.manifest_fingerprint,
            source_size_bytes=sum(asset.manifest.size for asset in raw_assets),
            started_at=_absolute_time(recording.capture_started_at, processing.start_offset_ns),
            ended_at=_absolute_time(recording.capture_started_at, processing.end_offset_ns),
            camera_modality_keys=camera_keys,
        )
        return ContinuousEpisodeWorkflowInput(
            projection=projection,
            dataset_id=dataset_id,
            schema_snapshot_id=snapshot.schema_snapshot_id,
            recording_config=configuration,
            capture_snapshot=frozen,
            task_labels=task_labels,
            capture_validation={
                **({"training_alignment": training_alignment} if training_alignment else {}),
                "presence": {
                    name: name in feature_names(sorted(modality_keys)).values()
                    for name in frozen["output"]["features"]
                }
            },
            assets=assets,
            quality_profile=quality_profile,
            alignment_profile=AlignmentProfileV1(
                profile_id=f"continuous:{snapshot.schema_snapshot_id}",
                converter_version=(resume_converter or (ALIGNED_ACTION_VERSION if training_alignment not in PHYSICAL_REPLAY_VERSIONS and left_action_axes(frozen)
                                                        else "continuous-episode-package/6"))
                if self._package_schemas is not None
                else "continuous-mp4-sensor/1",
                frequency_hz=frequency_hz,
                required_modalities=modality_keys,
                stream_strategies={key: _strategy_for(key, configuration) for key in modality_keys},
            ),
            start_offset_ns=processing.start_offset_ns,
            end_offset_ns=processing.end_offset_ns,
            expected_dataset_version=expected_version,
            storage_format=(
                "lerobot_v3" if recording_quality or self._package_schemas is not None else "lance"
            ),
            media_task_queue=self._media_task_queue,
        )

    def _reserve_dataset_version(
        self,
        *,
        organization_id: str,
        project_id: str,
        region_code: str,
        recording_id: str,
        episode_id: str,
        workflow_id: str,
        dataset_id: str,
    ) -> int:
        if not workflow_id:
            raise _blocked("the continuous Episode workflow identity is missing")
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (":".join((organization_id, project_id, region_code, dataset_id)),),
                )
                cursor.execute(
                    """
                    SELECT dataset_id, dataset_version, reservation_status, workflow_id
                      FROM ingest.recording_episode_dataset_version_reservations
                     WHERE organization_id = %s AND project_id = %s AND region_code = %s
                       AND recording_id = %s AND episode_id = %s
                     FOR UPDATE
                    """,
                    (
                        organization_id,
                        project_id,
                        region_code,
                        recording_id,
                        episode_id,
                    ),
                )
                existing = cursor.fetchone()
                if existing is not None and str(existing[2]) in {"RESERVED", "COMMITTED"}:
                    if str(existing[0]) != dataset_id or str(existing[3]) != workflow_id:
                        raise _blocked("the continuous Episode version reservation changed lineage")
                    connection.commit()
                    return int(existing[1])
                cursor.execute(
                    """
                    SELECT workflow_id
                      FROM ingest.recording_episode_dataset_version_reservations
                     WHERE organization_id = %s AND project_id = %s AND region_code = %s
                       AND dataset_id = %s AND reservation_status = 'RESERVED'
                     FOR UPDATE
                    """,
                    (organization_id, project_id, region_code, dataset_id),
                )
                busy = cursor.fetchone()
                if busy is not None:
                    raise _blocked("another continuous Episode owns the next Dataset version")
                current = self._catalog.current_version(dataset_id, project_id=project_id)
                dataset_version = 1 if current is None else current.version + 1
                now = datetime.now(timezone.utc)
                if existing is None:
                    cursor.execute(
                        """
                        INSERT INTO ingest.recording_episode_dataset_version_reservations (
                            organization_id, project_id, region_code, recording_id, episode_id,
                            workflow_id, dataset_id, dataset_version, reservation_status,
                            created_at, updated_at
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'RESERVED', %s, %s)
                        """,
                        (
                            organization_id,
                            project_id,
                            region_code,
                            recording_id,
                            episode_id,
                            workflow_id,
                            dataset_id,
                            dataset_version,
                            now,
                            now,
                        ),
                    )
                else:
                    cursor.execute(
                        """
                        UPDATE ingest.recording_episode_dataset_version_reservations
                           SET workflow_id = %s, dataset_id = %s, dataset_version = %s,
                               reservation_status = 'RESERVED', updated_at = %s
                         WHERE organization_id = %s AND project_id = %s AND region_code = %s
                           AND recording_id = %s AND episode_id = %s
                           AND reservation_status = 'RELEASED'
                        """,
                        (
                            workflow_id,
                            dataset_id,
                            dataset_version,
                            now,
                            organization_id,
                            project_id,
                            region_code,
                            recording_id,
                            episode_id,
                        ),
                    )
                    if cursor.rowcount != 1:
                        raise _blocked("the continuous Episode version reservation changed")
            connection.commit()
            return dataset_version
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def _task_dataset(
        cursor: Any,
        *,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
    ) -> str:
        cursor.execute(
            """
            SELECT dataset_id FROM collection_tasks.collection_tasks
             WHERE organization_id = %s AND project_id = %s AND collection_task_id = %s
            """,
            (organization_id, project_id, collection_task_id),
        )
        row = cursor.fetchone()
        if row is None:
            raise _blocked("the recording collection task has no Dataset")
        dataset_id = str(row[0])
        try:
            _DATASET_ID.validate_python(dataset_id)
        except ValidationError as exc:
            raise _blocked("the recording collection task has an invalid Dataset") from exc
        return dataset_id



class ContinuousEpisodeProcessingService:
    def __init__(
        self,
        *,
        connection_factory: Callable[[], Any],
        repository: ContinuousRecordingRepository,
        storage: ObjectStoragePort,
        decoder: DecoderProbe,
        quality: QualityEvaluationPort,
        alignment: AlignmentPort,
        fragment_writers: FragmentWriterFactoryPort,
        staging: ArtifactWorkspace,
        staging_ttl: timedelta,
        catalog_fragments: CatalogFragmentAdapterPort,
        catalog: LanceCatalogPort,
        media_repository: AlignedMediaRepositoryPort,
        dataset_projection: ContinuousDatasetProjectionPort,
        ffmpeg_binary: str = "ffmpeg",
        ffprobe_binary: str = "ffprobe",
        process_timeout_seconds: float = 3_600,
        episode_packages: Any = None,
        robot_scenes: Any = None,
    ) -> None:
        self._connection_factory = connection_factory
        self._repository = repository
        self._storage = storage
        self._decoder = decoder
        self._quality = quality
        self._alignment = alignment
        self._fragment_writers = fragment_writers
        self._staging = staging
        self._staging_ttl = staging_ttl
        self._catalog_fragments = catalog_fragments
        self._catalog = catalog
        self._media_repository = media_repository
        self._dataset_projection = dataset_projection
        self._ffmpeg = ffmpeg_binary
        self._ffprobe = ffprobe_binary
        self._timeout = process_timeout_seconds
        self._episode_packages = episode_packages
        self._robot_scenes = robot_scenes

    def update_state(
        self, request: ContinuousEpisodeStateActivityInput
    ) -> ContinuousEpisodeStateActivityOutput:
        scope = RecordingScope(
            organization_id=request.organization_id,
            project_id=request.project_id,
            region_code=request.region_code,
        )
        current = self._repository.get_episode_processing(
            scope, request.recording_id, request.episode_id
        )
        if current is None:
            raise ContinuousEpisodeProcessingError("continuous Episode ledger is missing")
        if (
            request.expected_workflow_id is not None
            and request.expected_workflow_id != current.workflow_id
        ) or (request.expected_workflow_id is None and ":retry:" in (current.workflow_id or "")):
            raise ContinuousEpisodeProcessingError("stale Episode processing attempt")
        updates = {
            "status": request.new_status,
            "qc_report_id": request.qc_report_id or current.qc_report_id,
            "alignment_attempt_id": request.alignment_attempt_id or current.alignment_attempt_id,
            "dataset_id": request.dataset_id,
            "dataset_episode_id": request.dataset_episode_id,
            "dataset_version": request.dataset_version,
            "lance_version": request.lance_version,
            "data_ref": request.data_ref,
            "collection_version_id": request.collection_version_id,
            "annotation_task_id": request.annotation_task_id,
            "aligned_media_camera_count": request.aligned_media_camera_count,
            "failure_code": request.failure_code,
            "failure_stage": request.failure_stage,
            "updated_at": datetime.now(timezone.utc),
        }
        desired = type(current).model_validate({**current.model_dump(), **updates})
        if current.status is request.new_status:
            comparable = desired.model_copy(update={"updated_at": current.updated_at})
            if comparable != current:
                raise ContinuousEpisodeProcessingError(
                    "idempotent Episode state replay disagrees with persisted evidence"
                )
            self._settle_version_reservation(current)
            return ContinuousEpisodeStateActivityOutput(episode=current)
        if current.status is not request.expected_status:
            raise ContinuousEpisodeProcessingError(
                f"Episode state is {current.status.value}, expected {request.expected_status.value}"
            )
        try:
            persisted = self._repository.save_episode_processing(
                desired, expected_status=request.expected_status
            )
        except ProblemException as exc:
            if exc.problem.code != "EPISODE_PROCESSING_STATUS_CONFLICT":
                raise
            persisted = self._repository.get_episode_processing(
                scope, request.recording_id, request.episode_id
            )
            if (
                persisted is None
                or desired.model_copy(update={"updated_at": persisted.updated_at}) != persisted
            ):
                raise
        self._settle_version_reservation(persisted)
        return ContinuousEpisodeStateActivityOutput(episode=persisted)

    @episode_stage("QUALITY_SCAN", lambda self, request, **_: dataset_episode_id(request.projection.rollout_id))
    def inspect_quality(self, request: ContinuousEpisodeWorkflowInput, *, recording_quality=False):
        findings: set[str] = set()
        sensor_count = 0
        capture_quality = None
        warning_codes = set()
        preserved_clock = (
            request.storage_format == "lerobot_v3"
            and bool(request.recording_config.cameras)
            and request.recording_config.recorder_version
            in {"native-mcap-recording/3", "native-mcap-recording/4"}
        )
        raw_timing = raw_evidence = None
        with ExitStack() as contexts:
            extra = ("source/frames.jsonl",) if preserved_clock else ()
            assets = {asset.relative_path: asset for asset in request.assets}
            localized = contexts.enter_context(self._localized_assets(
                request, roles={RecordingAssetRole.RAW_VIDEO, RecordingAssetRole.SENSOR_DATA,
                                RecordingAssetRole.RECORDING_CONFIG},
                extra_paths=extra + (("mcap-provenance.json",) if request.capture_snapshot else ())))
            if request.capture_snapshot and "mcap-provenance.json" in assets:
                provenance = json.loads(localized[assets["mcap-provenance.json"].asset_id].read_bytes())
                if provenance.get("motion_capture"):
                    from hc_data_platform.lerobot_imports.mcap_original import ORIGINAL_PATH
                    from .motion_source_timing import RawTaskTiming
                    original = assets[ORIGINAL_PATH]
                    if original.content_sha256 != provenance["motion_capture"]["raw_sha256"]:
                        raise ValueError("MCAP_MOTION_SOURCE_HASH_MISMATCH")
                    originals = contexts.enter_context(self._localized_assets(
                        request, roles=set(), extra_paths=(ORIGINAL_PATH,)))
                    origin = provenance["source_origin_ns"]
                    bounds = (None, None) if recording_quality else (
                        origin + request.start_offset_ns, origin + request.end_offset_ns)
                    raw_timing = RawTaskTiming(originals[original.asset_id], request.capture_snapshot, *bounds, numeric=True)
                    raw_evidence = raw_timing.report()
                    raw_evidence["source_sha256"] = original.content_sha256
                    raw_evidence["max_published_change_by_axis"] = raw_timing.largest_action_jumps
                    if raw_evidence["axis_issues"]:
                        findings.add("HC_TASK_RAW_JOINT_COVERAGE")
                    # The generic vector comparator only sees adjacent messages.
                    # Interleaved hands can separate consecutive writes on one axis.
                    enabled = request.quality_profile.enabled_codes
                    if enabled is None or "QC_ACTION_JUMP" in enabled:
                        peak = max(raw_timing.largest_action_jumps.values(), default=0.)
                        limits = request.quality_profile.action
                        if limits.maximum_jump_reject is not None and peak > limits.maximum_jump_reject:
                            findings.add("QC_ACTION_JUMP")
                        elif limits.maximum_jump_risk is not None and peak > limits.maximum_jump_risk:
                            warning_codes.add("QC_ACTION_JUMP")
            preserved = None
            if preserved_clock:
                from .package import preserved_frames

                trace_paths = {
                    a.relative_path: localized[a.asset_id]
                    for a in request.assets if a.relative_path == "source/frames.jsonl"
                }
                try:
                    preserved = preserved_frames(request, trace_paths)
                except (KeyError, ValueError, TypeError):
                    findings.add("VIDEO_EPISODE_WINDOW_MISSING")
                    preserved = []

            config_asset = _only_role(request.assets, RecordingAssetRole.RECORDING_CONFIG)
            try:
                raw_config = json.loads(localized[config_asset.asset_id].read_bytes())
                persisted_config = RecordingConfigurationV1.model_validate(raw_config)
            except (OSError, KeyError, UnicodeDecodeError, ValueError, TypeError, ValidationError):
                persisted_config = None
                findings.add("RECORDING_CONFIG_INVALID")
            if persisted_config != request.recording_config:
                findings.add("RECORDING_CONFIG_MISMATCH")
            if any(
                camera.clock_domain != request.recording_config.primary_clock_domain
                for camera in request.recording_config.cameras
            ) or any(
                sensor.clock_domain != request.recording_config.primary_clock_domain
                for sensor in request.recording_config.sensors
            ):
                findings.add("CLOCK_DOMAIN_MISMATCH")

            if (
                request.recording_config.recorder_version
                in {"openarm-session/v2", "native-mcap-recording/1", "native-mcap-recording/2", "native-mcap-recording/3", "native-mcap-recording/4"}
                and request.storage_format == "lerobot_v3"
            ):
                from .capture_quality import summarize
                from .action_labels import window_config

                capture_quality = summarize(
                    [
                        localized[a.asset_id]
                        for a in _assets_for_role(request.assets, RecordingAssetRole.SENSOR_DATA)
                    ],
                    request.start_offset_ns,
                    request.end_offset_ns,
                    request.quality_profile,
                    output=(request.capture_snapshot or {}).get("output"),
                    check_action_gaps=request.recording_config.recorder_version.startswith("native-mcap-recording/"),
                    label_config=window_config(request.capture_snapshot, request.capture_validation),
                )
                findings.update(capture_quality["reject_codes"])
                warning_codes.update(capture_quality["warning_codes"])

            config_by_camera = {
                camera.camera_id: camera for camera in request.recording_config.cameras
            }
            sensor_counter = [0]

            def quality_observations() -> Iterator[QualityStreamObservationV1]:
                for asset in _assets_for_role(request.assets, RecordingAssetRole.SENSOR_DATA):
                    observations = self._sensor_quality_observations(
                        localized[asset.asset_id],
                        request,
                        findings=findings,
                        counter=sensor_counter,
                        tolerate_declared_gaps=capture_quality is not None,
                    )
                    for observation in observations:
                        if raw_timing and observation.topic in (request.quality_profile.joint_topic,
                                                                request.quality_profile.action.topic):
                            continue
                        yield observation
                if raw_timing:
                    yield from raw_timing.observations(request.quality_profile,
                        _datetime_ns(request.projection.started_at), _datetime_ns(request.projection.ended_at))
                video_assets = _assets_for_role(request.assets, RecordingAssetRole.RAW_VIDEO)
                if len(video_assets) <= 1:
                    for asset in video_assets:
                        camera = config_by_camera.get(asset.camera_id or "")
                        if camera is None:
                            findings.add("VIDEO_CAMERA_MISSING_FROM_CONFIG")
                            continue
                        yield from self._video_quality_observations(
                            localized[asset.asset_id],
                            request=request,
                            camera=camera,
                            findings=findings,
                            preserved=preserved,
                        )
                else:
                    def _inspect_asset(asset, camera):
                        local_findings: set[str] = set()
                        obs = list(
                            self._video_quality_observations(
                                localized[asset.asset_id],
                                request=request,
                                camera=camera,
                                findings=local_findings,
                                preserved=preserved,
                            )
                        )
                        return obs, local_findings

                    tasks = []
                    with ThreadPoolExecutor(
                        max_workers=min(6, len(video_assets)),
                        thread_name_prefix="qc-video",
                    ) as pool:
                        for asset in video_assets:
                            camera = config_by_camera.get(asset.camera_id or "")
                            if camera is None:
                                tasks.append((None, None))
                            else:
                                tasks.append((camera, pool.submit(copy_context().run, _inspect_asset, asset, camera)))
                        for camera, future in tasks:
                            if camera is None:
                                findings.add("VIDEO_CAMERA_MISSING_FROM_CONFIG")
                                continue
                            obs, local_findings = future.result()
                            findings.update(local_findings)
                            yield from obs

            if raw_timing:
                joints, actions = raw_timing.numeric(_datetime_ns(request.projection.started_at),
                                                    _datetime_ns(request.projection.ended_at))
            else:
                joints, actions = self._openarm_numeric_quality(request, localized, findings, capture_quality)
            from .capture_quality import alignment_offsets

            measured_offsets = alignment_offsets(
                [localized[a.asset_id] for a in _assets_for_role(request.assets, RecordingAssetRole.SENSOR_DATA)],
                request.start_offset_ns, request.end_offset_ns,
                label_config=window_config(request.capture_snapshot, request.capture_validation),
            ) if capture_quality is not None else {}
            if raw_timing:
                measured_offsets = raw_timing.offsets
            quality_data = QualityInputV1(
                rollout_id=request.projection.rollout_id,
                source_sha256=request.projection.source_sha256,
                start_ns=_datetime_ns(request.projection.started_at),
                end_ns=_datetime_ns(request.projection.ended_at),
                topic_timestamps_ns={},
                image_checks_applicable=request.recording_config.collection_mode != "JOINT_ONLY",
                joints=joints,
                actions=actions,
                modality_offsets_ns=measured_offsets,
                complete_step_ratio=capture_quality["valid_ratio"] if capture_quality else 1.0,
            )
            rule_evidence = None
            if request.storage_format == "lerobot_v3":
                evaluation = self._quality.evaluate_with_evidence(
                    quality_data, request.quality_profile, observations=quality_observations()
                )
                report, rule_evidence = evaluation.report, evaluation.evidence
                if not recording_quality:
                    if self._episode_packages is None:
                        raise ContinuousEpisodeProcessingError(
                            "Episode package service is required"
                        )
                    self._episode_packages.quality_evidence.put(evaluation)
            else:
                report = self._quality.evaluate_stream(
                    quality_data, quality_observations(), request.quality_profile
                )
            sensor_count = sensor_counter[0]
            if report.status is QualityStatus.REJECT:
                findings.add(f"QUALITY_{report.status.value}")
            elif report.status is not QualityStatus.PASS:
                warning_codes.add(f"QUALITY_{report.status.value}")

        status = "PASS" if not findings else "REJECT"
        report_document = {
            "schema_version": (
                "continuous-recording-qc/v1" if recording_quality else "continuous-episode-qc/v1"
            ),
            "recording_id": request.projection.recording_id,
            "episode_id": request.projection.episode_id,
            "rollout_id": request.projection.rollout_id,
            "source_sha256": request.projection.source_sha256,
            "status": status,
            "finding_codes": sorted(findings),
            "video_count": len(_assets_for_role(request.assets, RecordingAssetRole.RAW_VIDEO)),
            "sensor_message_count": sensor_count,
            "warning_codes": sorted(warning_codes),
            **({"capture_quality": capture_quality} if capture_quality is not None else {}),
            **({"raw_task_sources": raw_evidence, "sensor_message_count_scope": "derived recording channels"}
               if raw_evidence is not None else {}),
            "quality_report": report.model_dump(mode="json"),
            **({"rule_evidence": rule_evidence.model_dump(mode="json")} if rule_evidence else {}),
        }
        if recording_quality and rule_evidence is not None and status == "PASS":
            report_document["scan_fingerprint"] = scan_fingerprint(request)
        return report_document

    def _reuse_recording_quality(self, request):
        if self._episode_packages is None:
            return None
        document = matching_recording_report(request, self._connection_factory)
        if document is None:
            return None
        source = request.projection
        previous = QcEvaluation.model_validate(
            {
                "report": document["quality_report"],
                "evidence": document["rule_evidence"],
            }
        )
        evaluation = self._quality.reuse_evaluation(
            previous,
            rollout_id=source.rollout_id,
            source_sha256=source.source_sha256,
            profile=request.quality_profile,
        )
        if evaluation is None:
            return None
        self._episode_packages.quality_evidence.put(evaluation)
        log_event(logging.getLogger(__name__), logging.INFO, "QUALITY.RECORDING_REPORT_REUSED")
        return {
            **{key: value for key, value in document.items() if key != "scan_fingerprint"},
            "schema_version": "continuous-episode-qc/v1",
            "episode_id": source.episode_id,
            "rollout_id": source.rollout_id,
            "source_sha256": source.source_sha256,
            "quality_report": evaluation.report.model_dump(mode="json"),
            "rule_evidence": evaluation.evidence.model_dump(mode="json"),
        }

    @episode_stage("EPISODE_QC", lambda self, request, **_: dataset_episode_id(request.projection.rollout_id))
    def qc(self, request: ContinuousEpisodeWorkflowInput) -> ContinuousEpisodeQcActivityOutput:
        report_document = self._reuse_recording_quality(request) or self.inspect_quality(request)
        status = report_document["status"]
        report_sha = canonical_hash(report_document)
        report_id = f"crqc_{report_sha[:32]}"
        self._put_qc_report(request, report_id, report_sha, status, report_document)
        return ContinuousEpisodeQcActivityOutput(
            report_id=report_id,
            status=status,
            finding_codes=tuple(report_document["finding_codes"]),
            inspected_video_count=len(
                _assets_for_role(request.assets, RecordingAssetRole.RAW_VIDEO)
            ),
            inspected_sensor_message_count=report_document["sensor_message_count"],
        )

    @episode_stage("ALIGN", lambda self, request, **_: dataset_episode_id(request.projection.rollout_id))
    def align(
        self, request: ContinuousEpisodeWorkflowInput
    ) -> ContinuousEpisodeAlignmentActivityOutput:
        if request.storage_format == "lerobot_v3":
            from .package import recording_files

            with recording_files(request, self._connection_factory, self._storage) as source:
                return self._align(request, package_source=source)
        return self._align(request)

    def _align(self, request, *, package_source=None):
        preserved = None
        start_ns = _datetime_ns(request.projection.started_at)
        end_ns = _datetime_ns(request.projection.ended_at)
        if package_source is not None:
            from .package import preserved_frames, source_context, timeline

            upload, paths = package_source
            origin, _, _ = source_context(request, upload, paths)
            start_ns, duration_ns = timeline(request, origin)
            end_ns = start_ns + duration_ns
            preserved = preserved_frames(request, paths)
        shift_ns = start_ns - _datetime_ns(request.projection.started_at)
        if request.recording_config.recorder_version in {
            "openarm-session/v2",
            "native-mcap-recording/1",
            "native-mcap-recording/2",
        }:
            from .openarm_grid import frame_at, frame_time

            end_ns = start_ns + frame_time(
                frame_at(request.end_offset_ns, request.alignment_profile.frequency_hz)
                - frame_at(request.start_offset_ns, request.alignment_profile.frequency_hz),
                request.alignment_profile.frequency_hz,
            )
        stream_kinds = {
            camera.modality_key: ModalityKind.IMAGE for camera in request.recording_config.cameras
        }
        stream_kinds.update(
            {
                sensor.topic: _sensor_kind(sensor.topic)
                for sensor in request.recording_config.sensors
            }
        )
        if request.capture_snapshot and request.capture_snapshot["effective_adapter"].get(
            "configuration", {}
        ).get("semantic_output"):
            stream_kinds = {
                key: value
                for key, value in stream_kinds.items()
                if key in request.alignment_profile.required_modalities
            }
        attempt_id = f"continuous-{request.projection.source_sha256[:24]}"
        data = AlignmentInputV1(
            rollout_id=request.projection.rollout_id,
            source_sha256=request.projection.source_sha256,
            attempt_id=attempt_id,
            start_ns=start_ns,
            end_ns=end_ns,
            streams={
                name: ModalityStreamV1(kind=kind, samples=())
                for name, kind in sorted(stream_kinds.items())
            },
        )
        alignment_request = AlignmentActivityInput(
            organization_id=request.projection.organization_id,
            project_id=request.projection.project_id,
            region_code=request.projection.region_code,
            dataset_id=request.dataset_id,
            schema_snapshot_id=request.schema_snapshot_id,
            data=data,
            profile=request.alignment_profile,
            storage_format=request.storage_format,
        )
        sensor_assets = _assets_for_role(request.assets, RecordingAssetRole.SENSOR_DATA)
        sensor_files = (
            nullcontext({item.asset_id: paths[item.relative_path] for item in sensor_assets})
            if package_source is not None
            else self._localized_assets(request, roles={RecordingAssetRole.SENSOR_DATA})
        )
        with sensor_files as localized:
            iterators: list[Iterator[tuple[int, str, TimedSampleV1]]] = [
                self._sensor_alignment_samples(localized[item.asset_id], request, shift_ns=shift_ns)
                for item in sensor_assets
            ]
            iterators.extend(
                self._camera_alignment_samples(request, camera, shift_ns=shift_ns, preserved=preserved)
                for camera in request.recording_config.cameras
            )
            merged = heapq.merge(*iterators, key=lambda item: (item[0], item[1]))
            writer = self._fragment_writers.create(alignment_request)
            manifest = self._alignment.align_stream_to_writer(
                rollout_id=data.rollout_id,
                source_sha256=data.source_sha256,
                attempt_id=data.attempt_id,
                start_ns=data.start_ns,
                end_ns=data.end_ns,
                stream_kinds=stream_kinds,
                samples=((topic, sample) for _timestamp, topic, sample in merged),
                profile=request.alignment_profile,
                writer=writer,
                drop_invalid=package_source is None,
                **({"row_transform": aligned_left_action(request.capture_snapshot, stream_kinds)}
                   if request.alignment_profile.converter_version == ALIGNED_ACTION_VERSION
                   and (request.capture_validation or {}).get("training_alignment") not in PHYSICAL_REPLAY_VERSIONS else {}),
                **({"target_timestamps": (origin + stamp for _, stamp in preserved)} if preserved else {}),
            )
        staging = self._publish_staging(request, manifest)
        if package_source is not None:
            from .package import freeze_plan

            connection = self._connection_factory()
            try:
                with connection.cursor() as cursor:
                    cursor.execute(
                        """SELECT q.report_document,q.report_sha256
                        FROM ingest.recording_episode_qc_reports q
                        JOIN ingest.recording_episode_processing p USING
                            (organization_id,project_id,region_code,recording_id,episode_id)
                        WHERE p.organization_id=%s AND p.project_id=%s AND p.region_code=%s
                          AND p.recording_id=%s AND p.episode_id=%s AND p.qc_report_id=q.report_id
                          AND q.status='PASS'""",
                        (
                            request.projection.organization_id,
                            request.projection.project_id,
                            request.projection.region_code,
                            request.projection.recording_id,
                            request.projection.episode_id,
                        ),
                    )
                    row = cursor.fetchone()
                    if (
                        row is None
                        or canonical_hash(row[0]) != row[1]
                        or row[0]["source_sha256"] != request.projection.source_sha256
                    ):
                        raise ContinuousEpisodeProcessingError(
                            "recording package lacks exact QC evidence"
                        )
                    quality = row[0]
            finally:
                connection.close()
            plan = freeze_plan(
                request,
                alignment_request,
                manifest,
                staging,
                upload,
                paths,
                quality,
                schemas=self._episode_packages.schemas,
            )
            if self._robot_scenes is None:
                raise RuntimeError("robot scene snapshot port is not configured")
            plan = self._robot_scenes.freeze_package(plan)
            return ContinuousEpisodeAlignmentActivityOutput(
                alignment=alignment_request,
                staged_manifest=manifest,
                alignment_staging=staging,
                package_plan=plan,
            )
        current = self._catalog.current_version(
            request.dataset_id, project_id=request.projection.project_id
        )
        expected = 1 if current is None else current.version + 1
        if expected != request.expected_dataset_version:
            raise ContinuousEpisodeVersionConflict(
                "reserved Dataset version changed before continuous Episode alignment"
            )
        return ContinuousEpisodeAlignmentActivityOutput(
            alignment=alignment_request,
            staged_manifest=manifest,
            alignment_staging=staging,
            expected_dataset_version=expected,
        )

    @episode_stage("COMMIT_BUNDLE", lambda self, *, workflow_input, **_: dataset_episode_id(workflow_input.projection.rollout_id))
    def commit_bundle(
        self,
        *,
        workflow_input: ContinuousEpisodeWorkflowInput,
        alignment: AlignmentActivityInput,
        staged_manifest: Any,
        alignment_staging: AlignmentStagingArtifactV1,
        expected_dataset_version: int | None,
        expected_camera_ids: Sequence[str],
        media_artifacts: Sequence[AlignedMediaArtifactV1],
        package_plan: Any = None,
    ) -> AlignedBundleCommitActivityOutput:
        if workflow_input.storage_format == "lerobot_v3":
            if (
                package_plan is None
                or expected_dataset_version is not None
                or media_artifacts
                or set(expected_camera_ids) != set(package_plan.feature_mapping)
            ):
                raise ContinuousEpisodeProcessingError(
                    "recording package commit requires its frozen plan"
                )
            return self._commit_package(
                workflow_input, alignment, staged_manifest, alignment_staging, package_plan
            )
        source = workflow_input.projection
        if (
            expected_dataset_version != workflow_input.expected_dataset_version
            or staged_manifest.row_count != alignment_staging.row_count
            or set(expected_camera_ids) != {item.camera_id for item in media_artifacts}
            or len(expected_camera_ids) != len(media_artifacts)
            or any(
                item.status is not AlignedMediaArtifactStatus.READY
                or item.dataset_id != workflow_input.dataset_id
                or item.rollout_id != source.rollout_id
                or item.dataset_version != expected_dataset_version
                or item.frame_count != staged_manifest.row_count
                or item.alignment_version != alignment_staging.alignment_version
                for item in media_artifacts
            )
        ):
            raise ContinuousEpisodeProcessingError(
                "continuous Episode aligned-media bundle is incomplete"
            )
        current = self._catalog.current_version(
            workflow_input.dataset_id, project_id=source.project_id
        )
        next_version = 1 if current is None else current.version + 1
        recovering = (
            current is not None
            and current.version >= expected_dataset_version
            and source.rollout_id in current.committed_rollouts
        )
        if next_version != expected_dataset_version and not recovering:
            raise ContinuousEpisodeVersionConflict(
                "reserved Dataset version changed before continuous Episode commit"
            )
        scope = AlignedMediaScopeV1(
            organization_id=source.organization_id,
            project_id=source.project_id,
            region_code=source.region_code,
        )
        artifact_ids = tuple(item.artifact_id for item in media_artifacts)
        now = datetime.now(timezone.utc)
        self._media_repository.begin_dataset_commit(
            scope=scope,
            artifact_ids=artifact_ids,
            lease_expires_at=now + timedelta(hours=6),
            now=now,
        )
        if recovering:
            # The immutable Lance receipt survives a lost downstream receipt,
            # later appends, and staging cleanup. Verify it before replaying only
            # the missing projection/annotation work.
            version = self._catalog.version_snapshot(
                workflow_input.dataset_id,
                project_id=source.project_id,
                version=expected_dataset_version,
            )
            lineage = self._catalog.lineage(
                workflow_input.dataset_id,
                source.rollout_id,
                project_id=source.project_id,
                version=expected_dataset_version,
            )
            if (
                lineage.source_sha256 != source.source_sha256
                or lineage.converter_version != staged_manifest.converter_version
                or lineage.schema_snapshot_id != workflow_input.schema_snapshot_id
            ):
                raise ContinuousEpisodeProcessingError("committed Episode lineage changed")
            row_count = 0
            for begin in range(0, staged_manifest.row_count + 1, 4096):
                rows = self._catalog.read_steps(
                    workflow_input.dataset_id,
                    source.rollout_id,
                    begin,
                    min(begin + 4096, staged_manifest.row_count + 1),
                    project_id=source.project_id,
                    version=expected_dataset_version,
                ).steps
                if not all(row.sample_valid for row in rows):
                    raise ContinuousEpisodeProcessingError("committed Episode has invalid rows")
                row_count += len(rows)
            if row_count != staged_manifest.row_count:
                raise ContinuousEpisodeProcessingError("committed Episode rows are incomplete")
            ready = DerivedReadyV1(
                project_id=source.project_id,
                dataset_id=workflow_input.dataset_id,
                rollout_id=source.rollout_id,
                source_sha256=source.source_sha256,
                converter_version=lineage.converter_version,
                dataset_version=version.version,
                lance_version=version.lance_version,
                step_count=row_count,
                content_hash=version.content_hash,
            )
        else:
            with self._staging.local_file(
                alignment_staging.object_key,
                expected_sha256=alignment_staging.content_sha256,
                expected_size=alignment_staging.size_bytes,
            ) as path:
                local_manifest = staged_manifest.model_copy(
                    update={"staging_uri": path.resolve().as_uri()}
                )
                catalog_manifest, steps = self._catalog_fragments.prepare_streaming(
                    alignment, local_manifest, media_artifacts
                )
                version, ready = self._catalog.commit_fragment(
                    catalog_manifest, steps, expected_version=expected_dataset_version
                )
        if version.version != expected_dataset_version:
            raise ContinuousEpisodeProcessingError(
                "Lance committed a version different from canonical media"
            )
        self._media_repository.mark_dataset_committed(
            scope=scope,
            artifact_ids=artifact_ids,
            now=datetime.now(timezone.utc),
        )
        data = alignment.data
        if data is None:
            raise ContinuousEpisodeProcessingError("continuous alignment metadata is missing")
        viewer = self._dataset_projection.project_continuous_episode(
            source=source,
            alignment=data,
            schema_snapshot_id=workflow_input.schema_snapshot_id,
            frequency_hz=workflow_input.alignment_profile.frequency_hz,
            version=version,
            ready=ready,
            media_artifacts=media_artifacts,
        )
        self._mark_version_reservation_committed(workflow_input, dataset_version=version.version)
        return AlignedBundleCommitActivityOutput(
            version=version, derived_ready=ready, viewer_target=viewer
        )

    def _commit_package(self, request, alignment, manifest, staging, plan):
        from .package import prepared_recording_assets, recording_files, recording_steps

        if self._episode_packages is None:
            raise ContinuousEpisodeProcessingError("recording Episode store is not configured")
        plan.validate_recording_bundle(request, alignment, manifest, staging)
        if request.resume_data_version_id and plan.input.data_version_id != request.resume_data_version_id:
            raise ContinuousEpisodeProcessingError("retry plan differs from the committed Episode")

        def project(version, ready):
            viewer = self._dataset_projection.project_continuous_episode(
                source=request.projection,
                alignment=alignment.data,
                schema_snapshot_id=request.schema_snapshot_id,
                frequency_hz=request.alignment_profile.frequency_hz,
                version=version,
                ready=ready,
                media_artifacts=(),
            )
            return AlignedBundleCommitActivityOutput(
                version=version, derived_ready=ready, viewer_target=viewer
            )

        published = self._episode_packages.recover_bundle(plan, project=project)
        if published is None and request.resume_data_version_id:
            raise ContinuousEpisodeProcessingError("the committed Episode for this retry is missing")
        if published is None:
            with (
                recording_files(request, self._connection_factory, self._storage) as (_, paths),
                prepared_recording_assets(request, plan, paths, manifest.attempt_id) as assets,
                self._staging.local_file(
                    staging.object_key,
                    expected_sha256=staging.content_sha256,
                    expected_size=staging.size_bytes,
                ) as arrow,
            ):
                local_manifest = manifest.model_copy(
                    update={"staging_uri": arrow.resolve().as_uri()}
                )
                steps = self._catalog_fragments.read_steps(local_manifest, ())
                published = self._episode_packages.write_and_publish(
                    plan.input,
                    recording_steps(steps, plan, assets),
                    assets,
                    schema=plan.schema_snapshot,
                    metadata=plan.metadata,
                    project=project,
                )
        return published

    def _settle_version_reservation(self, episode: Any) -> None:
        if episode.status not in {
            EpisodeProcessingStatus.QC_FAILED,
            EpisodeProcessingStatus.FAILED,
            EpisodeProcessingStatus.READY,
        }:
            return
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                if episode.status is EpisodeProcessingStatus.READY:
                    if episode.data_ref is not None:
                        # The DB guard verifies exact package, collection, QC,
                        # annotation and previews in the same state transaction.
                        # Package publication never owns a Lance reservation.
                        return
                    cursor.execute(
                        """
                        SELECT reservation_status, dataset_id, dataset_version
                          FROM ingest.recording_episode_dataset_version_reservations
                         WHERE organization_id = %s AND project_id = %s AND region_code = %s
                           AND recording_id = %s AND episode_id = %s
                        """,
                        (
                            episode.scope.organization_id,
                            episode.scope.project_id,
                            episode.scope.region_code,
                            episode.recording_id,
                            episode.episode_id,
                        ),
                    )
                    row = cursor.fetchone()
                    if row is None or (str(row[0]), str(row[1]), int(row[2])) != (
                        "COMMITTED",
                        episode.dataset_id,
                        episode.dataset_version,
                    ):
                        raise ContinuousEpisodeProcessingError(
                            "READY Episode has no committed Dataset version reservation"
                        )
                else:
                    cursor.execute(
                        """
                        UPDATE ingest.recording_episode_dataset_version_reservations
                           SET reservation_status = 'RELEASED', updated_at = %s
                         WHERE organization_id = %s AND project_id = %s AND region_code = %s
                           AND recording_id = %s AND episode_id = %s
                           AND reservation_status = 'RESERVED'
                        """,
                        (
                            datetime.now(timezone.utc),
                            episode.scope.organization_id,
                            episode.scope.project_id,
                            episode.scope.region_code,
                            episode.recording_id,
                            episode.episode_id,
                        ),
                    )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _mark_version_reservation_committed(
        self,
        request: ContinuousEpisodeWorkflowInput,
        *,
        dataset_version: int,
    ) -> None:
        source = request.projection
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE ingest.recording_episode_dataset_version_reservations
                       SET reservation_status = 'COMMITTED', updated_at = %s
                     WHERE organization_id = %s AND project_id = %s AND region_code = %s
                       AND recording_id = %s AND episode_id = %s
                       AND dataset_id = %s AND dataset_version = %s
                       AND reservation_status IN ('RESERVED', 'RELEASED')
                    """,
                    (
                        datetime.now(timezone.utc),
                        source.organization_id,
                        source.project_id,
                        source.region_code,
                        source.recording_id,
                        source.episode_id,
                        request.dataset_id,
                        dataset_version,
                    ),
                )
                if cursor.rowcount != 1:
                    cursor.execute(
                        """
                        SELECT reservation_status
                          FROM ingest.recording_episode_dataset_version_reservations
                         WHERE organization_id = %s AND project_id = %s AND region_code = %s
                           AND recording_id = %s AND episode_id = %s
                           AND dataset_id = %s AND dataset_version = %s
                        """,
                        (
                            source.organization_id,
                            source.project_id,
                            source.region_code,
                            source.recording_id,
                            source.episode_id,
                            request.dataset_id,
                            dataset_version,
                        ),
                    )
                    row = cursor.fetchone()
                    if row is None or str(row[0]) != "COMMITTED":
                        raise ContinuousEpisodeProcessingError(
                            "continuous Episode Dataset version reservation was lost"
                        )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    @contextmanager
    def _localized_assets(
        self,
        request: ContinuousEpisodeWorkflowInput,
        *,
        roles: set[RecordingAssetRole],
        extra_paths: tuple[str, ...] = (),
    ) -> Iterator[dict[str, Path]]:
        selected = tuple(
            item for item in request.assets if item.role in roles or item.relative_path in extra_paths
        )
        with tempfile.TemporaryDirectory(prefix="continuous-episode-") as raw_directory:
            root = Path(raw_directory)
            localized: dict[str, Path] = {}
            from .derived_cache import DerivedCache

            source = request.projection
            derived = DerivedCache(
                self._storage,
                self._connection_factory,
                (source.organization_id, source.project_id, source.region_code),
                root,
            )
            for asset in selected:
                suffix = Path(urlparse(asset.object_key).path).suffix or ".raw"
                localized[asset.asset_id] = derived.localize(
                    asset.object_key,
                    asset.relative_path,
                    asset.size_bytes,
                    asset.content_sha256,
                    root / f"{asset.asset_id}{suffix}",
                )
            yield localized

    def _openarm_numeric_quality(self, request, localized, findings, capture_quality=None):
        """Evaluate the actual recorded vectors as well as MCAP timing and video."""
        from hc_data_platform.quality.models import ActionObservation, JointObservation

        if request.recording_config.recorder_version not in {
            "openarm-session/v2",
            "native-mcap-recording/1",
            "native-mcap-recording/2",
            "native-mcap-recording/3",
            "native-mcap-recording/4",
        }:
            return (), ()
        configured = {s.topic: s for s in request.recording_config.sensors}
        joints, actions = [], []
        layouts = {}
        # The report keeps the sorted list; membership per message needs a set.
        invalid_offsets = (
            frozenset(capture_quality["invalid_offsets_ns"]) if capture_quality else frozenset()
        )
        lower, upper = (
            _datetime_ns(request.projection.started_at),
            _datetime_ns(request.projection.ended_at),
        )
        for asset in _assets_for_role(request.assets, RecordingAssetRole.SENSOR_DATA):
            for count, (_, channel, message) in enumerate(
                _episode_messages(localized[asset.asset_id], request), start=1
            ):
                if count > _MAX_SENSOR_MESSAGES:
                    raise ContinuousEpisodeProcessingError(
                        "sensor MCAP exceeds the bounded message limit"
                    )
                topic = str(channel.topic)
                if topic not in {"/action", "/observation/state"} or topic not in configured:
                    continue
                timestamp = _episode_sensor_timestamp(
                    int(message.log_time), configured[topic].timestamp_mode, request
                )
                if timestamp is None:
                    continue
                if not lower <= timestamp < upper:
                    continue
                try:
                    body = json.loads(message.data)
                    names, units, values = body["names"], body["units"], body["values"]
                    declaration = ((getattr(request, "capture_snapshot", None) or {}).get("output", {})
                                   .get("features", {}).get("action" if topic == "/action" else "observation.state", {}))
                    required_axes = declaration.get("required_axes")
                    axis_valid = body.get("validity")
                    optional_gaps = (
                        required_axes is not None and isinstance(axis_valid, list) and isinstance(values, list)
                        and len(values) == len(names) == len(axis_valid)
                        and any(v is None for v in values)
                        and all(v is None and name not in required_axes and valid is False
                                or type(v) in (int, float) and math.isfinite(v)
                                for name, v, valid in zip(names, values, axis_valid, strict=True))
                    )
                    masked_missing = bool(
                        capture_quality
                        and int(message.log_time) in invalid_offsets
                        and isinstance(values, list)
                        and any(v is None for v in values)
                        and all(
                            v is None or (type(v) in (int, float) and math.isfinite(v))
                            for v in values
                        )
                    )
                    if (
                        not isinstance(values, list)
                        or not 1 <= len(values) <= 256
                        or len(names) != len(values)
                        or len(units) != len(values)
                        or len(set(names)) != len(names)
                        or any(not isinstance(n, str) or not n for n in names + units)
                        or (
                            not masked_missing and not optional_gaps
                            and any(
                                type(v) not in (int, float) or not math.isfinite(v) for v in values
                            )
                        )
                    ):
                        raise ValueError("invalid vector layout")
                    layout = (tuple(names), tuple(units))
                    if layouts.setdefault(topic, layout) != layout:
                        raise ValueError("vector layout changed")
                    if masked_missing:
                        continue
                    if topic == "/action":
                        actions.append(
                            # The action QC delta excludes every masked axis on either side.
                            ActionObservation(timestamp_ns=timestamp, values=tuple(0.0 if v is None else v for v in values),
                                              validity=axis_valid)
                        )
                    else:
                        joints.append(
                            JointObservation(
                                timestamp_ns=timestamp,
                                positions={name: v for name, v in zip(names, values, strict=True) if v is not None},
                            )
                        )
                except (ValueError, TypeError, KeyError, AttributeError):
                    findings.add("OPENARM_CAPTURE_VECTOR_INVALID")
        if getattr(request, "capture_snapshot", None):
            expected = request.capture_snapshot["output"]["features"]
            for topic, name in (("/observation/state", "observation.state"), ("/action", "action")):
                declaration = expected.get(name)
                if declaration and layouts.get(topic) != (
                    tuple(declaration["names"]),
                    tuple(declaration["units"]),
                ):
                    findings.add("CAPTURE_STRUCTURE_MISMATCH")
        elif layouts.get("/action") != layouts.get("/observation/state"):
            findings.add("OPENARM_CAPTURE_VECTOR_LAYOUT_MISMATCH")
        if not joints or not actions:
            findings.add("OPENARM_CAPTURE_VECTOR_LAYOUT_MISMATCH")
        return tuple(joints), tuple(actions)

    def _sensor_quality_observations(
        self,
        path: Path,
        request: ContinuousEpisodeWorkflowInput,
        *,
        findings: set[str],
        counter: list[int],
        tolerate_declared_gaps: bool = False,
    ) -> Iterator[QualityStreamObservationV1]:
        configured = {sensor.topic: sensor for sensor in request.recording_config.sensors}
        seen: set[str] = set()
        try:
            for count, (schema, channel, message) in enumerate(_episode_messages(path, request), start=1):
                if count > _MAX_SENSOR_MESSAGES:
                    raise ContinuousEpisodeProcessingError(
                        "sensor MCAP exceeds the bounded message limit"
                    )
                topic = str(channel.topic)
                if topic not in configured:
                    findings.add("SENSOR_TOPIC_INVENTORY_MISMATCH")
                    continue
                seen.add(topic)
                if _looks_like_jpeg_message(channel, message.data):
                    findings.add("SENSOR_MCAP_CONTAINS_JPEG")
                if schema is None or not self._decoder.supports(
                    channel.message_encoding, schema.encoding
                ):
                    findings.add("SENSOR_DECODER_UNAVAILABLE")
                else:
                    try:
                        self._decoder.probe(
                            message_encoding=channel.message_encoding,
                            schema_encoding=schema.encoding,
                            schema_name=schema.name,
                            schema_data=schema.data,
                            message_data=message.data,
                        )
                    except Exception:
                        findings.add("SENSOR_DECODE_FAILED")
                timestamp = _episode_sensor_timestamp(
                    int(message.log_time), configured[topic].timestamp_mode, request
                )
                if timestamp is None:
                    continue
                if (
                    _datetime_ns(request.projection.started_at)
                    <= timestamp
                    < _datetime_ns(request.projection.ended_at)
                ):
                    if (
                        request.recording_config.recorder_version
                        in {
                            "openarm-session/v2",
                            "native-mcap-recording/1",
                            "native-mcap-recording/2",
                        }
                        and topic == "/openarm/capture_validity"
                    ):
                        try:
                            validity = json.loads(message.data)
                            if validity.get("valid") is not True and not tolerate_declared_gaps:
                                findings.add("OPENARM_CAPTURE_FRAME_INVALID")
                        except (ValueError, TypeError, AttributeError):
                            findings.add("OPENARM_CAPTURE_VALIDITY_INVALID")
                    counter[0] += 1
                    yield QualityStreamObservationV1(
                        topic=topic,
                        timestamp_ns=timestamp,
                        is_camera=False,
                    )
        except Exception as exc:
            if isinstance(exc, ContinuousEpisodeProcessingError):
                raise
            findings.add("SENSOR_MCAP_INVALID")
        required = {sensor.topic for sensor in request.recording_config.sensors if sensor.required}
        if not required.issubset(seen):
            findings.add("SENSOR_REQUIRED_TOPIC_MISSING")

    def _video_quality_observations(
        self,
        path: Path,
        *,
        request: ContinuousEpisodeWorkflowInput,
        camera: Any,
        findings: set[str],
        preserved=None,
    ) -> Iterator[QualityStreamObservationV1]:
        frame_inventory = path.with_name(f"{path.name}.frames.csv")
        try:
            with span("QC_HEADER_PROBE"):
                probe = subprocess.run(
                    [
                        self._ffprobe,
                        "-v",
                        "error",
                        "-select_streams",
                        "v:0",
                        "-show_entries",
                        "stream=codec_name,width,height,avg_frame_rate,time_base,start_time,duration",
                        "-of",
                        "json",
                        str(path),
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=min(self._timeout, 600),
                )
            payload = json.loads(probe.stdout)
            streams = payload.get("streams")
            if not isinstance(streams, list) or len(streams) != 1:
                raise ValueError("ffprobe inventory is incomplete")
            stream = streams[0]
            if str(stream.get("codec_name", "")).lower() != camera.codec.lower():
                findings.add("VIDEO_CODEC_MISMATCH")
            if not _rate_matches(str(stream.get("avg_frame_rate", "")), camera.fps):
                findings.add("VIDEO_FPS_MISMATCH")
            if str(stream.get("time_base", "")) != (
                f"{camera.time_base_numerator}/{camera.time_base_denominator}"
            ):
                findings.add("VIDEO_TIME_BASE_MISMATCH")
            if camera.width is not None and int(stream.get("width", 0)) != camera.width:
                findings.add("VIDEO_WIDTH_MISMATCH")
            if camera.height is not None and int(stream.get("height", 0)) != camera.height:
                findings.add("VIDEO_HEIGHT_MISMATCH")
            if preserved is not None:
                origin = _datetime_ns(request.projection.started_at) - request.start_offset_ns
                if preserved:
                    yield from self._preserved_video_observations(
                        path, camera, preserved, origin, findings
                    )
                return
            clip_start_ns = request.start_offset_ns - camera.capture_start_offset_ns
            clip_end_ns = request.end_offset_ns - camera.capture_start_offset_ns
            duration_ns = round(float(stream.get("duration") or 0) * 1_000_000_000)
            if clip_start_ns < 0 or clip_end_ns > duration_ns:
                findings.add("VIDEO_EPISODE_WINDOW_MISSING")
            self._decode_video_window(path, clip_start_ns, clip_end_ns)
            with span("QC_FRAME_PROBE"), frame_inventory.open("w", encoding="utf-8") as inventory:
                subprocess.run(
                    [
                        self._ffprobe,
                        "-v",
                        "error",
                        "-select_streams",
                        "v:0",
                        "-read_intervals",
                        (
                            f"{max(0, clip_start_ns) / 1_000_000_000:.9f}%"
                            f"{max(0, clip_end_ns) / 1_000_000_000:.9f}"
                        ),
                        "-show_entries",
                        "frame=best_effort_timestamp_time",
                        "-of",
                        "csv=p=0",
                        str(path),
                    ],
                    check=True,
                    stdout=inventory,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=min(self._timeout, 600),
                )
            capture_start_ns = _datetime_ns(request.projection.started_at) - request.start_offset_ns
            previous = -1
            observed = 0
            with frame_inventory.open("r", encoding="utf-8") as inventory:
                for line in inventory:
                    # FFprobe appends an empty CSV side-data column to some keyframes
                    # (for example ``0.000000,``). The requested timestamp is always
                    # the first column, so retain frame zero instead of treating it as
                    # a missing PTS.
                    # FFprobe CSV may put a side-data separator on its own blank
                    # line. It is not a frame with missing timestamps.
                    if not line.strip():
                        continue
                    raw_timestamp = line.strip().split(",", maxsplit=1)[0]
                    if not raw_timestamp or raw_timestamp == "N/A":
                        findings.add("VIDEO_PTS_MISSING")
                        continue
                    pts_ns = round(float(raw_timestamp) * 1_000_000_000)
                    if pts_ns <= previous:
                        findings.add("VIDEO_PTS_NOT_STRICT")
                    previous = pts_ns
                    in_window = clip_start_ns <= pts_ns < clip_end_ns
                    timestamp_ns = capture_start_ns + camera.capture_start_offset_ns + pts_ns
                    if request.recording_config.recorder_version in {
                        "openarm-session/v2",
                        "native-mcap-recording/1",
                        "native-mcap-recording/2",
                    }:
                        from .openarm_grid import frame_at, frame_time

                        frame = frame_at(
                            pts_ns + camera.capture_start_offset_ns,
                            request.alignment_profile.frequency_hz,
                        )
                        first, last = (
                            frame_at(
                                request.start_offset_ns, request.alignment_profile.frequency_hz
                            ),
                            frame_at(request.end_offset_ns, request.alignment_profile.frequency_hz),
                        )
                        in_window = first <= frame < last
                        timestamp_ns = _datetime_ns(request.projection.started_at) + frame_time(
                            frame - first, request.alignment_profile.frequency_hz
                        )
                    if in_window:
                        observed += 1
                        yield QualityStreamObservationV1(
                            topic=camera.modality_key,
                            timestamp_ns=timestamp_ns,
                            is_camera=True,
                            corrupt=False,
                        )
            if not observed:
                findings.add("VIDEO_EPISODE_HAS_NO_FRAMES")
        except FileNotFoundError as exc:
            raise ContinuousEpisodeProcessingError(
                "FFmpeg/FFprobe is unavailable for continuous Episode QC"
            ) from exc
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError, TypeError):
            findings.add("VIDEO_DECODE_FAILED")
        finally:
            with suppress(OSError):
                frame_inventory.unlink()

    @staticmethod
    def _preserved_video_observations(path, camera, frames, origin, findings):
        """Decode the CFR media indices selected by the recording's acquisition-time trace."""
        import av

        from hc_data_platform.data_formats.holobrain_depth import parallel_decode
        from hc_data_platform.quality.image_metrics import analyze_rgb_array

        is_depth = camera.modality_key.endswith("_depth") or camera.camera_id.endswith("_depth")
        fps = Fraction(str(camera.fps))
        first = frames[0][0]
        matched = 0
        prev_gray = None
        with span("QC_VIDEO_DECODE"), av.open(str(path)) as container:
            video = container.streams.video[0]
            parallel_decode(video)
            if first:
                container.seek(int(first / fps / video.time_base), stream=video)
            for decoded in container.decode(video):
                if decoded.pts is None:
                    findings.add("VIDEO_PTS_MISSING")
                    return
                media_time = decoded.pts * decoded.time_base
                index = round(media_time * fps)
                if abs(media_time - index / fps) > decoded.time_base / 2:
                    findings.add("VIDEO_PTS_NOT_STRICT")
                    return
                if index < first and matched == 0:
                    continue  # A seek may land on a preceding keyframe.
                expected, offset = frames[matched]
                if index != expected:
                    findings.add("VIDEO_EPISODE_WINDOW_MISSING")
                    return
                if decoded.is_corrupt:
                    findings.add("VIDEO_DECODE_FAILED")
                    yield QualityStreamObservationV1(
                        topic=camera.modality_key, timestamp_ns=origin + offset,
                        is_camera=True, corrupt=True,
                    )
                    return
                visual_kwargs = {}
                if not is_depth:
                    rgb = decoded.reformat(
                        width=min(decoded.width, 64),
                        height=min(decoded.height, 64),
                        format="rgb24",
                    ).to_ndarray()
                    visual = analyze_rgb_array(rgb, prev_gray=prev_gray)
                    prev_gray = visual.gray_small
                    visual_kwargs = {
                        "luma_mean": visual.luma_mean,
                        "fingerprint": visual.fingerprint,
                        "roi_luma_mean": visual.roi_luma_mean,
                        "overexposed_pixel_ratio": visual.overexposed_pixel_ratio,
                        "underexposed_pixel_ratio": visual.underexposed_pixel_ratio,
                        "blur_score": visual.blur_score,
                        "solid_color_ratio": visual.solid_color_ratio,
                        "motion_score": visual.motion_score,
                    }
                yield QualityStreamObservationV1(
                    topic=camera.modality_key, timestamp_ns=origin + offset,
                    is_camera=True, corrupt=False, **visual_kwargs,
                )
                matched += 1
                if matched == len(frames):
                    return
        findings.add("VIDEO_EPISODE_WINDOW_MISSING")

    @timed("QC_VIDEO_DECODE")
    def _decode_video_window(self, path: Path, start_ns: int, end_ns: int) -> None:
        if start_ns < 0 or end_ns <= start_ns:
            raise ValueError("video Episode window is invalid")
        subprocess.run(
            [
                self._ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                f"{start_ns / 1_000_000_000:.9f}",
                "-i",
                str(path),
                "-t",
                f"{(end_ns - start_ns) / 1_000_000_000:.9f}",
                "-map",
                "0:v:0",
                "-an",
                "-f",
                "null",
                "-",
            ],
            check=True,
            capture_output=True,
            timeout=self._timeout,
        )

    def _sensor_alignment_samples(
        self, path: Path, request: ContinuousEpisodeWorkflowInput, *, shift_ns: int = 0
    ) -> Iterator[tuple[int, str, TimedSampleV1]]:
        configured = {sensor.topic: sensor for sensor in request.recording_config.sensors}
        previous = -1
        for count, (schema, channel, message) in enumerate(_episode_messages(path, request), start=1):
            if count > _MAX_SENSOR_MESSAGES:
                raise ContinuousEpisodeProcessingError(
                    "sensor MCAP exceeds the bounded message limit"
                )
            topic = str(channel.topic)
            sensor = configured.get(topic)
            if sensor is None:
                raise ContinuousEpisodeProcessingError(
                    "sensor MCAP topic inventory differs from recording config"
                )
            if (
                getattr(request, "capture_snapshot", None)
                and request.capture_snapshot["effective_adapter"]
                .get("configuration", {})
                .get("semantic_output")
                and topic not in request.alignment_profile.required_modalities
            ):
                continue
            if schema is None or not self._decoder.supports(
                channel.message_encoding, schema.encoding
            ):
                raise ContinuousEpisodeProcessingError(f"sensor topic {topic!r} has no decoder")
            timestamp = _episode_sensor_timestamp(
                int(message.log_time), sensor.timestamp_mode, request
            )
            if timestamp is None:
                continue
            if timestamp < previous:
                raise ContinuousEpisodeProcessingError(
                    "sensor MCAP timestamps are not globally ordered"
                )
            previous = timestamp
            if (
                not _datetime_ns(request.projection.started_at)
                <= timestamp
                < _datetime_ns(request.projection.ended_at)
            ):
                continue
            value = _bounded_value(
                self._decoder.probe(
                    message_encoding=channel.message_encoding,
                    schema_encoding=schema.encoding,
                    schema_name=schema.name,
                    schema_data=schema.data,
                    message_data=message.data,
                )
            )
            timestamp += shift_ns
            sample = TimedSampleV1(timestamp_ns=timestamp, value=value)
            yield timestamp, topic, sample

    @staticmethod
    def _camera_alignment_samples(
        request: ContinuousEpisodeWorkflowInput, camera: Any, *, shift_ns: int = 0, preserved=None
    ) -> Iterator[tuple[int, str, TimedSampleV1]]:
        start_ns = _datetime_ns(request.projection.started_at)
        end_ns = _datetime_ns(request.projection.ended_at)
        if preserved is not None:
            for index, offset in preserved:
                stamp = start_ns + offset - request.start_offset_ns + shift_ns
                yield stamp, camera.modality_key, TimedSampleV1(timestamp_ns=stamp, value={
                    "camera_id": camera.camera_id, "source_frame_index": index,
                    "source_pts_ns": round(index * 1e9 / camera.fps),
                })
            return
        source_start_ns = request.start_offset_ns - camera.capture_start_offset_ns
        fps_out = request.alignment_profile.frequency_hz
        frame_count = round((end_ns - start_ns) * fps_out / 1_000_000_000)
        if request.recording_config.recorder_version in {
            "openarm-session/v2",
            "native-mcap-recording/1",
            "native-mcap-recording/2",
        }:
            from .openarm_grid import frame_at, frame_time

            frame_count = frame_at(
                request.end_offset_ns, request.alignment_profile.frequency_hz
            ) - frame_at(request.start_offset_ns, request.alignment_profile.frequency_hz)
            end_ns = start_ns + frame_time(frame_count, request.alignment_profile.frequency_hz)
        for index in range(frame_count):
            timestamp = start_ns + index * 1_000_000_000 // fps_out
            if timestamp >= end_ns:
                break
            source_offset_ns = source_start_ns + index * 1_000_000_000 // fps_out
            value = {
                "camera_id": camera.camera_id,
                "source_frame_index": max(0, round(source_offset_ns * camera.fps / 1_000_000_000)),
                "source_pts_ns": source_offset_ns,
            }
            if request.storage_format == "lerobot_v3":
                fps = Fraction(str(camera.fps))
                selected = round(
                    (Fraction(source_start_ns, 1_000_000_000) + Fraction(index, fps_out)) * fps
                )
                value.update(
                    source_frame_index=selected,
                    source_pts_ns=int(Fraction(selected * 1_000_000_000) / fps),
                )
            timestamp += shift_ns
            sample = TimedSampleV1(timestamp_ns=timestamp, value=value)
            yield timestamp, camera.modality_key, sample

    def _publish_staging(self, request: ContinuousEpisodeWorkflowInput, manifest: Any) -> Any:
        parsed = urlparse(manifest.staging_uri)
        if parsed.scheme != "file" or parsed.netloc not in {"", "localhost"}:
            raise ContinuousEpisodeProcessingError(
                "continuous alignment writer did not return a local Arrow file"
            )
        path = Path(unquote(parsed.path)).resolve()
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            while chunk := stream.read(_COPY_CHUNK_BYTES):
                digest.update(chunk)
        content_sha = digest.hexdigest()
        object_key = "/".join(
            (
                "staging/alignment",
                quote(request.projection.organization_id, safe="-._~"),
                quote(request.projection.project_id, safe="-._~"),
                quote(request.dataset_id, safe="-._~"),
                quote(manifest.rollout_id, safe="-._~"),
                quote(manifest.attempt_id, safe="-._~"),
                f"{content_sha}.arrow",
            )
        )
        try:
            size = self._staging.publish_file(object_key, path, sha256=content_sha)
        finally:
            with suppress(OSError):
                path.unlink()
            with suppress(OSError):
                path.parent.rmdir()
        now = datetime.now(timezone.utc)
        return AlignmentStagingArtifactV1(
            object_key=object_key,
            content_sha256=content_sha,
            size_bytes=size,
            row_count=manifest.row_count,
            alignment_version=f"{manifest.converter_version}:{manifest.profile_id}",
            camera_shards={},
            created_at=now,
            expires_at=now + self._staging_ttl,
        )

    def _put_qc_report(
        self,
        request: ContinuousEpisodeWorkflowInput,
        report_id: str,
        report_sha: str,
        status: str,
        document: Mapping[str, object],
    ) -> None:
        source = request.projection
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO ingest.recording_episode_qc_reports (
                        organization_id, project_id, region_code, recording_id,
                        episode_id, report_id, report_sha256, status,
                        report_document, created_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s)
                    ON CONFLICT (report_id) DO NOTHING
                    """,
                    (
                        source.organization_id,
                        source.project_id,
                        source.region_code,
                        source.recording_id,
                        source.episode_id,
                        report_id,
                        report_sha,
                        status,
                        json.dumps(document, sort_keys=True, separators=(",", ":")),
                        datetime.now(timezone.utc),
                    ),
                )
                cursor.execute(
                    """
                    SELECT report_sha256, status FROM ingest.recording_episode_qc_reports
                     WHERE report_id = %s
                    """,
                    (report_id,),
                )
                row = cursor.fetchone()
                if row is None or (str(row[0]), str(row[1])) != (report_sha, status):
                    raise ContinuousEpisodeProcessingError("QC report identity collision")
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()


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
    from .action_labels import window_config, window_messages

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
        from .openarm_grid import slice_frame_time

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
