import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { z } from "zod";
import type { Scope } from "../../../shared/scope/model";
import type { components } from "../../../shared/api/generated/platform";
import { createDomainError } from "../../../shared/api/domain-error";
import { request } from "../../../shared/api/http-client";
import { makeQueryKey } from "../../../shared/api/query-keys";
import { parseWire } from "../../../shared/api/validate";
import { useShellStore } from "../../../shared/scope/shell-store";

export type LifecyclePolicy = components["schemas"]["LifecyclePolicy"];
export type LifecyclePolicyPage = components["schemas"]["LifecyclePolicyPage"];
export type LifecycleAuditEvent = components["schemas"]["LifecycleAuditEvent"];
export type LifecycleAuditPage = components["schemas"]["LifecycleAuditPage"];
export type LifecyclePolicyCommand =
  components["schemas"]["CreateLifecyclePolicy"];
export type BusinessCapacityCategory =
  components["schemas"]["BusinessCapacityCategory"];
export type ObjectRole = components["schemas"]["ObjectRole"];
export type LifecyclePolicyAction =
  components["schemas"]["LifecyclePolicyAction"];
type LifecycleScope = Scope & { readonly projectId: string };

const id = z.string().min(1).max(256);
const instant = z.string().datetime({ offset: true });
const businessCategory = z.enum([
  "RAW",
  "ANNOTATION_COMPLETE",
  "PENDING_ANNOTATION",
  "ISSUE_DATA",
]);
const objectRole = z.enum([
  "RAW",
  "MANIFEST",
  "PUBLISHED_MANIFEST",
  "REBUILDABLE_DERIVATIVE",
  "OTHER",
]);
const policyAction = z.enum([
  "RETAIN",
  "REVIEW_EXPIRATION",
  "ARCHIVE",
  "TRANSITION_TO_COLD",
  "CLEAN_REBUILDABLE_CACHE",
  "CLEAN_PROCESSING_CACHE",
  "CLEAN_RECORDING_PREVIEWS",
  "CLEAN_EPISODE_PREVIEWS",
  "CLEAN_EXPORT_ARCHIVES",
  "CLEAN_PROCESSING_STAGING",
  "CLEAN_MEDIA_STAGING",
  "CLEAN_OSS_TEST_COPIES",
  "CLEAN_INVENTORY_DETAILS",
  "CLEAN_INVENTORY_HISTORY",
  "CLEAN_SUPERSEDED_MCAP_BATCHES",
]);
const policyState = z.enum(["DRAFT", "ENABLED", "PAUSED"]);
const pageInfo = z
  .object({
    has_next_page: z.boolean(),
    has_previous_page: z.boolean(),
    start_cursor: z.string().nullable().optional(),
    end_cursor: z.string().nullable().optional(),
  });

export const lifecyclePolicyWireSchema: z.ZodType<LifecyclePolicy> = z
  .object({
    policy_id: id,
    project_id: id,
    name: z.string().min(1).max(256),
    business_category: businessCategory,
    object_role: objectRole,
    action: policyAction,
    minimum_age_days: z.number().int().min(0).max(36_500),
    priority: z.number().int().min(0).max(10_000),
    state: policyState,
    version: z.number().int().positive(),
    etag: z.string().min(1),
    created_at: instant,
    updated_at: instant,
  })
  .superRefine((value, context) => {
    if (
      value.action.startsWith("CLEAN_") &&
      value.object_role !== "REBUILDABLE_DERIVATIVE"
    ) {
      context.addIssue({
        code: "custom",
        path: ["object_role"],
        message: "cleanup target is not rebuildable",
      });
    }
  });

export const lifecyclePolicyPageWireSchema: z.ZodType<LifecyclePolicyPage> = z
  .object({
    project_id: id,
    items: z.array(lifecyclePolicyWireSchema),
    page_info: pageInfo,
  });

export const lifecycleAuditEventWireSchema: z.ZodType<LifecycleAuditEvent> = z
  .object({
    audit_id: id,
    project_id: id,
    policy_id: id,
    actor_id: id,
    action: z.string().min(1),
    before_digest: z.string().nullable().optional(),
    after_digest: z.string().nullable().optional(),
    request_id: id,
    details: z
      .record(
        z.string(),
        z.union([z.string(), z.number(), z.boolean(), z.null()]),
      )
      .optional(),
    occurred_at: instant,
  });

