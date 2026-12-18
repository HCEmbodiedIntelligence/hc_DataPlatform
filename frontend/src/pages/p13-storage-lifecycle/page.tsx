import { cachePolicies, isCacheAction } from "./cache-policies";
import { Alert, Button, Form } from "antd";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import {
  useCreateLifecyclePolicy,
  useDeleteLifecyclePolicy,
  useEnableLifecyclePolicy,
  useLifecycleAudit,
  useLifecyclePolicies,
  usePauseLifecyclePolicy,
  useCacheCleanupPreview,
  useRunCacheCleanup,
  useUpdateLifecyclePolicy,
} from "../../features/lifecycle/api";
import { useCapabilities } from "../../shared/auth/use-capabilities";
import { useShellStore } from "../../shared/scope/shell-store";
import {
  ConfirmDialog,
  domainErrorRequestId,
  PageState,
  pageStateForDomainError,
  StatusTag,
  type PageStateKind,
} from "../../shared/ui";
import {
  storageLifecycleQueryCodec,
  updateLifecycleSearch,
  type StorageLifecycleSearch,
} from "./query-codec";
import {
  mutationErrorMessage,
  toPageInfo,
  type ConfirmAction,
  type LifecyclePolicy,
  type PolicyFormValues,
} from "./lifecycle-labels";
import { CacheCleanupSection } from "./components/CacheCleanupSection";
import { LifecycleAuditTable } from "./components/LifecycleAuditTable";
import { LifecycleCursorPager } from "./components/LifecycleCursorPager";
import { LifecycleFilterBar } from "./components/LifecycleFilterBar";
import { LifecyclePolicyModal } from "./components/LifecyclePolicyModal";
import {
  LifecyclePolicyTable,
  LifecycleProtectionSummary,
} from "./components/LifecyclePolicyTable";
import styles from "./styles.module.css";

