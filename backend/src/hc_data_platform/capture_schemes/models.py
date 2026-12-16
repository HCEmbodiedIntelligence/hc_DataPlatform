"""Public capture contracts. Device mappings can change sources, never semantics."""

from __future__ import annotations

import copy
import json
from typing import Annotated, Any, Literal

from pydantic import Field, model_serializer, model_validator
from typing_extensions import Self

from hc_data_platform.continuous_recordings.mcap_contracts import (
    ActionPostprocessingRules,
    JointEditRules,
    McapDraftConfig,
    MetadataFeatureKey,
    JointNormalization,
)

from .references import AddParticipants as AddParticipants
from .references import CaptureReference as CaptureReference
from .references import Identifier as Identifier
from .references import Participant as Participant
from .references import PrepareRecording as PrepareRecording
from .references import SetTaskPlan as SetTaskPlan
from .references import Sha256 as Sha256
from .references import SourceFormat as SourceFormat
from .references import Strict as Strict
from .references import TagName
from .references import VersionReference as VersionReference
from .quality_models import CaptureQualityPolicy


class Feature(Strict):
    """Semantic identity, independent of a batch's actual presence."""

    dtype: str = Field(min_length=1, max_length=64)
    shape: tuple[int, ...] = Field(min_length=1, max_length=8)
    names: tuple[str, ...] | dict[str, tuple[str, ...]] | None = None
    units: tuple[str, ...] = ()
    role: Literal["state", "action", "rgb", "depth", "numeric", "validity", "timestamp"]
    required: bool = True
    # Missing optional data is represented by absence and/or a validity mask.
    missing: Literal["presence_and_validity"] = "presence_and_validity"
    validity_feature: str | None = None
    # None retains the v1 all-axes-required rule. Empty means all axes optional.
    required_axes: tuple[str, ...] | None = None
    media: dict[str, str | int | float | bool] = Field(default_factory=dict)

    @model_validator(mode="after")
    def dimensions(self) -> Feature:
        if any(n <= 0 for n in self.shape):
            raise ValueError("feature dimensions must be positive")
        if self.role in {"state", "action"}:
            if len(self.shape) != 1 or not isinstance(self.names, tuple):
                raise ValueError("state/action require explicit one-dimensional ordered axis names")
            if len(self.names) != self.shape[0] or len(set(self.names)) != len(self.names):
                raise ValueError("state/action axis names must be unique and match the shape")
            if len(self.units) != self.shape[0] or any(
                u.strip().lower() in {"", "unknown", "未知"} for u in self.units
            ):
                raise ValueError("state/action require an explicit unit for every axis")
        if self.validity_feature == "":
            raise ValueError("validity feature must be named")
        if self.required_axes is not None:
            if self.role not in {"state", "action"} or not isinstance(self.names, tuple):
                raise ValueError("required_axes is only supported for named state/action")
            if len(set(self.required_axes)) != len(self.required_axes) or set(self.required_axes) - set(self.names):
                raise ValueError("required_axes must be unique selected axis names")
        return self


class DraftOutputContract(Strict):
    algorithm: Literal["capture-structure/v1", "capture-structure/v2", "capture-structure/v3"] = "capture-structure/v1"
    normalization: JointNormalization | None = None
    metadata_features: tuple[MetadataFeatureKey, ...] = ()
    frequency_hz: float | None = Field(default=None, gt=0, le=1000, allow_inf_nan=False)
    frequency_policy: Literal["PRESERVE"] = "PRESERVE"
    time_source: Literal["FRAME_TIMESTAMP", "STATE_LOG_TIME", "RGB_LOG_TIME"]
    features: dict[str, Feature] = Field(min_length=1)
    # v2 validity is causal and expires; this is part of the format identity.
    validity_max_age_ms: float = Field(default=50, gt=0, le=1000, allow_inf_nan=False)

    @model_serializer(mode="wrap")
    def preserve_historical_contract(self, handler):
        value = handler(self)
        if self.normalization is None:
            value.pop("normalization", None)
        if not self.metadata_features:
            value.pop("metadata_features", None)
        return value

    @model_validator(mode="after")
    def fields(self) -> Self:
        if self.algorithm == "capture-structure/v3":
            from hc_data_platform.continuous_recordings.joint_normalization import JOINTS

            if self.normalization is None:
                raise ValueError("capture-structure/v3 requires an explicit normalization policy")
            for name in ("observation.state", "action"):
                feature = self.features.get(name)
                if feature is None or feature.names != JOINTS or feature.dtype != "float64" or feature.units != ("rad",) * 17 or feature.required_axes is not None:
                    raise ValueError("capture-structure/v3 requires complete float64 17-axis positions in rad")
        else:
            if self.normalization is not None:
                raise ValueError("normalization requires capture-structure/v3")
            if self.algorithm != "capture-structure/v2" and self.metadata_features:
                raise ValueError("selected metadata requires capture-structure/v2 or capture-structure/v3")
        for name, feature in self.features.items():
            if not name.strip() or name.startswith("__hc_"):
                raise ValueError("invalid feature name")
            if feature.validity_feature:
                mask = self.features.get(feature.validity_feature)
                if mask is None or mask.role != "validity" or not mask.required:
                    raise ValueError("validity_feature must reference a required validity field")
            if feature.required_axes is not None:
                if self.algorithm != "capture-structure/v2":
                    raise ValueError("per-axis missing policy requires capture-structure/v2")
                mask = self.features.get(feature.validity_feature or "")
                if mask is None or mask.dtype != "bool" or mask.shape != feature.shape or mask.names != feature.names:
                    raise ValueError("per-axis policy requires a matching boolean validity feature")
        return self


