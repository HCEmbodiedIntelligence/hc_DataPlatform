import { ResourceLabel } from "../../../../shared/lib/resource-labels";
import { annotationDataLabel } from "../../../../features/annotation/runtime/annotation-package";
import {
  useEffect,
  useId,
  useMemo,
  useState,
} from "react";
import type {
  CSSProperties,
  JSX,
} from "react";
import {
  Check,
  ChevronRight,
  CircleAlert,
  GitCompareArrows,
  ListTree,
  LoaderCircle,
  Plus,
  RotateCcw,
  ShieldCheck,
  Tags,
  Trash2,
  X,
} from "lucide-react";
import type { TagScheme } from "../../../../features/capture-schemes/model/api";
import type { PlaybackClock } from "../../../../features/viewer";
import {
  stepToTimelineNs,
  timelineNsToStep,
} from "../../../../features/annotation/runtime/contracts";
import {
  isStepExcluded,
  resolveEffectiveExclusions,
  summarizeExclusions,
  type RuntimeExclusionRange,
} from "../../../../features/annotation/runtime/exclusions";
import {
  resolveOriginalRevision,
  resolveReviewRevision,
} from "../../../../features/annotation/runtime/workbench-adapter";
import type {
  RuntimeAnnotationBundle, RuntimeAnnotationTag,
} from "../../../../features/annotation/runtime/contracts";
import { buildTagSchemaIndex } from "../../model/tagging/tag-validation";
import {
  reconcileTagHierarchy,
  updateIntervalTag,
} from "../../model/tagging/tag-editing";
import type { TagReviewCheckResult } from "../../model/tagging/tag-validation";
import styles from "../../workbench.module.css";
import { memo } from "react";
import {
  automaticParentRow,
  bundleFrequencyHz,
  displayRevisionTime,
  intervalHierarchyRows,
  intervalTagLabel,
  reviewDecisionLabels,
  stepRange,
  stepTime,
  tagIdentity,
  type PreSubmitCheckState,
  type StepSelection,
} from "../../model/workbench/annotation-workbench-helpers";

export function PathCrumbs({
  path,
}: {
  readonly path: readonly string[];
}): JSX.Element {
  return (
    <span
      className={styles.pathCrumbs}
      aria-label={`标签路径：${path.join("，")}`}
    >
      {path.map((part, index) => (
        <span key={`${part}:${index}`}>
          {index ? <ChevronRight aria-hidden="true" size={12} /> : null}
          <b>{part}</b>
        </span>
      ))}
    </span>
  );
}

function CheckList({
  checks,
}: {
  readonly checks: readonly TagReviewCheckResult[];
}): JSX.Element {
  return (
    <ol className={styles.checkList} aria-label="Tag 六项检查">
      {checks.map((check) => (
        <li key={check.kind} data-status={check.status}>
          <span className={styles.checkIcon}>
            {check.status === "PASS" ? (
              <Check aria-hidden="true" size={13} />
            ) : (
              <X aria-hidden="true" size={13} />
            )}
          </span>
          <span>
            <strong>{check.label}</strong>
            <small>{check.evidence}</small>
          </span>
          <em>{check.status === "PASS" ? "通过" : "阻断"}</em>
        </li>
      ))}
    </ol>
  );
}


const CAPTURE_SCHEME_OPTION_KEY = "__capture__";

function resolveEffectiveTagSchemeKey(
  schemes: readonly TagScheme[],
  captureTags: readonly string[],
  existingLabels: readonly string[],
  preferredKey: string | null,
): string {
  if (preferredKey === CAPTURE_SCHEME_OPTION_KEY && captureTags.length > 0) {
    return CAPTURE_SCHEME_OPTION_KEY;
  }
  if (preferredKey && schemes.some((scheme) => scheme.name === preferredKey)) {
    return preferredKey;
  }
  if (schemes.length > 0) {
    const distinctLabels = new Set(existingLabels.filter((label) => label.length > 0));
    if (distinctLabels.size > 0) {
      let bestName = "";
      let bestScore = 0;
      for (const scheme of schemes) {
        let score = 0;
        for (const tagName of scheme.tags) {
          if (distinctLabels.has(tagName)) score += 1;
        }
        if (score > bestScore) {
          bestScore = score;
          bestName = scheme.name;
        }
      }
      if (bestScore > 0) return bestName;
    }
    return schemes[0]!.name;
  }
  if (captureTags.length > 0) {
    return CAPTURE_SCHEME_OPTION_KEY;
  }
  return "";
}

