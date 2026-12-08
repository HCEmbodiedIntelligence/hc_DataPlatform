import {
  clearDraft,
  draftKey,
  readDraft,
  saveDraft,
} from "../../features/capture-schemes/navigation";
import {
  keepPreviousData,
  useMutation,
  useQueries,
  useQuery,
  useQueryClient,
  type Query,
} from "@tanstack/react-query";
import { Alert, Button, Input, Modal, Select, Space, Typography } from "antd";
import { Plus, RefreshCw, RotateCcw, Search } from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { useToast } from "../../shared/ui/ToastProvider";
import { isDomainError } from "../../shared/api/domain-error";
import { useCapabilities } from "../../shared/auth/use-capabilities";
import { useShellStore } from "../../shared/scope/shell-store";
import { StandardPageScaffold } from "../../shared/ui/layout/StandardPageScaffold";
import { PageState } from "../../shared/ui/state/PageState";
import { StatusTag } from "../../shared/ui/state/StatusTag";
import type { PageStateKind } from "../../shared/ui/state/contracts";
import {
  collectionTaskGateway,
  type BatchCollectionTaskProgressResponse,
  type CollectionTask,
  type CollectionTaskGateway,
  type CollectionTaskProgress,
  type CollectionTaskScope,
  type CreateCollectionTask,
} from "../../features/collection-tasks/api";
import { CollectionTaskDrawer } from "./components/CollectionTaskDrawer";
import {
  idleProgressInterval,
  progressRefreshInterval,
} from "../../features/collection-tasks/progress-polling";
import {
  CollectionTaskTable,
  type TaskProgressState,
} from "./components/CollectionTaskTable";
import {
  collectionTaskQueryCodec,
  type CollectionTaskSearch,
} from "./query-codec";
import styles from "./styles.module.css";

const pageSize = 20;

interface SaveRequest {
  readonly mode: "create" | "edit";
  readonly command: CreateCollectionTask;
  readonly taskId?: string;
  readonly etag?: string;
  readonly idempotencyKey?: string;
}

type LifecycleAction = "close" | "cancel" | "reopen" | "delete";

interface LifecycleTarget {
  readonly task: CollectionTask;
  readonly action: LifecycleAction;
}

interface LifecycleRequest extends LifecycleTarget {}

export interface CollectionTaskPageProps {
  readonly gateway?: CollectionTaskGateway;
  readonly capabilityOverride?: "manage" | "read-only";
}

