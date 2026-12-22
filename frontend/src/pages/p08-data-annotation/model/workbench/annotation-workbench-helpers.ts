import { isDomainError } from "../../../../shared/api/domain-error";
import type { ManualIssueType } from "../../../../entities/manual-issue";
import {
  createClientMutationId,
  normalizeStepRateHz,
} from "../../../../features/annotation/runtime/contracts";
import type {
  RuntimeAnnotationBundle, RuntimeAnnotationTag, RuntimeReviewDecision,
} from "../../../../features/annotation/runtime/contracts";
import { buildTagSchemaIndex } from "../tagging/tag-validation";
import { findIntervalParent } from "../tagging/tag-editing";
import type { TagReviewCheckResult } from "../tagging/tag-validation";

export interface StepSelection {
  readonly startStep: number;
  readonly endStep: number;
}

export type PendingAction =
  | "create"
  | "reopen"
  | "save"
  | "precheck"
  | "submit"
  | "delete"
  | "restore"
  | "refresh"
  | RuntimeReviewDecision
  | null;
export type DialogDecision =
  | "SUBMIT"
  | "REQUEST_DELETE"
  | "RESTORE"
  | RuntimeReviewDecision
  | null;
export type AnnotationWorkspaceMode =
  | "view"
  | "annotation"
  | "tag-review"
  | "revisions";
export type PreSubmitCheckState =
  | { readonly status: "idle" }
  | {
      readonly status: "checking";
      readonly taskId: string;
      readonly tags: readonly RuntimeAnnotationTag[];
    }
  | {
      readonly status: "failed";
      readonly taskId: string;
      readonly tags: readonly RuntimeAnnotationTag[];
      readonly checks: readonly TagReviewCheckResult[];
    }
  | {
      readonly status: "passed";
      readonly taskId: string;
      readonly tags: readonly RuntimeAnnotationTag[];
      readonly checks: readonly TagReviewCheckResult[];
    }
  | {
      readonly status: "error";
      readonly taskId: string;
      readonly tags: readonly RuntimeAnnotationTag[];
    };

export const idlePreSubmitCheck = { status: "idle" } as const;

export const reviewDecisionLabels: Readonly<Record<RuntimeReviewDecision, string>> = {
  APPROVE: "审核通过",
  NEEDS_REVISION: "退回修改",
  REJECT: "拒绝",
};

export const reportPresets: readonly { label: string; type: ManualIssueType }[] = [
  { label: "停顿过长", type: "OTHER" },
  { label: "动作抖动", type: "POSE_JITTER" },
  { label: "画面缺帧", type: "MISSING_FRAME" },
  { label: "画面遮挡或模糊", type: "OTHER" },
  { label: "动作与画面不同步", type: "TIMESTAMP_DRIFT" },
  { label: "数据中断", type: "STREAM_GAP" },
];

export function displayRevisionTime(value: string | undefined): string {
  if (!value) return "时间未返回";
  const date = new Date(value);
  if (Number.isNaN(date.valueOf())) return value;
  return new Intl.DateTimeFormat("zh-CN", {
    dateStyle: "medium",
    timeStyle: "short",
  }).format(date);
}

export function tagIdentity(prefix = "tag"): string {
  return createClientMutationId(prefix).replaceAll(":", "-");
}


export interface IntervalTagRow {
  readonly tag: RuntimeAnnotationTag;
  readonly depth: number;
  readonly displayPath: readonly string[];
  readonly hasChildren: boolean;
}

export function buildReviewComment(
  issueRows: readonly IntervalTagRow[],
  reviewerComment: string,
): string {
  const note = reviewerComment.trim();
  if (!issueRows.length) return note;
  const issueLines = issueRows.map((row, index) => {
    const path = row.displayPath.join(" / ").slice(0, 300);
    const annotationId = row.tag.annotation_id.slice(0, 200);
    return `${index + 1}. ${path} · 步区间 [${row.tag.start_step}, ${row.tag.end_step}) · 标注 ID ${annotationId}`;
  });
  return [
    `标注问题：${issueRows.length} 处`,
    ...issueLines,
    ...(note ? ["", `补充说明：${note}`] : []),
  ]
    .join("\n")
    .slice(0, 10_000);
}

