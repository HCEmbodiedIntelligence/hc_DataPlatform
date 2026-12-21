"""Stream extraction and snapshot-copy helpers for DatasetProjectionWriter."""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from fractions import Fraction
from typing import TYPE_CHECKING, Any

from hc_data_platform.aligned_media.models import (
    AlignedMediaArtifactStatus,
    AlignedMediaArtifactV1,
)
from hc_data_platform.alignment.models import AlignmentInputV1, ModalityKind
from hc_data_platform.episode_store.catalog_models import CollectionVersion, EpisodeDerivedReady
from hc_data_platform.data_formats.catalog_models import DatasetVersionRef, DerivedReadyV1
from hc_data_platform.security.audit import canonical_hash

from ..models import (
    DatasetPageContentReference,
    DatasetPageEpisodeAlignedMediaBinding,
    DatasetPageEpisodeDataBinding,
    DatasetPageEpisodePackageBinding,
    DatasetPageEpisodeRevision,
    DatasetPageEpisodeStream,
    DatasetPageManifestEntry,
    DatasetPageRevisionSnapshotReference,
    DatasetPageScope,
    DatasetPageSourceProvenance,
    DatasetPageVersionContentProjection,
    DatasetPageVersionSchemaChannel,
    DatasetPageVersionSchemaDetail,
)
from ..projection_models import (
    DatasetIngestProjectionConflict,
    _previous_id,
    _row_document,
    _stream_kind,
    _value_kind,
    _version_id,
    stable_id,
)

if TYPE_CHECKING:
    pass