function errorState(error: unknown): PageStateKind {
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

function requestId(error: unknown): string | null {
  return isDomainError(error) ? error.requestId : null;
}

function problemDescription(error: unknown, fallback: string) {
  if (!isDomainError(error)) return fallback;
  return (
    <Space orientation="vertical" size={4}>
      <span>{error.message}</span>
      {error.problemCode ? (
        <Typography.Text code translate="no">
          问题代码：{error.problemCode}
        </Typography.Text>
      ) : null}
      <span>
        {error.retryable ? "服务端允许重试。" : "请先核对作用域或资源状态。"}
      </span>
    </Space>
  );
}

function newIdempotencyKey(prefix: "create" | LifecycleAction): string {
  const identifier =
    globalThis.crypto?.randomUUID?.() ??
    `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
  return `${prefix}-${identifier}`;
}

function matchesCurrentWindow(
  task: CollectionTask,
  search: CollectionTaskSearch,
): boolean {
  const query = search.query.toLocaleLowerCase("zh-CN");
  const notes = search.notes.toLocaleLowerCase("zh-CN");
  const identityMatches =
    !query ||
    task.name.toLocaleLowerCase("zh-CN").includes(query) ||
    task.task_code.toLocaleLowerCase("zh-CN").includes(query);
  const notesMatch =
    !notes ||
    [
      task.description,
      task.collection_description,
      ...Object.values(task.upload_day_notes ?? {}),
    ].some((note) => note?.toLocaleLowerCase("zh-CN").includes(notes));
  return identityMatches && notesMatch;
}

export function CollectionTaskPage({
  capabilityOverride,
  gateway = collectionTaskGateway,
}: Readonly<CollectionTaskPageProps>) {
  const queryClient = useQueryClient();
  const { showToast } = useToast();
  const shellScope = useShellStore((state) => state.scope);
  const unscopedAccount = useShellStore(
    (state) =>
      state.bootstrapLoaded &&
      !state.authorizationFailed &&
      state.scope === null,
  );
  const scopeKey = useShellStore((state) => state.scopeKey);
  const capabilities = useCapabilities();
  const [params, setParams] = useSearchParams();
  const search = collectionTaskQueryCodec.parse(params);
  const [cursorTrail, setCursorTrail] = useState<readonly string[]>([]);
  const [lifecycleTarget, setLifecycleTarget] =
    useState<LifecycleTarget | null>(null);
  const returnFocusRef = useRef<HTMLElement | null>(null);
  const intentStorage = shellScope ? draftKey("task-intent", shellScope) : "";
  const createIdempotencyKey = useRef(
    readDraft<string>(intentStorage) ?? newIdempotencyKey("create"),
  );
  const lifecycleAttempt = useRef<{
    readonly taskId: string;
    readonly etag: string;
    readonly idempotencyKey: string;
    readonly action: LifecycleAction;
  } | null>(null);
  const lifecycleSubmitLock = useRef(false);

  const scope = useMemo<CollectionTaskScope | null>(
    () =>
      shellScope?.projectId && shellScope.regionCode
        ? {
            organizationId: shellScope.organizationId,
            projectId: shellScope.projectId,
            regionCode: shellScope.regionCode,
          }
        : null,
    [shellScope?.organizationId, shellScope?.projectId, shellScope?.regionCode],
  );
  const authorizationReady =
    capabilityOverride !== undefined ||
    (!capabilities.loading && !capabilities.failed);
  const canManage =
    capabilityOverride === "manage" ||
    (capabilityOverride === undefined && capabilities.has("collection_task.manage"));
  const canDelete = (task: CollectionTask) => capabilityOverride === "manage" || (capabilityOverride === undefined &&
    (capabilities.has("collection_task.delete") || capabilities.has(`collection_task.delete/${task.collection_task_id}`)));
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

  const [queryDraft, setQueryDraft] = useState(search.query);
  const [notesDraft, setNotesDraft] = useState(search.notes);
  useEffect(() => {
    setQueryDraft(search.query);
  }, [search.query]);
  useEffect(() => {
    setNotesDraft(search.notes);
  }, [search.notes]);

  const changeSearch = useCallback(
    (patch: Partial<CollectionTaskSearch>, resetCursor = false) => {
      const next: CollectionTaskSearch = { ...search, ...patch };
      if (resetCursor) {
        setCursorTrail([]);
        const { cursor: _cursor, taskId: _taskId, ...withoutCursor } = next;
        setParams(collectionTaskQueryCodec.build(withoutCursor));
        return;
      }
      setParams(collectionTaskQueryCodec.build(next));
    },
    [search, setParams],
  );

  useEffect(() => {
    setCursorTrail([]);
    setLifecycleTarget(null);
    lifecycleAttempt.current = null;
  }, [scopeKey]);

  useEffect(() => {
    if (queryDraft === search.query && notesDraft === search.notes) return;
    const timer = window.setTimeout(() => {
      changeSearch(
        {
          ...(queryDraft !== search.query ? { query: queryDraft } : {}),
          ...(notesDraft !== search.notes ? { notes: notesDraft } : {}),
        },
        true,
      );
    }, 200);
    return () => window.clearTimeout(timer);
  }, [changeSearch, notesDraft, queryDraft, search.notes, search.query]);

  const openCreate = useCallback(() => {
    if (!canManage) return;
    returnFocusRef.current =
      document.activeElement instanceof HTMLElement
        ? document.activeElement
        : null;
    createIdempotencyKey.current =
      readDraft<string>(intentStorage) ?? newIdempotencyKey("create");
    save.reset();
    changeSearch({ drawer: { mode: "create" } });
  }, [canManage, changeSearch, save]);

  const openEdit = useCallback(
    (task: CollectionTask) => {
      if (!canManage || task.status !== "ACTIVE") return;
      returnFocusRef.current =
        document.activeElement instanceof HTMLElement
          ? document.activeElement
          : null;
      save.reset();
      changeSearch({
        drawer: { mode: "edit", taskId: task.collection_task_id },
      });
    },
    [canManage, changeSearch, save],
  );

  const requestCloseTask = useCallback(
    (task: CollectionTask) => {
      if (!canManage || task.status !== "ACTIVE") return;
      returnFocusRef.current =
        document.activeElement instanceof HTMLElement
          ? document.activeElement
          : null;
      lifecycleAttempt.current = null;
      lifecycleTask.reset();
      setLifecycleTarget({ task, action: "close" });
    },
    [canManage, lifecycleTask],
  );

  const requestCancelTask = useCallback(
    (task: CollectionTask) => {
      if (!canManage || task.status !== "ACTIVE") return;
      returnFocusRef.current =
        document.activeElement instanceof HTMLElement
          ? document.activeElement
          : null;
      lifecycleAttempt.current = null;
      lifecycleTask.reset();
      setLifecycleTarget({ task, action: "cancel" });
    },
    [canManage, lifecycleTask],
  );

  const requestReopenTask = useCallback(
    (task: CollectionTask) => {
      if (!canManage || task.status === "ACTIVE") return;
      returnFocusRef.current =
        document.activeElement instanceof HTMLElement
          ? document.activeElement
          : null;
      lifecycleAttempt.current = null;
      lifecycleTask.reset();
      setLifecycleTarget({ task, action: "reopen" });
    },
    [canManage, lifecycleTask],
  );

  const submitDrawer = async (command: CreateCollectionTask) => {
    if (search.drawer?.mode === "create") {
      await save.mutateAsync({
        mode: "create",
        command,
        idempotencyKey: createIdempotencyKey.current,
      });
      return;
    }
    if (
      search.drawer?.mode === "edit" &&
      detail.data?.etag &&
      detail.data.task.status === "ACTIVE"
    ) {
      await save.mutateAsync({
        mode: "edit",
        command,
        taskId: search.drawer.taskId,
        etag: detail.data.etag,
      });
    }
  };

  const locallyFiltered = Boolean(search.query || search.notes);
  const filtered =
    search.status !== "ALL" || locallyFiltered || Boolean(search.taskId);
  const authorizationState: PageStateKind | "ready" =
    capabilities.loading && capabilityOverride === undefined
      ? "loading"
      : !authorizationReady
        ? "forbidden"
        : unscopedAccount
          ? "ready"
          : scope === null
            ? "feature-unavailable"
            : list.isPending
              ? "loading"
              : list.error && list.data === undefined
                ? errorState(list.error)
                : "ready";

  const table = (
    <CollectionTaskTable
      key={scopeKey}
      canManage={canManage}
      canDelete={canDelete}
      filtered={filtered}
      loading={!unscopedAccount && list.isPending}
      onCancel={requestCancelTask}
      onClose={requestCloseTask}
      onEdit={openEdit}
      onReopen={requestReopenTask}
      onDelete={(task) => {
        if (!canDelete(task)) return;
        lifecycleTask.reset();
        lifecycleAttempt.current = null;
        setLifecycleTarget({ task, action: "delete" });
      }}
      progressByTaskId={progressByTaskId}
      tasks={visibleTasks}
    />
  );

  const content =
    authorizationState === "ready" ? (
      <section className={styles.listPanel} aria-label="采集任务列表">
        <form
          className={styles.embeddedToolbar}
          aria-label="采集任务筛选"
          onSubmit={(event) => event.preventDefault()}
        >
          <div className={styles.filterFields}>
            <label
              className={`${styles.filterField} ${styles.searchField}`}
              htmlFor="collection-task-search"
            >
              <span>当前窗口搜索</span>
              <Input
                id="collection-task-search"
                aria-label="当前窗口搜索任务名称或编号"
                autoComplete="off"
                maxLength={200}
                name="collection-task-search"
                placeholder="当前窗口搜索任务名称或编号"
                prefix={<Search aria-hidden="true" size={16} />}
                value={queryDraft}
                onChange={(event) => setQueryDraft(event.currentTarget.value)}
              />
            </label>
            <label
              className={styles.filterField}
              htmlFor="collection-task-status"
            >
              <span>状态</span>
              <Select
                id="collection-task-status"
                aria-label="任务状态"
                options={[
                  { value: "ALL", label: "全部状态" },
                  { value: "ACTIVE", label: "进行中" },
                  { value: "CLOSED", label: "已关闭" },
                  { value: "CANCELLED", label: "已取消" },
                ]}
                value={search.status}
                onChange={(status) => changeSearch({ status }, true)}
              />
            </label>
            <label
              className={styles.filterField}
              htmlFor="collection-task-notes"
            >
              <span>采集描述</span>
              <Input
                id="collection-task-notes"
                aria-label="当前窗口筛选采集描述"
                autoComplete="off"
                maxLength={100}
                name="collection-task-notes"
                placeholder="当前窗口筛选采集描述"
                value={notesDraft}
                onChange={(event) => setNotesDraft(event.currentTarget.value)}
              />
            </label>
          </div>
          <div className={styles.toolbarStatus}>
            <output className={styles.windowCount} aria-live="polite">
              {search.taskId ? "已定位任务" : "当前窗口"} {visibleTasks.length}{" "}
              条
            </output>
            {filtered ? (
              <Button
                disabled={list.isFetching}
                icon={<RotateCcw aria-hidden="true" size={16} />}
                onClick={() => {
                  setQueryDraft("");
                  setNotesDraft("");
                  changeSearch({ status: "ALL", query: "", notes: "" }, true);
                }}
              >
                {search.taskId ? "查看全部任务" : "重置"}
              </Button>
            ) : null}
            <Button
              aria-label="刷新采集任务"
              disabled={!scope || list.isFetching}
              icon={<RefreshCw aria-hidden="true" size={16} />}
              onClick={() => {
                void list.refetch();
                void queryClient.invalidateQueries({
                  queryKey: ["collection-task-progress", scopeKey],
                });
              }}
            >
              {list.isFetching ? "刷新中…" : "刷新"}
            </Button>
          </div>
        </form>
        <div className={styles.listBody}>
          {list.error ? (
            <PageState
              label="采集任务列表"
              layout="list"
              onRetry={() => void list.refetch()}
              requestId={requestId(list.error)}
              state="partial"
              description={problemDescription(
                list.error,
                "刷新失败，仍保留上次成功加载的采集任务。",
              )}
            />
          ) : null}
          {table}
        </div>
        {list.data && !search.taskId ? (
          <nav
            className={styles.paginationBar}
            aria-label="采集任务数据窗口分页"
          >
            <span className={styles.paginationHint}>按游标浏览任务窗口</span>
            <Space wrap>
              <Button
                disabled={cursorTrail.length === 0 || list.isFetching}
                onClick={() => {
                  const previous = cursorTrail.at(-1);
                  setCursorTrail((trail) => trail.slice(0, -1));
                  changeSearch({ cursor: previous || undefined }, false);
                }}
              >
                上一窗口
              </Button>
              <Button
                disabled={!list.data.next_cursor || list.isFetching}
                onClick={() => {
                  setCursorTrail((trail) => [...trail, search.cursor ?? ""]);
                  changeSearch({
                    cursor: list.data?.next_cursor ?? undefined,
                  });
                }}
              >
                下一窗口
              </Button>
            </Space>
          </nav>
        ) : null}
      </section>
    ) : (
      <PageState
        action={
          authorizationState === "empty" && canManage ? (
            <Button type="primary" onClick={openCreate}>
              新建采集任务
            </Button>
          ) : undefined
        }
        label="采集任务"
        layout="list"
        onRetry={list.error ? () => void list.refetch() : undefined}
        requestId={requestId(list.error)}
        state={authorizationState}
        description={
          list.error
            ? problemDescription(list.error, "采集任务加载失败，请重试。")
            : undefined
        }
      />
    );

  const drawerOpen = search.drawer !== undefined && canManage;
  const drawerMode = search.drawer?.mode ?? "create";
  const drawerTask = drawerMode === "edit" ? detail.data?.task : undefined;
  const drawerLoadError = drawerMode === "edit" ? detail.error : undefined;
  const lifecycleAction = lifecycleTarget?.action ?? "close";
  const lifecycleTitle =
    lifecycleAction === "delete"
      ? "永久删除任务及全部数据？"
      : lifecycleAction === "close"
        ? "确认关闭任务？"
        : lifecycleAction === "cancel"
          ? "确认取消任务？"
          : "重新开启采集任务";
  const lifecycleConfirm =
    lifecycleAction === "delete"
      ? "永久删除任务及数据"
      : lifecycleAction === "close"
        ? "确认关闭任务"
        : lifecycleAction === "cancel"
          ? "确认取消任务"
          : "确认重新开启";

  return (
    <div
      className={`${styles.pageFrame} ${drawerOpen ? styles.pageFrameWithDrawer : ""}`}
      data-drawer-open={drawerOpen || undefined}
      data-page-id="P20"
    >
      <section className={styles.page}>
        <StandardPageScaffold
          header={{
            title: "采集任务",
            breadcrumbs: [
              { key: "ingest", label: "采集与接收" },
              { key: "tasks", label: "采集任务" },
            ],
            actions: canManage ? (
              <Button
                icon={<Plus aria-hidden="true" size={17} />}
                type="primary"
                onClick={openCreate}
              >
                新建采集任务
              </Button>
            ) : (
              <StatusTag label="只读" status="READ_ONLY" tone="neutral" />
            ),
          }}
          state={content}
        />
      </section>

      {drawerOpen ? (
        <CollectionTaskDrawer
          key={
            drawerMode === "edit"
              ? `edit:${editingTaskId ?? "unknown"}`
              : `create:${scopeKey}`
          }
          error={save.error ?? drawerLoadError}
          datasetError={assignableDatasets.error}
          datasets={assignableDatasets.data ?? []}
          datasetsLoading={
            assignableDatasets.isPending &&
            gateway.listAssignableDatasets !== undefined
          }
          initialTask={drawerTask}
          loading={drawerMode === "edit" && detail.isPending}
          mode={drawerMode}
          pending={save.isPending}
          projectId={scope?.projectId ?? ""}
          scope={scope ?? undefined}
          onClose={closeDrawer}
          onFormChanged={() => {
            if (drawerMode === "create") {
              createIdempotencyKey.current = newIdempotencyKey("create");
              saveDraft(intentStorage, createIdempotencyKey.current);
            }
            if (save.error) save.reset();
          }}
          onReload={
            drawerMode === "edit"
              ? () => {
                  save.reset();
                  void detail.refetch();
                }
              : undefined
          }
          onReloadDatasets={() => void assignableDatasets.refetch()}
          onSubmit={submitDrawer}
        />
      ) : null}

      <Modal
        cancelText="取消"
        closable={!lifecycleTask.isPending}
        keyboard={!lifecycleTask.isPending}
        mask={{ closable: false }}
        okButtonProps={{
          danger: lifecycleAction !== "reopen",
          disabled: lifecycleTask.isPending,
          loading: lifecycleTask.isPending,
        }}
        okText={
          lifecycleTask.isPending
            ? lifecycleAction === "delete"
              ? "正在删除…"
              : lifecycleAction === "close"
                ? "正在关闭…"
                : lifecycleAction === "cancel"
                  ? "正在取消…"
                  : "正在重新开启…"
            : lifecycleTask.error &&
                isDomainError(lifecycleTask.error) &&
                (lifecycleTask.error.code === "VERSION_CONFLICT" ||
                  lifecycleTask.error.code === "PRECONDITION_FAILED")
              ? lifecycleAction === "delete"
                ? "重新加载并删除"
                : `重新加载并${lifecycleAction === "reopen" ? "开启" : lifecycleAction === "cancel" ? "取消" : "关闭"}`
              : lifecycleConfirm
        }
        open={lifecycleTarget !== null}
        title={lifecycleTitle}
        onCancel={() => {
          if (lifecycleTask.isPending) return;
          setLifecycleTarget(null);
          lifecycleAttempt.current = null;
          window.setTimeout(() => returnFocusRef.current?.focus(), 0);
        }}
        onOk={() => {
          if (!lifecycleTarget || lifecycleSubmitLock.current) return;
          lifecycleSubmitLock.current = true;
          lifecycleTask.mutate(lifecycleTarget);
        }}
      >
        {lifecycleTarget ? (
          <Space orientation="vertical" size="middle">
            <p className={styles.closeIdentity}>
              <strong>{lifecycleTarget.task.name}</strong>
              <code translate="no">{lifecycleTarget.task.task_code}</code>
            </p>
            <p>
              {lifecycleAction === "delete"
                ? "将永久删除该任务及专属数据集中的原始文件、视频、切片、质检结果和标注。此操作无法恢复；其他任务和机器人配置会保留。清理中断时可重试删除。"
                : lifecycleAction === "close"
                  ? "关闭后将不再接受新的数据包关联，历史数据仍可查询；有权限成员可重新开启。"
                  : lifecycleAction === "cancel"
                    ? "取消后将不再接受新的数据包关联；任务不会被删除，历史数据与审计记录仍会保留。"
                    : "重新开启不会修改已关联的数据包、质量事实或目标。"}
            </p>
            {lifecycleTask.error ? (
              <Alert
                role="alert"
                showIcon
                title={
                  isDomainError(lifecycleTask.error) &&
                  lifecycleTask.error.code === "RATE_LIMITED"
                    ? "请求频率受限"
                    : lifecycleAction === "delete"
                      ? "任务删除未完成"
                      : "任务状态未更新"
                }
                description={
                  <Space orientation="vertical" size={4}>
                    <span>
                      {isDomainError(lifecycleTask.error)
                        ? lifecycleTask.error.message
                        : "请稍后重试。"}
                    </span>
                    {requestId(lifecycleTask.error) ? (
                      <Typography.Text code translate="no">
                        请求 ID：{requestId(lifecycleTask.error)}
                      </Typography.Text>
                    ) : null}
                    {isDomainError(lifecycleTask.error) &&
                    lifecycleTask.error.problemCode ? (
                      <Typography.Text code translate="no">
                        问题代码：{lifecycleTask.error.problemCode}
                      </Typography.Text>
                    ) : null}
                    {isDomainError(lifecycleTask.error) ? (
                      <span>
                        {lifecycleTask.error.retryable
                          ? "服务端允许重试。"
                          : "请先重新加载任务事实。"}
                      </span>
                    ) : null}
                  </Space>
                }
                type="error"
              />
            ) : null}
          </Space>
        ) : null}
      </Modal>
    </div>
  );
}

export default CollectionTaskPage;
