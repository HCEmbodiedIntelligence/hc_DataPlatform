import type { components } from "../../shared/api/generated/platform";
import { request, type RequestOptions } from "../../shared/api/http-client";
import { useShellStore } from "../../shared/scope/shell-store";
import {
  runtimeAnnotationScopeFromShell,
  type RuntimeAnnotationScope,
} from "../annotation/runtime/contracts";

export type ModelScope = RuntimeAnnotationScope;
export type Guide = components["schemas"]["Guide"];
export type Connection = components["schemas"]["ModelConnectionStatus"];
export type InferenceMethod = components["schemas"]["InferenceCommand"]["method"];
export type RunResult = components["schemas"]["InferenceResult"];

export type BatchJobItem = {
  task_id: string;
  status: "queued" | "running" | "done" | "failed" | "cancelled";
  revision?: number | null;
  added?: number | null;
  error?: string | null;
  error_code?: string | null;
  attempts?: number;
};

export type BatchJobStatus = {
  job_id: string;
  created_at: number;
  updated_at?: number | null;
  status: "running" | "done" | "cancelled";
  method: string;
  guide_name?: string | null;
  guide_revision?: number | null;
  tag_scheme?: string | null;
  total: number;
  queued: number;
  running: number;
  succeeded: number;
  failed: number;
  cancelled: number;
  items: BatchJobItem[];
};

export function useModelScope() {
  const active = useShellStore((state) => state.scope);
  return runtimeAnnotationScopeFromShell(active);
}

export function modelRequest<T>(
  scope: ModelScope,
  path: string,
  options: Omit<RequestOptions, "scope" | "path">,
) {
  const base = `/projects/${encodeURIComponent(scope.projectId)}/regions/${encodeURIComponent(scope.regionCode)}/model-annotation`;
  return request<T>({
    ...options,
    scope,
    path: base + path,
    cache: "no-store",
  });
}