class _DatasetProjectionStreamsMixin:
    @staticmethod
    def _stream_schema_channel(stream: DatasetPageEpisodeStream) -> DatasetPageVersionSchemaChannel:
        return DatasetPageVersionSchemaChannel(
            channel_id=stream.episode_stream_id,
            name=stream.channel_path,
            data_type=(
                (stream.package_binding.value_kind or "video")
                if stream.package_binding is not None
                else "binary/jpeg"
                if stream.aligned_media_binding is not None
                else stream.data_binding.value_kind
                if stream.data_binding is not None
                else "unknown"
            ),
        )

    @staticmethod
    def _previous_snapshot_summary(
        cursor: Any,
        *,
        scope: DatasetPageScope,
        dataset_id: str,
        version: DatasetVersionRef | CollectionVersion,
        committed_rollout_count: int,
        target_episode_id: str,
    ) -> tuple[
        DatasetPageVersionContentProjection | None,
        tuple[DatasetPageRevisionSnapshotReference, ...],
        int,
        bool,
        int,
    ]:
        if version.version == 1:
            return None, (), 0, False, 0
        previous_id = _previous_id(version)
        key = (
            scope.organization_id,
            scope.project_id,
            scope.region_code,
            dataset_id,
            previous_id,
        )
        cursor.execute(
            """
            SELECT content_document
              FROM dataset_registry.dataset_version_content_projections
             WHERE organization_id = %s AND project_id = %s AND region_code = %s
               AND dataset_id = %s AND version_id = %s
            """,
            key,
        )
        raw_projection = cursor.fetchone()
        if raw_projection is None:
            if committed_rollout_count > 1 or isinstance(version, CollectionVersion):
                raise DatasetIngestProjectionConflict(
                    "the preceding product Dataset version is unavailable for "
                    "snapshot carry-forward"
                )
            return None, (), 0, False, 0
        projection = DatasetPageVersionContentProjection.model_validate(
            _row_document(raw_projection)
        )
        cursor.execute(
            """
            SELECT count(*)
              FROM dataset_registry.dataset_version_episode_revisions
             WHERE organization_id = %s AND project_id = %s AND region_code = %s
               AND dataset_id = %s AND version_id = %s
            """,
            key,
        )
        rev_count = int(cursor.fetchone()[0])
        cursor.execute(
            """
            SELECT
                e.episode_id,
                e.revision_id,
                e.ordinal,
                e.episode_document -> 'selected_revision' ->> 'content_sha256',
                r.episode_id IS NOT NULL
                    AND r.revision_id = e.revision_id
                    AND r.ordinal = e.ordinal
                    AND r.revision_document ->> 'content_sha256'
                        = e.episode_document -> 'selected_revision' ->> 'content_sha256',
                (r.revision_document ->> 'duration_ns')::bigint
              FROM dataset_registry.dataset_version_episodes AS e
              LEFT JOIN dataset_registry.dataset_version_episode_revisions AS r
                ON r.organization_id = e.organization_id
               AND r.project_id = e.project_id
               AND r.region_code = e.region_code
               AND r.dataset_id = e.dataset_id
               AND r.version_id = e.version_id
               AND r.episode_id = e.episode_id
             WHERE e.organization_id = %s AND e.project_id = %s AND e.region_code = %s
               AND e.dataset_id = %s AND e.version_id = %s
             ORDER BY e.ordinal, e.episode_id
            """,
            key,
        )
        rows = cursor.fetchall()
        previous_refs = projection.content_snapshot.revision_refs
        episode_ids = [str(row[0]) for row in rows]
        expected_members = (
            {eid for eid in episode_ids} - {target_episode_id}
            == {e.identity.episode_id for e in version.episodes} - {target_episode_id}
            if isinstance(version, CollectionVersion)
            else len(rows) == committed_rollout_count - 1
        )
        if (
            projection.version_id != previous_id
            or not expected_members
            or len(set(episode_ids)) != len(rows)
            or len(rows) != rev_count
            or not all(bool(row[4]) for row in rows)
            or [(str(row[0]), str(row[1]), int(row[2]), str(row[3])) for row in rows]
            != [
                (ref.episode_id, ref.revision_id, ref.ordinal, ref.content_sha256)
                for ref in previous_refs
            ]
        ):
            raise DatasetIngestProjectionConflict(
                "the preceding Dataset snapshot has incomplete Episode revisions"
            )
        existing_ordinal = next(
            (int(row[2]) for row in rows if str(row[0]) == target_episode_id),
            None,
        )
        is_update = existing_ordinal is not None
        previous_index = existing_ordinal if existing_ordinal is not None else len(rows)
        carried_duration_ns = sum(
            int(row[5]) for row in rows if str(row[0]) != target_episode_id
        )
        return projection, previous_refs, previous_index, is_update, carried_duration_ns

    @classmethod
    def _version_schema_channels(
        cls,
        cursor: Any,
        *,
        scope: DatasetPageScope,
        dataset_id: str,
        version: DatasetVersionRef | CollectionVersion,
        previous_projection: DatasetPageVersionContentProjection | None,
        is_update: bool,
        current_revision: DatasetPageEpisodeRevision,
    ) -> tuple[DatasetPageVersionSchemaChannel, ...]:
        if previous_projection is None:
            return tuple(cls._stream_schema_channel(s) for s in current_revision.streams)
        key = (
            scope.organization_id,
            scope.project_id,
            scope.region_code,
            dataset_id,
            previous_projection.version_id,
        )
        if not is_update:
            cursor.execute(
                """
                SELECT schema_document
                  FROM dataset_registry.dataset_version_schema_details
                 WHERE organization_id = %s AND project_id = %s AND region_code = %s
                   AND dataset_id = %s AND version_id = %s
                """,
                key,
            )
            raw_detail = cursor.fetchone()
            if raw_detail is not None:
                prev_detail = DatasetPageVersionSchemaDetail.model_validate(_row_document(raw_detail))
                merged = {channel.name: channel for channel in prev_detail.channels}
                for stream in current_revision.streams:
                    channel = cls._stream_schema_channel(stream)
                    merged[channel.name] = channel
                return tuple(merged.values())
        cursor.execute(
            """
            SELECT revision_document
              FROM dataset_registry.dataset_version_episode_revisions
             WHERE organization_id = %s AND project_id = %s AND region_code = %s
               AND dataset_id = %s AND version_id = %s AND episode_id <> %s
             ORDER BY ordinal, episode_id
            """,
            (*key, current_revision.episode_id),
        )
        previous_revisions = [
            DatasetPageEpisodeRevision.model_validate(_row_document(row))
            for row in cursor.fetchall()
        ]
        ordered_revisions = sorted(
            (*previous_revisions, current_revision),
            key=lambda item: item.ordinal,
        )
        version_streams = tuple(
            {
                stream.channel_path: stream
                for revision in ordered_revisions
                for stream in revision.streams
            }.values()
        )
        return tuple(cls._stream_schema_channel(stream) for stream in version_streams)

    @staticmethod
    def _manifest_summary_and_validate(
        cursor: Any,
        *,
        scope: DatasetPageScope,
        dataset_id: str,
        version: DatasetVersionRef | CollectionVersion,
        current: DatasetPageManifestEntry,
    ) -> tuple[str, int]:
        if version.version <= 1:
            docs = [current.model_dump(mode="json")]
            return canonical_hash(docs), len(docs)
        cursor.execute(
            """
            SELECT episode_id, entry_document
              FROM dataset_registry.dataset_version_manifest_entries
             WHERE organization_id = %s AND project_id = %s AND region_code = %s
               AND dataset_id = %s AND version_id = %s AND entry_role = 'REVISION'
             ORDER BY entry_id
            """,
            (
                scope.organization_id,
                scope.project_id,
                scope.region_code,
                dataset_id,
                _previous_id(version),
            ),
        )
        rows = cursor.fetchall()
        prev_episode_ids = [str(row[0]) for row in rows]
        complete = (
            set(prev_episode_ids) - {current.episode_id}
            == {e.identity.episode_id for e in version.episodes} - {current.episode_id}
            if isinstance(version, CollectionVersion)
            else len(rows) == version.version - 1
        )
        if not complete or len(set(prev_episode_ids)) != len(rows):
            raise DatasetIngestProjectionConflict(
                "the preceding Dataset snapshot has incomplete Manifest entries"
            )
        docs = [row[1] for row in rows if str(row[0]) != current.episode_id] + [
            current.model_dump(mode="json")
        ]
        return canonical_hash(docs), len(docs)

    @staticmethod
    def _copy_previous_episodes(
        cursor: Any,
        *,
        scope: DatasetPageScope,
        dataset_id: str,
        previous_version_id: str,
        version_id: str,
        exclude_episode_id: str,
    ) -> None:
        cursor.execute(
            """
            INSERT INTO dataset_registry.dataset_version_episodes (
                organization_id, project_id, region_code, dataset_id, version_id, episode_id,
                storage_region_code, revision_id, ordinal, started_at, started_at_ns,
                included, success_state,
                task, robot_id, review_status, review_finding_count, has_finding, change_type,
                episode_document
            )
            SELECT
                organization_id, project_id, region_code, dataset_id, %s, episode_id,
                storage_region_code, revision_id, ordinal, started_at, started_at_ns,
                included, success_state,
                task, robot_id, review_status, review_finding_count, has_finding, change_type,
                jsonb_set(episode_document, '{version_id}', to_jsonb(%s::text), true)
              FROM dataset_registry.dataset_version_episodes
             WHERE organization_id = %s AND project_id = %s AND region_code = %s
               AND dataset_id = %s AND version_id = %s AND episode_id <> %s
            """,
            (
                version_id,
                version_id,
                scope.organization_id,
                scope.project_id,
                scope.region_code,
                dataset_id,
                previous_version_id,
                exclude_episode_id,
            ),
        )

    @staticmethod
    def _copy_previous_revisions(
        cursor: Any,
        *,
        scope: DatasetPageScope,
        dataset_id: str,
        previous_version_id: str,
        version_id: str,
        exclude_episode_id: str,
    ) -> None:
        cursor.execute(
            """
            INSERT INTO dataset_registry.dataset_version_episode_revisions (
                organization_id, project_id, region_code, dataset_id, version_id,
                episode_id, revision_id, ordinal, revision_document
            )
            SELECT
                organization_id, project_id, region_code, dataset_id, %s,
                episode_id, revision_id, ordinal,
                jsonb_set(revision_document, '{version_id}', to_jsonb(%s::text), true)
              FROM dataset_registry.dataset_version_episode_revisions
             WHERE organization_id = %s AND project_id = %s AND region_code = %s
               AND dataset_id = %s AND version_id = %s AND episode_id <> %s
            """,
            (
                version_id,
                version_id,
                scope.organization_id,
                scope.project_id,
                scope.region_code,
                dataset_id,
                previous_version_id,
                exclude_episode_id,
            ),
        )

    @staticmethod
    def _copy_previous_manifest_entries(
        cursor: Any,
        *,
        scope: DatasetPageScope,
        dataset_id: str,
        previous_version_id: str | None,
        version_id: str,
        exclude_episode_id: str,
    ) -> None:
        if previous_version_id is None:
            return
        cursor.execute(
            """
            INSERT INTO dataset_registry.dataset_version_manifest_entries (
                organization_id, project_id, region_code, dataset_id, version_id,
                entry_id, episode_id, revision_id, entry_role, size_bytes, entry_document
            )
            SELECT
                organization_id, project_id, region_code, dataset_id, %s,
                entry_id, episode_id, revision_id, entry_role, size_bytes, entry_document
              FROM dataset_registry.dataset_version_manifest_entries
             WHERE organization_id = %s AND project_id = %s AND region_code = %s
               AND dataset_id = %s AND version_id = %s AND entry_role = 'REVISION'
               AND episode_id <> %s
            """,
            (
                version_id,
                scope.organization_id,
                scope.project_id,
                scope.region_code,
                dataset_id,
                previous_version_id,
                exclude_episode_id,
            ),
        )

    @staticmethod
    def _copy_and_validate_provenance(
        cursor: Any,
        *,
        scope: DatasetPageScope,
        dataset_id: str,
        version: DatasetVersionRef | CollectionVersion,
        current: DatasetPageSourceProvenance,
        expected_sources: Sequence[DatasetPageContentReference],
        facts_upload_id: str,
    ) -> int:
        if version.version == 1:
            return 1 if current.upload_id == facts_upload_id else 0
        previous_id = _previous_id(version)
        cursor.execute(
            """
            SELECT
                provenance_id,
                source_manifest_id,
                provenance_document ->> 'source_manifest_sha256',
                upload_id
              FROM dataset_registry.dataset_version_source_provenance
             WHERE organization_id = %s AND project_id = %s AND region_code = %s
               AND dataset_id = %s AND version_id = %s
            """,
            (
                scope.organization_id,
                scope.project_id,
                scope.region_code,
                dataset_id,
                previous_id,
            ),
        )
        rows = cursor.fetchall()
        expected = {(item.reference_id, item.sha256) for item in expected_sources}
        actual = {(str(row[1]), str(row[2])) for row in rows}
        if actual != expected or len(rows) != len(expected):
            raise DatasetIngestProjectionConflict(
                "the preceding Dataset snapshot has incomplete source provenance"
            )
        same_upload_count = sum(
            1
            for row in rows
            if str(row[0]) != current.provenance_id and str(row[3]) == facts_upload_id
        ) + (1 if current.upload_id == facts_upload_id else 0)
        target_version_id = _version_id(version)
        cursor.execute(
            """
            INSERT INTO dataset_registry.dataset_version_source_provenance (
                organization_id, project_id, region_code, dataset_id, version_id,
                provenance_id, storage_region_code, upload_id, source_id, source_display_name,
                source_manifest_id, registered_at, provenance_document
            )
            SELECT
                organization_id, project_id, region_code, dataset_id, %s,
                provenance_id, storage_region_code, upload_id, source_id, source_display_name,
                source_manifest_id, registered_at,
                jsonb_set(provenance_document, '{version_id}', to_jsonb(%s::text), true)
              FROM dataset_registry.dataset_version_source_provenance
             WHERE organization_id = %s AND project_id = %s AND region_code = %s
               AND dataset_id = %s AND version_id = %s AND provenance_id <> %s
            """,
            (
                target_version_id,
                target_version_id,
                scope.organization_id,
                scope.project_id,
                scope.region_code,
                dataset_id,
                previous_id,
                current.provenance_id,
            ),
        )
        return same_upload_count

    @staticmethod
    def _source_refs(
        previous: DatasetPageVersionContentProjection | None,
        current: DatasetPageContentReference,
    ) -> tuple[DatasetPageContentReference, ...]:
        candidates = (
            *(() if previous is None else previous.content_snapshot.source_manifest_refs),
            current,
        )
        return tuple(
            {
                f"{item.reference_type}:{item.reference_id}:{item.reference_version}": item
                for item in candidates
            }.values()
        )

    def _package_streams(
        self,
        *,
        alignment: AlignmentInputV1,
        camera_topics: frozenset[str],
        ready: EpisodeDerivedReady,
        frequency_hz: float,
        media_artifacts: Sequence[AlignedMediaArtifactV1],
    ) -> tuple[DatasetPageEpisodeStream, ...]:
        if self.files is None or self.steps is None:
            raise DatasetIngestProjectionConflict("Episode projection readers are not configured")
        # The committed package, including its own media and feature mapping, is
        # authoritative. Temporary aligned-media version ordinals are not reused.
        package = self.files.open(ready.data.identity, ready.data.data_version_id)
        info = package.document("meta/info.json")
        mapping = info["hc.feature_mapping"]
        features = info["features"]
        if info["fps"] != frequency_hz or set(mapping) != set(alignment.streams):
            raise DatasetIngestProjectionConflict("package and projected alignment schema differ")
        cameras = {name for name, key in mapping.items() if features[key]["dtype"] == "video"}
        if cameras != set(camera_topics):
            raise DatasetIngestProjectionConflict("package cameras differ from the declared input")
        first = self.steps.read_steps(ready.data.identity, ready.data.data_version_id, 0, 1).steps[
            0
        ]
        expected_frames = math.ceil(
            (alignment.end_ns - alignment.start_ns) * Fraction(str(frequency_hz)) / 10**9
        )
        first_source_ns = alignment.start_ns
        source = package.document("hc/source.json")
        if source.get("mcap", {}).get("format") in {"native-mcap-recording/3", "native-mcap-recording/4"}:
            # MCAP acquisition times are irregular. Verify the committed source
            # timeline instead of inventing a count from nominal video FPS.
            with package.file("hc/recording/source_frames.jsonl") as path:
                stamps = [json.loads(line)["row"]["target_time_ns"] for line in path.read_bytes().splitlines()]
            if not stamps or any(a >= b for a, b in zip(stamps, stamps[1:])) or not (
                alignment.start_ns <= stamps[0] <= stamps[-1] < alignment.end_ns
            ):
                raise DatasetIngestProjectionConflict("package source acquisition timeline is invalid")
            expected_frames = len(stamps)
            # Manual slice boundaries can fall between acquisitions. Both dense rows
            # and the pre-filter archive begin at the first sample inside the window.
            first_source_ns = stamps[0]
        if info.get('hc.training_policy') == 'drop_invalid_rows_preserve_source_time/v1':
            from hc_data_platform.episode_store.validation import parquet_rows
            with package.file('hc/recording/aligned_rows.parquet') as path:
                archive_first = next(parquet_rows(path))
            coherent = (info.get('hc.source_frame_count', info['hc.media_frame_count']) == expected_frames
                        and 0 < ready.step_count <= expected_frames
                        and first.timestamp_ns == info['hc.time_origin_ns']
                        and archive_first['hc.timestamp_ns'] == first_source_ns)
        else:
            coherent = first.timestamp_ns == first_source_ns and ready.step_count == expected_frames
        if not coherent:
            raise DatasetIngestProjectionConflict("package and projected alignment window differ")
        streams = []
        for topic, stream in sorted(alignment.streams.items()):
            feature_key = mapping[topic]
            feature = features[feature_key]
            if topic in cameras:
                kind = "DEPTH" if feature.get("info", {}).get("is_depth_map") else "RGB_VIDEO"
                value_kind = None
            else:
                value_kind = (
                    "POINTCLOUD_XYZ"
                    if stream.kind is ModalityKind.POINT_CLOUD
                    else _value_kind((first.modalities[topic],))
                )
                kind = _stream_kind(topic, stream.kind, value_kind)
                if kind == "EVENT":
                    value_kind = "EVENT"
            streams.append(
                DatasetPageEpisodeStream(
                    episode_stream_id=stable_id("stream", ready.data.identity.episode_id, topic),
                    channel_path=topic,
                    kind=kind,
                    t_start_ns=str(alignment.start_ns),
                    t_end_ns=str(alignment.end_ns),
                    package_binding=DatasetPageEpisodePackageBinding(
                        data=ready.data,
                        rollout_id=ready.rollout_id,
                        feature_key=feature_key,
                        modality_key=topic,
                        value_kind=value_kind,
                        start_step=0,
                        end_step=ready.step_count,
                    ),
                )
            )
        return tuple(streams)

    @staticmethod
    def _streams(
        *,
        alignment: AlignmentInputV1,
        camera_topics: frozenset[str],
        ready: DerivedReadyV1,
        frequency_hz: float,
        media_artifacts: Sequence[AlignedMediaArtifactV1],
    ) -> tuple[DatasetPageEpisodeStream, ...]:
        media_by_camera = {artifact.camera_id: artifact for artifact in media_artifacts}
        if set(media_by_camera) != camera_topics or any(
            artifact.status is not AlignedMediaArtifactStatus.READY
            or artifact.dataset_id != ready.dataset_id
            or artifact.rollout_id != ready.rollout_id
            or artifact.dataset_version != ready.dataset_version
            or artifact.frame_count != ready.step_count
            for artifact in media_by_camera.values()
        ):
            raise DatasetIngestProjectionConflict(
                "camera projection requires one READY aligned MP4 per Manifest camera"
            )
        streams: list[DatasetPageEpisodeStream] = []
        for topic, source_stream in sorted(alignment.streams.items()):
            stream_id = stable_id("stream", alignment.rollout_id, topic)
            if topic in camera_topics:
                streams.append(
                    DatasetPageEpisodeStream(
                        episode_stream_id=stream_id,
                        channel_path=topic,
                        kind="RGB_VIDEO",
                        t_start_ns=str(alignment.start_ns),
                        t_end_ns=str(alignment.end_ns),
                        aligned_media_binding=DatasetPageEpisodeAlignedMediaBinding(
                            rollout_id=alignment.rollout_id,
                            dataset_version=ready.dataset_version,
                            artifact_id=media_by_camera[topic].artifact_id,
                            camera_id=topic,
                            start_step=0,
                            end_step=ready.step_count,
                        ),
                    )
                )
                continue
            values = tuple(sample.value for sample in source_stream.samples)
            value_kind = (
                "POINTCLOUD_XYZ"
                if source_stream.kind is ModalityKind.POINT_CLOUD
                else _value_kind(values)
            )
            kind = _stream_kind(topic, source_stream.kind, value_kind)
            if kind == "EVENT":
                value_kind = "EVENT"
            streams.append(
                DatasetPageEpisodeStream(
                    episode_stream_id=stream_id,
                    channel_path=topic,
                    kind=kind,
                    t_start_ns=str(alignment.start_ns),
                    t_end_ns=str(alignment.end_ns),
                    data_binding=DatasetPageEpisodeDataBinding(
                        rollout_id=alignment.rollout_id,
                        lance_version=ready.lance_version,
                        modality_key=topic,
                        value_kind=value_kind,
                        start_step=0,
                        end_step=ready.step_count,
                    ),
                )
            )
        return tuple(streams)
