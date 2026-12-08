import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Button } from "antd";
import { ArchiveRestore, Boxes, Clock3, RefreshCw, Server } from "lucide-react";
import { useState, type FormEvent } from "react";
import {
  approvePlatformRelease,
  getPlatformOperationsOverview,
  getPlatformReleaseHistory,
  queryPlatformRuntimeLogs,
  type PlatformLogFilters,
} from "../../features/platform-operations/api";
import { errorState } from "../../features/platform-operations/error-state";
import { ObjectStoreConfigurationPanel } from "../../features/platform-operations/ObjectStoreConfigurationPanel";
import { useShellStore } from "../../shared/scope/shell-store";
import { PageState, StandardPageScaffold } from "../../shared/ui";
import {
  OrganizationInitializationPanel,
  ProjectInitializationPanel,
} from "./DirectoryInitializationPanels";
import { ModelConnectionPanel } from "./ModelConnectionPanel";
import {
  BackupsPanel,
  NodesPanel,
  ReleaseGateRail,
  ReleaseHistoryPanel,
  ReleaseIdentityPanel,
} from "./ReleaseControlPanels";
import { RuntimeLogsPanel } from "./RuntimeLogsPanel";
import {
  defaultLogFilterForm,
  toLogFilters,
  type LogFilterForm,
} from "./formatters";
import styles from "./styles.module.css";

export { ObjectStoreConfigurationPanel };

