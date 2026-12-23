import type { components } from "../../../shared/api/generated/platform";
import {
  createClientMutationId,
  type AnnotationWorkbenchMode,
  type RuntimeAnnotationBundle,
} from "./contracts";

export type RuntimeExclusionRange = components["schemas"]["ExclusionRange"];
export type RuntimeAnnotationOperation =
  components["schemas"]["AnnotationOperation"];

function addInterval(
  intervals: readonly RuntimeExclusionRange[],
  startStep: number,
  endStep: number,
): RuntimeExclusionRange[] {
  if (startStep >= endStep) return [...intervals];
  const sorted = [
    ...intervals,
    { start_step: startStep, end_step: endStep, modality_scope: "ALL_MODALITIES" as const },
  ].sort((a, b) => a.start_step - b.start_step || a.end_step - b.end_step);
  const merged: RuntimeExclusionRange[] = [];
  for (const span of sorted) {
    const previous = merged.at(-1);
    if (!previous || span.start_step > previous.end_step) {
      merged.push({
        start_step: span.start_step,
        end_step: span.end_step,
        modality_scope: "ALL_MODALITIES",
      });
    } else {
      merged[merged.length - 1] = {
        start_step: previous.start_step,
        end_step: Math.max(previous.end_step, span.end_step),
        modality_scope: "ALL_MODALITIES",
      };
    }
  }
  return merged;
}

function subtractInterval(
  intervals: readonly RuntimeExclusionRange[],
  startStep: number,
  endStep: number,
): RuntimeExclusionRange[] {
  if (startStep >= endStep) return [...intervals];
  const result: RuntimeExclusionRange[] = [];
  for (const span of intervals) {
    if (endStep <= span.start_step || startStep >= span.end_step) {
      result.push(span);
      continue;
    }
    if (span.start_step < startStep) {
      result.push({
        start_step: span.start_step,
        end_step: startStep,
        modality_scope: "ALL_MODALITIES",
      });
    }
    if (endStep < span.end_step) {
      result.push({
        start_step: endStep,
        end_step: span.end_step,
        modality_scope: "ALL_MODALITIES",
      });
    }
  }
  return result;
}

export function normalizeExclusionsFromOperations(
  revisions: readonly components["schemas"]["AnnotationRevision"][],
  upToRevision: number,
): readonly RuntimeExclusionRange[] {
  let intervals: RuntimeExclusionRange[] = [];
  const ordered = [...revisions]
    .filter((rev) => rev.revision > 0 && rev.revision <= upToRevision)
    .sort((a, b) => a.revision - b.revision);
  for (const rev of ordered) {
    for (const op of rev.operations) {
      if (op.kind === "EXCLUDE") {
        intervals = addInterval(intervals, op.start_step, op.end_step);
      } else {
        intervals = subtractInterval(intervals, op.start_step, op.end_step);
      }
    }
  }
  return intervals;
}

export function resolveEffectiveExclusions(
  bundle: RuntimeAnnotationBundle,
  mode: AnnotationWorkbenchMode,
): readonly RuntimeExclusionRange[] {
  if (mode === "annotation" && bundle.draft) {
    return bundle.draft.effective_exclusions;
  }
  const submission =
    bundle.task.status === "SUBMITTED" &&
    bundle.task.current_submission_id &&
    bundle.task.submitted_revision !== null &&
    bundle.task.submitted_revision !== undefined
      ? bundle.history.submissions.find(
          (item) =>
            item.submission_id === bundle.task.current_submission_id &&
            item.revision === bundle.task.submitted_revision,
        )
      : undefined;
  const targetRevision =
    submission?.revision ??
    bundle.task.approved_revision ??
    bundle.task.current_revision;
  return normalizeExclusionsFromOperations(
    bundle.history.revisions,
    targetRevision,
  );
}

export function isStepExcluded(
  step: number,
  exclusions: readonly RuntimeExclusionRange[],
): boolean {
  return exclusions.some(
    (span) => step >= span.start_step && step < span.end_step,
  );
}

