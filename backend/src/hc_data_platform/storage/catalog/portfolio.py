"""Portfolio, capacity, and inventory read/reconcile mixin for StorageGovernanceService."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta, timezone

from hc_data_platform.core.context import current_request_context, select_request_scope
from hc_data_platform.core.errors import problem
from hc_data_platform.security.auth import AuthContext

from ..models import (
    BusinessCapacityCategory,
    CapacityCategoryTotal,
    CapacityGrowth,
    CapacityHistory,
    CapacityHistoryPoint,
    CapacityInventoryFact,
    CapacityInventoryPage,
    CapacityPortfolio,
    CapacityReconciliation,
    CapacitySnapshot,
    InventoryDisposition,
    ProjectCapacitySummary,
)
from ..repository import _not_found
from ..usage.models import ProjectTaskStorage, TaskStorageFilePage, UsageCategory

_CAPACITY_READ_CAPABILITY = "storage.overview.read"


class _StoragePortfolioMixin:
    def task_storage_overview(
        self,
        *,
        project_id: str,
        actor: AuthContext,
        refresh: bool = False,
    ) -> ProjectTaskStorage:
        self._authorize(actor, project_id, _CAPACITY_READ_CAPABILITY)
        if self._task_usage_reader is None:
            raise problem(
                status=503,
                code="STORAGE_USAGE_UNAVAILABLE",
                title="Storage usage unavailable",
                detail="Storage is not configured.",
            )
        return self._task_usage_reader.overview(project_id, refresh=refresh)

    def task_storage_files(
        self,
        *,
        project_id: str,
        actor: AuthContext,
        group_id: str,
        category: UsageCategory | None = None,
        search: str = "",
        offset: int = 0,
        limit: int = 50,
    ) -> TaskStorageFilePage:
        self._authorize(actor, project_id, _CAPACITY_READ_CAPABILITY)
        if self._task_usage_reader is None:
            raise problem(
                status=503,
                code="STORAGE_USAGE_UNAVAILABLE",
                title="Storage usage unavailable",
                detail="Storage is not configured.",
            )
        return self._task_usage_reader.files(
            project_id,
            group_id=group_id,
            category=category,
            search=search,
            offset=offset,
            limit=limit,
        )

    def record_inventory_snapshot(
        self,
        *,
        project_id: str,
        snapshot_id: str,
        facts: Sequence[CapacityInventoryFact],
    ) -> CapacitySnapshot:
        """Worker-facing ingestion that validates reconciliation before publication."""

        snapshot = self._reconcile(project_id=project_id, snapshot_id=snapshot_id, facts=facts)
        self._repository.replace_inventory_snapshot(
            snapshot=snapshot,
            facts=facts,
        )
        return snapshot

    def capacity_snapshot(
        self,
        *,
        project_id: str,
        actor: AuthContext,
        snapshot_id: str | None = None,
    ) -> CapacitySnapshot:
        self._authorize(actor, project_id, _CAPACITY_READ_CAPABILITY)
        resolved = snapshot_id or self._repository.latest_snapshot_id(project_id=project_id)
        if resolved is None:
            raise _not_found("capacity_snapshot")
        summary = self._repository.capacity_summary(project_id=project_id, snapshot_id=resolved)
        if summary is not None:
            return summary
        facts = self._repository.inventory_facts(project_id=project_id, snapshot_id=resolved)
        if not facts:
            raise _not_found("capacity_snapshot")
        return self._reconcile(
            project_id=project_id,
            snapshot_id=resolved,
            facts=facts,
            duplicate_rows_ignored=self._repository.inventory_duplicate_rows_ignored(
                project_id=project_id,
                snapshot_id=resolved,
            ),
        )

    def capacity_history(
        self,
        *,
        project_id: str,
        actor: AuthContext,
        window_start: datetime | None = None,
        window_end: datetime | None = None,
    ) -> CapacityHistory:
        """Return one latest immutable capacity fact per UTC day.

        The 31-day ceiling is an interactive API boundary. It keeps trend reads
        bounded; longer reporting belongs to a later export/aggregation workflow.
        """

        self._authorize(actor, project_id, _CAPACITY_READ_CAPABILITY)
        now = self._clock().astimezone(timezone.utc)
        end = (window_end or now).astimezone(timezone.utc)
        start = (window_start or end - timedelta(days=30)).astimezone(timezone.utc)
        if start > end or end - start > timedelta(days=31):
            raise problem(
                status=422,
                code="CAPACITY_HISTORY_RANGE_INVALID",
                title="Capacity history range is invalid",
                detail="Select a chronological capacity window no longer than 31 days.",
            )
        items = self._repository.list_capacity_history(
            project_id=project_id,
            window_start=start,
            window_end=end,
            limit=31,
        )
        if not items:
            raise _not_found("capacity_snapshot")
        return CapacityHistory(
            project_id=project_id,
            window_start=start,
            window_end=end,
            items=items,
            growth=self._growth(items),
        )

    def inventory_page(
        self,
        *,
        project_id: str,
        actor: AuthContext,
        snapshot_id: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> CapacityInventoryPage:
        self._authorize(actor, project_id, _CAPACITY_READ_CAPABILITY)
        self._validate_limit(limit)
        resolved = snapshot_id or self._repository.latest_snapshot_id(project_id=project_id)
        if resolved is None:
            raise _not_found("capacity_snapshot")
        anchor, direction = self._decode_cursor(
            cursor,
            kind="inventory",
            project_id=project_id,
            snapshot_id=resolved,
        )
        items = self._repository.list_inventory(
            project_id=project_id,
            snapshot_id=resolved,
            anchor_physical_instance_id=anchor,
            before=direction == "before",
            limit=limit + 1,
        )
        if not items and self._repository.inventory_details_expired(
            project_id=project_id, snapshot_id=resolved
        ):
            raise problem(
                status=410,
                code="CAPACITY_INVENTORY_DETAILS_EXPIRED",
                title="Inventory details have expired",
                detail=(
                    "Historical capacity summary is retained; "
                    "refresh to view the latest inventory."
                ),
            )
        has_more = len(items) > limit
        visible = items[:limit]
        if direction == "before":
            visible = tuple(reversed(visible))
        return CapacityInventoryPage(
            snapshot_id=resolved,
            project_id=project_id,
            items=visible,
            page_info=self._page_info(
                visible,
                has_next=cursor is not None if direction == "before" else has_more,
                has_previous=has_more if direction == "before" else cursor is not None,
                start_cursor_for=lambda item: self._encode_cursor(
                    kind="inventory",
                    project_id=project_id,
                    snapshot_id=resolved,
                    value=item.physical_instance_id,
                    direction="before",
                ),
                end_cursor_for=lambda item: self._encode_cursor(
                    kind="inventory",
                    project_id=project_id,
                    snapshot_id=resolved,
                    value=item.physical_instance_id,
                    direction="after",
                ),
            ),
        )

    def capacity_portfolio(
        self,
        *,
        project_ids: Sequence[str],
        actor: AuthContext,
    ) -> CapacityPortfolio:
        normalized = tuple(dict.fromkeys(project_id.strip() for project_id in project_ids))
        if (
            not normalized
            or len(normalized) > 100
            or any(not project_id for project_id in normalized)
        ):
            raise problem(
                status=422,
                code="CAPACITY_PROJECT_FILTER_INVALID",
                title="Capacity project filter is invalid",
                detail="Select between one and one hundred distinct projects.",
            )
        for project_id in normalized:
            self._authorize(actor, project_id, _CAPACITY_READ_CAPABILITY)

        try:
            original_context = current_request_context()
        except RuntimeError:
            original_context = None
        snapshots: list[CapacitySnapshot] = []
        try:
            for project_id in normalized:
                if original_context is not None:
                    select_request_scope(
                        project_id,
                        original_context.region_code,
                        organization_id=original_context.organization_id,
                    )
                snapshot_id = self._repository.latest_snapshot_id(project_id=project_id)
                if snapshot_id is None:
                    continue
                summary = self._repository.capacity_summary(
                    project_id=project_id, snapshot_id=snapshot_id
                )
                if summary is not None:
                    snapshots.append(summary)
                    continue
                facts = self._repository.inventory_facts(
                    project_id=project_id,
                    snapshot_id=snapshot_id,
                )
                if facts:
                    snapshots.append(
                        self._reconcile(
                            project_id=project_id,
                            snapshot_id=snapshot_id,
                            facts=facts,
                            duplicate_rows_ignored=(
                                self._repository.inventory_duplicate_rows_ignored(
                                    project_id=project_id,
                                    snapshot_id=snapshot_id,
                                )
                            ),
                        )
                    )
        finally:
            if original_context is not None and original_context.project_id is not None:
                select_request_scope(
                    original_context.project_id,
                    original_context.region_code,
                    organization_id=original_context.organization_id,
                )

        category_bytes = {category: 0 for category in BusinessCapacityCategory}
        category_objects = {category: 0 for category in BusinessCapacityCategory}
        items: list[ProjectCapacitySummary] = []
        for snapshot in snapshots:
            for category in snapshot.categories:
                category_bytes[category.category] += int(category.candidate_bytes)
                category_objects[category.category] += category.logical_object_count
            items.append(
                ProjectCapacitySummary(
                    project_id=snapshot.project_id,
                    snapshot_id=snapshot.snapshot_id,
                    observed_at=snapshot.observed_at,
                    physical_total_bytes=snapshot.physical_total_bytes,
                    candidate_business_total_bytes=snapshot.candidate_business_total_bytes,
                    categories=snapshot.categories,
                    balanced=snapshot.reconciliation.balanced,
                )
            )
        categories = tuple(
            CapacityCategoryTotal(
                category=category,
                candidate_bytes=str(category_bytes[category]),
                logical_object_count=category_objects[category],
            )
            for category in BusinessCapacityCategory
        )
        return CapacityPortfolio(
            project_ids=normalized,
            physical_total_bytes=str(sum(int(item.physical_total_bytes) for item in items)),
            candidate_business_total_bytes=str(
                sum(int(item.candidate_business_total_bytes) for item in items)
            ),
            categories=categories,
            items=tuple(items),
        )

    @staticmethod
    def _growth(items: tuple[CapacityHistoryPoint, ...]) -> CapacityGrowth | None:
        if len(items) < 2:
            return None
        first, last = items[0], items[-1]
        elapsed_seconds = int((last.observed_at - first.observed_at).total_seconds())
        if elapsed_seconds <= 0:
            return None
        change = int(last.candidate_business_total_bytes) - int(
            first.candidate_business_total_bytes
        )
        magnitude = (abs(change) * 86_400) // elapsed_seconds
        per_day = magnitude if change >= 0 else -magnitude
        return CapacityGrowth(
            from_snapshot_id=first.snapshot_id,
            from_observed_at=first.observed_at,
            to_snapshot_id=last.snapshot_id,
            to_observed_at=last.observed_at,
            candidate_change_bytes=str(change),
            elapsed_seconds=elapsed_seconds,
            candidate_bytes_per_day=str(per_day),
        )

    @staticmethod
    def _reconcile(
        *,
        project_id: str,
        snapshot_id: str,
        facts: Sequence[CapacityInventoryFact],
        duplicate_rows_ignored: int | None = None,
    ) -> CapacitySnapshot:
        if not facts:
            raise problem(
                status=422,
                code="CAPACITY_SNAPSHOT_EMPTY",
                title="Capacity snapshot is empty",
                detail="At least one physical inventory fact is required.",
            )
        if any(fact.project_id != project_id or fact.snapshot_id != snapshot_id for fact in facts):
            raise problem(
                status=409,
                code="CAPACITY_SNAPSHOT_SCOPE_CONFLICT",
                title="Capacity snapshot scope conflict",
                detail="Every inventory fact must belong to the selected project and snapshot.",
            )

        unique_physical: dict[str, CapacityInventoryFact] = {}
        duplicate_rows = 0
        for fact in facts:
            existing = unique_physical.get(fact.physical_instance_id)
            if existing is None:
                unique_physical[fact.physical_instance_id] = fact
                continue
            if existing != fact:
                raise problem(
                    status=409,
                    code="CAPACITY_PHYSICAL_ID_CONFLICT",
                    title="Physical inventory identity conflict",
                    detail="One physical instance ID has inconsistent inventory facts.",
                    details={"physical_instance_id": fact.physical_instance_id},
                )
            duplicate_rows += 1

        if duplicate_rows_ignored is not None:
            duplicate_rows = duplicate_rows_ignored

        temporary = [
            fact
            for fact in unique_physical.values()
            if fact.disposition is InventoryDisposition.TEMPORARY
        ]
        business = [
            fact
            for fact in unique_physical.values()
            if fact.disposition is not InventoryDisposition.TEMPORARY
        ]
        logical_groups: dict[str, list[CapacityInventoryFact]] = {}
        for fact in business:
            assert fact.logical_object_id is not None
            logical_groups.setdefault(fact.logical_object_id, []).append(fact)

        canonical: list[CapacityInventoryFact] = []
        replica_instance_count = 0
        replica_overhead = 0
        for logical_id, group in logical_groups.items():
            categories = {fact.business_category for fact in group}
            sizes = {fact.physical_bytes for fact in group}
            if len(categories) != 1 or len(sizes) != 1:
                raise problem(
                    status=409,
                    code="CAPACITY_LOGICAL_OBJECT_CONFLICT",
                    title="Logical capacity identity conflict",
                    detail="Replicas of one logical object must agree on size and category.",
                    details={"logical_object_id": logical_id},
                )
            selected = min(
                group,
                key=lambda fact: (
                    fact.disposition is not InventoryDisposition.PRIMARY,
                    fact.physical_instance_id,
                ),
            )
            canonical.append(selected)
            extras = len(group) - 1
            replica_instance_count += extras
            replica_overhead += extras * int(selected.physical_bytes)

        category_totals = tuple(
            CapacityCategoryTotal(
                category=category,
                candidate_bytes=str(
                    sum(
                        int(fact.physical_bytes)
                        for fact in canonical
                        if fact.business_category is category
                    )
                ),
                logical_object_count=sum(
                    1 for fact in canonical if fact.business_category is category
                ),
            )
            for category in BusinessCapacityCategory
        )
        candidate_total = sum(int(fact.physical_bytes) for fact in canonical)
        temporary_bytes = sum(int(fact.physical_bytes) for fact in temporary)
        physical_total = sum(int(fact.physical_bytes) for fact in unique_physical.values())
        balanced = physical_total == candidate_total + replica_overhead + temporary_bytes
        observed_at = max(fact.observed_at for fact in unique_physical.values())
        return CapacitySnapshot(
            snapshot_id=snapshot_id,
            project_id=project_id,
            observed_at=observed_at,
            physical_total_bytes=str(physical_total),
            physical_instance_count=len(unique_physical),
            candidate_business_total_bytes=str(candidate_total),
            candidate_logical_object_count=len(canonical),
            categories=category_totals,
            reconciliation=CapacityReconciliation(
                replica_overhead_bytes=str(replica_overhead),
                replica_instance_count=replica_instance_count,
                temporary_bytes=str(temporary_bytes),
                temporary_instance_count=len(temporary),
                duplicate_inventory_rows_ignored=duplicate_rows,
                balanced=balanced,
            ),
        )
