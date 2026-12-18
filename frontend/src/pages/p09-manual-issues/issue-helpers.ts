import { isDatasetId } from "../../entities/dataset";
import { isDatasetVersionId } from "../../entities/dataset-version";
import { isEpisodeId } from "../../entities/episode";
import type {
  ManualIssueDiscoverySource,
  ManualIssueListItem,
  ManualIssueSeverity,
  ManualIssueType,
} from "../../entities/manual-issue";
import type { AutoQualityProblem } from "../../features/cleaning/api";
import {
  manualIssuesQueryCodec,
  routes as cleaningRoutes,
} from "../../features/cleaning/routing";
import { routes as datasetRoutes } from "../../features/datasets/model/routing";
import { isDomainError } from "../../shared/api/domain-error";
import { formatEffectiveDuration } from "../../shared/lib/metric-presentation";
import {
  qualityFindingText,
  qualityProblemDescription,
  qualityProblemSummary,
} from "../../shared/lib/quality-presentation";
import { withinTimeRange } from "../../shared/lib/time-range";
import type { PageStateKind } from "../../shared/ui";

export type DialogState =
  | { readonly kind: "triage"; readonly issue: ManualIssueListItem }
  | { readonly kind: "resolve"; readonly issue: ManualIssueListItem }
  | null;

export type WorkView = "discarded" | "untriaged" | "working" | "resolved" | "all";

export type ProblemDataRow = {
  readonly kind: "manual" | "auto";
  readonly id: string;
  readonly issueType: ManualIssueType;
  readonly severity: ManualIssueSeverity;
  readonly status: ManualIssueListItem["status"];
  readonly assignee: ManualIssueListItem["assignee"];
  readonly startNs: string;
  readonly endNs: string;
  readonly updatedAt: string;
  readonly discoverySource: ManualIssueDiscoverySource | "AUTO_QC";
  readonly sourceTitle: string;
  readonly sourceSubtitle: string;
  readonly manualIssue: ManualIssueListItem | null;
  readonly autoProblem: AutoQualityProblem | null;
};

export const ISSUE_TYPE_LABELS: Readonly<
  Record<ManualIssueListItem["issueType"], string>
> = {
  POSE_JITTER: "姿态抖动",
  TIMESTAMP_DRIFT: "时间偏移",
  MISSING_FRAME: "画面缺帧",
  STREAM_GAP: "数据流中断",
  CALIBRATION_MISMATCH: "标定不匹配",
  INVALID_MASK: "无效区间",
  OTHER: "其他问题",
};

export const SEVERITY_LABELS: Readonly<Record<ManualIssueSeverity, string>> = {
  CRITICAL: "紧急",
  HIGH: "高",
  MEDIUM: "中",
  LOW: "低",
};

export const DISCOVERY_SOURCE_LABELS: Readonly<
  Record<ProblemDataRow["discoverySource"], string>
> = {
  AUTO_QC: "自动质检",
  DATA_VIEWER: "数据查看",
  ANNOTATOR: "标注员上报",
  REVIEWER: "审核员上报",
};

export const EMPTY_VIEW_TITLES: Readonly<Record<WorkView, string>> = {
  discarded: "当前没有已丢弃的问题",
  untriaged: "当前没有待处理的问题",
  working: "当前没有正在处理的问题",
  resolved: "当前还没有已完成的问题",
  all: "当前范围没有问题数据",
};

export function labelForProblemType(code: string): string {
  if (code.startsWith("manual:")) {
    return ISSUE_TYPE_LABELS[code.slice(7) as ManualIssueType];
  }
  const title = qualityFindingText(code).title;
  return title === "数据质量异常" ? code : title;
}

export function issueTypeFromQuality(problem: AutoQualityProblem): ManualIssueType {
  const codes = problem.findingCodes.join(" ");
  if (/MISSING|REQUIRED_TOPIC/u.test(codes)) return "MISSING_FRAME";
  if (/GAP/u.test(codes)) return "STREAM_GAP";
  if (/TIMESTAMP|FREQUENCY|COVERAGE|OFFSET|STEP_RATIO/u.test(codes))
    return "TIMESTAMP_DRIFT";
  return "OTHER";
}

