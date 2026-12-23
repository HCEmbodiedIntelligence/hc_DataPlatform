import { useMutation, useQuery } from "@tanstack/react-query";
import {
  Alert,
  Button,
  Checkbox,
  InputNumber,
  Modal,
  Select,
  Statistic,
  Table,
  Tag,
} from "antd";
import type { ColumnsType } from "antd/es/table";
import { Scissors } from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { annotationRoutes } from "../../../features/annotation/routing";
import {
  fetchDatasets,
  type DatasetListItemVm,
} from "../../../features/datasets/api";
import { useCapabilities } from "../../../shared/auth/use-capabilities";
import { useShellStore } from "../../../shared/scope/shell-store";
import type {
  FrameTrimBatchResponse,
  FrameTrimEpisodeItem,
  RecordingGateway,
  RecordingScope,
} from "../model/api";
import { pageError } from "../model/recording-helpers";
import styles from "../styles.module.css";

const STATUS_META: Readonly<
  Record<FrameTrimEpisodeItem["status"], { label: string; color: string }>
> = {
  WILL_TRIM: { label: "待裁剪", color: "processing" },
  TRIMMED: { label: "已写入草稿", color: "success" },
  NO_TRIM_NEEDED: { label: "无需裁剪", color: "default" },
  ALREADY_MATCHED: { label: "区间已一致", color: "cyan" },
  NO_MOTION: { label: "无明显运动", color: "warning" },
  TOO_SHORT: { label: "帧数过少", color: "default" },
  SKIPPED_SUBMITTED: { label: "待审核跳过", color: "warning" },
  SKIPPED_APPROVED: { label: "已审跳过", color: "default" },
  FAILED: { label: "失败", color: "error" },
};

function formatSeconds(frames: number, fps: number | null): string {
  if (!fps || fps <= 0) return "";
  return ` (${(frames / fps).toFixed(2)}s)`;
}