export const lifecycleAuditPageWireSchema: z.ZodType<LifecycleAuditPage> = z
  .object({
    project_id: id,
    items: z.array(lifecycleAuditEventWireSchema),
    page_info: pageInfo,
  });

function useProjectScope(): LifecycleScope | null {
  return useShellStore((state) =>
    state.scope?.projectId ? (state.scope as LifecycleScope) : null,
  );
}

function storageRoot(projectId: string): string {
  return `/projects/${encodeURIComponent(projectId)}/storage`;
}

function ensureProject<T extends { readonly project_id: string }>(
  value: T,
  projectId: string,
): T {
  const items =
    "items" in value && Array.isArray(value.items)
      ? (value.items as readonly Record<string, unknown>[])
      : [];
  if (
    value.project_id !== projectId ||
    items.some((item) => "project_id" in item && item.project_id !== projectId)
  ) {
    throw createDomainError({
      code: "CONTRACT_MISMATCH",
      message: "生命周期响应与当前项目不匹配。",
      fieldErrors: [],
      operationErrors: [],
      blockedReasons: [],
      requestId: null,
      retryable: false,
      httpStatus: null,
    });
  }
  return value;
}

export interface LifecyclePolicyFilters {
  readonly q?: string;
  readonly state?: LifecyclePolicy["state"];
  readonly object_role?: ObjectRole;
}

function normalizePolicyFilters(filters?: LifecyclePolicyFilters) {
  const q = filters?.q?.trim();
  return {
    ...(q ? { q } : {}),
    ...(filters?.state ? { state: filters.state } : {}),
    ...(filters?.object_role ? { object_role: filters.object_role } : {}),
  };
}

export const lifecycleQueryKeys = {
  policies: (
    projectId: string,
    cursor: string | undefined,
    limit: number,
    filters?: LifecyclePolicyFilters,
  ) =>
    makeQueryKey("lifecycle", "policies", {
      projectId,
      cursor,
      limit,
      ...normalizePolicyFilters(filters),
    }),
  audit: (projectId: string, cursor: string | undefined, limit: number) =>
    makeQueryKey("lifecycle", "audit", { projectId, cursor, limit }),
} as const;

export function useLifecyclePolicies(
  cursor: string | undefined,
  limit: number,
  enabled = true,
  filters?: LifecyclePolicyFilters,
) {
  const scope = useProjectScope();
  const projectId = scope?.projectId ?? null;
  const normalizedFilters = normalizePolicyFilters(filters);
  return useQuery({
    queryKey: projectId
      ? lifecycleQueryKeys.policies(projectId, cursor, limit, normalizedFilters)
      : ["lifecycle", "policies", "disabled"],
    enabled: enabled && projectId !== null,
    placeholderData: keepPreviousData,
    queryFn: async ({ signal }) => {
      const endpoint = `${storageRoot(projectId!)}/lifecycle-policies`;
      const raw = await request<unknown>({
        method: "GET",
        path: endpoint,
        scope: scope!,
        query: { cursor, limit, ...normalizedFilters },
        signal,
      });
      return ensureProject(
        parseWire(lifecyclePolicyPageWireSchema, raw, {
          endpoint: "listLifecyclePolicies",
        }),
        projectId!,
      );
    },
  });
}

export function useLifecycleAudit(
  cursor: string | undefined,
  limit: number,
  enabled = true,
) {
  const scope = useProjectScope();
  const projectId = scope?.projectId ?? null;
  return useQuery({
    queryKey: projectId
      ? lifecycleQueryKeys.audit(projectId, cursor, limit)
      : ["lifecycle", "audit", "disabled"],
    enabled: enabled && projectId !== null,
    queryFn: async ({ signal }) => {
      const endpoint = `${storageRoot(projectId!)}/lifecycle-audit`;
      const raw = await request<unknown>({
        method: "GET",
        path: endpoint,
        scope: scope!,
        query: { cursor, limit },
        signal,
      });
      return ensureProject(
        parseWire(lifecycleAuditPageWireSchema, raw, {
          endpoint: "listLifecycleAudit",
        }),
        projectId!,
      );
    },
  });
}

