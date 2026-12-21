"""Workflow manifest discovery and Episode input resolution."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from pydantic import TypeAdapter, ValidationError

from hc_data_platform.alignment.models import (
    AlignmentProfileV1,
)
from hc_data_platform.core.errors import ProblemException
from hc_data_platform.data_formats.feature_names import feature_names
from hc_data_platform.dataset_registry.models import DatasetId
from hc_data_platform.hc_lerobot.recording_time import PHYSICAL_REPLAY_VERSIONS
from hc_data_platform.ingest.models import (
    ManifestCameraV1,
    ManifestDiscoveryV1,
    ManifestTopicV1,
)
from hc_data_platform.security.audit import canonical_hash
from hc_data_platform.workflow.models import (
    ContinuousEpisodeAssetV1,
    ContinuousEpisodeProjectionSourceV1,
    ContinuousEpisodeWorkflowInput,
)

from ..action_labels import ALIGNED_ACTION_VERSION, left_action_axes
from ..asset_models import (
    EpisodeProcessingStatus,
    RecordingAsset,
    RecordingUpload,
)
from ..models import ContinuousRecording, RecordingScope
from .helpers import (
    _absolute_time,
    _blocked,
    _strategy_for,
)

_DATASET_ID = TypeAdapter(DatasetId)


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
        catalog: Any = None,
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
        from ..asset_models import EpisodeProcessing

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
        from ..repository import PostgresContinuousRecordingRepository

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
                    from ..asset_models import EpisodeProcessing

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
                    from ..models import EpisodeSlice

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
        if not recording_quality and schemas is None:
            raise _blocked("GEN1_LANCE_CATALOG_RETIRED: schemas port not configured")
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
                if self._catalog is None:
                    raise _blocked("GEN1_LANCE_CATALOG_RETIRED: Gen-1 Lance storage has been retired; use lerobot_v3.")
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