function FrameTrimSummaryCard(props: {
  readonly bundle: RuntimeAnnotationBundle;
  readonly mode: "annotation" | "tag-review";
  readonly clock?: PlaybackClock;
  readonly disabled?: boolean;
  readonly onUpdateExclusions?: (target: readonly RuntimeExclusionRange[]) => void;
}): JSX.Element | null {
  const exclusions = useMemo(
    () => resolveEffectiveExclusions(props.bundle, props.mode),
    [props.bundle, props.mode],
  );
  if (exclusions.length === 0) return null;
  if (props.clock) {
    return (
      <FrameTrimSummaryCardWithClock
        {...props}
        clock={props.clock}
        exclusions={exclusions}
      />
    );
  }
  return (
    <FrameTrimSummaryCardBody
      {...props}
      currentStep={null}
      exclusions={exclusions}
    />
  );
}

function FrameTrimSummaryCardWithClock(props: {
  readonly bundle: RuntimeAnnotationBundle;
  readonly mode: "annotation" | "tag-review";
  readonly clock: PlaybackClock;
  readonly exclusions: readonly RuntimeExclusionRange[];
  readonly disabled?: boolean;
  readonly onUpdateExclusions?: (target: readonly RuntimeExclusionRange[]) => void;
}): JSX.Element {
  const frequencyHz = bundleFrequencyHz(props.bundle);
  const currentStep = useCurrentStep(props.clock, frequencyHz);
  return <FrameTrimSummaryCardBody {...props} currentStep={currentStep} />;
}

function FrameTrimSummaryCardBody(props: {
  readonly bundle: RuntimeAnnotationBundle;
  readonly mode: "annotation" | "tag-review";
  readonly clock?: PlaybackClock;
  readonly currentStep: number | null;
  readonly exclusions: readonly RuntimeExclusionRange[];
  readonly disabled?: boolean;
  readonly onUpdateExclusions?: (target: readonly RuntimeExclusionRange[]) => void;
}): JSX.Element {
  const frequencyHz = bundleFrequencyHz(props.bundle);
  const { exclusions, currentStep } = props;

  const baseStepCount = props.bundle.task.base_step_count ?? null;
  const summary = summarizeExclusions(exclusions, baseStepCount, frequencyHz);
  const playheadExcluded =
    currentStep !== null && isStepExcluded(currentStep, exclusions);

  const jumpToStep = (step: number) => {
    if (!props.clock) return;
    props.clock.seek(stepToTimelineNs(Math.max(0, step), frequencyHz));
  };

  const setHeadFromCurrent = () => {
    if (!props.onUpdateExclusions || currentStep === null) return;
    const limit = summary.keepEnd ?? baseStepCount;
    if (limit !== null && currentStep >= limit) return;
    const next: RuntimeExclusionRange[] = [];
    if (currentStep > 0) next.push({ start_step: 0, end_step: currentStep, modality_scope: "ALL_MODALITIES" });
    if (summary.tailTrim) next.push(summary.tailTrim);
    next.push(...summary.middleExclusions);
    props.onUpdateExclusions(next);
  };

  const setTailFromCurrent = () => {
    if (!props.onUpdateExclusions || currentStep === null || baseStepCount === null) return;
    const tailStart = currentStep + 1;
    if (tailStart <= summary.keepStart) return;
    const next: RuntimeExclusionRange[] = [];
    if (summary.headTrim) next.push(summary.headTrim);
    next.push(...summary.middleExclusions);
    if (tailStart < baseStepCount) next.push({ start_step: tailStart, end_step: baseStepCount, modality_scope: "ALL_MODALITIES" });
    props.onUpdateExclusions(next);
  };

  return (
    <section
      className={styles.frameTrimCard}
      aria-label="帧级裁剪详情"
      data-excluded={playheadExcluded || undefined}
    >
      <div className={styles.frameTrimCardHeader}>
        <strong>{summary.summaryText}</strong>
        {baseStepCount !== null && summary.keptFrames !== null ? (
          <span>
            保留 {summary.keptFrames} / {baseStepCount} 帧（裁掉 {summary.totalExcludedFrames} 帧）
          </span>
        ) : null}
        {playheadExcluded ? (
          <span className={styles.frameTrimPlayheadBadge} role="status">
            当前第 {currentStep} 帧处于裁剪区间（审核通过后导出将移除）
          </span>
        ) : null}
        {props.mode === "tag-review" ? (
          <small className={styles.frameTrimReviewHint}>
            包含帧级裁剪（裁掉 {summary.totalExcludedFrames} 帧），审核通过后正式生效并在导出时同步裁剪 parquet 与视频
          </small>
        ) : null}
      </div>
      <div className={styles.frameTrimCardActions}>
        {summary.headTrim && props.clock ? (
          <button type="button" onClick={() => jumpToStep(summary.keepStart)}>
            跳至开头保留帧 ({summary.keepStart})
          </button>
        ) : null}
        {summary.tailTrim && props.clock ? (
          <button type="button" onClick={() => jumpToStep(Math.max(0, summary.tailTrim!.start_step - 1))}>
            跳至结尾保留帧 ({Math.max(0, summary.tailTrim.start_step - 1)})
          </button>
        ) : null}
        {props.mode === "annotation" && props.onUpdateExclusions ? (
          <>
            <button
              type="button"
              disabled={props.disabled || currentStep === null}
              onClick={setHeadFromCurrent}
            >
              以当前帧为开头边界
            </button>
            <button
              type="button"
              disabled={props.disabled || currentStep === null || baseStepCount === null}
              onClick={setTailFromCurrent}
            >
              以当前帧为结尾边界
            </button>
            <button
              type="button"
              disabled={props.disabled}
              onClick={() => props.onUpdateExclusions?.([])}
            >
              撤销全部裁剪
            </button>
          </>
        ) : null}
      </div>
    </section>
  );
}

