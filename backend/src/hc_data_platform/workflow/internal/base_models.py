"""Shared projection and alignment contract models for workflow orchestration."""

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

from hc_data_platform.alignment.models import AlignmentInputV1, AlignmentProfileV1
from hc_data_platform.lerobot_imports.orchestration import LeRobotEpisodeSourceRefV1


class FrameSelectionManifestRefV1(BaseModel):
    """Small immutable reference; candidate frames never enter Temporal history."""

    model_config = ConfigDict(frozen=True)

    object_key: str = Field(min_length=1, max_length=2048)
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(ge=1)
    sampling_version: str = Field(default="adaptive-2fps-v1", min_length=1)
    source_frame_count: int = Field(ge=0)
    selected_group_count: int = Field(ge=0)
    camera_set: tuple[str, ...] = ()



class ProjectionMaterializationV1(BaseModel):
    model_config = ConfigDict(frozen=True)

    object_key: str = Field(min_length=1, max_length=2048)
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(ge=1)
    projection_version: str = Field(default="arrow-projection-v1", min_length=1)
    created_at: datetime
    expires_at: datetime
    frame_selection: FrameSelectionManifestRefV1

    @model_validator(mode="after")
    def validate_expiry(self) -> ProjectionMaterializationV1:
        if self.expires_at <= self.created_at:
            raise ValueError("projection materialization must expire after creation")
        return self



class IngestProjectionSourceV1(BaseModel):
    """Compact immutable locator resolved inside Worker activities.

    Raw observations never cross the Temporal history boundary.  Activities use
    this locator to reload and validate the committed MCAP before evaluating QC or
    writing aligned fragments.
    """

    model_config = ConfigDict(frozen=True)

    organization_id: str = Field(min_length=1)
    project_id: str = Field(min_length=1)
    region_code: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    rollout_id: str = Field(min_length=1)
    data_package_id: str = Field(min_length=1)
    object_key: str = Field(min_length=1, max_length=2048)
    manifest_key: str = Field(min_length=1, max_length=2048)
    manifest_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    materialization: ProjectionMaterializationV1 | None = None
    lerobot: LeRobotEpisodeSourceRefV1 | None = None
    capture_snapshot: dict[str, Any] | None = None

    @model_serializer(mode="wrap")
    def serialize_capture(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        document: dict[str, Any] = handler(self)
        if self.capture_snapshot is None:
            document.pop("capture_snapshot", None)
        return document



class AlignmentActivityInput(BaseModel):
    model_config = ConfigDict(frozen=True)

    organization_id: str = Field(min_length=1)
    project_id: str = Field(min_length=1)
    region_code: str = Field(min_length=1)
    dataset_id: str = Field(min_length=1)
    schema_snapshot_id: str = Field(min_length=1)
    data: AlignmentInputV1 | None = None
    source: IngestProjectionSourceV1 | None = None
    profile: AlignmentProfileV1
    storage_format: Literal["lance", "lerobot_v3"] = "lance"

    @model_validator(mode="after")
    def exactly_one_data_source(self) -> AlignmentActivityInput:
        if (self.data is None) == (self.source is None):
            raise ValueError("alignment input requires exactly one of data or source")
        if self.source is not None and (
            self.project_id != self.source.project_id or self.region_code != self.source.region_code
        ):
            raise ValueError("alignment source scope must match the activity scope")
        return self

