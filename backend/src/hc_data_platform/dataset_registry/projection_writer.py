"""Shared transactional SQL writer for immutable dataset product projections."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from hc_data_platform.aligned_media.models import (
    AlignedMediaArtifactV1,
)
from hc_data_platform.alignment.models import AlignmentInputV1
from hc_data_platform.core.context import current_request_context
from hc_data_platform.episode_store.catalog_models import CollectionVersion, EpisodeDerivedReady
from hc_data_platform.data_formats.catalog_models import DatasetVersionRef, DerivedReadyV1
from hc_data_platform.security.audit import canonical_hash
from hc_data_platform.security.versioning import ResourceVersion
from hc_data_platform.workflow.models import (
    ContinuousEpisodeProjectionSourceV1,
    IngestProjectionSourceV1,
)

from .models import (
    DatasetIngestViewerTarget,
    DatasetPageContentReference,
    DatasetPageContentSnapshot,
    DatasetPageDetailFacts,
    DatasetPageDetailSummary,
    DatasetPageEpisodeRecord,
    DatasetPageEpisodeRevision,
    DatasetPageEpisodeStream,
    DatasetPageManifestEntry,
    DatasetPageManifestSummary,
    DatasetPageReadyVersion,
    DatasetPageRevisionSnapshotReference,
    DatasetPageScope,
    DatasetPageSourceProvenance,
    DatasetPageVersionCapacityFacts,
    DatasetPageVersionContentProjection,
    DatasetPageVersionManifestEntryRecord,
    DatasetPageVersionSchemaDetail,
    DatasetPageVersionSchemaSummary,
)
from .projection_models import (
    DatasetIngestProjectionConflict,
    ProjectionFacts,
    TagEpisodeProjectionSource,
    _operational_revision,
    _previous_id,
    _revision_hash,
    _row_document,
    _version_token,
    stable_id,
)
from .projection_ports import ProjectionFiles
from .repository import DatasetPageAuditEvent, PostgresDatasetPageRepository

if TYPE_CHECKING:
    from hc_data_platform.episode_store.reader import PackageStepReaderPort
from .internal.projection_sql import _DatasetProjectionSqlMixin
from .internal.projection_streams import _DatasetProjectionStreamsMixin


class DatasetProjectionWriter(_DatasetProjectionStreamsMixin, _DatasetProjectionSqlMixin):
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