function TagEditorInspectorInner(props: {
  readonly bundle: RuntimeAnnotationBundle;
  readonly clock?: PlaybackClock;
  readonly tagSchemes?: readonly TagScheme[];
  readonly tagSchemesLoading?: boolean;
  readonly selectedTagScheme?: string | null;
  readonly onSelectTagScheme?: (schemeKey: string) => void;
  readonly tags: readonly RuntimeAnnotationTag[];
  readonly selection: StepSelection | null;
  readonly disabled: boolean;
  readonly onChange: (tags: readonly RuntimeAnnotationTag[]) => void;
  readonly onSelectTag: (tag: RuntimeAnnotationTag | null) => void;
  readonly editingId: string | null;
  readonly onDeleteTag: (annotationId: string) => void;
  readonly onUpdateExclusions?: (target: readonly RuntimeExclusionRange[]) => void;
}): JSX.Element {
  const frequencyHz = bundleFrequencyHz(props.bundle);
  const index = useMemo(
    () => buildTagSchemaIndex(props.bundle.schema),
    [props.bundle.schema],
  );
  const rows = useMemo(
    () => intervalHierarchyRows(props.tags, index),
    [index, props.tags],
  );
  const editingTag = props.tags.find(
    (tag) => tag.annotation_id === props.editingId,
  );
  const [localTagScheme, setLocalTagScheme] = useState<string | null>(null);
  const schemes = props.tagSchemes ?? [];
  const captureTags = props.bundle.task.allowed_tags ?? [];
  const existingLabels = useMemo(
    () => props.tags.map((tag) => intervalTagLabel(tag, index)),
    [index, props.tags],
  );
  const preferredSchemeKey = props.onSelectTagScheme
    ? (props.selectedTagScheme ?? null)
    : localTagScheme;
  const effectiveSchemeKey = resolveEffectiveTagSchemeKey(
    schemes,
    captureTags,
    existingLabels,
    preferredSchemeKey,
  );
  const schemeTags =
    effectiveSchemeKey === CAPTURE_SCHEME_OPTION_KEY
      ? captureTags
      : (schemes.find((scheme) => scheme.name === effectiveSchemeKey)?.tags ?? []);
  const editingOriginalLabel = editingTag
    ? intervalTagLabel(editingTag, index)
    : "";
  const availableTags =
    editingOriginalLabel && !schemeTags.includes(editingOriginalLabel)
      ? [editingOriginalLabel, ...schemeTags]
      : schemeTags;
  const [newLabel, setNewLabel] = useState(() =>
    editingTag ? intervalTagLabel(editingTag, index) : "",
  );
  const selectTag = (tag: RuntimeAnnotationTag | null) => {
    if (props.disabled) return;
    props.onSelectTag(tag);
  };
  const parentRow = useMemo(
    () => automaticParentRow(rows, props.selection),
    [props.selection, rows],
  );
  const selectionProblem = (() => {
    if (!props.selection) return "先在下方共享时间轴拖选一个视频片段。";
    if (
      !Number.isInteger(props.selection.startStep) ||
      !Number.isInteger(props.selection.endStep) ||
      props.selection.startStep < 0 ||
      props.selection.startStep >= props.selection.endStep ||
      props.selection.endStep > (props.bundle.task.base_step_count ?? 0)
    )
      return "区间超出视频范围，请重新拖选。";
    return null;
  })();
  const hasEdits = Boolean(
    editingTag &&
      props.selection &&
      (newLabel.trim() !== intervalTagLabel(editingTag, index) ||
        props.selection.startStep !== editingTag.start_step ||
        props.selection.endStep !== editingTag.end_step),
  );
  const addInterval = () => {
    const label = newLabel.trim();
    if (
      !availableTags.includes(label) ||
      !props.selection ||
      selectionProblem ||
      props.disabled ||
      (editingTag && !hasEdits)
    )
      return;
    const boundary = Math.max(1, props.bundle.task.base_step_count ?? 1);
    const startStep = Math.max(
      0,
      Math.min(props.selection.startStep, boundary - 1),
    );
    const endStep = Math.max(
      startStep + 1,
      Math.min(props.selection.endStep, boundary),
    );
    if (editingTag) {
      props.onChange(
        updateIntervalTag(props.tags, editingTag.annotation_id, {
          ...(label !== intervalTagLabel(editingTag, index) ? { label } : {}),
          start_step: startStep,
          end_step: endStep,
        }),
      );
      setNewLabel(label);
      return;
    }
    const annotationId = tagIdentity("tag");
    const tagId = tagIdentity("manual-tag");
    const next: RuntimeAnnotationTag = {
      annotation_id: annotationId,
      tag_id: tagId,
      label,
      parent_annotation_id: parentRow?.tag.annotation_id ?? null,
      path: [...(parentRow?.tag.path ?? []), tagId],
      start_step: startStep,
      end_step: endStep,
      attributes: {},
      relations: [],
      subject: null,
    };
    props.onChange(reconcileTagHierarchy([...props.tags, next]));
    setNewLabel("");
  };

  return (
    <section
      className={styles.timelineTagEditor}
      aria-labelledby="tag-editor-title"
    >
      <header className={styles.timelineTagEditorHeader}>
        <span className={styles.timelineTagEditorIcon}>
          <ListTree aria-hidden="true" size={15} />
        </span>
        <div className={styles.timelineTagEditorTitle}>
          <h2 id="tag-editor-title">多级 Tag</h2>
          <select
            aria-label="编辑已有 Tag"
            disabled={props.disabled || props.tags.length === 0}
            title="选择已有 Tag 后可修改名称、调整区间或删除"
            value={editingTag?.annotation_id ?? ""}
            onChange={(event) =>
              selectTag(
                props.tags.find(
                  (tag) => tag.annotation_id === event.target.value,
                ) ?? null,
              )
            }
          >
            <option value="">
              {editingTag
                ? "＋ 新建 Tag"
                : `编辑已有 Tag（${props.tags.length}）`}
            </option>
            {rows.map(({ tag, depth }) => (
              <option key={tag.annotation_id} value={tag.annotation_id}>
                {`L${depth + 1} · ${intervalTagLabel(tag, index)}${tag.tag_id.startsWith("model-label-") ? "（模型初标）" : ""} · ${stepRange(tag.start_step, tag.end_step, frequencyHz)}`}
              </option>
            ))}
          </select>
        </div>
        {schemes.length > 0 ? (
          <label className={styles.compactTagField} htmlFor="manual-tag-scheme">
            <span>标注方案</span>
            <select
              id="manual-tag-scheme"
              disabled={props.disabled}
              value={effectiveSchemeKey}
              onChange={(event) => {
                const nextKey = event.target.value;
                if (props.onSelectTagScheme) props.onSelectTagScheme(nextKey);
                else setLocalTagScheme(nextKey);
                const nextTags =
                  nextKey === CAPTURE_SCHEME_OPTION_KEY
                    ? captureTags
                    : (schemes.find((item) => item.name === nextKey)?.tags ?? []);
                if (!editingTag && !nextTags.includes(newLabel)) {
                  setNewLabel("");
                }
              }}
            >
              {schemes.map((scheme) => (
                <option key={scheme.name} value={scheme.name}>
                  {`${scheme.name}（${scheme.tags.length}）`}
                </option>
              ))}
              {captureTags.length > 0 ? (
                <option value={CAPTURE_SCHEME_OPTION_KEY}>
                  {`采集方案标签（${captureTags.length}）`}
                </option>
              ) : null}
            </select>
          </label>
        ) : null}
        <label className={styles.compactTagField} htmlFor="manual-tag-label">
          <span>Tag 名称 *</span>
          <select
            id="manual-tag-label"
            disabled={props.disabled || availableTags.length === 0}
            value={availableTags.includes(newLabel) ? newLabel : ""}
            onChange={(event) => setNewLabel(event.target.value)}
          >
            <option value="">
              {props.tagSchemesLoading && availableTags.length === 0
                ? "正在加载标注方案…"
                : availableTags.length
                  ? "选择方案标签"
                  : "请先在标签库配置标注方案"}
            </option>
            {availableTags.map((name) => (
              <option key={name} value={name}>
                {name}
              </option>
            ))}
          </select>
        </label>
        <div
          className={styles.compactSelectedRange}
          data-invalid={Boolean(selectionProblem) || undefined}
          role="status"
        >
          <span>{editingTag ? "正在编辑" : "当前选区"}</span>
          <strong>
            {props.selection
              ? `${props.selection.startStep}–${props.selection.endStep} 步`
              : "拖动时间轴选择"}
          </strong>
          <small>
            {editingTag
              ? (selectionProblem ?? "在橙色选区内拖选可新建子 Tag，拖动下方 Tag 色条可调整原区间")
              : props.selection
                ? parentRow
                  ? `自动 L${parentRow.depth + 2} · 父级 ${intervalTagLabel(parentRow.tag, index)} · ${stepRange(props.selection.startStep, props.selection.endStep, frequencyHz)}`
                  : `自动 L1 · ${stepRange(props.selection.startStep, props.selection.endStep, frequencyHz)}`
                : "拖选后自动分级"}
          </small>
        </div>
        <div className={styles.tagEditorActions}>
          <button
            className={styles.addTagButton}
            disabled={
              !availableTags.includes(newLabel.trim()) ||
              Boolean(selectionProblem) ||
              props.disabled ||
              Boolean(editingTag && !hasEdits)
            }
            type="button"
            onClick={addInterval}
            aria-label={editingTag ? "应用 Tag 修改" : "创建 Tag"}
          >
            {editingTag ? (
              <Check aria-hidden="true" size={14} />
            ) : (
              <Plus aria-hidden="true" size={14} />
            )}
            {editingTag ? "应用修改" : "创建"}
          </button>
          {editingTag ? (
            <>
              <button
                type="button"
                disabled={props.disabled}
                onClick={() => selectTag(null)}
                aria-label="取消编辑 Tag"
              >
                取消
              </button>
              <button
                type="button"
                disabled={props.disabled}
                className={styles.deleteTagButton}
                onClick={() => props.onDeleteTag(editingTag.annotation_id)}
                aria-label="删除 Tag"
              >
                <Trash2 aria-hidden="true" size={14} />
                删除
              </button>
            </>
          ) : null}
        </div>
      </header>
      <FrameTrimSummaryCard
        bundle={props.bundle}
        mode="annotation"
        clock={props.clock}
        disabled={props.disabled}
        onUpdateExclusions={props.onUpdateExclusions}
      />
    </section>
  );
}