class OutputContract(DraftOutputContract):
    """Shared structure; historical frequency values are informational only."""


class DraftMcapAdapter(Strict):
    source_format: Literal["MCAP"] = "MCAP"
    parser_version: Literal["native-mcap-recording/2", "native-mcap-recording/3", "native-mcap-recording/4"] = "native-mcap-recording/3"
    configuration: McapDraftConfig


class McapAdapter(DraftMcapAdapter):
    pass


class LeRobotAdapter(Strict):
    source_format: Literal["LEROBOT_V3"] = "LEROBOT_V3"
    parser_version: Literal["lerobot-v3/1"] = "lerobot-v3/1"
    codebase_version: Literal["v3.0"] = "v3.0"
    # Sources are feature keys, not ROS topics.
    feature_sources: dict[str, str] = Field(default_factory=dict)
    postprocessing_rules: ActionPostprocessingRules | JointEditRules | None = None

    @model_serializer(mode="wrap")
    def preserve_historical_contract(self, handler):
        value = handler(self)
        if self.postprocessing_rules is None:
            value.pop("postprocessing_rules", None)
        return value


class DraftCaptureBundleAdapter(Strict):
    source_format: Literal["CAPTURE_BUNDLE"] = "CAPTURE_BUNDLE"
    parser_version: Literal["capture-bundle/1"] = "capture-bundle/1"
    configuration: McapDraftConfig


class CaptureBundleAdapter(DraftCaptureBundleAdapter):
    pass


Adapter = Annotated[
    McapAdapter | LeRobotAdapter | CaptureBundleAdapter, Field(discriminator="source_format")
]
DraftAdapter = Annotated[
    DraftMcapAdapter | LeRobotAdapter | DraftCaptureBundleAdapter,
    Field(discriminator="source_format"),
]


_V2_JOINT_EDIT_KINDS = frozenset({
    "zero_joints",
    "action_from_state",
    "fill_position",
    "fill_initial_action",
    "fill_action_from_next_frame",
    "generate_action",
})


def _extract_v2_rules(obj: Any) -> dict[str, Any] | None:
    if isinstance(obj, JointEditRules):
        return obj.model_dump(mode="json")
    if isinstance(obj, dict) and obj.get("version") == 2:
        return obj
    return None


def _unify_v2_postprocessing_rules(value: Any) -> Any:
    if not isinstance(value, dict) or not isinstance(value.get("adapters"), (list, tuple)):
        return value
    doc = copy.deepcopy(value)
    top_rules = _extract_v2_rules(doc.pop("postprocessing_rules", None))
    collected: list[dict[str, Any]] = []
    if top_rules is not None:
        collected.append(top_rules)
    for adapter in doc["adapters"]:
        if not isinstance(adapter, dict):
            continue
        fmt = adapter.get("source_format")
        raw_rules = (
            adapter.get("postprocessing_rules")
            if fmt == "LEROBOT_V3"
            else (adapter.get("configuration") or {}).get("postprocessing_rules")
            if isinstance(adapter.get("configuration"), dict)
            else None
        )
        v2 = _extract_v2_rules(raw_rules)
        if v2 is not None:
            collected.append(v2)
    if not collected:
        return doc
    by_canonical: dict[str, dict[str, Any]] = {}
    for rules in collected:
        key = json.dumps(rules, sort_keys=True, ensure_ascii=False)
        by_canonical.setdefault(key, rules)
    if len(by_canonical) > 1:
        raise ValueError(
            "\u91c7\u96c6\u65b9\u6848\u7684\u6570\u636e\u540e\u5904\u7406\u89c4\u5219\u5fc5\u987b\u5728\u6240\u6709\u4e0a\u4f20\u683c\u5f0f\u95f4\u4fdd\u6301\u4e00\u81f4\uff0c\u4e0d\u80fd\u6309\u683c\u5f0f\u5206\u522b\u914d\u7f6e"
        )
    unified = next(iter(by_canonical.values()))
    needs_semantic = any(
        isinstance(op, dict) and op.get("enabled", True) and op.get("kind") in _V2_JOINT_EDIT_KINDS
        for op in unified.get("rules", ())
    )
    for adapter in doc["adapters"]:
        if not isinstance(adapter, dict):
            continue
        fmt = adapter.get("source_format")
        if fmt == "LEROBOT_V3":
            adapter["postprocessing_rules"] = copy.deepcopy(unified)
        elif fmt in {"MCAP", "CAPTURE_BUNDLE"} and isinstance(adapter.get("configuration"), dict):
            cfg = adapter["configuration"]
            if cfg.get("postprocessing_rules") is None and (
                cfg.get("semantic_output") is not None or not needs_semantic
            ):
                cfg["postprocessing_rules"] = copy.deepcopy(unified)
    return doc


