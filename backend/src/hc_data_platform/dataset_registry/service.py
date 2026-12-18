"""Application service for the P05 dataset page aggregate."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any, Literal, TypeVar

from hc_data_platform.core.errors import problem
from hc_data_platform.core.pagination import CursorCodec
from hc_data_platform.security.audit import canonical_hash
from hc_data_platform.security.auth import AuthContext
from hc_data_platform.security.idempotency import IdempotencyStore, InMemoryIdempotencyStore
from hc_data_platform.security.scope import ScopeGuard
from hc_data_platform.security.versioning import ResourceVersion

from .capacity import DatasetCapacityReader
from .display_labels import (
    READ_CAPABILITIES,
    DisplayLabelReader,
    DisplayLabelRequest,
    DisplayLabelResponse,
)
from .models import (
    CreateDatasetCommand,
    DatasetPageActor,
    DatasetPageAllowedAction,
    DatasetPageBlockedReason,
    DatasetPageBootstrapData,
    DatasetPageBootstrapEnvelope,
    DatasetPageCapabilities,
    DatasetPageCapabilitiesEnvelope,
    DatasetPageCurrentReadyVersion,
    DatasetPageDataset,
    DatasetPageDatasetEnvelope,
    DatasetPageDetailFacts,
    DatasetPageDetailSummary,
    DatasetPageEpisodeListEnvelope,
    DatasetPageEpisodeRecord,
    DatasetPageEpisodeRevision,
    DatasetPageEpisodeRevisionEnvelope,
    DatasetPageEpisodeRevisionHistoryEnvelope,
    DatasetPageFacets,
    DatasetPageFacetsEnvelope,
    DatasetPageInfo,
    DatasetPageListEnvelope,
    DatasetPageListItem,
    DatasetPageMeta,
    DatasetPageMetadata,
    DatasetPageMutationRecord,
    DatasetPageOperationalInventoryEnvelope,
    DatasetPageRecord,
    DatasetPageRequiredStorageEnvelope,
    DatasetPageScope,
    DatasetPageSourceProvenance,
    DatasetPageSourceProvenanceListEnvelope,
    DatasetPageSummary,
    DatasetPageSummaryEnvelope,
    DatasetPageVersion,
    DatasetPageVersionBootstrapData,
    DatasetPageVersionBootstrapEnvelope,
    DatasetPageVersionCapacityEnvelope,
    DatasetPageVersionContentProjection,
    DatasetPageVersionListEnvelope,
    DatasetPageVersionManifestEnvelope,
    DatasetPageVersionSchema,
    DatasetPageVersionSchemaEnvelope,
    DatasetPageVersionSchemaSummaryEnvelope,
)
from .repository import (
    DatasetPageAuditEvent,
    DatasetPageDuplicateError,
    DatasetPageEpisodeFilters,
    DatasetPageEpisodeKey,
    DatasetPageFacetRow,
    DatasetPageFilters,
    DatasetPageRecordKey,
    DatasetPageRepository,
    DatasetPageSourceProvenanceFilters,
    DatasetPageSummaryCounts,
    DatasetPageVersionFilters,
    InMemoryDatasetPageRepository,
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


from .query_helpers import (
    DatasetPageApproveReviewOutcome as DatasetPageApproveReviewOutcome,
)
from .query_helpers import (
    DatasetPageAsyncJobOutcome as DatasetPageAsyncJobOutcome,
)
from .query_helpers import (
    DatasetPageMutationOutcome as DatasetPageMutationOutcome,
)
from .query_helpers import (
    DatasetPageReturnReviewOutcome as DatasetPageReturnReviewOutcome,
)
from .query_helpers import (
    _dataset_id,
    _episode_filters_document,
    _facets,
    _filters_document,
    _projection_snapshot_id,
    _public_episode,
    _require_page_limit,
    _snapshot_id,
    _source_provenance_filters_document,
    _validated_episode_filters,
    _validated_filters,
    _validated_source_provenance_filters,
    _validated_version_filters,
    _version_filters_document,
    _version_precondition_failed,
)
from .review_service import _DatasetReviewMixin


class DatasetPageService(_DatasetReviewMixin):
    def __init__(
        self,
        repository: DatasetPageRepository,
        *,
        cursor_secret: str = "dataset-page-local-cursor-secret",
        idempotency: IdempotencyStore | None = None,
        clock: Clock = lambda: datetime.now(timezone.utc),
        capacity_reader: DatasetCapacityReader | None = None,
        display_label_reader: DisplayLabelReader | None = None,
    ) -> None:
        self._repository = repository
        self._cursor = CursorCodec(cursor_secret)
        self._idempotency = idempotency or InMemoryIdempotencyStore()
        self._clock = clock
        self._capacity_reader = capacity_reader
        self._display_label_reader = display_label_reader

    def display_labels(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        command: DisplayLabelRequest,
    ) -> DisplayLabelResponse:
        from hc_data_platform.core.context import select_request_scope

        ScopeGuard.require(auth, project_id, region_code, organization_id)
        scope = self._scope(organization_id, project_id, region_code)
        select_request_scope(project_id, region_code, organization_id=organization_id)
        references = tuple(
            ref
            for ref in command.references
            if auth.has_capability(READ_CAPABILITIES[ref.kind], project_id, organization_id)
        )
        # Missing and forbidden references are both omitted. This is a display-only lookup.
        return DisplayLabelResponse(
            items=(
                self._display_label_reader(scope, references)
                if references and self._display_label_reader
                else ()
            )
        )

    @classmethod
    def in_memory(cls) -> DatasetPageService:
        return cls(InMemoryDatasetPageRepository())

    def list_datasets(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        filters: DatasetPageFilters,
        sort: DatasetSort,
        after: str | None,
        before: str | None,
        limit: int,
        request_id: str,
    ) -> DatasetPageListEnvelope:
        scope = self._authorize("dataset.read", 
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )
        normalized = _validated_filters(filters)
        if after is not None and before is not None:
            raise problem(
                status=422,
                code="CURSOR_DIRECTION_CONFLICT",
                title="Invalid pagination request",
                detail="Use either after or before, not both.",
            )
        if limit not in {20, 50, 100}:
            raise problem(
                status=422,
                code="PAGE_LIMIT_INVALID",
                title="Invalid page size",
                detail="Page size must be one of 20, 50, or 100.",
            )
        list_keys = getattr(self._repository, "list_record_keys", None)
        get_by_ids = getattr(self._repository, "get_records_by_ids", None)
        if callable(list_keys) and callable(get_by_ids):
            keyed = self._sort(list_keys(scope=scope, filters=normalized), sort)
            visible_keys, page_info = self._page(
                keyed,
                scope=scope,
                filters=normalized,
                sort=sort,
                after=after,
                before=before,
                limit=limit,
            )
            by_id = get_by_ids(
                scope=scope,
                dataset_ids=tuple(item.dataset_id for item in visible_keys),
            )
            visible = tuple(
                by_id[item.dataset_id] for item in visible_keys if item.dataset_id in by_id
            )
            snapshot_source: tuple[DatasetPageRecord | DatasetPageRecordKey, ...] = keyed
        else:
            records = self._sort(
                self._repository.list_records(scope=scope, filters=normalized), sort
            )
            visible, page_info = self._page(
                records,
                scope=scope,
                filters=normalized,
                sort=sort,
                after=after,
                before=before,
                limit=limit,
            )
            snapshot_source = records
        now = self._clock()
        self._audit(
            auth=auth,
            scope=scope,
            action="dataset.listed",
            resource_id=project_id,
            request_id=request_id,
            outcome="SUCCEEDED",
            details={"result_count": len(visible)},
        )
        return DatasetPageListEnvelope(
            items=tuple(self._list_item(record, auth) for record in visible),
            page_info=page_info,
            snapshot_at=now,
            snapshot_id=_snapshot_id(snapshot_source, normalized),
            scope=scope,
            request_id=request_id,
        )

    def summary(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        filters: DatasetPageFilters,
        request_id: str,
    ) -> DatasetPageSummaryEnvelope:
        scope = self._authorize("dataset.read", 
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )
        normalized = _validated_filters(filters)
        summarize_records = getattr(self._repository, "summarize_records", None)
        if callable(summarize_records):
            counts: DatasetPageSummaryCounts = summarize_records(scope=scope, filters=normalized)
        else:
            records = self._repository.list_records(scope=scope, filters=normalized)
            counts = DatasetPageSummaryCounts(
                dataset_count=len(records),
                episode_count=sum(int(record.episode_count) for record in records),
                pending_review_version_count=sum(
                    int(record.pending_review_version_count) for record in records
                ),
                returned_version_count=sum(
                    int(record.returned_version_count) for record in records
                ),
                actionable_draft_count=sum(
                    int(record.actionable_draft_count) for record in records
                ),
            )
        now = self._clock()
        self._audit(
            auth=auth,
            scope=scope,
            action="dataset.summary_viewed",
            resource_id=project_id,
            request_id=request_id,
            outcome="SUCCEEDED",
        )
        return DatasetPageSummaryEnvelope(
            data=DatasetPageSummary(
                scope=scope,
                dataset_count=str(counts.dataset_count),
                episode_count=str(counts.episode_count),
                pending_review_version_count=str(counts.pending_review_version_count),
                returned_version_count=str(counts.returned_version_count),
                actionable_draft_count=str(counts.actionable_draft_count),
                normalized_filters=_filters_document(normalized),
            ),
            meta=self._meta(request_id=request_id, now=now),
        )

    def facets(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        filters: DatasetPageFilters,
        request_id: str,
    ) -> DatasetPageFacetsEnvelope:
        scope = self._authorize("dataset.read", 
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )
        normalized = _validated_filters(filters)
        list_facet_rows = getattr(self._repository, "list_facet_rows", None)
        if callable(list_facet_rows):
            facet_rows: tuple[DatasetPageFacetRow, ...] = list_facet_rows(
                scope=scope, filters=normalized
            )
        else:
            facet_rows = tuple(
                DatasetPageFacetRow(
                    robot_id=record.metadata.robot_id,
                    robot_model_id=record.metadata.robot_model_id,
                    task=record.metadata.task,
                    labels=tuple(record.labels),
                    scene=record.metadata.scene,
                    asset_state=record.metadata.asset_state,
                    storage_class=record.metadata.storage_class,
                    channels=tuple(record.metadata.channels),
                )
                for record in self._repository.list_records(scope=scope, filters=normalized)
            )
        now = self._clock()
        self._audit(
            auth=auth,
            scope=scope,
            action="dataset.facets_viewed",
            resource_id=project_id,
            request_id=request_id,
            outcome="SUCCEEDED",
        )
        return DatasetPageFacetsEnvelope(
            data=DatasetPageFacets(
                scope=scope,
                normalized_filters=_filters_document(normalized),
                robots=_facets(row.robot_id for row in facet_rows),
                robot_models=_facets(row.robot_model_id for row in facet_rows),
                tasks=_facets(row.task for row in facet_rows),
                tags=_facets(label for row in facet_rows for label in row.labels),
                scenes=_facets(row.scene for row in facet_rows),
                asset_states=_facets(row.asset_state for row in facet_rows),
                storage_classes=_facets(row.storage_class for row in facet_rows),
                channels=_facets(channel for row in facet_rows for channel in row.channels),
            ),
            meta=self._meta(request_id=request_id, now=now),
        )

    def capabilities(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        request_id: str,
    ) -> DatasetPageCapabilitiesEnvelope:
        scope = self._authorize("dataset.read", 
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )
        now = self._clock()
        can_create = auth.has_capability("dataset.create", project_id)
        self._audit(
            auth=auth,
            scope=scope,
            action="dataset.page_capabilities_viewed",
            resource_id=project_id,
            request_id=request_id,
            outcome="SUCCEEDED",
        )
        return DatasetPageCapabilitiesEnvelope(
            data=DatasetPageCapabilities(
                scope=scope,
                authorization_revision=str(auth.capability_revision),
                allowed_actions=("CREATE_DATASET",) if can_create else (),
                blocked_reasons=(
                    ()
                    if can_create
                    else (
                        DatasetPageBlockedReason(
                            code="DATASET_CREATE_CAPABILITY_REQUIRED",
                            message="The current scope cannot create datasets.",
                        ),
                    )
                ),
            ),
            meta=self._meta(request_id=request_id, now=now),
        )

    def create_dataset(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        command: CreateDatasetCommand,
        idempotency_key: str,
        request_id: str,
    ) -> DatasetPageMutationOutcome:
        scope = self._authorize("dataset.create", 
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )
        payload = command.model_dump(mode="json")

        def action() -> DatasetPageMutationRecord:
            now = self._clock()
            dataset_id = _dataset_id(scope, idempotency_key)
            labels = tuple(
                dict.fromkeys(label.strip() for label in command.labels if label.strip())
            )
            record = DatasetPageRecord(
                scope=scope,
                dataset_id=dataset_id,
                folder_path=command.folder_path,
                name=command.name.strip(),
                description=command.description,
                labels=labels,
                availability="ACTIVE",
                owner=DatasetPageActor(
                    id=auth.subject_id,
                    display_name=auth.subject_id,
                ),
                created_at=now,
                updated_at=now,
                activity_at=now,
                etag=ResourceVersion(1).etag,
                metadata=DatasetPageMetadata(
                    asset_state="EMPTY",
                    storage_class="STANDARD",
                ),
            )
            audit = DatasetPageAuditEvent(
                project_id=scope.project_id,
                region_code=scope.region_code,
                actor_id=auth.subject_id,
                action="dataset.created",
                resource_id=dataset_id,
                request_id=request_id,
                outcome="SUCCEEDED",
                occurred_at=now,
                after_hash=canonical_hash(record.model_dump(mode="json")),
                details={
                    "label_count": len(labels),
                    "folder_depth": len(command.folder_path),
                    "version_created": False,
                },
            )
            try:
                saved = self._repository.create_record(record=record, audit_event=audit)
            except DatasetPageDuplicateError as exc:
                raise problem(
                    status=409,
                    code="DATASET_CONFLICT",
                    title="Dataset already exists",
                    detail="A dataset with this name already exists in the selected scope.",
                ) from exc
            return DatasetPageMutationRecord(dataset=saved)

        result = self._idempotency.execute(
            scope=project_id,
            key=f"dataset-page:create:{idempotency_key}",
            payload=payload,
            action=action,
        )
        return DatasetPageMutationOutcome(record=result.value, replayed=result.replayed)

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

    def list_episodes(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        dataset_id: str,
        version_id: str,
        filters: DatasetPageEpisodeFilters,
        sort: DatasetEpisodeSort,
        after: str | None,
        before: str | None,
        limit: int,
        snapshot_token: str | None = None,
        request_id: str,
    ) -> DatasetPageEpisodeListEnvelope:
        scope = self._authorize("episode.read", 
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )
        version = self._required_version(scope=scope, dataset_id=dataset_id, version_id=version_id)
        if snapshot_token is not None:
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
        normalized = _validated_episode_filters(filters)
        _require_page_limit(limit, allowed={10, 20, 50, 100})
        list_episode_keys = getattr(self._repository, "list_episode_keys", None)
        get_episodes_by_ids = getattr(self._repository, "get_episodes_by_ids", None)
        if callable(list_episode_keys) and callable(get_episodes_by_ids):
            keyed_episodes = self._sort_episodes(
                list_episode_keys(
                    scope=scope,
                    dataset_id=dataset_id,
                    version_id=version_id,
                    filters=normalized,
                ),
                sort,
            )
            visible_ep_keys, page_info = self._projection_page(
                keyed_episodes,
                kind="p06-episodes",
                scope=scope,
                filters=_episode_filters_document(normalized),
                sort=sort,
                after=after,
                before=before,
                limit=limit,
                identifier=lambda item: item.episode_id,
            )
            ep_by_id = get_episodes_by_ids(
                scope=scope,
                dataset_id=dataset_id,
                version_id=version_id,
                episode_ids=tuple(item.episode_id for item in visible_ep_keys),
            )
            visible = tuple(
                ep_by_id[item.episode_id] for item in visible_ep_keys if item.episode_id in ep_by_id
            )
            ep_identifiers = tuple(
                f"{item.episode_id}:{item.revision_id}" for item in keyed_episodes
            )
        else:
            records = self._sort_episodes(
                self._repository.list_episodes(
                    scope=scope,
                    dataset_id=dataset_id,
                    version_id=version_id,
                    filters=normalized,
                ),
                sort,
            )
            visible, page_info = self._projection_page(
                records,
                kind="p06-episodes",
                scope=scope,
                filters=_episode_filters_document(normalized),
                sort=sort,
                after=after,
                before=before,
                limit=limit,
                identifier=lambda item: item.episode_id,
            )
            ep_identifiers = tuple(
                f"{item.episode_id}:{item.selected_revision.revision_id}" for item in records
            )
        now = self._clock()
        self._audit(
            auth=auth,
            scope=scope,
            action="dataset.version_episodes_listed",
            resource_id=version_id,
            request_id=request_id,
            outcome="SUCCEEDED",
            details={"result_count": len(visible)},
        )
        return DatasetPageEpisodeListEnvelope(
            items=tuple(_public_episode(item) for item in visible),
            page_info=page_info,
            snapshot_at=now,
            snapshot_id=_projection_snapshot_id(
                kind="p06-episodes",
                filters=_episode_filters_document(normalized),
                identifiers=ep_identifiers,
            ),
            scope=scope,
            request_id=request_id,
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

    def export_episode_bindings(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        dataset_id: str,
        version_id: str,
    ) -> dict[str, str]:
        """Map included Episodes to their exact rollout, without per-Episode reads."""
        scope = self._authorize("episode.read", 
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )
        self._required_version(scope=scope, dataset_id=dataset_id, version_id=version_id)
        revisions = {
            (revision.episode_id, revision.revision_id): revision
            for revision in self._repository.list_episode_revisions(
                scope=scope, dataset_id=dataset_id, version_id=version_id
            )
        }
        bindings: dict[str, str] = {}
        for episode in self._repository.list_episodes(
            scope=scope,
            dataset_id=dataset_id,
            version_id=version_id,
            filters=DatasetPageEpisodeFilters(included=True),
        ):
            revision = revisions.get((episode.episode_id, episode.selected_revision.revision_id))
            if revision is None:
                continue
            rollout_ids = {
                binding.rollout_id
                for stream in revision.streams
                for binding in (
                    stream.aligned_media_binding,
                    stream.data_binding,
                    stream.package_binding,
                )
                if binding is not None
            }
            # Incomplete or ambiguous bindings cannot be offered for export.
            if len(rollout_ids) == 1:
                bindings[episode.episode_id] = next(iter(rollout_ids))
        return bindings

    def export_rollout_ids(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        dataset_id: str,
        version_id: str,
        episode_ids: tuple[str, ...],
    ) -> tuple[str, ...]:
        """Resolve only selected, included Episodes in the exact version and tenant."""
        scope = self._authorize("episode.read", 
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )
        self._required_version(scope=scope, dataset_id=dataset_id, version_id=version_id)
        episodes = {
            item.episode_id: item
            for item in self._repository.list_episodes(
                scope=scope,
                dataset_id=dataset_id,
                version_id=version_id,
                filters=DatasetPageEpisodeFilters(),
            )
        }
        rollout_ids: set[str] = set()
        for episode_id in episode_ids:
            episode = episodes.get(episode_id)
            if episode is None or not episode.included:
                raise problem(
                    status=422,
                    code="EXPORT_EPISODE_NOT_INCLUDED",
                    title="Episode is not included in this version",
                    detail="Every selected Episode must belong to the requested dataset version.",
                )
            revision = self._repository.episode_revision(
                scope=scope,
                dataset_id=dataset_id,
                version_id=version_id,
                revision_id=episode.selected_revision.revision_id,
            )
            bindings = (
                set()
                if revision is None
                else {
                    binding.rollout_id
                    for stream in revision.streams
                    for binding in (
                        stream.aligned_media_binding,
                        stream.data_binding,
                        stream.package_binding,
                    )
                    if binding is not None
                }
            )
            if len(bindings) != 1:
                raise problem(
                    status=409,
                    code="EXPORT_EPISODE_BINDING_INVALID",
                    title="Episode export binding is unavailable",
                    detail="The selected Episode must identify exactly one aligned rollout.",
                )
            rollout_ids.update(bindings)
        return tuple(sorted(rollout_ids))

    def rollout_revision(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        dataset_id: str,
        version_id: str,
        rollout_id: str,
        snapshot_token: str,
        request_id: str,
    ) -> DatasetPageEpisodeRevisionEnvelope:
        """Resolve exactly one fixed product revision from an authorized source identity."""
        scope = self._authorize("episode.read", 
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )
        version = self._required_version(scope=scope, dataset_id=dataset_id, version_id=version_id)
        projection = self._required_content_projection(
            scope=scope, dataset_id=dataset_id, version_id=version_id
        )
        self._require_snapshot_token(
            scope=scope, version=version, projection=projection, snapshot_token=snapshot_token
        )
        revisions = self._repository.find_rollout_revisions(
            scope=scope, dataset_id=dataset_id, version_id=version_id, rollout_id=rollout_id
        )
        if len(revisions) != 1:
            raise problem(
                status=409,
                code="LOGICAL_SOURCE_BINDING_UNAVAILABLE",
                title="Logical source binding unavailable",
                detail="The fixed version must contain exactly one revision for this source.",
            )
        revision = revisions[0]
        bound = {
            binding.rollout_id
            for stream in revision.streams
            for binding in (
                stream.package_binding,
                stream.data_binding,
                stream.aligned_media_binding,
            )
            if binding is not None
        }
        if bound != {rollout_id}:
            raise problem(
                status=409,
                code="LOGICAL_SOURCE_BINDING_UNAVAILABLE",
                title="Logical source binding unavailable",
                detail="The revision mixes source identities.",
            )
        return self._episode_revision_response(auth, scope, revision, request_id)

    def episode_revision(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        dataset_id: str,
        version_id: str,
        revision_id: str,
        snapshot_token: str,
        request_id: str,
        audit: bool = True,
    ) -> DatasetPageEpisodeRevisionEnvelope:
        scope = self._authorize("episode.read", 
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
        revision = self._repository.episode_revision(
            scope=scope,
            dataset_id=dataset_id,
            version_id=version_id,
            revision_id=revision_id,
        )
        if revision is None:
            raise problem(
                status=404,
                code="EPISODE_REVISION_NOT_FOUND",
                title="Episode revision not found",
                detail="The selected revision is not part of this immutable version snapshot.",
            )
        return self._episode_revision_response(auth, scope, revision, request_id, audit=audit)

    def _episode_revision_response(
        self, auth: AuthContext, scope: DatasetPageScope, revision: DatasetPageEpisodeRevision,
        request_id: str, *, audit: bool = True,
    ) -> DatasetPageEpisodeRevisionEnvelope:
        now = self._clock()
        if audit:
            self._audit(
                auth=auth,
                scope=scope,
                action="dataset.episode_revision_viewed",
                resource_id=revision.revision_id,
                request_id=request_id,
                outcome="SUCCEEDED",
            )
        return DatasetPageEpisodeRevisionEnvelope(
            data=revision,
            meta=self._meta(request_id=request_id, now=now),
        )

    def episode_revision_history(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        dataset_id: str,
        episode_id: str,
        after: str | None,
        before: str | None,
        limit: int,
        request_id: str,
    ) -> DatasetPageEpisodeRevisionHistoryEnvelope:
        scope = self._authorize("episode.read", 
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )
        self._required_dataset(scope=scope, dataset_id=dataset_id)
        _require_page_limit(limit, allowed={10, 20, 50})
        records = tuple(
            sorted(
                self._repository.list_episode_revision_history(
                    scope=scope,
                    dataset_id=dataset_id,
                    episode_id=episode_id,
                ),
                key=lambda item: (
                    item.version_created_at,
                    item.version_id,
                    item.selected_revision.revision_id,
                ),
                reverse=True,
            )
        )
        filters: dict[str, object] = {"dataset_id": dataset_id, "episode_id": episode_id}
        visible, page_info = self._projection_page(
            records,
            kind="p07-episode-revision-history",
            scope=scope,
            filters=filters,
            sort="version_created_at:desc,version_id:desc,revision_id:desc",
            after=after,
            before=before,
            limit=limit,
            identifier=lambda item: f"{item.version_id}:{item.selected_revision.revision_id}",
        )
        now = self._clock()
        self._audit(
            auth=auth,
            scope=scope,
            action="dataset.episode_revision_history_viewed",
            resource_id=episode_id,
            request_id=request_id,
            outcome="SUCCEEDED",
            details={"result_count": len(visible)},
        )
        return DatasetPageEpisodeRevisionHistoryEnvelope(
            items=visible,
            page_info=page_info,
            snapshot_at=now,
            snapshot_id=_projection_snapshot_id(
                kind="p07-episode-revision-history",
                filters=filters,
                identifiers=tuple(
                    f"{item.version_id}:{item.selected_revision.revision_id}:"
                    f"{item.selected_revision.content_sha256}"
                    for item in records
                ),
            ),
            scope=scope,
            request_id=request_id,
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

    def dataset_envelope(
        self,
        *,
        record: DatasetPageRecord,
        auth: AuthContext,
        request_id: str,
    ) -> DatasetPageDatasetEnvelope:
        now = self._clock()
        return DatasetPageDatasetEnvelope(
            data=self._dataset(record, auth),
            meta=self._meta(request_id=request_id, now=now),
        )

    def mutation_meta(self, *, request_id: str) -> DatasetPageMeta:
        """Build response metadata for mutation envelopes without exposing clock internals."""

        return self._meta(request_id=request_id, now=self._clock())

    def _dataset(self, record: DatasetPageRecord, auth: AuthContext) -> DatasetPageDataset:
        return DatasetPageDataset(
            scope=record.scope,
            dataset_id=record.dataset_id,
            folder_path=record.folder_path,
            name=record.name,
            description=record.description,
            labels=record.labels,
            availability=record.availability,
            owner=record.owner,
            created_at=record.created_at,
            updated_at=record.updated_at,
            etag=record.etag,
            allowed_actions=self._actions(record, auth),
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

    @staticmethod
    def _sort_episodes(
        records: tuple[DatasetPageEpisodeKey, ...] | tuple[DatasetPageEpisodeRecord, ...],
        sort: DatasetEpisodeSort,
    ) -> tuple[Any, ...]:
        if sort == "started_at_ns:desc,episode_id:desc":
            return tuple(
                sorted(
                    records,
                    key=lambda item: (int(item.started_at_ns), item.episode_id),
                    reverse=True,
                )
            )
        if sort == "started_at_ns:asc,episode_id:asc":
            return tuple(
                sorted(records, key=lambda item: (int(item.started_at_ns), item.episode_id))
            )
        return tuple(
            sorted(
                records,
                key=lambda item: (
                    item.ordinal
                    if isinstance(item, DatasetPageEpisodeKey)
                    else item.selected_revision.ordinal,
                    item.episode_id,
                ),
            )
        )

    def _projection_page(
        self,
        records: tuple[ProjectionRecord, ...],
        *,
        kind: str,
        scope: DatasetPageScope,
        filters: dict[str, object],
        sort: str,
        after: str | None,
        before: str | None,
        limit: int,
        identifier: Callable[[ProjectionRecord], str],
    ) -> tuple[tuple[ProjectionRecord, ...], DatasetPageInfo]:
        if after is not None and before is not None:
            raise problem(
                status=422,
                code="CURSOR_DIRECTION_CONFLICT",
                title="Invalid pagination request",
                detail="Use either after or before, not both.",
            )
        cursor = after or before
        index = -1
        if cursor is not None:
            payload = self._cursor.decode(cursor)
            expected = {
                "kind": kind,
                "organization_id": scope.organization_id,
                "project_id": scope.project_id,
                "region_code": scope.region_code,
                "sort": sort,
                "filters": canonical_hash(filters),
            }
            if any(payload.get(key) != value for key, value in expected.items()):
                raise problem(
                    status=400,
                    code="INVALID_CURSOR",
                    title="Invalid pagination cursor",
                    detail="The cursor belongs to a different page query.",
                )
            boundary = payload.get("resource_id")
            if not isinstance(boundary, str):
                raise problem(
                    status=400,
                    code="INVALID_CURSOR",
                    title="Invalid pagination cursor",
                    detail="The cursor does not contain a valid resource boundary.",
                )
            for candidate_index, item in enumerate(records):
                if identifier(item) == boundary:
                    index = candidate_index
                    break
            if index < 0:
                raise problem(
                    status=400,
                    code="INVALID_CURSOR",
                    title="Invalid pagination cursor",
                    detail="The cursor boundary is no longer available.",
                )
        if not records:
            return (), DatasetPageInfo(
                has_next=False,
                has_previous=False,
                limit=limit,
                total_count="0",
            )
        if after is not None:
            start = index + 1
            visible = records[start : start + limit]
            has_previous = start > 0
            has_next = start + len(visible) < len(records)
        elif before is not None:
            end = index
            start = max(0, end - limit)
            visible = records[start:end]
            has_previous = start > 0
            has_next = end < len(records)
        else:
            visible = records[:limit]
            has_previous = False
            has_next = len(visible) < len(records)
        if not visible:
            return (), DatasetPageInfo(
                has_next=False,
                has_previous=bool(after),
                limit=limit,
                total_count=str(len(records)),
            )

        def encode(item: ProjectionRecord) -> str:
            return self._cursor.encode(
                {
                    "kind": kind,
                    "organization_id": scope.organization_id,
                    "project_id": scope.project_id,
                    "region_code": scope.region_code,
                    "sort": sort,
                    "filters": canonical_hash(filters),
                    "resource_id": identifier(item),
                }
            )

        return (
            visible,
            DatasetPageInfo(
                after=encode(visible[-1]),
                before=encode(visible[0]),
                has_next=has_next,
                has_previous=has_previous,
                limit=limit,
                total_count=str(len(records)),
            ),
        )

    def _required_dataset(self, *, scope: DatasetPageScope, dataset_id: str) -> DatasetPageRecord:
        record = self._repository.get_record(scope=scope, dataset_id=dataset_id)
        if record is None:
            raise problem(
                status=404,
                code="DATASET_NOT_FOUND",
                title="Dataset not found",
                detail="The requested dataset is not available in the selected scope.",
            )
        return record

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

    def _required_content_projection(
        self, *, scope: DatasetPageScope, dataset_id: str, version_id: str
    ) -> DatasetPageVersionContentProjection:
        projection = self._repository.content_projection(
            scope=scope,
            dataset_id=dataset_id,
            version_id=version_id,
        )
        if projection is not None:
            return projection
        raise problem(
            status=409,
            code="VERSION_CONTENT_PROJECTION_UNAVAILABLE",
            title="Version content projection is unavailable",
            detail="This version has no durable fixed content projection yet.",
        )

    @staticmethod
    def _snapshot_token_payload(
        *,
        scope: DatasetPageScope,
        version: DatasetPageVersion,
        projection: DatasetPageVersionContentProjection,
    ) -> dict[str, str]:
        return {
            "kind": "p07-version-snapshot",
            "organization_id": scope.organization_id,
            "project_id": scope.project_id,
            "region_code": scope.region_code,
            "dataset_id": version.dataset_id,
            "version_id": version.version_id,
            "version_token": version.version_token,
            "content_snapshot_id": projection.content_snapshot.content_snapshot_id,
        }

    def _snapshot_token(
        self,
        *,
        scope: DatasetPageScope,
        version: DatasetPageVersion,
        projection: DatasetPageVersionContentProjection,
    ) -> str:
        return self._cursor.encode(
            self._snapshot_token_payload(scope=scope, version=version, projection=projection)
        )

    def _require_snapshot_token(
        self,
        *,
        scope: DatasetPageScope,
        version: DatasetPageVersion,
        projection: DatasetPageVersionContentProjection,
        snapshot_token: str,
    ) -> None:
        payload = self._cursor.decode(snapshot_token)
        expected = self._snapshot_token_payload(scope=scope, version=version, projection=projection)
        if any(payload.get(key) != value for key, value in expected.items()):
            raise problem(
                status=409,
                code="VERSION_SNAPSHOT_EXPIRED",
                title="Version snapshot expired",
                detail="Reload the fixed-version bootstrap before continuing.",
            )

    @staticmethod
    def _require_version_etag(*, version: DatasetPageVersion, if_match: str) -> None:
        if if_match != version.etag:
            raise _version_precondition_failed()

    @staticmethod
    def _authorize_capability(
        capability: str, *, auth: AuthContext, project_id: str, region_code: str
    ) -> None:
        ScopeGuard.require(auth, project_id, region_code)
        auth.require_capability(capability, project_id)

    def _authorize(
        self,
        capability: str,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
    ) -> DatasetPageScope:
        self._authorize_capability(
            capability, auth=auth, project_id=project_id, region_code=region_code
        )
        return self._scope(organization_id, project_id, region_code)

    def _scope(self, organization_id: str, project_id: str, region_code: str) -> DatasetPageScope:
        if not self._repository.has_organization_project(
            organization_id=organization_id,
            project_id=project_id,
        ):
            raise problem(
                status=403,
                code="ORGANIZATION_SCOPE_DENIED",
                title="Organization access denied",
                detail="The selected project is not a member of this organization.",
            )
        return DatasetPageScope(
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )

    def _list_item(self, record: DatasetPageRecord, auth: AuthContext) -> DatasetPageListItem:
        return DatasetPageListItem(
            scope=record.scope,
            dataset_id=record.dataset_id,
            folder_path=record.folder_path,
            collection_task_id=record.metadata.collection_task_id,
            name=record.name,
            availability=record.availability,
            dataset_created_at=record.created_at,
            dataset_activity_at=record.activity_at,
            current_version=record.current_ready_version,
            episode_count=record.episode_count,
            pending_review_version_count=record.pending_review_version_count,
            returned_version_count=record.returned_version_count,
            actionable_draft_count=record.actionable_draft_count,
            allowed_actions=self._actions(record, auth),
        )

    @staticmethod
    def _actions(
        record: DatasetPageRecord, auth: AuthContext
    ) -> tuple[DatasetPageAllowedAction, ...]:
        can_open_episode = auth.has_capability("episode.read", record.scope.project_id)
        reasons: tuple[DatasetPageBlockedReason, ...] = ()
        if not can_open_episode:
            reasons = (
                DatasetPageBlockedReason(
                    code="EPISODE_READ_CAPABILITY_REQUIRED",
                    message="The current scope cannot read collection entries.",
                ),
            )
        return (
            DatasetPageAllowedAction(action="OPEN_DATASET", allowed=True),
            DatasetPageAllowedAction(
                action="OPEN_VERSION", allowed=record.current_ready_version is not None
            ),
            DatasetPageAllowedAction(
                action="OPEN_EPISODE",
                allowed=can_open_episode,
                blocked_reasons=() if can_open_episode else reasons,
            ),
        )

    @staticmethod
    def _sort(
        records: tuple[DatasetPageRecord, ...] | tuple[DatasetPageRecordKey, ...],
        sort: DatasetSort,
    ) -> tuple[Any, ...]:
        if sort == "name:asc,dataset_id:asc":
            return tuple(
                sorted(records, key=lambda record: (record.name.casefold(), record.dataset_id))
            )
        if sort == "created_at:desc,dataset_id:desc":
            return tuple(
                sorted(
                    records, key=lambda record: (record.created_at, record.dataset_id), reverse=True
                )
            )
        return tuple(
            sorted(
                records, key=lambda record: (record.activity_at, record.dataset_id), reverse=True
            )
        )

    def _page(
        self,
        records: tuple[DatasetPageRecord, ...],
        *,
        scope: DatasetPageScope,
        filters: DatasetPageFilters,
        sort: DatasetSort,
        after: str | None,
        before: str | None,
        limit: int,
    ) -> tuple[tuple[DatasetPageRecord, ...], DatasetPageInfo]:
        cursor = after or before
        index = self._cursor_index(
            records,
            scope=scope,
            filters=filters,
            sort=sort,
            cursor=cursor,
        )
        if not records:
            return (), DatasetPageInfo(
                has_next=False, has_previous=False, limit=limit, total_count="0"
            )
        if after is not None:
            start = index + 1
            visible = records[start : start + limit]
            has_previous = start > 0
            has_next = start + len(visible) < len(records)
        elif before is not None:
            end = index
            start = max(0, end - limit)
            visible = records[start:end]
            has_previous = start > 0
            has_next = end < len(records)
        else:
            visible = records[:limit]
            has_previous = False
            has_next = len(visible) < len(records)
        if not visible:
            return (), DatasetPageInfo(
                has_next=False,
                has_previous=bool(after),
                limit=limit,
                total_count=str(len(records)),
            )
        return (
            visible,
            DatasetPageInfo(
                after=self._encode_cursor(
                    scope=scope,
                    filters=filters,
                    sort=sort,
                    dataset_id=visible[-1].dataset_id,
                ),
                before=self._encode_cursor(
                    scope=scope,
                    filters=filters,
                    sort=sort,
                    dataset_id=visible[0].dataset_id,
                ),
                has_next=has_next,
                has_previous=has_previous,
                limit=limit,
                total_count=str(len(records)),
            ),
        )

    def _cursor_index(
        self,
        records: tuple[DatasetPageRecord, ...],
        *,
        scope: DatasetPageScope,
        filters: DatasetPageFilters,
        sort: DatasetSort,
        cursor: str | None,
    ) -> int:
        if cursor is None:
            return -1
        payload = self._cursor.decode(cursor)
        expected = {
            "kind": "p05-datasets",
            "organization_id": scope.organization_id,
            "project_id": scope.project_id,
            "region_code": scope.region_code,
            "sort": sort,
            "filters": canonical_hash(_filters_document(filters)),
        }
        if any(payload.get(key) != value for key, value in expected.items()):
            raise problem(
                status=400,
                code="INVALID_CURSOR",
                title="Invalid pagination cursor",
                detail="The cursor belongs to a different dataset query.",
            )
        dataset_id = payload.get("dataset_id")
        if not isinstance(dataset_id, str):
            raise problem(
                status=400,
                code="INVALID_CURSOR",
                title="Invalid pagination cursor",
                detail="The cursor does not contain a valid dataset boundary.",
            )
        for index, record in enumerate(records):
            if record.dataset_id == dataset_id:
                return index
        raise problem(
            status=400,
            code="INVALID_CURSOR",
            title="Invalid pagination cursor",
            detail="The cursor boundary is no longer available.",
        )

    def _encode_cursor(
        self,
        *,
        scope: DatasetPageScope,
        filters: DatasetPageFilters,
        sort: DatasetSort,
        dataset_id: str,
    ) -> str:
        return self._cursor.encode(
            {
                "kind": "p05-datasets",
                "organization_id": scope.organization_id,
                "project_id": scope.project_id,
                "region_code": scope.region_code,
                "sort": sort,
                "filters": canonical_hash(_filters_document(filters)),
                "dataset_id": dataset_id,
            }
        )

    def _audit(
        self,
        *,
        auth: AuthContext,
        scope: DatasetPageScope,
        action: str,
        resource_id: str,
        request_id: str,
        outcome: str,
        details: dict[str, object] | None = None,
    ) -> None:
        self._repository.append_audit(
            DatasetPageAuditEvent(
                project_id=scope.project_id,
                region_code=scope.region_code,
                actor_id=auth.subject_id,
                action=action,
                resource_id=resource_id,
                request_id=request_id,
                outcome=outcome,
                occurred_at=self._clock(),
                details=details,
            )
        )

    @staticmethod
    def _meta(*, request_id: str, now: datetime) -> DatasetPageMeta:
        return DatasetPageMeta(
            request_id=request_id,
            trace_id=request_id,
            correlation_id=request_id,
            generated_at=now,
            as_of=now,
        )
