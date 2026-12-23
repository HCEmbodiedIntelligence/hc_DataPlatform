"""Frozen collection selections share the existing Episode delivery lifecycle."""

from typing import Literal

from pydantic import Field, model_serializer, model_validator

from hc_data_platform.annotation.delivery_models import (
    AnnotationDeliveryPlan,
    RequestAnnotationDelivery,
)

from .upload_candidates import UploadExportFilter
from .camera_calibration import ExportCameraCalibration
from .collection_records import CollectionRecord
from .models import DataVersionRef, Digest, FrozenModel, digest


class CollectionAnnotationSelection(RequestAnnotationDelivery):
    task_id: str = Field(min_length=1, max_length=256)
    revision: int = Field(ge=0, strict=True)


class CollectionEpisodeSelection(FrozenModel):
    data: DataVersionRef
    annotation: CollectionAnnotationSelection | None = None


class RequestCollectionDelivery(FrozenModel):
    export_filter: UploadExportFilter | None = None
    members: tuple[CollectionEpisodeSelection, ...] = Field(min_length=1)
    modalities: Literal["auto", "rgb", "rgbd"] = "auto"
    output_format: str = Field(default="lerobot", min_length=1, max_length=64)
    merge_gripper_into_action: bool = True
    include_waist: bool = False
    val_split_ratio: float | None = Field(default=None, ge=0.0, le=0.3, allow_inf_nan=False)
    task_instruction_lang: Literal["en", "zh"] = "en"

    @property
    def adapter(self):
        from .export_formats import from_archive, get_format

        if self.output_format == "lerobot" and self.modalities != "auto":
            return from_archive("lerobot_collection_zip/1")
        return get_format(self.output_format)

    @model_validator(mode="after")
    def selection(self):
        adapter = self.adapter
        if self.modalities == "auto" and adapter.name not in {"lerobot", "lerobot_rgbd"}:
            raise ValueError("automatic modalities apply to LeRobot Episodes")
        if len(self.members) > 10000 and adapter.name != "holobrain":
            raise ValueError("this collection format supports at most 10000 Episodes")
        if not adapter.supports_annotations and any(member.annotation for member in self.members):
            raise ValueError("annotations reference processed Episode coordinates")
        if adapter.name == "hc_lerobot":
            if self.modalities != "rgb":
                raise ValueError("HC raw LeRobot requires RGB")
        elif adapter.archive in {"lerobot_collection_zip/3", "lerobot_collection_zip/4", "lerobot_collection_zip/5"}:
            if self.modalities not in {"auto", "rgb"}:
                raise ValueError("LeRobot RGB export requires rgb modalities")
        elif adapter.archive in {"lerobot_rgbd_collection_zip/1", "lerobot_rgbd_collection_zip/2", "lerobot_rgbd_collection_zip/3"}:
            if self.modalities not in {"auto", "rgbd"}:
                raise ValueError("LeRobot RGB-D export requires rgbd modalities")
        elif not adapter.homogeneous and self.modalities not in {"auto", "rgbd"}:
            raise ValueError("this export format retains all collected modalities")
        data = [m.data for m in self.members]
        if len({d.identity.scope for d in data}) != 1:
            raise ValueError("collection selection requires one tenant/project/region")
        if len({d.identity.key for d in data}) != len(data):
            raise ValueError("select at most one data version per Episode")
        if self.val_split_ratio is not None:
            if self.val_split_ratio == 0.0:
                object.__setattr__(self, "val_split_ratio", None)
            else:
                from .export_formats import TRAINING_LEROBOT_ARCHIVES

                if adapter.archive not in TRAINING_LEROBOT_ARCHIVES:
                    raise ValueError("val_split_ratio applies only to LeRobot v3.0 training exports")
                if self.val_split_ratio < 0.01:
                    raise ValueError("val_split_ratio must be at least 0.01 when enabled")
        return self

    @property
    def request_sha256(self):
        from .export_formats import TRAINING_LEROBOT_ARCHIVES, WAIST_SELECTABLE_LEROBOT_ARCHIVES

        exclude = set()
        if self.export_filter is None:
            exclude.add("export_filter")
        if self.adapter.archive not in TRAINING_LEROBOT_ARCHIVES:
            exclude.add("merge_gripper_into_action")
        if self.adapter.archive not in WAIST_SELECTABLE_LEROBOT_ARCHIVES:
            exclude.add("include_waist")
        if self.val_split_ratio is None or self.adapter.archive not in TRAINING_LEROBOT_ARCHIVES:
            exclude.add("val_split_ratio")
        if self.task_instruction_lang == "en" or self.adapter.archive not in TRAINING_LEROBOT_ARCHIVES:
            exclude.add("task_instruction_lang")
        value = self.model_dump(mode="json", exclude=exclude)
        value["members"].sort(key=lambda m: m["data"]["data_version_id"])
        return digest(value)


class ApprovedExclusionSpan(FrozenModel):
    start_step: int = Field(ge=0)
    end_step: int = Field(gt=0)

    @model_validator(mode="after")
    def validate_range(self):
        if self.start_step >= self.end_step:
            raise ValueError("end_step must be greater than start_step")
        return self


