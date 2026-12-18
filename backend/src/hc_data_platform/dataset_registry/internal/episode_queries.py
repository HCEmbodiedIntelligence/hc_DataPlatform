"""Episode, revision, and export lookup methods for DatasetPageService."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any, Literal, TypeVar

from hc_data_platform.core.errors import problem
from hc_data_platform.security.audit import canonical_hash
from hc_data_platform.security.auth import AuthContext

from ..models import (
    DatasetPageEpisodeListEnvelope,
    DatasetPageEpisodeRecord,
    DatasetPageEpisodeRevision,
    DatasetPageEpisodeRevisionEnvelope,
    DatasetPageEpisodeRevisionHistoryEnvelope,
    DatasetPageInfo,
    DatasetPageScope,
    DatasetPageVersion,
    DatasetPageVersionContentProjection,
)
from ..repository import (
    DatasetPageEpisodeFilters,
    DatasetPageEpisodeKey,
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
    _episode_filters_document,
    _projection_snapshot_id,
    _public_episode,
    _require_page_limit,
    _validated_episode_filters,
)


class _DatasetEpisodeQueryMixin:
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
