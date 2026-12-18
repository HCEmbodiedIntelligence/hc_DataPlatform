"""Ports and database fact models for RST3-03 restore reconciliation."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from hc_backup.internal.postgresql_contracts import PostgresEndpoint
from hc_backup.restore import RestorePlanV1
from hc_backup.restore_reconciliation import (
    ReconciliationCheckName,
    RestoreReconciliationCheckV1,
)

ConnectionFactory = Callable[[PostgresEndpoint], Any]


class RestoreReadOnlyRuntimePort(Protocol):
    def assert_read_only(
        self,
        plan: RestorePlanV1,
        *,
        execution_owner_id: str,
        fencing_token: int,
    ) -> str: ...


@dataclass(frozen=True)
class WorkflowDatabaseFacts:
    running_workflow_runs: tuple[tuple[str, str | None], ...]
    dispatched_workflow_ids: tuple[str, ...]
    unresolved_reconciliation_count: int
    pending_lance_reconciliation_count: int
    total_fact_count: int
    evidence_sha256: str


@dataclass(frozen=True)
class PostgresReconciliationResult:
    checks: Mapping[ReconciliationCheckName, RestoreReconciliationCheckV1]
    workflow: WorkflowDatabaseFacts


@dataclass(frozen=True)
class _ObjectReference:
    domain: str
    value: str
    prefix: bool = False
    expected_size: int | None = None
    expected_sha256: str | None = None