export function manualProblemRow(issue: ManualIssueListItem): ProblemDataRow {
  return {
    kind: "manual",
    id: issue.id,
    issueType: issue.issueType,
    severity: issue.severity,
    status: issue.status,
    assignee: issue.assignee,
    startNs: issue.source.startNs,
    endNs: issue.source.endNs,
    updatedAt: issue.updatedAt,
    discoverySource: issue.discoverySource,
    sourceTitle: `采集条目 ${issue.source.episodeId}`,
    sourceSubtitle: `数据集 ${issue.source.datasetId}`,
    manualIssue: issue,
    autoProblem: null,
  };
}

export function autoProblemRow(problem: AutoQualityProblem): ProblemDataRow {
  return {
    kind: "auto",
    id: problem.id,
    issueType: issueTypeFromQuality(problem),
    severity: problem.severity,
    status: {
      kind: "known",
      value:
        problem.progress === "DISCARDED"
          ? "RESOLVED"
          : (problem.progress ?? "OPEN"),
    },
    assignee: null,
    startNs: problem.startNs,
    endNs: problem.endNs,
    updatedAt: problem.updatedAt,
    discoverySource: "AUTO_QC",
    sourceTitle: problem.dataPackageId
      ? `采集包 ${problem.dataPackageId}`
      : `Rollout ${problem.rolloutId}`,
    sourceSubtitle: `质检${problem.status === "REJECT" ? "拒绝" : "风险"} · ${problem.findingCount} 项质检发现`,
    manualIssue: null,
    autoProblem: problem,
  };
}

export function statusLabel(issue: Pick<ManualIssueListItem, "status">): string {
  if (issue.status.kind === "unknown") return "新状态（只读）";
  if (issue.status.value === "OPEN") return "待处理问题";
  if (issue.status.value === "IN_PROGRESS") return "处理中";
  return issue.status.value === "DISCARDED" ? "已丢弃" : "已完成";
}

export function severityTone(
  severity: ManualIssueSeverity,
): "neutral" | "danger" | "warning" {
  if (severity === "CRITICAL") return "danger";
  if (severity === "HIGH") return "warning";
  return "neutral";
}

export function formatDuration(startNs: string, endNs: string): string {
  try {
    return formatEffectiveDuration(BigInt(endNs) - BigInt(startNs));
  } catch {
    return "时长未知";
  }
}

export function formatUpdatedAt(value: string): string {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).format(date);
}

export function packageKey(problem: AutoQualityProblem) {
  return JSON.stringify([
    problem.collectionTaskId ?? "",
    problem.dataPackageId ?? problem.rolloutId,
  ]);
}

export function countPackages(
  problems: readonly AutoQualityProblem[],
  progress?: AutoQualityProblem["progress"],
) {
  return new Set(
    problems
      .filter((p) => !progress || p.progress === progress)
      .map(packageKey),
  ).size;
}

export function filteredAutoProblems(
  problems: readonly AutoQualityProblem[],
  search: ReturnType<typeof manualIssuesQueryCodec.parse>,
): readonly AutoQualityProblem[] {
  if (search.datasetId || search.versionId || search.episodeId) return [];
  if (search.assigneeId) return [];
  if (
    search.discoverySource?.length &&
    !search.discoverySource.includes("AUTO_QC")
  )
    return [];
  return problems.filter((problem) => {
    if (!withinTimeRange(problem.updatedAt, search.timeRange)) return false;
    const progress =
      problem.progress ?? (problem.discarded ? "DISCARDED" : "OPEN");
    if (search.discarded && progress !== "DISCARDED") return false;
    if (
      search.status?.length &&
      (progress === "DISCARDED" || !search.status.includes(progress))
    )
      return false;
    const issueType = issueTypeFromQuality(problem);
    if (search.issueType?.length && !search.issueType.includes(issueType))
      return false;
    if (search.severity?.length && !search.severity.includes(problem.severity))
      return false;
    if (search.q) {
      const haystack = [
        problem.sourceFileName,
        problem.collectionTaskId,
        problem.dataPackageId,
        problem.rolloutId,
        problem.message,
        qualityProblemSummary(problem.findingCodes),
        qualityProblemDescription(problem.findingCodes),
        ...problem.findingCodes,
        ...problem.topics,
      ]
        .filter(Boolean)
        .join(" ")
        .toLocaleLowerCase("zh-CN");
      if (!haystack.includes(search.q.toLocaleLowerCase("zh-CN"))) return false;
    }
    return true;
  });
}

