from __future__ import annotations

from datetime import datetime
from threading import RLock

from hc_data_platform.capture_schemes.references import SetTaskPlan
from hc_data_platform.core.errors import problem

from .models import (
    CollectionTaskPackage,
    CollectionTaskPackageState,
    CollectionTaskRecord,
    CollectionTaskStatus,
    ProgressFacts,
    QcOutcome,
    dataset_id_for_collection_task,
    utc_now,
)


def task_not_found() -> Exception:
    return problem(
        status=404,
        code="COLLECTION_TASK_NOT_FOUND",
        title="Collection task not found",
        detail="The collection task does not exist in this project scope.",
    )


def task_closed() -> Exception:
    return problem(
        status=409,
        code="COLLECTION_TASK_CLOSED",
        title="Collection task is closed",
        detail="A closed collection task cannot be changed or accept a new data package.",
    )


def task_cancelled() -> Exception:
    return problem(
        status=409,
        code="COLLECTION_TASK_CANCELLED",
        title="Collection task is cancelled",
        detail=(
            "A cancelled collection task must be explicitly reopened before it can "
            "change or accept a new data package."
        ),
    )


def version_conflict(current_version: int) -> Exception:
    return problem(
        status=412,
        code="ETAG_MISMATCH",
        title="Resource version mismatch",
        detail="The collection task changed after it was read.",
        details={"expected": f'"v{current_version}"'},
    )


