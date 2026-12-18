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
    DatasetPageCapabilities,
    DatasetPageCapabilitiesEnvelope,
    DatasetPageDataset,
    DatasetPageDatasetEnvelope,
    DatasetPageFacets,
    DatasetPageFacetsEnvelope,
    DatasetPageInfo,
    DatasetPageListEnvelope,
    DatasetPageListItem,
    DatasetPageMeta,
    DatasetPageMetadata,
    DatasetPageMutationRecord,
    DatasetPageRecord,
    DatasetPageScope,
    DatasetPageSummary,
    DatasetPageSummaryEnvelope,
    DatasetPageVersion,
)
from .repository import (
    DatasetPageAuditEvent,
    DatasetPageDuplicateError,
    DatasetPageFacetRow,
    DatasetPageFilters,
    DatasetPageRecordKey,
    DatasetPageRepository,
    DatasetPageSummaryCounts,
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


from .internal.episode_queries import _DatasetEpisodeQueryMixin
from .internal.version_queries import _DatasetVersionQueryMixin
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
    _facets,
    _filters_document,
    _snapshot_id,
    _validated_filters,
    _version_precondition_failed,
)
from .review_service import _DatasetReviewMixin


class DatasetPageService(
    _DatasetVersionQueryMixin,
    _DatasetEpisodeQueryMixin,
    _DatasetReviewMixin,
):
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
