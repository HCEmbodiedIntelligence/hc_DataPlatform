"""Alignment, dataset bundle commit, and reservation settlement for processing."""

from __future__ import annotations

import hashlib
import heapq
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, nullcontext, suppress
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlparse

from hc_data_platform.aligned_media.models import (
    AlignedMediaArtifactStatus,
    AlignedMediaArtifactV1,
    AlignedMediaScopeV1,
    AlignmentStagingArtifactV1,
)
from hc_data_platform.aligned_media.ports import AlignedMediaRepositoryPort
from hc_data_platform.alignment.models import (
    AlignmentInputV1,
    ModalityKind,
    ModalityStreamV1,
    TimedSampleV1,
)
from hc_data_platform.alignment.ports import AlignmentPort
from hc_data_platform.core.ingest_timing import dataset_episode_id, episode_stage
from hc_data_platform.data_formats.catalog_models import (
    DerivedReadyV1,
)
from hc_data_platform.hc_lerobot.recording_time import PHYSICAL_REPLAY_VERSIONS
from hc_data_platform.object_storage.ports import ObjectStoragePort
from hc_data_platform.security.audit import canonical_hash
from hc_data_platform.verification.ports import DecoderProbe
from hc_data_platform.workflow.models import (
    AlignedBundleCommitActivityOutput,
    AlignmentActivityInput,
    ContinuousEpisodeAlignmentActivityOutput,
    ContinuousEpisodeWorkflowInput,
)

from ..action_labels import ALIGNED_ACTION_VERSION, aligned_left_action
from ..asset_models import (
    EpisodeProcessingStatus,
    RecordingAssetRole,
)
from .helpers import (
    _MAX_SENSOR_MESSAGES,
    CatalogFragmentAdapterPort,
    ContinuousDatasetProjectionPort,
    ContinuousEpisodeProcessingError,
    ContinuousEpisodeVersionConflict,
    FragmentWriterFactoryPort,
    _assets_for_role,
    _bounded_value,
    _datetime_ns,
    _episode_messages,
    _episode_sensor_timestamp,
    _sensor_kind,
)

_COPY_CHUNK_BYTES = 8 * 1024 * 1024


class _EpisodeAlignmentCommitMixin:
    _connection_factory: Callable[[], Any]
    _storage: ObjectStoragePort
    _alignment: AlignmentPort
    _fragment_writers: FragmentWriterFactoryPort
    _catalog_fragments: CatalogFragmentAdapterPort
    _dataset_projection: ContinuousDatasetProjectionPort
    _episode_packages: Any
    _aligned_media: AlignedMediaRepositoryPort | None
    _decoder: DecoderProbe | None
    _decoder_workers: int
    _localized_assets: Any

    @contextmanager
    def _db_transaction(self) -> Iterator[Any]:
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                yield cursor
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    @episode_stage("ALIGN", lambda self, request, **_: dataset_episode_id(request.projection.rollout_id))
    def align(
        self, request: ContinuousEpisodeWorkflowInput
    ) -> ContinuousEpisodeAlignmentActivityOutput:
        if request.storage_format == "lerobot_v3":
            from ..package import recording_files

            with recording_files(request, self._connection_factory, self._storage) as source:
                return self._align(request, package_source=source)
        return self._align(request)

    def _align(self, request, *, package_source=None):
        preserved = None
        start_ns = _datetime_ns(request.projection.started_at)
        end_ns = _datetime_ns(request.projection.ended_at)
        if package_source is not None:
            from ..package import preserved_frames, source_context, timeline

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
            from ..openarm_grid import frame_at, frame_time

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
            from ..package import freeze_plan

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
        if self._catalog is None:
            raise ContinuousEpisodeProcessingError(
                "GEN1_LANCE_CATALOG_RETIRED: Gen-1 Lance storage has been retired; use lerobot_v3."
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
        if self._catalog is None:
            raise ContinuousEpisodeProcessingError(
                "GEN1_LANCE_CATALOG_RETIRED: Gen-1 Lance storage has been retired; use lerobot_v3."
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
        from ..package import prepared_recording_assets, recording_files, recording_steps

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
        if episode.status is EpisodeProcessingStatus.READY and episode.data_ref is not None:
            # The DB guard verifies exact package, collection, QC,
            # annotation and previews in the same state transaction.
            # Package publication never owns a Lance reservation.
            return
        with self._db_transaction() as cursor:
            if episode.status is EpisodeProcessingStatus.READY:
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

    def _mark_version_reservation_committed(
        self,
        request: ContinuousEpisodeWorkflowInput,
        *,
        dataset_version: int,
    ) -> None:
        source = request.projection
        with self._db_transaction() as cursor:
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
            from ..openarm_grid import frame_at, frame_time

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
