"""Shared transactional SQL writer for immutable dataset product projections."""

from __future__ import annotations

import math
import json
from collections.abc import Sequence
from datetime import datetime, timezone
from fractions import Fraction
from typing import TYPE_CHECKING, Any

from hc_data_platform.aligned_media.models import (
    AlignedMediaArtifactStatus,
    AlignedMediaArtifactV1,
)
from hc_data_platform.alignment.models import AlignmentInputV1, ModalityKind
from hc_data_platform.core.context import current_request_context
from hc_data_platform.episode_store.catalog_models import CollectionVersion, EpisodeDerivedReady
from hc_data_platform.lance_catalog.models import DatasetVersionRef, DerivedReadyV1
from hc_data_platform.security.audit import canonical_hash
from hc_data_platform.security.versioning import ResourceVersion
from hc_data_platform.workflow.models import (
    ContinuousEpisodeProjectionSourceV1,
    IngestProjectionSourceV1,
)

from .models import (
    DatasetIngestViewerTarget,
    DatasetPageActor,
    DatasetPageContentReference,
    DatasetPageContentSnapshot,
    DatasetPageDetailFacts,
    DatasetPageDetailSummary,
    DatasetPageEpisodeAlignedMediaBinding,
    DatasetPageEpisodeDataBinding,
    DatasetPageEpisodePackageBinding,
    DatasetPageEpisodeRecord,
    DatasetPageEpisodeRevision,
    DatasetPageEpisodeStream,
    DatasetPageManifestEntry,
    DatasetPageManifestSummary,
    DatasetPageMetadata,
    DatasetPageReadyVersion,
    DatasetPageRecord,
    DatasetPageRevisionSnapshotReference,
    DatasetPageScope,
    DatasetPageSourceProvenance,
    DatasetPageVersionCapacityFacts,
    DatasetPageVersionContentProjection,
    DatasetPageVersionManifestEntryRecord,
    DatasetPageVersionSchemaChannel,
    DatasetPageVersionSchemaDetail,
    DatasetPageVersionSchemaSummary,
)
from .projection_models import (
    DatasetIngestProjectionConflict,
    ProjectionFacts,
    TagEpisodeProjectionSource,
    _document,
    _operational_revision,
    _previous_id,
    _revision_hash,
    _row_document,
    _stream_kind,
    _value_kind,
    _version_id,
    _version_token,
    stable_id,
)
from .projection_ports import ProjectionFiles
from .repository import DatasetPageAuditEvent, PostgresDatasetPageRepository

if TYPE_CHECKING:
    from hc_data_platform.episode_store.reader import PackageStepReaderPort


