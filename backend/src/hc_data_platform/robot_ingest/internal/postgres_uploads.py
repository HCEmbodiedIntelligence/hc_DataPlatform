"""Upload, episode-result, and raw-source commit mixin for PostgresRobotIngestRepository."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import datetime
from typing import Any, cast

from ..models import (
    RobotIngestAttempt,
    RobotIngestEpisodeResult,
    RobotIngestUpload,
    UploadState,
)
from .repository_contracts import (
    DbApiConnection,
    DbApiCursor,
    RobotIngestConflict,
    _document,
    _json,
    _require_writable_upload,
    _row,
)


class _PostgresRobotIngestUploadsMixin:
    def _db(self, *, bootstrap: bool = False) -> AbstractContextManager[tuple[DbApiConnection, DbApiCursor]]:
        raise NotImplementedError

    def _one(self, query: str, params: tuple[Any, ...], *, bootstrap: bool = False) -> dict[str, object] | None:
        raise NotImplementedError

    def create_upload(self, upload: RobotIngestUpload) -> RobotIngestUpload:
        with self._db() as (connection, cursor):
            from hc_data_platform.capture_schemes.transactions import bind_upload

            upload = upload.model_copy(
                update={"processing_config_snapshot": bind_upload(connection, upload)}
            )
            cursor.execute(
                """INSERT INTO ingest.robot_ingest_uploads (
                       organization_id, project_id, region_code, upload_id, ingest_identity_id,
                       authenticated_robot_id, request_robot_id, credential_id,
                       credential_version, collection_task_id, collection_job_id, dataset_id,
                       client_upload_id, source_format, capture_mode, state, manifest_fingerprint,
                       upload_document, created_at, updated_at
                   ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                             %s, %s, %s, %s::jsonb, %s, %s)
                   ON CONFLICT DO NOTHING RETURNING upload_id""",
                (
                    upload.target.organization_id,
                    upload.target.project_id,
                    upload.target.region_code,
                    upload.upload_id,
                    upload.ingest_identity_id,
                    upload.authenticated_robot_id,
                    upload.request_robot_id,
                    upload.credential_id,
                    upload.credential_version,
                    upload.target.collection_task_id,
                    upload.collection_job_id,
                    upload.target.dataset_id,
                    upload.client_upload_id,
                    upload.source_format,
                    upload.capture_mode.value,
                    upload.state.value,
                    upload.manifest_fingerprint,
                    _document(upload),
                    upload.created_at,
                    upload.updated_at,
                ),
            )
            if cursor.fetchone() is None:
                raise RobotIngestConflict("upload already exists")
            for asset in upload.assets:
                cursor.execute(
                    """INSERT INTO ingest.robot_ingest_assets (
                           organization_id, project_id, region_code, upload_id, asset_id,
                           object_key, multipart_upload_id, state, asset_document, created_at,
                           updated_at
                       ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s)""",
                    (
                        upload.target.organization_id,
                        upload.target.project_id,
                        upload.target.region_code,
                        upload.upload_id,
                        asset.asset_id,
                        asset.object_key,
                        asset.multipart_upload_id,
                        asset.state.value,
                        _document(asset),
                        upload.created_at,
                        upload.updated_at,
                    ),
                )
            for camera in upload.cameras:
                cursor.execute(
                    """INSERT INTO ingest.robot_ingest_camera_metrics (
                           organization_id, project_id, region_code, upload_id, camera_id,
                           declared_metrics, verification_metrics, created_at, updated_at
                       ) VALUES (%s, %s, %s, %s, %s, %s::jsonb, '{}'::jsonb, %s, %s)""",
                    (
                        upload.target.organization_id,
                        upload.target.project_id,
                        upload.target.region_code,
                        upload.upload_id,
                        camera.camera_id,
                        _document(camera),
                        upload.created_at,
                        upload.updated_at,
                    ),
                )
            connection.commit()
            return upload

    def save_upload(self, upload: RobotIngestUpload) -> RobotIngestUpload:
        with self._db() as (connection, cursor):
            cursor.execute(
                """SELECT state FROM ingest.robot_ingest_uploads
                WHERE organization_id=%s AND project_id=%s AND region_code=%s
                  AND upload_id=%s FOR UPDATE""",
                (
                    upload.target.organization_id,
                    upload.target.project_id,
                    upload.target.region_code,
                    upload.upload_id,
                ),
            )
            current = cursor.fetchone()
            if current is None:
                raise KeyError(upload.upload_id)
            _require_writable_upload(UploadState(_row(cursor, current)["state"]), upload.state)
            cursor.execute(
                """UPDATE ingest.robot_ingest_uploads
                      SET state = %s, upload_document = %s::jsonb, updated_at = %s,
                          committed_at = %s, raw_source_id = %s
                    WHERE organization_id = %s AND project_id = %s AND region_code = %s
                      AND upload_id = %s""",
                (
                    upload.state.value,
                    _document(upload),
                    upload.updated_at,
                    upload.committed_at,
                    upload.raw_source_id,
                    upload.target.organization_id,
                    upload.target.project_id,
                    upload.target.region_code,
                    upload.upload_id,
                ),
            )
            for asset in upload.assets:
                cursor.execute(
                    """UPDATE ingest.robot_ingest_assets
                          SET state = %s, asset_document = %s::jsonb, updated_at = %s
                        WHERE organization_id = %s AND project_id = %s AND region_code = %s
                          AND upload_id = %s AND asset_id = %s""",
                    (
                        asset.state.value,
                        _document(asset),
                        upload.updated_at,
                        upload.target.organization_id,
                        upload.target.project_id,
                        upload.target.region_code,
                        upload.upload_id,
                        asset.asset_id,
                    ),
                )
            for metric in upload.camera_verification:
                cursor.execute(
                    """UPDATE ingest.robot_ingest_camera_metrics
                          SET verification_metrics = %s::jsonb, updated_at = %s
                        WHERE organization_id = %s AND project_id = %s AND region_code = %s
                          AND upload_id = %s AND camera_id = %s""",
                    (
                        _document(metric),
                        upload.updated_at,
                        upload.target.organization_id,
                        upload.target.project_id,
                        upload.target.region_code,
                        upload.upload_id,
                        metric.camera_id,
                    ),
                )
            if upload.raw_source_id is not None:
                cursor.execute(
                    """UPDATE ingest.raw_sources
                          SET declared_episode_count = %s, verified_episode_count = %s,
                              derived_episode_count = %s, verified_frame_count = %s,
                              verified_sample_count = %s,
                              qc_pass_episode_count = %s, qc_risk_episode_count = %s,
                              qc_reject_episode_count = %s, processing_status = %s,
                              quality_status = %s,
                              updated_at = %s
                        WHERE organization_id = %s AND project_id = %s AND region_code = %s
                          AND raw_source_id = %s""",
                    (
                        upload.declared_episode_count,
                        upload.verified_episode_count,
                        upload.derived_episode_count,
                        upload.verified_frame_count,
                        upload.verified_sample_count,
                        upload.qc_pass_episode_count,
                        upload.qc_risk_episode_count,
                        upload.qc_reject_episode_count,
                        upload.processing_status.value,
                        upload.quality_status.value,
                        upload.updated_at,
                        upload.target.organization_id,
                        upload.target.project_id,
                        upload.target.region_code,
                        upload.raw_source_id,
                    ),
                )
                cursor.execute(
                    """UPDATE ingest.raw_ingest_jobs
                          SET status = CASE %s
                                  WHEN 'READY' THEN 'SUCCEEDED'
                                  WHEN 'PARTIALLY_FAILED' THEN 'PARTIALLY_FAILED'
                                  WHEN 'FAILED' THEN 'FAILED'
                                  WHEN 'PENDING' THEN 'PENDING'
                                  ELSE 'RUNNING'
                              END,
                              updated_at = %s
                        WHERE organization_id = %s AND project_id = %s AND region_code = %s
                          AND raw_source_id = %s""",
                    (
                        upload.processing_status.value,
                        upload.updated_at,
                        upload.target.organization_id,
                        upload.target.project_id,
                        upload.target.region_code,
                        upload.raw_source_id,
                    ),
                )
            connection.commit()
            return upload

    def cancel_upload_locked(
        self,
        scope: tuple[str, str, str],
        upload_id: str,
        cancel: Callable[[RobotIngestUpload], RobotIngestUpload],
    ) -> RobotIngestUpload | None:
        with self._db() as (connection, cursor):
            cursor.execute(
                """SELECT upload_document FROM ingest.robot_ingest_uploads
                WHERE organization_id=%s AND project_id=%s AND region_code=%s
                  AND upload_id=%s FOR UPDATE""",
                (*scope, upload_id),
            )
            row = cursor.fetchone()
            if row is None:
                connection.commit()
                return None
            current = RobotIngestUpload.model_validate(_json(_row(cursor, row)["upload_document"]))
            # Hold the same row lock as commit/save while cancelling storage parts.
            # A concurrent commit can never publish Raw after cancellation succeeds.
            updated = cancel(current)
            cursor.execute(
                """UPDATE ingest.robot_ingest_uploads
                SET state=%s,upload_document=%s::jsonb,updated_at=%s
                WHERE organization_id=%s AND project_id=%s AND region_code=%s AND upload_id=%s""",
                (updated.state.value, _document(updated), updated.updated_at, *scope, upload_id),
            )
            for asset in updated.assets:
                cursor.execute(
                    """UPDATE ingest.robot_ingest_assets SET state=%s,asset_document=%s::jsonb,
                    updated_at=%s WHERE organization_id=%s AND project_id=%s AND region_code=%s
                    AND upload_id=%s AND asset_id=%s""",
                    (
                        asset.state.value,
                        _document(asset),
                        updated.updated_at,
                        *scope,
                        upload_id,
                        asset.asset_id,
                    ),
                )
            connection.commit()
            return updated

    def save_episode_results(
        self,
        *,
        upload: RobotIngestUpload,
        items: tuple[RobotIngestEpisodeResult, ...],
    ) -> tuple[RobotIngestEpisodeResult, ...]:
        if upload.raw_source_id is None:
            raise ValueError("Episode results require a committed Raw source")
        with self._db() as (connection, cursor):
            cursor.execute(
                """SELECT episode_id, source_episode_index
                     FROM ingest.raw_source_episodes
                    WHERE organization_id = %s AND project_id = %s AND region_code = %s
                      AND raw_source_id = %s""",
                (
                    upload.target.organization_id,
                    upload.target.project_id,
                    upload.target.region_code,
                    upload.raw_source_id,
                ),
            )
            existing_identity = {
                str(values["episode_id"]): int(cast(int, values["source_episode_index"]))
                for values in (_row(cursor, raw) for raw in cursor.fetchall())
            }
            incoming_identity = {item.episode_id: item.source_episode_index for item in items}
            if existing_identity and existing_identity != incoming_identity:
                raise RobotIngestConflict("Episode identity set is immutable")
            for item in items:
                cursor.execute(
                    """INSERT INTO ingest.raw_source_episodes (
                           organization_id, project_id, region_code, raw_source_id,
                           episode_id, source_episode_index, status, frame_count,
                           dataset_version, lance_version, sample_count, quality_status,
                           qc_report_id, created_at, updated_at, data_ref
                       ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                                 %s, %s, %s, %s::jsonb)
                       ON CONFLICT (
                           organization_id, project_id, region_code, raw_source_id, episode_id
                       ) DO UPDATE SET
                           status = EXCLUDED.status,
                           frame_count = EXCLUDED.frame_count,
                           dataset_version = EXCLUDED.dataset_version,
                           lance_version = EXCLUDED.lance_version,
                           sample_count = EXCLUDED.sample_count,
                           quality_status = EXCLUDED.quality_status,
                           qc_report_id = EXCLUDED.qc_report_id,
                           updated_at = EXCLUDED.updated_at,
                           data_ref = EXCLUDED.data_ref""",
                    (
                        upload.target.organization_id,
                        upload.target.project_id,
                        upload.target.region_code,
                        upload.raw_source_id,
                        item.episode_id,
                        item.source_episode_index,
                        item.status,
                        item.frame_count,
                        item.dataset_version,
                        item.lance_version,
                        item.sample_count,
                        item.quality_status.value,
                        item.qc_report_id,
                        item.created_at,
                        item.updated_at,
                        item.data_ref.model_dump_json() if item.data_ref is not None else None,
                    ),
                )
            connection.commit()
            return items

    def list_episode_results(
        self,
        *,
        organization_id: str,
        project_id: str,
        region_code: str,
        upload_id: str,
    ) -> tuple[RobotIngestEpisodeResult, ...]:
        with self._db() as (_, cursor):
            cursor.execute(
                """SELECT episode_id, source_episode_index, episode.status,
                          frame_count, sample_count, dataset_version, lance_version,
                          quality_status, qc_report_id,
                          episode.created_at, episode.updated_at, episode.data_ref
                     FROM ingest.robot_ingest_uploads upload
                     JOIN ingest.raw_source_episodes episode
                       ON episode.organization_id = upload.organization_id
                      AND episode.project_id = upload.project_id
                      AND episode.region_code = upload.region_code
                      AND episode.raw_source_id = upload.raw_source_id
                    WHERE upload.organization_id = %s AND upload.project_id = %s
                      AND upload.region_code = %s AND upload.upload_id = %s
                      AND episode.status <> 'DISCARDED'
                    ORDER BY source_episode_index, episode_id""",
                (organization_id, project_id, region_code, upload_id),
            )
            return tuple(
                RobotIngestEpisodeResult.model_validate(_row(cursor, raw))
                for raw in cursor.fetchall()
            )

    def commit_raw_source(
        self,
        *,
        upload: RobotIngestUpload,
        raw_source_id: str,
        manifest_key: str,
        storage_prefix: str,
        content_hash: str,
        adapter_name: str,
        processing_status: str,
        now: datetime,
    ) -> RobotIngestUpload:
        current = self.get_upload(
            upload.target.organization_id,
            upload.upload_id,
            upload.ingest_identity_id,
        )
        if current is not None and current.state is UploadState.COMMITTED:
            return current
        committed = upload.model_copy(
            update={
                "raw_source_id": raw_source_id,
                "state": UploadState.COMMITTED,
                "committed_at": now,
                "updated_at": now,
            }
        )
        with self._db() as (connection, cursor):
            # Serialize competing commits with processing/retry projection writes.
            cursor.execute(
                """SELECT upload_document FROM ingest.robot_ingest_uploads
                WHERE organization_id=%s AND upload_id=%s FOR UPDATE""",
                (upload.target.organization_id, upload.upload_id),
            )
            locked = cursor.fetchone()
            if locked is not None:
                latest = RobotIngestUpload.model_validate(
                    _json(_row(cursor, locked)["upload_document"])
                )
                if latest.state is UploadState.COMMITTED:
                    connection.commit()
                    return latest
                _require_writable_upload(latest.state, UploadState.COMMITTED)
            cursor.execute(
                """INSERT INTO ingest.raw_sources (
                       organization_id, project_id, region_code, raw_source_id, upload_id,
                       dataset_id, collection_task_id, robot_id, source_format,
                       source_format_version, manifest_key, storage_prefix, content_hash,
                       file_count, total_bytes, raw_status, processing_status, created_at,
                       committed_at, updated_at, authenticated_robot_id, request_robot_id,
                       ingest_identity_id, credential_id, credential_version, capture_mode,
                       client_upload_id, upload_batch_count, raw_capture_count,
                       declared_episode_count, verified_episode_count, derived_episode_count,
                       verified_frame_count, verified_sample_count, qc_pass_episode_count,
                       qc_risk_episode_count, qc_reject_episode_count, quality_status
                   ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                             %s, 'COMMITTED', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                             %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (organization_id, project_id, region_code, raw_source_id)
                   DO NOTHING""",
                (
                    upload.target.organization_id,
                    upload.target.project_id,
                    upload.target.region_code,
                    raw_source_id,
                    upload.upload_id,
                    upload.target.dataset_id,
                    upload.target.collection_task_id,
                    upload.authenticated_robot_id,
                    upload.source_format,
                    upload.source_format_version,
                    manifest_key,
                    storage_prefix,
                    content_hash,
                    len(upload.assets),
                    upload.total_bytes,
                    processing_status,
                    upload.created_at,
                    now,
                    now,
                    upload.authenticated_robot_id,
                    upload.request_robot_id,
                    upload.ingest_identity_id,
                    upload.credential_id,
                    upload.credential_version,
                    upload.capture_mode.value,
                    upload.client_upload_id,
                    upload.upload_batch_count,
                    upload.raw_capture_count,
                    upload.declared_episode_count,
                    upload.verified_episode_count,
                    upload.derived_episode_count,
                    upload.verified_frame_count,
                    upload.verified_sample_count,
                    upload.qc_pass_episode_count,
                    upload.qc_risk_episode_count,
                    upload.qc_reject_episode_count,
                    upload.quality_status.value,
                ),
            )
            cursor.execute(
                """INSERT INTO ingest.raw_ingest_jobs (
                       organization_id, project_id, region_code, job_id, raw_source_id,
                       job_type, adapter_name, status, created_at, updated_at
                   ) VALUES (%s, %s, %s, %s, %s, %s, %s, 'PENDING', %s, %s)
                   ON CONFLICT (organization_id, project_id, region_code, raw_source_id)
                   DO NOTHING""",
                (
                    upload.target.organization_id,
                    upload.target.project_id,
                    upload.target.region_code,
                    f"job-{raw_source_id}",
                    raw_source_id,
                    "CONTINUOUS_RECORDING_DISCOVERY"
                    if upload.capture_mode.value == "CONTINUOUS"
                    else (
                        "LEROBOT_IMPORT"
                        if upload.source_format == "LEROBOT_V3"
                        else "DIRECT_EPISODE_INGEST"
                    ),
                    adapter_name,
                    now,
                    now,
                ),
            )
            cursor.execute(
                """UPDATE ingest.robot_ingest_uploads
                      SET state = 'COMMITTED', raw_source_id = %s, upload_document = %s::jsonb,
                          committed_at = %s, updated_at = %s
                    WHERE upload_id = %s""",
                (raw_source_id, _document(committed), now, now, upload.upload_id),
            )
            cursor.execute(
                """UPDATE ingest.robot_ingest_identities
                      SET last_upload_at = %s, updated_at = %s,
                          identity_document = jsonb_set(
                              jsonb_set(identity_document, '{last_upload_at}', to_jsonb(%s::text)),
                              '{updated_at}', to_jsonb(%s::text)
                          )
                    WHERE organization_id = %s AND ingest_identity_id = %s""",
                (
                    now,
                    now,
                    now.isoformat(),
                    now.isoformat(),
                    upload.target.organization_id,
                    upload.ingest_identity_id,
                ),
            )
            from ..processing_dispatch import enqueue

            enqueue(cursor, committed)
            cursor.execute(
                """SELECT upload_document FROM ingest.robot_ingest_uploads
                WHERE organization_id=%s AND upload_id=%s""",
                (committed.target.organization_id, committed.upload_id),
            )
            committed = RobotIngestUpload.model_validate(
                _json(_row(cursor, cursor.fetchone())["upload_document"])
            )
            connection.commit()
            return committed

    def append_attempt(self, attempt: RobotIngestAttempt) -> None:
        # Authentication and identity failures occur before a trusted project scope
        # exists. The narrow SECURITY DEFINER function accepts only the bounded audit
        # document. Read policies expose unscoped identity/auth failures only inside
        # the authenticated organization and project-bound facts only in their exact scope.
        connection = self._bootstrap()
        cursor = connection.cursor()
        try:
            cursor.execute(
                "SELECT ingest.record_robot_ingest_attempt(%s::jsonb)",
                (_document(attempt),),
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
            connection.close()
