"""Read-query mixin and row hydrators for PostgresManualIssueRepository."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from typing import Any, cast

from hc_data_platform.continuous_recordings.presentation import (
    decoded_source_name,
    duration_seconds_from_ns,
    readable_source_display_name,
)
from hc_data_platform.dataset_registry.models import DatasetPageEpisodeRevision
from hc_data_platform.security.versioning import ResourceVersion

from ..models import (
    ManualCleaningDraftRecord,
    ManualIssueRecord,
    ManualIssueResolutionCandidate,
    ManualIssueScope,
    ManualIssueSourceFacts,
)
from .repository_contracts import DbApiConnection, DbApiCursor, ManualIssueFilters
from .repository_memory import _scope_key


def _row(cursor: DbApiCursor, raw: object) -> dict[str, object]:
    if isinstance(raw, Mapping):
        return {str(key): value for key, value in raw.items()}
    if cursor.description is None:
        raise RuntimeError("database cursor did not describe result columns")
    names = tuple(
        str(column[0]) if isinstance(column, Sequence) else str(column)
        for column in cursor.description
    )
    return dict(zip(names, cast(Sequence[object], raw), strict=True))


def _decode_json(value: object) -> object:
    return json.loads(value) if isinstance(value, str) else value


def _document(value: object) -> str:
    if hasattr(value, "model_dump"):
        value = cast(Any, value).model_dump(mode="json")
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _enriched_issue(row: Mapping[str, Any]) -> ManualIssueRecord:
    source_path = row.get("source_path")
    source_file_name = decoded_source_name(source_path)
    started_at = row.get("capture_started_at")
    ended_at = row.get("capture_ended_at")
    recording_name = readable_source_display_name(
        source_path,
        storage_prefix=row.get("storage_prefix"),
        capture_started_at=started_at,
    )
    duration_sec = duration_seconds_from_ns(
        row.get("rec_duration_ns") or row.get("rev_duration_ns"),
        started_at=started_at,
        ended_at=ended_at,
    )
    return _issue(row["issue_document"]).model_copy(
        update={
            "collection_task_id": row.get("source_task_id"),
            "task_name": row.get("source_task_name"),
            "robot_name": row.get("robot_name"),
            "recording_name": recording_name,
            "source_file_name": source_file_name,
            "duration_sec": duration_sec,
        }
    )


def _issue(value: object) -> ManualIssueRecord:
    return ManualIssueRecord.model_validate(_decode_json(value))


def _resource_version(etag: str) -> int:

    return ResourceVersion.from_etag(etag).value


class _PostgresManualIssueReadMixin:
    def _db(self) -> AbstractContextManager[tuple[DbApiConnection, DbApiCursor]]:
        raise NotImplementedError

    def has_organization_project(self, *, organization_id: str, project_id: str) -> bool:
        with self._db() as (connection, cursor):
            cursor.execute(
                """
                SELECT 1
                  FROM registry.organization_projects
                 WHERE organization_id = %s AND project_id = %s
                """,
                (organization_id, project_id),
            )
            return cursor.fetchone() is not None
    def list_issues(
        self, *, scope: ManualIssueScope, filters: ManualIssueFilters
    ) -> tuple[ManualIssueRecord, ...]:
        with self._db() as (connection, cursor):
            cursor.execute(
                """
                WITH scoped AS (
                    SELECT i.*,
                           COALESCE(t.collection_task_id, d.collection_task_id) AS source_task_id,
                           COALESCE(t.name, dt.name, d.name) AS source_task_name,
                           rev.revision_document->>'duration_ns' AS rev_duration_ns
                    FROM manual_cleaning.manual_issues i
                    LEFT JOIN dataset_registry.dataset_version_episodes e
                      ON (e.organization_id,e.project_id,e.region_code,e.dataset_id,e.version_id,e.episode_id)
                       = (i.organization_id,i.project_id,i.region_code,i.dataset_id,i.origin_dataset_version_id,i.episode_id)
                    LEFT JOIN dataset_registry.dataset_version_episode_revisions rev
                      ON (rev.organization_id,rev.project_id,rev.region_code,rev.dataset_id,rev.version_id,rev.episode_id,rev.revision_id)
                       = (i.organization_id,i.project_id,i.region_code,i.dataset_id,i.origin_dataset_version_id,i.episode_id,i.episode_revision_id)
                    LEFT JOIN collection_tasks.collection_tasks t
                      ON (t.organization_id,t.project_id,t.collection_task_id)
                       = (i.organization_id,i.project_id,e.task)
                    LEFT JOIN dataset_registry.datasets d
                      ON (d.organization_id,d.project_id,d.region_code,d.dataset_id)
                       = (i.organization_id,i.project_id,i.region_code,i.dataset_id)
                    LEFT JOIN collection_tasks.collection_tasks dt
                      ON (dt.organization_id,dt.project_id,dt.collection_task_id)
                       = (i.organization_id,i.project_id,d.collection_task_id)
                    WHERE i.organization_id = %s AND i.project_id = %s AND i.region_code = %s
                ), filtered AS (
                    SELECT * FROM scoped
                     WHERE (%s::text IS NULL OR COALESCE(source_task_id, '') = %s)
                       AND (
                            %s::text IS NULL
                            OR manual_issue_id ILIKE '%%' || %s || '%%'
                            OR episode_id ILIKE '%%' || %s || '%%'
                            OR note ILIKE '%%' || %s || '%%'
                       )
                       AND (%s::text IS NULL OR dataset_id = %s)
                       AND (%s::text IS NULL OR origin_dataset_version_id = %s)
                       AND (%s::text IS NULL OR episode_id = %s)
                       AND (cardinality(%s::text[]) = 0 OR status = ANY(%s::text[]))
                       AND (cardinality(%s::text[]) = 0 OR issue_type = ANY(%s::text[]))
                       AND (cardinality(%s::text[]) = 0 OR severity = ANY(%s::text[]))
                       AND (
                            cardinality(%s::text[]) = 0
                            OR COALESCE(issue_document ->> 'discovery_source', 'DATA_VIEWER')
                               = ANY(%s::text[])
                       )
                       AND (%s::text IS NULL OR assignee_id = %s)
                       AND (%s::timestamptz IS NULL OR updated_at >= %s)
                       AND (%s::timestamptz IS NULL OR updated_at < %s)
                )
                SELECT s.issue_document,
                       s.source_task_id,
                       s.source_task_name,
                       s.rev_duration_ns,
                       robot.display_name AS robot_name,
                       COALESCE(m.source_path, ua.asset_path) AS source_path,
                       src.storage_prefix,
                       r.duration_ns AS rec_duration_ns,
                       r.capture_started_at,
                       r.capture_ended_at
                FROM filtered s
                LEFT JOIN LATERAL (
                    SELECT p.recording_id
                    FROM ingest.recording_episode_processing p
                    WHERE (p.organization_id, p.project_id, p.region_code)
                        = (s.organization_id, s.project_id, s.region_code)
                      AND (p.annotation_task_id = s.issue_document->>'annotation_task_id'
                           OR p.data_ref->'identity'->>'episode_id' = s.episode_id)
                    ORDER BY p.updated_at DESC
                    LIMIT 1
                ) p ON true
                LEFT JOIN ingest.continuous_recordings r
                  ON (r.organization_id, r.project_id, r.region_code, r.recording_id)
                   = (s.organization_id, s.project_id, s.region_code, p.recording_id)
                LEFT JOIN robotics.robot_assets robot
                  ON (robot.organization_id, robot.robot_id) = (r.organization_id, r.robot_id)
                LEFT JOIN LATERAL (
                    SELECT m.source_path, m.raw_source_id
                    FROM ingest.mcap_processing_files m
                    WHERE (m.organization_id, m.project_id, m.region_code, m.recording_id)
                        = (r.organization_id, r.project_id, r.region_code, r.recording_id)
                    ORDER BY m.created_at DESC, m.processing_id DESC
                    LIMIT 1
                ) m ON true
                LEFT JOIN ingest.raw_sources src
                  ON (src.organization_id, src.project_id, src.region_code, src.raw_source_id)
                   = (r.organization_id, r.project_id, r.region_code, m.raw_source_id)
                LEFT JOIN LATERAL (
                    SELECT a.asset_path
                    FROM ingest.recording_upload_assets a
                    WHERE m.source_path IS NULL
                      AND (a.organization_id, a.project_id, a.region_code, a.upload_id)
                        = (r.organization_id, r.project_id, r.region_code, r.recording_upload_id)
                      AND right(lower(a.asset_path), 5) = '.mcap'
                    ORDER BY (a.asset_path LIKE 'source/original/%%') DESC, a.asset_path
                    LIMIT 1
                ) ua ON true
                """,
                (
                    *_scope_key(scope),
                    filters.collection_task_id, filters.collection_task_id,
                    filters.query,
                    filters.query,
                    filters.query,
                    filters.query,
                    filters.dataset_id,
                    filters.dataset_id,
                    filters.version_id,
                    filters.version_id,
                    filters.episode_id,
                    filters.episode_id,
                    list(filters.statuses),
                    list(filters.statuses),
                    list(filters.issue_types),
                    list(filters.issue_types),
                    list(filters.severities),
                    list(filters.severities),
                    list(filters.discovery_sources),
                    list(filters.discovery_sources),
                    filters.assignee_id,
                    filters.assignee_id,
                    filters.updated_from, filters.updated_from,
                    filters.updated_to, filters.updated_to,
                ),
            )
            return tuple(
                _enriched_issue(row)
                for row in (_row(cursor, raw) for raw in cursor.fetchall())
            )
    def get_issue(self, *, scope: ManualIssueScope, issue_id: str) -> ManualIssueRecord | None:
        with self._db() as (connection, cursor):
            cursor.execute(
                """
                SELECT i.issue_document,
                       COALESCE(t.collection_task_id, d.collection_task_id) AS source_task_id,
                       COALESCE(t.name, dt.name, d.name) AS source_task_name,
                       rev.revision_document->>'duration_ns' AS rev_duration_ns,
                       robot.display_name AS robot_name,
                       COALESCE(m.source_path, ua.asset_path) AS source_path,
                       src.storage_prefix,
                       r.duration_ns AS rec_duration_ns,
                       r.capture_started_at,
                       r.capture_ended_at
                  FROM manual_cleaning.manual_issues i
                  LEFT JOIN dataset_registry.dataset_version_episodes e
                    ON (e.organization_id,e.project_id,e.region_code,e.dataset_id,e.version_id,e.episode_id)
                     = (i.organization_id,i.project_id,i.region_code,i.dataset_id,i.origin_dataset_version_id,i.episode_id)
                  LEFT JOIN dataset_registry.dataset_version_episode_revisions rev
                    ON (rev.organization_id,rev.project_id,rev.region_code,rev.dataset_id,rev.version_id,rev.episode_id,rev.revision_id)
                     = (i.organization_id,i.project_id,i.region_code,i.dataset_id,i.origin_dataset_version_id,i.episode_id,i.episode_revision_id)
                  LEFT JOIN collection_tasks.collection_tasks t
                    ON (t.organization_id,t.project_id,t.collection_task_id)
                     = (i.organization_id,i.project_id,e.task)
                  LEFT JOIN dataset_registry.datasets d
                    ON (d.organization_id,d.project_id,d.region_code,d.dataset_id)
                     = (i.organization_id,i.project_id,i.region_code,i.dataset_id)
                  LEFT JOIN collection_tasks.collection_tasks dt
                    ON (dt.organization_id,dt.project_id,dt.collection_task_id)
                     = (i.organization_id,i.project_id,d.collection_task_id)
                  LEFT JOIN LATERAL (
                      SELECT p.recording_id
                      FROM ingest.recording_episode_processing p
                      WHERE (p.organization_id, p.project_id, p.region_code)
                          = (i.organization_id, i.project_id, i.region_code)
                        AND (p.annotation_task_id = i.issue_document->>'annotation_task_id'
                             OR p.data_ref->'identity'->>'episode_id' = i.episode_id)
                      ORDER BY p.updated_at DESC
                      LIMIT 1
                  ) p ON true
                  LEFT JOIN ingest.continuous_recordings r
                    ON (r.organization_id, r.project_id, r.region_code, r.recording_id)
                     = (i.organization_id, i.project_id, i.region_code, p.recording_id)
                  LEFT JOIN robotics.robot_assets robot
                    ON (robot.organization_id, robot.robot_id) = (r.organization_id, r.robot_id)
                  LEFT JOIN LATERAL (
                      SELECT m.source_path, m.raw_source_id
                      FROM ingest.mcap_processing_files m
                      WHERE (m.organization_id, m.project_id, m.region_code, m.recording_id)
                          = (r.organization_id, r.project_id, r.region_code, r.recording_id)
                      ORDER BY m.created_at DESC, m.processing_id DESC
                      LIMIT 1
                  ) m ON true
                  LEFT JOIN ingest.raw_sources src
                    ON (src.organization_id, src.project_id, src.region_code, src.raw_source_id)
                     = (r.organization_id, r.project_id, r.region_code, m.raw_source_id)
                  LEFT JOIN LATERAL (
                      SELECT a.asset_path
                      FROM ingest.recording_upload_assets a
                      WHERE m.source_path IS NULL
                        AND (a.organization_id, a.project_id, a.region_code, a.upload_id)
                          = (r.organization_id, r.project_id, r.region_code, r.recording_upload_id)
                        AND right(lower(a.asset_path), 5) = '.mcap'
                      ORDER BY (a.asset_path LIKE 'source/original/%%') DESC, a.asset_path
                      LIMIT 1
                  ) ua ON true
                 WHERE i.organization_id = %s AND i.project_id = %s AND i.region_code = %s
                   AND i.manual_issue_id = %s
                """,
                (*_scope_key(scope), issue_id),
            )
            raw = cursor.fetchone()
            return None if raw is None else _enriched_issue(_row(cursor, raw))
    def source_facts(
        self,
        *,
        scope: ManualIssueScope,
        version_id: str,
        episode_id: str,
        revision_id: str,
        stream_id: str,
    ) -> ManualIssueSourceFacts | None:
        with self._db() as (connection, cursor):
            cursor.execute(
                """
                SELECT revision.revision_document, schema.schema_snapshot_id
                  FROM dataset_registry.dataset_version_episode_revisions AS revision
                  JOIN dataset_registry.dataset_version_schema_details AS schema
                    ON schema.organization_id = revision.organization_id
                   AND schema.project_id = revision.project_id
                   AND schema.region_code = revision.region_code
                   AND schema.dataset_id = revision.dataset_id
                   AND schema.version_id = revision.version_id
                 WHERE revision.organization_id = %s
                   AND revision.project_id = %s
                   AND revision.region_code = %s
                   AND revision.version_id = %s
                   AND revision.episode_id = %s
                   AND revision.revision_id = %s
                """,
                (*_scope_key(scope), version_id, episode_id, revision_id),
            )
            raw = cursor.fetchone()
            if raw is None:
                return None
            row = _row(cursor, raw)
            revision = DatasetPageEpisodeRevision.model_validate(
                _decode_json(row["revision_document"])
            )
            stream = next(
                (item for item in revision.streams if item.episode_stream_id == stream_id), None
            )
            if stream is None:
                return None
            return ManualIssueSourceFacts(
                scope=scope,
                dataset_id=revision.dataset_id,
                version_id=revision.version_id,
                episode_id=revision.episode_id,
                revision_id=revision.revision_id,
                stream_id=stream.episode_stream_id,
                stream_channel_path=stream.channel_path,
                stream_start_ns=stream.t_start_ns,
                stream_end_ns=stream.t_end_ns,
                schema_snapshot_id=str(row["schema_snapshot_id"]),
            )
    def source_facts_for_annotation_task(
        self,
        *,
        scope: ManualIssueScope,
        task_id: str,
        stream_ref: str,
    ) -> ManualIssueSourceFacts | None:
        with self._db() as (connection, cursor):
            cursor.execute(
                """
                SELECT revision.dataset_id, revision.version_id, revision.episode_id,
                       revision.revision_id, schema.schema_snapshot_id,
                       stream->>'episode_stream_id' AS stream_id,
                       stream->>'channel_path' AS stream_channel_path,
                       stream->>'t_start_ns' AS stream_start_ns,
                       stream->>'t_end_ns' AS stream_end_ns
                  FROM annotation.annotation_tasks AS task
                  LEFT JOIN episode_store.collections AS collection
                    ON task.data_ref IS NOT NULL
                   AND collection.organization_id = task.organization_id
                   AND collection.project_id = task.project_id
                   AND collection.region_code = task.region_code
                   AND collection.dataset_id = task.dataset_id
                   AND collection.version = task.dataset_version
                   AND collection.document->'episodes' @> jsonb_build_array(task.data_ref)
                  JOIN dataset_registry.dataset_version_episode_revisions AS revision
                    ON revision.organization_id = task.organization_id
                   AND revision.project_id = task.project_id
                   AND revision.region_code = task.region_code
                   AND revision.dataset_id = task.dataset_id
                   AND revision.version_id = CASE WHEN task.data_ref IS NULL
                         THEN 'version_lance_' || task.dataset_version::text
                         ELSE 'version_' || collection.collection_version_id END
                   AND (task.data_ref IS NULL OR
                        revision.episode_id = task.data_ref#>>'{identity,episode_id}')
                  JOIN dataset_registry.dataset_version_schema_details AS schema
                    ON schema.organization_id = revision.organization_id
                   AND schema.project_id = revision.project_id
                   AND schema.region_code = revision.region_code
                   AND schema.dataset_id = revision.dataset_id
                   AND schema.version_id = revision.version_id
                  CROSS JOIN LATERAL jsonb_array_elements(revision.revision_document->'streams') stream
                 WHERE task.organization_id = %s AND task.task_id = %s
                   AND task.project_id = %s AND task.region_code = %s
                   AND CASE WHEN task.data_ref IS NOT NULL THEN
                         stream#>'{package_binding,data}' = task.data_ref
                         AND stream#>>'{package_binding,rollout_id}' = task.rollout_id
                       ELSE
                         stream#>>'{aligned_media_binding,rollout_id}' = task.rollout_id
                         OR stream#>>'{data_binding,rollout_id}' = task.rollout_id
                       END
                   AND %s IN (stream->>'episode_stream_id', stream->>'channel_path',
                              stream#>>'{package_binding,modality_key}',
                              stream#>>'{aligned_media_binding,camera_id}',
                              stream#>>'{data_binding,modality_key}')
                 LIMIT 2
                """,
                (scope.organization_id, task_id, scope.project_id, scope.region_code, stream_ref),
            )
            rows = cursor.fetchall()
            if not rows:
                cursor.execute(
                    """
                    SELECT revision.dataset_id, revision.version_id, revision.episode_id,
                           revision.revision_id, schema.schema_snapshot_id,
                           stream->>'episode_stream_id' AS stream_id,
                           stream->>'channel_path' AS stream_channel_path,
                           stream->>'t_start_ns' AS stream_start_ns,
                           stream->>'t_end_ns' AS stream_end_ns
                      FROM annotation.annotation_tasks AS task
                      JOIN episode_store.collection_heads AS head
                        ON head.organization_id = task.organization_id
                       AND head.project_id = task.project_id
                       AND head.region_code = task.region_code
                       AND head.dataset_id = task.dataset_id
                      JOIN episode_store.collections AS collection
                        ON collection.organization_id = head.organization_id
                       AND collection.project_id = head.project_id
                       AND collection.region_code = head.region_code
                       AND collection.dataset_id = head.dataset_id
                       AND collection.collection_version_id = head.collection_version_id
                       AND collection.document->'episodes' @> jsonb_build_array(task.data_ref)
                      JOIN dataset_registry.dataset_version_episode_revisions AS revision
                        ON revision.organization_id = task.organization_id
                       AND revision.project_id = task.project_id
                       AND revision.region_code = task.region_code
                       AND revision.dataset_id = task.dataset_id
                       AND revision.version_id = 'version_' || collection.collection_version_id
                       AND revision.episode_id = task.data_ref#>>'{identity,episode_id}'
                      JOIN dataset_registry.dataset_version_schema_details AS schema
                        ON schema.organization_id = revision.organization_id
                       AND schema.project_id = revision.project_id
                       AND schema.region_code = revision.region_code
                       AND schema.dataset_id = revision.dataset_id
                       AND schema.version_id = revision.version_id
                      CROSS JOIN LATERAL jsonb_array_elements(
                          revision.revision_document->'streams'
                      ) AS stream
                     WHERE task.organization_id = %s AND task.task_id = %s
                       AND task.project_id = %s AND task.region_code = %s
                       AND task.data_ref IS NOT NULL
                       AND stream#>'{package_binding,data}' = task.data_ref
                       AND stream#>>'{package_binding,rollout_id}' = task.rollout_id
                       AND %s IN (stream->>'episode_stream_id', stream->>'channel_path',
                                  stream#>>'{package_binding,modality_key}',
                                  stream#>>'{aligned_media_binding,camera_id}',
                                  stream#>>'{data_binding,modality_key}')
                     LIMIT 2
                    """,
                    (scope.organization_id, task_id, scope.project_id, scope.region_code, stream_ref),
                )
                rows = cursor.fetchall()
            if len(rows) != 1:
                return None
            return ManualIssueSourceFacts.model_validate({"scope": scope, **_row(cursor, rows[0])})
    def list_drafts_for_issue(
        self, *, scope: ManualIssueScope, issue_id: str
    ) -> tuple[ManualCleaningDraftRecord, ...]:
        with self._db() as (connection, cursor):
            cursor.execute(
                """
                SELECT organization_id, project_id, region_code, draft_id, source_issue_id,
                       dataset_id, base_version_id, episode_id, base_revision_id,
                       selected_stream_id, selected_channel_path, start_ns, end_ns, status,
                       created_at, updated_at
                  FROM manual_cleaning.cleaning_workbench_drafts
                 WHERE organization_id = %s AND project_id = %s AND region_code = %s
                   AND source_issue_id = %s
                """,
                (*_scope_key(scope), issue_id),
            )
            return tuple(
                ManualCleaningDraftRecord(
                    scope=scope,
                    draft_id=str(row["draft_id"]),
                    source_issue_id=str(row["source_issue_id"]),
                    dataset_id=str(row["dataset_id"]),
                    base_version_id=str(row["base_version_id"]),
                    episode_id=str(row["episode_id"]),
                    base_revision_id=str(row["base_revision_id"]),
                    selected_stream_id=str(row["selected_stream_id"]),
                    selected_channel_path=(
                        None
                        if row["selected_channel_path"] is None
                        else str(row["selected_channel_path"])
                    ),
                    start_ns=str(row["start_ns"]),
                    end_ns=str(row["end_ns"]),
                    status=cast(Any, row["status"]),
                    created_at=cast(Any, row["created_at"]),
                    updated_at=cast(Any, row["updated_at"]),
                )
                for row in (_row(cursor, raw) for raw in cursor.fetchall())
            )
    def resolution_candidate(
        self,
        *,
        scope: ManualIssueScope,
        issue_id: str,
        resolution_version_id: str,
    ) -> ManualIssueResolutionCandidate | None:
        with self._db() as (connection, cursor):
            cursor.execute(
                """
                SELECT committed.output_version_id,
                       committed.draft_id AS producer_draft_id,
                       linked.draft_id AS root_draft_id,
                       ancestry.lineage_depth
                  FROM manual_cleaning.manual_issue_draft_links AS linked
                  JOIN manual_cleaning.cleaning_draft_ancestry AS ancestry
                    ON ancestry.organization_id = linked.organization_id
                   AND ancestry.project_id = linked.project_id
                   AND ancestry.region_code = linked.region_code
                   AND ancestry.root_draft_id = linked.draft_id
                  JOIN manual_cleaning.cleaning_workbench_commits AS committed
                    ON committed.organization_id = ancestry.organization_id
                   AND committed.project_id = ancestry.project_id
                   AND committed.region_code = ancestry.region_code
                   AND committed.draft_id = ancestry.descendant_draft_id
                  JOIN manual_cleaning.cleaning_workbench_drafts AS draft
                    ON draft.organization_id = committed.organization_id
                   AND draft.project_id = committed.project_id
                   AND draft.region_code = committed.region_code
                   AND draft.draft_id = committed.draft_id
                  JOIN dataset_registry.dataset_versions AS output_version
                    ON output_version.organization_id = committed.organization_id
                   AND output_version.project_id = committed.project_id
                   AND output_version.region_code = committed.region_code
                   AND output_version.dataset_id = draft.dataset_id
                   AND output_version.version_id = committed.output_version_id
                 WHERE linked.organization_id = %s
                   AND linked.project_id = %s
                   AND linked.region_code = %s
                   AND linked.manual_issue_id = %s
                   AND committed.output_version_id = %s
                   AND committed.status = 'SUCCEEDED'
                   AND output_version.version_status = 'READY'
                 ORDER BY ancestry.lineage_depth ASC, committed.draft_id ASC
                 LIMIT 1
                """,
                (*_scope_key(scope), issue_id, resolution_version_id),
            )
            raw = cursor.fetchone()
            if raw is None:
                return None
            row = _row(cursor, raw)
            return ManualIssueResolutionCandidate(
                scope=scope,
                manual_issue_id=issue_id,
                version_id=str(row["output_version_id"]),
                producer_draft_id=str(row["producer_draft_id"]),
                root_issue_draft_id=str(row["root_draft_id"]),
                lineage_depth=str(row["lineage_depth"]),
            )