export interface ExclusionSummary {
  readonly totalExcludedFrames: number;
  readonly keptFrames: number | null;
  readonly headTrim: RuntimeExclusionRange | null;
  readonly tailTrim: RuntimeExclusionRange | null;
  readonly middleExclusions: readonly RuntimeExclusionRange[];
  readonly keepStart: number;
  readonly keepEnd: number | null;
  readonly summaryText: string;
}

export function summarizeExclusions(
  exclusions: readonly RuntimeExclusionRange[],
  baseStepCount: number | null | undefined,
  frequencyHz: number,
): ExclusionSummary {
  const ordered = [...exclusions]
    .filter((span) => span.start_step < span.end_step)
    .sort((a, b) => a.start_step - b.start_step || a.end_step - b.end_step);
  const totalExcludedFrames = ordered.reduce(
    (sum, span) => sum + (span.end_step - span.start_step),
    0,
  );
  const total =
    typeof baseStepCount === "number" && baseStepCount > 0
      ? baseStepCount
      : null;
  const headTrim =
    ordered[0]?.start_step === 0 ? ordered[0] : null;
  const last = ordered.at(-1);
  const tailTrim =
    total !== null &&
    last !== undefined &&
    last !== headTrim &&
    last.end_step === total
      ? last
      : null;
  const middleExclusions = ordered.filter(
    (span) => span !== headTrim && span !== tailTrim,
  );
  const keepStart = headTrim ? headTrim.end_step : 0;
  const keepEnd =
    total !== null ? (tailTrim ? tailTrim.start_step : total) : null;
  const keptFrames = total !== null ? Math.max(0, total - totalExcludedFrames) : null;

  const parts: string[] = [];
  if (headTrim) {
    const count = headTrim.end_step - headTrim.start_step;
    parts.push(
      `开头 ${count} 帧 (${(count / frequencyHz).toFixed(2)}s)`,
    );
  }
  if (tailTrim) {
    const count = tailTrim.end_step - tailTrim.start_step;
    parts.push(
      `结尾 ${count} 帧 (${(count / frequencyHz).toFixed(2)}s)`,
    );
  }
  if (middleExclusions.length > 0) {
    const midCount = middleExclusions.reduce(
      (sum, span) => sum + (span.end_step - span.start_step),
      0,
    );
    parts.push(`中间 ${midCount} 帧`);
  }
  const summaryText =
    parts.length > 0 ? `已裁剪：${parts.join("，")}` : "未裁剪";

  return {
    totalExcludedFrames,
    keptFrames,
    headTrim,
    tailTrim,
    middleExclusions,
    keepStart,
    keepEnd,
    summaryText,
  };
}

export function buildExclusionUpdateOperations(
  currentExclusions: readonly RuntimeExclusionRange[],
  targetExclusions: readonly RuntimeExclusionRange[],
  reason = "帧级裁剪：人工调整排除区间",
): readonly RuntimeAnnotationOperation[] {
  const normalize = (list: readonly RuntimeExclusionRange[]) =>
    list
      .filter((span) => span.start_step < span.end_step)
      .sort((a, b) => a.start_step - b.start_step || a.end_step - b.end_step);
  const current = normalize(currentExclusions);
  const target = normalize(targetExclusions);
  if (
    current.length === target.length &&
    current.every(
      (span, i) =>
        span.start_step === target[i]?.start_step &&
        span.end_step === target[i]?.end_step,
    )
  ) {
    return [];
  }
  const batchId = createClientMutationId("trim");
  const ops: RuntimeAnnotationOperation[] = [];
  current.forEach((span, index) => {
    ops.push({
      schema_version: "1",
      operation_id: `${batchId}-restore-${index}`,
      kind: "RESTORE",
      start_step: span.start_step,
      end_step: span.end_step,
      reason: "帧级裁剪：重置旧排除区间",
      modality_scope: "ALL_MODALITIES",
    });
  });
  target.forEach((span, index) => {
    ops.push({
      schema_version: "1",
      operation_id: `${batchId}-exclude-${index}`,
      kind: "EXCLUDE",
      start_step: span.start_step,
      end_step: span.end_step,
      reason,
      modality_scope: "ALL_MODALITIES",
    });
  });
  return ops;
}
