import {
  Alert,
  Button,
  Flex,
  Select,
  Typography,
} from "antd";
import { Plus, RefreshCw, Upload } from "lucide-react";
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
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
  PageState,
  StandardPageScaffold,
  type DangerPreflightEvidence,
} from "../../shared/ui";
import { DataSourceTable } from "./components/DataSourceTable";
import { ExternalSourcesFilterBar, ExternalSourcesSummaryBar } from "./components/ExternalSourcesMetricsAndFilters";
import { useCreateExternalSource } from "./model/useCreateExternalSource";
import { ExternalSourceInspector } from "./components/ExternalSourceInspector";
import {
  ConfirmSourceStateDialog,
  ConnectorDeleteConfirmDialog,
  CredentialRotationDialog,
} from "./components/SourceActionDialogs";
import {
  SourceEditorDialog,
  type SourceDraft,
  type SourceEditorKind,
} from "./components/SourceEditorDialog";
import {
  dataSourcesQueryCodec,
  updateDataSourcesSearch,
  type DataSourcesSearch,
} from "./query-codec";
import {
  conflictFrom,
  filterDraft,
  listState,
  requestId,
  safeOperationError,
  stateFromError,
  type FilterDraft,
} from "./external-helpers";
import styles from "./styles.module.css";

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

  const applySearch = useCallback(
    (patch: Partial<DataSourcesSearch>) => {
      const next = updateDataSourcesSearch(search, patch);
      setParams(dataSourcesQueryCodec.build(next));
    },
    [search, setParams],
  );

  const {
    createFlowPending,
    createFlowPhase,
    createFlowError,
    createSource,
    resetCreateFlow,
  } = useCreateExternalSource({
    scope,
    applySearch,
    createMutation,
    createRobotMutation,
    bindRobotModelMutation,
  });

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
    resetCreateFlow();
    applySearch({
      intent: "create",
      ...(initialKind ? { sourceType: [initialKind] } : {}),
    });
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
          <ExternalSourcesSummaryBar
            summaryState={summaryState}
            sourceSummary={sourceSummary}
          />
        }
        filters={
          <ExternalSourcesFilterBar
            activeFilterCount={activeFilterCount}
            search={search}
            draft={draft}
            setDraft={setDraft}
            applySearch={applySearch}
            resetFilters={resetFilters}
          />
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
          resetCreateFlow();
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