class CaptureDraftDefinition(Strict):
    input_mode: Literal["EXPLICIT", "AUTO"] = "EXPLICIT"

    @model_validator(mode="before")
    @classmethod
    def unify_postprocessing_rules(cls, value):
        return _unify_v2_postprocessing_rules(value)
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=10000)
    software: str = Field(default="", max_length=120)
    model_version_ids: tuple[Identifier, ...] = ()
    annotation_tags: tuple[TagName, ...] = ()
    adapters: tuple[DraftAdapter, ...] = Field(min_length=1, max_length=3)
    output: DraftOutputContract
    quality_policy: CaptureQualityPolicy = Field(default_factory=CaptureQualityPolicy)

    @model_validator(mode="after")
    def unique_adapters(self) -> Self:
        if len(self.annotation_tags) != len(set(self.annotation_tags)):
            raise ValueError("采集方案中的标注标签不能重复")
        policy = self.quality_policy
        overrides = set(policy.feature_timing) | set(policy.feature_images) | set(policy.feature_point_clouds)
        if overrides - set(self.output.features):
            raise ValueError("QC overrides must reference selected capture features")
        if any(self.output.features[name].role not in {"rgb", "depth"} for name in policy.feature_images):
            raise ValueError("image QC overrides require an image feature")
        axes = {axis for feature in self.output.features.values() if feature.role == "state"
                for axis in (feature.names if isinstance(feature.names, tuple) else ())}
        if set(policy.joint_limits) - axes:
            raise ValueError("QC joint limits must reference declared state axes")
        formats = [a.source_format for a in self.adapters]
        if len(formats) != len(set(formats)):
            raise ValueError("each input format must have exactly one adapter")
        if self.input_mode == "AUTO":
            if set(formats) != {"MCAP", "CAPTURE_BUNDLE", "LEROBOT_V3"}:
                raise ValueError("automatic schemes require all three input formats")
            mcap = next(a.configuration for a in self.adapters if a.source_format == "MCAP")
            bundle = next(a.configuration for a in self.adapters if a.source_format == "CAPTURE_BUNDLE")
            # V2 joint edits may be scoped to standalone ROS MCAP. Keep the shared
            # source mapping invariant, including for older frozen configurations.
            shared = mcap
            if mcap.postprocessing_rules and mcap.postprocessing_rules.version == 2 and bundle.postprocessing_rules is None:
                shared = mcap.model_copy(update={"postprocessing_rules": None})
            if shared != bundle or mcap.semantic_output is None:
                raise ValueError("automatic schemes share one MCAP source configuration")
            if self.output.time_source != "FRAME_TIMESTAMP":
                raise ValueError("automatic schemes use the shared frame timestamp")
            if not {"observation.state", "action"} <= self.output.features.keys():
                raise ValueError("automatic schemes require observation.state and action")
        for adapter in self.adapters:
            if self.output.algorithm == "capture-structure/v3" and not isinstance(adapter, LeRobotAdapter):
                if isinstance(adapter, DraftMcapAdapter) and adapter.parser_version != "native-mcap-recording/4":
                    raise ValueError("capture-structure/v3 requires native-mcap-recording/4 MCAP input")
                if isinstance(adapter, DraftCaptureBundleAdapter) and (
                    adapter.configuration.semantic_output is None or adapter.configuration.time_source != self.output.time_source
                ):
                    raise ValueError("normalized capture bundles must preserve the output contract and clock")
                if adapter.configuration.normalization != self.output.normalization:
                    raise ValueError("normalization/metadata selection must match the frozen output")
            if not isinstance(adapter, LeRobotAdapter) and (
                self.output.algorithm == "capture-structure/v3"
                or self.output.metadata_features
                or adapter.configuration.metadata_sources
            ):
                if set(adapter.configuration.metadata_sources) != set(self.output.metadata_features):
                    raise ValueError("normalization/metadata selection must match the frozen output")
            if self.output.algorithm == "capture-structure/v2" and isinstance(adapter, DraftMcapAdapter) and adapter.parser_version != "native-mcap-recording/3":
                raise ValueError("capture-structure/v2 requires native-mcap-recording/3")
            if isinstance(adapter, LeRobotAdapter):
                if set(adapter.feature_sources) - set(self.output.features):
                    raise ValueError("source mappings must name output features")
                if isinstance(adapter.postprocessing_rules, JointEditRules):
                    rules = adapter.postprocessing_rules
                    state_feat = self.output.features.get("observation.state")
                    action_feat = self.output.features.get("action")
                    state_names = state_feat.names if state_feat and isinstance(state_feat.names, tuple) else ()
                    action_names = action_feat.names if action_feat and isinstance(action_feat.names, tuple) else ()
                    action_set = set(action_names)
                    for op in rules.rules:
                        if not op.enabled:
                            continue
                        if op.kind == "action_from_state" and set(op.axes) - action_set:
                            raise ValueError("action repair axes must be unique named action joints")
                        if op.kind == "fill_position":
                            for g in (op.missing_position_axes or (), op.nan_position_axes):
                                if set(g) - action_set:
                                    raise ValueError("action repair axes must be unique named action joints")
                        if op.kind == "zero_joints" and set(op.axes) - (set(state_names) | action_set):
                            raise ValueError("zero_joints axes must reference declared state or action joints")
                    if rules.has_joint_edits:
                        if not state_names or not action_names:
                            raise ValueError("joint edits require explicitly named state/action layouts")
                        needed = set(rules.action_from_state)
                        fill = rules.active.get("fill_position")
                        if fill:
                            needed.update(fill.missing_position_axes or ())
                            needed.update(fill.nan_position_axes)
                        if (rules.missing_action_topic == "copy_state" or
                                {"fill_initial_action", "fill_action_from_next_frame"} & rules.active.keys()):
                            needed.update(action_set - set(rules.zero_joints))
                        su = dict(zip(state_names, state_feat.units if state_feat else ()))
                        au = dict(zip(action_names, action_feat.units if action_feat else ()))
                        if any(n not in su or not su[n] or su[n] != au.get(n) for n in needed):
                            raise ValueError("state source joints must have matching names and units")
            if not isinstance(adapter, LeRobotAdapter) and adapter.configuration.semantic_output:
                declared = DraftOutputContract.model_validate(adapter.configuration.semantic_output)
                if declared.model_dump(mode="json") != self.output.model_dump(mode="json"):
                    raise ValueError("MCAP semantic output must match the shared output contract")
                if self.output.algorithm == "capture-structure/v2" and adapter.configuration.maximum_time_error_ms != self.output.validity_max_age_ms:
                    raise ValueError("adapter expiry must match the output validity policy")
        return self


