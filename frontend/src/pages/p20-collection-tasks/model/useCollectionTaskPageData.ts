import { useCallback, useMemo, useRef, useState, type MutableRefObject } from "react";
import {
  keepPreviousData,
  useMutation,
  useQueries,
  useQuery,
  type Query,
  type QueryClient,
} from "@tanstack/react-query";
import { clearDraft, saveDraft } from "../../../features/capture-schemes/model/navigation";
import { isDomainError } from "../../../shared/api/domain-error";
import {
  idleProgressInterval,
  progressRefreshInterval,
} from "../../../features/collection-tasks/progress-polling";
import type {
  BatchCollectionTaskProgressResponse,
  CollectionTask,
  CollectionTaskGateway,
  CollectionTaskProgress,
  CollectionTaskScope,
} from "../../../features/collection-tasks/api";
import type { TaskProgressState } from "../components/CollectionTaskTable";
import { collectionTaskQueryCodec, type CollectionTaskSearch } from "../query-codec";
import {
  matchesCurrentWindow,
  newIdempotencyKey,
  type LifecycleRequest,
  type LifecycleTarget,
  type SaveRequest,
} from "./task-page-helpers";

export function useCollectionTaskPageData({
  gateway,
  scope,
  scopeKey,
  authorizationReady,
  canManage,
  search,
  pageSize,
  queryClient,
  intentStorage,
  setParams,
  showToast,
  returnFocusRef,
  lifecycleAttempt,
  lifecycleSubmitLock,
  setLifecycleTarget,
}: {
  gateway: CollectionTaskGateway;
  scope: CollectionTaskScope | null;
  scopeKey: string;
  authorizationReady: boolean;
  canManage: boolean;
  search: CollectionTaskSearch;
  pageSize: number;
  queryClient: QueryClient;
  intentStorage: string;
  setParams: (next: string | URLSearchParams) => void;
  showToast: (toast: { title: string; message: string; tone: "success" | "error" | "info" | "warning" }) => void;
  returnFocusRef: MutableRefObject<HTMLElement | null>;
  lifecycleAttempt: MutableRefObject<{ taskId: string; etag: string; idempotencyKey: string; action: LifecycleRequest["action"] } | null>;
  lifecycleSubmitLock: MutableRefObject<boolean>;
  setLifecycleTarget: (target: LifecycleTarget | null) => void;
}) {
  const listEnabled = scope !== null && authorizationReady;
  const serverStatus = search.status === "ALL" ? undefined : search.status;

  const list = useQuery({
    queryKey: [
      "collection-tasks",
      scopeKey,
      serverStatus ?? "ALL",
      search.query || null,
      search.notes || null,
      search.cursor ?? "FIRST",
      search.taskId ?? null,
      pageSize,
    ],
    queryFn: async ({ signal }) => {
      if (search.taskId) {
        const { task } = await gateway.detail(
          scope as CollectionTaskScope,
          search.taskId,
          signal,
        );
        return { items: [task], next_cursor: null };
      }
      return gateway.list(
        scope as CollectionTaskScope,
        {
          status: serverStatus,
          ...(search.query ? { q: search.query } : {}),
          ...(search.notes ? { notes: search.notes } : {}),
          limit: pageSize,
          cursor: search.cursor,
        },
        signal,
      );
    },
    enabled: listEnabled,
    placeholderData: search.taskId ? undefined : keepPreviousData,
    retry: false,
  });

  const visibleTasks = useMemo(
    () =>
      (list.data?.items ?? []).filter((task) =>
        matchesCurrentWindow(task, search),
      ),
    [list.data?.items, search],
  );
  const useBatchProgress = Boolean(gateway.batchProgress);
  const visibleTaskIds = useMemo(
    () => visibleTasks.map((task) => task.collection_task_id),
    [visibleTasks],
  );
  const batchProgressQuery = useQuery({
    queryKey: ["collection-task-progress", scopeKey, "batch", ...visibleTaskIds],
    queryFn: ({ signal }) =>
      gateway.batchProgress!(
        scope as CollectionTaskScope,
        visibleTaskIds,
        signal,
      ),
    enabled:
      listEnabled &&
      !list.isPlaceholderData &&
      useBatchProgress &&
      visibleTaskIds.length > 0,
    staleTime: idleProgressInterval,
    refetchInterval: (query: Query<BatchCollectionTaskProgressResponse>) => {
      const items = query.state.data
        ? Object.values(query.state.data.items)
        : [];
      const processing = items.some(
        (item) =>
          (item.captures?.processing_count ?? 0) > 0 ||
          (item.qc.pending_count ?? 0) > 0,
      );
      return progressRefreshInterval(processing, query.state.error);
    },
    refetchIntervalInBackground: false,
    retry: false,
  });
  const progressQueries = useQueries({
    queries: useBatchProgress
      ? []
      : visibleTasks.map((task) => ({
          queryKey: [
            "collection-task-progress",
            scopeKey,
            task.collection_task_id,
          ],
          queryFn: ({ signal }: { signal: AbortSignal }) =>
            gateway.progress(
              scope as CollectionTaskScope,
              task.collection_task_id,
              signal,
            ),
          enabled: listEnabled && !list.isPlaceholderData,
          staleTime: idleProgressInterval,
          refetchInterval: (query: Query<CollectionTaskProgress>) =>
            progressRefreshInterval(
              (query.state.data?.captures?.processing_count ?? 0) > 0 ||
                (query.state.data?.qc.pending_count ?? 0) > 0,
              query.state.error,
            ),
          refetchIntervalInBackground: false,
          retry: false,
        })),
  });
  const progressByTaskId = useMemo(() => {
    if (useBatchProgress) {
      return new Map<string, TaskProgressState>(
        visibleTasks.map((task) => [
          task.collection_task_id,
          {
            data: batchProgressQuery.data?.items[task.collection_task_id],
            pending: batchProgressQuery.isPending,
            error: batchProgressQuery.error ?? undefined,
            retry: () => void batchProgressQuery.refetch(),
          },
        ]),
      );
    }
    return new Map<string, TaskProgressState>(
      visibleTasks.map((task, index) => {
        const progress = progressQueries[index];
        return [
          task.collection_task_id,
          {
            data: progress?.data,
            pending: progress?.isPending ?? true,
            error: progress?.error ?? undefined,
            retry: progress ? () => void progress.refetch() : undefined,
          },
        ];
      }),
    );
  }, [
    batchProgressQuery.data,
    batchProgressQuery.error,
    batchProgressQuery.isPending,
    batchProgressQuery.refetch,
    progressQueries,
    useBatchProgress,
    visibleTasks,
  ]);

  const editingTaskId =
    search.drawer?.mode === "edit" ? search.drawer.taskId : null;
  const detail = useQuery({
    queryKey: ["collection-task-detail", scopeKey, editingTaskId],
    queryFn: ({ signal }) =>
      gateway.detail(
        scope as CollectionTaskScope,
        editingTaskId as string,
        signal,
      ),
    enabled:
      scope !== null &&
      canManage &&
      authorizationReady &&
      editingTaskId !== null,
    retry: false,
  });

  const assignableDatasets = useQuery({
    queryKey: ["collection-task-assignable-datasets", scopeKey],
    queryFn: ({ signal }) =>
      gateway.listAssignableDatasets?.(scope as CollectionTaskScope, signal) ??
      Promise.resolve([]),
    enabled:
      scope !== null &&
      canManage &&
      authorizationReady &&
      search.drawer !== undefined &&
      gateway.listAssignableDatasets !== undefined,
    staleTime: 30_000,
    retry: false,
  });

  const closeDrawer = useCallback(() => {
    const next = { ...search };
    delete next.drawer;
    setParams(collectionTaskQueryCodec.build(next));
    window.setTimeout(() => returnFocusRef.current?.focus(), 0);
  }, [search, setParams]);

  const save = useMutation({
    mutationFn: async (request: SaveRequest) => {
      if (scope === null) throw new Error("Missing collection-task scope");
      if (request.mode === "create") {
        saveDraft(intentStorage, request.idempotencyKey);
        return gateway.create(
          scope,
          request.command,
          request.idempotencyKey as string,
        );
      }
      return gateway.update(
        scope,
        request.taskId as string,
        request.command,
        request.etag as string,
      );
    },
    onSuccess: async (task) => {
      clearDraft(intentStorage);
      await queryClient.invalidateQueries({
        queryKey: ["collection-task-detail", scopeKey, task.collection_task_id],
        exact: true,
        refetchType: "none",
      });
      await queryClient.invalidateQueries({
        queryKey: ["collection-tasks", scopeKey],
      });
      await queryClient.invalidateQueries({
        queryKey: ["collection-task-progress", scopeKey, task.collection_task_id],
        exact: true,
      });
      await queryClient.invalidateQueries({
        queryKey: ["collection-task-progress", scopeKey, "batch"],
      });
      closeDrawer();
    },
  });

  const lifecycleTask = useMutation({
    mutationFn: async ({ action, task }: LifecycleRequest) => {
      if (scope === null) throw new Error("Missing collection-task scope");
      let attempt = lifecycleAttempt.current;
      if (
        attempt === null ||
        attempt.taskId !== task.collection_task_id ||
        attempt.action !== action
      ) {
        const snapshot = await gateway.detail(scope, task.collection_task_id);
        attempt = {
          taskId: task.collection_task_id,
          etag: snapshot.etag,
          idempotencyKey: newIdempotencyKey(action),
          action,
        };
        lifecycleAttempt.current = attempt;
      }
      try {
        if (action === "delete") {
          return await gateway.delete(
            scope,
            task.collection_task_id,
            attempt.etag,
            attempt.idempotencyKey,
          );
        }
        if (action === "close") {
          return await gateway.close(
            scope,
            task.collection_task_id,
            attempt.etag,
            attempt.idempotencyKey,
          );
        }
        if (action === "cancel") {
          return await gateway.cancel(
            scope,
            task.collection_task_id,
            attempt.etag,
            attempt.idempotencyKey,
          );
        }
        return await gateway.reopen(
          scope,
          task.collection_task_id,
          attempt.etag,
          attempt.idempotencyKey,
        );
      } catch (error) {
        if (
          isDomainError(error) &&
          (error.code === "VERSION_CONFLICT" ||
            error.code === "PRECONDITION_FAILED")
        ) {
          lifecycleAttempt.current = null;
        }
        throw error;
      }
    },
    onSuccess: async (_updatedTask, request) => {
      lifecycleAttempt.current = null;
      setLifecycleTarget(null);
      showToast({
        title:
          request.action === "delete"
            ? "采集任务及数据已删除"
            : request.action === "close"
              ? "采集任务已关闭"
              : request.action === "cancel"
                ? "采集任务已取消"
                : "采集任务已重新开启",
        message: `${request.task.name}（${request.task.task_code}）${request.action === "delete" ? "已永久删除。" : "状态已更新。"}`,
        tone: "success",
      });
      await queryClient.invalidateQueries({
        queryKey: ["collection-tasks", scopeKey],
      });
      if (request.action !== "delete") {
        await queryClient.invalidateQueries({
          queryKey: ["collection-task-progress", scopeKey, request.task.collection_task_id],
          exact: true,
        });
        await queryClient.invalidateQueries({
          queryKey: ["collection-task-progress", scopeKey, "batch"],
        });
      }
      if (request.action === "delete") {
        if (search.taskId === request.task.collection_task_id) {
          setParams(
            collectionTaskQueryCodec.build({ ...search, taskId: undefined }),
          );
        }
        queryClient.removeQueries({
          queryKey: ["collection-task-progress", scopeKey, request.task.collection_task_id],
          exact: true,
        });
        await queryClient.invalidateQueries({
          queryKey: ["collection-task-progress", scopeKey, "batch"],
        });
        queryClient.removeQueries({
          queryKey: [
            "collection-task-detail",
            scopeKey,
            request.task.collection_task_id,
          ],
        });
        await queryClient.invalidateQueries({
          predicate: (query) =>
            query.queryKey.some(
              (key) =>
                typeof key === "string" &&
                /dataset|capture-progress|processing/.test(key),
            ),
        });
      }
      window.setTimeout(() => returnFocusRef.current?.focus(), 0);
    },
    onSettled: () => {
      lifecycleSubmitLock.current = false;
    },
  });


  return {
    editingTaskId,
    list,
    visibleTasks,
    progressByTaskId,
    detail,
    assignableDatasets,
    closeDrawer,
    save,
    lifecycleTask,
  };
}
