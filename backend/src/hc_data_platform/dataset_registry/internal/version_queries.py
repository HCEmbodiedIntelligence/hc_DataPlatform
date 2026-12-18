"""Version-level read and catalog query methods for DatasetPageService."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Literal, TypeVar

from hc_data_platform.core.errors import problem
from hc_data_platform.security.auth import AuthContext

from ..models import (
    DatasetPageBootstrapData,
    DatasetPageBootstrapEnvelope,
    DatasetPageCurrentReadyVersion,
    DatasetPageDetailFacts,
    DatasetPageDetailSummary,
    DatasetPageOperationalInventoryEnvelope,
    DatasetPageRecord,
    DatasetPageRequiredStorageEnvelope,
    DatasetPageScope,
    DatasetPageSourceProvenance,
    DatasetPageSourceProvenanceListEnvelope,
    DatasetPageVersion,
    DatasetPageVersionBootstrapData,
    DatasetPageVersionBootstrapEnvelope,
    DatasetPageVersionCapacityEnvelope,
    DatasetPageVersionListEnvelope,
    DatasetPageVersionManifestEnvelope,
    DatasetPageVersionSchema,
    DatasetPageVersionSchemaEnvelope,
    DatasetPageVersionSchemaSummaryEnvelope,
)
from ..repository import (
    DatasetPageSourceProvenanceFilters,
    DatasetPageVersionFilters,
)

Clock = Callable[[], datetime]
DatasetSort = Literal[
    "activity_at:desc,dataset_id:desc",
    "created_at:desc,dataset_id:desc",
    "name:asc,dataset_id:asc",
]
DatasetVersionSort = Literal[
    "created_at:desc,version_id:desc",
    "created_at:asc,version_id:asc",
    "display_version:desc,version_id:desc",
    "display_version:asc,version_id:asc",
]
DatasetSourceProvenanceSort = Literal[
    "registered_at:desc,provenance_id:desc",
    "registered_at:asc,provenance_id:asc",
    "source_display_name:asc,provenance_id:asc",
]
DatasetEpisodeSort = Literal[
    "ordinal:asc,episode_id:asc",
    "started_at_ns:desc,episode_id:desc",
    "started_at_ns:asc,episode_id:asc",
]
ProjectionRecord = TypeVar("ProjectionRecord")


from ..query_helpers import (
    DatasetPageApproveReviewOutcome as DatasetPageApproveReviewOutcome,
)
from ..query_helpers import (
    DatasetPageAsyncJobOutcome as DatasetPageAsyncJobOutcome,
)
from ..query_helpers import (
    DatasetPageMutationOutcome as DatasetPageMutationOutcome,
)
from ..query_helpers import (
    DatasetPageReturnReviewOutcome as DatasetPageReturnReviewOutcome,
)
from ..query_helpers import (
    _projection_snapshot_id,
    _require_page_limit,
    _source_provenance_filters_document,
    _validated_source_provenance_filters,
    _validated_version_filters,
    _version_filters_document,
)


class _DatasetVersionQueryMixin:
    def bootstrap(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        dataset_id: str,
        request_id: str,
    ) -> DatasetPageBootstrapEnvelope:
        scope = self._authorize("dataset.read", 
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )
        record = self._required_dataset(scope=scope, dataset_id=dataset_id)
        versions = self._repository.list_versions(
            scope=scope,
            dataset_id=dataset_id,
            filters=DatasetPageVersionFilters(),
        )
        working_version_id = self._repository.working_version_id(scope=scope, dataset_id=dataset_id)
        facts = self._repository.detail_facts(scope=scope, dataset_id=dataset_id)
        now = self._clock()
        self._audit(
            auth=auth,
            scope=scope,
            action="dataset.bootstrap_viewed",
            resource_id=dataset_id,
            request_id=request_id,
            outcome="SUCCEEDED",
            details={"version_count": len(versions), "has_detail_facts": facts is not None},
        )
        return DatasetPageBootstrapEnvelope(
            data=DatasetPageBootstrapData(
                scope=scope,
                dataset=self._dataset(record, auth),
                current_ready_version=self._current_ready_version(versions),
                working_version_id=working_version_id,
                suggested_version_id=(self._suggested_version_id(versions) or working_version_id),
                summary=self._detail_summary(record=record, facts=facts),
            ),
            meta=self._meta(request_id=request_id, now=now),
        )

    def list_versions(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        dataset_id: str,
        filters: DatasetPageVersionFilters,
        sort: DatasetVersionSort,
        after: str | None,
        before: str | None,
        limit: int,
        request_id: str,
    ) -> DatasetPageVersionListEnvelope:
        scope = self._authorize("dataset_version.read", 
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )
        self._required_dataset(scope=scope, dataset_id=dataset_id)
        normalized = _validated_version_filters(filters)
        _require_page_limit(limit, allowed={10, 20, 50})
        records = self._sort_versions(
            self._repository.list_versions(
                scope=scope,
                dataset_id=dataset_id,
                filters=normalized,
            ),
            sort,
        )
        visible, page_info = self._projection_page(
            records,
            kind="p06-versions",
            scope=scope,
            filters=_version_filters_document(normalized),
            sort=sort,
            after=after,
            before=before,
            limit=limit,
            identifier=lambda item: item.version_id,
        )
        now = self._clock()
        self._audit(
            auth=auth,
            scope=scope,
            action="dataset.versions_listed",
            resource_id=dataset_id,
            request_id=request_id,
            outcome="SUCCEEDED",
            details={"result_count": len(visible)},
        )
        return DatasetPageVersionListEnvelope(
            items=visible,
            page_info=page_info,
            snapshot_at=now,
            snapshot_id=_projection_snapshot_id(
                kind="p06-versions",
                filters=_version_filters_document(normalized),
                identifiers=tuple(f"{item.version_id}:{item.etag}" for item in records),
            ),
            scope=scope,
            request_id=request_id,
        )

    def schema_summary(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        dataset_id: str,
        version_id: str,
        request_id: str,
    ) -> DatasetPageVersionSchemaSummaryEnvelope:
        scope = self._authorize("data_schema.read", 
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )
        self._required_version(scope=scope, dataset_id=dataset_id, version_id=version_id)
        summary = self._repository.schema_summary(
            scope=scope,
            dataset_id=dataset_id,
            version_id=version_id,
        )
        if summary is None:
            raise problem(
                status=404,
                code="VERSION_SCHEMA_SUMMARY_NOT_FOUND",
                title="Version schema summary not found",
                detail="No schema summary has been recorded for this immutable version.",
            )
        now = self._clock()
        self._audit(
            auth=auth,
            scope=scope,
            action="dataset.version_schema_summary_viewed",
            resource_id=version_id,
            request_id=request_id,
            outcome="SUCCEEDED",
        )
        return DatasetPageVersionSchemaSummaryEnvelope(
            data=summary,
            meta=self._meta(request_id=request_id, now=now),
        )

    def list_source_provenance(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        dataset_id: str,
        version_id: str,
        filters: DatasetPageSourceProvenanceFilters,
        sort: DatasetSourceProvenanceSort,
        after: str | None,
        before: str | None,
        limit: int,
        request_id: str,
    ) -> DatasetPageSourceProvenanceListEnvelope:
        scope = self._authorize("dataset_version.read", 
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )
        self._required_version(scope=scope, dataset_id=dataset_id, version_id=version_id)
        normalized = _validated_source_provenance_filters(filters)
        _require_page_limit(limit, allowed={10, 20, 50})
        records = self._sort_source_provenance(
            self._repository.list_source_provenance(
                scope=scope,
                dataset_id=dataset_id,
                version_id=version_id,
                filters=normalized,
            ),
            sort,
        )
        visible, page_info = self._projection_page(
            records,
            kind="p06-source-provenance",
            scope=scope,
            filters=_source_provenance_filters_document(normalized),
            sort=sort,
            after=after,
            before=before,
            limit=limit,
            identifier=lambda item: item.provenance_id,
        )
        now = self._clock()
        self._audit(
            auth=auth,
            scope=scope,
            action="dataset.version_source_provenance_listed",
            resource_id=version_id,
            request_id=request_id,
            outcome="SUCCEEDED",
            details={"result_count": len(visible)},
        )
        return DatasetPageSourceProvenanceListEnvelope(
            items=visible,
            page_info=page_info,
            snapshot_at=now,
            snapshot_id=_projection_snapshot_id(
                kind="p06-source-provenance",
                filters=_source_provenance_filters_document(normalized),
                identifiers=tuple(
                    f"{item.provenance_id}:{item.registered_at.isoformat()}" for item in records
                ),
            ),
            scope=scope,
            request_id=request_id,
        )

    def capacity(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        dataset_id: str,
        version_id: str,
        request_id: str,
    ) -> DatasetPageVersionCapacityEnvelope:
        scope = self._authorize("storage.overview.read", 
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )
        self._required_version(scope=scope, dataset_id=dataset_id, version_id=version_id)
        facts = self._repository.capacity_facts(
            scope=scope,
            dataset_id=dataset_id,
            version_id=version_id,
        )
        if facts is None:
            raise problem(
                status=404,
                code="VERSION_CAPACITY_FACTS_NOT_FOUND",
                title="Version capacity facts not found",
                detail="No capacity calculation has been recorded for this immutable version.",
            )
        if self._capacity_reader is not None:
            facts = self._capacity_reader.resolve(facts)
        now = self._clock()
        self._audit(
            auth=auth,
            scope=scope,
            action="dataset.version_capacity_viewed",
            resource_id=version_id,
            request_id=request_id,
            outcome="SUCCEEDED",
        )
        return DatasetPageVersionCapacityEnvelope(
            data=facts,
            meta=self._meta(request_id=request_id, now=now),
        )

    def version_bootstrap(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        dataset_id: str,
        version_id: str,
        request_id: str,
    ) -> DatasetPageVersionBootstrapEnvelope:
        scope = self._authorize("dataset_version.read", 
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )
        version = self._required_version(scope=scope, dataset_id=dataset_id, version_id=version_id)
        projection = self._required_content_projection(
            scope=scope,
            dataset_id=dataset_id,
            version_id=version_id,
        )
        now = self._clock()
        self._audit(
            auth=auth,
            scope=scope,
            action="dataset.version_bootstrap_viewed",
            resource_id=version_id,
            request_id=request_id,
            outcome="SUCCEEDED",
            details={"content_snapshot_id": projection.content_snapshot.content_snapshot_id},
        )
        return DatasetPageVersionBootstrapEnvelope(
            data=DatasetPageVersionBootstrapData(
                scope=scope,
                dataset_id=dataset_id,
                version_id=version_id,
                snapshot_token=self._snapshot_token(
                    scope=scope, version=version, projection=projection
                ),
                operational_revision=projection.operational_revision,
                version=version,
            ),
            meta=self._meta(request_id=request_id, now=now),
        )

    def manifest(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        dataset_id: str,
        version_id: str,
        after: str | None,
        before: str | None,
        limit: int,
        request_id: str,
    ) -> DatasetPageVersionManifestEnvelope:
        scope = self._authorize("dataset_version.read", 
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )
        self._required_version(scope=scope, dataset_id=dataset_id, version_id=version_id)
        projection = self._required_content_projection(
            scope=scope,
            dataset_id=dataset_id,
            version_id=version_id,
        )
        _require_page_limit(limit, allowed={20, 50, 100})
        records = tuple(
            sorted(
                self._repository.list_manifest_entries(
                    scope=scope,
                    dataset_id=dataset_id,
                    version_id=version_id,
                ),
                key=lambda item: item.entry_id,
            )
        )
        if int(projection.manifest.entry_count) != len(records):
            raise problem(
                status=500,
                code="VERSION_MANIFEST_INCONSISTENT",
                title="Version manifest facts are inconsistent",
                detail="The durable manifest summary does not match its entry projection.",
            )
        visible, page_info = self._projection_page(
            records,
            kind="p07-manifest",
            scope=scope,
            filters={"content_snapshot_id": projection.content_snapshot.content_snapshot_id},
            sort="entry_id:asc",
            after=after,
            before=before,
            limit=limit,
            identifier=lambda item: item.entry_id,
        )
        now = self._clock()
        self._audit(
            auth=auth,
            scope=scope,
            action="dataset.version_manifest_viewed",
            resource_id=version_id,
            request_id=request_id,
            outcome="SUCCEEDED",
            details={"result_count": len(visible)},
        )
        return DatasetPageVersionManifestEnvelope(
            items=visible,
            page_info=page_info,
            snapshot_at=now,
            snapshot_id=projection.content_snapshot.content_snapshot_id,
            scope=scope,
            request_id=request_id,
            dataset_id=dataset_id,
            version_id=version_id,
            content_snapshot_id=projection.content_snapshot.content_snapshot_id,
            manifest=projection.manifest,
        )

    def version_schema(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        dataset_id: str,
        version_id: str,
        snapshot_token: str,
        request_id: str,
    ) -> DatasetPageVersionSchemaEnvelope:
        scope = self._authorize("dataset_version.read", 
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )
        version = self._required_version(scope=scope, dataset_id=dataset_id, version_id=version_id)
        projection = self._required_content_projection(
            scope=scope,
            dataset_id=dataset_id,
            version_id=version_id,
        )
        self._require_snapshot_token(
            scope=scope,
            version=version,
            projection=projection,
            snapshot_token=snapshot_token,
        )
        detail = self._repository.schema_detail(
            scope=scope,
            dataset_id=dataset_id,
            version_id=version_id,
        )
        if detail is None:
            raise problem(
                status=404,
                code="VERSION_SCHEMA_NOT_FOUND",
                title="Version schema not found",
                detail="No fixed schema channel projection has been recorded for this version.",
            )
        if int(detail.channel_count) != len(detail.channels):
            raise problem(
                status=500,
                code="VERSION_SCHEMA_INCONSISTENT",
                title="Version schema facts are inconsistent",
                detail="The durable schema count does not match its channel projection.",
            )
        now = self._clock()
        self._audit(
            auth=auth,
            scope=scope,
            action="dataset.version_schema_viewed",
            resource_id=version_id,
            request_id=request_id,
            outcome="SUCCEEDED",
        )
        return DatasetPageVersionSchemaEnvelope(
            data=DatasetPageVersionSchema(
                **detail.model_dump(),
                snapshot_token=snapshot_token,
            ),
            meta=self._meta(request_id=request_id, now=now),
        )

    def required_storage(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        dataset_id: str,
        version_id: str,
        snapshot_token: str,
        after: str | None,
        before: str | None,
        limit: int,
        request_id: str,
    ) -> DatasetPageRequiredStorageEnvelope:
        scope = self._authorize("dataset_version.read", 
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )
        version = self._required_version(scope=scope, dataset_id=dataset_id, version_id=version_id)
        projection = self._required_content_projection(
            scope=scope,
            dataset_id=dataset_id,
            version_id=version_id,
        )
        self._require_snapshot_token(
            scope=scope,
            version=version,
            projection=projection,
            snapshot_token=snapshot_token,
        )
        _require_page_limit(limit, allowed={20, 50, 100})
        records = tuple(
            sorted(
                self._repository.list_required_storage(
                    scope=scope,
                    dataset_id=dataset_id,
                    version_id=version_id,
                ),
                key=lambda item: (item.role, item.object_id),
            )
        )
        visible, page_info = self._projection_page(
            records,
            kind="p07-required-storage",
            scope=scope,
            filters={"snapshot_token": snapshot_token},
            sort="role:asc,object_id:asc",
            after=after,
            before=before,
            limit=limit,
            identifier=lambda item: item.object_id,
        )
        now = self._clock()
        self._audit(
            auth=auth,
            scope=scope,
            action="dataset.version_required_storage_viewed",
            resource_id=version_id,
            request_id=request_id,
            outcome="SUCCEEDED",
            details={"result_count": len(visible)},
        )
        return DatasetPageRequiredStorageEnvelope(
            items=visible,
            page_info=page_info,
            snapshot_at=now,
            snapshot_id=projection.content_snapshot.content_snapshot_id,
            scope=scope,
            request_id=request_id,
        )

    def operational_inventory(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        dataset_id: str,
        version_id: str,
        operational_revision: str,
        after: str | None,
        before: str | None,
        limit: int,
        request_id: str,
    ) -> DatasetPageOperationalInventoryEnvelope:
        scope = self._authorize("dataset_version.read", 
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )
        self._required_version(scope=scope, dataset_id=dataset_id, version_id=version_id)
        projection = self._required_content_projection(
            scope=scope,
            dataset_id=dataset_id,
            version_id=version_id,
        )
        if operational_revision != projection.operational_revision:
            raise problem(
                status=409,
                code="OPERATIONAL_REVISION_STALE",
                title="Operational revision is stale",
                detail="Reload the fixed-version bootstrap before viewing operational inventory.",
            )
        _require_page_limit(limit, allowed={20, 50, 100})
        records = tuple(
            sorted(
                self._repository.list_operational_inventory(
                    scope=scope,
                    dataset_id=dataset_id,
                    version_id=version_id,
                    operational_revision=operational_revision,
                ),
                key=lambda item: (item.created_at, item.inventory_id),
                reverse=True,
            )
        )
        visible, page_info = self._projection_page(
            records,
            kind="p07-operational-inventory",
            scope=scope,
            filters={"operational_revision": operational_revision},
            sort="created_at:desc,inventory_id:desc",
            after=after,
            before=before,
            limit=limit,
            identifier=lambda item: item.inventory_id,
        )
        now = self._clock()
        self._audit(
            auth=auth,
            scope=scope,
            action="dataset.version_operational_inventory_viewed",
            resource_id=version_id,
            request_id=request_id,
            outcome="SUCCEEDED",
            details={"result_count": len(visible)},
        )
        return DatasetPageOperationalInventoryEnvelope(
            items=visible,
            page_info=page_info,
            snapshot_at=now,
            snapshot_id=operational_revision,
            scope=scope,
            request_id=request_id,
        )

    @staticmethod
    def _fallback_detail_summary(record: DatasetPageRecord) -> DatasetPageDetailSummary:
        """Represent absent measured facts as explicit unknowns rather than guessed zeroes."""

        return DatasetPageDetailSummary(
            episode_count=record.episode_count,
            effective_duration_ns="0",
            source_bytes="0",
            required_physical_bytes="0",
            actual_oss_bytes=None,
            pending_review_version_count=record.pending_review_version_count,
            returned_version_count=record.returned_version_count,
            actionable_draft_count=record.actionable_draft_count,
            calculated_at=record.updated_at,
            calculation_state="PARTIAL",
        )

    @classmethod
    def _detail_summary(
        cls,
        *,
        record: DatasetPageRecord,
        facts: DatasetPageDetailFacts | None,
    ) -> DatasetPageDetailSummary:
        """Keep live review counters authoritative while retaining measured capacity facts."""

        baseline = facts.summary if facts is not None else cls._fallback_detail_summary(record)
        return baseline.model_copy(
            update={
                "episode_count": record.episode_count,
                "pending_review_version_count": record.pending_review_version_count,
                "returned_version_count": record.returned_version_count,
                "actionable_draft_count": record.actionable_draft_count,
            }
        )

    @staticmethod
    def _current_ready_version(
        versions: tuple[DatasetPageVersion, ...],
    ) -> DatasetPageCurrentReadyVersion | None:
        ready = [version for version in versions if version.status == "READY"]
        if not ready:
            return None
        current = max(ready, key=lambda version: (version.published_at, version.version_id))
        return DatasetPageCurrentReadyVersion(
            version_id=current.version_id,
            display_version=current.display_version,
            kind=current.kind,
            published_at=current.published_at,
            manifest_sha256=current.manifest.sha256,
        )

    @staticmethod
    def _suggested_version_id(
        versions: tuple[DatasetPageVersion, ...],
    ) -> str | None:
        if not versions:
            return None
        reviewing = [version for version in versions if version.status == "REVIEWING"]
        candidates: tuple[DatasetPageVersion, ...] = tuple(reviewing) if reviewing else versions
        current = max(candidates, key=lambda version: (version.created_at, version.version_id))
        return current.version_id

    @staticmethod
    def _sort_versions(
        records: tuple[DatasetPageVersion, ...], sort: DatasetVersionSort
    ) -> tuple[DatasetPageVersion, ...]:
        if sort == "created_at:asc,version_id:asc":
            return tuple(sorted(records, key=lambda item: (item.created_at, item.version_id)))
        if sort == "display_version:desc,version_id:desc":
            return tuple(
                sorted(
                    records,
                    key=lambda item: (item.display_version.casefold(), item.version_id),
                    reverse=True,
                )
            )
        if sort == "display_version:asc,version_id:asc":
            return tuple(
                sorted(records, key=lambda item: (item.display_version.casefold(), item.version_id))
            )
        return tuple(
            sorted(records, key=lambda item: (item.created_at, item.version_id), reverse=True)
        )

    @staticmethod
    def _sort_source_provenance(
        records: tuple[DatasetPageSourceProvenance, ...],
        sort: DatasetSourceProvenanceSort,
    ) -> tuple[DatasetPageSourceProvenance, ...]:
        if sort == "registered_at:asc,provenance_id:asc":
            return tuple(sorted(records, key=lambda item: (item.registered_at, item.provenance_id)))
        if sort == "source_display_name:asc,provenance_id:asc":
            return tuple(
                sorted(
                    records,
                    key=lambda item: (
                        (item.source_display_name or "").casefold(),
                        item.provenance_id,
                    ),
                )
            )
        return tuple(
            sorted(records, key=lambda item: (item.registered_at, item.provenance_id), reverse=True)
        )

    def _required_version(
        self, *, scope: DatasetPageScope, dataset_id: str, version_id: str
    ) -> DatasetPageVersion:
        self._required_dataset(scope=scope, dataset_id=dataset_id)
        version = self._repository.get_version(scope=scope, dataset_id=dataset_id, version_id=version_id)
        if version is not None:
            return version
        raise problem(
            status=404,
            code="DATASET_VERSION_NOT_FOUND",
            title="Dataset version not found",
            detail="The requested immutable version is not available in the selected scope.",
        )
