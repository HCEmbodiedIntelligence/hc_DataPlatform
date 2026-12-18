"""Capture-compliance decisions, independent of automatic QC and annotation review."""

from typing import Literal

from pydantic import AwareDatetime, Field, field_validator, model_validator

from ..models import DataVersionRef, Digest, FrozenModel, Identifier



class ReviewReasonOption(FrozenModel):
    code: Identifier
    category: Literal["REDLINE", "PADDING", "STAGING"]
    title: str
    description: str


MANUAL_REVIEW_REASON_CATALOG: tuple[ReviewReasonOption, ...] = (
    ReviewReasonOption(
        code="REDLINE_PURE_RELOCATION",
        category="REDLINE",
        title="纯 A→B 搬移",
        description="仅从位置 A 移至位置 B 即结束，无打开、摆放、倾倒等二次交互动作。",
    ),
    ReviewReasonOption(
        code="REDLINE_EMPTY_OPEN_CLOSE",
        category="REDLINE",
        title="无意义开关循环",
        description="反复开关抽屉、柜门、盒盖或水龙头，无取放或后续有效操作。",
    ),
    ReviewReasonOption(
        code="REDLINE_IDLE_PAUSE",
        category="REDLINE",
        title="非任务必需空等 (>2s)",
        description="无工艺等待原因下的长时间发呆、凝视或停顿超过 2 秒。",
    ),
    ReviewReasonOption(
        code="REDLINE_STATIC_HOLD",
        category="REDLINE",
        title="纯静态握持无操作",
        description="手持工具或物品长时间静止停留在画面中，未发生有效交互。",
    ),
    ReviewReasonOption(
        code="REDLINE_AIMLESS_SCAN",
        category="REDLINE",
        title="无意义转头扫视",
        description="双臂/手部静止不动作，仅频繁左右晃头或转动机位扫视环境。",
    ),
    ReviewReasonOption(
        code="REDLINE_AIMLESS_FLIP",
        category="REDLINE",
        title="无目的翻动物体",
        description="在手上无序翻转/捏拿物品，但未进行读标签、检验、组装等操作。",
    ),
    ReviewReasonOption(
        code="REDLINE_AIR_MOTION",
        category="REDLINE",
        title="空气空操作",
        description="挥舞工具或做空手抓取/擦拭姿态，但未真正接触目标对象或产生状态变化。",
    ),
    ReviewReasonOption(
        code="PADDING_REPETITIVE_NO_CHANGE",
        category="PADDING",
        title="磨时长无效重复 (>3次)",
        description="同一步骤重复超过 3 次（如反复擦拭已干净桌面）或对象状态无真实改变。",
    ),
    ReviewReasonOption(
        code="STAGING_PSEUDO_VARIATION",
        category="STAGING",
        title="伪泛化 / 道具桌摆拍",
        description="固定道具桌与标准化模板摆拍，仅更换桌布、背景板或固定机位冒充新场景。",
    ),
)

MANUAL_REVIEW_REASON_CODES: frozenset[str] = frozenset(
    item.code for item in MANUAL_REVIEW_REASON_CATALOG
)


class DataReviewTagReference(FrozenModel):
    task_id: Identifier
    revision: int = Field(ge=0)
    revision_content_hash: Digest
    annotation_id: Identifier


class DataReviewLocation(FrozenModel):
    """Zero-based half-open Episode frames, never parent recording frame numbers."""

    start_step: int | None = Field(default=None, ge=0)
    end_step: int | None = Field(default=None, gt=0)
    tag: DataReviewTagReference | None = None
    comment: str = Field(min_length=1, max_length=2000)

    @field_validator("comment")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError("review comment cannot be blank")
        return value

    @model_validator(mode="after")
    def located(self):
        if (self.start_step is None) != (self.end_step is None):
            raise ValueError("both frame boundaries are required")
        if self.start_step is not None and self.start_step >= self.end_step:
            raise ValueError("review range must be nonempty and half-open")
        if self.start_step is None and self.tag is None:
            raise ValueError("a range or exact annotation reference is required")
        return self


class SubmitEpisodeDataReview(FrozenModel):
    expected_content_hash: Digest
    expected_sequence: int = Field(ge=0)
    decision: Literal["APPROVED", "RETURNED"]
    comment: str = Field(min_length=1, max_length=4000)
    reason_codes: tuple[Identifier, ...] = Field(default=(), max_length=20)
    locations: tuple[DataReviewLocation, ...] = Field(default=(), max_length=100)

    @field_validator("comment")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError("review comment cannot be blank")
        return value

    @field_validator("reason_codes")
    @classmethod
    def validate_reason_codes(cls, value):
        unique = tuple(dict.fromkeys(value))
        unknown = [item for item in unique if item not in MANUAL_REVIEW_REASON_CODES]
        if unknown:
            raise ValueError(f"unsupported manual review reason codes: {', '.join(unknown)}")
        return unique


class EpisodeDataReview(FrozenModel):
    format: Literal["hc-episode-data-review/1"] = "hc-episode-data-review/1"
    review_id: Identifier
    data: DataVersionRef
    sequence: int = Field(ge=1)
    previous_review_id: Identifier | None
    decision: Literal["APPROVED", "RETURNED"]
    actor_id: Identifier
    created_at: AwareDatetime
    comment: str
    reason_codes: tuple[Identifier, ...] = ()
    locations: tuple[DataReviewLocation, ...]


class EpisodeDataReviewAction(FrozenModel):
    action: Literal["SUBMIT_DATA_REVIEW", "LINK_ANNOTATION_TAG"]
    allowed: bool
    required_capabilities: tuple[Literal["dataset_version.review", "annotation_task.read"], ...]
    denied_reason: Literal["MISSING_CAPABILITY"] | None


class EpisodeDataReviewPage(FrozenModel):
    data: DataVersionRef
    status: Literal["NOT_REVIEWED", "APPROVED", "RETURNED"]
    current_sequence: int = Field(ge=0)
    latest: EpisodeDataReview | None
    items: tuple[EpisodeDataReview, ...]
    next_before: int | None
    allowed_actions: tuple[EpisodeDataReviewAction, ...] = ()
    reason_catalog: tuple[ReviewReasonOption, ...] = Field(default=MANUAL_REVIEW_REASON_CATALOG)
