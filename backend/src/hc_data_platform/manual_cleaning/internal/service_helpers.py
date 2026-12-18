"""Authorization, cursor paging, presentation, and validation helpers for ManualIssueService."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING
from uuid import NAMESPACE_URL, uuid5

from hc_data_platform.core.errors import problem
from hc_data_platform.security.audit import canonical_hash
from hc_data_platform.security.auth import AuthContext
from hc_data_platform.security.scope import ScopeGuard
from hc_data_platform.security.versioning import ResourceVersion

from ..models import (
    CleaningDraftId,
    ManualCleaningDraftRecord,
    ManualIssueAuditEvent,
    ManualIssueBlockedReason,
    ManualIssueDraftCandidate,
    ManualIssueDraftContext,
    ManualIssueListItem,
    ManualIssuePageInfo,
    ManualIssueRecord,
    ManualIssueScope,
    ManualIssueSourceFacts,
)
from .repository_contracts import (
    ManualIssueFilters,
    ManualIssueRepository,
)

if TYPE_CHECKING:
    from ..service import Clock, ManualIssueSort


class _ManualIssueServiceMixin:
    _repository: ManualIssueRepository
    _clock: Clock

    def _authorize_read(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
    ) -> ManualIssueScope:
        ScopeGuard.require(auth, project_id, region_code)
        auth.require_capability("manual_issue.read", project_id)
        return self._scope(organization_id, project_id, region_code)

    def _authorize_create(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
    ) -> ManualIssueScope:
        ScopeGuard.require(auth, project_id, region_code)
        auth.require_capability("manual_issue.create", project_id)
        return self._scope(organization_id, project_id, region_code)

    def _authorize_triage(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
    ) -> ManualIssueScope:
        ScopeGuard.require(auth, project_id, region_code)
        auth.require_capability("manual_issue.triage", project_id)
        return self._scope(organization_id, project_id, region_code)

    def _authorize_cleaning_create(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
    ) -> ManualIssueScope:
        ScopeGuard.require(auth, project_id, region_code)
        auth.require_capability("cleaning.create", project_id)
        return self._scope(organization_id, project_id, region_code)

    def _authorize_resolve(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
    ) -> ManualIssueScope:
        ScopeGuard.require(auth, project_id, region_code)
        auth.require_capability("manual_issue.resolve", project_id)
        return self._scope(organization_id, project_id, region_code)

    def _scope(self, organization_id: str, project_id: str, region_code: str) -> ManualIssueScope:
        if not self._repository.has_organization_project(
            organization_id=organization_id,
            project_id=project_id,
        ):
            raise problem(
                status=403,
                code="ORGANIZATION_SCOPE_DENIED",
                title="Organization access denied",
                detail="The selected organization is not bound to this project.",
            )
        return ManualIssueScope(
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )

    def _required_issue(self, *, scope: ManualIssueScope, issue_id: str) -> ManualIssueRecord:
        record = self._repository.get_issue(scope=scope, issue_id=issue_id)
        if record is None:
            raise problem(
                status=404,
                code="MANUAL_ISSUE_NOT_FOUND",
                title="ManualIssue not found",
                detail="The ManualIssue does not exist in the selected scope.",
            )
        return record

    @staticmethod
    def _require_etag(*, record: ManualIssueRecord, if_match: str) -> None:
        if record.etag != if_match:
            raise _etag_conflict()

    def _present(self, record: ManualIssueRecord, *, auth: AuthContext) -> ManualIssueRecord:
        actions: list[str] = ["VIEW_EPISODE"]
        reasons: list[ManualIssueBlockedReason] = []
        project_id = record.scope.project_id
        if record.status in {"RESOLVED", "DISCARDED"}:
            reasons.append(
                ManualIssueBlockedReason(
                    code="MANUAL_ISSUE_TERMINAL",
                    message="该问题已处理完成并归档，无需再次操作。",
                )
            )
        else:
            if auth.has_capability("manual_issue.triage", project_id):
                actions.append("TRIAGE")
            if auth.has_capability("cleaning.create", project_id):
                actions.append("CREATE_DRAFT" if record.status == "OPEN" else "CONTINUE_DRAFT")
            if record.status == "IN_PROGRESS" and auth.has_capability(
                "manual_issue.resolve", project_id
            ):
                actions.append("RESOLVE")
        return record.model_copy(
            update={
                "allowed_actions": tuple(actions),
                "blocked_reasons": tuple(reasons),
            }
        )

    def _list_item(self, record: ManualIssueRecord, *, auth: AuthContext) -> ManualIssueListItem:
        visible = self._present(record, auth=auth)
        return ManualIssueListItem(
            id=visible.id,
            note=visible.note,
            etag=visible.etag,
            scope=visible.scope,
            dataset_id=visible.dataset_id,
            origin_dataset_version_id=visible.origin_dataset_version_id,
            episode_id=visible.episode_id,
            episode_revision_id=visible.episode_revision_id,
            episode_stream_id=visible.episode_stream_id,
            start_ns=visible.start_ns,
            end_ns=visible.end_ns,
            issue_type=visible.issue_type,
            severity=visible.severity,
            discovery_source=visible.discovery_source,
            annotation_task_id=visible.annotation_task_id,
            status=visible.status,
            assignee=visible.assignee,
            related_draft_count=str(len(visible.related_drafts)),
            resolution_version=visible.resolution_version,
            resolution_note=visible.resolution_note,
            resolved_at=visible.resolved_at,
            resolved_by=visible.resolved_by,
            task_name=visible.task_name,
            robot_name=visible.robot_name,
            recording_name=visible.recording_name,
            source_file_name=visible.source_file_name,
            duration_sec=visible.duration_sec,
            allowed_actions=visible.allowed_actions,
            updated_at=visible.updated_at,
        )

    @staticmethod
    def _page_actions(*, auth: AuthContext, project_id: str) -> tuple[str, ...]:
        actions: list[str] = []
        if auth.has_capability("manual_issue.triage", project_id):
            actions.append("TRIAGE")
        if auth.has_capability("cleaning.create", project_id):
            actions.append("CREATE_DRAFT")
        if auth.has_capability("manual_issue.resolve", project_id):
            actions.append("RESOLVE")
        return tuple(actions)

    @staticmethod
    def _sort(
        records: tuple[ManualIssueRecord, ...], sort: ManualIssueSort
    ) -> tuple[ManualIssueRecord, ...]:
        if sort == "updated_at:asc,id:asc":
            return tuple(sorted(records, key=lambda item: (item.updated_at, item.id)))
        if sort == "severity:desc,updated_at:desc,id:desc":
            rank = {"LOW": 1, "MEDIUM": 2, "HIGH": 3, "CRITICAL": 4}
            return tuple(
                sorted(
                    records,
                    key=lambda item: (rank[item.severity], item.updated_at, item.id),
                    reverse=True,
                )
            )
        if sort == "created_at:desc,id:desc":
            return tuple(sorted(records, key=lambda item: (item.created_at, item.id), reverse=True))
        return tuple(sorted(records, key=lambda item: (item.updated_at, item.id), reverse=True))

    def _page(
        self,
        *,
        records: tuple[ManualIssueRecord, ...],
        scope: ManualIssueScope,
        filters: ManualIssueFilters,
        sort: ManualIssueSort,
        after: str | None,
        before: str | None,
        limit: int,
    ) -> tuple[tuple[ManualIssueRecord, ...], ManualIssuePageInfo]:
        snapshot = _snapshot(records)
        cursor = after or before
        position: tuple[str, str] | None = None
        if cursor is not None:
            payload = self._cursor.decode(cursor)
            expected = {
                "kind": "manual-issue-page",
                "organization_id": scope.organization_id,
                "project_id": scope.project_id,
                "region_code": scope.region_code,
                "filters": _filter_document(filters),
                "sort": sort,
                "snapshot": snapshot,
            }
            if any(payload.get(key) != value for key, value in expected.items()):
                raise problem(
                    status=409,
                    code="CURSOR_SNAPSHOT_STALE",
                    title="ManualIssue page changed",
                    detail="Refresh the ManualIssue list before continuing pagination.",
                )
            raw_position = payload.get("position")
            if not isinstance(raw_position, list) or len(raw_position) != 2:
                raise problem(
                    status=400,
                    code="INVALID_CURSOR",
                    title="Invalid pagination cursor",
                    detail="The cursor does not contain a valid ManualIssue position.",
                )
            position = (str(raw_position[0]), str(raw_position[1]))
        keys = [self._cursor_position(record, sort) for record in records]
        if after is not None:
            start = _after_index(keys, position)
            visible = records[start : start + limit]
            has_previous = start > 0
            has_next = start + len(visible) < len(records)
        elif before is not None:
            end = _before_index(keys, position)
            start = max(0, end - limit)
            visible = records[start:end]
            has_previous = start > 0
            has_next = end < len(records)
        else:
            visible = records[:limit]
            has_previous = False
            has_next = len(visible) < len(records)
        next_after = (
            self._encode_cursor(
                scope=scope,
                filters=filters,
                sort=sort,
                snapshot=snapshot,
                position=self._cursor_position(visible[-1], sort),
            )
            if visible and has_next
            else None
        )
        next_before = (
            self._encode_cursor(
                scope=scope,
                filters=filters,
                sort=sort,
                snapshot=snapshot,
                position=self._cursor_position(visible[0], sort),
            )
            if visible and has_previous
            else None
        )
        return tuple(visible), ManualIssuePageInfo(
            after=next_after,
            before=next_before,
            has_next=has_next,
            has_previous=has_previous,
        )

    @staticmethod
    def _cursor_position(record: ManualIssueRecord, sort: ManualIssueSort) -> tuple[str, str]:
        if sort == "created_at:desc,id:desc":
            return (record.created_at.isoformat(), record.id)
        if sort == "severity:desc,updated_at:desc,id:desc":
            rank = {"LOW": "1", "MEDIUM": "2", "HIGH": "3", "CRITICAL": "4"}
            return (f"{rank[record.severity]}:{record.updated_at.isoformat()}", record.id)
        return (record.updated_at.isoformat(), record.id)

    def _encode_cursor(
        self,
        *,
        scope: ManualIssueScope,
        filters: ManualIssueFilters,
        sort: ManualIssueSort,
        snapshot: str,
        position: tuple[str, str],
    ) -> str:
        return self._cursor.encode(
            {
                "kind": "manual-issue-page",
                "organization_id": scope.organization_id,
                "project_id": scope.project_id,
                "region_code": scope.region_code,
                "filters": _filter_document(filters),
                "sort": sort,
                "snapshot": snapshot,
                "position": list(position),
            }
        )

    def _draft_context(
        self, issue: ManualIssueRecord, *, selected_stream_path: str | None
    ) -> ManualIssueDraftContext:
        return ManualIssueDraftContext(
            dataset_id=issue.dataset_id,
            base_version_id=issue.origin_dataset_version_id,
            episode_id=issue.episode_id,
            base_revision_id=issue.episode_revision_id,
            selected_stream_id=issue.episode_stream_id,
            selected_channel_path=selected_stream_path,
            start_ns=issue.start_ns,
            end_ns=issue.end_ns,
            manual_issue_ids=(issue.id,),
        )

    def _draft_candidate(self, draft: ManualCleaningDraftRecord) -> ManualIssueDraftCandidate:
        return ManualIssueDraftCandidate(
            draft_id=draft.draft_id,
            base_version_id=draft.base_version_id,
            base_revision_id=draft.base_revision_id,
            manual_issue_ids=(draft.source_issue_id,),
            updated_at=draft.updated_at,
        )

    def _selection_token(
        self,
        *,
        scope: ManualIssueScope,
        issue: ManualIssueRecord,
        candidates: tuple[ManualCleaningDraftRecord, ...],
        expires_at: datetime,
    ) -> str:
        return self._cursor.encode(
            {
                "kind": "manual-issue-draft-selection",
                "organization_id": scope.organization_id,
                "project_id": scope.project_id,
                "region_code": scope.region_code,
                "manual_issue_id": issue.id,
                "etag": issue.etag,
                "candidate_ids": [candidate.draft_id for candidate in candidates],
                "expires_at": expires_at.isoformat(),
            }
        )

    def _audit(
        self,
        *,
        auth: AuthContext,
        scope: ManualIssueScope,
        action: str,
        resource_id: str,
        request_id: str,
        details: dict[str, object] | None = None,
    ) -> None:
        self._repository.append_audit(
            ManualIssueAuditEvent(
                project_id=scope.project_id,
                region_code=scope.region_code,
                actor_id=auth.subject_id,
                action=action,
                resource_id=resource_id,
                request_id=request_id,
                occurred_at=self._clock(),
                details=details,
            )
        )


def _validated_filters(filters: ManualIssueFilters) -> ManualIssueFilters:
    def text(value: str | None, *, maximum: int = 256) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized or len(normalized) > maximum:
            raise problem(
                status=422,
                code="MANUAL_ISSUE_FILTER_INVALID",
                title="Invalid ManualIssue filter",
                detail="ManualIssue filters must be non-empty and within their size limit.",
            )
        return normalized

    return ManualIssueFilters(
        collection_task_id=filters.collection_task_id,
        query=text(filters.query),
        dataset_id=text(filters.dataset_id),
        version_id=text(filters.version_id),
        episode_id=text(filters.episode_id),
        statuses=tuple(sorted(set(filters.statuses))),
        issue_types=tuple(sorted(set(filters.issue_types))),
        severities=tuple(sorted(set(filters.severities))),
        discovery_sources=tuple(sorted(set(filters.discovery_sources))),
        assignee_id=text(filters.assignee_id),
        updated_from=filters.updated_from, updated_to=filters.updated_to,
    )


def _filter_document(filters: ManualIssueFilters) -> dict[str, object]:
    return {
        **({"collection_task_id": filters.collection_task_id} if filters.collection_task_id is not None else {}),
        **({"updated_from": filters.updated_from.isoformat()} if filters.updated_from else {}),
        **({"updated_to": filters.updated_to.isoformat()} if filters.updated_to else {}),
        "q": filters.query,
        "dataset_id": filters.dataset_id,
        "version_id": filters.version_id,
        "episode_id": filters.episode_id,
        "status": list(filters.statuses),
        "issue_type": list(filters.issue_types),
        "severity": list(filters.severities),
        "discovery_source": list(filters.discovery_sources),
        "assignee_id": filters.assignee_id,
    }


def _snapshot(records: tuple[ManualIssueRecord, ...]) -> str:
    return canonical_hash(
        [(record.id, record.etag, record.updated_at.isoformat()) for record in records]
    )


def _after_index(keys: list[tuple[str, str]], position: tuple[str, str] | None) -> int:
    if position is None:
        raise problem(
            status=400,
            code="INVALID_CURSOR",
            title="Invalid pagination cursor",
            detail="The cursor does not include an ordered position.",
        )
    try:
        return keys.index(position) + 1
    except ValueError as exc:
        raise problem(
            status=409,
            code="CURSOR_SNAPSHOT_STALE",
            title="ManualIssue page changed",
            detail="Refresh the ManualIssue list before continuing pagination.",
        ) from exc


def _before_index(keys: list[tuple[str, str]], position: tuple[str, str] | None) -> int:
    if position is None:
        raise problem(
            status=400,
            code="INVALID_CURSOR",
            title="Invalid pagination cursor",
            detail="The cursor does not include an ordered position.",
        )
    try:
        return keys.index(position)
    except ValueError as exc:
        raise problem(
            status=409,
            code="CURSOR_SNAPSHOT_STALE",
            title="ManualIssue page changed",
            detail="Refresh the ManualIssue list before continuing pagination.",
        ) from exc


def _range_within_source_values(
    *, start_ns: str, end_ns: str, source: ManualIssueSourceFacts
) -> bool:
    return int(source.stream_start_ns) <= int(start_ns) < int(end_ns) <= int(source.stream_end_ns)


def _issue_id(*, scope: ManualIssueScope, idempotency_key: str) -> str:
    value = uuid5(
        NAMESPACE_URL,
        f"manual-issue:{scope.organization_id}:{scope.project_id}:{scope.region_code}:{idempotency_key}",
    )
    return f"issue_{value.hex}"


def _draft_id(*, scope: ManualIssueScope, issue_id: str, idempotency_key: str) -> CleaningDraftId:
    value = uuid5(
        NAMESPACE_URL,
        f"manual-draft:{scope.organization_id}:{scope.project_id}:{scope.region_code}:{issue_id}:{idempotency_key}",
    )
    return f"draft_{value.hex}"


def _next_etag(value: str) -> str:
    version = ResourceVersion.from_etag(value)
    return ResourceVersion(version.value + 1).etag


def _source_version_conflict() -> Exception:
    return problem(
        status=412,
        code="VERSION_CONFLICT",
        title="Fixed source changed",
        detail="The requested Version, Revision, Stream, or range no longer matches durable facts.",
    )


def _etag_conflict() -> Exception:
    return problem(
        status=412,
        code="PRECONDITION_FAILED",
        title="ManualIssue changed",
        detail="The supplied If-Match value does not match the current ManualIssue.",
    )


def _terminal_issue() -> Exception:
    return problem(
        status=409,
        code="MANUAL_ISSUE_TERMINAL",
        title="ManualIssue is closed",
        detail="This issue has already been resolved or its data package has been discarded.",
    )
