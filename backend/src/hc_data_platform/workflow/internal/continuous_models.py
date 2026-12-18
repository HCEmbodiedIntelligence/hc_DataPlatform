"""Continuous-episode and automatic-annotation workflow contracts."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

from hc_data_platform.aligned_media.models import (
    AlignedMediaArtifactV1,
    AlignmentStagingArtifactV1,
)
from hc_data_platform.alignment.models import (
    AlignedFragmentManifestV1 as StagedFragmentManifestV1,
)
from hc_data_platform.alignment.models import AlignmentProfileV1
from hc_data_platform.annotation.models import (
    AnnotationTaskKind,
    AutoAnnotationSamplingReference,
)
from hc_data_platform.continuous_recordings.asset_models import (
    EpisodeProcessing,
    EpisodeProcessingStatus,
    RecordingAssetRole,
    RecordingConfigurationV1,
)
from hc_data_platform.episode_store.models import DataVersionRef
from hc_data_platform.episode_store.recording_plan import RecordingEpisodePlan
from hc_data_platform.quality.models import QualityProfileV1

from .base_models import AlignmentActivityInput


class ContinuousEpisodeAssetV1(BaseModel):
    """Immutable raw object receipt carried in the internal Temporal input."""

    model_config = ConfigDict(frozen=True)

    asset_id: str = Field(min_length=1)
    relative_path: str | None = None
    role: RecordingAssetRole
    camera_id: str | None = Field(default=None, min_length=1)
    modality_key: str | None = Field(default=None, min_length=1, max_length=512)
    media_type: str = Field(min_length=1, max_length=255)
    object_key: str = Field(min_length=1, max_length=2048)
    size_bytes: int = Field(ge=1)
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")



class ContinuousEpisodeProjectionSourceV1(BaseModel):
    """Product projection facts for one soft-sliced recording Episode."""

    model_config = ConfigDict(frozen=True)

    organization_id: str = Field(min_length=1)
    project_id: str = Field(min_length=1)
    region_code: str = Field(min_length=1)
    recording_id: str = Field(min_length=1)
    recording_upload_id: str = Field(min_length=1)
    episode_id: str = Field(min_length=1)
    rollout_id: str = Field(min_length=1)
    data_package_id: str = Field(min_length=1)
    collection_task_id: str = Field(min_length=1)
    robot_id: str = Field(min_length=1)
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    manifest_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_size_bytes: int = Field(ge=1)
    started_at: datetime
    ended_at: datetime
    camera_modality_keys: tuple[str, ...] = Field(max_length=128)



class ContinuousEpisodeWorkflowInput(BaseModel):
    model_config = ConfigDict(frozen=True)

    projection: ContinuousEpisodeProjectionSourceV1
    dataset_id: str = Field(min_length=1)
    schema_snapshot_id: str = Field(min_length=1)
    recording_config: RecordingConfigurationV1
    resume_data_version_id: str | None = Field(default=None, pattern=r"^dv_[0-9a-f]{64}$")
    capture_snapshot: dict[str, Any] | None = None
    capture_validation: dict[str, Any] | None = None
    task_labels: tuple[str, ...] | None = Field(default=None, max_length=100)

    @model_serializer(mode="wrap")
    def serialize_capture(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        document: dict[str, Any] = handler(self)
        for key in ("capture_snapshot", "capture_validation", "task_labels", "resume_data_version_id"):
            if document.get(key) is None:
                document.pop(key, None)
        return document

    assets: tuple[ContinuousEpisodeAssetV1, ...] = Field(min_length=2, max_length=4096)
    quality_profile: QualityProfileV1
    alignment_profile: AlignmentProfileV1
    start_offset_ns: int = Field(ge=0)
    end_offset_ns: int = Field(gt=0)
    expected_dataset_version: int | None = Field(default=None, ge=1)
    storage_format: Literal["lance", "lerobot_v3"] = "lance"
    media_task_queue: str = Field(default="hc-media-pipeline", min_length=1, max_length=255)

    @model_validator(mode="after")
    def validate_lineage(self) -> ContinuousEpisodeWorkflowInput:
        projection = self.projection
        if self.resume_data_version_id and self.storage_format != "lerobot_v3":
            raise ValueError("only an Episode package can resume dataset registration")
        if (self.storage_format == "lance") != (self.expected_dataset_version is not None):
            raise ValueError("only historical continuous workflows reserve a Lance version")
        if self.storage_format == "lerobot_v3" and (
            any(item.relative_path is None for item in self.assets)
            or len({item.relative_path for item in self.assets}) != len(self.assets)
        ):
            raise ValueError("recording package requires the complete named asset inventory")
        if self.end_offset_ns <= self.start_offset_ns:
            raise ValueError("continuous Episode requires a non-empty source window")
        camera_assets = [item for item in self.assets if item.role is RecordingAssetRole.RAW_VIDEO]
        sensor_assets = [
            item for item in self.assets if item.role is RecordingAssetRole.SENSOR_DATA
        ]
        config_assets = [
            item for item in self.assets if item.role is RecordingAssetRole.RECORDING_CONFIG
        ]
        configured = {
            camera.camera_id: camera.modality_key for camera in self.recording_config.cameras
        }
        observed = {item.camera_id: item.modality_key for item in camera_assets}
        if observed != configured:
            raise ValueError("continuous Episode video assets do not match recording config")
        if not sensor_assets or len(config_assets) != 1:
            raise ValueError("continuous Episode requires sensor and config assets")
        if set(projection.camera_modality_keys) != set(configured.values()):
            raise ValueError("projection camera keys do not match recording config")
        from hc_data_platform.capture_schemes.schema import recording_modalities
        expected_modalities = recording_modalities(
            self.recording_config, self.capture_snapshot, (self.capture_validation or {}).get("training_alignment")
        )
        if self.quality_profile.required_topics != expected_modalities:
            raise ValueError("quality profile must exactly match configured Episode modalities")
        if self.alignment_profile.required_modalities != expected_modalities:
            raise ValueError("alignment profile must exactly match configured Episode modalities")
        expected_fps = self.quality_profile.default_timing.target_frequency_hz
        if self.alignment_profile.frequency_hz != expected_fps:
            raise ValueError("continuous Episode alignment differs from its frozen frequency")
        return self



class ContinuousEpisodeStateActivityInput(BaseModel):
    model_config = ConfigDict(frozen=True)

    organization_id: str = Field(min_length=1)
    project_id: str = Field(min_length=1)
    region_code: str = Field(min_length=1)
    recording_id: str = Field(min_length=1)
    episode_id: str = Field(min_length=1)
    expected_workflow_id: str | None = None
    expected_status: EpisodeProcessingStatus
    new_status: EpisodeProcessingStatus
    qc_report_id: str | None = Field(default=None, min_length=1, max_length=256)
    alignment_attempt_id: str | None = Field(default=None, min_length=1, max_length=256)
    dataset_id: str | None = Field(default=None, min_length=1, max_length=128)
    dataset_episode_id: str | None = Field(default=None, min_length=1, max_length=128)
    dataset_version: int | None = Field(default=None, ge=1)
    lance_version: int | None = Field(default=None, ge=1)
    data_ref: DataVersionRef | None = None
    collection_version_id: str | None = Field(default=None, min_length=1, max_length=256)
    annotation_task_id: str | None = Field(default=None, min_length=1, max_length=128)
    aligned_media_camera_count: int | None = Field(default=None, ge=0, le=128)
    failure_code: str | None = Field(default=None, pattern=r"^[A-Z0-9_]+$")
    failure_stage: str | None = Field(default=None, min_length=1, max_length=128)



class ContinuousEpisodeStateActivityOutput(BaseModel):
    model_config = ConfigDict(frozen=True)

    episode: EpisodeProcessing



class ContinuousEpisodeQcActivityOutput(BaseModel):
    model_config = ConfigDict(frozen=True)

    report_id: str = Field(min_length=1, max_length=256)
    status: Literal["PASS", "REJECT"]
    finding_codes: tuple[str, ...] = ()
    inspected_video_count: int = Field(ge=0, le=128)
    inspected_sensor_message_count: int = Field(ge=0)



class ContinuousEpisodeAlignmentActivityOutput(BaseModel):
    model_config = ConfigDict(frozen=True)

    alignment: AlignmentActivityInput
    staged_manifest: StagedFragmentManifestV1
    alignment_staging: AlignmentStagingArtifactV1
    expected_dataset_version: int | None = Field(default=None, ge=1)
    package_plan: RecordingEpisodePlan | None = None



class ContinuousEpisodeBundleCommitActivityInput(BaseModel):
    model_config = ConfigDict(frozen=True)

    workflow_input: ContinuousEpisodeWorkflowInput
    alignment: AlignmentActivityInput
    staged_manifest: StagedFragmentManifestV1
    alignment_staging: AlignmentStagingArtifactV1
    expected_dataset_version: int | None = Field(default=None, ge=1)
    package_plan: RecordingEpisodePlan | None = None
    expected_camera_ids: tuple[str, ...] = Field(max_length=128)
    media_artifacts: tuple[AlignedMediaArtifactV1, ...] = Field(default=(), max_length=128)

    @model_validator(mode="after")
    def continuous_storage_commit(self):
        if self.package_plan is None:
            if self.expected_dataset_version is None or not self.media_artifacts:
                raise ValueError("historical continuous commit requires version and media receipts")
        else:
            if self.expected_dataset_version is not None or self.media_artifacts:
                raise ValueError("recording package cannot use legacy version/media reservations")
            if set(self.expected_camera_ids) != set(self.package_plan.feature_mapping):
                raise ValueError("recording package must cover every configured camera")
            self.package_plan.validate_recording_bundle(
                self.workflow_input, self.alignment, self.staged_manifest, self.alignment_staging
            )
        return self



class AutomaticAnnotationActivityInput(BaseModel):
    """Immutable Lance hand-off used only by the ingest workflow."""

    model_config = ConfigDict(frozen=True)

    # Optional only so an activity already scheduled by a pre-018 workflow can
    # still be decoded during a rolling deployment. New workflows always carry
    # the verified organization scope and the activity rejects a missing value.
    organization_id: str | None = Field(default=None, min_length=1)
    project_id: str = Field(min_length=1)
    region_code: str = Field(min_length=1)
    rollout_id: str = Field(min_length=1)
    dataset_id: str = Field(min_length=1)
    dataset_version: int = Field(ge=1)
    lance_version: int | None = Field(ge=1)
    data_ref: DataVersionRef | None = None
    dataset_schema_snapshot_id: str = Field(min_length=1)
    base_step_count: int = Field(gt=0)
    source_workflow_id: str = Field(min_length=1)
    task_kind: AnnotationTaskKind = AnnotationTaskKind.TAGGING
    frame_selection: AutoAnnotationSamplingReference | None = None
    allow_unconfigured: bool = False
    has_recorded_takeovers: bool = False
    task_labels: tuple[str, ...] = Field(default=(), max_length=100)

    @model_validator(mode="after")
    def annotation_binding_matches(self) -> AutomaticAnnotationActivityInput:
        if (self.lance_version is None) == (self.data_ref is None):
            raise ValueError("automatic annotation requires exactly one data binding")
        if self.data_ref is not None:
            identity = self.data_ref.identity
            if (
                self.organization_id,
                self.project_id,
                self.region_code,
                self.dataset_id,
                self.rollout_id,
            ) != (
                identity.organization_id,
                identity.project_id,
                identity.region_code,
                identity.dataset_id,
                identity.rollout_id,
            ) or (self.dataset_schema_snapshot_id, self.base_step_count) != (
                self.data_ref.schema_snapshot_id,
                self.data_ref.frame_count,
            ):
                raise ValueError("automatic annotation activity differs from its Episode binding")
        return self



class AutomaticAnnotationActivityOutput(BaseModel):
    model_config = ConfigDict(frozen=True)

    task_id: str | None = Field(default=None, min_length=1)
    status: Literal["CREATED", "PENDING_CONFIGURATION", "FAILED"] = "CREATED"

