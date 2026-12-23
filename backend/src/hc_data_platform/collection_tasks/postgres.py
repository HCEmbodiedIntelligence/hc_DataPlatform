"""PostgreSQL repository for collection tasks and fact-based progress."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, cast
from uuid import UUID, uuid4

from hc_data_platform.capture_schemes.references import SetTaskPlan
from hc_data_platform.core.context import current_request_context
from hc_data_platform.core.errors import problem
from hc_data_platform.security.audit import canonical_hash

from .dataset import ensure_task_dataset, task_upload_region
from .internal.postgres_queries import _PostgresCollectionTaskQueryMixin
from .models import (
    CollectionTarget,
    CollectionTaskGovernance,
    CollectionTaskPackage,
    CollectionTaskRecord,
    CollectionTaskStatus,
    dataset_id_for_collection_task,
)
from .repository import task_cancelled, task_closed, task_not_found, version_conflict


class PostgresCollectionTaskRepository(_PostgresCollectionTaskQueryMixin):
    """Scoped PostgreSQL repository for collection tasks and capture progress."""

    def __init__(self, connection_factory: Callable[[], Any]) -> None:
        self._connection_factory = connection_factory

    @contextmanager
    def _db(self) -> Iterator[tuple[Any, Any]]:
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                yield connection, cursor
        except BaseException:
            rollback = getattr(connection, "rollback", None)
            if callable(rollback):
                rollback()
            raise
        finally:
            connection.close()

    def packages(
        self,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
        region_code: str,
        assigned_dataset_id: str,
    ) -> tuple[CollectionTaskPackage, ...]:
        """Gen-1 ingest.rollouts/rollout_objects packages have been retired."""

        del organization_id, project_id, collection_task_id, region_code, assigned_dataset_id
        return ()

    def create(
        self, task: CollectionTaskRecord, *, capture_plan: SetTaskPlan | None = None
    ) -> CollectionTaskRecord:
        with self._db() as (connection, cursor):
            region = task_upload_region(
                cursor, task, region_code=current_request_context().region_code
            )
            cursor.execute(
                """
                INSERT INTO collection_tasks.collection_tasks (
                    collection_task_id, organization_id, project_id, created_by,
                    dataset_id, task_code, name, task_type,
                    scenario, description, target_json, quality_threshold, governance_json,
                    status, version, create_fingerprint, created_at, updated_at,
                    upload_region_code, collection_description, upload_day_notes,
                    model_instruction_zh, model_instruction_en, qc_criteria, parent_task_spec_id
                ) VALUES (
                    %s, %s, %s, %s, %s,
                    lpad(nextval('collection_tasks.task_code_sequence')::text, 8, '0'),
                    %s, %s, %s, %s, %s::jsonb, %s, %s::jsonb, %s, %s, %s, %s, %s, %s, %s, %s::jsonb,
                    %s, %s, %s, %s
                )
                ON CONFLICT (organization_id, project_id, collection_task_id) DO NOTHING
                """,
                (
                    task.collection_task_id,
                    task.organization_id,
                    task.project_id,
                    task.created_by,
                    task.dataset_id
                    or dataset_id_for_collection_task(
                        task.organization_id,
                        task.project_id,
                        task.collection_task_id,
                    ),
                    task.name,
                    task.type,
                    task.scenario,
                    task.description,
                    self._target_json(task.target),
                    task.quality_threshold,
                    self._governance_json(task.governance),
                    task.status.value,
                    task.version,
                    task.create_fingerprint,
                    task.created_at,
                    task.updated_at,
                    region,
                    task.collection_description,
                    json.dumps(task.upload_day_notes),
                    task.model_instruction_zh,
                    task.model_instruction_en,
                    task.qc_criteria,
                    task.parent_task_spec_id,
                ),
            )
            inserted = cursor.rowcount == 1
            record = self._select_task(
                cursor,
                task.organization_id,
                task.project_id,
                task.collection_task_id,
            )
            if record is None:
                raise task_not_found()
            if record.create_fingerprint != task.create_fingerprint:
                raise problem(
                    status=409,
                    code="IDEMPOTENCY_KEY_REUSED",
                    title="Idempotency key reused",
                    detail="The create identity already exists with different content.",
                )
            if inserted:
                self._audit(cursor, action="collection_task.created", before=None, after=record)
            # Task creation is project-scoped. Its persisted upload Region
            # supplies the Dataset scope when the caller has no Region.
            ensure_task_dataset(cursor, record, region_code=region)
            if inserted and capture_plan is not None:
                from hc_data_platform.capture_schemes.transactions import bind_task_plan

                bind_task_plan(
                    connection,
                    (
                        task.organization_id,
                        task.project_id,
                        region,
                    ),
                    task.collection_task_id,
                    capture_plan,
                    task.created_by or current_request_context().subject_id or "task-service",
                )
            connection.commit()
        return record
    def update(
        self,
        *,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
        expected_version: int,
        changes: dict[str, object],
    ) -> CollectionTaskRecord:
        column_names = {
            "dataset_id": "dataset_id",
            "name": "name",
            "type": "task_type",
            "collection_description": "collection_description",
            "upload_day_notes": "upload_day_notes",
            "scenario": "scenario",
            "description": "description",
            "model_instruction_zh": "model_instruction_zh",
            "model_instruction_en": "model_instruction_en",
            "qc_criteria": "qc_criteria",
            "parent_task_spec_id": "parent_task_spec_id",
            "target": "target_json",
            "quality_threshold": "quality_threshold",
            "governance": "governance_json",
        }
        set_clauses: list[str] = []
        params: list[object] = []
        for field, value in changes.items():
            column = column_names[field]
            if field == "upload_day_notes":
                set_clauses.append("upload_day_notes = %s::jsonb")
                params.append(json.dumps(value))
            elif field == "target":
                set_clauses.append(f"{column} = %s::jsonb")
                params.append(self._target_json(value))
            elif field == "governance":
                set_clauses.append(f"{column} = %s::jsonb")
                params.append(self._governance_json(value))
            else:
                set_clauses.append(f"{column} = %s")
                params.append(value)
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                current = self._select_task(
                    cursor,
                    organization_id,
                    project_id,
                    collection_task_id,
                    for_update=True,
                )
                if current is None:
                    raise task_not_found()
                if current.status is CollectionTaskStatus.CLOSED:
                    raise task_closed()
                if current.status is CollectionTaskStatus.CANCELLED:
                    raise task_cancelled()
                if current.version != expected_version:
                    raise version_conflict(current.version)
                if changes.get("dataset_id", current.dataset_id) != current.dataset_id:
                    from hc_data_platform.capture_schemes.transactions import require_unbound_task

                    require_unbound_task(
                        connection, organization_id, project_id, collection_task_id
                    )
                cursor.execute(
                    f"""
                    UPDATE collection_tasks.collection_tasks
                    SET {", ".join(set_clauses)}, version = version + 1, updated_at = now()
                    WHERE organization_id = %s AND project_id = %s AND collection_task_id = %s
                    RETURNING {self._columns()}
                    """,
                    (*params, organization_id, project_id, collection_task_id),
                )
                updated = self._record(cursor.fetchone())
                self._audit(
                    cursor,
                    action="collection_task.updated",
                    before=current,
                    after=updated,
                )
            connection.commit()
            return updated
        except Exception as exc:
            connection.rollback()
            if getattr(
                exc, "sqlstate", None
            ) == "23514" and "COLLECTION_TASK_DATASET_REASSIGNMENT_BLOCKED" in str(exc):
                raise problem(
                    status=409,
                    code="COLLECTION_TASK_DATASET_REASSIGNMENT_BLOCKED",
                    title="Dataset assignment is locked",
                    detail=(
                        "This task received data while its Dataset assignment was "
                        "being changed. Reload the task and keep its current Dataset."
                    ),
                ) from exc
            raise
        finally:
            connection.close()

    def close(
        self,
        *,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
        expected_version: int,
    ) -> CollectionTaskRecord:
        with self._db() as (connection, cursor):
            current = self._select_task(
                cursor,
                organization_id,
                project_id,
                collection_task_id,
                for_update=True,
            )
            if current is None:
                raise task_not_found()
            if current.status is CollectionTaskStatus.CLOSED:
                connection.commit()
                return current
            if current.status is CollectionTaskStatus.CANCELLED:
                raise task_cancelled()
            if current.version != expected_version:
                raise version_conflict(current.version)
            cursor.execute(
                f"""
                UPDATE collection_tasks.collection_tasks
                SET status = 'CLOSED', version = version + 1, updated_at = now()
                WHERE organization_id = %s AND project_id = %s AND collection_task_id = %s
                RETURNING {self._columns()}
                """,
                (organization_id, project_id, collection_task_id),
            )
            closed = self._record(cursor.fetchone())
            self._audit(
                cursor,
                action="collection_task.closed",
                before=current,
                after=closed,
            )
            self._notify_lifecycle_transition(cursor, current, closed)
            connection.commit()
        return closed
    def cancel(
        self,
        *,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
        expected_version: int,
    ) -> CollectionTaskRecord:
        return self._transition(
            organization_id=organization_id,
            project_id=project_id,
            collection_task_id=collection_task_id,
            expected_version=expected_version,
            target_status=CollectionTaskStatus.CANCELLED,
            action="collection_task.cancelled",
        )

    def reopen(
        self,
        *,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
        expected_version: int,
    ) -> CollectionTaskRecord:
        return self._transition(
            organization_id=organization_id,
            project_id=project_id,
            collection_task_id=collection_task_id,
            expected_version=expected_version,
            target_status=CollectionTaskStatus.ACTIVE,
            action="collection_task.reopened",
        )

    def _transition(
        self,
        *,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
        expected_version: int,
        target_status: CollectionTaskStatus,
        action: str,
    ) -> CollectionTaskRecord:
        with self._db() as (connection, cursor):
            current = self._select_task(
                cursor,
                organization_id,
                project_id,
                collection_task_id,
                for_update=True,
            )
            if current is None:
                raise task_not_found()
            if current.status is target_status:
                connection.commit()
                return current
            if target_status is CollectionTaskStatus.CANCELLED:
                if current.status is CollectionTaskStatus.CLOSED:
                    raise task_closed()
                if current.status is not CollectionTaskStatus.ACTIVE:
                    raise task_cancelled()
            elif target_status is CollectionTaskStatus.ACTIVE:
                if current.status not in {
                    CollectionTaskStatus.CLOSED,
                    CollectionTaskStatus.CANCELLED,
                }:
                    raise task_closed()
            else:
                raise ValueError(
                    f"unsupported collection task transition target {target_status.value}"
                )
            if current.version != expected_version:
                raise version_conflict(current.version)
            cursor.execute(
                f"""
                UPDATE collection_tasks.collection_tasks
                SET status = %s, version = version + 1, updated_at = now()
                WHERE organization_id = %s AND project_id = %s AND collection_task_id = %s
                RETURNING {self._columns()}
                """,
                (target_status.value, organization_id, project_id, collection_task_id),
            )
            updated = self._record(cursor.fetchone())
            self._audit(cursor, action=action, before=current, after=updated)
            self._notify_lifecycle_transition(cursor, current, updated)
            connection.commit()
        return updated
    @staticmethod
    def _columns() -> str:
        return (
            "collection_task_id, organization_id, project_id, created_by, dataset_id, "
            "task_code, name, "
            "task_type, scenario, "
            "description, target_json, quality_threshold, status, version, "
            "create_fingerprint, created_at, updated_at, collection_description, upload_day_notes, "
            "governance_json, model_instruction_zh, model_instruction_en, qc_criteria, parent_task_spec_id"
        )

    def _select_task(
        self,
        cursor: Any,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
        *,
        for_update: bool = False,
    ) -> CollectionTaskRecord | None:
        suffix = " FOR UPDATE" if for_update else ""
        cursor.execute(
            f"""
            SELECT {self._columns()}
            FROM collection_tasks.collection_tasks
            WHERE organization_id = %s AND project_id = %s AND collection_task_id = %s{suffix}
            """,
            (organization_id, project_id, collection_task_id),
        )
        row = cursor.fetchone()
        return None if row is None else self._record(row)

    @staticmethod
    def _record(row: object) -> CollectionTaskRecord:
        values: tuple[object, ...] = tuple(row)  # type: ignore[arg-type]
        target = values[10]
        if isinstance(target, str):
            target = json.loads(target)
        return CollectionTaskRecord(
            collection_task_id=str(values[0]),
            organization_id=str(values[1]),
            project_id=str(values[2]),
            created_by=None if values[3] is None else str(values[3]),
            dataset_id=str(values[4]),
            task_code=str(values[5]),
            name=str(values[6]),
            type=str(values[7]),
            scenario=str(values[8]),
            description=str(values[9]),
            target=None if target is None else CollectionTarget.model_validate(target),
            quality_threshold=(None if values[11] is None else float(cast(float, values[11]))),
            status=CollectionTaskStatus(str(values[12])),
            version=cast(int, values[13]),
            create_fingerprint=str(values[14]),
            created_at=values[15],
            updated_at=values[16],
            collection_description=values[17],
            upload_day_notes=values[18],
            governance=(
                None
                if len(values) <= 19 or values[19] is None
                else CollectionTaskGovernance.model_validate(
                    json.loads(values[19]) if isinstance(values[19], str) else values[19]
                )
            ),
            model_instruction_zh=str(values[20] or "") if len(values) > 20 else "",
            model_instruction_en=str(values[21] or "") if len(values) > 21 else "",
            qc_criteria=str(values[22] or "") if len(values) > 22 else "",
            parent_task_spec_id=(
                None if len(values) <= 23 or values[23] is None else str(values[23])
            ),
        )

    @staticmethod
    def _target_json(value: object) -> str | None:
        if value is None:
            return None
        if isinstance(value, CollectionTarget):
            payload = value.model_dump(mode="json")
        else:
            payload = CollectionTarget.model_validate(value).model_dump(mode="json")
        return json.dumps(payload, sort_keys=True, separators=(",", ":"))

    @staticmethod
    def _governance_json(value: object) -> str | None:
        if value is None:
            return None
        if isinstance(value, CollectionTaskGovernance):
            payload = value.model_dump(mode="json")
        else:
            payload = CollectionTaskGovernance.model_validate(value).model_dump(mode="json")
        return json.dumps(payload, sort_keys=True, separators=(",", ":"))

    @staticmethod
    def _notify_lifecycle_transition(
        cursor: Any,
        before: CollectionTaskRecord,
        after: CollectionTaskRecord,
    ) -> None:
        """Persist an owner notification with the status update, never as an outbox side effect.

        A task created by an older service or a non-account automation identity has no
        recipient.  It remains auditable, but cannot safely manufacture an inbox owner.
        Session-authenticated API creation supplies a UUID principal, and the unique
        recipient/event key makes an idempotent command incapable of duplicating an event.
        """

        if before.status is after.status or after.created_by is None:
            return
        try:
            recipient_id = UUID(after.created_by)
        except ValueError:
            return
        kind = {
            CollectionTaskStatus.CLOSED: "COLLECTION_TASK_CLOSED",
            CollectionTaskStatus.CANCELLED: "COLLECTION_TASK_CANCELLED",
            CollectionTaskStatus.ACTIVE: "COLLECTION_TASK_REOPENED",
        }[after.status]
        event_key = (
            f"collection-task:{after.collection_task_id}:{after.status.value.lower()}:"
            f"v{after.version}"
        )
        context = current_request_context()
        cursor.execute("SELECT set_config('app.subject_id', %s, true)", (str(recipient_id),))
        try:
            cursor.execute(
                """
                INSERT INTO access_control.account_notifications (
                    notification_id, recipient_id, kind, organization_id, project_id,
                    access_request_id, resource_type, resource_id, event_key, state
                ) VALUES (
                    %s::uuid, %s::uuid, %s, %s, %s,
                    NULL, 'COLLECTION_TASK', %s, %s, 'UNREAD'
                )
                ON CONFLICT (recipient_id, event_key) DO NOTHING
                """,
                (
                    str(uuid4()),
                    str(recipient_id),
                    kind,
                    after.organization_id,
                    after.project_id,
                    after.collection_task_id,
                    event_key,
                ),
            )
        except Exception:
            # The enclosing lifecycle transaction must roll back the status update,
            # audit row, and notification together.  Do not mask its root cause by
            # issuing another command against PostgreSQL's aborted transaction.
            raise
        else:
            cursor.execute(
                "SELECT set_config('app.subject_id', %s, true)",
                (context.subject_id or "",),
            )

    @staticmethod
    def _audit(
        cursor: Any,
        *,
        action: str,
        before: CollectionTaskRecord | None,
        after: CollectionTaskRecord,
    ) -> None:
        context = current_request_context()
        cursor.execute(
            """
            INSERT INTO core.audit_events (
                audit_id, project_id, region_code, actor_id, action, resource_type,
                resource_id, request_id, before_hash, after_hash, details, occurred_at
            ) VALUES (%s, %s, NULL, %s, %s, 'collection_task', %s, %s, %s, %s, '{}'::jsonb, now())
            """,
            (
                str(uuid4()),
                after.project_id,
                context.subject_id or "unknown",
                action,
                after.collection_task_id,
                context.request_id,
                None if before is None else canonical_hash(before.public().model_dump(mode="json")),
                canonical_hash(after.public().model_dump(mode="json")),
            ),
        )
