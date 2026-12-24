"""Synchronous PostgreSQL adapter for bounded, exact-scope dashboard fact reads."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from threading import Event, RLock
from typing import Any, Protocol, cast
from uuid import uuid4

from hc_data_platform.core.context import current_request_context
from hc_data_platform.core.errors import problem
from hc_data_platform.ingest.problem_lifecycle import is_discarded
from hc_data_platform.security.audit import canonical_hash
from hc_data_platform.security.auth import AuthContext

from .analytics_sql import QUALITY, VOLUME
from .internal.queries import (
    COLLECTION_OBSERVATIONS_QUERY,
    COMMITTED_OBJECTS_QUERY,
    TASK_STATUS_PACKAGES_QUERY,
    TASK_STATUS_TASKS_QUERY,
    _activity_query,
    _pending_query,
)
from .internal.queries import (
    verification_problem as verification_problem,
)
from .models import (
    DashboardActivityEventType,
    DashboardAnalytics,
    DashboardModelQcRejectedItem,
    DashboardModelQcSummary,
    DashboardPendingItemType,
    DashboardPendingSeverity,
    DashboardResourceType,
    TaskIssueFinding,
)
from .repository import (
    CollectionObservationFact,
    CommittedObjectFact,
    DashboardBusinessEventFact,
    DashboardBusinessEventPage,
    DashboardFactPage,
    DashboardPendingFact,
    DashboardPendingFactPage,
    DashboardQueryAudit,
    DashboardScope,
    DashboardWindow,
    TaskStatusPackageFact,
    TaskStatusProjectionFacts,
    TaskStatusTaskFact,
    enforce_dashboard_scope,
)


class DbApiCursor(Protocol):
    description: Sequence[Sequence[Any]] | None

    def execute(self, query: str, params: Sequence[object] = ()) -> object: ...

    def fetchall(self) -> Sequence[object]: ...

    def close(self) -> None: ...


class DbApiConnection(Protocol):
    def cursor(self) -> DbApiCursor: ...

    def commit(self) -> None: ...

    def rollback(self) -> None: ...

    def close(self) -> None: ...


ConnectionFactory = Callable[[], DbApiConnection]


def _row(cursor: DbApiCursor, raw: object) -> dict[str, object]:
    if isinstance(raw, Mapping):
        return {str(key): value for key, value in raw.items()}
    if cursor.description is None:
        raise RuntimeError("database cursor did not describe the dashboard result")
    values = cast(Sequence[object], raw)
    names = [str(column[0]) for column in cursor.description]
    return dict(zip(names, values, strict=True))


@dataclass(slots=True)
class _TaskStatusInflight:
    event: Event = field(default_factory=Event)
    result: TaskStatusProjectionFacts | None = None
    error: BaseException | None = None


class PostgresDashboardRepository:
    def __init__(
        self,
        connection_factory: ConnectionFactory,
        *,
        statement_timeout_ms: int = 1500,
        task_status_statement_timeout_ms: int = 15_000,
        task_status_cache_ttl_seconds: float = 10.0,
        monotonic_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if statement_timeout_ms < 100 or statement_timeout_ms > 30_000:
            raise ValueError("dashboard statement timeout must be between 100 and 30000 ms")
        if (
            task_status_statement_timeout_ms < 100
            or task_status_statement_timeout_ms > 60_000
        ):
            raise ValueError(
                "dashboard task status statement timeout must be between 100 and 60000 ms"
            )
        if task_status_cache_ttl_seconds < 0:
            raise ValueError("dashboard task status cache TTL must be non-negative")
        self._connection_factory = connection_factory
        self._statement_timeout_ms = statement_timeout_ms
        self._task_status_statement_timeout_ms = task_status_statement_timeout_ms
        self._task_status_cache_ttl_seconds = float(task_status_cache_ttl_seconds)
        self._monotonic_clock = monotonic_clock
        self._task_status_cache_lock = RLock()
        self._task_status_cache: dict[
            tuple[object, ...], tuple[float, TaskStatusProjectionFacts]
        ] = {}
        self._task_status_inflight: dict[tuple[object, ...], _TaskStatusInflight] = {}

    @contextmanager
    def _db(self) -> Iterator[tuple[DbApiConnection, DbApiCursor]]:
        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
            yield connection, cursor
        except Exception:
            rollback = getattr(connection, "rollback", None)
            if callable(rollback):
                rollback()
            raise
        finally:
            cursor.close()
            connection.close()

    def clear_task_status_cache(self) -> None:
        with self._task_status_cache_lock:
            self._task_status_cache.clear()

    def enforce_scope(self, auth: AuthContext, scope: DashboardScope) -> None:
        enforce_dashboard_scope(auth, scope)

    def record_query(self, auth: AuthContext, audit: DashboardQueryAudit) -> None:
        scope = DashboardScope(audit.principal_id, audit.project_id, audit.region_code)
        self.enforce_scope(auth, scope)
        context = current_request_context()
        if context.subject_id != auth.subject_id:
            raise problem(
                status=403,
                code="DASHBOARD_PRINCIPAL_SCOPE_DENIED",
                title="Dashboard scope denied",
                detail="The requested dashboard scope is not available to this principal.",
            )
        if context.organization_id is None:
            raise problem(
                status=403,
                code="ORGANIZATION_SCOPE_REQUIRED",
                title="Organization scope required",
                detail="Dashboard audit writes require an exact organization scope.",
            )
        details = {
            "endpoint": audit.endpoint,
            "query_fingerprint": canonical_hash(
                {
                    "organization_id": context.organization_id,
                    "project_id": audit.project_id,
                    "region_code": audit.region_code,
                    "from": audit.range_start.isoformat(),
                    "to": audit.range_end.isoformat(),
                    "timezone": audit.timezone,
                }
            ),
            "result_status": audit.result_status,
        }
        with self._db() as (connection, cursor):
            cursor.execute(
                """
                INSERT INTO core.audit_events (
                    audit_id, organization_id, project_id, region_code, actor_id, action,
                    resource_type, resource_id, request_id, details, occurred_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s)
                """,
                (
                    str(uuid4()),
                    context.organization_id,
                    audit.project_id,
                    audit.region_code,
                    audit.principal_id,
                    "dashboard.query",
                    "dashboard",
                    audit.endpoint,
                    context.request_id,
                    json.dumps(details, sort_keys=True, separators=(",", ":")),
                    audit.occurred_at,
                ),
            )
            connection.commit()

    def analytics(
        self,
        auth: AuthContext,
        scope: DashboardScope,
        window: DashboardWindow,
        task_id: str | None = None,
    ) -> DashboardAnalytics:
        self.enforce_scope(auth, scope)
        params = (current_request_context().organization_id, scope.project_id,
                  scope.region_code, window.start, window.end, task_id)
        stride = "1 hour" if (window.end - window.start).total_seconds() <= 86400 else "1 day"
        buckets = self._read(VOLUME, (*params, stride))
        quality = self._read(QUALITY, params)
        model_qc = self._read_model_qc_summary(
            organization_id=current_request_context().organization_id,
            project_id=scope.project_id,
            region_code=scope.region_code,
            task_id=task_id,
        )
        return DashboardAnalytics.model_validate({
            "buckets": buckets,
            "reports": {row["key"]: row["n"] for row in quality if row["kind"] == "report"},
            "affected_packages": next(row["n"] for row in quality if row["kind"] == "affected"),
            "outcomes": {row["key"]: row["n"] for row in quality if row["kind"] == "outcome"},
            "issues": {row["key"]: row["n"] for row in quality if row["kind"] == "issue"},
            "model_qc": model_qc,
        })

    def _read_model_qc_summary(
        self,
        *,
        organization_id: str,
        project_id: str,
        region_code: str,
        task_id: str | None = None,
    ) -> DashboardModelQcSummary:
        """Aggregate latest model QC verdict per episode across recent persisted jobs."""
        allowed_datasets: set[str] | None = None
        if task_id:
            try:
                ds_rows = self._read(
                    """
                    SELECT dataset_id
                    FROM collection_tasks.collection_tasks
                    WHERE organization_id = %s
                      AND project_id = %s
                      AND collection_task_id = %s
                      AND dataset_id IS NOT NULL
                    """,
                    (organization_id, project_id, task_id),
                )
                allowed_datasets = {str(row["dataset_id"]) for row in ds_rows if row.get("dataset_id")}
                if not allowed_datasets:
                    return DashboardModelQcSummary()
            except Exception as exc:
                if exc.__class__.__name__ == "UndefinedTable":
                    return DashboardModelQcSummary()
                raise
        try:
            job_rows = self._read(
                """
                SELECT job_id, updated_at, created_at, config_json, items_json
                FROM quality.model_qc_jobs
                WHERE organization_id = %s
                  AND project_id = %s
                  AND region_code = %s
                ORDER BY created_at DESC
                LIMIT 100
                """,
                (organization_id, project_id, region_code),
            )
        except Exception as exc:
            if exc.__class__.__name__ == "UndefinedTable":
                return DashboardModelQcSummary()
            raise

        latest_by_version: dict[str, tuple[dict[str, object], float | None, str | None]] = {}
        for row in job_rows:
            raw_items = row.get("items_json")
            if isinstance(raw_items, str):
                try:
                    raw_items = json.loads(raw_items)
                except ValueError:
                    continue
            if not isinstance(raw_items, list):
                continue
            raw_cfg = row.get("config_json")
            if isinstance(raw_cfg, str):
                try:
                    raw_cfg = json.loads(raw_cfg)
                except ValueError:
                    raw_cfg = {}
            scheme_name = (
                str(raw_cfg.get("scheme_name"))
                if isinstance(raw_cfg, Mapping) and raw_cfg.get("scheme_name")
                else None
            )
            checked_at_raw = row.get("updated_at") or row.get("created_at")
            checked_at = float(checked_at_raw) if isinstance(checked_at_raw, (int, float)) else None
            for item in raw_items:
                if not isinstance(item, Mapping):
                    continue
                dv_id = item.get("data_version_id")
                tier = item.get("tier")
                ds_id = item.get("dataset_id")
                if not dv_id or not tier:
                    continue
                if allowed_datasets is not None and str(ds_id or "") not in allowed_datasets:
                    continue
                dv_key = str(dv_id)
                if dv_key not in latest_by_version:
                    latest_by_version[dv_key] = (dict(item), checked_at, scheme_name)

        counts = {"A-Standard": 0, "A-Recovery": 0, "Review": 0, "Reject": 0}
        reject_reasons: dict[str, int] = {}
        rejected_entries: list[tuple[float, DashboardModelQcRejectedItem]] = []
        for dv_id, (item, checked_at, scheme_name) in latest_by_version.items():
            tier = str(item.get("tier") or "")
            if tier in counts:
                counts[tier] += 1
            if tier != "Reject":
                continue
            raw_reasons = item.get("tier_reasons")
            reasons = (
                [str(r) for r in raw_reasons if r]
                if isinstance(raw_reasons, list)
                else []
            )
            for reason in reasons:
                reject_reasons[reason] = reject_reasons.get(reason, 0) + 1
            l3 = item.get("l3")
            reasoning = (
                str(l3.get("reasoning"))
                if isinstance(l3, Mapping) and l3.get("reasoning")
                else (str(item["error"]) if item.get("error") else None)
            )
            episode_id = str(item.get("episode_id") or dv_id)
            label = str(item.get("source_file_name") or episode_id)
            rejected_entries.append((
                checked_at or 0.0,
                DashboardModelQcRejectedItem(
                    episode_id=episode_id,
                    data_version_id=dv_id,
                    dataset_id=str(item.get("dataset_id") or ""),
                    task_id=str(item["task_id"]) if item.get("task_id") else None,
                    label=label,
                    reasons=reasons,
                    reasoning=reasoning,
                    checked_at=checked_at,
                    scheme_name=scheme_name,
                ),
            ))

        rejected_entries.sort(key=lambda pair: pair[0], reverse=True)
        sorted_reasons = dict(
            sorted(reject_reasons.items(), key=lambda kv: kv[1], reverse=True)
        )
        return DashboardModelQcSummary(
            total_checked=sum(counts.values()),
            passed_standard=counts["A-Standard"],
            passed_recovery=counts["A-Recovery"],
            review=counts["Review"],
            rejected=counts["Reject"],
            reject_reasons=sorted_reasons,
            recent_rejected=[entry for _, entry in rejected_entries[:8]],
        )

    def business_events(
        self,
        *,
        auth: AuthContext,
        scope: DashboardScope,
        window: DashboardWindow,
        limit: int,
        after: tuple[datetime, str, str] | None = None,
    ) -> DashboardBusinessEventPage:
        self.enforce_scope(auth, scope)
        _validate_limit(limit)
        include_publication = self._lineage_available()
        after_time, after_type, after_id = after if after is not None else (None, None, None)
        rows = self._read(
            _activity_query(include_publication),
            (
                *self._scope_params(auth, scope, window),
                after_time,
                after_time,
                after_type,
                after_id,
                limit + 1,
            ),
        )
        facts = tuple(
            DashboardBusinessEventFact(
                project_id=str(row["project_id"]),
                region_code=str(row["region_code"]),
                event_type=DashboardActivityEventType(str(row["event_type"])),
                source_id=str(row["source_id"]),
                occurred_at=cast(datetime, row["occurred_at"]),
                source_state=str(row["source_state"]),
                target_resource_type=DashboardResourceType(str(row["target_resource_type"])),
                target_resource_id=str(row["target_resource_id"]),
                target_resource_version=(
                    None
                    if row["target_resource_version"] is None
                    else str(row["target_resource_version"])
                ),
            )
            for row in rows
        )
        unavailable = () if include_publication else ("rollout_publication_lineage",)
        return DashboardBusinessEventPage(facts[:limit], len(facts) > limit, unavailable)

    def pending_facts(
        self,
        *,
        auth: AuthContext,
        scope: DashboardScope,
        window: DashboardWindow,
        allowed_types: tuple[DashboardPendingItemType, ...],
        limit: int,
        after: tuple[int, datetime, str, str] | None = None,
    ) -> DashboardPendingFactPage:
        self.enforce_scope(auth, scope)
        _validate_limit(limit)
        include_publication = self._lineage_available()
        rank, opened_at, item_type, source_id = (
            after if after is not None else (None, None, None, None)
        )
        rows = self._read(
            _pending_query(include_publication),
            (
                *self._scope_params(auth, scope, window),
                [item.value for item in allowed_types],
                rank,
                opened_at,
                item_type,
                source_id,
                limit + 1,
            ),
        )
        facts = tuple(
            DashboardPendingFact(
                project_id=str(row["project_id"]),
                region_code=str(row["region_code"]),
                item_type=DashboardPendingItemType(str(row["item_type"])),
                source_id=str(row["source_id"]),
                source_state=str(row["source_state"]),
                severity=DashboardPendingSeverity(str(row["severity"])),
                severity_rank=int(cast(int, row["severity_rank"])),
                opened_at=cast(datetime, row["opened_at"]),
                target_resource_type=DashboardResourceType(str(row["target_resource_type"])),
                target_resource_id=str(row["target_resource_id"]),
                target_resource_version=(
                    None
                    if row["target_resource_version"] is None
                    else str(row["target_resource_version"])
                ),
            )
            for row in rows
        )
        unavailable = (
            (DashboardPendingItemType.PUBLICATION_PENDING,)
            if DashboardPendingItemType.PUBLICATION_PENDING in allowed_types
            and not include_publication
            else ()
        )
        return DashboardPendingFactPage(facts[:limit], len(facts) > limit, unavailable)

    def task_status_projection(
        self,
        *,
        auth: AuthContext,
        scope: DashboardScope,
        task_id: str | None = None,
    ) -> TaskStatusProjectionFacts:
        self.enforce_scope(auth, scope)
        organization = current_request_context().organization_id
        cache_key = (
            organization,
            scope.project_id,
            scope.region_code,
            scope.principal_id,
            auth.subject_id,
            auth.effective_capabilities(scope.project_id, organization),
            auth.is_platform_admin,
            task_id,
        )
        ttl = self._task_status_cache_ttl_seconds
        inflight: _TaskStatusInflight | None = None
        if ttl > 0:
            with self._task_status_cache_lock:
                now_mono = self._monotonic_clock()
                cached = self._task_status_cache.get(cache_key)
                if cached is not None and cached[0] > now_mono:
                    return cached[1]
                existing = self._task_status_inflight.get(cache_key)
                if existing is None:
                    inflight = _TaskStatusInflight()
                    self._task_status_inflight[cache_key] = inflight
                    is_leader = True
                else:
                    inflight = existing
                    is_leader = False
            if not is_leader:
                inflight.event.wait()
                if inflight.error is not None:
                    raise inflight.error
                return cast(TaskStatusProjectionFacts, inflight.result)

        try:
            return self._load_task_status_projection(
                auth=auth,
                scope=scope,
                organization=organization,
                task_id=task_id,
                cache_key=cache_key,
                ttl=ttl,
                inflight=inflight,
            )
        except BaseException as exc:
            if inflight is not None:
                inflight.error = exc
            raise
        finally:
            if inflight is not None:
                with self._task_status_cache_lock:
                    if self._task_status_inflight.get(cache_key) is inflight:
                        self._task_status_inflight.pop(cache_key, None)
                inflight.event.set()

    def _load_task_status_projection(
        self,
        *,
        auth: AuthContext,
        scope: DashboardScope,
        organization: str | None,
        task_id: str | None,
        cache_key: tuple[object, ...],
        ttl: float,
        inflight: _TaskStatusInflight | None,
    ) -> TaskStatusProjectionFacts:
        from hc_data_platform.collection_tasks.captures import read_captures

        from .recording_projection import (
            merge_recording_facts,
            read_preparation_problems,
            read_recording_findings,
            read_recording_workflows,
        )

        with self._db() as (_, cursor):
            cursor.execute(
                "SELECT set_config('statement_timeout', %s, true)",
                (str(self._task_status_statement_timeout_ms),),
            )
            cursor.execute(
                TASK_STATUS_TASKS_QUERY,
                (
                    scope.principal_id,
                    scope.project_id,
                    scope.region_code,
                    auth.subject_id,
                    scope.region_code,
                    scope.region_code,
                    scope.region_code,
                    scope.region_code,
                ),
            )
            task_rows = tuple(_row(cursor, raw) for raw in cursor.fetchall())
            selected_id = (
                task_id if task_id is not None else (
                    str(task_rows[0]["task_id"]) if len(task_rows) == 1 else None
                )
            )
            cursor.execute(
                TASK_STATUS_PACKAGES_QUERY,
                (
                    scope.principal_id,
                    scope.project_id,
                    scope.region_code,
                    auth.subject_id,
                    selected_id,
                ),
            )
            package_rows = tuple(_row(cursor, raw) for raw in cursor.fetchall())
            visible_task_ids = [str(row["task_id"]) for row in task_rows]
            captures = (
                read_captures(
                    cursor,
                    organization,
                    scope.project_id,
                    scope.region_code,
                    task_id=selected_id,
                )
                if len(task_rows) == 1 and selected_id is not None
                else read_captures(
                    cursor,
                    organization,
                    scope.project_id,
                    scope.region_code,
                    task_ids=visible_task_ids,
                )
            )
            problems = read_preparation_problems(
                cursor, organization, scope.project_id, scope.region_code, captures, selected_id
            )
            findings = (
                read_recording_findings(
                    cursor,
                    organization,
                    scope.project_id,
                    scope.region_code,
                    task_id=selected_id,
                )
                if visible_task_ids
                else {}
            )
            workflows = (
                read_recording_workflows(
                    cursor,
                    organization,
                    scope.project_id,
                    scope.region_code,
                    task_id=selected_id,
                )
                if visible_task_ids
                else {}
            )
        tasks = tuple(
            TaskStatusTaskFact(
                task_id=str(row["task_id"]),
                task_code=str(row["task_code"]),
                name=str(row["name"]),
                lifecycle=str(row["lifecycle"]),
                target_package_count=(
                    None
                    if row["target_package_count"] is None
                    else int(cast(int, row["target_package_count"]))
                ),
                target_duration_seconds=(
                    None
                    if row["target_duration_seconds"] is None
                    else float(cast(float, row["target_duration_seconds"]))
                ),
                registered_count=int(cast(int, row["registered_count"])),
                received_count=int(cast(int, row["received_count"])),
                device_captured_count=int(cast(int, row["device_captured_count"])),
                device_saved_count=int(cast(int, row["device_saved_count"])),
                confirmed_duration_seconds=float(cast(float, row["confirmed_duration_seconds"])),
            )
            for row in task_rows
        )
        packages = tuple(
            TaskStatusPackageFact(
                task_id=str(row["task_id"]),
                rollout_id=str(row["rollout_id"]),
                data_package_id=str(row["data_package_id"]),
                rollout_status=str(row["rollout_status"]),
                duplicate_of_rollout_id=(
                    None
                    if row["duplicate_of_rollout_id"] is None
                    else str(row["duplicate_of_rollout_id"])
                ),
                upload_status=None if row["upload_status"] is None else str(row["upload_status"]),
                upload_failure_code=(
                    None if row["upload_failure_code"] is None else str(row["upload_failure_code"])
                ),
                raw_committed=bool(row["raw_committed"]),
                source_import_id=(
                    str(row["source_import_id"]) if row.get("source_import_id") else None
                ),
                source_episode_index=(
                    int(cast(int, row["source_episode_index"]))
                    if row.get("source_episode_index") is not None
                    else None
                ),
                alignment_attempt_id=(
                    str(row["alignment_attempt_id"]) if row.get("alignment_attempt_id") else None
                ),
                source_episode_status=(
                    str(row["source_episode_status"])
                    if row.get("source_episode_status") is not None
                    else None
                ),
                source_processing_status=(
                    str(row["source_processing_status"])
                    if row.get("source_processing_status") is not None
                    else None
                ),
                resolution_status=(
                    str(row["resolution_status"])
                    if row.get("resolution_status") is not None
                    else None
                ),
                quality_findings=tuple(
                    TaskIssueFinding.model_validate(finding)
                    for finding in cast(list[object], row.get("quality_findings") or [])
                ),
                raw_problem=verification_problem(row.get("raw_findings")),
                verification_status=(
                    None if row["verification_status"] is None else str(row["verification_status"])
                ),
                verification_reason_code=(
                    None
                    if row["verification_reason_code"] is None
                    else str(row["verification_reason_code"])
                ),
                qc_status=None if row["qc_status"] is None else str(row["qc_status"]),
                alignment_status=(
                    None if row["alignment_status"] is None else str(row["alignment_status"])
                ),
                lance_ready=bool(row["lance_ready"]),
                annotation_task_id=(
                    None if row["annotation_task_id"] is None else str(row["annotation_task_id"])
                ),
                annotation_status=(
                    None if row["annotation_status"] is None else str(row["annotation_status"])
                ),
                review_decision=(
                    None if row["review_decision"] is None else str(row["review_decision"])
                ),
                published=bool(row["published"]),
                workflow_status=(
                    None if row["workflow_status"] is None else str(row["workflow_status"])
                ),
                workflow_stage=(
                    None if row["workflow_stage"] is None else str(row["workflow_stage"])
                ),
                workflow_error_code=(
                    None if row["workflow_error_code"] is None else str(row["workflow_error_code"])
                ),
                technical_state_available=not (
                    row["workflow_status"] is None
                    and row["qc_status"] == "PASS"
                    and not bool(row["lance_ready"])
                ),
            )
            for row in package_rows
        )
        tasks, packages = merge_recording_facts(
            tasks, packages, captures, findings, selected_id, workflows=workflows, problems=problems
        )
        unavailable = (
            ("workflow_execution_state",)
            if any(
                not item.technical_state_available
                and not is_discarded(item.source_episode_status, item.resolution_status)
                and item.duplicate_of_rollout_id is None
                for item in packages
            )
            else ()
        )
        facts = TaskStatusProjectionFacts(
            tasks=tasks,
            packages=packages,
            unavailable_sources=unavailable,
        )
        if ttl > 0:
            with self._task_status_cache_lock:
                now_mono = self._monotonic_clock()
                expired = [
                    key
                    for key, (expires_at, _) in self._task_status_cache.items()
                    if expires_at <= now_mono
                ]
                for key in expired:
                    self._task_status_cache.pop(key, None)
                while len(self._task_status_cache) >= 256:
                    oldest = next(iter(self._task_status_cache))
                    self._task_status_cache.pop(oldest, None)
                self._task_status_cache[cache_key] = (now_mono + ttl, facts)
                if inflight is not None:
                    inflight.result = facts
        return facts

    def committed_objects(
        self,
        *,
        auth: AuthContext,
        scope: DashboardScope,
        window: DashboardWindow,
        limit: int,
        after: tuple[datetime, str] | None = None,
    ) -> DashboardFactPage:
        self.enforce_scope(auth, scope)
        _validate_limit(limit)
        after_time, after_id = after if after is not None else (None, None)
        rows = self._read(
            COMMITTED_OBJECTS_QUERY,
            (
                *self._scope_params(auth, scope, window),
                after_time,
                after_time,
                after_id,
                limit + 1,
            ),
        )
        facts = tuple(
            CommittedObjectFact(
                project_id=str(row["project_id"]),
                region_code=str(row["region_code"]),
                rollout_id=str(row["rollout_id"]),
                data_package_id=str(row["data_package_id"]),
                file_size=int(cast(int, row["file_size"])),
                committed_at=cast(datetime, row["committed_at"]),
            )
            for row in rows
        )
        return DashboardFactPage(facts[:limit], len(facts) > limit)

    def collection_observations(
        self,
        *,
        auth: AuthContext,
        scope: DashboardScope,
        window: DashboardWindow,
        limit: int,
        after: tuple[datetime, str] | None = None,
    ) -> DashboardFactPage:
        self.enforce_scope(auth, scope)
        _validate_limit(limit)
        after_time, after_id = after if after is not None else (None, None)
        rows = self._read(
            COLLECTION_OBSERVATIONS_QUERY,
            (
                *self._scope_params(auth, scope, window),
                after_time,
                after_time,
                after_id,
                limit + 1,
            ),
        )
        facts = tuple(
            CollectionObservationFact(
                project_id=str(row["project_id"]),
                region_code=str(row["region_code"]),
                rollout_id=str(row["rollout_id"]),
                task_id=str(row["task_id"]),
                robot_id=str(row["robot_id"]),
                observed_at=cast(datetime, row["observed_at"]),
            )
            for row in rows
        )
        return DashboardFactPage(facts[:limit], len(facts) > limit)

    def _scope_params(
        self,
        auth: AuthContext,
        scope: DashboardScope,
        window: DashboardWindow,
    ) -> tuple[object, ...]:
        return (
            scope.principal_id,
            scope.project_id,
            scope.region_code,
            window.start,
            window.end,
            auth.subject_id,
        )

    def _lineage_available(self) -> bool:
        rows = self._read(
            """
            SELECT to_regclass('publishing.rollout_publication_lineage') IS NOT NULL
               AND to_regprocedure(
                   'publishing.dashboard_publication_lineage_summary(text,text,text,timestamptz,timestamptz)'
               ) IS NOT NULL AS available
            """,
            (),
        )
        return bool(rows and rows[0]["available"])

    def _read(self, query: str, params: Sequence[object]) -> tuple[dict[str, object], ...]:
        with self._db() as (_, cursor):
            cursor.execute(
                "SELECT set_config('statement_timeout', %s, true)",
                (str(self._statement_timeout_ms),),
            )
            cursor.execute(query, params)
            return tuple(_row(cursor, raw) for raw in cursor.fetchall())




def _validate_limit(limit: int) -> None:
    if limit < 1 or limit > 100:
        raise ValueError("dashboard repository limit must be between 1 and 100")