class InMemoryCollectionTaskRepository:
    """Thread-safe reference repository, including close/package linearization."""

    def __init__(
        self,
        *,
        assignable_datasets: tuple[tuple[str, str, str], ...] = (),
    ) -> None:
        self._tasks: dict[tuple[str, str, str], CollectionTaskRecord] = {}
        self._assignable_datasets = set(assignable_datasets)
        self._packages: dict[
            tuple[str, str, str],
            dict[
                tuple[str, str],
                tuple[
                    QcOutcome | None,
                    tuple[str, ...],
                    tuple[str, ...],
                    tuple[str, ...],
                    float | None,
                    bool,
                ],
            ],
        ] = {}
        self._task_code = 0
        self._lock = RLock()

    def register_assignable_dataset(
        self, organization_id: str, project_id: str, dataset_id: str
    ) -> None:
        with self._lock:
            self._assignable_datasets.add((organization_id, project_id, dataset_id))

    def is_dataset_assignable(self, organization_id: str, project_id: str, dataset_id: str) -> bool:
        with self._lock:
            return (organization_id, project_id, dataset_id) in self._assignable_datasets

    def dataset_scene_fingerprints(
        self,
        organization_id: str,
        project_id: str,
        dataset_id: str,
        *,
        exclude_task_id: str | None = None,
    ) -> tuple[str, ...]:
        with self._lock:
            fps = {
                rec.target.scene_fingerprint
                for rec in self._tasks.values()
                if rec.organization_id == organization_id
                and rec.project_id == project_id
                and rec.dataset_id == dataset_id
                and rec.status != CollectionTaskStatus.CANCELLED
                and rec.collection_task_id != exclude_task_id
                and rec.target is not None
                and rec.target.scene_fingerprint
            }
            return tuple(sorted(fps))

    def has_received_packages(
        self, organization_id: str, project_id: str, collection_task_id: str
    ) -> bool:
        with self._lock:
            return bool(self._packages.get((organization_id, project_id, collection_task_id), {}))

    def create(
        self, task: CollectionTaskRecord, *, capture_plan: SetTaskPlan | None = None
    ) -> CollectionTaskRecord:
        if capture_plan is not None:
            raise problem(
                status=503, code="CAPTURE_STORE_UNAVAILABLE",
                title="采集计划存储不可用", detail="采集计划需要持久化的共享方案服务。",
            )
        key = (task.organization_id, task.project_id, task.collection_task_id)
        with self._lock:
            existing = self._tasks.get(key)
            if existing is not None:
                if existing.create_fingerprint != task.create_fingerprint:
                    raise problem(
                        status=409,
                        code="IDEMPOTENCY_KEY_REUSED",
                        title="Idempotency key reused",
                        detail="The create identity already exists with different content.",
                    )
                return existing
            self._task_code += 1
            if self._task_code > 99_999_999:
                raise RuntimeError("collection task code space exhausted")
            persisted = task.model_copy(
                update={
                    "task_code": f"{self._task_code:08d}",
                    "dataset_id": task.dataset_id
                    or dataset_id_for_collection_task(
                        task.organization_id,
                        task.project_id,
                        task.collection_task_id,
                    ),
                }
            )
            self._tasks[key] = persisted
            self._packages[key] = {}
            return persisted

    def list(
        self,
        *,
        organization_id: str,
        project_id: str,
        status: CollectionTaskStatus | None,
        limit: int,
        after: tuple[datetime, str] | None,
        q: str | None = None,
        notes: str | None = None,
    ) -> tuple[tuple[CollectionTaskRecord, ...], bool]:
        q_needle = q.strip().casefold() if q and q.strip() else None
        notes_needle = notes.strip().casefold() if notes and notes.strip() else None
        with self._lock:
            records = [
                item
                for (saved_organization, saved_project, _), item in self._tasks.items()
                if saved_organization == organization_id
                and saved_project == project_id
                and (status is None or item.status is status)
                and (
                    q_needle is None
                    or q_needle in item.name.casefold()
                    or q_needle in item.task_code.casefold()
                )
                and (
                    notes_needle is None
                    or notes_needle in item.description.casefold()
                    or notes_needle in item.model_instruction_zh.casefold()
                    or notes_needle in item.model_instruction_en.casefold()
                    or notes_needle in item.qc_criteria.casefold()
                    or notes_needle in item.collection_description.casefold()
                    or any(
                        notes_needle in note.casefold()
                        for note in item.upload_day_notes.values()
                    )
                )
            ]
            records.sort(key=lambda item: (item.created_at, item.collection_task_id), reverse=True)
            if after is not None:
                records = [
                    item for item in records if (item.created_at, item.collection_task_id) < after
                ]
            return tuple(records[:limit]), len(records) > limit

    def get(
        self,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
    ) -> CollectionTaskRecord | None:
        with self._lock:
            return self._tasks.get((organization_id, project_id, collection_task_id))

    def update(
        self,
        *,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
        expected_version: int,
        changes: dict[str, object],
    ) -> CollectionTaskRecord:
        key = (organization_id, project_id, collection_task_id)
        with self._lock:
            current = self._tasks.get(key)
            if current is None:
                raise task_not_found()
            if current.status is CollectionTaskStatus.CLOSED:
                raise task_closed()
            if current.status is CollectionTaskStatus.CANCELLED:
                raise task_cancelled()
            if current.version != expected_version:
                raise version_conflict(current.version)
            updated = CollectionTaskRecord.model_validate(
                {
                    **current.model_dump(),
                    **changes,
                    "version": current.version + 1,
                    "updated_at": utc_now(),
                }
            )
            self._tasks[key] = updated
            return updated

    def close(
        self,
        *,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
        expected_version: int,
    ) -> CollectionTaskRecord:
        key = (organization_id, project_id, collection_task_id)
        with self._lock:
            current = self._tasks.get(key)
            if current is None:
                raise task_not_found()
            if current.status is CollectionTaskStatus.CLOSED:
                return current
            if current.status is CollectionTaskStatus.CANCELLED:
                raise task_cancelled()
            if current.version != expected_version:
                raise version_conflict(current.version)
            closed = current.model_copy(
                update={
                    "status": CollectionTaskStatus.CLOSED,
                    "version": current.version + 1,
                    "updated_at": utc_now(),
                }
            )
            self._tasks[key] = closed
            return closed

    def cancel(
        self,
        *,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
        expected_version: int,
    ) -> CollectionTaskRecord:
        key = (organization_id, project_id, collection_task_id)
        with self._lock:
            current = self._tasks.get(key)
            if current is None:
                raise task_not_found()
            if current.status is CollectionTaskStatus.CANCELLED:
                return current
            if current.status is CollectionTaskStatus.CLOSED:
                raise task_closed()
            if current.version != expected_version:
                raise version_conflict(current.version)
            cancelled = current.model_copy(
                update={
                    "status": CollectionTaskStatus.CANCELLED,
                    "version": current.version + 1,
                    "updated_at": utc_now(),
                }
            )
            self._tasks[key] = cancelled
            return cancelled

    def reopen(
        self,
        *,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
        expected_version: int,
    ) -> CollectionTaskRecord:
        key = (organization_id, project_id, collection_task_id)
        with self._lock:
            current = self._tasks.get(key)
            if current is None:
                raise task_not_found()
            if current.status is CollectionTaskStatus.ACTIVE:
                return current
            if current.version != expected_version:
                raise version_conflict(current.version)
            active = current.model_copy(
                update={
                    "status": CollectionTaskStatus.ACTIVE,
                    "version": current.version + 1,
                    "updated_at": utc_now(),
                }
            )
            self._tasks[key] = active
            return active

    def record_received_package(
        self,
        *,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
        package_id: str,
        qc_outcome: QcOutcome | None = None,
        region_code: str = "cn-test",
        device_ids: tuple[str, ...] = (),
        camera_ids: tuple[str, ...] = (),
        topic_names: tuple[str, ...] = (),
        duration_seconds: float | None = None,
        admitted: bool | None = None,
    ) -> None:
        """Test/reference equivalent of the PostgreSQL association trigger."""

        key = (organization_id, project_id, collection_task_id)
        with self._lock:
            current = self._tasks.get(key)
            if current is None:
                raise task_not_found()
            packages = self._packages[key]
            package_key = (region_code, package_id)
            if package_key not in packages and current.status is CollectionTaskStatus.CLOSED:
                raise task_closed()
            if package_key not in packages and current.status is CollectionTaskStatus.CANCELLED:
                raise task_cancelled()
            existing = packages.get(package_key)
            if existing is None:
                packages[package_key] = (
                    qc_outcome,
                    device_ids,
                    camera_ids,
                    topic_names,
                    duration_seconds,
                    bool(admitted),
                )
                return
            packages[package_key] = (
                qc_outcome,
                tuple(sorted(set(existing[1]).union(device_ids))),
                tuple(sorted(set(existing[2]).union(camera_ids))),
                tuple(sorted(set(existing[3]).union(topic_names))),
                existing[4] if duration_seconds is None else duration_seconds,
                existing[5] if admitted is None else admitted,
            )

    def captures(self, organization_id, project_id, region_code, task_id=None):
        return ()

    def progress(
        self,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
        region_code: str,
    ) -> ProgressFacts:
        batch = self.batch_progress(
            organization_id,
            project_id,
            (collection_task_id,),
            region_code,
        )
        entry = batch.get(collection_task_id)
        if entry is None:
            raise task_not_found()
        return entry[1]

    def batch_progress(
        self,
        organization_id: str,
        project_id: str,
        collection_task_ids: tuple[str, ...],
        region_code: str,
    ) -> dict[str, tuple[CollectionTaskRecord, ProgressFacts]]:
        result: dict[str, tuple[CollectionTaskRecord, ProgressFacts]] = {}
        with self._lock:
            for collection_task_id in collection_task_ids:
                key = (organization_id, project_id, collection_task_id)
                task = self._tasks.get(key)
                if task is None:
                    continue
                package_facts = tuple(
                    fact
                    for (saved_region, _), fact in self._packages[key].items()
                    if saved_region == region_code
                )
                outcomes = tuple(fact[0] for fact in package_facts)
                durations = tuple(fact[4] for fact in package_facts if fact[5])
                unknown_duration_count = sum(item is None for item in durations)
                result[collection_task_id] = (
                    task,
                    ProgressFacts(
                        as_of=utc_now(),
                        received_package_count=len(outcomes),
                        pass_count=outcomes.count(QcOutcome.PASS),
                        risk_count=outcomes.count(QcOutcome.RISK),
                        reject_count=outcomes.count(QcOutcome.REJECT),
                        captured_duration_seconds=(
                            None
                            if not package_facts or unknown_duration_count
                            else float(sum(item for item in durations if item is not None))
                        ),
                        duration_observed_package_count=len(durations) - unknown_duration_count,
                        duration_unknown_package_count=unknown_duration_count,
                        device_ids=tuple(
                            sorted({item for fact in package_facts for item in fact[1]})
                        ),
                        camera_ids=tuple(
                            sorted({item for fact in package_facts for item in fact[2]})
                        ),
                        topic_names=tuple(
                            sorted({item for fact in package_facts for item in fact[3]})
                        ),
                    ),
                )
        return result

    def packages(
        self,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
        region_code: str,
        assigned_dataset_id: str,
    ) -> tuple[CollectionTaskPackage, ...]:
        """Reference view used by unit tests; production adds workflow/publication lineage."""

        key = (organization_id, project_id, collection_task_id)
        with self._lock:
            if key not in self._tasks:
                raise task_not_found()
            now = utc_now()
            return tuple(
                CollectionTaskPackage(
                    data_package_id=package_id,
                    rollout_id=package_id,
                    robot_id="unknown",
                    state=(
                        CollectionTaskPackageState.QUALITY_RISK
                        if fact[0] is QcOutcome.RISK
                        else CollectionTaskPackageState.QUALITY_REJECTED
                        if fact[0] is QcOutcome.REJECT
                        else CollectionTaskPackageState.PROCESSING
                        if fact[0] is QcOutcome.PASS
                        else CollectionTaskPackageState.PENDING_QC
                    ),
                    qc_outcome=fact[0],
                    visualizable=False,
                    received_at=now,
                    updated_at=now,
                )
                for (saved_region, package_id), fact in sorted(self._packages[key].items())
                if saved_region == region_code
            )