export function LifecyclePane() {
  const [params, setParams] = useSearchParams();
  const search = useMemo(
    () => storageLifecycleQueryCodec.parse(params),
    [params],
  );
  const capabilities = useCapabilities();
  const scopeKey = useShellStore((state) => state.scopeKey);
  const projectId = useShellStore((state) => state.scope?.projectId ?? null);
  const canRead = capabilities.has("storage.lifecycle.read");
  const canManage = capabilities.has("storage.lifecycle.manage");
  const policyFilters = useMemo(
    () => ({
      ...(search.query ? { q: search.query } : {}),
      ...(search.state !== "ALL" ? { state: search.state } : {}),
      ...(search.role !== "ALL" ? { object_role: search.role } : {}),
    }),
    [search.query, search.role, search.state],
  );
  const policies = useLifecyclePolicies(
    search.policyCursor,
    search.limit,
    canRead,
    policyFilters,
  );
  const audit = useLifecycleAudit(search.auditCursor, search.limit, canRead);
  const cleanupPreview = useCacheCleanupPreview(canRead);
  const runCleanup = useRunCacheCleanup();
  const createPolicy = useCreateLifecyclePolicy();
  const updatePolicy = useUpdateLifecyclePolicy();
  const enablePolicy = useEnableLifecyclePolicy();
  const pausePolicy = usePauseLifecyclePolicy();
  const deletePolicy = useDeleteLifecyclePolicy();
  const [form] = Form.useForm<PolicyFormValues>();
  const selectedAction = Form.useWatch("action", form);
  const [editing, setEditing] = useState<LifecyclePolicy | "create" | null>(
    null,
  );
  const [confirmAction, setConfirmAction] = useState<ConfirmAction | null>(
    null,
  );
  const previousScope = useRef(scopeKey);

  useEffect(() => {
    if (previousScope.current === scopeKey) return;
    previousScope.current = scopeKey;
    if (search.policyCursor || search.auditCursor) {
      setParams(
        storageLifecycleQueryCodec.build({
          ...search,
          policyCursor: undefined,
          auditCursor: undefined,
        }),
        { replace: true },
      );
    }
  }, [scopeKey, search, setParams]);

  const setSearch = useCallback(
    (patch: Partial<StorageLifecycleSearch>) => {
      setParams(
        storageLifecycleQueryCodec.build(updateLifecycleSearch(search, patch)),
      );
    },
    [search, setParams],
  );

  const openCreate = useCallback(() => {
    form.resetFields();
    form.setFieldsValue({
      name: "",
      business_category: "RAW",
      object_role: "RAW",
      action: "RETAIN",
      minimum_age_days: 30,
      priority: 100,
    });
    setEditing("create");
  }, [form]);

  const openEdit = useCallback(
    (policy: LifecyclePolicy) => {
      form.resetFields();
      form.setFieldsValue({
        name: policy.name,
        business_category: policy.business_category,
        object_role: policy.object_role,
        action: policy.action,
        minimum_age_days: policy.minimum_age_days,
        priority: policy.priority,
      });
      setEditing(policy);
    },
    [form],
  );

  const submitPolicy = (command: PolicyFormValues) => {
    if (
      command.action.startsWith("CLEAN_") &&
      command.object_role !== "REBUILDABLE_DERIVATIVE"
    ) {
      form.setFields([
        { name: "object_role", errors: ["清理策略只能指向可重建衍生物"] },
      ]);
      return;
    }
    if (editing === "create") {
      createPolicy.mutate(
        { command, idempotencyKey: crypto.randomUUID() },
        {
          onSuccess: () => setEditing(null),
        },
      );
      return;
    }
    if (editing) {
      updatePolicy.mutate(
        {
          policyId: editing.policy_id,
          etag: editing.etag,
          command,
          idempotencyKey: crypto.randomUUID(),
        },
        { onSuccess: () => setEditing(null) },
      );
    }
  };

  const confirmMutation = () => {
    if (!confirmAction) return;
    const intent = {
      policyId: confirmAction.policy.policy_id,
      etag: confirmAction.policy.etag,
      idempotencyKey: crypto.randomUUID(),
    };
    const options = { onSettled: () => setConfirmAction(null) };
    if (confirmAction.kind === "enable") enablePolicy.mutate(intent, options);
    if (confirmAction.kind === "pause") pausePolicy.mutate(intent, options);
    if (confirmAction.kind === "delete") deletePolicy.mutate(intent, options);
  };

  const filteredPolicies = useMemo(() => {
    const query = search.query.toLocaleLowerCase();
    return (policies.data?.items ?? []).filter(
      (policy) =>
        (!query ||
          policy.name.toLocaleLowerCase().includes(query) ||
          policy.policy_id.toLocaleLowerCase().includes(query)) &&
        (search.state === "ALL" || policy.state === search.state) &&
        (search.role === "ALL" || policy.object_role === search.role),
    );
  }, [policies.data?.items, search.query, search.role, search.state]);

  const gateState: PageStateKind | null = capabilities.loading
    ? "loading"
    : capabilities.failed || !canRead
      ? "forbidden"
      : !projectId
        ? "feature-unavailable"
        : null;
  const hasPolicyFilters = Boolean(
    search.query || search.state !== "ALL" || search.role !== "ALL",
  );
  const policyState: PageStateKind | "ready" =
    gateState ??
    (policies.isPending
      ? "loading"
      : policies.isError
        ? pageStateForDomainError(policies.error, "contract-mismatch")
        : !policies.data || policies.data.items.length === 0
          ? hasPolicyFilters
            ? "filtered-empty"
            : "empty"
          : filteredPolicies.length === 0
            ? "filtered-empty"
            : "ready");
  const auditState: PageStateKind | "ready" =
    gateState ??
    (audit.isPending
      ? "loading"
      : audit.isError
        ? pageStateForDomainError(audit.error, "contract-mismatch")
        : !audit.data || audit.data.items.length === 0
          ? "empty"
          : "ready");
  const partial =
    (policyState === "ready" && audit.isError) ||
    (auditState === "ready" && policies.isError);
  const refreshing = policies.isFetching || audit.isFetching;
  const mutationError =
    createPolicy.error ??
    updatePolicy.error ??
    enablePolicy.error ??
    pausePolicy.error ??
    deletePolicy.error;
  const confirmPending =
    enablePolicy.isPending || pausePolicy.isPending || deletePolicy.isPending;

  const refreshAll = useCallback(() => {
    void Promise.all([policies.refetch(), audit.refetch(), cleanupPreview.refetch()]);
  }, [audit, cleanupPreview, policies]);

  return (
    <section
      className={styles.lifecyclePane}
      aria-labelledby="lifecycle-pane-title"
    >
      <header className={styles.paneHeader}>
        <div>
          <h1 id="lifecycle-pane-title">生命周期策略</h1>
        </div>
        <div className={styles.headerActions}>
          <span id="lifecycle-permission" className={styles.permissionState}>
            <StatusTag
              status={canManage ? "MANAGE" : "READ_ONLY"}
              label={
                canManage
                  ? "可管理"
                  : capabilities.loading
                    ? "权限检查中"
                    : "只读权限"
              }
              tone={canManage ? "success" : "neutral"}
            />
          </span>
          <Button
            type="primary"
            size="small"
            disabled={!canManage || !projectId}
            aria-describedby="lifecycle-permission"
            onClick={openCreate}
          >
            新建策略
          </Button>
        </div>
      </header>
      <Alert type="info" showIcon title="可回收数据按用途独立配置"
        description="编辑对应策略可修改保留天数，暂停后停止该策略的自动回收。预览、导出包及导出分片缓存从最近使用计时；解析中间缓存与失败任务过期残留从入库完成或丢弃后计时。策略作用于当前启动版本和项目，同时覆盖本地缓存与云端对象存储模式。" />

      <div className={styles.lifecycleBody}>
        <LifecycleProtectionSummary />
        <CacheCleanupSection
          canManage={canManage}
          disabled={gateState !== null}
          preview={cleanupPreview.data}
          previewLoading={cleanupPreview.isPending || cleanupPreview.isFetching}
          previewError={cleanupPreview.error}
          running={runCleanup.isPending}
          runResult={runCleanup.data}
          runError={runCleanup.error}
          onRefresh={() => void cleanupPreview.refetch()}
          onRun={() => {
            runCleanup.mutate();
          }}
        />
        <LifecycleFilterBar
          search={search}
          disabled={gateState !== null}
          refreshing={refreshing}
          onChange={setSearch}
          onRefresh={refreshAll}
        />

        {partial ? (
          <Alert
            className={styles.partialAlert}
            type="warning"
            showIcon
            title="生命周期数据部分加载失败"
            description="已保留成功加载的区域，请重试失败区域。"
          />
        ) : null}

        <section
          className={styles.dataSection}
          aria-labelledby="policy-list-title"
        >
          <div className={styles.sectionHeading}>
            <h3 id="policy-list-title">策略列表</h3>
            <span>共 {policies.data?.items.length ?? 0} 条策略</span>
          </div>
          {policyState === "ready" ? (
            <LifecyclePolicyTable
              items={filteredPolicies}
              canManage={canManage}
              refreshing={policies.isFetching && policies.data !== undefined}
              onEdit={openEdit}
              onConfirm={setConfirmAction}
            />
          ) : (
            <PageState
              state={policyState}
              label="生命周期策略列表"
              requestId={domainErrorRequestId(policies.error)}
              onRetry={
                policies.isError ? () => void policies.refetch() : undefined
              }
            />
          )}
          {policies.data && policies.data.items.length > 0 ? (
            <LifecycleCursorPager
              pageInfo={toPageInfo(policies.data.page_info)}
              busy={policies.isFetching}
              label="策略列表游标分页"
              windowLabel={`策略窗口 ${policies.data.items.length} 条`}
              onChange={(cursor) => setSearch({ policyCursor: cursor })}
            />
          ) : null}
        </section>

        <section
          className={styles.dataSection}
          aria-labelledby="audit-list-title"
        >
          <div className={styles.sectionHeading}>
            <h3 id="audit-list-title">变更审计</h3>
          </div>
          {auditState === "ready" ? (
            <LifecycleAuditTable
              items={audit.data?.items ?? []}
              refreshing={audit.isFetching && audit.data !== undefined}
            />
          ) : (
            <PageState
              state={auditState}
              label="生命周期变更审计"
              requestId={domainErrorRequestId(audit.error)}
              onRetry={audit.isError ? () => void audit.refetch() : undefined}
            />
          )}
          {audit.data && audit.data.items.length > 0 ? (
            <LifecycleCursorPager
              pageInfo={toPageInfo(audit.data.page_info)}
              busy={audit.isFetching}
              label="变更审计游标分页"
              windowLabel={`审计窗口 ${audit.data.items.length} 条`}
              onChange={(cursor) => setSearch({ auditCursor: cursor })}
            />
          ) : null}
        </section>

        {mutationError ? (
          <Alert
            className={styles.operationAlert}
            type="error"
            showIcon
            title="策略操作未完成"
            description={mutationErrorMessage(mutationError)}
          />
        ) : null}
      </div>

      <LifecyclePolicyModal
        editing={editing}
        form={form}
        selectedAction={selectedAction}
        pending={createPolicy.isPending || updatePolicy.isPending}
        onCancel={() => setEditing(null)}
        onFinish={submitPolicy}
      />
      <ConfirmDialog
        open={confirmAction !== null}
        title={
          confirmAction?.kind === "enable"
            ? "确认启用策略"
            : confirmAction?.kind === "pause"
              ? "确认暂停策略"
              : "确认删除策略"
        }
        resourceId={confirmAction?.policy.policy_id ?? "unknown"}
        impact={
          confirmAction?.kind === "enable"
            ? isCacheAction(confirmAction.policy.action)
              ? `启用后，后台按当前保留规则自动检查并回收满足条件的${cachePolicies[confirmAction.policy.action].label}。${cachePolicies[confirmAction.policy.action].detail}`
              : "启用规则调度状态；不会从本页面触发生产物理执行。"
            : confirmAction?.kind === "pause"
              ? "停止后续规则调度；现有审计记录保留。"
              : "删除草稿或已暂停策略；审计记录仍永久保留。"
        }
        confirmLabel={
          confirmAction?.kind === "enable"
            ? "确认启用"
            : confirmAction?.kind === "pause"
              ? "确认暂停"
              : "确认删除"
        }
        pending={confirmPending}
        onCancel={() => setConfirmAction(null)}
        onConfirm={confirmMutation}
      />
    </section>
  );
}

export function LifecyclePage() {
  return (
    <div className={styles.page} data-page-id="P13">
      <LifecyclePane />
    </div>
  );
}

export const Component = LifecyclePage;
export default LifecyclePage;