function useCurrentStep(clock: PlaybackClock, frequencyHz: number): number {
  // Timeline step boundaries are truncated to whole nanoseconds. Include that
  // fractional-nanosecond remainder when locating a Tag at its exact start.
  const stepAt = (ns: string) =>
    timelineNsToStep((BigInt(ns) + 1n).toString(), frequencyHz);
  const [step, setStep] = useState(() => stepAt(clock.currentNs()));
  useEffect(
    () =>
      clock.subscribe((value) =>
        setStep(timelineNsToStep((BigInt(value) + 1n).toString(), frequencyHz)),
      ),
    [clock, frequencyHz],
  );
  return step;
}

function ReviewInspectorInner(props: {
  readonly bundle: RuntimeAnnotationBundle;
  readonly tags: readonly RuntimeAnnotationTag[];
  readonly clock: PlaybackClock;
  readonly comment: string;
  readonly selectedIssueIds: ReadonlySet<string>;
  readonly onCommentChange: (value: string) => void;
  readonly onToggleIssue: (annotationId: string) => void;
}): JSX.Element {
  const [expanded, setExpanded] = useState(false);
  const detailsId = useId();
  const frequencyHz = bundleFrequencyHz(props.bundle);
  const currentStep = useCurrentStep(props.clock, frequencyHz);
  const schemaIndex = useMemo(
    () => buildTagSchemaIndex(props.bundle.schema),
    [props.bundle.schema],
  );
  const intervalRows = useMemo(
    () => intervalHierarchyRows(props.tags, schemaIndex),
    [props.tags, schemaIndex],
  );
  const activeTag =
    intervalRows
      .filter(
        (row) =>
          row.tag.start_step <= currentStep && currentStep < row.tag.end_step,
      )
      .toSorted(
        (left, right) =>
          right.depth - left.depth ||
          left.tag.end_step -
            left.tag.start_step -
            (right.tag.end_step - right.tag.start_step),
      )[0]?.tag ?? null;
  const currentTag = activeTag ?? props.tags[0] ?? null;
  const currentRow = currentTag
    ? (intervalRows.find(
        (row) => row.tag.annotation_id === currentTag.annotation_id,
      ) ?? null)
    : null;
  const original = resolveOriginalRevision(props.bundle);
  const revised = resolveReviewRevision(props.bundle);
  const originalTag = currentTag
    ? (original?.tags.find(
        (tag) => tag.annotation_id === currentTag.annotation_id,
      ) ?? null)
    : null;
  const originalRow = originalTag
    ? (intervalHierarchyRows(original?.tags ?? [], schemaIndex).find(
        (row) => row.tag.annotation_id === originalTag.annotation_id,
      ) ?? null)
    : null;

  return (
    <section className={styles.inspectorPanel} aria-label="Tag 审核操作">
      <div className={styles.reviewCompactBar}>
        <span
          className={styles.reviewCurrentTag}
          title={
            activeTag ? intervalTagLabel(activeTag, schemaIndex) : undefined
          }
        >
          <ShieldCheck aria-hidden="true" size={14} />
          {activeTag ? intervalTagLabel(activeTag, schemaIndex) : "当前无 Tag"}
        </span>
        <button
          type="button"
          disabled={!activeTag}
          aria-pressed={Boolean(
            activeTag && props.selectedIssueIds.has(activeTag.annotation_id),
          )}
          title={
            activeTag
              ? "标记当前播放位置的 Tag"
              : "播放至 Tag 区间，或展开列表选择问题位置"
          }
          onClick={() =>
            activeTag && props.onToggleIssue(activeTag.annotation_id)
          }
        >
          {activeTag && props.selectedIssueIds.has(activeTag.annotation_id)
            ? "取消当前标记"
            : "标记当前 Tag"}
        </button>
        <span
          className={styles.reviewIssueCount}
          data-has-issues={props.selectedIssueIds.size > 0 || undefined}
        >
          {props.selectedIssueIds.size} 处问题
        </span>
        {props.comment.trim() ? <small>已填写意见</small> : null}
        <button
          type="button"
          className={styles.reviewExpandButton}
          aria-controls={detailsId}
          aria-expanded={expanded}
          aria-label="问题与意见"
          onClick={() => setExpanded((current) => !current)}
        >
          {expanded ? "收起" : "问题与意见"}
          <ChevronRight aria-hidden="true" size={13} />
        </button>
      </div>
      <FrameTrimSummaryCard
        bundle={props.bundle}
        mode="tag-review"
        clock={props.clock}
      />
      <div id={detailsId} hidden={!expanded}>
        <div className={styles.inspectorScroll}>
          <section className={styles.panelSection}>
            <h3>
              标记问题位置
              <span>{props.selectedIssueIds.size} 处</span>
            </h3>
            <p className={styles.reviewIssueHint}>
              可勾选需要修改的 Tag，退回时会附上它们的位置。
            </p>
            {intervalRows.length ? (
              <ul className={styles.reviewIssueList} aria-label="标注问题位置">
                {intervalRows.map((row) => {
                  const selected = props.selectedIssueIds.has(
                    row.tag.annotation_id,
                  );
                  const active =
                    currentTag?.annotation_id === row.tag.annotation_id;
                  const label = intervalTagLabel(row.tag, schemaIndex);
                  return (
                    <li
                      data-active={active || undefined}
                      data-selected={selected || undefined}
                      key={row.tag.annotation_id}
                      style={{ "--tag-depth": row.depth } as CSSProperties}
                    >
                      <label>
                        <input
                          aria-label={`标记问题：${label}，${row.tag.start_step} 到 ${row.tag.end_step} 步`}
                          checked={selected}
                          type="checkbox"
                          onChange={() => {
                            props.clock.seek(
                              stepToTimelineNs(row.tag.start_step, frequencyHz),
                            );
                            props.onToggleIssue(row.tag.annotation_id);
                          }}
                        />
                        <span>
                          <strong>{label}</strong>
                          <small>
                            {row.displayPath.join(" / ")} · [
                            {row.tag.start_step}, {row.tag.end_step})
                          </small>
                        </span>
                        <em>
                          {active ? "当前" : selected ? "有问题" : "正常"}
                        </em>
                      </label>
                    </li>
                  );
                })}
              </ul>
            ) : (
              <p className={styles.emptyText}>
                提交版本中没有可标记的 Tag 区间。
              </p>
            )}
          </section>
          <section className={styles.panelSection}>
            <label className={styles.commentField} htmlFor="tag-review-comment">
              <span>补充审核意见（可选）</span>
              <textarea
                autoComplete="off"
                id="tag-review-comment"
                maxLength={500}
                name="tag-review-comment"
                placeholder="补充说明问题原因或修改要求…"
                value={props.comment}
                onChange={(event) => props.onCommentChange(event.target.value)}
              />
              <output>{props.comment.length} / 500</output>
            </label>
          </section>
          <details className={styles.reviewDetails}>
            <summary>当前 Tag 与版本对比</summary>
            <div className={styles.reviewDetailsContent}>
              <section className={styles.panelSection}>
                <h3>
                  当前时间戳{" "}
                  <code>第 {currentStep.toLocaleString("zh-CN")} 步</code>
                </h3>
                {currentTag ? (
                  <>
                    <PathCrumbs
                      path={
                        currentRow?.displayPath ?? [
                          intervalTagLabel(currentTag, schemaIndex),
                        ]
                      }
                    />
                    <dl className={styles.propertyTable}>
                      <div>
                        <dt>区间</dt>
                        <dd>
                          <code>
                            [{currentTag.start_step}, {currentTag.end_step})
                          </code>
                        </dd>
                      </div>
                      {Object.entries(currentTag.attributes ?? {}).map(
                        ([key, value]) => (
                          <div key={key}>
                            <dt>{key}</dt>
                            <dd>{String(value)}</dd>
                          </div>
                        ),
                      )}
                      {currentTag.relations.map((relation) => (
                        <div
                          key={`${relation.relation_type}:${relation.target.object_id}`}
                        >
                          <dt>{relation.relation_type}</dt>
                          <dd>
                            {relation.target.object_type} /{" "}
                            {relation.target.object_id}
                          </dd>
                        </div>
                      ))}
                    </dl>
                  </>
                ) : (
                  <p className={styles.emptyText}>当前时间戳没有 Tag 区间。</p>
                )}
              </section>
              <section className={styles.panelSection}>
                <h3>
                  <GitCompareArrows aria-hidden="true" size={14} /> 原始 /
                  修订差异
                </h3>
                <div
                  className={styles.diffGrid}
                  role="table"
                  aria-label="原始与修订 Tag 差异"
                >
                  <div role="row">
                    <strong role="columnheader">对比项</strong>
                    <strong role="columnheader">
                      原始 v{original?.revision ?? "—"}
                    </strong>
                    <strong role="columnheader">
                      修订 v{revised?.revision ?? "—"}
                    </strong>
                  </div>
                  <div role="row">
                    <span role="cell">层级路径</span>
                    <span role="cell">
                      {originalRow?.displayPath.join(" / ") ?? "无对应项"}
                    </span>
                    <span role="cell">
                      {currentRow?.displayPath.join(" / ") ?? "无"}
                    </span>
                  </div>
                  <div role="row">
                    <span role="cell">开始步</span>
                    <code role="cell">{originalTag?.start_step ?? "—"}</code>
                    <code role="cell">{currentTag?.start_step ?? "—"}</code>
                  </div>
                  <div role="row">
                    <span role="cell">结束步</span>
                    <code role="cell">{originalTag?.end_step ?? "—"}</code>
                    <code role="cell">{currentTag?.end_step ?? "—"}</code>
                  </div>
                  <div role="row">
                    <span role="cell">属性数</span>
                    <code role="cell">
                      {Object.keys(originalTag?.attributes ?? {}).length}
                    </code>
                    <code role="cell">
                      {Object.keys(currentTag?.attributes ?? {}).length}
                    </code>
                  </div>
                </div>
              </section>
            </div>
          </details>
        </div>
      </div>
    </section>
  );
}

