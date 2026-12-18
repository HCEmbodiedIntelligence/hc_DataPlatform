"""Pure filter validation, cursor/ID builders, catalog, and facet helpers for DatasetPageService."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, TypeVar
from uuid import NAMESPACE_URL, uuid5

from hc_data_platform.core.errors import problem
from hc_data_platform.core.etag import make_etag
from hc_data_platform.security.audit import canonical_hash

from .models import (
    DatasetPageApproveReviewMutationRecord,
    DatasetPageAsyncJobMutationRecord,
    DatasetPageEpisodeListItem,
    DatasetPageEpisodeRecord,
    DatasetPageFacetValue,
    DatasetPageMutationRecord,
    DatasetPageRecord,
    DatasetPageReturnReviewMutationRecord,
    DatasetPageReviewFindingCatalog,
    DatasetPageReviewFindingType,
    DatasetPageReviewSeverity,
    DatasetPageScope,
)
from .repository import (
    DatasetPageEpisodeFilters,
    DatasetPageFilters,
    DatasetPageRecordKey,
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




@dataclass(frozen=True, slots=True)
class DatasetPageMutationOutcome:
    record: DatasetPageMutationRecord
    replayed: bool


@dataclass(frozen=True, slots=True)
class DatasetPageApproveReviewOutcome:
    record: DatasetPageApproveReviewMutationRecord
    replayed: bool


@dataclass(frozen=True, slots=True)
class DatasetPageReturnReviewOutcome:
    record: DatasetPageReturnReviewMutationRecord
    replayed: bool


@dataclass(frozen=True, slots=True)
class DatasetPageAsyncJobOutcome:
    record: DatasetPageAsyncJobMutationRecord
    replayed: bool


def _review_catalog() -> DatasetPageReviewFindingCatalog:
    """The server-owned, versioned finding catalog used for P07 review commands."""

    severities = (
        DatasetPageReviewSeverity(code="LOW", label="Low", rank=1),
        DatasetPageReviewSeverity(code="MEDIUM", label="Medium", rank=2),
        DatasetPageReviewSeverity(code="HIGH", label="High", rank=3),
        DatasetPageReviewSeverity(code="CRITICAL", label="Critical", rank=4),
    )
    return DatasetPageReviewFindingCatalog(
        version="dataset-version-review-catalog/v1",
        finding_types=(
            DatasetPageReviewFindingType(
                code="RANGE_QUALITY",
                label="Range quality",
                allowed_severities=("LOW", "MEDIUM", "HIGH", "CRITICAL"),
            ),
            DatasetPageReviewFindingType(
                code="DATA_GAP",
                label="Data gap",
                allowed_severities=("MEDIUM", "HIGH", "CRITICAL"),
            ),
        ),
        severities=severities,
        note_min_length=1,
        note_max_length=8192,
    )


def _next_etag(current: str, action: str, identity: str) -> str:
    return str(make_etag({"current": current, "action": action, "identity": identity}))


def _next_version_token(current: str, action: str, identity: str) -> str:
    return canonical_hash({"current": current, "action": action, "identity": identity})


def _review_decision_id(
    *, scope: DatasetPageScope, version_id: str, idempotency_key: str, decision: str
) -> str:
    seed = "/".join(
        (
            "p07-review-decision",
            scope.organization_id,
            scope.project_id,
            scope.region_code,
            version_id,
            decision,
            idempotency_key,
        )
    )
    return f"review_decision_{uuid5(NAMESPACE_URL, seed)}"


def _review_finding_id(review_decision_id: str, ordinal: int) -> str:
    return f"review_finding_{uuid5(NAMESPACE_URL, f'{review_decision_id}:{ordinal}')}"


def _successor_draft_id(review_decision_id: str) -> str:
    return f"draft_{uuid5(NAMESPACE_URL, f'{review_decision_id}:successor')}"


def _dataset_job_id(
    *,
    scope: DatasetPageScope,
    dataset_id: str,
    version_id: str,
    idempotency_key: str,
    kind: str,
) -> str:
    seed = "/".join(
        (
            "p07-dataset-job",
            scope.organization_id,
            scope.project_id,
            scope.region_code,
            dataset_id,
            version_id,
            kind,
            idempotency_key,
        )
    )
    return f"job_{uuid5(NAMESPACE_URL, seed)}"


def _version_precondition_failed() -> Exception:
    return problem(
        status=412,
        code="ETAG_MISMATCH",
        title="Resource version changed",
        detail="Reload the fixed version before retrying this mutation.",
    )


def _dataset_id(scope: DatasetPageScope, idempotency_key: str) -> str:
    seed = "/".join(
        ("p05-dataset", scope.organization_id, scope.project_id, scope.region_code, idempotency_key)
    )
    return f"dataset_{uuid5(NAMESPACE_URL, seed)}"


def _validated_filters(filters: DatasetPageFilters) -> DatasetPageFilters:
    if filters.workflow_state not in {None, "pendingReview", "returned", "actionableDraft"}:
        raise problem(
            status=422,
            code="WORKFLOW_STATE_INVALID",
            title="Invalid workflow state",
            detail="Workflow state is not supported.",
        )
    if filters.channel_match not in {"all", "any"}:
        raise problem(
            status=422,
            code="CHANNEL_MATCH_INVALID",
            title="Invalid channel match",
            detail="Channel matching must be either all or any.",
        )
    if (
        filters.created_from is not None
        and filters.created_to is not None
        and filters.created_from > filters.created_to
    ):
        raise problem(
            status=422,
            code="CREATED_RANGE_INVALID",
            title="Invalid creation range",
            detail="The start date must not be after the end date.",
        )
    channels = tuple(
        dict.fromkeys(channel.strip() for channel in filters.channels if channel.strip())
    )
    if len(channels) > 64 or any(len(channel) > 256 for channel in channels):
        raise problem(
            status=422,
            code="CHANNEL_FILTER_INVALID",
            title="Invalid channel filter",
            detail="At most 64 channel filters of 256 characters are allowed.",
        )
    return DatasetPageFilters(
        query=_clean(filters.query),
        robot_model_id=_clean(filters.robot_model_id),
        robot_id=_clean(filters.robot_id),
        collection_task_id=_clean(filters.collection_task_id),
        task=_clean(filters.task),
        tag=_bounded_clean(filters.tag, maximum=256, code="TAG_FILTER_INVALID"),
        scene=_clean(filters.scene),
        asset_state=_clean(filters.asset_state),
        workflow_state=filters.workflow_state,
        storage_class=_clean(filters.storage_class),
        channels=channels,
        channel_match=filters.channel_match,
        created_from=filters.created_from,
        created_to=filters.created_to,
    )


def _validated_version_filters(filters: DatasetPageVersionFilters) -> DatasetPageVersionFilters:
    kind = _clean(filters.kind)
    status = _clean(filters.status)
    if kind is not None:
        kind = kind.upper()
    if status is not None:
        status = status.upper()
    if kind not in {None, "RAW", "CLEANED"}:
        raise problem(
            status=422,
            code="VERSION_KIND_INVALID",
            title="Invalid version kind",
            detail="Version kind must be RAW or CLEANED.",
        )
    if status not in {None, "REVIEWING", "RETURNED", "READY"}:
        raise problem(
            status=422,
            code="VERSION_STATUS_INVALID",
            title="Invalid version status",
            detail="Version status is not supported by this page projection.",
        )
    return DatasetPageVersionFilters(query=_clean(filters.query), kind=kind, status=status)


def _validated_source_provenance_filters(
    filters: DatasetPageSourceProvenanceFilters,
) -> DatasetPageSourceProvenanceFilters:
    query = _clean(filters.query)
    source_id = _clean(filters.source_id)
    if (query is not None and len(query) > 256) or (source_id is not None and len(source_id) > 128):
        raise problem(
            status=422,
            code="SOURCE_PROVENANCE_FILTER_INVALID",
            title="Invalid source provenance filter",
            detail="Source provenance filter values exceed their permitted length.",
        )
    return DatasetPageSourceProvenanceFilters(query=query, source_id=source_id)


def _validated_episode_filters(filters: DatasetPageEpisodeFilters) -> DatasetPageEpisodeFilters:
    if (
        filters.started_from is not None
        and filters.started_to is not None
        and filters.started_from > filters.started_to
    ):
        raise problem(
            status=422,
            code="EPISODE_STARTED_RANGE_INVALID",
            title="Invalid episode start range",
            detail="The start boundary must not be after the end boundary.",
        )
    success_state = _clean(filters.success_state)
    if success_state is not None:
        success_state = success_state.upper()
    if success_state not in {None, "SUCCEEDED", "FAILED", "UNKNOWN"}:
        raise problem(
            status=422,
            code="EPISODE_SUCCESS_STATE_INVALID",
            title="Invalid episode success state",
            detail="Episode success state is not supported by this page projection.",
        )
    review_statuses = _normalized_text_values(filters.review_statuses, maximum=64, item_maximum=64)
    change_types = _normalized_text_values(filters.change_types, maximum=64, item_maximum=128)
    return DatasetPageEpisodeFilters(
        query=_bounded_clean(filters.query, maximum=256, code="EPISODE_FILTER_INVALID"),
        task=_bounded_clean(filters.task, maximum=256, code="EPISODE_FILTER_INVALID"),
        robot_id=_bounded_clean(filters.robot_id, maximum=256, code="EPISODE_FILTER_INVALID"),
        success_state=success_state,
        started_from=filters.started_from,
        started_to=filters.started_to,
        included=filters.included,
        review_statuses=tuple(value.upper() for value in review_statuses),
        has_finding=filters.has_finding,
        change_types=change_types,
    )


def _bounded_clean(value: str | None, *, maximum: int, code: str) -> str | None:
    cleaned = _clean(value)
    if cleaned is not None and len(cleaned) > maximum:
        raise problem(
            status=422,
            code=code,
            title="Invalid page filter",
            detail="A page filter exceeds its permitted length.",
        )
    return cleaned


def _normalized_text_values(
    values: tuple[str, ...], *, maximum: int, item_maximum: int
) -> tuple[str, ...]:
    normalized = tuple(dict.fromkeys(value.strip() for value in values if value.strip()))
    if len(normalized) > maximum or any(len(value) > item_maximum for value in normalized):
        raise problem(
            status=422,
            code="EPISODE_FILTER_INVALID",
            title="Invalid episode filter",
            detail="Episode filter values exceed their permitted count or length.",
        )
    return normalized


def _require_page_limit(limit: int, *, allowed: set[int]) -> None:
    if limit not in allowed:
        raise problem(
            status=422,
            code="PAGE_LIMIT_INVALID",
            title="Invalid page size",
            detail="Page size is not supported by this page projection.",
        )


def _version_filters_document(filters: DatasetPageVersionFilters) -> dict[str, object]:
    return {"q": filters.query, "version_kind": filters.kind, "version_status": filters.status}


def _source_provenance_filters_document(
    filters: DatasetPageSourceProvenanceFilters,
) -> dict[str, object]:
    return {"q": filters.query, "source_id": filters.source_id}


def _episode_filters_document(filters: DatasetPageEpisodeFilters) -> dict[str, object]:
    return {
        "q": filters.query,
        "task": filters.task,
        "robot_id": filters.robot_id,
        "success_state": filters.success_state,
        "started_from": (
            None if filters.started_from is None else filters.started_from.isoformat()
        ),
        "started_to": None if filters.started_to is None else filters.started_to.isoformat(),
        "included": filters.included,
        "review_status": list(filters.review_statuses),
        "has_finding": filters.has_finding,
        "change_type": list(filters.change_types),
    }


def _projection_snapshot_id(
    *, kind: str, filters: dict[str, object], identifiers: tuple[str, ...]
) -> str:
    return f"snapshot_{canonical_hash({'kind': kind, 'filters': filters, 'records': identifiers})}"


def _public_episode(record: DatasetPageEpisodeRecord) -> DatasetPageEpisodeListItem:
    return DatasetPageEpisodeListItem(
        scope=record.scope,
        dataset_id=record.dataset_id,
        version_id=record.version_id,
        episode_id=record.episode_id,
        selected_revision=record.selected_revision,
        included=record.included,
        success_state=record.success_state,
        task=record.task,
        robot_id=record.robot_id,
        review_status=record.review_status,
        review_finding_count=record.review_finding_count,
    )


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip()
    return normalized or None


def _filters_document(filters: DatasetPageFilters) -> dict[str, object]:
    return {
        "q": filters.query,
        "robot_model_id": filters.robot_model_id,
        "robot_id": filters.robot_id,
        "collection_task_id": filters.collection_task_id,
        "task": filters.task,
        "tag": filters.tag,
        "scene": filters.scene,
        "asset_state": filters.asset_state,
        "workflow_state": filters.workflow_state,
        "storage_class": filters.storage_class,
        "channels": list(filters.channels),
        "channel_match": filters.channel_match,
        "created_from": None if filters.created_from is None else filters.created_from.isoformat(),
        "created_to": None if filters.created_to is None else filters.created_to.isoformat(),
    }


def _facets(values: Iterable[object]) -> tuple[DatasetPageFacetValue, ...]:
    counts = Counter(str(value) for value in values if isinstance(value, str) and value)
    return tuple(
        DatasetPageFacetValue(value=value, count=str(count))
        for value, count in sorted(counts.items())
    )


def _snapshot_id(
    records: tuple[DatasetPageRecord | DatasetPageRecordKey, ...],
    filters: DatasetPageFilters,
) -> str:
    payload = {
        "filters": _filters_document(filters),
        "records": [f"{record.dataset_id}:{record.etag}" for record in records],
    }
    return f"snapshot_{canonical_hash(payload)}"