class CollectionDeliveryMember(FrozenModel):
    collection_record: CollectionRecord | None = Field(default=None, exclude_if=lambda v: v is None)
    data: DataVersionRef
    manifest_sha256: Digest
    annotation: AnnotationDeliveryPlan | None = None
    selected_depth_profiles: dict[str, Digest]
    excluded_depth_features: tuple[str, ...]
    camera_calibration: ExportCameraCalibration | None = None
    approved_exclusions: tuple[ApprovedExclusionSpan, ...] = ()

    @model_serializer(mode="wrap")
    def preserve_historical_plan(self, handler):
        document = handler(self)
        if self.camera_calibration is None:
            document.pop("camera_calibration", None)
        if not self.approved_exclusions:
            document.pop("approved_exclusions", None)
        return document

    @model_validator(mode="after")
    def binding(self):
        if self.annotation is not None and (
            self.annotation.binding.data != self.data
            or self.annotation.parent_manifest_sha256 != self.manifest_sha256
        ):
            raise ValueError("collection annotation differs from its exact parent package")
        return self


class CollectionDeliveryPlan(FrozenModel):
    format: Literal["hc-collection-delivery-plan/1"] = "hc-collection-delivery-plan/1"
    members: tuple[CollectionDeliveryMember, ...] = Field(min_length=1)
    modalities: Literal["rgb", "rgbd"]
    archive_format: str = "lerobot_collection_zip/1"
    annotation_selection: Literal["per_episode_fixed_selection"] = "per_episode_fixed_selection"
    contract_sha256: Digest
    processor_version: Literal[
        "hc-lerobot-collection/1", "hc-lerobot-collection/2", "hc-lerobot-collection/3", "hc-lerobot-collection/4", "hc-lerobot-collection/5", "hc-export/1"
    ] = "hc-lerobot-collection/1"
    archive_version: Literal["hc-collection-archive/1"] = "hc-collection-archive/1"
    reader_version: str = "lerobot/0.6.1"
    merge_gripper_into_action: bool | None = None
    include_waist: bool | None = None
    val_split_ratio: float | None = Field(default=None, ge=0.01, le=0.3, allow_inf_nan=False)
    task_instruction_lang: Literal["en", "zh"] | None = None

    @model_serializer(mode="wrap")
    def preserve_historical_plan(self, handler):
        document = handler(self)
        if self.merge_gripper_into_action is None:
            document.pop("merge_gripper_into_action", None)
        if self.include_waist is None:
            document.pop("include_waist", None)
        if self.val_split_ratio is None:
            document.pop("val_split_ratio", None)
        if self.task_instruction_lang is None:
            document.pop("task_instruction_lang", None)
        return document

    @model_validator(mode="after")
    def coherent(self):
        from .export_formats import from_archive

        adapter = from_archive(self.archive_format)
        if self.archive_format == "lerobot_collection_zip/2" and self.modalities != "rgbd":
            raise ValueError("committed LeRobot exports retain all collected modalities")
        if self.archive_format in {"lerobot_collection_zip/3", "lerobot_collection_zip/4", "lerobot_collection_zip/5"} and self.modalities != "rgb":
            raise ValueError("LeRobot RGB export requires rgb modalities")
        if self.archive_format in {"lerobot_rgbd_collection_zip/1", "lerobot_rgbd_collection_zip/2", "lerobot_rgbd_collection_zip/3"} and self.modalities != "rgbd":
            raise ValueError("LeRobot RGB-D export requires rgbd modalities")
        RequestCollectionDelivery(
            members=tuple(CollectionEpisodeSelection(data=m.data) for m in self.members),
            modalities=self.modalities,
            output_format=adapter.name,
            merge_gripper_into_action=True if self.merge_gripper_into_action is None else self.merge_gripper_into_action,
            include_waist=False if self.include_waist is None else self.include_waist,
            val_split_ratio=self.val_split_ratio,
        )
        versions = [m.data.data_version_id for m in self.members]
        if versions != sorted(versions):
            raise ValueError("collection data versions require deterministic order")
        for member in self.members:
            if self.modalities == "rgb" and member.selected_depth_profiles:
                raise ValueError("RGB subset cannot select depth")
            if self.modalities == "rgbd" and member.excluded_depth_features:
                raise ValueError("RGB-D collection cannot exclude collected depth")
        if (
            adapter.homogeneous
            and self.modalities == "rgbd"
            and any(
                m.selected_depth_profiles != self.members[0].selected_depth_profiles
                for m in self.members
            )
        ):
            raise ValueError("collection depth profiles differ")
        return self

    @property
    def job_id(self):
        return "ed_" + digest(self.model_dump(mode="json"))


class EpisodeDeliveryCandidates(FrozenModel):
    dataset_id: str
    collection_version_id: str | None
    version: int | None
    items: tuple[DataVersionRef, ...]
    total: int = Field(ge=0)
    legacy_episode_count: int = Field(ge=0)
    next_offset: int | None
    source_file_names: dict[str, str] = Field(default_factory=dict)
