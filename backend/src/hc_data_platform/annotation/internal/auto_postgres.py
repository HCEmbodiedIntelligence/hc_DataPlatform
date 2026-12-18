"""PostgreSQL adapters for automatic annotation sampling and jobs."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any, cast
from uuid import uuid4

from hc_data_platform.core.events import DomainEventEnvelope

from ..models import (
    AnnotationOperation,
    AnnotationTag,
    AnnotationTask,
    AutoAnnotationSamplingReference,
)
from .auto_models import (
    AutoAnnotationInputSelection,
    AutoAnnotationJob,
    AutoAnnotationUsage,
    _enforce_limits,
    _idempotency_conflict,
    _json_items,
)


class PostgresAutoAnnotationSamplingRepository:
    """Tenant-scoped lookup for the immutable ingest sampling reference."""

    def __init__(self, connection_factory: Callable[[], Any]) -> None:
        self._factory = connection_factory

    @contextmanager
    def _db(self) -> Iterator[tuple[Any, Any]]:
        connection = self._factory()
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

    def get_for_task(self, task: AnnotationTask) -> AutoAnnotationSamplingReference | None:
        with self._db() as (connection, cursor):
            cursor.execute(
                """
                SELECT source_sha256, object_key, content_sha256, size_bytes,
                       sampling_version, camera_set, source_frame_count,
                       selected_group_count
                FROM annotation.frame_selection_manifests
                WHERE task_id = %s AND project_id = %s AND region_code = %s
                """,
                (task.task_id, task.project_id, task.region_code),
            )
            raw = cursor.fetchone()
            if raw is None:
                return None
            if isinstance(raw, Mapping):
                row = raw
            else:
                names = tuple(str(column[0]) for column in cursor.description)
                row = dict(zip(names, cast(Sequence[object], raw), strict=True))
            camera_set = row["camera_set"]
            if isinstance(camera_set, str):
                camera_set = json.loads(camera_set)
            return AutoAnnotationSamplingReference(
                source_sha256=str(row["source_sha256"]),
                object_key=str(row["object_key"]),
                content_sha256=str(row["content_sha256"]),
                size_bytes=int(str(row["size_bytes"])),
                sampling_version=str(row["sampling_version"]),
                camera_set=tuple(cast(Sequence[str], camera_set)),
                source_frame_count=int(str(row["source_frame_count"])),
                selected_group_count=int(str(row["selected_group_count"])),
            )


class PostgresAutoAnnotationJobRepository:
    def __init__(self, connection_factory: Callable[[], Any]) -> None:
        self._factory = connection_factory

    @contextmanager
    def _db(self) -> Iterator[tuple[Any, Any]]:
        connection = self._factory()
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

    @staticmethod
    def _row(cursor: Any, raw: object) -> dict[str, object]:
        if isinstance(raw, Mapping):
            return {str(key): value for key, value in raw.items()}
        names = tuple(str(column[0]) for column in cursor.description)
        return dict(zip(names, cast(Sequence[object], raw), strict=True))

    @staticmethod
    def _job(row: Mapping[str, object]) -> AutoAnnotationJob:
        usage = None
        if row.get("actual_cost_micros") is not None:
            usage = AutoAnnotationUsage(
                input_units=int(str(row["input_units"])),
                output_units=int(str(row["output_units"])),
                cost_micros=int(str(row["actual_cost_micros"])),
            )
        return AutoAnnotationJob(
            job_id=str(row["job_id"]),
            project_id=str(row["project_id"]),
            region_code=str(row["region_code"]),
            task_id=str(row["task_id"]),
            source_revision=int(str(row["source_revision"])),
            provider=str(row["provider"]),
            model=str(row["model_name"]),
            input_selection=AutoAnnotationInputSelection.model_validate(row["input_selection"]),
            sampling_reference=(
                None
                if row.get("sampling_reference") is None
                else AutoAnnotationSamplingReference.model_validate(row["sampling_reference"])
            ),
            status=cast(Any, str(row["status"])),
            progress_percent=int(str(row["progress_percent"])),
            estimated_cost_micros=int(str(row["estimated_cost_micros"])),
            usage=usage,
            tags=(
                None
                if row.get("result_tags") is None
                else tuple(
                    AnnotationTag.model_validate(item) for item in _json_items(row["result_tags"])
                )
            ),
            operations=(
                None
                if row.get("result_operations") is None
                else tuple(
                    AnnotationOperation.model_validate(item)
                    for item in _json_items(row["result_operations"])
                )
            ),
            applied_revision=(
                None if row.get("applied_revision") is None else int(str(row["applied_revision"]))
            ),
            error_code=None if row.get("error_code") is None else str(row["error_code"]),
            error_message=(None if row.get("error_message") is None else str(row["error_message"])),
            created_by=str(row["created_by"]),
            created_at=cast(datetime, row["created_at"]),
            updated_at=cast(datetime, row["updated_at"]),
        )

    def create(
        self,
        job: AutoAnnotationJob,
        *,
        idempotency_key: str,
        request_fingerprint: str,
        max_concurrent_jobs: int,
        max_jobs_per_hour: int,
        daily_cost_limit_micros: int,
        execution_event: DomainEventEnvelope,
    ) -> tuple[AutoAnnotationJob, bool]:
        with self._db() as (connection, cursor):
            # Every creator for the same project/region serializes its
            # idempotency lookup, quota reservation and insert in one DB
            # transaction. This prevents parallel API processes from each
            # observing spare quota and collectively exceeding the limit.
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                (job.project_id, job.region_code),
            )
            cursor.execute(
                """SELECT * FROM annotation.auto_annotation_jobs
                    WHERE project_id=%s AND region_code=%s AND task_id=%s
                      AND idempotency_key=%s""",
                (job.project_id, job.region_code, job.task_id, idempotency_key),
            )
            existing = cursor.fetchone()
            if existing is not None:
                row = self._row(cursor, existing)
                if str(row["request_fingerprint"]) != request_fingerprint:
                    raise _idempotency_conflict()
                connection.commit()
                return self._job(row), False

            active, hourly, daily = self._quota_usage(
                cursor,
                project_id=job.project_id,
                region_code=job.region_code,
                now=job.created_at,
            )
            _enforce_limits(
                active=active,
                hourly=hourly,
                reserved_daily_cost_micros=daily,
                estimated_cost_micros=job.estimated_cost_micros,
                max_concurrent_jobs=max_concurrent_jobs,
                max_jobs_per_hour=max_jobs_per_hour,
                daily_cost_limit_micros=daily_cost_limit_micros,
            )
            cursor.execute(
                """INSERT INTO annotation.auto_annotation_jobs (
                       job_id, project_id, region_code, task_id, source_revision,
                       provider, model_name, input_selection, sampling_reference, idempotency_key,
                       request_fingerprint, status, progress_percent,
                       estimated_cost_micros, created_by, created_at, updated_at
                   ) VALUES (
                       %s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s,%s,
                       'QUEUED',0,%s,%s,%s,%s
                   )
                   RETURNING *""",
                (
                    job.job_id,
                    job.project_id,
                    job.region_code,
                    job.task_id,
                    job.source_revision,
                    job.provider,
                    job.model,
                    job.input_selection.model_dump_json(),
                    (
                        None
                        if job.sampling_reference is None
                        else job.sampling_reference.model_dump_json()
                    ),
                    idempotency_key,
                    request_fingerprint,
                    job.estimated_cost_micros,
                    job.created_by,
                    job.created_at,
                    job.updated_at,
                ),
            )
            raw = cursor.fetchone()
            if raw is None:
                raise RuntimeError("automatic annotation insert returned no row")
            row = self._row(cursor, raw)
            self._insert_outbox(cursor, execution_event)
            connection.commit()
            return self._job(row), True
    def get(
        self,
        *,
        project_id: str,
        region_code: str,
        job_id: str,
    ) -> AutoAnnotationJob | None:
        with self._db() as (connection, cursor):
            cursor.execute(
                """SELECT * FROM annotation.auto_annotation_jobs
                    WHERE job_id=%s AND project_id=%s AND region_code=%s""",
                (job_id, project_id, region_code),
            )
            raw = cursor.fetchone()
            return None if raw is None else self._job(self._row(cursor, raw))
    def save(
        self,
        job: AutoAnnotationJob,
        *,
        expected_statuses: frozenset[str],
    ) -> bool:
        with self._db() as (connection, cursor):
            cursor.execute(
                """UPDATE annotation.auto_annotation_jobs
                      SET status=%s, progress_percent=%s,
                          result_tags=%s::jsonb, result_operations=%s::jsonb,
                          actual_cost_micros=%s, input_units=%s, output_units=%s,
                          applied_revision=%s, error_code=%s, error_message=%s,
                          updated_at=%s
                    WHERE job_id=%s AND project_id=%s AND region_code=%s
                      AND status = ANY(%s)""",
                (
                    job.status,
                    job.progress_percent,
                    None
                    if job.tags is None
                    else json.dumps([item.model_dump(mode="json") for item in job.tags]),
                    None
                    if job.operations is None
                    else json.dumps([item.model_dump(mode="json") for item in job.operations]),
                    None if job.usage is None else job.usage.cost_micros,
                    None if job.usage is None else job.usage.input_units,
                    None if job.usage is None else job.usage.output_units,
                    job.applied_revision,
                    job.error_code,
                    job.error_message,
                    job.updated_at,
                    job.job_id,
                    job.project_id,
                    job.region_code,
                    list(expected_statuses),
                ),
            )
            changed = int(cursor.rowcount) == 1
            connection.commit()
            return changed
    def quota_usage(
        self,
        *,
        project_id: str,
        region_code: str,
        now: datetime,
    ) -> tuple[int, int, int]:
        with self._db() as (connection, cursor):
            return self._quota_usage(
                cursor,
                project_id=project_id,
                region_code=region_code,
                now=now,
            )
    def _quota_usage(
        self,
        cursor: Any,
        *,
        project_id: str,
        region_code: str,
        now: datetime,
    ) -> tuple[int, int, int]:
        cursor.execute(
            """SELECT
                   count(*) FILTER (WHERE status IN ('QUEUED','RUNNING')) AS active,
                   count(*) FILTER (WHERE created_at >= %s) AS hourly,
                   COALESCE(
                       sum(COALESCE(actual_cost_micros, estimated_cost_micros))
                           FILTER (WHERE created_at >= %s),
                       0
                   ) AS daily
                 FROM annotation.auto_annotation_jobs
                WHERE project_id=%s AND region_code=%s""",
            (
                now - timedelta(hours=1),
                now.replace(hour=0, minute=0, second=0, microsecond=0),
                project_id,
                region_code,
            ),
        )
        row = self._row(cursor, cursor.fetchone())
        return int(str(row["active"])), int(str(row["hourly"])), int(str(row["daily"]))

    @staticmethod
    def _insert_outbox(cursor: Any, event: DomainEventEnvelope) -> None:
        cursor.execute(
            """INSERT INTO core.outbox_events (
                   event_id, project_id, region_code, event_type, envelope, occurred_at
               ) VALUES (%s,%s,%s,%s,%s::jsonb,%s)""",
            (
                event.event_id,
                event.project_id,
                event.region_code,
                event.event_type,
                event.model_dump_json(exclude_none=True),
                event.occurred_at,
            ),
        )

    def requeue(
        self,
        job: AutoAnnotationJob,
        *,
        expected_statuses: frozenset[str],
        execution_event: DomainEventEnvelope,
    ) -> bool:
        with self._db() as (connection, cursor):
            cursor.execute(
                """UPDATE annotation.auto_annotation_jobs
                      SET status=%s, progress_percent=%s,
                          result_tags=%s::jsonb, result_operations=%s::jsonb,
                          actual_cost_micros=%s, input_units=%s, output_units=%s,
                          applied_revision=%s, error_code=%s, error_message=%s,
                          updated_at=%s
                    WHERE job_id=%s AND project_id=%s AND region_code=%s
                      AND status = ANY(%s)""",
                (
                    job.status,
                    job.progress_percent,
                    None,
                    None,
                    None,
                    None,
                    None,
                    job.applied_revision,
                    job.error_code,
                    job.error_message,
                    job.updated_at,
                    job.job_id,
                    job.project_id,
                    job.region_code,
                    list(expected_statuses),
                ),
            )
            changed = int(cursor.rowcount) == 1
            if changed:
                self._insert_outbox(cursor, execution_event)
            connection.commit()
            return changed
    def append_audit(
        self,
        *,
        job: AutoAnnotationJob,
        actor_id: str,
        request_id: str,
        action: str,
        details: Mapping[str, object],
        occurred_at: datetime,
    ) -> None:
        with self._db() as (connection, cursor):
            cursor.execute(
                """INSERT INTO core.audit_events (
                       audit_id, project_id, region_code, actor_id, action,
                       resource_type, resource_id, request_id, details, occurred_at
                   ) VALUES (%s,%s,%s,%s,%s,'AUTO_ANNOTATION_JOB',%s,%s,%s::jsonb,%s)""",
                (
                    str(uuid4()),
                    job.project_id,
                    job.region_code,
                    actor_id,
                    action,
                    job.job_id,
                    request_id,
                    json.dumps(dict(details), sort_keys=True),
                    occurred_at,
                ),
            )
            connection.commit()
