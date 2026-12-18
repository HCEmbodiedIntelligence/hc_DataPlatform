"""Shared router state, dependency aliases, and filter builders for P05 datasets router."""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Any, Literal

from fastapi import Depends, Header, Query, Request, Response

from ..models import (
    DatasetWorkflowState,
)
from ..service import DatasetPageService
from .repository_contracts import (
    DatasetPageFilters,
)

_service = DatasetPageService.in_memory()

PROBLEM_RESPONSES: dict[int | str, dict[str, Any]] = {
    status: {
        "description": "The dataset-page request could not be completed.",
        "content": {
            "application/problem+json": {"schema": {"$ref": "#/components/schemas/ProblemDetails"}}
        },
    }
    for status in (400, 401, 403, 404, 409, 412, 422, 500)
}


def configure_dataset_page(service: DatasetPageService) -> None:
    global _service
    _service = service


def get_dataset_page_service() -> DatasetPageService:
    return _service


ServiceDependency = Annotated[DatasetPageService, Depends(get_dataset_page_service)]
OrganizationHeader = Annotated[str, Header(alias="X-Organization-Id", min_length=1, max_length=128)]
RegionHeader = Annotated[str, Header(alias="X-Region-Code", min_length=1, max_length=64)]
IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=256)]
IfMatch = Annotated[str, Header(alias="If-Match", min_length=3, max_length=256)]
OptionalQueryText = Annotated[str | None, Query(min_length=1, max_length=256)]
DatasetTaskQuery = Annotated[
    str | None,
    Query(
        min_length=1,
        max_length=256,
        description=(
            "Case-insensitive plain-text substring matched against the dataset task "
            "or any dataset Episode task."
        ),
    ),
]
CollectionTaskQuery = Annotated[
    str | None,
    Query(
        min_length=1,
        max_length=128,
        description="Exact immutable collection-task identity owned by the Dataset.",
    ),
]
OptionalDate = Annotated[date | None, Query()]
OptionalDateTime = Annotated[datetime | None, Query()]
OptionalCursor = Annotated[str | None, Query(min_length=1, max_length=16_384)]
OptionalSnapshotToken = Annotated[str | None, Query(min_length=16, max_length=2048)]
SnapshotToken = Annotated[str, Query(min_length=16, max_length=2048)]
OperationalRevision = Annotated[str, Query(min_length=1, max_length=256)]
RepeatedQuery = Annotated[list[str] | None, Query()]
DatasetSort = Literal[
    "activity_at:desc,dataset_id:desc",
    "created_at:desc,dataset_id:desc",
    "name:asc,dataset_id:asc",
]
ChannelMatch = Literal["all", "any"]
WorkflowStateQuery = Annotated[
    DatasetWorkflowState | None,
    Query(description="Require the selected workflow count to be greater than zero."),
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
RequiredStorageSort = Literal["role:asc,object_id:asc"]
OperationalInventorySort = Literal["created_at:desc,inventory_id:desc"]


def _request_id(request: Request) -> str:
    value = getattr(request.state, "request_id", None)
    return value if isinstance(value, str) and value else "request-id-unavailable"


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


def _filters(
    *,
    q: str | None,
    robot_model_id: str | None,
    robot_id: str | None,
    task: str | None,
    tag: str | None,
    scene: str | None,
    asset_state: str | None,
    workflow_state: DatasetWorkflowState | None,
    storage_class: str | None,
    channels: list[str] | None,
    channel_match: ChannelMatch,
    created_from: date | None,
    created_to: date | None,
    collection_task_id: str | None = None,
) -> DatasetPageFilters:
    return DatasetPageFilters(
        query=q,
        robot_model_id=robot_model_id,
        robot_id=robot_id,
        collection_task_id=collection_task_id,
        task=task,
        tag=tag,
        scene=scene,
        asset_state=asset_state,
        workflow_state=workflow_state,
        storage_class=storage_class,
        channels=tuple(channels or ()),
        channel_match=channel_match,
        created_from=created_from,
        created_to=created_to,
    )