function severityRank(value: ManualIssueSeverity): number {
  return { CRITICAL: 4, HIGH: 3, MEDIUM: 2, LOW: 1 }[value];
}

export function sortProblemRows(
  rows: readonly ProblemDataRow[],
  sort: ReturnType<typeof manualIssuesQueryCodec.parse>["sort"],
): readonly ProblemDataRow[] {
  return [...rows].sort((left, right) => {
    if (sort === "severityDesc") {
      const severity =
        severityRank(right.severity) - severityRank(left.severity);
      if (severity) return severity;
    }
    const time =
      new Date(left.updatedAt).getTime() - new Date(right.updatedAt).getTime();
    if (time) return sort === "updatedAtAsc" ? time : -time;
    return left.id.localeCompare(right.id, "en");
  });
}

export function autoProblemHref(
  problem: AutoQualityProblem,
  returnTo: string,
): string | null {
  if (!problem.sessionId) return null;
  return cleaningRoutes.manualIssueRawDiagnostic.build({
    uploadId: problem.sessionId,
    returnTo,
  });
}

export function activeWorkView(
  search: ReturnType<typeof manualIssuesQueryCodec.parse>,
): WorkView | null {
  if (search.discarded) return "discarded";
  const statuses = search.status ?? [];
  if (!search.assigneeId && statuses.length === 1 && statuses[0] === "OPEN")
    return "untriaged";
  if (
    !search.assigneeId &&
    statuses.length === 1 &&
    statuses[0] === "IN_PROGRESS"
  )
    return "working";
  if (!search.assigneeId && statuses.length === 1 && statuses[0] === "RESOLVED")
    return "resolved";
  if (!search.assigneeId && statuses.length === 0) return "all";
  return null;
}

export function mutationKey(): string {
  return (
    globalThis.crypto?.randomUUID?.() ??
    `manual-issue-${Date.now().toString(36)}`
  );
}

export function stateFromError(error: unknown): PageStateKind {
  if (!isDomainError(error)) return "contract-mismatch";
  switch (error.code) {
    case "FORBIDDEN":
    case "UNAUTHENTICATED":
      return "forbidden";
    case "NOT_FOUND":
      return "not-found";
    case "GONE":
      return "gone";
    case "VERSION_CONFLICT":
    case "PRECONDITION_FAILED":
      return "conflict";
    case "RATE_LIMITED":
      return "rate-limited";
    case "NETWORK_ERROR":
      return "offline";
    case "CONTRACT_MISMATCH":
      return "contract-mismatch";
    default:
      return "error";
  }
}

export function requestId(error: unknown): string | null {
  return isDomainError(error) ? error.requestId : null;
}

export function statusTone(
  issue: Pick<ManualIssueListItem, "status">,
): "neutral" | "info" | "success" | "warning" {
  if (issue.status.kind === "unknown") return "warning";
  if (issue.status.value === "RESOLVED") return "success";
  if (issue.status.value === "IN_PROGRESS") return "info";
  return "neutral";
}

export function viewerHref(
  issue: Pick<ManualIssueListItem, "id" | "source">,
  returnTo: string,
): string | null {
  const source = issue.source;
  if (
    !isDatasetId(source.datasetId) ||
    !isDatasetVersionId(source.versionId) ||
    !isEpisodeId(source.episodeId)
  ) {
    return null;
  }
  return datasetRoutes.episodeViewer.build({
    datasetId: source.datasetId,
    versionId: source.versionId,
    episodeId: source.episodeId,
    issueId: issue.id,
    returnTo,
  });
}