export function bundleFrequencyHz(bundle: RuntimeAnnotationBundle): number {
  return normalizeStepRateHz(bundle.datasetVersion.frequency_hz);
}

export function stepTime(step: number, frequencyHz: number): string {
  return `${(Math.max(0, step) / frequencyHz).toFixed(2)}s`;
}

export function stepRange(
  startStep: number,
  endStep: number,
  frequencyHz: number,
): string {
  return `${stepTime(startStep, frequencyHz)} – ${stepTime(endStep, frequencyHz)}`;
}

export function intervalTagLabel(
  tag: RuntimeAnnotationTag,
  schemaIndex: ReturnType<typeof buildTagSchemaIndex>,
): string {
  return (
    tag.label?.trim() ||
    schemaIndex.byId.get(tag.tag_id)?.node.display_name ||
    tag.path.at(-1) ||
    tag.tag_id
  );
}

export function intervalHierarchyRows(
  tags: readonly RuntimeAnnotationTag[],
  schemaIndex: ReturnType<typeof buildTagSchemaIndex>,
): readonly IntervalTagRow[] {
  const byId = new Map(tags.map((tag) => [tag.annotation_id, tag]));
  const children = new Map<string | null, RuntimeAnnotationTag[]>();
  for (const tag of tags) {
    const parentId =
      tag.parent_annotation_id && byId.has(tag.parent_annotation_id)
        ? tag.parent_annotation_id
        : null;
    const siblings = children.get(parentId) ?? [];
    siblings.push(tag);
    children.set(parentId, siblings);
  }
  for (const siblings of children.values())
    siblings.sort(
      (left, right) =>
        left.start_step - right.start_step ||
        left.end_step - right.end_step ||
        intervalTagLabel(left, schemaIndex).localeCompare(
          intervalTagLabel(right, schemaIndex),
          "zh-CN",
        ),
    );

  const rows: IntervalTagRow[] = [];
  const visited = new Set<string>();
  const visit = (
    tag: RuntimeAnnotationTag,
    depth: number,
    parentDisplayPath: readonly string[],
  ) => {
    if (visited.has(tag.annotation_id)) return;
    visited.add(tag.annotation_id);
    const label = intervalTagLabel(tag, schemaIndex);
    const displayPath = tag.parent_annotation_id
      ? [...parentDisplayPath, label]
      : tag.label
        ? [label]
        : (schemaIndex.byId.get(tag.tag_id)?.displayPath ?? [label]);
    const childTags = children.get(tag.annotation_id) ?? [];
    rows.push({
      tag,
      depth,
      displayPath,
      hasChildren: childTags.length > 0,
    });
    for (const child of childTags) visit(child, depth + 1, displayPath);
  };
  for (const root of children.get(null) ?? []) visit(root, 0, []);
  for (const tag of tags) visit(tag, 0, []);
  return rows;
}

export function automaticParentRow(
  rows: readonly IntervalTagRow[],
  selection: StepSelection | null,
): IntervalTagRow | null {
  if (!selection) return null;
  const parent = findIntervalParent(
    rows.map(({ tag }) => tag),
    {
      start_step: selection.startStep,
      end_step: selection.endStep,
    },
  );
  return (
    rows.find(({ tag }) => tag.annotation_id === parent?.annotation_id) ?? null
  );
}


export function errorMessage(
  error: unknown,
): { message: string; requestId?: string; conflict: boolean; stateChanged: boolean } | null {
  if (!error) return null;
  if (isDomainError(error)) {
    const stateChanged = error.problemCode === "ANNOTATION_INVALID_STATE";
    return {
      message: `${stateChanged ? "任务已不处于刚才操作所需的状态，请查看最新任务状态后继续。" : error.message}${error.problemCode ? `（问题代码：${error.problemCode}）` : ""}${error.retryable ? "；当前数据已保留，可重试。" : "；当前数据已保留。"}`,
      ...(error.requestId ? { requestId: error.requestId } : {}),
      conflict:
        !stateChanged && (error.code === "VERSION_CONFLICT" ||
        error.code === "PRECONDITION_FAILED"),
      stateChanged,
    };
  }
  return {
    message: `${error instanceof Error ? error.message : "操作未完成。"}；当前数据已保留，可再次尝试。`,
    conflict: false,
    stateChanged: false,
  };
}