export function PlatformOperationsPage() {
  const queryClient = useQueryClient();
  const currentOrgId = useShellStore((s) => s.scope?.organizationId);
  const exactPlatformCapabilities = useShellStore(
    (state) => state.platformCapabilities,
  );
  const canApproveRelease = exactPlatformCapabilities.includes(
    "platform.release.operate",
  );
  const canConfigureObjectStore =
    exactPlatformCapabilities.includes("platform.admin");
  const [form, setForm] = useState<LogFilterForm>(defaultLogFilterForm);
  const [filters, setFilters] = useState<PlatformLogFilters>(() =>
    toLogFilters(form),
  );
  const [filterError, setFilterError] = useState<string | null>(null);
  const [approvalDrafts, setApprovalDrafts] = useState<Record<string, string>>(
    {},
  );
  const [approvalError, setApprovalError] = useState<string | null>(null);

  const overview = useQuery({
    queryKey: ["platform-operations", "global", "overview"],
    queryFn: ({ signal }) => getPlatformOperationsOverview(signal),
    staleTime: 15_000,
    gcTime: 0,
    retry: 1,
  });
  const logs = useQuery({
    queryKey: ["platform-operations", "global", "logs", filters],
    queryFn: ({ signal }) => queryPlatformRuntimeLogs(filters, signal),
    staleTime: 10_000,
    gcTime: 0,
    retry: 1,
  });
  const releaseHistory = useQuery({
    queryKey: ["platform-operations", "global", "release-history"],
    queryFn: ({ signal }) => getPlatformReleaseHistory(signal),
    staleTime: 10_000,
    gcTime: 0,
    retry: 1,
  });
  const approval = useMutation({
    mutationFn: ({
      releaseId,
      stateVersion,
      reason,
    }: Readonly<{ releaseId: string; stateVersion: number; reason: string }>) =>
      approvePlatformRelease(releaseId, stateVersion, reason),
    onSuccess: async () => {
      setApprovalError(null);
      await queryClient.invalidateQueries({
        queryKey: ["platform-operations", "global", "release-history"],
      });
    },
    onError: () => {
      setApprovalError(
        "批准未写入；请确认由另一位发布操作员执行，并刷新状态修订。 ",
      );
    },
  });

  function approveRelease(releaseId: string, stateVersion: number) {
    const reason = (approvalDrafts[releaseId] ?? "").trim();
    if (reason.length < 8) {
      setApprovalError("批准理由至少需要 8 个字符。 ");
      return;
    }
    setApprovalError(null);
    approval.mutate({ releaseId, stateVersion, reason });
  }

  function submitFilters(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const from = new Date(form.occurredFrom);
    const to = new Date(form.occurredTo);
    if (
      !Number.isFinite(from.getTime()) ||
      !Number.isFinite(to.getTime()) ||
      from >= to
    ) {
      setFilterError("开始时间必须早于结束时间。");
      return;
    }
    if (to.getTime() - from.getTime() > 7 * 24 * 60 * 60_000) {
      setFilterError("单次日志检索窗口不能超过 7 天。");
      return;
    }
    setFilterError(null);
    setFilters(toLogFilters(form));
  }

  function refreshAll() {
    void Promise.all([
      overview.refetch(),
      logs.refetch(),
      releaseHistory.refetch(),
    ]);
  }

  const pageState = overview.isPending ? (
    <PageState state="loading" label="平台运维状态" layout="dashboard" />
  ) : overview.isError ? (
    <PageState
      state={errorState(overview.error)}
      label="平台运维状态"
      layout="dashboard"
      onRetry={() => void overview.refetch()}
    />
  ) : null;

  return (
    <StandardPageScaffold
      header={{
        title: "平台设置",
        breadcrumbs: [
          { key: "security", label: "安全与审计" },
          { key: "operations", label: "平台设置" },
        ],
        actions: (
          <Button
            icon={<RefreshCw aria-hidden="true" size={16} />}
            loading={
              overview.isFetching ||
              logs.isFetching ||
              releaseHistory.isFetching
            }
            onClick={refreshAll}
          >
            刷新状态
          </Button>
        ),
      }}
    >
      <div className={styles.pageGrid}>
        {canConfigureObjectStore ? (
          <section
            className={styles.initializationPanel}
            id="platform-initialization"
            aria-labelledby="platform-initialization-title"
          >
            <div className={styles.initializationHeading}>
              <div>
                <span className={styles.eyebrow}>FIRST-RUN SETUP</span>
                <h2 id="platform-initialization-title">平台初始化</h2>
              </div>
            </div>
            <div className={styles.initializationGrid}>
              <OrganizationInitializationPanel />
              <ProjectInitializationPanel />
              <ObjectStoreConfigurationPanel
                key={currentOrgId}
                organizationId={currentOrgId}
              />
              <ModelConnectionPanel />
            </div>
          </section>
        ) : null}

        {pageState}

        {overview.data ? (
          <>
            <ReleaseIdentityPanel overview={overview.data} />
            <ReleaseGateRail preflight={overview.data.upgrade_preflight} />

            <div className={styles.signalStrip} aria-label="升级信号摘要">
              <div>
                <Server aria-hidden="true" />
                <span>活动进程</span>
                <strong>{overview.data.node_count}</strong>
              </div>
              <div>
                <Boxes aria-hidden="true" />
                <span>配置修订</span>
                <strong>
                  {overview.data.nodes[0]?.applied_config_revision ?? "—"}
                </strong>
              </div>
              <div>
                <ArchiveRestore aria-hidden="true" />
                <span>目录备份</span>
                <strong>{overview.data.backup_count}</strong>
              </div>
              <div>
                <Clock3 aria-hidden="true" />
                <span>日志窗口</span>
                <strong>≤ 7 天</strong>
              </div>
            </div>

            <div className={styles.twoColumn}>
              <NodesPanel nodes={overview.data.nodes} />
              <BackupsPanel backups={overview.data.backups} />
            </div>

            {releaseHistory.isPending ? (
              <PageState state="loading" label="升级历史" />
            ) : releaseHistory.isError ? (
              <PageState
                state={errorState(releaseHistory.error)}
                label="升级历史"
                description="当前版本状态仍可使用；升级历史暂时不可用。"
                onRetry={() => void releaseHistory.refetch()}
              />
            ) : (
              <ReleaseHistoryPanel
                approvalDrafts={approvalDrafts}
                approvalError={approvalError}
                approvingReleaseId={
                  approval.isPending ? approval.variables.releaseId : null
                }
                canApprove={canApproveRelease}
                history={releaseHistory.data}
                onApprove={approveRelease}
                onDraftChange={(releaseId, value) =>
                  setApprovalDrafts((current) => ({
                    ...current,
                    [releaseId]: value,
                  }))
                }
              />
            )}

            <RuntimeLogsPanel
              filterError={filterError}
              form={form}
              logs={logs}
              onFormChange={setForm}
              onSubmit={submitFilters}
            />
          </>
        ) : null}
      </div>
    </StandardPageScaffold>
  );
}

export default PlatformOperationsPage;
