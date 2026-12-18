"""Lifecycle, asset-localization, decode, and persistence helpers for ContinuousEpisodeProcessingService."""

from __future__ import annotations

import json
import logging
import subprocess
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from hc_data_platform.aligned_media.ports import AlignedMediaRepositoryPort
from hc_data_platform.alignment.ports import AlignmentPort
from hc_data_platform.core.errors import ProblemException
from hc_data_platform.core.ingest_timing import dataset_episode_id, episode_stage, timed
from hc_data_platform.core.structured_logging import log_event
from hc_data_platform.lance_catalog.ports import LanceCatalogPort
from hc_data_platform.object_storage.artifacts import ArtifactWorkspace
from hc_data_platform.object_storage.ports import ObjectStoragePort
from hc_data_platform.quality.evidence import QcEvaluation
from hc_data_platform.quality.ports import QualityEvaluationPort
from hc_data_platform.security.audit import canonical_hash
from hc_data_platform.verification.ports import DecoderProbe
from hc_data_platform.workflow.models import (
    ContinuousEpisodeQcActivityOutput,
    ContinuousEpisodeStateActivityInput,
    ContinuousEpisodeStateActivityOutput,
    ContinuousEpisodeWorkflowInput,
)

from ..asset_models import (
    RecordingAssetRole,
)
from ..models import RecordingScope
from ..pipeline.helpers import (
    CatalogFragmentAdapterPort as CatalogFragmentAdapterPort,
)
from ..pipeline.helpers import (
    ContinuousDatasetProjectionPort as ContinuousDatasetProjectionPort,
)
from ..pipeline.helpers import (
    ContinuousEpisodeProcessingError as ContinuousEpisodeProcessingError,
)
from ..pipeline.helpers import (
    ContinuousEpisodeVersionConflict as ContinuousEpisodeVersionConflict,
)
from ..pipeline.helpers import (
    FragmentWriterFactoryPort as FragmentWriterFactoryPort,
)
from ..pipeline.helpers import (
    _assets_for_role,
    matching_recording_report,
)
from ..pipeline.resolver import (
    PostgresContinuousEpisodeManifestDiscovery as PostgresContinuousEpisodeManifestDiscovery,
)
from ..pipeline.resolver import (
    PostgresContinuousEpisodeWorkflowInputResolver as PostgresContinuousEpisodeWorkflowInputResolver,
)
from ..repository import ContinuousRecordingRepository


