import { z } from "zod";
import { request } from "../../../shared/api/http-client";
import { createDomainError } from "../../../shared/api/domain-error";
import { parseWire } from "../../../shared/api/validate";
import type { DashboardScope } from "../types";
import {
  adaptDashboardActivity,
  adaptDashboardPendingPage,
  adaptDashboardTaskStatus,
} from "./adapter";
import {
  dashboardActivityWireSchema,
  dashboardPendingPageWireSchema,
  dashboardTaskStatusWireSchema,
} from "./schemas";

export type DashboardWindow = Readonly<{ from: string; to: string }>;

function dashboardRoot(scope: DashboardScope): string {
  return `/projects/${encodeURIComponent(scope.projectId)}/dashboard`;
}

function assertDashboardScope(
  actual: Readonly<{ project_id: string; region_code: string }>,
  expected: DashboardScope,
  requestId: string,
): void {
  if (
    actual.project_id === expected.projectId &&
    actual.region_code === expected.regionCode
  )
    return;
  throw createDomainError({
    code: "CONTRACT_MISMATCH",
    message: "工作台响应作用域不匹配",
    fieldErrors: [],
    operationErrors: [],
    blockedReasons: [],
    requestId,
    retryable: false,
    httpStatus: null,
  });
}

const count = z.number().int().nonnegative();
const analyticsSchema = z.object({
  project_id: z.string(),
  region_code: z.string(),
  as_of: z.string().datetime({ offset: true }),
  analytics: z.object({
    buckets: z.array(
      z.object({
        start: z.string().datetime({ offset: true }),
        episodes: count,
        frames: count,
        seconds: z.number().nonnegative(),
      }),
    ),
    affected_packages: count,
    reports: z.record(z.string(), count),
    outcomes: z.record(z.string(), count),
    issues: z.record(z.string(), count),
    model_qc: z
      .object({
        total_checked: count.default(0),
        passed_standard: count.default(0),
        passed_recovery: count.default(0),
        review: count.default(0),
        rejected: count.default(0),
        reject_reasons: z.record(z.string(), count).default({}),
        recent_rejected: z
          .array(
            z.object({
              episode_id: z.string(),
              data_version_id: z.string(),
              dataset_id: z.string(),
              task_id: z.string().nullable().optional(),
              label: z.string(),
              reasons: z.array(z.string()).default([]),
              reasoning: z.string().nullable().optional(),
              checked_at: z.number().nullable().optional(),
              scheme_name: z.string().nullable().optional(),
            }),
          )
          .default([]),
      })
      .nullable()
      .optional(),
  }),
});
export type DashboardAnalytics = z.infer<typeof analyticsSchema>["analytics"];

export async function getDashboardAnalytics(
  scope: DashboardScope,
  window: DashboardWindow,
  signal?: AbortSignal,
  taskId?: string,
) {
  const endpoint = `${dashboardRoot(scope)}/analytics`;
  const raw = await request<unknown>({
    method: "GET",
    path: endpoint,
    query: {
      ...window,
      ...(taskId ? { task_id: taskId } : {}),
      region_code: scope.regionCode,
      timezone: scope.timezone,
    },
    signal,
  });
  const wire = parseWire(analyticsSchema, raw, { endpoint });
  assertDashboardScope(wire, scope, "dashboard-analytics");
  return wire;
}

export async function getDashboardActivity(
  scope: DashboardScope,
  window: DashboardWindow,
  signal?: AbortSignal,
) {
  const endpoint = `${dashboardRoot(scope)}/activity`;
  const raw = await request<unknown>({
    method: "GET",
    path: endpoint,
    query: {
      region_code: scope.regionCode,
      from: window.from,
      to: window.to,
      timezone: scope.timezone,
    },
    ...(signal ? { signal } : {}),
  });
  const wire = parseWire(dashboardActivityWireSchema, raw, { endpoint });
  assertDashboardScope(wire, scope, "dashboard-activity");
  return adaptDashboardActivity(wire);
}

export async function getDashboardTaskStatus(
  scope: DashboardScope,
  taskId?: string,
  signal?: AbortSignal,
) {
  const endpoint = `${dashboardRoot(scope)}/task-status`;
  const raw = await request<unknown>({
    method: "GET",
    path: endpoint,
    query: {
      region_code: scope.regionCode,
      ...(taskId ? { task_id: taskId } : {}),
    },
    ...(signal ? { signal } : {}),
  });
  const wire = parseWire(dashboardTaskStatusWireSchema, raw, { endpoint });
  assertDashboardScope(wire, scope, "dashboard-task-status");
  return adaptDashboardTaskStatus(wire);
}

export async function listDashboardPendingItems(
  scope: DashboardScope,
  window: DashboardWindow,
  input: Readonly<{ limit: 5 | 50; after?: string; before?: string }>,
  signal?: AbortSignal,
) {
  const endpoint = `${dashboardRoot(scope)}/pending-items`;
  const raw = await request<unknown>({
    method: "GET",
    path: endpoint,
    query: {
      region_code: scope.regionCode,
      from: window.from,
      to: window.to,
      timezone: scope.timezone,
      limit: input.limit,
      ...((input.after ?? input.before)
        ? { cursor: input.after ?? input.before }
        : {}),
    },
    ...(signal ? { signal } : {}),
  });
  const wire = parseWire(dashboardPendingPageWireSchema, raw, { endpoint });
  assertDashboardScope(wire, scope, "dashboard-pending");
  return adaptDashboardPendingPage(wire);
}
