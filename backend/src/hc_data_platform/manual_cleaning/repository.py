"""Repository contracts, in-memory store, and PostgreSQL re-exports for P09."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from .models import (
    ManualCleaningDraftRecord,
    ManualIssueAuditEvent,
    ManualIssueRecord,
    ManualIssueResolutionCandidate,
    ManualIssueScope,
    ManualIssueSourceFacts,
)

_MAX_SOURCE_TEXT = 256
_MAX_DETAIL_JSON = 1024


@dataclass(frozen=True, slots=True)
class ManualIssueFilters:
    query: str | None = None
    dataset_id: str | None = None
    version_id: str | None = None
    episode_id: str | None = None
    statuses: tuple[str, ...] = ()
    issue_types: tuple[str, ...] = ()
    severities: tuple[str, ...] = ()
    discovery_sources: tuple[str, ...] = ()
    assignee_id: str | None = None
    collection_task_id: str | None = None
    updated_from: datetime | None = None
    updated_to: datetime | None = None


class ManualIssueDuplicateError(RuntimeError):
    pass


class ManualIssuePreconditionError(RuntimeError):
    pass


class ManualIssueRepository(Protocol):
    def has_organization_project(self, *, organization_id: str, project_id: str) -> bool: ...

    def list_issues(
        self, *, scope: ManualIssueScope, filters: ManualIssueFilters
    ) -> tuple[ManualIssueRecord, ...]: ...

    def get_issue(self, *, scope: ManualIssueScope, issue_id: str) -> ManualIssueRecord | None: ...

    def source_facts(
        self,
        *,
        scope: ManualIssueScope,
        version_id: str,
        episode_id: str,
        revision_id: str,
        stream_id: str,
    ) -> ManualIssueSourceFacts | None: ...

    def source_facts_for_annotation_task(
        self,
        *,
        scope: ManualIssueScope,
        task_id: str,
        stream_ref: str,
    ) -> ManualIssueSourceFacts | None: ...

    def create_issue(
        self, *, record: ManualIssueRecord, audit_event: ManualIssueAuditEvent
    ) -> ManualIssueRecord: ...

    def discard_package(self, *, expected_etag: str, record: ManualIssueRecord,
                        audit_event: ManualIssueAuditEvent) -> None: ...

    def update_issue(
        self,
        *,
        expected_etag: str,
        record: ManualIssueRecord,
        audit_event: ManualIssueAuditEvent,
    ) -> None: ...

    def list_drafts_for_issue(
        self, *, scope: ManualIssueScope, issue_id: str
    ) -> tuple[ManualCleaningDraftRecord, ...]: ...

    def create_draft(
        self,
        *,
        expected_etag: str,
        next_issue: ManualIssueRecord,
        draft: ManualCleaningDraftRecord,
        audit_event: ManualIssueAuditEvent,
    ) -> None: ...

    def resolution_candidate(
        self,
        *,
        scope: ManualIssueScope,
        issue_id: str,
        resolution_version_id: str,
    ) -> ManualIssueResolutionCandidate | None: ...

    def append_audit(self, event: ManualIssueAuditEvent) -> None: ...


class DbApiCursor(Protocol):
    description: Sequence[Sequence[object] | object] | None

    def execute(self, query: str, params: Sequence[object] | None = None) -> object: ...

    def fetchone(self) -> object | None: ...

    def fetchall(self) -> list[object]: ...

    def close(self) -> None: ...


class DbApiConnection(Protocol):
    def cursor(self) -> DbApiCursor: ...

    def commit(self) -> None: ...

    def rollback(self) -> None: ...

    def close(self) -> None: ...


ConnectionFactory = Callable[[], DbApiConnection]


from .internal.repository_memory import (
    InMemoryManualIssueRepository as InMemoryManualIssueRepository,
)
from .internal.repository_postgres import (
    PostgresManualIssueRepository as PostgresManualIssueRepository,
)
