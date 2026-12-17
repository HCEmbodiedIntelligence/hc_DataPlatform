import {
  Alert,
  Button,
  Flex,
  Input,
  Select,
  Typography,
} from "antd";
import { Database, Plus, Radio, RefreshCw, TriangleAlert, Upload } from "lucide-react";
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { useSearchParams } from "react-router-dom";
import {
  useDataSource,
  useDataSourceMutation,
  useDataSourcesPage,
  useTestDataSourceConnection,
} from "../../features/ingest/api";
import {
  isConnectorEditable,
  toWritableBindingWire,
  toWritableConnectorWire,
  type WritableConnectorBinding,
} from "../../features/ingest/connectors/registry";
import { createMutationIntentKey } from "../../features/ingest/mutation-machine";
import { routes } from "../../features/ingest/routing";
import { getRobotBootstrap } from "../../features/robots/api/client";
import { useIngestScope } from "../../features/ingest/use-ingest-scope";
import { useScopedBindRobotModelVersion } from "../../features/robot-models/api/hooks";
import {
  useScopedCreateRobot,
  useScopedRobotBootstrap,
} from "../../features/robots/api/hooks";
import { useCapabilities } from "../../shared/auth/use-capabilities";
import { useShellStore } from "../../shared/scope/shell-store";
import {
  CursorPager,
  FilterToolbar,
  PageState,
  StandardPageScaffold,
  type DangerPreflightEvidence,
} from "../../shared/ui";
import { DataSourceTable } from "./components/DataSourceTable";
import { ExternalSourceInspector } from "./components/ExternalSourceInspector";
import {
  ConfirmSourceStateDialog,
  ConnectorDeleteConfirmDialog,
  CredentialRotationDialog,
} from "./components/SourceActionDialogs";
import {
  SourceEditorDialog,
  type RobotProvisioningPhase,
  type SourceDraft,
  type SourceEditorKind,
} from "./components/SourceEditorDialog";
import {
  dataSourcesQueryCodec,
  updateDataSourcesSearch,
  type DataSourcesSearch,
} from "./query-codec";
import {
  compactFilterSummary,
  conflictFrom,
  filterDraft,
  listState,
  provisioningErrorMessage,
  requestId,
  safeOperationError,
  sourceSummaryValue,
  stateFromError,
  type FilterDraft,
  type ProvisionedRobotAttempt,
} from "./external-helpers";
import styles from "./styles.module.css";

function SourceMetricTile({
  eyebrow,
  label,
  value,
  detail,
  icon,
  tone = "default",
}: Readonly<{
  eyebrow: string;
  label: string;
  value: ReactNode;
  detail: string;
  icon: ReactNode;
  tone?: "default" | "success" | "warning";
}>) {
  const toneClass =
    tone === "success"
      ? styles.sourceMetricSuccess
      : tone === "warning"
        ? styles.sourceMetricWarning
        : "";
  return (
    <section
      className={`${styles.sourceMetric} ${toneClass}`}
      aria-label={label}
    >
      <span className={styles.sourceMetricIcon} aria-hidden="true">
        {icon}
      </span>
      <div className={styles.sourceMetricCopy}>
        <span className={styles.sourceMetricEyebrow}>{eyebrow}</span>
        <h2>{label}</h2>
        <strong>{value}</strong>
        <span className={styles.sourceMetricDetail}>{detail}</span>
      </div>
    </section>
  );
}

