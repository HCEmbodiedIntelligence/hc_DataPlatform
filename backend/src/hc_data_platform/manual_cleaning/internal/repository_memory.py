"""In-memory repository adapter for P09 manual issues and cleaning drafts."""

from __future__ import annotations

from threading import RLock

from ..models import (
    ManualCleaningDraftRecord,
    ManualIssueAuditEvent,
    ManualIssueRecord,
    ManualIssueResolutionCandidate,
    ManualIssueScope,
    ManualIssueSourceFacts,
)
from .repository_contracts import (
    ManualIssueDuplicateError,
    ManualIssueFilters,
    ManualIssuePreconditionError,
)


def _scope_key(scope: ManualIssueScope) -> tuple[str, str, str]:
    return (scope.organization_id, scope.project_id, scope.region_code)


def _issue_key(scope: ManualIssueScope, issue_id: str) -> tuple[str, str, str, str]:
    return (*_scope_key(scope), issue_id)


def _source_key(
    scope: ManualIssueScope,
    version_id: str,
    episode_id: str,
    revision_id: str,
    stream_id: str,
) -> tuple[str, str, str, str, str, str, str]:
    return (*_scope_key(scope), version_id, episode_id, revision_id, stream_id)


def _candidate_key(
    scope: ManualIssueScope, issue_id: str, resolution_version_id: str
) -> tuple[str, str, str, str, str]:
    return (*_issue_key(scope, issue_id), resolution_version_id)


def _matches(record: ManualIssueRecord, filters: ManualIssueFilters) -> bool:
    if filters.updated_from and record.updated_at < filters.updated_from:
        return False
    if filters.updated_to and record.updated_at >= filters.updated_to:
        return False
    if filters.query:
        needle = filters.query.casefold()
        if not any(
            needle in value.casefold() for value in (record.id, record.episode_id, record.note)
        ):
            return False
    if filters.collection_task_id is not None and (record.collection_task_id or "") != filters.collection_task_id:
        return False
    if filters.dataset_id is not None and record.dataset_id != filters.dataset_id:
        return False
    if filters.version_id is not None and record.origin_dataset_version_id != filters.version_id:
        return False
    if filters.episode_id is not None and record.episode_id != filters.episode_id:
        return False
    if filters.statuses and record.status not in filters.statuses:
        return False
    if filters.issue_types and record.issue_type not in filters.issue_types:
        return False
    if filters.severities and record.severity not in filters.severities:
        return False
    if filters.discovery_sources and record.discovery_source not in filters.discovery_sources:
        return False
    return (
        filters.assignee_id is None
        or record.assignee is not None
        and (record.assignee.id == filters.assignee_id)
    )