function DataViewInspectorInner(props: {
  readonly bundle: RuntimeAnnotationBundle;
  readonly tags: readonly RuntimeAnnotationTag[];
}): JSX.Element {
  const latest = props.bundle.history.revisions.at(-1);
  return (
    <section
      className={styles.inspectorPanel}
      aria-labelledby="data-view-title"
    >
      <header className={styles.inspectorHeader}>
        <span>
          <GitCompareArrows aria-hidden="true" size={15} />
        </span>
        <div>
          <h2 id="data-view-title">数据查看</h2>
          <small>只读预览 · 固定 Episode / rollout 事实</small>
        </div>
        <em>r{latest?.revision ?? props.bundle.task.current_revision}</em>
      </header>
      <div className={styles.inspectorScroll}>
        <section className={styles.panelSection}>
          <h3>当前数据身份</h3>
          <dl className={styles.propertyTable}>
            <div>
              <dt>标注数据</dt>
              <dd>
                <ResourceLabel
                  kind="annotation_task"
                  id={props.bundle.task.task_id}
                />
              </dd>
            </div>
            <div>
              <dt>Dataset</dt>
              <dd>
                <ResourceLabel
                  kind="dataset"
                  id={props.bundle.task.dataset_id}
                />{" "}
                v{props.bundle.task.dataset_version}
              </dd>
            </div>
            <div>
              <dt>数据基线</dt>
              <dd>{annotationDataLabel(props.bundle.task)}</dd>
            </div>
            <div>
              <dt>步数</dt>
              <dd>{props.bundle.task.base_step_count ?? "未知"}</dd>
            </div>
            <div>
              <dt>标签结构</dt>
              <dd>
                {props.bundle.schema.schema_id} v{props.bundle.schema.version}
              </dd>
            </div>
          </dl>
        </section>
        <section className={styles.panelSection}>
          <h3>当前修订概要</h3>
          <p className={styles.emptyText}>
            {props.tags.length} 个 Tag 区间 · {latest?.operations.length ?? 0}{" "}
            个数据操作。 此状态只读，媒体、数值流和时间轴继续使用同一工作台。
          </p>
        </section>
      </div>
    </section>
  );
}

