"""Read/query mixin for PostgresContinuousRecordingRepository."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from hc_data_platform.continuous_recordings.current_qc import CURRENT_EPISODE_QC

from ..asset_models import EpisodeProcessing
from ..models import (
    ContinuousRecording,
    RecordingQualityEvidence,
    RecordingScope,
    RecordingSliceRevision,
    RecordingStatus,
)
from .repository_contracts import _scope_values


class _PostgresContinuousRecordingReadMixin:
    _connection_factory: Callable[[], Any]

    def quality_evidence(self, recording):
        with self._connection_factory() as db, db.cursor() as cursor:
            cursor.execute(
                """SELECT report_document FROM ingest.recording_quality_reports
                   WHERE (organization_id, project_id, region_code, recording_id, report_id)
                       = (%s, %s, %s, %s, %s)""",
                (
                    *_scope_values(recording.scope),
                    recording.recording_id,
                    recording.quality_summary.report_id,
                ),
            )
            row = cursor.fetchone()
        if row is None:
            return None
        document = row[0]
        return RecordingQualityEvidence(
            duplicate_of_recording_id=document.get("duplicate_of_recording_id"),
            original_mcap_sha256=document.get("original_mcap_sha256"),
            findings=[f for f in document["quality_report"]["findings"] if f["severity"] != "info"],
        )


    def present(self, items: tuple[ContinuousRecording, ...]) -> tuple[ContinuousRecording, ...]:
        from ..presentation import present_recordings

        return present_recordings(self._connection_factory, items)


    def get(self, scope: RecordingScope, recording_id: str) -> ContinuousRecording | None:
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                return self._get_locked(cursor, scope, recording_id, for_update=False)
        finally:
            connection.close()


    def get_by_upload_session(
        self, scope: RecordingScope, upload_session_id: str
    ) -> ContinuousRecording | None:
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT recording_document FROM ingest.continuous_recordings
                    WHERE organization_id = %s AND project_id = %s AND region_code = %s
                      AND upload_session_id = %s AND superseded_by_processing_id IS NULL
                    """,
                    (*_scope_values(scope), upload_session_id),
                )
                row = cursor.fetchone()
                return None if row is None else ContinuousRecording.model_validate(row[0])
        finally:
            connection.close()


    def _query_recording_page(
        self,
        cursor: Any,
        scope: RecordingScope,
        *,
        allowed_tasks: frozenset[str] | None = None,
        status: RecordingStatus | None = None,
        collection_task_id: str | None = None,
        q: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[tuple[ContinuousRecording, ...], int]:
        if allowed_tasks is not None and not allowed_tasks:
            return (), 0
        clauses = [
            "r.organization_id = %s",
            "r.project_id = %s",
            "r.region_code = %s",
            "r.superseded_by_processing_id IS NULL",
        ]
        params: list[object] = [*_scope_values(scope)]
        if allowed_tasks is not None:
            clauses.append("r.collection_task_id = ANY(%s)")
            params.append(sorted(allowed_tasks))
        if status is not None:
            clauses.append("r.status = %s")
            params.append(status.value)
        if collection_task_id is not None:
            clauses.append("r.collection_task_id = %s")
            params.append(collection_task_id)
        needle = q.strip() if q else ""
        if needle:
            escaped = (
                needle.replace("!", "!!")
                .replace("%", "!%")
                .replace("_", "!_")
            )
            like = f"%{escaped}%"
            clauses.append(
                """(
                    r.recording_id ILIKE %s ESCAPE '!'
                    OR r.rollout_id ILIKE %s ESCAPE '!'
                    OR r.data_package_id ILIKE %s ESCAPE '!'
                    OR r.collection_task_id ILIKE %s ESCAPE '!'
                    OR r.robot_id ILIKE %s ESCAPE '!'
                    OR EXISTS (
                        SELECT 1 FROM collection_tasks.collection_tasks t
                        WHERE t.organization_id = r.organization_id
                          AND t.project_id = r.project_id
                          AND t.collection_task_id = r.collection_task_id
                          AND t.upload_region_code = r.region_code
                          AND (
                              t.task_code ILIKE %s ESCAPE '!'
                              OR t.name ILIKE %s ESCAPE '!'
                          )
                    )
                    OR EXISTS (
                        SELECT 1 FROM robotics.robot_assets robot
                        WHERE robot.organization_id = r.organization_id
                          AND robot.robot_id = r.robot_id
                          AND robot.display_name ILIKE %s ESCAPE '!'
                    )
                    OR EXISTS (
                        SELECT 1 FROM ingest.mcap_processing_files m
                        WHERE m.organization_id = r.organization_id
                          AND m.project_id = r.project_id
                          AND m.region_code = r.region_code
                          AND m.recording_id = r.recording_id
                          AND m.source_path ILIKE %s ESCAPE '!'
                    )
                    OR EXISTS (
                        SELECT 1 FROM ingest.recording_upload_assets a
                        WHERE a.organization_id = r.organization_id
                          AND a.project_id = r.project_id
                          AND a.region_code = r.region_code
                          AND a.upload_id = r.recording_upload_id
                          AND lower(a.asset_path) LIKE '%%.mcap'
                          AND a.asset_path ILIKE %s ESCAPE '!'
                    )
                )"""
            )
            params.extend([like] * 10)
        where_sql = " AND ".join(clauses)
        page_sql = f"""
            SELECT r.recording_document, COUNT(*) OVER() AS total_count
            FROM ingest.continuous_recordings r
            WHERE {where_sql}
            ORDER BY r.created_at DESC, r.recording_id DESC
        """
        page_params = list(params)
        if limit is not None:
            page_sql += "\n            LIMIT %s"
            page_params.append(limit)
        if offset > 0:
            page_sql += "\n            OFFSET %s"
            page_params.append(offset)
        cursor.execute(page_sql, tuple(page_params))
        rows = cursor.fetchall()
        page_items = tuple(ContinuousRecording.model_validate(row[0]) for row in rows)
        if rows:
            total = int(rows[0][1])
        elif offset == 0:
            total = 0
        else:
            cursor.execute(
                f"SELECT COUNT(*) FROM ingest.continuous_recordings r WHERE {where_sql}",
                tuple(params),
            )
            count_row = cursor.fetchone()
            total = int(count_row[0]) if count_row else 0
        return page_items, total


    def list(self, scope: RecordingScope) -> tuple[ContinuousRecording, ...]:
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                items, _ = self._query_recording_page(cursor, scope)
                return items
        finally:
            connection.close()


    def list_presented(
        self,
        scope: RecordingScope,
        *,
        allowed_tasks: frozenset[str] | None = None,
        status: RecordingStatus | None = None,
        collection_task_id: str | None = None,
        q: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[tuple[ContinuousRecording, ...], int]:
        from ..presentation import present_recordings

        if allowed_tasks is not None and not allowed_tasks:
            return (), 0
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                page_items, total = self._query_recording_page(
                    cursor,
                    scope,
                    allowed_tasks=allowed_tasks,
                    status=status,
                    collection_task_id=collection_task_id,
                    q=q,
                    limit=limit,
                    offset=offset,
                )
                if not page_items:
                    return (), total
                return (
                    present_recordings(self._connection_factory, page_items, cursor=cursor),
                    total,
                )
        finally:
            connection.close()


    def get_revision(
        self, scope: RecordingScope, recording_id: str, revision: int
    ) -> RecordingSliceRevision | None:
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT revision_document FROM ingest.recording_slice_revisions
                    WHERE organization_id = %s AND project_id = %s AND region_code = %s
                      AND recording_id = %s AND revision = %s
                    """,
                    (*_scope_values(scope), recording_id, revision),
                )
                row = cursor.fetchone()
                return None if row is None else RecordingSliceRevision.model_validate(row[0])
        finally:
            connection.close()


    def reusable_slices(self, recording, storage):
        from ..slice_reuse import previous_confirmed

        with self._connection_factory() as db, db.cursor() as cursor:
            return previous_confirmed(cursor, recording, storage)


    def list_episode_qc(self, scope: RecordingScope, recording_id: str) -> tuple:
        from ..asset_models import RecordingEpisodeQc

        with self._connection_factory() as db, db.cursor() as cursor:
            cursor.execute(
                """SELECT q.report_id, q.report_document
                FROM ingest.recording_episode_processing p
                JOIN """ + CURRENT_EPISODE_QC + """ q ON TRUE
                WHERE p.organization_id=%s AND p.project_id=%s AND p.region_code=%s
                  AND p.recording_id=%s ORDER BY p.start_offset_ns,p.episode_id""",
                (*_scope_values(scope), recording_id),
            )
            return tuple(
                RecordingEpisodeQc(
                    episode_id=doc["episode_id"],
                    report_id=report_id,
                    status=doc["status"],
                    finding_codes=doc.get("finding_codes", ()),
                    quality_report=doc["quality_report"],
                    rules=doc.get("rule_evidence", {}).get("rules", ()),
                )
                for report_id, doc in cursor.fetchall()
            )


    def list_episode_processing(
        self, scope: RecordingScope, recording_id: str
    ) -> tuple[EpisodeProcessing, ...]:
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT p.episode_document, e.last_error_code
                    FROM ingest.recording_episode_processing p
                    LEFT JOIN core.outbox_events e
                      ON e.organization_id=p.organization_id AND e.project_id=p.project_id
                     AND e.region_code=p.region_code AND e.event_id=p.event_id
                     AND e.published_at IS NULL AND p.status='PENDING_QC'
                    WHERE p.organization_id = %s AND p.project_id = %s AND p.region_code = %s
                      AND p.recording_id = %s
                    ORDER BY p.start_offset_ns, p.episode_id
                    """,
                    (*_scope_values(scope), recording_id),
                )
                return tuple(
                    EpisodeProcessing.model_validate({**row[0], "dispatch_error_code": row[1]})
                    for row in cursor.fetchall()
                )
        finally:
            connection.close()


    def get_episode_processing(
        self, scope: RecordingScope, recording_id: str, episode_id: str
    ) -> EpisodeProcessing | None:
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT episode_document FROM ingest.recording_episode_processing
                    WHERE organization_id = %s AND project_id = %s AND region_code = %s
                      AND recording_id = %s AND episode_id = %s
                    """,
                    (*_scope_values(scope), recording_id, episode_id),
                )
                row = cursor.fetchone()
                return None if row is None else EpisodeProcessing.model_validate(row[0])
        finally:
            connection.close()

