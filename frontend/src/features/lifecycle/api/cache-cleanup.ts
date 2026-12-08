import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { domainErrorFromResponse } from "../../../shared/api/http-client";
import { makeQueryKey } from "../../../shared/api/query-keys";
import { getRuntimeConfig } from "../../../shared/config/runtime";
import type { Scope } from "../../../shared/scope/model";
import { getShellState, useShellStore } from "../../../shared/scope/shell-store";

export type CacheCleanupCategoryKey =
  | "qc_failed"
  | "retired_episodes"
  | "preview_and_deliveries"
  | "processing"
  | "superseded_batches";

export interface CacheCleanupCategoryPreview {
  readonly category: CacheCleanupCategoryKey;
  readonly label: string;
  readonly reclaimable_bytes: number;
  readonly object_count: number;
  readonly item_count: number;
  readonly policy_enabled: boolean;
  readonly minimum_age_days?: number | null;
  readonly description: string;
}

export interface CacheCleanupPreview {
  readonly project_id: string;
  readonly generated_at: string;
  readonly total_reclaimable_bytes: number;
  readonly total_object_count: number;
  readonly categories: readonly CacheCleanupCategoryPreview[];
}

export interface CacheCleanupRunResponse {
  readonly project_id: string;
  readonly executed_at: string;
  readonly reclaimed_bytes: number;
  readonly deleted_objects: number;
  readonly retired_episodes_cleaned: number;
  readonly audit_events_recorded: number;
  readonly duration_ms: number;
  readonly summary: string;
}

type LifecycleScope = Scope & { readonly projectId: string };

function useProjectScope(): LifecycleScope | null {
  return useShellStore((state) =>
    state.scope?.projectId ? (state.scope as LifecycleScope) : null,
  );
}

function buildCleanupUrl(projectId: string, suffix: "preview" | ":run"): string {
  const base = getRuntimeConfig().apiBaseUrl.replace(/\/+$/, "");
  const root = `${base}/projects/${encodeURIComponent(projectId)}/storage/cache-cleanup`;
  return suffix === "preview" ? `${root}/preview` : `${root}:run`;
}

function buildHeaders(scope: LifecycleScope): Headers {
  const shell = getShellState();
  const headers = new Headers({
    Accept: "application/json",
    "Accept-Language": "zh-CN",
  });
  if (shell.sessionToken) {
    headers.set("Authorization", `Bearer ${shell.sessionToken}`);
  }
  if (scope.organizationId) {
    headers.set("X-Organization-Id", scope.organizationId);
  }
  if (scope.projectId) {
    headers.set("X-Project-Id", scope.projectId);
  }
  if (scope.regionCode) {
    headers.set("X-Region-Code", scope.regionCode);
  }
  return headers;
}

async function fetchJson<T>(
  method: "GET" | "POST",
  url: string,
  scope: LifecycleScope,
  signal?: AbortSignal,
): Promise<T> {
  const response = await globalThis.fetch(url, {
    method,
    headers: buildHeaders(scope),
    signal,
  });
  const text = await response.text();
  let parsed: unknown = null;
  if (text) {
    try {
      parsed = JSON.parse(text);
    } catch {
      parsed = text;
    }
  }
  if (!response.ok) {
    throw domainErrorFromResponse(response.status, parsed, response.headers);
  }
  return parsed as T;
}

export async function fetchCacheCleanupPreview(
  scope: LifecycleScope,
  signal?: AbortSignal,
): Promise<CacheCleanupPreview> {
  return fetchJson<CacheCleanupPreview>(
    "GET",
    buildCleanupUrl(scope.projectId, "preview"),
    scope,
    signal,
  );
}

export async function runCacheCleanup(
  scope: LifecycleScope,
): Promise<CacheCleanupRunResponse> {
  return fetchJson<CacheCleanupRunResponse>(
    "POST",
    buildCleanupUrl(scope.projectId, ":run"),
    scope,
  );
}

export function useCacheCleanupPreview(enabled: boolean) {
  const scope = useProjectScope();
  return useQuery({
    queryKey: makeQueryKey("storage", "cache-cleanup-preview", {
      organizationId: scope?.organizationId,
      projectId: scope?.projectId,
      regionCode: scope?.regionCode,
    }),
    queryFn: ({ signal }) => fetchCacheCleanupPreview(scope!, signal),
    enabled: enabled && scope !== null,
    staleTime: 30_000,
  });
}

export function useRunCacheCleanup() {
  const scope = useProjectScope();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => runCacheCleanup(scope!),
    onSuccess: async () => {
      if (!scope) return;
      await Promise.all([
        queryClient.invalidateQueries({
          queryKey: makeQueryKey("storage", "cache-cleanup-preview", {
            organizationId: scope.organizationId,
            projectId: scope.projectId,
            regionCode: scope.regionCode,
          }),
        }),
        queryClient.invalidateQueries({
          queryKey: makeQueryKey("storage", "task-usage", {
            projectId: scope.projectId,
          }),
        }),
        queryClient.invalidateQueries({
          predicate: (query) =>
            query.queryKey.includes("lifecycle") && query.queryKey.includes("audit"),
        }),
      ]);
    },
  });
}