function RevisionHistoryInspectorInner(props: {
  readonly bundle: RuntimeAnnotationBundle;
  readonly selectedRevision: number | null;
  readonly disabled: boolean;
  readonly onSelectRevision: (revision: number) => void;
}): JSX.Element {
  const revisions = props.bundle.history.revisions.toSorted(
    (left, right) => right.revision - left.revision,
  );
  return (
    <section
      className={styles.inspectorPanel}
      aria-labelledby="revision-history-title"
    >
      <header className={styles.inspectorHeader}>
        <span>
          <RotateCcw aria-hidden="true" size={15} />
        </span>
        <div>
          <h2 id="revision-history-title">不可变数据修订</h2>
          <small>查看历史 · 选择旧修订并追加安全回退</small>
        </div>
        <em>{revisions.length} 个版本</em>
      </header>
      <div className={styles.inspectorScroll}>
        <ol
          className={styles.revisionHistoryList}
          aria-label="不可变数据修订历史"
        >
          {revisions.map((revision) => {
            const current =
              revision.revision === props.bundle.task.current_revision;
            return (
              <li data-current={current || undefined} key={revision.revision}>
                <button
                  aria-pressed={props.selectedRevision === revision.revision}
                  disabled={props.disabled || current}
                  type="button"
                  onClick={() => props.onSelectRevision(revision.revision)}
                >
                  <span>
                    <strong>r{revision.revision}</strong>
                    <small>{current ? "当前版本" : "历史版本"}</small>
                  </span>
                  <span>
                    {revision.origin} · {revision.author_id}
                    <small>
                      {revision.tags.length} Tags · {revision.operations.length}{" "}
                      数据操作
                    </small>
                  </span>
                  <time dateTime={revision.created_at}>
                    {revision.created_at
                      ? displayRevisionTime(revision.created_at)
                      : "时间未提供"}
                  </time>
                </button>
              </li>
            );
          })}
        </ol>
      </div>
    </section>
  );
}