class CaptureDefinition(CaptureDraftDefinition):
    adapters: tuple[Adapter, ...] = Field(min_length=1, max_length=3)
    output: OutputContract


class SchemeDraft(CaptureDraftDefinition):
    expected_revision: int = Field(ge=0)

    @model_validator(mode="before")
    @classmethod
    def automatic_inputs(cls, value):
        from .automatic import complete_adapters

        if not isinstance(value, dict):
            return value
        return _unify_v2_postprocessing_rules(complete_adapters(_unify_v2_postprocessing_rules(value)))


class Revision(Strict):
    expected_revision: int = Field(ge=1)


class Sample(Strict):
    project_id: Identifier
    region_code: Identifier
    raw_source_id: Identifier
    source_path: str = Field(default="meta/info.json", min_length=1, max_length=2048)
    episode_index: int = Field(default=0, ge=0)
    source_format: SourceFormat


class ValidateDraft(Revision):
    sample: Sample


class DeviceMapping(Strict):
    # Logical role/feature -> concrete source. No arbitrary configuration patch.
    sources: dict[SourceFormat, dict[str, str]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def valid_sources(self) -> DeviceMapping:
        if any(
            not k.strip() or not v.strip()
            for sources in self.sources.values()
            for k, v in sources.items()
        ):
            raise ValueError("mapping sources cannot be blank")
        return self


class AssociateScheme(Strict):
    expected_revision: int = Field(ge=0)
    scheme: VersionReference
    mapping: DeviceMapping = Field(default_factory=DeviceMapping)
    make_default: bool = False


class ValidateMapping(Strict):
    mapping_version: int = Field(ge=1)
    sample: Sample