export default function ExternalDataSourcesPage() {
  const scope = useIngestScope();
  const unscopedAccount = useShellStore(
    (state) =>
      state.bootstrapLoaded &&
      !state.authorizationFailed &&
      state.scope === null,
  );
  const capabilities = useCapabilities();
  const [params, setRawParams] = useSearchParams();
  const setParams = useCallback(
    (value: string, options?: { replace?: boolean }) => {
      const next = new URLSearchParams(value);
      next.set("tab", "external");
      for (const [key, value] of params)
        if (key.startsWith("robot.")) next.set(key, value);
      setRawParams(next, options);
    },
    [params, setRawParams],
  );
  const search = useMemo(() => {
    const external = new URLSearchParams(params);
    external.delete("tab");
    for (const key of [...external.keys()])
      if (key.startsWith("robot.")) external.delete(key);
    return dataSourcesQueryCodec.parse(external);
  }, [params]);
  const [draft, setDraft] = useState<FilterDraft>(() => filterDraft(search));
  const committedFilterKey = JSON.stringify(filterDraft(search));
  const previousFilterKey = useRef(committedFilterKey);
  const scopeKey = scope
    ? `${scope.organizationId}/${scope.projectId}/${scope.regionCode}`
    : null;
  const previousScopeKey = useRef<string | null | undefined>(undefined);

  useEffect(() => {
    if (previousFilterKey.current === committedFilterKey) return;
    previousFilterKey.current = committedFilterKey;
    setDraft(filterDraft(search));
  }, [committedFilterKey, search]);
  useEffect(() => {
    if (
      previousScopeKey.current !== undefined &&
      previousScopeKey.current !== scopeKey
    ) {
      setParams(
        dataSourcesQueryCodec.build(
          updateDataSourcesSearch(
            search,
            { sourceId: undefined, intent: undefined },
            true,
          ),
        ),
        { replace: true },
      );
    }
    previousScopeKey.current = scopeKey;
  }, [scopeKey, search, setParams]);

  const canRead = capabilities.has("ingest_source.read");
  const canManage = capabilities.has("ingest_source.manage");
  const canProvisionRobot =
    capabilities.has("robot.manage") && capabilities.has("robot_model.manage");
  const listFilters = useMemo(
    () => ({
      q: search.q,
      sourceType: (() => {
        const externalTypes = search.sourceType.filter(
          (type) => type !== "ROBOT",
        );
        return externalTypes.length
          ? externalTypes
          : ["EDGE_AGENT", "OSS_IMPORT"];
      })(),
      administrativeState: search.administrativeState,
      connectivity: search.connectivity,
      credentialState: search.credentialState,
      sort: search.sort,
      after: search.after,
      before: search.before,
      limit: search.limit,
    }),
    [search],
  );
  const page = useDataSourcesPage(scope, listFilters, canRead);
  const detail = useDataSource(scope, search.sourceId ?? null, canRead);
  const detailRobotId =
    detail.data?.binding.kind === "ROBOT" ? detail.data.binding.robotId : null;
  const detailRobot = useScopedRobotBootstrap(
    scope?.organizationId ?? null,
    detailRobotId,
  );
  const createMutation = useDataSourceMutation("create");
  const createRobotMutation = useScopedCreateRobot(
    scope?.organizationId ?? null,
  );
  const bindRobotModelMutation = useScopedBindRobotModelVersion(
    scope?.organizationId ?? null,
  );
  const updateMutation = useDataSourceMutation("update");
  const rotateMutation = useDataSourceMutation("rotate-credential");
  const stateMutation = useDataSourceMutation(
    detail.data?.administrativeState === "ENABLED" ? "disable" : "enable",
  );
  const testMutation = useTestDataSourceConnection();
  const [stateDialog, setStateDialog] = useState(false);
  const [deleteDialog, setDeleteDialog] = useState(false);
  const [editDialog, setEditDialog] = useState(false);
  const [rotateDialog, setRotateDialog] = useState(false);
  const [connectionJobId, setConnectionJobId] = useState("");
  const [createFlowPending, setCreateFlowPending] = useState(false);
  const [createFlowPhase, setCreateFlowPhase] =
    useState<RobotProvisioningPhase>("idle");
  const [createFlowError, setCreateFlowError] = useState<string | null>(null);
  const provisionedRobot = useRef<ProvisionedRobotAttempt | null>(null);

  const applySearch = useCallback(
    (patch: Partial<DataSourcesSearch>) => {
      const next = updateDataSourcesSearch(search, patch);
      setParams(dataSourcesQueryCodec.build(next));
    },
    [search, setParams],
  );

  const resetFilters = useCallback(() => {
    const next = filterDraft({
      ...search,
      q: undefined,
      sourceType: [],
      administrativeState: [],
      connectivity: [],
      credentialState: [],
      sort: "updatedAt:desc",
      limit: 20,
    });
    setDraft(next);
    applySearch({
      q: undefined,
      sourceType: [],
      administrativeState: [],
      connectivity: [],
      credentialState: [],
      sort: "updatedAt:desc",
      limit: 20,
    });
  }, [applySearch, search]);

  const openCreateSource = (initialKind?: SourceEditorKind) => {
    createMutation.reset();
    createRobotMutation.reset();
    bindRobotModelMutation.reset();
    setCreateFlowError(null);
    setCreateFlowPhase("idle");
    applySearch({
      intent: "create",
      ...(initialKind ? { sourceType: [initialKind] } : {}),
    });
  };

  const createSource = async (sourceDraft: SourceDraft) => {
    if (!scope) return;
    setCreateFlowPending(true);
    setCreateFlowError(null);
    let phase: RobotProvisioningPhase = "source";
    let robotId: string | null = null;
    try {
      if (
        sourceDraft.configuration.kind === "ROBOT" &&
        sourceDraft.robotProvisioning
      ) {
        phase = "instance";
        setCreateFlowPhase(phase);
        const provisioning = sourceDraft.robotProvisioning;
        if (provisioning.mode === "CREATE") {
          const signature = JSON.stringify({
            displayName: provisioning.displayName,
            serialNo: provisioning.serialNo,
            modelVersionId: provisioning.modelVersionId,
          });
          let attempt = provisionedRobot.current;
          if (!attempt || attempt.signature !== signature) {
            const robot = await createRobotMutation.mutateAsync({
              displayName: provisioning.displayName,
              serialNo: provisioning.serialNo,
              lifecycleStatus: "ACTIVE",
              connectivityState: "OFFLINE",
              connectivitySource: "data-source-provisioning",
              connectivityReasonCode: "AWAITING_DEVICE_BINDING",
              idempotencyKey: createMutationIntentKey(),
            });
            attempt = {
              signature,
              robotId: robot.id,
              robotEtag: robot.etag,
              boundModelVersionId:
                robot.effectiveModelBinding?.robotModelVersionId ?? null,
            };
            provisionedRobot.current = attempt;
          }
          robotId = attempt.robotId;
          if (attempt.boundModelVersionId !== provisioning.modelVersionId) {
            phase = "model";
            setCreateFlowPhase(phase);
            await bindRobotModelMutation.mutateAsync({
              versionId: provisioning.modelVersionId,
              robotId: attempt.robotId,
              robotEtag: attempt.robotEtag,
              idempotencyKey: createMutationIntentKey(),
            });
            provisionedRobot.current = {
              ...attempt,
              boundModelVersionId: provisioning.modelVersionId,
            };
          }
        } else {
          robotId = provisioning.robotId;
          if (provisioning.modelVersionId) {
            const robot = await getRobotBootstrap(
              scope.organizationId,
              provisioning.robotId,
            );
            if (
              robot.effectiveModelBinding?.robotModelVersionId !==
              provisioning.modelVersionId
            ) {
              phase = "model";
              setCreateFlowPhase(phase);
              await bindRobotModelMutation.mutateAsync({
                versionId: provisioning.modelVersionId,
                robotId: provisioning.robotId,
                robotEtag: robot.etag,
                idempotencyKey: createMutationIntentKey(),
              });
            }
          }
        }
      }

      phase = "source";
      setCreateFlowPhase(phase);
      const binding =
        sourceDraft.configuration.kind === "ROBOT" && robotId
          ? ({ kind: "ROBOT", robotId } satisfies WritableConnectorBinding)
          : sourceDraft.binding;
      const source = await createMutation.mutateAsync({
        scope,
        idempotencyKey: createMutationIntentKey(),
        body: {
          name: sourceDraft.name,
          source_type: sourceDraft.configuration.kind,
          source_format: sourceDraft.sourceFormat,
          source_format_version: sourceDraft.sourceFormatVersion,
          binding: toWritableBindingWire(binding),
          configuration: toWritableConnectorWire(sourceDraft.configuration),
          upload_policy_code: sourceDraft.uploadPolicyCode,
          ...(sourceDraft.credentialToken
            ? {
                credential_input: {
                  kind: "TOKEN",
                  token: sourceDraft.credentialToken,
                },
              }
            : {}),
        },
      });
      provisionedRobot.current = null;
      setCreateFlowPhase("idle");
      applySearch({ intent: undefined, sourceId: source.id });
    } catch (error) {
      setCreateFlowError(
        provisioningErrorMessage(error, phase, robotId ?? undefined),
      );
    } finally {
      setCreateFlowPending(false);
    }
  };

  const updateSource = (sourceDraft: SourceDraft) => {
    if (!scope || !detail.data || !sourceDraft.changeReason) return;
    updateMutation.mutate(
      {
        scope,
        sourceId: detail.data.id,
        etag: detail.data.etag,
        idempotencyKey: createMutationIntentKey(),
        body: {
          name: sourceDraft.name,
          source_format: sourceDraft.sourceFormat,
          source_format_version: sourceDraft.sourceFormatVersion,
          binding: toWritableBindingWire(sourceDraft.binding),
          configuration: toWritableConnectorWire(sourceDraft.configuration),
          upload_policy_code: sourceDraft.uploadPolicyCode,
          change_reason: sourceDraft.changeReason,
        },
      },
      { onSuccess: () => setEditDialog(false) },
    );
  };

  const editorInitial =
    detail.data && isConnectorEditable(detail.data.configuration)
      ? {
          name: detail.data.name,
          sourceFormat: detail.data.sourceFormat,
          sourceFormatVersion: detail.data.sourceFormatVersion,
          uploadPolicyCode: detail.data.uploadPolicy.code,
          configuration: detail.data.configuration,
          binding: (detail.data.binding.kind === "ROBOT"
            ? { kind: "ROBOT", robotId: detail.data.binding.robotId }
            : detail.data.binding.kind === "EDGE_AGENT"
              ? { kind: "EDGE_AGENT", agentId: detail.data.binding.agentId }
              : detail.data.binding.kind === "OSS_IMPORT"
                ? {
                    kind: "OSS_IMPORT",
                    sourceAlias: detail.data.binding.sourceAlias,
                  }
                : null) as WritableConnectorBinding | null,
        }
      : null;

  const statePreflight = useMemo<DangerPreflightEvidence | null>(() => {
    if (!detail.data || detail.dataUpdatedAt <= 0 || !scopeKey) return null;
    const preparedAt = new Date(detail.dataUpdatedAt);
    return {
      preparedAt: preparedAt.toISOString(),
      expiresAt: new Date(preparedAt.getTime() + 60_000).toISOString(),
      resourceVersion: detail.data.etag,
      scopeKey,
    };
  }, [detail.data, detail.dataUpdatedAt, scopeKey]);

  if (!scope && !unscopedAccount) {
    return <PageState state="feature-unavailable" label="数据源" />;
  }
  if (!canRead && !capabilities.loading && !unscopedAccount) {
    return <PageState state="forbidden" label="数据源" />;
  }

  const activeFilterCount = [
    search.q,
    search.sourceType.length,
    search.administrativeState.length,
    search.connectivity.length,
    search.credentialState.length,
  ].filter(Boolean).length;
  const hasActiveFilters = activeFilterCount > 0;
  const resolvedListState = unscopedAccount
    ? "ready"
    : listState(page, hasActiveFilters);
  const summaryError = page.data?.componentErrors.find(
    (error) => error.component === "summary",
  );
  const summaryState = unscopedAccount
    ? "ready"
    : summaryError
      ? "error"
      : page.isPending
        ? "loading"
        : page.isError
          ? "error"
          : page.data
            ? "ready"
            : "unknown";
  const sourceSummary = page.data?.summary;
  const table = (
    <DataSourceTable
      items={page.data?.items ?? []}
      selectedId={search.sourceId}
      onSelect={(sourceId) => applySearch({ sourceId })}
    />
  );
  const pager = page.data ? (
    <Flex align="center" justify="space-between">
      {" "}
      <label className={styles.filterField}>
        <span>每页</span>
        <Select
          value={search.limit}
          options={[10, 20, 50].map((limit) => ({
            label: String(limit),
            value: limit,
          }))}
          onChange={(limit) => applySearch({ limit })}
        />
      </label>
      <CursorPager
        pageInfo={page.data.pageInfo}
        busy={page.isFetching}
        windowLabel={`当前窗口 ${page.data.items.length} 条`}
        onChange={(cursor) => applySearch(cursor)}
      />
    </Flex>
  ) : null;
  const listContent =
    resolvedListState === "ready" ? (
      <div className={styles.listStack}>
        {table}
        {pager}
      </div>
    ) : resolvedListState === "refreshing" ? (
      <PageState state="refreshing" label="数据源列表">
        <div className={styles.listStack}>
          {table}
          {pager}
        </div>
      </PageState>
    ) : (
      <PageState
        state={resolvedListState}
        label="数据源列表"
        requestId={requestId(page.error)}
        onRetry={page.isError ? () => void page.refetch() : undefined}
        action={
          resolvedListState === "filtered-empty" ? (
            <Button onClick={resetFilters}>清除筛选</Button>
          ) : resolvedListState === "empty" &&
            canManage &&
            page.data?.allowedActions.includes("CREATE") ? (
            <Button
              type="primary"
              icon={<Plus aria-hidden="true" size={16} />}
              onClick={() => openCreateSource()}
            >
              新建外部数据源
            </Button>
          ) : undefined
        }
      />
    );

  const detailState = detail.error ? stateFromError(detail.error) : null;
  const currentScopeKey = scopeKey ?? "";
  const stateConflict = conflictFrom(stateMutation.error);

  const externalHeader = {
    title: "外部数据接入",
    breadcrumbs: [
      {
        key: "ingest",
        label: "数据接入",
        to: routes.uploadRecords.build(),
      },
      { key: "sources", label: "数据源" },
    ],
    actions: (
      <>
        <Button
          icon={<RefreshCw aria-hidden="true" size={16} />}
          loading={Boolean(page.isFetching)}
          disabled={unscopedAccount || !canRead}
          onClick={() => {
            void page.refetch();
            if (search.sourceId) void detail.refetch();
          }}
        >
          刷新
        </Button>
        <Button
          href={routes.uploadJobs.build()}
          icon={<Upload aria-hidden="true" size={16} />}
        >
          上传任务
        </Button>
        {canManage && page.data?.allowedActions.includes("CREATE") ? (
          <Button
            type="primary"
            icon={<Plus aria-hidden="true" size={16} />}
            onClick={() => openCreateSource()}
          >
            新建外部数据源
          </Button>
        ) : null}
      </>
    ),
  };

  return (
    <section
      className={`${styles.page} ${search.sourceId ? styles.pageWithInspector : ""}`}
      aria-label="外部数据接入"
    >
      <StandardPageScaffold
        header={externalHeader}
        headerContent={
          <Flex align="center" justify="space-between" wrap gap={12}>
            <Typography.Text type="secondary">
              当前项目和 Region 的外部连接器
            </Typography.Text>
            <Flex gap={8}>{externalHeader.actions}</Flex>
          </Flex>
        }
        summary={
          summaryState === "ready" && sourceSummary && Number(sourceSummary.totalCount) === 0 ? (
            <div className={styles.externalZeroBar} role="status">
              <span>
                外部连接器 <strong>0</strong> 台（在线 0 · 停用 0 · 异常 0）— 当前项目未配置外部数据源，可通过右侧「新建外部数据源」接入，或直接使用数据上传。
              </span>
            </div>
          ) : (
          <div
            className={`${styles.sourceMetricStrip} ${styles.externalMetrics}`}
          >
            <SourceMetricTile
              eyebrow="连接器"
              label="连接器总数"
              value={sourceSummaryValue(
                sourceSummary?.totalCount,
                summaryState,
              )}
              detail="已接入连接器"
              icon={<Database size={30} strokeWidth={1.65} />}
            />
            <SourceMetricTile
              eyebrow="连通状态"
              label="已观测连接"
              value={sourceSummaryValue(
                sourceSummary?.onlineCount,
                summaryState,
              )}
              detail="凭据存储检查不代表设备在线"
              icon={<Radio size={30} strokeWidth={1.65} />}
              tone="success"
            />
            <SourceMetricTile
              eyebrow="异常告警"
              label="需处理连接"
              value={sourceSummaryValue(
                sourceSummary?.abnormalCount,
                summaryState,
              )}
              detail="需要人工处理"
              icon={<TriangleAlert size={30} strokeWidth={1.65} />}
              tone="warning"
            />
          </div>
          )
        }
        filters={
          <FilterToolbar
            label="数据源筛选"
            collapsible
            collapseOnApply
            activeFilterCount={activeFilterCount}
            collapsedSummary={compactFilterSummary(search)}
            onApply={() =>
              applySearch({
                q: draft.q || undefined,
                sourceType: draft.sourceType ? [draft.sourceType] : [],
                administrativeState: draft.administrativeState
                  ? [draft.administrativeState]
                  : [],
                connectivity: draft.connectivity ? [draft.connectivity] : [],
                credentialState: draft.credentialState
                  ? [draft.credentialState]
                  : [],
                sort: draft.sort,
                limit: draft.limit,
              })
            }
            onReset={resetFilters}
          >
            <label className={styles.filterField}>
              <span>搜索</span>
              <Input
                value={draft.q}
                placeholder="名称或稳定 ID"
                allowClear
                onChange={(event) =>
                  setDraft((current) => ({ ...current, q: event.target.value }))
                }
              />
            </label>
            <label className={styles.filterField}>
              <span>连接器</span>
              <Select
                value={draft.sourceType}
                options={[
                  { label: "全部", value: "" },
                  { label: "边缘代理", value: "EDGE_AGENT" },
                  { label: "OSS 导入", value: "OSS_IMPORT" },
                ]}
                onChange={(sourceType) =>
                  setDraft((current) => ({ ...current, sourceType }))
                }
              />
            </label>
            <label className={styles.filterField}>
              <span>启用状态</span>
              <Select
                value={draft.administrativeState}
                options={[
                  { label: "全部", value: "" },
                  { label: "已启用", value: "ENABLED" },
                  { label: "已停用", value: "DISABLED" },
                ]}
                onChange={(administrativeState) =>
                  setDraft((current) => ({ ...current, administrativeState }))
                }
              />
            </label>
            <label className={styles.filterField}>
              <span>连通状态</span>
              <Select
                value={draft.connectivity}
                options={[
                  { label: "全部", value: "" },
                  { label: "在线", value: "ONLINE" },
                  { label: "降级", value: "DEGRADED" },
                  { label: "离线", value: "OFFLINE" },
                  { label: "认证失败", value: "AUTH_FAILED" },
                  { label: "配置错误", value: "CONFIG_ERROR" },
                ]}
                onChange={(connectivity) =>
                  setDraft((current) => ({ ...current, connectivity }))
                }
              />
            </label>
            <details>
              <summary>更多筛选</summary>
              <label className={styles.filterField}>
                <span>凭据状态</span>
                <Select
                  value={draft.credentialState}
                  options={[
                    { label: "全部", value: "" },
                    { label: "已配置", value: "CONFIGURED" },
                    { label: "缺失", value: "MISSING" },
                    { label: "待轮换", value: "ROTATION_DUE" },
                    { label: "已过期", value: "EXPIRED" },
                    { label: "已撤销", value: "REVOKED" },
                    { label: "无效", value: "INVALID" },
                  ]}
                  onChange={(credentialState) =>
                    setDraft((current) => ({ ...current, credentialState }))
                  }
                />
              </label>
            </details>
          </FilterToolbar>
        }
        state={
          <div className={styles.contentStack}>
            {page.data?.componentErrors.map((error) => (
              <Alert
                type="error"
                showIcon
                key={`${error.component}-${error.requestId}`}
                title={`${error.component} 区域暂不可用`}
                description={
                  <span>
                    {error.message}（请求 ID：<code>{error.requestId}</code>）
                  </span>
                }
              />
            ))}
            <Flex justify="flex-end">
              <label className={styles.sortField}>
                <span>排序</span>
                <Select
                  value={search.sort}
                  options={[
                    { label: "最近更新", value: "updatedAt:desc" },
                    { label: "名称", value: "name:asc" },
                    { label: "最近测试", value: "lastTestAt:desc" },
                  ]}
                  onChange={(sort) => applySearch({ sort })}
                />
              </label>
            </Flex>
            {listContent}
          </div>
        }
      />

      <ExternalSourceInspector
        open={Boolean(search.sourceId)}
        loading={detail.isPending && Boolean(search.sourceId)}
        detailState={detailState}
        detailError={detail.error}
        isFetching={detail.isFetching}
        source={detail.data}
        robotPending={detailRobot.isPending}
        robot={detailRobot.data}
        canManage={canManage}
        canEdit={Boolean(editorInitial?.binding)}
        connectionJobId={connectionJobId}
        testConnectionPending={testMutation.isPending}
        testConnectionError={testMutation.error}
        onClose={() => {
          setStateDialog(false);
          setDeleteDialog(false);
          setEditDialog(false);
          setRotateDialog(false);
          applySearch({ sourceId: undefined });
        }}
        onRefetch={() => void detail.refetch()}
        onOpenEdit={() => {
          updateMutation.reset();
          setEditDialog(true);
        }}
        onOpenRotate={() => {
          rotateMutation.reset();
          setRotateDialog(true);
        }}
        onTestConnection={() => {
          if (!scope || !detail.data) return;
          testMutation.reset();
          setConnectionJobId("");
          testMutation.mutate(
            {
              scope,
              sourceId: detail.data.id,
              etag: detail.data.etag,
              idempotencyKey: createMutationIntentKey(),
              body: {
                observed_config_version: detail.data.configVersion,
                observed_credential_version: detail.data.credentialVersion,
              },
            },
            {
              onSuccess: (wire) => {
                setConnectionJobId(wire.job.job_id);
                void detail.refetch();
              },
            },
          );
        }}
        onOpenState={() => {
          stateMutation.reset();
          setStateDialog(true);
        }}
        onOpenDelete={() => setDeleteDialog(true)}
      />

      <SourceEditorDialog
        organizationId={scope?.organizationId ?? null}
        open={
          search.intent === "create" &&
          canManage &&
          Boolean(page.data?.allowedActions.includes("CREATE"))
        }
        mode="create"
        initialKind={
          search.sourceType.length === 1 &&
          ["EDGE_AGENT", "OSS_IMPORT"].includes(search.sourceType[0] ?? "")
            ? (search.sourceType[0] as SourceEditorKind)
            : "EDGE_AGENT"
        }
        externalOnly
        pending={createFlowPending || createMutation.isPending}
        canProvisionRobot={canProvisionRobot}
        provisioningPhase={createFlowPhase}
        errorMessage={
          createFlowError ?? safeOperationError(createMutation.error)
        }
        onClose={() => {
          setCreateFlowError(null);
          setCreateFlowPhase("idle");
          applySearch({ intent: undefined });
        }}
        onSubmit={(draft) => void createSource(draft)}
      />
      {editorInitial?.binding ? (
        <SourceEditorDialog
          organizationId={scope?.organizationId ?? null}
          open={editDialog}
          mode="update"
          pending={updateMutation.isPending}
          errorMessage={safeOperationError(updateMutation.error)}
          initial={{ ...editorInitial, binding: editorInitial.binding }}
          onClose={() => setEditDialog(false)}
          onSubmit={updateSource}
        />
      ) : null}
      {detail.data ? (
        <CredentialRotationDialog
          open={rotateDialog}
          sourceId={detail.data.id}
          pending={rotateMutation.isPending}
          errorMessage={safeOperationError(rotateMutation.error)}
          onClose={() => setRotateDialog(false)}
          onConfirm={(token, reason) => {
            if (!scope) return;
            rotateMutation.mutate(
              {
                scope,
                sourceId: detail.data.id,
                etag: detail.data.etag,
                idempotencyKey: createMutationIntentKey(),
                body: { credential_input: { kind: "TOKEN", token }, reason },
              },
              { onSuccess: () => setRotateDialog(false) },
            );
          }}
        />
      ) : null}
      {detail.data ? (
        <ConfirmSourceStateDialog
          open={stateDialog}
          sourceId={detail.data.id}
          action={
            detail.data.administrativeState === "ENABLED" ? "disable" : "enable"
          }
          pending={stateMutation.isPending}
          blockedReasons={detail.data.blockedReasons}
          preflight={statePreflight}
          currentScopeKey={currentScopeKey}
          conflict={stateConflict}
          onClose={() => setStateDialog(false)}
          onResolveConflict={() => {
            stateMutation.reset();
            void detail.refetch();
          }}
          onConfirm={() => {
            if (!scope) return;
            stateMutation.mutate(
              {
                scope,
                sourceId: detail.data.id,
                etag: detail.data.etag,
                idempotencyKey: createMutationIntentKey(),
                body: {
                  reason: "用户确认",
                  expected_administrative_state:
                    detail.data.administrativeState,
                },
              },
              { onSuccess: () => setStateDialog(false) },
            );
          }}
        />
      ) : null}
      {detail.data ? (
        <ConnectorDeleteConfirmDialog
          open={deleteDialog}
          sourceId={detail.data.id}
          blockedReasons={detail.data.blockedReasons}
          currentScopeKey={currentScopeKey}
          onClose={() => setDeleteDialog(false)}
        />
      ) : null}
    </section>
  );
}