export function FrameTrimModal({
  open,
  onClose,
  scope,
  gateway,
  initialDatasetIds,
  initialThresholds,
}: {
  readonly open: boolean;
  readonly onClose: () => void;
  readonly scope: RecordingScope | null;
  readonly gateway: RecordingGateway;
  readonly initialDatasetIds?: readonly string[];
  readonly initialThresholds?: Readonly<Record<string, number>>;
}) {
  const capabilities = useCapabilities();
  const canAutoApprove =
    capabilities.has("annotation.review") &&
    capabilities.has("annotation.submit");
  const scopeKey = useShellStore((state) => state.scopeKey);
  const [selectedDatasetIds, setSelectedDatasetIds] = useState<string[]>([]);
  const [thresholdRad, setThresholdRad] = useState<number>(0.02);
  const [headBufferFrames, setHeadBufferFrames] = useState<number>(5);
  const [tailBufferFrames, setTailBufferFrames] = useState<number>(10);
  const [reopenApproved, setReopenApproved] = useState<boolean>(true);
  const [autoApprove, setAutoApprove] = useState<boolean>(false);
  const [searchText, setSearchText] = useState<string>("");
  const [result, setResult] = useState<FrameTrimBatchResponse | null>(null);
  const [resultKind, setResultKind] = useState<"preview" | "apply" | null>(null);
  const wasOpenRef = useRef(false);

  useEffect(() => {
    if (open && !wasOpenRef.current) {
      if (initialDatasetIds && initialDatasetIds.length > 0) {
        setSelectedDatasetIds([...initialDatasetIds]);
      }
      if (initialThresholds) {
        if (typeof initialThresholds.threshold_rad === "number") {
          setThresholdRad(initialThresholds.threshold_rad);
        }
        if (typeof initialThresholds.head_buffer_frames === "number") {
          setHeadBufferFrames(Math.trunc(initialThresholds.head_buffer_frames));
        }
        if (typeof initialThresholds.tail_buffer_frames === "number") {
          setTailBufferFrames(Math.trunc(initialThresholds.tail_buffer_frames));
        }
      }
      setResult(null);
      setResultKind(null);
    }
    wasOpenRef.current = open;
  }, [initialDatasetIds, initialThresholds, open]);

  const datasetsQuery = useQuery({
    queryKey: ["frame-trim-datasets", scopeKey, searchText || null],
    queryFn: ({ signal }) =>
      fetchDatasets(
        {
          sort: "activityDesc",
          limit: 100,
          ...(searchText ? { q: searchText } : {}),
        },
        signal,
      ),
    enabled: open && scope !== null,
    staleTime: 15_000,
  });

  const datasetOptions = useMemo(() => {
    const items: readonly DatasetListItemVm[] = datasetsQuery.data?.items ?? [];
    return items.map((item) => ({
      value: item.datasetId,
      label: `${item.name}（${item.episodeCount} 回合）`,
    }));
  }, [datasetsQuery.data?.items]);

  const previewMutation = useMutation({
    mutationFn: () => {
      if (!scope || !gateway.previewFrameTrim) {
        throw new Error("当前环境未启用帧级裁剪预览接口。");
      }
      return gateway.previewFrameTrim(scope, {
        dataset_ids: selectedDatasetIds,
        threshold_rad: thresholdRad,
        head_buffer_frames: headBufferFrames,
        tail_buffer_frames: tailBufferFrames,
        reopen_approved: reopenApproved,
      });
    },
    onSuccess: (data) => {
      setResult(data);
      setResultKind("preview");
    },
  });

  const applyMutation = useMutation({
    mutationFn: () => {
      if (!scope || !gateway.applyFrameTrim) {
        throw new Error("当前环境未启用帧级裁剪执行接口。");
      }
      return gateway.applyFrameTrim(scope, {
        dataset_ids: selectedDatasetIds,
        threshold_rad: thresholdRad,
        head_buffer_frames: headBufferFrames,
        tail_buffer_frames: tailBufferFrames,
        reopen_approved: reopenApproved,
        auto_approve: canAutoApprove && autoApprove,
      });
    },
    onSuccess: (data) => {
      setResult(data);
      setResultKind("apply");
    },
  });

  const busy = previewMutation.isPending || applyMutation.isPending;
  const activeError = previewMutation.error ?? applyMutation.error;
  const canRun =
    Boolean(scope) &&
    selectedDatasetIds.length > 0 &&
    Boolean(gateway.previewFrameTrim && gateway.applyFrameTrim) &&
    !busy;

  const avgHead =
    result && result.total_episodes > 0
      ? (result.total_head_trimmed / result.total_episodes).toFixed(1)
      : "0.0";
  const avgTail =
    result && result.total_episodes > 0
      ? (result.total_tail_trimmed / result.total_episodes).toFixed(1)
      : "0.0";

  const columns: ColumnsType<FrameTrimEpisodeItem> = [
    {
      title: "Episode / 文件",
      key: "episode",
      width: 220,
      ellipsis: true,
      render: (_, row) => (
        <span title={row.source_file_name ?? row.episode_id}>
          {row.source_file_name ?? row.episode_id}
        </span>
      ),
    },
    {
      title: "总帧数",
      dataIndex: "total_frames",
      width: 76,
      align: "right",
    },
    {
      title: "运动起点 t_move",
      dataIndex: "t_move",
      width: 112,
      align: "right",
      render: (value: number | null, row) =>
        value === null ? "—" : `${value}${formatSeconds(value, row.fps)}`,
    },
    {
      title: "开头裁剪",
      dataIndex: "head_trimmed",
      width: 110,
      align: "right",
      render: (value: number, row) =>
        value > 0 ? `0–${row.keep_start} (${value})` : "0",
    },
    {
      title: "结尾裁剪",
      dataIndex: "tail_trimmed",
      width: 120,
      align: "right",
      render: (value: number, row) =>
        value > 0 ? `${row.keep_end}–${row.total_frames} (${value})` : "0",
    },
    {
      title: "保留帧数",
      dataIndex: "kept_frames",
      width: 82,
      align: "right",
    },
    {
      title: "状态",
      dataIndex: "status",
      width: 116,
      render: (status: FrameTrimEpisodeItem["status"], row) => {
        const meta = STATUS_META[status] ?? { label: status, color: "default" };
        return (
          <Tag color={meta.color} title={row.message ?? undefined}>
            {meta.label}
          </Tag>
        );
      },
    },
  ];

  return (
    <Modal
      open={open}
      onCancel={onClose}
      width={920}
      destroyOnHidden
      title={
        <span className={styles.frameTrimModalTitle}>
          <Scissors aria-hidden="true" size={16} />
          帧级裁剪（首尾无效静止段）
        </span>
      }
      footer={
        <div className={styles.frameTrimFooter}>
          {selectedDatasetIds.length === 0 ? (
            <span style={{ marginRight: "auto", color: "var(--hc-color-text-muted, #64748b)", fontSize: 12, alignSelf: "center" }}>
              请先选择数据集
            </span>
          ) : null}
          <Button onClick={onClose} disabled={busy}>
            关闭
          </Button>
          {resultKind === "apply" && result && result.affected_episodes > 0 ? (
            <Link to={annotationRoutes.annotate.build()}>
              <Button type="default">前往数据标注查看与审核</Button>
            </Link>
          ) : null}
          <Button
            onClick={() => previewMutation.mutate()}
            loading={previewMutation.isPending}
            disabled={!canRun}
          >
            预览裁剪效果
          </Button>
          <Button
            type="primary"
            onClick={() => applyMutation.mutate()}
            loading={applyMutation.isPending}
            disabled={!canRun}
          >
            开始帧级裁剪
          </Button>
        </div>
      }
    >
      <div className={styles.frameTrimBody}>
        <Alert
          type="info"
          showIcon
          title="按 14 个双臂关节相对第 0 帧最大变化量 > 阈值检测运动起点 t_move"
          description="裁剪结果先写入数据标注草稿，不修改原始数据。提交审核且审核通过后正式生效，导出时自动同步裁剪 parquet 与 3 路视频并从 0 连续编号 frame_index。"
        />

        <div className={styles.frameTrimField}>
          <label htmlFor="frame-trim-datasets">选择需要裁剪的数据集</label>
          <Select
            id="frame-trim-datasets"
            mode="multiple"
            allowClear
            showSearch={{
              filterOption: false,
              onSearch: setSearchText,
            }}
            placeholder="请选择一个或多个数据集（最多 20 个）"
            loading={datasetsQuery.isFetching}
            options={datasetOptions}
            value={selectedDatasetIds}
            onChange={(values) => {
              setSelectedDatasetIds(values);
              setResult(null);
              setResultKind(null);
            }}
            style={{ width: "100%" }}
            maxCount={20}
          />
        </div>

        <div className={styles.frameTrimParams}>
          <div className={styles.frameTrimParam}>
            <label htmlFor="frame-trim-threshold">双臂运动阈值 (rad)</label>
            <InputNumber
              id="frame-trim-threshold"
              min={0.001}
              max={1}
              step={0.005}
              value={thresholdRad}
              onChange={(v) => {
                if (typeof v === "number" && v > 0) setThresholdRad(v);
              }}
              style={{ width: "100%" }}
            />
          </div>
          <div className={styles.frameTrimParam}>
            <label htmlFor="frame-trim-head">开头保留缓冲 (帧)</label>
            <InputNumber
              id="frame-trim-head"
              min={0}
              max={300}
              step={1}
              value={headBufferFrames}
              onChange={(v) => {
                if (typeof v === "number" && v >= 0) setHeadBufferFrames(Math.trunc(v));
              }}
              style={{ width: "100%" }}
            />
          </div>
          <div className={styles.frameTrimParam}>
            <label htmlFor="frame-trim-tail">结尾静止缓冲 (帧)</label>
            <InputNumber
              id="frame-trim-tail"
              min={0}
              max={300}
              step={1}
              value={tailBufferFrames}
              onChange={(v) => {
                if (typeof v === "number" && v >= 0) setTailBufferFrames(Math.trunc(v));
              }}
              style={{ width: "100%" }}
            />
          </div>
        </div>

        <Checkbox
          checked={reopenApproved}
          onChange={(e) => setReopenApproved(e.target.checked)}
        >
          重新打开已审核通过的标注任务（写入新草稿后需重新审核生效）
        </Checkbox>
        {canAutoApprove ? (
          <Checkbox
            checked={autoApprove}
            onChange={(e) => setAutoApprove(e.target.checked)}
          >
            写入后自动提交并审核通过（导出立即生效）
          </Checkbox>
        ) : null}
        <Alert
          type="info"
          showIcon
          title="导出生效说明"
          description="帧级裁剪写入标注草稿后，需审核通过才会在导出时移除静止帧；未审核草稿不会影响导出。"
        />

        {activeError ? (
          <Alert
            type="error"
            showIcon
            title="帧级裁剪操作失败"
            description={pageError(activeError, "请检查数据集与权限后重试。")}
          />
        ) : null}

        {result ? (
          <div className={styles.frameTrimResults} role="status" aria-live="polite">
            <div className={styles.frameTrimStats}>
              <Statistic title="检测回合数" value={result.total_episodes} />
              <Statistic
                title={resultKind === "apply" ? "已写入草稿" : "待裁剪回合"}
                value={result.affected_episodes}
              />
              <Statistic title="平均开头裁剪 (帧)" value={avgHead} />
              <Statistic title="平均结尾裁剪 (帧)" value={avgTail} />
              <Statistic
                title="裁剪前后总帧数"
                value={`${result.total_frames_before} → ${result.total_frames_after}`}
              />
            </div>

            {resultKind === "apply" ? (
              <Alert
                type={result.failed_episodes > 0 ? "warning" : "success"}
                showIcon
                title={`已处理 ${result.total_episodes} 条回合：写入草稿 ${result.affected_episodes} 条，自动通过 ${result.approved_episodes ?? 0} 条，跳过 ${result.skipped_episodes} 条，失败 ${result.failed_episodes} 条`}
                description={
                  (result.approved_episodes ?? 0) > 0
                    ? "已自动审核通过的回合在导出时将直接移除被裁剪静止帧；其余草稿需在“数据标注”审核通过后生效。"
                    : "请前往“数据标注”核对高亮显示的裁剪区间，提交审核且审核通过后导出才会移除这些静止帧。"
                }
              />
            ) : null}

            <Table<FrameTrimEpisodeItem>
              size="small"
              rowKey={(row) => `${row.dataset_id}:${row.data_version_id}`}
              columns={columns}
              dataSource={[...result.items]}
              pagination={{ pageSize: 8, hideOnSinglePage: true }}
              scroll={{ x: 760 }}
            />
          </div>
        ) : null}
      </div>
    </Modal>
  );
}
