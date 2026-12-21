"""Transactional SQL record and table writers for DatasetProjectionWriter."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from hc_data_platform.episode_store.catalog_models import CollectionVersion
from hc_data_platform.data_formats.catalog_models import DatasetVersionRef
from hc_data_platform.security.versioning import ResourceVersion

from ..models import (
    DatasetPageActor,
    DatasetPageDetailFacts,
    DatasetPageEpisodeRecord,
    DatasetPageEpisodeRevision,
    DatasetPageMetadata,
    DatasetPageReadyVersion,
    DatasetPageRecord,
    DatasetPageScope,
    DatasetPageSourceProvenance,
    DatasetPageVersionCapacityFacts,
    DatasetPageVersionContentProjection,
    DatasetPageVersionManifestEntryRecord,
    DatasetPageVersionSchemaDetail,
    DatasetPageVersionSchemaSummary,
)
from ..projection_models import (
    DatasetIngestProjectionConflict,
    _document,
    _previous_id,
    _row_document,
)

if TYPE_CHECKING:
    pass


class _DatasetProjectionSqlMixin:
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
