import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { request } from "../../shared/api/http-client";
import { makeQueryKey } from "../../shared/api/query-keys";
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

export function persistentExportsQueryKey(scope: CapacityScope | null) {
  return makeQueryKey("storage", "persistent-exports", {
    organizationId: scope?.organizationId,
    projectId: scope?.projectId,
    regionCode: scope?.regionCode,
  });
}

export function usePersistentExports(
  scope: CapacityScope | null,
  enabled: boolean,
) {
  return useQuery({
    queryKey: persistentExportsQueryKey(scope),
    queryFn: ({ signal }) =>
      request<PersistentExportList>({
        method: "GET",
        path: `/projects/${encodeURIComponent(scope!.projectId)}/storage/persistent-exports`,
        scope: scope!,
        signal,
        cache: "no-store",
      }),
    enabled: enabled && scope !== null,
    staleTime: 30_000,
  });
}

export function useDeletePersistentExport(scope: CapacityScope | null) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (objectKey: string) =>
      request<DeletePersistentExportResponse>({
        method: "DELETE",
        path: `/projects/${encodeURIComponent(scope!.projectId)}/storage/persistent-exports`,
        scope: scope!,
        query: { object_key: objectKey },
      }),
    onSuccess: async () => {
      if (!scope) return;
      await Promise.all([
        queryClient.invalidateQueries({
          queryKey: persistentExportsQueryKey(scope),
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