function useInvalidateLifecycle() {
  const queryClient = useQueryClient();
  return () => queryClient.invalidateQueries({ queryKey: ["lifecycle"] });
}

export interface CreatePolicyIntent {
  readonly command: LifecyclePolicyCommand;
  readonly idempotencyKey: string;
}

export function useCreateLifecyclePolicy() {
  const scope = useProjectScope();
  const projectId = scope?.projectId ?? null;
  const invalidate = useInvalidateLifecycle();
  return useMutation({
    mutationFn: async ({ command, idempotencyKey }: CreatePolicyIntent) => {
      const endpoint = `${storageRoot(projectId!)}/lifecycle-policies`;
      const raw = await request<unknown>({
        method: "POST",
        path: endpoint,
        scope: scope!,
        body: command,
        idempotencyKey,
      });
      return ensureProject(
        parseWire(lifecyclePolicyWireSchema, raw, {
          endpoint: "createLifecyclePolicy",
        }),
        projectId!,
      );
    },
    onSuccess: invalidate,
  });
}

export interface UpdatePolicyIntent extends CreatePolicyIntent {
  readonly policyId: string;
  readonly etag: string;
}

export function useUpdateLifecyclePolicy() {
  const scope = useProjectScope();
  const projectId = scope?.projectId ?? null;
  const invalidate = useInvalidateLifecycle();
  return useMutation({
    mutationFn: async ({
      policyId,
      etag,
      command,
      idempotencyKey,
    }: UpdatePolicyIntent) => {
      const endpoint = `${storageRoot(projectId!)}/lifecycle-policies/${encodeURIComponent(policyId)}`;
      const raw = await request<unknown>({
        method: "PUT",
        path: endpoint,
        scope: scope!,
        body: command,
        ifMatch: etag,
        idempotencyKey,
      });
      return ensureProject(
        parseWire(lifecyclePolicyWireSchema, raw, {
          endpoint: "updateLifecyclePolicy",
        }),
        projectId!,
      );
    },
    onSuccess: invalidate,
  });
}

export interface PolicyStateIntent {
  readonly policyId: string;
  readonly etag: string;
  readonly idempotencyKey: string;
}

function usePolicyStateMutation(action: "enable" | "pause") {
  const scope = useProjectScope();
  const projectId = scope?.projectId ?? null;
  const invalidate = useInvalidateLifecycle();
  return useMutation({
    mutationFn: async ({
      policyId,
      etag,
      idempotencyKey,
    }: PolicyStateIntent) => {
      const endpoint = `${storageRoot(projectId!)}/lifecycle-policies/${encodeURIComponent(policyId)}/${action}`;
      const raw = await request<unknown>({
        method: "POST",
        path: endpoint,
        scope: scope!,
        ifMatch: etag,
        idempotencyKey,
      });
      return ensureProject(
        parseWire(lifecyclePolicyWireSchema, raw, {
          endpoint:
            action === "enable"
              ? "enableLifecyclePolicy"
              : "pauseLifecyclePolicy",
        }),
        projectId!,
      );
    },
    onSuccess: invalidate,
  });
}

export function useEnableLifecyclePolicy() {
  return usePolicyStateMutation("enable");
}

export function usePauseLifecyclePolicy() {
  return usePolicyStateMutation("pause");
}

export function useDeleteLifecyclePolicy() {
  const scope = useProjectScope();
  const projectId = scope?.projectId ?? null;
  const invalidate = useInvalidateLifecycle();
  return useMutation({
    mutationFn: ({ policyId, etag, idempotencyKey }: PolicyStateIntent) =>
      request<void>({
        method: "DELETE",
        path: `${storageRoot(projectId!)}/lifecycle-policies/${encodeURIComponent(policyId)}`,
        scope: scope!,
        ifMatch: etag,
        idempotencyKey,
      }),
    onSuccess: invalidate,
  });
}

export {
  fetchCacheCleanupPreview,
  runCacheCleanup,
  useCacheCleanupPreview,
  useRunCacheCleanup,
  type CacheCleanupCategoryKey,
  type CacheCleanupCategoryPreview,
  type CacheCleanupPreview,
  type CacheCleanupRunResponse,
} from "./cache-cleanup";
