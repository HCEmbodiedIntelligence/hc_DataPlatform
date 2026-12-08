import { useQuery } from "@tanstack/react-query";
import { z } from "zod";
import { request } from "../../../shared/api/http-client";
import { parseWire } from "../../../shared/api/validate";
import { useShellStore } from "../../../shared/scope/shell-store";

const autoQualityProblemSchema = z
  .object({
    schema_version: z.literal("auto-quality-problem/v1"),
    id: z.string().regex(/^qc_[0-9a-f]{32}$/u),
    source: z.literal("AUTO_QC"),
    collection_task_id: z.string().nullish(),
    source_file_name: z.string().nullish(),
    discarded: z.boolean().optional(),
    progress: z.enum(["OPEN", "IN_PROGRESS", "RESOLVED", "DISCARDED"]).optional(),
    session_id: z.string().min(1).nullable(),
    source_import_id: z.string().min(1).nullish(),
    source_episode_index: z.number().int().nonnegative().nullish(),
    recording_id: z.string().min(1).nullish(),
    recording_episode_id: z.string().min(1).nullish(),
    rollout_id: z.string().min(1),
    data_package_id: z.string().min(1).nullable(),
    status: z.enum(["RISK", "REJECT"]),
    severity: z.enum(["HIGH", "CRITICAL"]),
    start_ns: z.string().regex(/^(?:0|[1-9][0-9]*)$/u),
    end_ns: z.string().regex(/^[1-9][0-9]*$/u),
    message: z.string().min(1).max(1_000),
    finding_count: z.number().int().positive(),
    finding_codes: z.array(z.string().min(1)).min(1),
    topics: z.array(z.string().min(1)).min(1),
    report_sha256: z.string().regex(/^[0-9a-f]{64}$/u),
    updated_at: z.iso.datetime({ offset: true }),
  });

const autoQualityProblemListSchema = z
  .object({
    schema_version: z.literal("auto-quality-problem-list/v1"),
    items: z.array(autoQualityProblemSchema),
    total: z.number().int().nonnegative(),
  });

export interface AutoQualityProblem {
  readonly id: string;
  readonly source: "AUTO_QC";
  readonly collectionTaskId?: string | null;
  readonly sourceFileName?: string | null;
  readonly discarded?: boolean;
  readonly progress?: "OPEN" | "IN_PROGRESS" | "RESOLVED" | "DISCARDED";
  readonly sessionId: string | null;
  readonly sourceImportId: string | null;
  readonly sourceEpisodeIndex: number | null;
  readonly recordingId?: string | null;
  readonly recordingEpisodeId?: string | null;
  readonly rolloutId: string;
  readonly dataPackageId: string | null;
  readonly status: "RISK" | "REJECT";
  readonly severity: "HIGH" | "CRITICAL";
  readonly startNs: string;
  readonly endNs: string;
  readonly message: string;
  readonly findingCount: number;
  readonly findingCodes: readonly string[];
  readonly topics: readonly string[];
  readonly reportSha256: string;
  readonly updatedAt: string;
}

export function progressNotice(problem: AutoQualityProblem) {
  if (problem.progress === "IN_PROGRESS") return "处理中 · 可查看历史质检报告";
  if (problem.progress === "RESOLVED") return "已处理完成";
  return "已丢弃 · 原始数据已保留";
}

export function useAutoQualityProblems(allowed = true) {
  const scope = useShellStore((state) => state.scope);
  return useQuery<{ readonly items: readonly AutoQualityProblem[]; readonly total: number }>({
    queryKey: [
      "quality-problems",
      scope?.organizationId,
      scope?.projectId,
      scope?.regionCode,
    ],
    enabled: allowed && Boolean(scope?.projectId && scope.regionCode),
    staleTime: 30_000,
    refetchInterval: (query) => {
      if (query.state.error) return false;
      return query.state.data?.items.some((item) => item.progress === "IN_PROGRESS")
        ? 30_000
        : false;
    },
    queryFn: async ({ signal }): Promise<{ readonly items: readonly AutoQualityProblem[]; readonly total: number }> => {
      const path = `/projects/${encodeURIComponent(scope!.projectId!)}/regions/${encodeURIComponent(scope!.regionCode!)}/quality-problems`;
      const wire = parseWire(
        autoQualityProblemListSchema,
        await request<unknown>({
          method: "GET",
          path,
          scope: scope!,
          signal,
          query: { includeDiscarded: true, includeProgress: true },
        }),
        {
          endpoint: "listAutoQualityProblems",
          schemaVersion: "auto-quality-problem-list/v1",
        },
      );
      return {
        items: wire.items.map(
          (item): AutoQualityProblem => ({
            id: item.id,
            source: item.source,
            collectionTaskId: item.collection_task_id ?? null,
            sourceFileName: item.source_file_name ?? null,
            discarded: item.discarded ?? false,
            progress: item.progress ?? (item.discarded ? "DISCARDED" : "OPEN"),
            sessionId: item.session_id,
            sourceImportId: item.source_import_id ?? null,
            sourceEpisodeIndex: item.source_episode_index ?? null,
            recordingId: item.recording_id ?? null,
            recordingEpisodeId: item.recording_episode_id ?? null,
            rolloutId: item.rollout_id,
            dataPackageId: item.data_package_id,
            status: item.status,
            severity: item.severity,
            startNs: item.start_ns,
            endNs: item.end_ns,
            message: item.message,
            findingCount: item.finding_count,
            findingCodes: item.finding_codes,
            topics: item.topics,
            reportSha256: item.report_sha256,
            updatedAt: item.updated_at,
          }),
        ),
        total: wire.total,
      };
    },
  });
}
