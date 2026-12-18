"""Scoped persistence for P05 dataset-page projections."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Protocol, cast

from pydantic import TypeAdapter

from .models import (
    DatasetPageAsyncJob,
    DatasetPageDetailFacts,
    DatasetPageEpisodeRecord,
    DatasetPageEpisodeRevision,
    DatasetPageEpisodeRevisionHistoryItem,
    DatasetPageManifestEntry,
    DatasetPageOperationalInventoryItem,
    DatasetPageRecord,
    DatasetPageRequiredStorageItem,
    DatasetPageReturnedVersion,
    DatasetPageReviewDecision,
    DatasetPageReviewFinding,
    DatasetPageReviewingVersion,
    DatasetPageRevisionSnapshotReference,
    DatasetPageScope,
    DatasetPageSourceProvenance,
    DatasetPageVersion,
    DatasetPageVersionCapacityFacts,
    DatasetPageVersionContentProjection,
    DatasetPageVersionSchemaDetail,
    DatasetPageVersionSchemaSummary,
    DatasetWorkflowState,
)


@dataclass(frozen=True, slots=True)
class DatasetPageFilters:
    query: str | None = None
    robot_model_id: str | None = None
    robot_id: str | None = None
    collection_task_id: str | None = None
    task: str | None = None
    tag: str | None = None
    scene: str | None = None
    asset_state: str | None = None
    workflow_state: DatasetWorkflowState | None = None
    storage_class: str | None = None
    channels: tuple[str, ...] = ()
    channel_match: str = "all"
    created_from: date | None = None
    created_to: date | None = None


@dataclass(frozen=True, slots=True)
class DatasetPageVersionFilters:
    query: str | None = None
    kind: str | None = None
    status: str | None = None
    include_internal: bool = False


@dataclass(frozen=True, slots=True)
class DatasetPageSourceProvenanceFilters:
    query: str | None = None
    source_id: str | None = None


@dataclass(frozen=True, slots=True)
class DatasetPageEpisodeFilters:
    query: str | None = None
    task: str | None = None
    robot_id: str | None = None
    success_state: str | None = None
    started_from: datetime | None = None
    started_to: datetime | None = None
    included: bool | None = None
    review_statuses: tuple[str, ...] = ()
    has_finding: bool | None = None
    change_types: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class DatasetPageSummaryCounts:
    dataset_count: int
    episode_count: int
    pending_review_version_count: int
    returned_version_count: int
    actionable_draft_count: int


@dataclass(frozen=True, slots=True)
class DatasetPageFacetRow:
    robot_id: str | None
    robot_model_id: str | None
    task: str | None
    labels: tuple[str, ...]
    scene: str | None
    asset_state: str
    storage_class: str
    channels: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DatasetPageRecordKey:
    dataset_id: str
    etag: str
    name: str
    created_at: datetime
    activity_at: datetime


@dataclass(frozen=True, slots=True)
class DatasetPageEpisodeKey:
    episode_id: str
    revision_id: str
    ordinal: int
    started_at_ns: str


@dataclass(frozen=True, slots=True)
class DatasetPageAuditEvent:
    project_id: str
    region_code: str
    actor_id: str
    action: str
    resource_id: str
    request_id: str
    outcome: str
    occurred_at: datetime
    before_hash: str | None = None
    after_hash: str | None = None
    details: Mapping[str, object] | None = None


class DatasetPageDuplicateError(RuntimeError):
    pass


class DatasetPagePreconditionError(RuntimeError):
    pass


class DatasetPageRepository(Protocol):
    def has_organization_project(self, *, organization_id: str, project_id: str) -> bool: ...

    def list_records(
        self, *, scope: DatasetPageScope, filters: DatasetPageFilters
    ) -> tuple[DatasetPageRecord, ...]: ...

    def get_record(
        self, *, scope: DatasetPageScope, dataset_id: str
    ) -> DatasetPageRecord | None: ...

    def get_version(
        self, *, scope: DatasetPageScope, dataset_id: str, version_id: str
    ) -> DatasetPageVersion | None: ...

    def list_versions(
        self,
        *,
        scope: DatasetPageScope,
        dataset_id: str,
        filters: DatasetPageVersionFilters,
    ) -> tuple[DatasetPageVersion, ...]: ...

    def detail_facts(
        self, *, scope: DatasetPageScope, dataset_id: str
    ) -> DatasetPageDetailFacts | None: ...

    def working_version_id(self, *, scope: DatasetPageScope, dataset_id: str) -> str | None: ...

    def schema_summary(
        self, *, scope: DatasetPageScope, dataset_id: str, version_id: str
    ) -> DatasetPageVersionSchemaSummary | None: ...

    def list_source_provenance(
        self,
        *,
        scope: DatasetPageScope,
        dataset_id: str,
        version_id: str,
        filters: DatasetPageSourceProvenanceFilters,
    ) -> tuple[DatasetPageSourceProvenance, ...]: ...

    def capacity_facts(
        self, *, scope: DatasetPageScope, dataset_id: str, version_id: str
    ) -> DatasetPageVersionCapacityFacts | None: ...

    def list_episodes(
        self,
        *,
        scope: DatasetPageScope,
        dataset_id: str,
        version_id: str,
        filters: DatasetPageEpisodeFilters,
    ) -> tuple[DatasetPageEpisodeRecord, ...]: ...

    def content_projection(
        self, *, scope: DatasetPageScope, dataset_id: str, version_id: str
    ) -> DatasetPageVersionContentProjection | None: ...

    def episode_revision(
        self, *, scope: DatasetPageScope, dataset_id: str, version_id: str, revision_id: str
    ) -> DatasetPageEpisodeRevision | None: ...

    def find_rollout_revisions(
        self, *, scope: DatasetPageScope, dataset_id: str, version_id: str, rollout_id: str
    ) -> tuple[DatasetPageEpisodeRevision, ...]: ...

    def list_episode_revisions(
        self, *, scope: DatasetPageScope, dataset_id: str, version_id: str
    ) -> tuple[DatasetPageEpisodeRevision, ...]: ...

    def list_episode_revision_history(
        self, *, scope: DatasetPageScope, dataset_id: str, episode_id: str
    ) -> tuple[DatasetPageEpisodeRevisionHistoryItem, ...]: ...

    def schema_detail(
        self, *, scope: DatasetPageScope, dataset_id: str, version_id: str
    ) -> DatasetPageVersionSchemaDetail | None: ...

    def list_manifest_entries(
        self, *, scope: DatasetPageScope, dataset_id: str, version_id: str
    ) -> tuple[DatasetPageManifestEntry, ...]: ...

    def list_required_storage(
        self, *, scope: DatasetPageScope, dataset_id: str, version_id: str
    ) -> tuple[DatasetPageRequiredStorageItem, ...]: ...

    def list_operational_inventory(
        self,
        *,
        scope: DatasetPageScope,
        dataset_id: str,
        version_id: str,
        operational_revision: str,
    ) -> tuple[DatasetPageOperationalInventoryItem, ...]: ...

    def get_async_job(
        self, *, scope: DatasetPageScope, job_id: str
    ) -> DatasetPageAsyncJob | None: ...

    def apply_review_approval(
        self,
        *,
        expected_version_etag: str,
        expected_dataset_etag: str,
        previous_version: DatasetPageReviewingVersion,
        next_version: DatasetPageReviewingVersion,
        next_record: DatasetPageRecord,
        decision: DatasetPageReviewDecision,
        job: DatasetPageAsyncJob,
        audit_event: DatasetPageAuditEvent,
    ) -> None: ...

    def apply_review_return(
        self,
        *,
        expected_version_etag: str,
        expected_dataset_etag: str,
        previous_version: DatasetPageReviewingVersion,
        next_version: DatasetPageReturnedVersion,
        next_record: DatasetPageRecord,
        decision: DatasetPageReviewDecision,
        findings: tuple[DatasetPageReviewFinding, ...],
        successor_draft_id: str,
        supersedes_draft_id: str,
        episode_updates: tuple[DatasetPageEpisodeRecord, ...],
        audit_event: DatasetPageAuditEvent,
    ) -> None: ...

    def create_async_job(
        self,
        *,
        scope: DatasetPageScope,
        dataset_id: str,
        version_id: str,
        job: DatasetPageAsyncJob,
        audit_event: DatasetPageAuditEvent,
    ) -> None: ...

    def create_record(
        self, *, record: DatasetPageRecord, audit_event: DatasetPageAuditEvent
    ) -> DatasetPageRecord: ...

    def append_audit(self, event: DatasetPageAuditEvent) -> None: ...




class DbApiCursor(Protocol):
    description: Sequence[Sequence[Any]] | None

    def execute(self, query: str, params: Sequence[object] = ()) -> object: ...

    def fetchone(self) -> object | None: ...

    def fetchall(self) -> Sequence[object]: ...

    def close(self) -> None: ...


class DbApiConnection(Protocol):
    def cursor(self) -> DbApiCursor: ...

    def commit(self) -> None: ...

    def rollback(self) -> None: ...

    def close(self) -> None: ...


ConnectionFactory = Callable[[], DbApiConnection]


def _key(scope: DatasetPageScope, dataset_id: str) -> tuple[str, str, str, str]:
    return (scope.organization_id, scope.project_id, scope.region_code, dataset_id)


def _version_key(
    scope: DatasetPageScope, dataset_id: str, version_id: str
) -> tuple[str, str, str, str, str]:
    return (*_key(scope, dataset_id), version_id)


def _provenance_key(
    scope: DatasetPageScope, dataset_id: str, version_id: str, provenance_id: str
) -> tuple[str, str, str, str, str, str]:
    return (*_version_key(scope, dataset_id, version_id), provenance_id)


def _episode_key(
    scope: DatasetPageScope, dataset_id: str, version_id: str, episode_id: str
) -> tuple[str, str, str, str, str, str]:
    return (*_version_key(scope, dataset_id, version_id), episode_id)


def _revision_key(
    scope: DatasetPageScope, dataset_id: str, version_id: str, revision_id: str
) -> tuple[str, str, str, str, str, str]:
    return (*_version_key(scope, dataset_id, version_id), revision_id)


def _manifest_entry_key(
    scope: DatasetPageScope, dataset_id: str, version_id: str, entry_id: str
) -> tuple[str, str, str, str, str, str]:
    return (*_version_key(scope, dataset_id, version_id), entry_id)


def _storage_key(
    scope: DatasetPageScope, dataset_id: str, version_id: str, object_id: str
) -> tuple[str, str, str, str, str, str]:
    return (*_version_key(scope, dataset_id, version_id), object_id)


def _inventory_key(
    scope: DatasetPageScope, dataset_id: str, version_id: str, inventory_id: str
) -> tuple[str, str, str, str, str, str]:
    return (*_version_key(scope, dataset_id, version_id), inventory_id)


def _row(cursor: DbApiCursor, raw: object) -> dict[str, object]:
    if isinstance(raw, Mapping):
        return {str(key): value for key, value in raw.items()}
    if cursor.description is None:
        raise RuntimeError("database cursor did not describe result columns")
    return dict(
        zip(
            (str(column[0]) for column in cursor.description),
            cast(Sequence[object], raw),
            strict=True,
        )
    )


def _decode_json(value: object) -> object:
    return json.loads(value) if isinstance(value, str) else value


def _record(value: object) -> DatasetPageRecord:
    return DatasetPageRecord.model_validate(_decode_json(value))


_VERSION_ADAPTER: TypeAdapter[DatasetPageVersion] = TypeAdapter(DatasetPageVersion)


def _version(value: object) -> DatasetPageVersion:
    return _VERSION_ADAPTER.validate_python(_decode_json(value))


def _detail_facts(value: object) -> DatasetPageDetailFacts:
    return DatasetPageDetailFacts.model_validate(_decode_json(value))


def _schema_summary(value: object) -> DatasetPageVersionSchemaSummary:
    return DatasetPageVersionSchemaSummary.model_validate(_decode_json(value))


def _source_provenance(value: object) -> DatasetPageSourceProvenance:
    return DatasetPageSourceProvenance.model_validate(_decode_json(value))


def _capacity_facts(value: object) -> DatasetPageVersionCapacityFacts:
    return DatasetPageVersionCapacityFacts.model_validate(_decode_json(value))


def _episode(value: object) -> DatasetPageEpisodeRecord:
    return DatasetPageEpisodeRecord.model_validate(_decode_json(value))


def _content_projection(value: object) -> DatasetPageVersionContentProjection:
    return DatasetPageVersionContentProjection.model_validate(_decode_json(value))


def _episode_revision(value: object) -> DatasetPageEpisodeRevision:
    return DatasetPageEpisodeRevision.model_validate(_decode_json(value))


def _episode_revision_history_item(
    version: DatasetPageVersion,
    revision: DatasetPageEpisodeRevision,
) -> DatasetPageEpisodeRevisionHistoryItem:
    if (
        version.scope != revision.scope
        or version.dataset_id != revision.dataset_id
        or version.version_id != revision.version_id
    ):
        raise RuntimeError("episode revision history has mismatched version identity")
    return DatasetPageEpisodeRevisionHistoryItem(
        scope=revision.scope,
        dataset_id=revision.dataset_id,
        episode_id=revision.episode_id,
        version_id=version.version_id,
        display_version=version.display_version,
        version_kind=version.kind,
        version_status=version.status,
        version_created_at=version.created_at,
        version_published_at=(version.published_at if version.status == "READY" else None),
        selected_revision=DatasetPageRevisionSnapshotReference(
            episode_id=revision.episode_id,
            revision_id=revision.revision_id,
            ordinal=revision.ordinal,
            content_sha256=revision.content_sha256,
        ),
    )


def _schema_detail(value: object) -> DatasetPageVersionSchemaDetail:
    return DatasetPageVersionSchemaDetail.model_validate(_decode_json(value))


def _manifest_entry(value: object) -> DatasetPageManifestEntry:
    return DatasetPageManifestEntry.model_validate(_decode_json(value))


def _required_storage(value: object) -> DatasetPageRequiredStorageItem:
    return DatasetPageRequiredStorageItem.model_validate(_decode_json(value))


def _operational_inventory(value: object) -> DatasetPageOperationalInventoryItem:
    return DatasetPageOperationalInventoryItem.model_validate(_decode_json(value))


def _async_job(value: object) -> DatasetPageAsyncJob:
    return DatasetPageAsyncJob.model_validate(_decode_json(value))


def _document(value: object) -> str:
    if hasattr(value, "model_dump"):
        value = cast(Any, value).model_dump(mode="json")
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _matches(
    record: DatasetPageRecord,
    filters: DatasetPageFilters,
    *,
    task_matches: bool,
) -> bool:
    metadata = record.metadata
    if filters.query:
        needle = filters.query.casefold()
        if needle not in record.name.casefold() and needle not in record.dataset_id.casefold():
            return False
    if filters.tag:
        needle = filters.tag.casefold()
        if not any(needle in label.casefold() for label in record.labels):
            return False
    values = (
        (filters.robot_model_id, metadata.robot_model_id),
        (filters.robot_id, metadata.robot_id),
        (filters.collection_task_id, metadata.collection_task_id),
        (filters.scene, metadata.scene),
        (filters.asset_state, metadata.asset_state),
        (filters.storage_class, metadata.storage_class),
    )
    if not task_matches or any(
        expected is not None and expected != actual for expected, actual in values
    ):
        return False
    workflow_counts = {
        "pendingReview": record.pending_review_version_count,
        "returned": record.returned_version_count,
        "actionableDraft": record.actionable_draft_count,
    }
    if filters.workflow_state is not None and int(workflow_counts[filters.workflow_state]) <= 0:
        return False
    selected = set(filters.channels)
    channels = set(metadata.channels)
    if selected and (
        (filters.channel_match == "all" and not selected.issubset(channels))
        or (filters.channel_match == "any" and not selected.intersection(channels))
    ):
        return False
    created = record.created_at.date()
    return not (
        (filters.created_from is not None and created < filters.created_from)
        or (filters.created_to is not None and created > filters.created_to)
    )


def _matches_version(version: DatasetPageVersion, filters: DatasetPageVersionFilters) -> bool:
    if filters.query:
        needle = filters.query.casefold()
        if (
            needle not in version.version_id.casefold()
            and needle not in version.display_version.casefold()
        ):
            return False
    return (filters.kind is None or version.kind == filters.kind) and (
        filters.status is None or version.status == filters.status
    )


def _matches_source_provenance(
    item: DatasetPageSourceProvenance, filters: DatasetPageSourceProvenanceFilters
) -> bool:
    if filters.source_id is not None and item.source_id != filters.source_id:
        return False
    if not filters.query:
        return True
    needle = filters.query.casefold()
    return any(
        needle in value.casefold()
        for value in (
            item.provenance_id,
            item.upload_id,
            item.source_id or "",
            item.source_display_name or "",
            item.source_manifest_id,
        )
    )


def _matches_episode(item: DatasetPageEpisodeRecord, filters: DatasetPageEpisodeFilters) -> bool:
    if filters.query:
        needle = filters.query.casefold()
        if not any(
            needle in value.casefold()
            for value in (item.episode_id, item.task or "", item.robot_id or "")
        ):
            return False
    if filters.task is not None and filters.task.casefold() not in (item.task or "").casefold():
        return False
    if filters.robot_id is not None and item.robot_id != filters.robot_id:
        return False
    if filters.success_state is not None and item.success_state != filters.success_state:
        return False
    if filters.included is not None and item.included != filters.included:
        return False
    if filters.review_statuses and item.review_status not in filters.review_statuses:
        return False
    if filters.has_finding is not None and item.has_finding != filters.has_finding:
        return False
    if filters.change_types and item.change_type not in filters.change_types:
        return False
    return not (
        (
            filters.started_from is not None
            and (item.started_at is None or item.started_at < filters.started_from)
        )
        or (
            filters.started_to is not None
            and (item.started_at is None or item.started_at > filters.started_to)
        )
    )


from .repository_memory import InMemoryDatasetPageRepository as InMemoryDatasetPageRepository
from .repository_postgres import PostgresDatasetPageRepository as PostgresDatasetPageRepository
