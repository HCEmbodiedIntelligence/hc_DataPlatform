"""Port protocols and dependency container for Temporal workflow activities."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Protocol


from hc_data_platform.aligned_media.models import (
    AlignedMediaArtifactV1,
    AlignedMediaGenerationRequestV1,
    AlignedMediaScopeV1,
    AlignmentStagingArtifactV1,
    EncodedAlignedMediaV1,
)
from hc_data_platform.aligned_media.ports import (
    AlignedMediaArtifactStorePort,
    AlignedMediaRepositoryPort,
)
from hc_data_platform.alignment.models import (
    AlignedFragmentManifestV1,
    AlignmentInputV1,
    TimedSampleV1,
)
from hc_data_platform.alignment.ports import AlignmentPort, FragmentWriterPort
from hc_data_platform.annotation.automation import (
    AutomaticAnnotationRequest,
)
from hc_data_platform.annotation.models import AnnotationTask
from hc_data_platform.dataset_registry.models import DatasetIngestViewerTarget
from hc_data_platform.ingest.manifest import ManifestParserPort
from hc_data_platform.lance_catalog.models import (
    AlignedFragmentManifestV1 as CatalogFragmentManifestV1,
)
from hc_data_platform.lance_catalog.models import DatasetVersionRef, DerivedReadyV1, StepRecord
from hc_data_platform.lance_catalog.ports import LanceCatalogPort
from hc_data_platform.object_storage.artifacts import StagedArtifactStore
from hc_data_platform.publishing.models import (
    ExportFormatKey,
    ExportResultV1,
    PublishDatasetRequestV1,
    PublishedDatasetManifestV1,
)
from hc_data_platform.quality.models import (
    QcReportV1,
    QualityInputV1,
    QualityStreamObservationV1,
)
from hc_data_platform.quality.ports import QualityEvaluationPort
from hc_data_platform.robot_ingest.worker_components import RobotWorkerComponents
from hc_data_platform.verification.models import RawVerificationReportV1
from hc_data_platform.verification.ports import (
    RawVerificationPort,
    ReadableBinaryStream,
)

from .ingest_guard import (
    PostgresIngestCommitGuard,
    PostgresIngestDispatchGuard,
)
from .models import (
    AlignedBundleCommitActivityOutput,
    AlignmentActivityInput,
    CatalogFragmentPayloadV1,
    ContinuousEpisodeAlignmentActivityOutput,
    ContinuousEpisodeQcActivityOutput,
    ContinuousEpisodeStateActivityInput,
    ContinuousEpisodeStateActivityOutput,
    ContinuousEpisodeWorkflowInput,
    FrameSelectionManifestRefV1,
    IngestProjectionSourceV1,
    WorkflowJobPersistenceActivityInput,
)

class FragmentWriterFactoryPort(Protocol):
    def create(self, request: AlignmentActivityInput) -> FragmentWriterPort: ...


class LocalIngestProjectionSessionPort(Protocol):
    quality_data: QualityInputV1
    alignment_data: AlignmentInputV1

    def open_reader(self) -> ReadableBinaryStream: ...

    def quality_observations(self) -> Iterable[QualityStreamObservationV1]: ...

    def alignment_samples(self) -> Iterable[tuple[str, TimedSampleV1]]: ...

    def frame_selection(self) -> FrameSelectionManifestRefV1: ...


class IngestProjectionPort(Protocol):
    """Reload bounded raw observations inside an activity, outside workflow history."""

    def materialize(self, source: IngestProjectionSourceV1) -> IngestProjectionSourceV1: ...

    def cleanup(self, source: IngestProjectionSourceV1) -> None: ...

    def open_local_session(
        self, source: IngestProjectionSourceV1
    ) -> AbstractContextManager[LocalIngestProjectionSessionPort]: ...

    def project_alignment_metadata(self, source: IngestProjectionSourceV1) -> AlignmentInputV1: ...

    def project_quality(self, source: IngestProjectionSourceV1) -> QualityInputV1: ...

    def project_quality_stream(
        self, source: IngestProjectionSourceV1
    ) -> tuple[QualityInputV1, Iterable[QualityStreamObservationV1]]: ...

    def project_alignment(self, source: IngestProjectionSourceV1) -> AlignmentInputV1: ...

    def project_alignment_stream(
        self, source: IngestProjectionSourceV1
    ) -> tuple[
        AlignmentInputV1,
        Iterable[tuple[str, TimedSampleV1]],
    ]: ...


class DatasetIngestProjectionPort(Protocol):
    """Publish safe P05/P06 facts only after the immutable Lance commit exists."""

    def project(
        self,
        *,
        source: IngestProjectionSourceV1,
        alignment: AlignmentInputV1,
        schema_snapshot_id: str,
        frequency_hz: float,
        version: DatasetVersionRef,
        ready: DerivedReadyV1,
        media_artifacts: Sequence[AlignedMediaArtifactV1],
    ) -> DatasetIngestViewerTarget: ...


class CatalogFragmentAdapterPort(Protocol):
    """Translate staged alignment metadata without reimplementing alignment."""

    def prepare(
        self,
        request: AlignmentActivityInput,
        manifest: AlignedFragmentManifestV1,
    ) -> CatalogFragmentPayloadV1: ...

    def prepare_streaming(
        self,
        request: AlignmentActivityInput,
        manifest: AlignedFragmentManifestV1,
        media_artifacts: Sequence[AlignedMediaArtifactV1] = (),
    ) -> tuple[CatalogFragmentManifestV1, Sequence[StepRecord]]: ...

    def read_steps(
        self,
        manifest: AlignedFragmentManifestV1,
        media_artifacts: Sequence[AlignedMediaArtifactV1] = (),
    ) -> Sequence[StepRecord]: ...


class AlignedMediaGenerationPort(Protocol):
    def prepare(
        self,
        scope: AlignedMediaScopeV1,
        request: AlignedMediaGenerationRequestV1,
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> AbstractContextManager[EncodedAlignedMediaV1]: ...

    def generate(
        self,
        scope: AlignedMediaScopeV1,
        request: AlignedMediaGenerationRequestV1,
        *,
        cancelled: Callable[[], bool] | None = None,
        prepared: EncodedAlignedMediaV1 | None = None,
    ) -> AlignedMediaArtifactV1: ...


class DatasetPublishingPort(Protocol):
    def publish(self, request: PublishDatasetRequestV1) -> PublishedDatasetManifestV1: ...


class DatasetExportPort(Protocol):
    def preflight(
        self,
        manifest: PublishedDatasetManifestV1,
        *,
        format: ExportFormatKey,
        implementation_version: str | None = None,
    ) -> int: ...

    def export(
        self,
        manifest: PublishedDatasetManifestV1,
        *,
        format: ExportFormatKey,
        implementation_version: str | None = None,
        attempt_id: str,
    ) -> ExportResultV1: ...

    def verify_artifact(self, result: ExportResultV1) -> None: ...


class CatalogReconciliationPort(Protocol):
    def reconcile(
        self,
        dataset_id: str,
        *,
        project_id: str | None = None,
    ) -> tuple[DatasetVersionRef, ...]: ...


class PublicationReconciliationPort(Protocol):
    """Finish registration of already-generated immutable publication assets."""

    def reconcile(self, request: PublishDatasetRequestV1) -> PublishedDatasetManifestV1: ...


class VerificationReportPersistencePort(Protocol):
    def put_report(
        self, *, project_id: str, region_code: str, report: RawVerificationReportV1
    ) -> None: ...


class QualityReportPersistencePort(Protocol):
    def put_report(self, *, project_id: str, region_code: str, report: QcReportV1) -> None: ...


class AlignmentManifestPersistencePort(Protocol):
    def put_ready_manifest(
        self,
        *,
        project_id: str,
        region_code: str,
        manifest: AlignedFragmentManifestV1,
    ) -> None: ...


class AutomaticAnnotationTaskPort(Protocol):
    def ensure_task(self, request: AutomaticAnnotationRequest) -> AnnotationTask: ...


class WorkflowJobPersistencePort(Protocol):
    """Persist the latest workflow-owned job state for read-side projections."""

    def put_job(self, request: WorkflowJobPersistenceActivityInput) -> None: ...


class ContinuousEpisodeProcessingPort(Protocol):
    """Worker-only implementation for finalized continuous recording Episodes."""

    def update_state(
        self, request: ContinuousEpisodeStateActivityInput
    ) -> ContinuousEpisodeStateActivityOutput: ...

    def qc(self, request: ContinuousEpisodeWorkflowInput) -> ContinuousEpisodeQcActivityOutput: ...

    def align(
        self, request: ContinuousEpisodeWorkflowInput
    ) -> ContinuousEpisodeAlignmentActivityOutput: ...

    def commit_bundle(
        self,
        *,
        workflow_input: ContinuousEpisodeWorkflowInput,
        alignment: AlignmentActivityInput,
        staged_manifest: Any,
        alignment_staging: AlignmentStagingArtifactV1,
        expected_dataset_version: int,
        expected_camera_ids: Sequence[str],
        media_artifacts: Sequence[AlignedMediaArtifactV1],
    ) -> AlignedBundleCommitActivityOutput: ...


@dataclass(frozen=True, slots=True)
class ActivityDependencies:
    manifest_parser: ManifestParserPort | None = None
    verifier: RawVerificationPort | None = None
    quality: QualityEvaluationPort | None = None
    alignment: AlignmentPort | None = None
    ingest_projection: IngestProjectionPort | None = None
    dataset_ingest_projection: DatasetIngestProjectionPort | None = None
    fragment_writers: FragmentWriterFactoryPort | None = None
    alignment_staging: StagedArtifactStore | None = None
    alignment_staging_ttl: timedelta = timedelta(hours=24)
    ingest_dispatch_guard: PostgresIngestDispatchGuard | None = None
    ingest_commit_guard: PostgresIngestCommitGuard | None = None
    catalog_fragments: CatalogFragmentAdapterPort | None = None
    catalog: LanceCatalogPort | None = None
    aligned_media: AlignedMediaGenerationPort | None = None
    aligned_media_repository: AlignedMediaRepositoryPort | None = None
    aligned_media_store: AlignedMediaArtifactStorePort | None = None
    publisher: DatasetPublishingPort | None = None
    exporter: DatasetExportPort | None = None
    catalog_reconciler: CatalogReconciliationPort | None = None
    publication_reconciler: PublicationReconciliationPort | None = None
    verification_reports: VerificationReportPersistencePort | None = None
    quality_reports: QualityReportPersistencePort | None = None
    alignment_manifests: AlignmentManifestPersistencePort | None = None
    annotation_tasks: AutomaticAnnotationTaskPort | None = None
    workflow_jobs: WorkflowJobPersistencePort | None = None
    continuous_episode_processing: ContinuousEpisodeProcessingPort | None = None
    recording_quality: Any | None = None
    robot_worker: RobotWorkerComponents | None = None
    lerobot_pipeline: Any | None = None
    oss_uploads: Any | None = None
    episode_packages: Any | None = None
    robot_scenes: Any | None = None


class WorkflowPortNotConfigured(RuntimeError):
    code = "WORKFLOW_PORT_NOT_CONFIGURED"


