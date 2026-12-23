import {
  clearDraft,
  draftKey,
  readDraft,
  saveDraft,
} from "../../features/capture-schemes/model/navigation";
import { useQueryClient } from "@tanstack/react-query";
import { useCollectionTaskPageData } from "./model/useCollectionTaskPageData";
import { Alert, Button, Input, Select, Space, Typography } from "antd";
import { Plus, RefreshCw, RotateCcw, Search } from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { useToast } from "../../shared/ui/feedback/ToastProvider";
import { isDomainError } from "../../shared/api/domain-error";
import { useCapabilities } from "../../shared/auth/use-capabilities";
import { useShellStore } from "../../shared/scope/shell-store";
import { StandardPageScaffold } from "../../shared/ui/layout/StandardPageScaffold";
import { PageState } from "../../shared/ui/state/PageState";
import { StatusTag } from "../../shared/ui/state/StatusTag";
import type { PageStateKind } from "../../shared/ui/state/contracts";
import {
  collectionTaskGateway,
  type CollectionTask,
  type CollectionTaskGateway,
  type CollectionTaskScope,
  type CreateCollectionTask,
} from "../../features/collection-tasks/api";
import { CollectionTaskDrawer } from "./components/CollectionTaskDrawer";
import {
  CollectionTaskTable,
} from "./components/CollectionTaskTable";
import {
  collectionTaskQueryCodec,
  type CollectionTaskSearch,
} from "./query-codec";
import styles from "./styles.module.css";

import {
  domainErrorRequestId,
  pageStateForDomainError,
} from "../../shared/ui/state/domain-error-state";
import { TaskLifecycleModal } from "./components/TaskLifecycleModal";
import {
  newIdempotencyKey,
  problemDescription,
  type LifecycleAction,
  type LifecycleTarget,
} from "./model/task-page-helpers";

const pageSize = 20;

export interface CollectionTaskPageProps {
  readonly gateway?: CollectionTaskGateway;
  readonly capabilityOverride?: "manage" | "read-only";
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
  const {
    editingTaskId,
    list,
    visibleTasks,
    progressByTaskId,
    detail,
    assignableDatasets,
    closeDrawer,
    save,
    lifecycleTask,
  } = useCollectionTaskPageData({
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
                ? pageStateForDomainError(list.error, "contract-mismatch")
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
              <span>搜索任务</span>
              <Input
                id="collection-task-search"
                aria-label="搜索任务名称或编号"
                autoComplete="off"
                maxLength={200}
                name="collection-task-search"
                placeholder="搜索任务名称或编号"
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
                aria-label="筛选采集描述"
                autoComplete="off"
                maxLength={100}
                name="collection-task-notes"
                placeholder="筛选采集描述"
                value={notesDraft}
                onChange={(event) => setNotesDraft(event.currentTarget.value)}
              />
            </label>
          </div>
          <div className={styles.toolbarStatus}>
            <output className={styles.windowCount} aria-live="polite">
              {search.taskId ? "已定位任务" : "共"} {visibleTasks.length}{" "}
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
              requestId={domainErrorRequestId(list.error)}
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
            <span className={styles.paginationHint}>分页浏览采集任务</span>
            <Space wrap>
              <Button
                disabled={cursorTrail.length === 0 || list.isFetching}
                onClick={() => {
                  const previous = cursorTrail.at(-1);
                  setCursorTrail((trail) => trail.slice(0, -1));
                  changeSearch({ cursor: previous || undefined }, false);
                }}
              >
                上一页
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
                下一页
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
        requestId={domainErrorRequestId(list.error)}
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
          availableTasks={visibleTasks}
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

      <TaskLifecycleModal
        lifecycleTarget={lifecycleTarget}
        lifecycleAction={lifecycleAction}
        lifecycleTitle={lifecycleTitle}
        lifecycleConfirm={lifecycleConfirm}
        isPending={lifecycleTask.isPending}
        error={lifecycleTask.error}
        onCancel={() => {
          if (lifecycleTask.isPending) return;
          setLifecycleTarget(null);
          lifecycleAttempt.current = null;
          window.setTimeout(() => returnFocusRef.current?.focus(), 0);
        }}
        onConfirm={(target) => {
          if (lifecycleSubmitLock.current) return;
          lifecycleSubmitLock.current = true;
          lifecycleTask.mutate(target);
        }}
      />
    </div>
  );
}

export default CollectionTaskPage;