function PreSubmitCheckPanelInner(props: {
  readonly state: Exclude<
    PreSubmitCheckState,
    { readonly status: "idle" | "passed" }
  >;
}): JSX.Element {
  if (props.state.status === "checking") {
    return (
      <section
        className={styles.preSubmitCheck}
        aria-labelledby="pre-submit-check-title"
        role="status"
      >
        <h3 id="pre-submit-check-title">
          <LoaderCircle
            aria-hidden="true"
            className={styles.loadingIcon}
            size={15}
          />
          提交前检查
        </h3>
        <p>正在检查当前已保存草稿，请稍候…</p>
      </section>
    );
  }
  if (props.state.status === "error") {
    return (
      <section
        className={styles.preSubmitCheck}
        aria-labelledby="pre-submit-check-title"
        data-status="error"
        role="alert"
      >
        <h3 id="pre-submit-check-title">
          <CircleAlert aria-hidden="true" size={15} />
          提交前检查
        </h3>
        <p>提交前检查失败，请稍后重试</p>
      </section>
    );
  }
  return (
    <section
      className={styles.preSubmitCheck}
      aria-labelledby="pre-submit-check-title"
      data-status="failed"
      role="alert"
    >
      <h3 id="pre-submit-check-title">
        <CircleAlert aria-hidden="true" size={15} />
        提交前检查未通过
      </h3>
      <p>请根据阻断项修改标注并保存，然后重新提交审核。</p>
      <CheckList checks={props.state.checks} />
    </section>
  );
}

export const TagEditorInspector = memo(TagEditorInspectorInner);
export const ReviewInspector = memo(ReviewInspectorInner);
export const DataViewInspector = memo(DataViewInspectorInner);
export const RevisionHistoryInspector = memo(RevisionHistoryInspectorInner);
export const PreSubmitCheckPanel = memo(PreSubmitCheckPanelInner);