class _ContinuousProcessingHelpersMixin:
    def __init__(
        self,
        *,
        connection_factory: Callable[[], Any],
        repository: ContinuousRecordingRepository,
        storage: ObjectStoragePort,
        decoder: DecoderProbe,
        quality: QualityEvaluationPort,
        alignment: AlignmentPort,
        fragment_writers: FragmentWriterFactoryPort,
        staging: ArtifactWorkspace,
        staging_ttl: timedelta,
        catalog_fragments: CatalogFragmentAdapterPort,
        catalog: LanceCatalogPort,
        media_repository: AlignedMediaRepositoryPort,
        dataset_projection: ContinuousDatasetProjectionPort,
        ffmpeg_binary: str = "ffmpeg",
        ffprobe_binary: str = "ffprobe",
        process_timeout_seconds: float = 3_600,
        episode_packages: Any = None,
        robot_scenes: Any = None,
    ) -> None:
        self._connection_factory = connection_factory
        self._repository = repository
        self._storage = storage
        self._decoder = decoder
        self._quality = quality
        self._alignment = alignment
        self._fragment_writers = fragment_writers
        self._staging = staging
        self._staging_ttl = staging_ttl
        self._catalog_fragments = catalog_fragments
        self._catalog = catalog
        self._media_repository = media_repository
        self._dataset_projection = dataset_projection
        self._ffmpeg = ffmpeg_binary
        self._ffprobe = ffprobe_binary
        self._timeout = process_timeout_seconds
        self._episode_packages = episode_packages
        self._robot_scenes = robot_scenes


    def update_state(
        self, request: ContinuousEpisodeStateActivityInput
    ) -> ContinuousEpisodeStateActivityOutput:
        scope = RecordingScope(
            organization_id=request.organization_id,
            project_id=request.project_id,
            region_code=request.region_code,
        )
        current = self._repository.get_episode_processing(
            scope, request.recording_id, request.episode_id
        )
        if current is None:
            raise ContinuousEpisodeProcessingError("continuous Episode ledger is missing")
        if (
            request.expected_workflow_id is not None
            and request.expected_workflow_id != current.workflow_id
        ) or (request.expected_workflow_id is None and ":retry:" in (current.workflow_id or "")):
            raise ContinuousEpisodeProcessingError("stale Episode processing attempt")
        updates = {
            "status": request.new_status,
            "qc_report_id": request.qc_report_id or current.qc_report_id,
            "alignment_attempt_id": request.alignment_attempt_id or current.alignment_attempt_id,
            "dataset_id": request.dataset_id,
            "dataset_episode_id": request.dataset_episode_id,
            "dataset_version": request.dataset_version,
            "lance_version": request.lance_version,
            "data_ref": request.data_ref,
            "collection_version_id": request.collection_version_id,
            "annotation_task_id": request.annotation_task_id,
            "aligned_media_camera_count": request.aligned_media_camera_count,
            "failure_code": request.failure_code,
            "failure_stage": request.failure_stage,
            "updated_at": datetime.now(timezone.utc),
        }
        desired = type(current).model_validate({**current.model_dump(), **updates})
        if current.status is request.new_status:
            comparable = desired.model_copy(update={"updated_at": current.updated_at})
            if comparable != current:
                raise ContinuousEpisodeProcessingError(
                    "idempotent Episode state replay disagrees with persisted evidence"
                )
            self._settle_version_reservation(current)
            return ContinuousEpisodeStateActivityOutput(episode=current)
        if current.status is not request.expected_status:
            raise ContinuousEpisodeProcessingError(
                f"Episode state is {current.status.value}, expected {request.expected_status.value}"
            )
        try:
            persisted = self._repository.save_episode_processing(
                desired, expected_status=request.expected_status
            )
        except ProblemException as exc:
            if exc.problem.code != "EPISODE_PROCESSING_STATUS_CONFLICT":
                raise
            persisted = self._repository.get_episode_processing(
                scope, request.recording_id, request.episode_id
            )
            if (
                persisted is None
                or desired.model_copy(update={"updated_at": persisted.updated_at}) != persisted
            ):
                raise
        self._settle_version_reservation(persisted)
        return ContinuousEpisodeStateActivityOutput(episode=persisted)


    def _reuse_recording_quality(self, request):
        if self._episode_packages is None:
            return None
        document = matching_recording_report(request, self._connection_factory)
        if document is None:
            return None
        source = request.projection
        previous = QcEvaluation.model_validate(
            {
                "report": document["quality_report"],
                "evidence": document["rule_evidence"],
            }
        )
        evaluation = self._quality.reuse_evaluation(
            previous,
            rollout_id=source.rollout_id,
            source_sha256=source.source_sha256,
            profile=request.quality_profile,
        )
        if evaluation is None:
            return None
        self._episode_packages.quality_evidence.put(evaluation)
        log_event(logging.getLogger(__name__), logging.INFO, "QUALITY.RECORDING_REPORT_REUSED")
        return {
            **{key: value for key, value in document.items() if key != "scan_fingerprint"},
            "schema_version": "continuous-episode-qc/v1",
            "episode_id": source.episode_id,
            "rollout_id": source.rollout_id,
            "source_sha256": source.source_sha256,
            "quality_report": evaluation.report.model_dump(mode="json"),
            "rule_evidence": evaluation.evidence.model_dump(mode="json"),
        }


    @episode_stage("EPISODE_QC", lambda self, request, **_: dataset_episode_id(request.projection.rollout_id))
    def qc(self, request: ContinuousEpisodeWorkflowInput) -> ContinuousEpisodeQcActivityOutput:
        report_document = self._reuse_recording_quality(request) or self.inspect_quality(request)
        status = report_document["status"]
        report_sha = canonical_hash(report_document)
        report_id = f"crqc_{report_sha[:32]}"
        self._put_qc_report(request, report_id, report_sha, status, report_document)
        return ContinuousEpisodeQcActivityOutput(
            report_id=report_id,
            status=status,
            finding_codes=tuple(report_document["finding_codes"]),
            inspected_video_count=len(
                _assets_for_role(request.assets, RecordingAssetRole.RAW_VIDEO)
            ),
            inspected_sensor_message_count=report_document["sensor_message_count"],
        )


    @contextmanager
    def _localized_assets(
        self,
        request: ContinuousEpisodeWorkflowInput,
        *,
        roles: set[RecordingAssetRole],
        extra_paths: tuple[str, ...] = (),
    ) -> Iterator[dict[str, Path]]:
        selected = tuple(
            item for item in request.assets if item.role in roles or item.relative_path in extra_paths
        )
        with tempfile.TemporaryDirectory(prefix="continuous-episode-") as raw_directory:
            root = Path(raw_directory)
            localized: dict[str, Path] = {}
            from ..derived_cache import DerivedCache

            source = request.projection
            derived = DerivedCache(
                self._storage,
                self._connection_factory,
                (source.organization_id, source.project_id, source.region_code),
                root,
            )
            for asset in selected:
                suffix = Path(urlparse(asset.object_key).path).suffix or ".raw"
                localized[asset.asset_id] = derived.localize(
                    asset.object_key,
                    asset.relative_path,
                    asset.size_bytes,
                    asset.content_sha256,
                    root / f"{asset.asset_id}{suffix}",
                )
            yield localized


    @timed("QC_VIDEO_DECODE")
    def _decode_video_window(self, path: Path, start_ns: int, end_ns: int) -> None:
        if start_ns < 0 or end_ns <= start_ns:
            raise ValueError("video Episode window is invalid")
        subprocess.run(
            [
                self._ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                f"{start_ns / 1_000_000_000:.9f}",
                "-i",
                str(path),
                "-t",
                f"{(end_ns - start_ns) / 1_000_000_000:.9f}",
                "-map",
                "0:v:0",
                "-an",
                "-f",
                "null",
                "-",
            ],
            check=True,
            capture_output=True,
            timeout=self._timeout,
        )


    def _put_qc_report(
        self,
        request: ContinuousEpisodeWorkflowInput,
        report_id: str,
        report_sha: str,
        status: str,
        document: Mapping[str, object],
    ) -> None:
        source = request.projection
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO ingest.recording_episode_qc_reports (
                        organization_id, project_id, region_code, recording_id,
                        episode_id, report_id, report_sha256, status,
                        report_document, created_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s)
                    ON CONFLICT (report_id) DO NOTHING
                    """,
                    (
                        source.organization_id,
                        source.project_id,
                        source.region_code,
                        source.recording_id,
                        source.episode_id,
                        report_id,
                        report_sha,
                        status,
                        json.dumps(document, sort_keys=True, separators=(",", ":")),
                        datetime.now(timezone.utc),
                    ),
                )
                cursor.execute(
                    """
                    SELECT report_sha256, status FROM ingest.recording_episode_qc_reports
                     WHERE report_id = %s
                    """,
                    (report_id,),
                )
                row = cursor.fetchone()
                if row is None or (str(row[0]), str(row[1])) != (report_sha, status):
                    raise ContinuousEpisodeProcessingError("QC report identity collision")
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

