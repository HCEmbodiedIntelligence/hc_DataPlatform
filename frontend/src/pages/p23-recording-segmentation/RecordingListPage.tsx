import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, Button, Drawer, Pagination } from "antd";
import {
  BadgeCheck,
  ClipboardCheck,
  Clock3,
  RefreshCw,
  Scissors,
  Settings2,
  Sparkles,
} from "lucide-react";
import { useDeferredValue, useMemo, useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { useCapabilities } from "../../shared/auth/use-capabilities";
import { recordingPreviewPath } from "../../shared/routing/navigation-routes";
import { useShellStore } from "../../shared/scope/shell-store";
import { StandardPageScaffold } from "../../shared/ui/layout/StandardPageScaffold";
import { PageState } from "../../shared/ui/state/PageState";
import { WorkflowQueuePage } from "../../shared/ui/workflow/WorkflowQueuePage";
import {
  type ContinuousRecording,
  type RecordingGateway,
  type RecordingScope,
} from "./model/api";
import { formatDuration } from "./model/model";
import {
  recordingFileName,
  recordingRobotName,
  recordingSearchValues,
  recordingTaskNumber,
} from "./model/presentation";
import { recordingQualityLabel } from "./model/quality";
import { FrameTrimModal } from "./components/FrameTrimModal";
import { RecordingCleanupWorkspace } from "./components/RecordingCleanupWorkspace";
import {
  progressLocation,
  RecordingIngestProgress,
} from "./components/RecordingIngestProgress";
import {
  durationOf,
  pageError,
  type RecordingPageProps,
  type RecordingQueueStage,
  recordingQueueStage,
  recordingRowActionLabel,
  statusTag,
  useRecordingScope,
} from "./model/recording-helpers";
import styles from "./styles.module.css";

const PAGE_SIZE = 10;

type QuickTrimContext = {
  readonly datasetIds: readonly string[];
  readonly thresholds?: Readonly<Record<string, number>>;
};

export function RecordingListPage({
  gateway,
  capabilityOverride,
}: {
  readonly gateway: RecordingGateway;
  readonly capabilityOverride?: RecordingPageProps["capabilityOverride"];
}) {
  const navigate = useNavigate();
  const scope = useRecordingScope();
  const scopeKey = useShellStore((state) => state.scopeKey);
  const [searchParams, setSearchParams] = useSearchParams();
  const queryClient = useQueryClient();
  const [frameTrimOpen, setFrameTrimOpen] = useState(false);
  const [quickTrimContext, setQuickTrimContext] =
    useState<QuickTrimContext | null>(null);
  const query = searchParams.get("q") ?? "";
  const deferredQuery = useDeferredValue(query);
  const requestedStage = searchParams.get("stage");
  const page = Math.max(1, Number(searchParams.get("page")) || 1);
  const stage: RecordingQueueStage =
    requestedStage === "INGESTING" ||
    requestedStage === "QUALITY" ||
    requestedStage === "REVIEW" ||
    requestedStage === "SLICED" ||
    requestedStage === "CLEANUP"
      ? requestedStage
      : "PENDING";

  const list = useQuery({
    queryKey: ["continuous-recordings", scopeKey],
    queryFn: ({ signal }) => gateway.list(scope as RecordingScope, signal),
    enabled: scope !== null,
    retry: false,
    staleTime: 10_000,
    refetchInterval: (q) => {
      if (q.state.error) return false;
      const items = q.state.data?.items;
      if (!items) return 5_000;
      const hasActive = items.some(
        (item) =>
          item.status === "PENDING_QC" ||
          item.status === "QC_RUNNING" ||
          (item.ingest_mode === "WHOLE_RECORDING" &&
            item.status === "SLICED" &&
            item.whole_episode_status != null &&
            !["READY", "FAILED", "QC_FAILED", "DISCARDED"].includes(
              item.whole_episode_status,
            )),
      );
      return hasActive ? 5_000 : 30_000;
    },
  });

  const progressId = searchParams.get("progress");
  const progressRow = list.data?.items.find(
    (item) => item.recording_id === progressId,
  );
  const fallbackDetail = useQuery({
    queryKey: ["continuous-recording", scopeKey, progressId],
    queryFn: ({ signal }) => gateway.detail(scope!, progressId!, signal),
    enabled: Boolean(scope && progressId && list.isSuccess && !progressRow),
    retry: false,
  });
  const selected = progressRow ?? fallbackDetail.data?.data;
  const capabilities = useCapabilities();
  const canManage =
    capabilityOverride === "manage" ||
    (capabilityOverride === undefined &&
      (capabilities.has("upload.manage") ||
        capabilities.has("annotation.edit")));

  const openRecording = (item: ContinuousRecording) => {
    const wholePending =
      item.ingest_mode === "WHOLE_RECORDING" &&
      (recordingQualityLabel(item) || item.whole_episode_status !== "READY");
    navigate(
      wholePending
        ? progressLocation(item)
        : `/recordings/${encodeURIComponent(item.recording_id)}/slice`,
    );
  };

  const closeProgress = () => {
    const next = new URLSearchParams(searchParams);
    next.delete("progress");
    setSearchParams(next, { replace: true });
  };

  const rows = useMemo(() => {
    const normalized = deferredQuery.trim().toLocaleLowerCase("zh-CN");
    return (list.data?.items ?? [])
      .filter((recording) => {
        if (
          recording.quality_discarded_at ||
          recordingQueueStage(recording) !== stage
        )
          return false;
        if (!normalized) return true;
        return recordingSearchValues(recording).some((value) =>
          value.toLocaleLowerCase("zh-CN").includes(normalized),
        );
      })
      .toSorted((left, right) =>
        right.capture_started_at.localeCompare(left.capture_started_at),
      );
  }, [deferredQuery, list.data?.items, stage]);

  const counts = useMemo<Record<RecordingQueueStage, number>>(() => {
    const next = { QUALITY: 0, INGESTING: 0, PENDING: 0, REVIEW: 0, SLICED: 0, CLEANUP: 0 };
    for (const recording of list.data?.items ?? []) {
      if (!recording.quality_discarded_at)
        next[recordingQueueStage(recording)] += 1;
    }
    return next;
  }, [list.data?.items]);

  const updateQuery = (value: string) => {
    const normalized = value.normalize("NFC").slice(0, 100);
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        next.delete("page");
        if (normalized) next.set("q", normalized);
        else next.delete("q");
        return next;
      },
      { replace: true },
    );
  };

  const stageHref = (nextStage: RecordingQueueStage) => {
    const next = new URLSearchParams(searchParams);
    next.delete("page");
    next.delete("progress");
    if (nextStage === "PENDING") next.delete("stage");
    else next.set("stage", nextStage);
    const encoded = next.toString();
    return encoded ? `/recordings?${encoded}` : "/recordings";
  };

  if (scope && list.isPending) {
    return (
      <StandardPageScaffold
        header={{ title: "录制切片" }}
        state={<PageState state="loading" layout="list" label="录制列表" />}
      />
    );
  }
  if (list.isError) {
    return (
      <StandardPageScaffold
        header={{ title: "录制切片" }}
        state={
          <PageState
            state="error"
            title="录制列表加载失败"
            description={pageError(list.error, "暂时无法读取连续录制。")}
            onRetry={() => void list.refetch()}
          />
        }
      />
    );
  }

  const currentPage = Math.min(
    page,
    Math.max(1, Math.ceil(rows.length / PAGE_SIZE)),
  );
  const pageRows = rows.slice(
    (currentPage - 1) * PAGE_SIZE,
    currentPage * PAGE_SIZE,
  );

  return (
    <>
      <WorkflowQueuePage
        title="录制切片"
        breadcrumbs={[
          { key: "production", label: "数据生产" },
          { key: "recordings", label: "录制切片" },
        ]}
        density="compact"
        headerActions={
          stage === "CLEANUP" ? (
            <>
              <Link to="/settings/quality-rules?tab=model-qc">
                <Settings2 aria-hidden="true" size={16} />
                管理质检方案
              </Link>
              <button
                disabled={!scope}
                type="button"
                onClick={() => {
                  void Promise.all([
                    queryClient.invalidateQueries({ queryKey: ["model-qc-status", scopeKey] }),
                    queryClient.invalidateQueries({ queryKey: ["model-qc-schemes", scopeKey] }),
                    queryClient.invalidateQueries({ queryKey: ["model-qc-jobs", scopeKey] }),
                    queryClient.invalidateQueries({ queryKey: ["cleanup-datasets", scopeKey] }),
                  ]);
                }}
              >
                <RefreshCw aria-hidden="true" size={16} />
                刷新
              </button>
            </>
          ) : (
            <>
              {canManage ? (
                <button
                  disabled={!scope}
                  type="button"
                  onClick={() => {
                    setQuickTrimContext(null);
                    setFrameTrimOpen(true);
                  }}
                >
                  <Scissors aria-hidden="true" size={16} />
                  帧级裁剪
                </button>
              ) : null}
              <button
                disabled={!scope || list.isFetching}
                type="button"
                onClick={() => void list.refetch()}
              >
                <RefreshCw aria-hidden="true" size={16} />
                {list.isFetching ? "刷新中…" : "刷新"}
              </button>
            </>
          )
        }
        stages={[
          {
            key: "QUALITY",
            label: "录制质检",
            description: "上传后自动检查整段录制",
            queueDescription:
              "等待质检、正在质检或质检未通过的录制。通过后自动对齐并整段入库。",
            emptyDescription: "当前没有待完成的录制质检。",
            icon: ClipboardCheck,
            count: counts.QUALITY,
            href: stageHref("QUALITY"),
          },
          {
            key: "INGESTING",
            label: "整段入库",
            description: "自动对齐并准备数据",
            queueDescription: "正在整段入库或需要处理入库问题的录制。",
            emptyDescription: "当前没有等待入库的录制。",
            icon: Clock3,
            count: counts.INGESTING,
            href: stageHref("INGESTING"),
          },
          {
            key: "PENDING",
            label: "切片与标注",
            description: "在已入库数据上划分片段",
            queueDescription:
              "新录制整段入库后，在同一工作台划分片段并标注；历史录制仍可继续原有切片。",
            emptyDescription: "连续录制完成自动入库后会进入此队列。",
            icon: Scissors,
            count: counts.PENDING,
            href: stageHref("PENDING"),
          },
          {
            key: "REVIEW",
            label: "待检查",
            description: "检查边界并确认切片",
            queueDescription: "已有切片草稿，等待检查边界和 Episode 信息。",
            emptyDescription: "保存的人工草稿或模型建议会进入此队列。",
            icon: ClipboardCheck,
            count: counts.REVIEW,
            href: stageHref("REVIEW"),
          },
          {
            key: "SLICED",
            label: "历史切片",
            description: "查看已生成的 Episode",
            queueDescription: "按片段查看与播放已生成的 Episode。",
            emptyDescription: "提交成片后的录制会进入此队列。",
            icon: BadgeCheck,
            count: counts.SLICED,
            href: stageHref("SLICED"),
          },
          {
            key: "CLEANUP",
            label: "清理任务",
            description: "手动运行 L2 裁剪与 L3 模型质检",
            queueDescription:
              "手动选择数据集和质检方案运行 L2 帧级裁剪与 L3 模型语义质检，一键同步至数据标注审核。",
            emptyDescription: "选择数据集和质检方案后手动开始清理任务。",
            icon: Sparkles,
            href: stageHref("CLEANUP"),
          },
        ]}
        selectedStage={stage}
        stageNavigationLabel="录制切片状态"
        visibleCount={rows.length}
        resultLabel="条录制"
        search={{
          id: "recording-search",
          name: "recording-search",
          label: "搜索文件名、机器人名称或任务编号",
          placeholder: "搜索文件名 / 机器人 / 任务编号…",
          value: query,
          meta: `${counts[stage]} 条处于此状态 · 共 ${list.data?.total ?? 0} 条录制`,
          onChange: updateQuery,
        }}
        customPanel={
          stage === "CLEANUP" ? (
            <RecordingCleanupWorkspace
              scope={scope}
              onOpenQuickTrim={(ctx) => {
                setQuickTrimContext(ctx);
                setFrameTrimOpen(true);
              }}
            />
          ) : undefined
        }
        pagination={
          stage === "CLEANUP" ? null : (
          <Pagination
            current={currentPage}
            total={rows.length}
            pageSize={PAGE_SIZE}
            showSizeChanger={false}
            onChange={(value) => {
              setSearchParams((prev) => {
                const next = new URLSearchParams(prev);
                if (value <= 1) next.delete("page");
                else next.set("page", String(value));
                return next;
              });
            }}
          />
          )
        }
        tableLabel="录制表"
        table={
          <table className={styles.recordingTable}>
            <caption>{stage} 录制列表</caption>
            <thead>
              <tr>
                <th>录制文件名</th>
                <th>当前状态</th>
                <th>机器人 / 采集任务</th>
                <th>采集时间</th>
                <th>时长</th>
                <th>原始视频</th>
                <th>切片版本</th>
                <th className={styles.actionCol}>操作</th>
              </tr>
            </thead>
            <tbody>
              {pageRows.map((recording) => (
                <tr
                  key={recording.recording_id}
                  className={styles.recordingRow}
                  tabIndex={0}
                  aria-label={`打开录制 ${recordingFileName(recording)}`}
                  onClick={(event) => {
                    if (
                      !(event.target as HTMLElement).closest("a,button,input")
                    )
                      openRecording(recording);
                  }}
                  onKeyDown={(event) => {
                    if (
                      event.target === event.currentTarget &&
                      (event.key === "Enter" || event.key === " ")
                    ) {
                      event.preventDefault();
                      openRecording(recording);
                    }
                  }}
                >
                  <th scope="row">
                    <span
                      className={styles.recordingFileName}
                      title={recordingFileName(recording)}
                    >
                      {recordingFileName(recording)}
                    </span>
                  </th>
                  <td>{statusTag(recording)}</td>
                  <td>
                    <span
                      className={styles.recordingPrimary}
                      title={recordingRobotName(recording)}
                    >
                      {recordingRobotName(recording)}
                    </span>
                    <small>
                      {(() => {
                        const taskNum = recordingTaskNumber(recording);
                        return taskNum === "—" ? "—" : `任务 #${taskNum}`;
                      })()}
                    </small>
                  </td>
                  <td>
                    <time dateTime={recording.capture_started_at}>
                      {new Intl.DateTimeFormat("zh-CN", {
                        dateStyle: "medium",
                        timeStyle: "short",
                      }).format(new Date(recording.capture_started_at))}
                    </time>
                  </td>
                  <td>
                    <span className={styles.recordingDuration}>
                      <Clock3 aria-hidden="true" size={13} />
                      {formatDuration(durationOf(recording))}
                    </span>
                  </td>
                  <td>
                    <span className={styles.numeric}>
                      {recording.video_asset_count} 路
                    </span>
                  </td>
                  <td>
                    <span className={styles.numeric}>
                      r{recording.current_revision}
                    </span>
                  </td>
                  <td className={styles.actionCol}>
                    <div className={styles.actionCell}>
                      <Button
                        type="link"
                        onClick={() => openRecording(recording)}
                      >
                        {recordingRowActionLabel(recording)}
                      </Button>
                      {recording.schema_version === "continuous-recording/v2" && (
                        <Link to={recordingPreviewPath(recording.recording_id)}>
                          预览原始数据
                        </Link>
                      )}
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        }
        emptyActionLabel={query ? "清除搜索" : "重新检查队列"}
        emptyActionDisabled={!query && !scope}
        onEmptyAction={() => {
          if (query) updateQuery("");
          else if (scope) void list.refetch();
        }}
      />
      <Drawer
        open={Boolean(scope && progressId)}
        onClose={closeProgress}
        destroyOnHidden
        title={selected ? recordingFileName(selected) : "入库进度"}
      >
        {scope && selected ? (
          <RecordingIngestProgress
            key={selected.recording_id}
            recording={selected}
            scope={scope}
            gateway={gateway}
            canManage={canManage}
          />
        ) : fallbackDetail.isError ? (
          <Alert
            type="error"
            title="录制加载失败"
            action={
              <Button onClick={() => void fallbackDetail.refetch()}>重试</Button>
            }
          />
        ) : (
          <PageState state="loading" layout="list" label="录制进度" />
        )}
      </Drawer>
      <FrameTrimModal
        open={frameTrimOpen}
        onClose={() => {
          setFrameTrimOpen(false);
          setQuickTrimContext(null);
        }}
        scope={scope}
        gateway={gateway}
        initialDatasetIds={quickTrimContext?.datasetIds}
        initialThresholds={quickTrimContext?.thresholds}
      />
    </>
  );
}