class InMemoryManualIssueRepository:
    """Thread-safe reference store with the same P09 scope and transition rules."""

    def __init__(
        self,
        *,
        organization_projects: tuple[tuple[str, str], ...] = (),
        issues: tuple[ManualIssueRecord, ...] = (),
        source_facts: tuple[ManualIssueSourceFacts, ...] = (),
        annotation_source_facts: tuple[tuple[str, str, ManualIssueSourceFacts], ...] = (),
        drafts: tuple[ManualCleaningDraftRecord, ...] = (),
        resolution_candidates: tuple[ManualIssueResolutionCandidate, ...] = (),
    ) -> None:
        self._organization_projects = set(organization_projects)
        self._organization_projects.update(
            (item.scope.organization_id, item.scope.project_id) for item in issues
        )
        self._issues = {_issue_key(item.scope, item.id): item for item in issues}
        self._sources = {
            _source_key(
                item.scope,
                item.version_id,
                item.episode_id,
                item.revision_id,
                item.stream_id,
            ): item
            for item in source_facts
        }
        self._annotation_sources = {
            (*_scope_key(item.scope), task_id, stream_ref): item
            for task_id, stream_ref, item in annotation_source_facts
        }
        self._drafts = {_issue_key(item.scope, item.draft_id): item for item in drafts}
        self._resolution_candidates = {
            _candidate_key(item.scope, item.manual_issue_id, item.version_id): item
            for item in resolution_candidates
        }
        self.audit_events: list[ManualIssueAuditEvent] = []
        self._lock = RLock()

    def has_organization_project(self, *, organization_id: str, project_id: str) -> bool:
        with self._lock:
            return (organization_id, project_id) in self._organization_projects

    def list_issues(
        self, *, scope: ManualIssueScope, filters: ManualIssueFilters
    ) -> tuple[ManualIssueRecord, ...]:
        with self._lock:
            return tuple(
                record
                for key, record in self._issues.items()
                if key[:3] == _scope_key(scope) and _matches(record, filters)
            )

    def get_issue(self, *, scope: ManualIssueScope, issue_id: str) -> ManualIssueRecord | None:
        with self._lock:
            return self._issues.get(_issue_key(scope, issue_id))

    def source_facts(
        self,
        *,
        scope: ManualIssueScope,
        version_id: str,
        episode_id: str,
        revision_id: str,
        stream_id: str,
    ) -> ManualIssueSourceFacts | None:
        with self._lock:
            return self._sources.get(
                _source_key(scope, version_id, episode_id, revision_id, stream_id)
            )

    def source_facts_for_annotation_task(
        self,
        *,
        scope: ManualIssueScope,
        task_id: str,
        stream_ref: str,
    ) -> ManualIssueSourceFacts | None:
        with self._lock:
            return self._annotation_sources.get((*_scope_key(scope), task_id, stream_ref))

    def create_issue(
        self, *, record: ManualIssueRecord, audit_event: ManualIssueAuditEvent
    ) -> ManualIssueRecord:
        with self._lock:
            key = _issue_key(record.scope, record.id)
            if key in self._issues:
                raise ManualIssueDuplicateError
            self._issues[key] = record
            self.audit_events.append(audit_event)
            return record

    def discard_package(self, *, expected_etag, record, audit_event):
        from hc_data_platform.core.errors import problem
        raise problem(status=409, code="MANUAL_ISSUE_PACKAGE_UNBOUND", title="无法丢弃数据包",
                      detail="当前问题库未关联可丢弃的入库数据包。")

    def update_issue(
        self,
        *,
        expected_etag: str,
        record: ManualIssueRecord,
        audit_event: ManualIssueAuditEvent,
    ) -> None:
        with self._lock:
            key = _issue_key(record.scope, record.id)
            current = self._issues.get(key)
            if current is None or current.etag != expected_etag:
                raise ManualIssuePreconditionError
            self._issues[key] = record
            self.audit_events.append(audit_event)

    def list_drafts_for_issue(
        self, *, scope: ManualIssueScope, issue_id: str
    ) -> tuple[ManualCleaningDraftRecord, ...]:
        with self._lock:
            return tuple(
                draft
                for draft in self._drafts.values()
                if draft.scope == scope and draft.source_issue_id == issue_id
            )

    def create_draft(
        self,
        *,
        expected_etag: str,
        next_issue: ManualIssueRecord,
        draft: ManualCleaningDraftRecord,
        audit_event: ManualIssueAuditEvent,
    ) -> None:
        with self._lock:
            issue_key = _issue_key(next_issue.scope, next_issue.id)
            current = self._issues.get(issue_key)
            draft_key = _issue_key(draft.scope, draft.draft_id)
            if current is None or current.etag != expected_etag or draft_key in self._drafts:
                raise ManualIssuePreconditionError
            self._issues[issue_key] = next_issue
            self._drafts[draft_key] = draft
            self.audit_events.append(audit_event)

    def resolution_candidate(
        self,
        *,
        scope: ManualIssueScope,
        issue_id: str,
        resolution_version_id: str,
    ) -> ManualIssueResolutionCandidate | None:
        with self._lock:
            candidate = self._resolution_candidates.get(
                _candidate_key(scope, issue_id, resolution_version_id)
            )
            if candidate is None:
                return None
            roots = {
                item.draft_id
                for item in self._drafts.values()
                if item.scope == scope and item.source_issue_id == issue_id
            }
            return candidate if candidate.root_issue_draft_id in roots else None

    def append_audit(self, event: ManualIssueAuditEvent) -> None:
        with self._lock:
            self.audit_events.append(event)
