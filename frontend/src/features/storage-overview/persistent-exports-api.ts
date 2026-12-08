import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { domainErrorFromResponse } from "../../shared/api/http-client";
import { makeQueryKey } from "../../shared/api/query-keys";
import { getRuntimeConfig } from "../../shared/config/runtime";
import { getShellState } from "../../shared/scope/shell-store";
import type { CapacityScope } from "./capacity-api";

export interface PersistentExportItem {
  object_key: string;
  filename: string;
  size_bytes: number;
  last_modified: string;
  oss_uri: string;
}

export interface PersistentExportList {
  project_id: string;
  items: PersistentExportItem[];
}

export interface DeletePersistentExportResponse {
  project_id: string;
  object_key: string;
  reclaimed_bytes: number;
}

function buildUrl(projectId: string, objectKey?: string): string {
  const base = getRuntimeConfig().apiBaseUrl.replace(/\/+$/, "");
  const path = `${base}/projects/${encodeURIComponent(projectId)}/storage/persistent-exports`;
  if (objectKey === undefined) return path;
  return `${path}?object_key=${encodeURIComponent(objectKey)}`;
}

function buildHeaders(scope: CapacityScope): Headers {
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
  method: "GET" | "DELETE",
  url: string,
  scope: CapacityScope,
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

export function usePersistentExports(
  scope: CapacityScope | null,
  enabled: boolean,
) {
  return useQuery({
    queryKey: makeQueryKey("storage", "persistent-exports", {
      organizationId: scope?.organizationId,
      projectId: scope?.projectId,
      regionCode: scope?.regionCode,
    }),
    queryFn: ({ signal }) =>
      fetchJson<PersistentExportList>(
        "GET",
        buildUrl(scope!.projectId),
        scope!,
        signal,
      ),
    enabled: enabled && scope !== null,
    staleTime: 30_000,
  });
}

export function useDeletePersistentExport(scope: CapacityScope | null) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (objectKey: string) =>
      fetchJson<DeletePersistentExportResponse>(
        "DELETE",
        buildUrl(scope!.projectId, objectKey),
        scope!,
      ),
    onSuccess: async () => {
      if (!scope) return;
      await Promise.all([
        queryClient.invalidateQueries({
          queryKey: makeQueryKey("storage", "persistent-exports", {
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
      ]);
    },
  });
}