class DatasetProjectionWriter:
    """Own dataset projection SQL; callers supply their enclosing transaction."""

    def __init__(
        self,
        *,
        files: ProjectionFiles | None = None,
        steps: PackageStepReaderPort | None = None,
    ) -> None:
        self.files, self.steps = files, steps

    @staticmethod
    def existing_target(
        cursor: Any,
        *,
        source: IngestProjectionSourceV1
        | ContinuousEpisodeProjectionSourceV1
        | TagEpisodeProjectionSource,
        version: DatasetVersionRef | CollectionVersion,
        target: DatasetIngestViewerTarget,
    ) -> DatasetIngestViewerTarget | None:
        cursor.execute(
            """
            SELECT version_document
              FROM dataset_registry.dataset_versions
             WHERE organization_id = %s AND project_id = %s AND region_code = %s
               AND dataset_id = %s AND version_id = %s
            """,
            (
                source.organization_id,
                source.project_id,
                source.region_code,
                target.dataset_id,
                target.version_id,
            ),
        )
        raw = cursor.fetchone()
        if raw is None:
            return None
        persisted = DatasetPageReadyVersion.model_validate(_row_document(raw))
        revision = next(
            (
                item
                for item in persisted.content_snapshot.revision_refs
                if item.episode_id == target.episode_id
            ),
            None,
        )
        expected_token = _version_token(version)
        if (
            revision is None
            and isinstance(version, DatasetVersionRef)
            and isinstance(source, ContinuousEpisodeProjectionSourceV1)
        ):
            # Preserve already published projections from the older local-ID
            # scheme when recovering a lost receipt. New recordings use the
            # recording-qualified rollout identity, so episode_0001 cannot clash.
            revision = next(
                (
                    item
                    for item in persisted.content_snapshot.revision_refs
                    if item.episode_id == source.episode_id
                    and item.content_sha256 == source.source_sha256
                    and item.revision_id
                    == stable_id("revision", source.episode_id, source.source_sha256)
                ),
                None,
            )
            if revision is not None:
                target = target.model_copy(
                    update={"episode_id": revision.episode_id, "revision_id": revision.revision_id}
                )
        if (
            persisted.version_id != target.version_id
            or revision is None
            or revision.revision_id != target.revision_id
            or revision.content_sha256 != _revision_hash(source, version, target.episode_id)
            or persisted.version_token != expected_token
        ):
            raise DatasetIngestProjectionConflict(
                "an existing Dataset version disagrees with the "
                + ("Episode" if isinstance(version, CollectionVersion) else "Lance")
                + " commit"
            )
        key = (
            source.organization_id,
            source.project_id,
            source.region_code,
            target.dataset_id,
            target.version_id,
        )
        cursor.execute(
            """
            SELECT
                EXISTS (
                    SELECT 1 FROM dataset_registry.dataset_version_content_projections
                     WHERE organization_id = %s AND project_id = %s AND region_code = %s
                       AND dataset_id = %s AND version_id = %s
                ),
                EXISTS (
                    SELECT 1 FROM dataset_registry.dataset_version_episodes
                     WHERE organization_id = %s AND project_id = %s AND region_code = %s
                       AND dataset_id = %s AND version_id = %s AND episode_id = %s
                ),
                EXISTS (
                    SELECT 1 FROM dataset_registry.dataset_version_episode_revisions
                     WHERE organization_id = %s AND project_id = %s AND region_code = %s
                       AND dataset_id = %s AND version_id = %s AND revision_id = %s
                ),
                EXISTS (
                    SELECT 1 FROM dataset_registry.dataset_version_schema_summaries
                     WHERE organization_id = %s AND project_id = %s AND region_code = %s
                       AND dataset_id = %s AND version_id = %s
                ),
                EXISTS (
                    SELECT 1 FROM dataset_registry.dataset_version_schema_details
                     WHERE organization_id = %s AND project_id = %s AND region_code = %s
                       AND dataset_id = %s AND version_id = %s
                ),
                EXISTS (
                    SELECT 1 FROM dataset_registry.dataset_version_source_provenance
                     WHERE organization_id = %s AND project_id = %s AND region_code = %s
                       AND dataset_id = %s AND version_id = %s AND provenance_id = %s
                ),
                EXISTS (
                    SELECT 1 FROM dataset_registry.dataset_version_capacity_facts
                     WHERE organization_id = %s AND project_id = %s AND region_code = %s
                       AND dataset_id = %s AND version_id = %s
                ),
                EXISTS (
                    SELECT 1 FROM dataset_registry.dataset_version_manifest_entries
                     WHERE organization_id = %s AND project_id = %s AND region_code = %s
                       AND dataset_id = %s AND version_id = %s AND revision_id = %s
                ),
                EXISTS (
                    SELECT 1 FROM dataset_registry.dataset_detail_facts
                     WHERE organization_id = %s AND project_id = %s AND region_code = %s
                       AND dataset_id = %s
                )
            """,
            (
                *key,
                *key,
                target.episode_id,
                *key,
                target.revision_id,
                *key,
                *key,
                *key,
                stable_id("provenance", source.data_package_id),
                *key,
                *key,
                target.revision_id,
                *key[:-1],
            ),
        )
        completeness = cursor.fetchone()
        if completeness is None or not all(bool(value) for value in completeness):
            raise DatasetIngestProjectionConflict(
                "an existing Dataset version has an incomplete product projection"
            )
        return target

    @staticmethod
    def assert_task_dataset(
        cursor: Any,
        *,
        source: IngestProjectionSourceV1
        | ContinuousEpisodeProjectionSourceV1
        | TagEpisodeProjectionSource,
        collection_task_id: str,
        dataset_id: str,
    ) -> None:
        cursor.execute(
            """
            SELECT dataset_id
              FROM collection_tasks.collection_tasks
             WHERE organization_id = %s AND project_id = %s
               AND collection_task_id = %s
            """,
            (source.organization_id, source.project_id, collection_task_id),
        )
        raw = cursor.fetchone()
        if raw is None or str(raw[0]) != dataset_id:
            raise DatasetIngestProjectionConflict(
                "the Dataset does not belong to the Manifest collection task"
            )

    def write(
        self,
        cursor: Any,
        *,
        source: (
            IngestProjectionSourceV1
            | ContinuousEpisodeProjectionSourceV1
            | TagEpisodeProjectionSource
        ),
        alignment: AlignmentInputV1,
        schema_snapshot_id: str,
        frequency_hz: float,
        version: DatasetVersionRef | CollectionVersion,
        ready: DerivedReadyV1 | EpisodeDerivedReady,
        target: DatasetIngestViewerTarget,
        facts: ProjectionFacts,
        media_artifacts: Sequence[AlignedMediaArtifactV1],
        derived_streams: tuple[DatasetPageEpisodeStream, ...] | None = None,
        source_provenance: DatasetPageSourceProvenance | None = None,
        entry_size_bytes: int | None = None,
    ) -> None:
        scope = DatasetPageScope(
            organization_id=source.organization_id,
            project_id=source.project_id,
            region_code=source.region_code,
        )
        previous_projection, previous_refs, previous_index, is_update, carried_duration_ns = (
            self._previous_snapshot_summary(
                cursor,
                scope=scope,
                dataset_id=target.dataset_id,
                version=version,
                committed_rollout_count=len(version.committed_rollouts),
                target_episode_id=target.episode_id,
            )
        )
        if derived_streams is not None:
            streams = derived_streams
        elif isinstance(version, CollectionVersion):
            if not isinstance(ready, EpisodeDerivedReady):
                raise DatasetIngestProjectionConflict(
                    "collection projection requires Episode readiness"
                )
            streams = self._package_streams(
                alignment=alignment,
                camera_topics=facts.camera_topics,
                ready=ready,
                frequency_hz=frequency_hz,
                media_artifacts=media_artifacts,
            )
        else:
            if not isinstance(ready, DerivedReadyV1):
                raise DatasetIngestProjectionConflict("legacy projection requires Lance readiness")
            streams = self._streams(
                alignment=alignment,
                camera_topics=facts.camera_topics,
                ready=ready,
                frequency_hz=frequency_hz,
                media_artifacts=media_artifacts,
            )
        revision_hash = _revision_hash(source, version, target.episode_id)
        current_ref = DatasetPageRevisionSnapshotReference(
            episode_id=target.episode_id,
            revision_id=target.revision_id,
            ordinal=previous_index,
            content_sha256=revision_hash,
        )
        current_episode = DatasetPageEpisodeRecord(
            scope=scope,
            dataset_id=target.dataset_id,
            version_id=target.version_id,
            episode_id=target.episode_id,
            storage_region_code=scope.region_code,
            selected_revision=current_ref,
            included=True,
            success_state="SUCCEEDED",
            task=facts.collection_task_id,
            robot_id=facts.robot_id,
            review_status=None,
            review_finding_count="0",
            started_at=facts.started_at,
            started_at_ns=str(alignment.start_ns),
            has_finding=False,
            change_type="DERIVED" if isinstance(source, TagEpisodeProjectionSource) else "INGESTED",
        )
        current_revision = DatasetPageEpisodeRevision(
            scope=scope,
            dataset_id=target.dataset_id,
            version_id=target.version_id,
            episode_id=target.episode_id,
            revision_id=target.revision_id,
            ordinal=current_ref.ordinal,
            content_sha256=revision_hash,
            started_at_ns=str(alignment.start_ns),
            duration_ns=str(alignment.end_ns - alignment.start_ns),
            streams=streams,
        )
        revision_refs = tuple(
            sorted(
                (
                    *(item for item in previous_refs if item.episode_id != target.episode_id),
                    current_ref,
                ),
                key=lambda item: item.ordinal,
            )
        )
        episode_count = len(revision_refs)
        if isinstance(version, CollectionVersion) and tuple(
            item.episode_id for item in revision_refs
        ) != tuple(e.identity.episode_id for e in version.episodes):
            raise DatasetIngestProjectionConflict("product Episode set differs from the collection")
        schema_channels = self._version_schema_channels(
            cursor,
            scope=scope,
            dataset_id=target.dataset_id,
            version=version,
            previous_projection=previous_projection,
            is_update=is_update,
            current_revision=current_revision,
        )
        schema_ref = DatasetPageContentReference(
            reference_type="DATASET_SCHEMA",
            reference_id=schema_snapshot_id,
            reference_version=str(ready.dataset_version),
            sha256=version.schema_fingerprint,
        )
        source_ref = DatasetPageContentReference(
            reference_type="SOURCE_MANIFEST",
            reference_id=source.data_package_id,
            reference_version="1",
            sha256=source.manifest_fingerprint,
        )
        source_refs = self._source_refs(previous_projection, source_ref)
        snapshot_payload = {
            "revision_refs": [item.model_dump(mode="json") for item in revision_refs],
            "schema_ref": schema_ref.model_dump(mode="json"),
            "source_manifest_refs": [item.model_dump(mode="json") for item in source_refs],
        }
        content_snapshot = DatasetPageContentSnapshot(
            content_snapshot_id=(
                version.collection_version_id
                if isinstance(version, CollectionVersion)
                else f"lance-snapshot-{ready.dataset_version}"
            ),
            content_snapshot_hash=canonical_hash(snapshot_payload),
            revision_refs=revision_refs,
            schema_ref=schema_ref,
            source_manifest_refs=source_refs,
        )
        current_entry = DatasetPageManifestEntry(
            entry_id=f"entry-{current_revision.revision_id}",
            episode_id=current_revision.episode_id,
            revision_id=current_revision.revision_id,
            role="REVISION",
            size_bytes=str(
                facts.source_size_bytes if entry_size_bytes is None else entry_size_bytes
            ),
            sha256=current_revision.content_sha256,
            safe_locator=f"episode:{current_revision.episode_id}",
        )
        manifest_sha256, manifest_entry_count = self._manifest_summary_and_validate(
            cursor,
            scope=scope,
            dataset_id=target.dataset_id,
            version=version,
            current=current_entry,
        )
        manifest_summary = DatasetPageManifestSummary(
            manifest_id=(
                f"manifest-{version.collection_version_id}"
                if isinstance(version, CollectionVersion)
                else f"manifest-lance-{ready.dataset_version}"
            ),
            format_version="dataset-manifest/v1",
            canonicalization="rfc8785-json",
            sha256=manifest_sha256,
            entry_count=str(manifest_entry_count),
        )
        page_version = DatasetPageReadyVersion(
            scope=scope,
            dataset_id=target.dataset_id,
            version_id=target.version_id,
            display_version=f"v{ready.dataset_version}",
            kind="RAW",
            created_at=version.created_at,
            etag=ResourceVersion().etag,
            version_token=_version_token(version),
            status="READY",
            published_at=version.created_at,
            content_snapshot=content_snapshot,
            manifest=manifest_summary,
        )
        content_projection = DatasetPageVersionContentProjection(
            scope=scope,
            dataset_id=target.dataset_id,
            version_id=target.version_id,
            content_snapshot=content_snapshot,
            manifest=manifest_summary,
            operational_revision=_operational_revision(version),
        )
        record = self._dataset_record(
            cursor,
            scope=scope,
            dataset_id=target.dataset_id,
            collection_task_id=facts.collection_task_id,
            robot_id=facts.robot_id,
            version=page_version,
            channels=tuple(channel.name for channel in schema_channels),
            episode_count=episode_count,
        )
        self._put_dataset(cursor, record)
        self._put_version(cursor, page_version)
        self._put_content(cursor, content_projection)
        if previous_projection is not None:
            self._copy_previous_episodes(
                cursor,
                scope=scope,
                dataset_id=target.dataset_id,
                previous_version_id=previous_projection.version_id,
                version_id=target.version_id,
                exclude_episode_id=target.episode_id,
            )
        self._put_episode(cursor, current_episode)
        if previous_projection is not None:
            self._copy_previous_revisions(
                cursor,
                scope=scope,
                dataset_id=target.dataset_id,
                previous_version_id=previous_projection.version_id,
                version_id=target.version_id,
                exclude_episode_id=target.episode_id,
            )
        self._put_revision(cursor, current_revision)
        if version.version > 1:
            self._copy_previous_manifest_entries(
                cursor,
                scope=scope,
                dataset_id=target.dataset_id,
                previous_version_id=_previous_id(version),
                version_id=target.version_id,
                exclude_episode_id=target.episode_id,
            )
        self._put_manifest_entry(
            cursor,
            DatasetPageVersionManifestEntryRecord(
                scope=scope,
                dataset_id=target.dataset_id,
                version_id=target.version_id,
                entry=current_entry,
            ),
        )

        schema_summary = DatasetPageVersionSchemaSummary(
            scope=scope,
            dataset_id=target.dataset_id,
            version_id=target.version_id,
            schema_snapshot=schema_ref,
            channel_count=str(len(schema_channels)),
        )
        schema_detail = DatasetPageVersionSchemaDetail(
            scope=scope,
            dataset_id=target.dataset_id,
            version_id=target.version_id,
            schema_snapshot=schema_ref,
            channel_count=str(len(schema_channels)),
            channels=schema_channels,
        )
        self._put_schema(cursor, schema_summary, schema_detail)
        provenance = source_provenance or DatasetPageSourceProvenance(
            scope=scope,
            dataset_id=target.dataset_id,
            version_id=target.version_id,
            storage_region_code=scope.region_code,
            provenance_id=stable_id("provenance", source.data_package_id),
            upload_id=facts.upload_id,
            source_id=facts.robot_id,
            source_display_name=facts.robot_id,
            source_manifest_id=source.data_package_id,
            source_manifest_sha256=source.manifest_fingerprint,
            verified_object_set_hash=source.source_sha256,
            registered_at=version.created_at,
        )
        same_upload_count = self._copy_and_validate_provenance(
            cursor,
            scope=scope,
            dataset_id=target.dataset_id,
            version=version,
            current=provenance,
            expected_sources=()
            if previous_projection is None
            else previous_projection.content_snapshot.source_manifest_refs,
            facts_upload_id=facts.upload_id,
        )
        self._put_provenance(cursor, provenance)
        source_increment = facts.source_size_bytes
        if previous_projection is not None and any(
            ref.reference_id == source.data_package_id
            for ref in previous_projection.content_snapshot.source_manifest_refs
        ):
            source_increment = 0
        if (
            isinstance(source, IngestProjectionSourceV1)
            and source.lerobot is not None
            and same_upload_count > 1
        ):
            source_increment = 0  # All Episodes reference the same immutable Raw folder.
        source_bytes = (
            self._source_bytes(
                cursor,
                scope,
                target.dataset_id,
                version,
            )
            + source_increment
        )
        capacity = DatasetPageVersionCapacityFacts(
            scope=scope,
            dataset_id=target.dataset_id,
            version_id=target.version_id,
            state="PARTIAL",
            source_bytes=str(source_bytes),
            required_physical_bytes=None,
            actual_oss_bytes=None,
            calculated_at=version.created_at,
            basis_revision=_operational_revision(version),
        )
        self._put_capacity(cursor, capacity)
        detail_facts = DatasetPageDetailFacts(
            scope=scope,
            dataset_id=target.dataset_id,
            summary=DatasetPageDetailSummary(
                episode_count=str(episode_count),
                effective_duration_ns=str(carried_duration_ns + int(current_revision.duration_ns)),
                source_bytes=str(source_bytes),
                required_physical_bytes="0",
                actual_oss_bytes=None,
                pending_review_version_count="0",
                returned_version_count="0",
                actionable_draft_count="0",
                calculated_at=version.created_at,
                calculation_state="PARTIAL",
            ),
        )
        self._put_facts(cursor, detail_facts)
        PostgresDatasetPageRepository._insert_audit(
            cursor,
            DatasetPageAuditEvent(
                project_id=scope.project_id,
                region_code=scope.region_code,
                actor_id="hc-data-worker",
                action="dataset.tag_episode.projected"
                if isinstance(source, TagEpisodeProjectionSource)
                else "dataset.ingest_version.projected",
                resource_id=target.version_id,
                request_id=current_request_context().request_id,
                outcome="SUCCEEDED",
                occurred_at=datetime.now(timezone.utc),
                after_hash=canonical_hash(page_version.model_dump(mode="json")),
                details={
                    "dataset_id": target.dataset_id,
                    "episode_id": target.episode_id,
                    "revision_id": target.revision_id,
                    "stream_count": len(streams),
                },
            ),
        )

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

    @staticmethod
    def _dataset_record(
        cursor: Any,
        *,
        scope: DatasetPageScope,
        dataset_id: str,
        collection_task_id: str,
        robot_id: str,
        version: DatasetPageReadyVersion,
        channels: tuple[str, ...],
        episode_count: int,
    ) -> DatasetPageRecord:
        cursor.execute(
            """
            SELECT dataset_document
              FROM dataset_registry.datasets
            WHERE organization_id = %s AND project_id = %s AND region_code = %s
               AND dataset_id = %s
             FOR UPDATE
            """,
            (
                scope.organization_id,
                scope.project_id,
                scope.region_code,
                dataset_id,
            ),
        )
        raw = cursor.fetchone()
        if raw is None:
            return DatasetPageRecord(
                scope=scope,
                dataset_id=dataset_id,
                name=f"Dataset {dataset_id}",
                description="由采集上传与质检流水线自动登记。",
                availability="ACTIVE",
                owner=DatasetPageActor(id="hc-data-worker", display_name="数据处理服务"),
                created_at=version.created_at,
                updated_at=version.created_at,
                activity_at=version.created_at,
                etag=ResourceVersion().etag,
                metadata=DatasetPageMetadata(
                    robot_id=robot_id,
                    collection_task_id=collection_task_id,
                    task=collection_task_id,
                    asset_state="READY",
                    storage_class="STANDARD",
                    channels=channels,
                ),
                episode_count=str(episode_count),
                # Ingest creates an INTERNAL working snapshot.  It must not be
                # advertised as the dataset's manually published version.
                current_ready_version=None,
            )
        existing = DatasetPageRecord.model_validate(_row_document(raw))
        resource_version = ResourceVersion.from_etag(existing.etag)
        metadata = existing.metadata.model_copy(
            update={
                "robot_id": existing.metadata.robot_id or robot_id,
                "collection_task_id": existing.metadata.collection_task_id or collection_task_id,
                "task": existing.metadata.task or collection_task_id,
                "asset_state": "READY",
                "channels": tuple(dict.fromkeys((*existing.metadata.channels, *channels))),
            }
        )
        return existing.model_copy(
            update={
                "updated_at": version.created_at,
                "activity_at": version.created_at,
                "etag": ResourceVersion(resource_version.value + 1).etag,
                "metadata": metadata,
                "episode_count": str(episode_count),
                # Preserve the last business release while the internal Lance
                # working snapshot advances.
                "current_ready_version": existing.current_ready_version,
            }
        )

    @staticmethod
    def _put_dataset(cursor: Any, record: DatasetPageRecord) -> None:
        metadata = record.metadata
        cursor.execute(
            """
            INSERT INTO dataset_registry.datasets (
                organization_id, project_id, region_code, dataset_id, folder_path,
                name, description,
                labels, availability, owner_id, owner_display_name, robot_model_id, robot_id,
                collection_task_id, task, scene, asset_state, storage_class, channels,
                episode_count,
                pending_review_version_count, returned_version_count, actionable_draft_count,
                version, dataset_document, created_at, updated_at, activity_at
            ) VALUES (
                %s, %s, %s, %s, %s::text[], %s, %s, %s::jsonb,
                %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s
            ) ON CONFLICT (organization_id, project_id, region_code, dataset_id) DO UPDATE SET
                folder_path = EXCLUDED.folder_path, name = EXCLUDED.name,
                description = EXCLUDED.description, labels = EXCLUDED.labels,
                availability = EXCLUDED.availability, owner_id = EXCLUDED.owner_id,
                owner_display_name = EXCLUDED.owner_display_name,
                robot_model_id = EXCLUDED.robot_model_id, robot_id = EXCLUDED.robot_id,
                collection_task_id = EXCLUDED.collection_task_id,
                task = EXCLUDED.task, scene = EXCLUDED.scene, asset_state = EXCLUDED.asset_state,
                storage_class = EXCLUDED.storage_class, channels = EXCLUDED.channels,
                episode_count = EXCLUDED.episode_count,
                pending_review_version_count = EXCLUDED.pending_review_version_count,
                returned_version_count = EXCLUDED.returned_version_count,
                actionable_draft_count = EXCLUDED.actionable_draft_count,
                version = EXCLUDED.version, dataset_document = EXCLUDED.dataset_document,
                updated_at = EXCLUDED.updated_at, activity_at = EXCLUDED.activity_at
            """,
            (
                record.scope.organization_id,
                record.scope.project_id,
                record.scope.region_code,
                record.dataset_id,
                list(record.folder_path),
                record.name,
                record.description,
                _document(list(record.labels)),
                record.availability,
                record.owner.id,
                record.owner.display_name,
                metadata.robot_model_id,
                metadata.robot_id,
                metadata.collection_task_id,
                metadata.task,
                metadata.scene,
                metadata.asset_state,
                metadata.storage_class,
                _document(list(metadata.channels)),
                int(record.episode_count),
                int(record.pending_review_version_count),
                int(record.returned_version_count),
                int(record.actionable_draft_count),
                ResourceVersion.from_etag(record.etag).value,
                _document(record),
                record.created_at,
                record.updated_at,
                record.activity_at,
            ),
        )

    @staticmethod
    def _put_version(cursor: Any, version: DatasetPageReadyVersion) -> None:
        cursor.execute(
            """
            INSERT INTO dataset_registry.dataset_versions (
                organization_id, project_id, region_code, dataset_id, version_id,
                display_version, version_kind, version_status, created_at, published_at,
                version_document, version_scope
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, 'INTERNAL')
            """,
            (
                version.scope.organization_id,
                version.scope.project_id,
                version.scope.region_code,
                version.dataset_id,
                version.version_id,
                version.display_version,
                version.kind,
                version.status,
                version.created_at,
                version.published_at,
                _document(version),
            ),
        )

    @staticmethod
    def _put_content(cursor: Any, value: DatasetPageVersionContentProjection) -> None:
        cursor.execute(
            """
            INSERT INTO dataset_registry.dataset_version_content_projections (
                organization_id, project_id, region_code, dataset_id, version_id,
                content_snapshot_id, content_snapshot_hash, manifest_id, manifest_sha256,
                operational_revision, content_document
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
            """,
            (
                value.scope.organization_id,
                value.scope.project_id,
                value.scope.region_code,
                value.dataset_id,
                value.version_id,
                value.content_snapshot.content_snapshot_id,
                value.content_snapshot.content_snapshot_hash,
                value.manifest.manifest_id,
                value.manifest.sha256,
                value.operational_revision,
                _document(value),
            ),
        )

    @staticmethod
    def _put_episode(cursor: Any, value: DatasetPageEpisodeRecord) -> None:
        cursor.execute(
            """
            INSERT INTO dataset_registry.dataset_version_episodes (
                organization_id, project_id, region_code, dataset_id, version_id, episode_id,
                storage_region_code, revision_id, ordinal, started_at, started_at_ns,
                included, success_state,
                task, robot_id, review_status, review_finding_count, has_finding, change_type,
                episode_document
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                      %s, %s, %s, %s, %s::jsonb)
            """,
            (
                value.scope.organization_id,
                value.scope.project_id,
                value.scope.region_code,
                value.dataset_id,
                value.version_id,
                value.episode_id,
                value.storage_region_code,
                value.selected_revision.revision_id,
                value.selected_revision.ordinal,
                value.started_at,
                int(value.started_at_ns),
                value.included,
                value.success_state,
                value.task,
                value.robot_id,
                value.review_status,
                int(value.review_finding_count or "0"),
                value.has_finding,
                value.change_type,
                _document(value),
            ),
        )

    @staticmethod
    def _put_revision(cursor: Any, value: DatasetPageEpisodeRevision) -> None:
        cursor.execute(
            """
            INSERT INTO dataset_registry.dataset_version_episode_revisions (
                organization_id, project_id, region_code, dataset_id, version_id,
                episode_id, revision_id, ordinal, revision_document
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
            """,
            (
                value.scope.organization_id,
                value.scope.project_id,
                value.scope.region_code,
                value.dataset_id,
                value.version_id,
                value.episode_id,
                value.revision_id,
                value.ordinal,
                _document(value),
            ),
        )

    @staticmethod
    def _put_manifest_entry(cursor: Any, value: DatasetPageVersionManifestEntryRecord) -> None:
        entry = value.entry
        cursor.execute(
            """
            INSERT INTO dataset_registry.dataset_version_manifest_entries (
                organization_id, project_id, region_code, dataset_id, version_id,
                entry_id, episode_id, revision_id, entry_role, size_bytes, entry_document
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
            """,
            (
                value.scope.organization_id,
                value.scope.project_id,
                value.scope.region_code,
                value.dataset_id,
                value.version_id,
                entry.entry_id,
                entry.episode_id,
                entry.revision_id,
                entry.role,
                int(entry.size_bytes),
                _document(entry),
            ),
        )

    @staticmethod
    def _put_schema(
        cursor: Any,
        summary: DatasetPageVersionSchemaSummary,
        detail: DatasetPageVersionSchemaDetail,
    ) -> None:
        cursor.execute(
            """
            INSERT INTO dataset_registry.dataset_version_schema_summaries (
                organization_id, project_id, region_code, dataset_id, version_id,
                schema_snapshot_id, channel_count, schema_document
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb)
            """,
            (
                summary.scope.organization_id,
                summary.scope.project_id,
                summary.scope.region_code,
                summary.dataset_id,
                summary.version_id,
                summary.schema_snapshot.reference_id,
                int(summary.channel_count or "0"),
                _document(summary),
            ),
        )
        cursor.execute(
            """
            INSERT INTO dataset_registry.dataset_version_schema_details (
                organization_id, project_id, region_code, dataset_id, version_id,
                schema_snapshot_id, channel_count, schema_document
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb)
            """,
            (
                detail.scope.organization_id,
                detail.scope.project_id,
                detail.scope.region_code,
                detail.dataset_id,
                detail.version_id,
                detail.schema_snapshot.reference_id,
                int(detail.channel_count),
                _document(detail),
            ),
        )

    @staticmethod
    def _put_provenance(cursor: Any, value: DatasetPageSourceProvenance) -> None:
        cursor.execute(
            """
            INSERT INTO dataset_registry.dataset_version_source_provenance (
                organization_id, project_id, region_code, dataset_id, version_id,
                provenance_id, storage_region_code, upload_id, source_id, source_display_name,
                source_manifest_id, registered_at, provenance_document
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
            """,
            (
                value.scope.organization_id,
                value.scope.project_id,
                value.scope.region_code,
                value.dataset_id,
                value.version_id,
                value.provenance_id,
                value.storage_region_code,
                value.upload_id,
                value.source_id,
                value.source_display_name,
                value.source_manifest_id,
                value.registered_at,
                _document(value),
            ),
        )

    @staticmethod
    def _source_bytes(
        cursor: Any,
        scope: DatasetPageScope,
        dataset_id: str,
        version: DatasetVersionRef | CollectionVersion,
    ) -> int:
        if version.version == 1:
            return 0
        cursor.execute(
            """
            SELECT (capacity_document ->> 'source_bytes')::numeric
              FROM dataset_registry.dataset_version_capacity_facts
             WHERE organization_id = %s AND project_id = %s AND region_code = %s
               AND dataset_id = %s AND version_id = %s
            """,
            (
                scope.organization_id,
                scope.project_id,
                scope.region_code,
                dataset_id,
                _previous_id(version),
            ),
        )
        raw = cursor.fetchone()
        if raw is None or raw[0] is None:
            raise DatasetIngestProjectionConflict(
                "the preceding Dataset snapshot has incomplete capacity facts"
            )
        return int(raw[0])

    @staticmethod
    def _put_capacity(cursor: Any, value: DatasetPageVersionCapacityFacts) -> None:
        cursor.execute(
            """
            INSERT INTO dataset_registry.dataset_version_capacity_facts (
                organization_id, project_id, region_code, dataset_id, version_id,
                capacity_state, calculated_at, capacity_document
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb)
            """,
            (
                value.scope.organization_id,
                value.scope.project_id,
                value.scope.region_code,
                value.dataset_id,
                value.version_id,
                value.state,
                value.calculated_at,
                _document(value),
            ),
        )

    @staticmethod
    def _put_facts(cursor: Any, value: DatasetPageDetailFacts) -> None:
        summary = value.summary
        cursor.execute(
            """
            INSERT INTO dataset_registry.dataset_detail_facts (
                organization_id, project_id, region_code, dataset_id, episode_count,
                effective_duration_ns, source_bytes, required_physical_bytes,
                actual_oss_bytes, pending_review_version_count, returned_version_count,
                actionable_draft_count, calculation_state, calculated_at, fact_document
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
            ON CONFLICT (organization_id, project_id, region_code, dataset_id) DO UPDATE SET
                episode_count = EXCLUDED.episode_count,
                effective_duration_ns = EXCLUDED.effective_duration_ns,
                source_bytes = EXCLUDED.source_bytes,
                required_physical_bytes = EXCLUDED.required_physical_bytes,
                actual_oss_bytes = EXCLUDED.actual_oss_bytes,
                pending_review_version_count = EXCLUDED.pending_review_version_count,
                returned_version_count = EXCLUDED.returned_version_count,
                actionable_draft_count = EXCLUDED.actionable_draft_count,
                calculation_state = EXCLUDED.calculation_state,
                calculated_at = EXCLUDED.calculated_at,
                fact_document = EXCLUDED.fact_document
            """,
            (
                value.scope.organization_id,
                value.scope.project_id,
                value.scope.region_code,
                value.dataset_id,
                int(summary.episode_count),
                int(summary.effective_duration_ns),
                int(summary.source_bytes),
                int(summary.required_physical_bytes),
                None if summary.actual_oss_bytes is None else int(summary.actual_oss_bytes),
                int(summary.pending_review_version_count),
                int(summary.returned_version_count),
                int(summary.actionable_draft_count),
                summary.calculation_state,
                summary.calculated_at,
                _document(value),
            ),
        )
