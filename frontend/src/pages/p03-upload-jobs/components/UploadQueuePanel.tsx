import { BatchQCDownload } from "../../../features/exports/BatchQCDownload";
import type { Scope } from "../../../shared/scope/model";
import { Button, Popconfirm, Progress, Tag } from "antd";
import {
  CircleAlert,
  CircleCheck,
  Pause,
  RotateCcw,
  Trash2,
  UploadCloud,
  WifiOff,
  X,
} from "lucide-react";
import {
  canDiscardRejectedLeRobot,
  type FolderBatchProgress,
  type UploadQueueItem,
} from "../../../features/ingest/upload/upload-queue-store";
import {
  formatBytes,
  formatDuration,
  type UploadProblemCopy,
} from "../../../features/ingest/upload/upload-contract";
import styles from "../../../features/ingest/upload/upload.module.css";

const queueStatusTagStyle = {
  backgroundColor: "var(--hc-color-surface)",
} as const;

const transferLabels: Readonly<
  Record<UploadQueueItem["transferStatus"], string>
> = {
  waiting: "等待上传",
  preparing: "正在建立会话",
  uploading: "正在上传",
  pausing: "正在暂停传输",
  paused: "传输已暂停",
  offline: "断网，传输已停止",
  failed: "传输失败",
  finalizing: "正在提交数据清单",
  committed: "已入库",
  cancelled: "上传已取消",
  "needs-file": "等待重新选择原文件",
};

function statusTone(status: UploadQueueItem["transferStatus"]) {
  if (status === "committed") return "success";
  if (status === "failed" || status === "cancelled") return "error";
  if (status === "paused" || status === "offline" || status === "needs-file")
    return "warning";
  if (status === "waiting") return undefined;
  return "processing";
}

function QueueItemCard(props: {
  readonly scope?: Scope | null;
  readonly item: UploadQueueItem;
  readonly canManage: boolean;
  readonly onPause: () => void;
  readonly onResume: () => void;
  readonly onRetry: () => void;
  readonly onCancel: () => void;
  readonly onReattach: (file: File) => void;
}) {
  const item = props.item;
  const percent =
    item.totalBytes > 0
      ? Math.min(100, (item.uploadedBytes / item.totalBytes) * 100)
      : 0;
  const cancellationBlocked = ["preparing", "pausing", "finalizing"].includes(
    item.transferStatus,
  );
  const mayCancel =
    !["committed", "cancelled"].includes(item.transferStatus) &&
    item.sessionId !== null &&
    item.sourceType !== "LEROBOT_NATIVE";
  const isLeRobot = item.sourceType === "LEROBOT_NATIVE";

  return (
    <article
      className={styles.queueItem}
      data-transfer-status={item.transferStatus}
      aria-label={`${item.dataPackageId} 上传传输`}
    >
      <header>
        <span className={styles.queueFileIcon} aria-hidden="true">
          <UploadCloud size={17} />
        </span>
        <div>
          <strong title={item.fileName}>
            {isLeRobot ? `原始数据 · ${item.fileName}` : item.fileName}
          </strong>
          {item.batchNumber && <span>第 {item.batchNumber} 次上传</span>}
          <span title={item.dataPackageId}>
            {isLeRobot ? `Dataset ${item.dataPackageId}` : item.dataPackageId}
          </span>
        </div>
        {isLeRobot &&
        item.transferMode &&
        ["uploading", "finalizing"].includes(item.transferStatus) ? (
          <Tag
            variant="outlined"
            color={item.transferMode === "direct" ? "success" : "gold"}
            style={queueStatusTagStyle}
            title={
              item.transferMode === "direct"
                ? "浏览器正在直传对象存储"
                : "对象存储尚未放行当前域名跨域 PUT，已自动通过平台网关中转上传"
            }
          >
            {item.transferMode === "direct" ? "OSS 直传" : "平台中转"}
          </Tag>
        ) : null}
        <Tag
          variant="outlined"
          color={statusTone(item.transferStatus)}
          style={queueStatusTagStyle}
        >
          {transferLabels[item.transferStatus]}
        </Tag>
      </header>
      <Progress
        aria-label={`${item.fileName} 上传进度`}
        percent={Number(percent.toFixed(1))}
        status={
          item.transferStatus === "failed"
            ? "exception"
            : item.transferStatus === "committed"
              ? "success"
              : ["uploading", "finalizing"].includes(item.transferStatus)
                ? "active"
                : "normal"
        }
        size="small"
        format={(value) => `${Number(value).toFixed(1)}%`}
      />
      {item.batchNumber && props.scope && item.transferStatus === "committed" && <BatchQCDownload scope={props.scope} number={item.batchNumber} />}
      <dl className={styles.queueMetrics}>
        <div>
          <dt>{isLeRobot ? "文件" : "分片"}</dt>
          <dd>
            {item.completedParts} / {item.totalParts}
          </dd>
        </div>
        <div>
          <dt>速度</dt>
          <dd>
            {item.speedBytesPerSecond
              ? `${formatBytes(item.speedBytesPerSecond)}/s`
              : "—"}
          </dd>
        </div>
        <div>
          <dt>剩余</dt>
          <dd>{formatDuration(item.remainingSeconds)}</dd>
        </div>
        <div>
          <dt>已上传 / 总大小</dt>
          <dd>
            {formatBytes(item.uploadedBytes)} / {formatBytes(item.totalBytes)}
          </dd>
        </div>
      </dl>

      {item.transferStatus === "offline" ? (
        <p className={styles.queueNotice}>
          <WifiOff size={14} aria-hidden="true" />{" "}
          网络恢复后将核对服务端分片并继续，不会从零开始。
        </p>
      ) : item.transferStatus === "paused" ? (
        <p className={styles.queueNotice}>
          <Pause size={14} aria-hidden="true" />{" "}
          上传传输已暂停；采集任务状态没有改变。
        </p>
      ) : item.failureMessage ? (
        <div className={styles.queueFailure} role="alert">
          <CircleAlert size={14} aria-hidden="true" />
          <div>
            <span>{item.failureMessage}</span>
            {item.failureCode ? (
              <code translate="no">{item.failureCode}</code>
            ) : null}
            {item.requestId ? (
              <small>
                请求 ID：<code translate="no">{item.requestId}</code>
              </small>
            ) : null}
          </div>
        </div>
      ) : null}

      {item.failedParts.length > 0 ? (
        <div className={styles.failedParts} aria-label="失败分片">
          <span>失败分片</span>
          {item.failedParts.slice(0, 8).map((part) => (
            <code key={part} translate="no">
              #{part}
            </code>
          ))}
          {item.failedParts.length > 8 ? (
            <small>+{item.failedParts.length - 8}</small>
          ) : null}
        </div>
      ) : null}

      {item.transferStatus === "needs-file" ||
      (item.transferStatus === "failed" &&
        item.failureCode === "LOCAL_FILE_SIZE_MISMATCH") ? (
        <div className={styles.reattachFile}>
          <input
            id={`reattach-${item.id}`}
            name={`reattach-upload-file-${item.id}`}
            className={styles.visuallyHidden}
            type="file"
            accept=".mcap,application/octet-stream"
            disabled={!props.canManage}
            onChange={(event) => {
              const file = event.target.files?.[0];
              if (file) props.onReattach(file);
            }}
          />
          <label
            htmlFor={`reattach-${item.id}`}
            aria-disabled={!props.canManage}
          >
            重新选择同一原文件并续传
          </label>
        </div>
      ) : null}

      <footer>
        {canDiscardRejectedLeRobot(item) ? (
          <Button
            size="small"
            disabled={!props.canManage}
            onClick={props.onCancel}
          >
            移除并重新选择
          </Button>
        ) : null}
        {item.transferStatus === "uploading" ? (
          <Button
            size="small"
            icon={<Pause aria-hidden="true" size={13} />}
            disabled={!props.canManage || (isLeRobot && !item.sessionId)}
            onClick={props.onPause}
          >
            暂停传输
          </Button>
        ) : ["paused", "offline"].includes(item.transferStatus) ? (
          <Button
            size="small"
            icon={<RotateCcw aria-hidden="true" size={13} />}
            disabled={!props.canManage}
            onClick={props.onResume}
          >
            继续传输
          </Button>
        ) : item.transferStatus === "failed" &&
          isLeRobot &&
          !canDiscardRejectedLeRobot(item) ? (
          <Button
            size="small"
            icon={<RotateCcw aria-hidden="true" size={13} />}
            disabled={!props.canManage}
            onClick={props.onResume}
          >
            继续未完成上传
          </Button>
        ) : item.transferStatus === "failed" && item.failedParts.length > 0 ? (
          <Button
            size="small"
            icon={<RotateCcw aria-hidden="true" size={13} />}
            disabled={!props.canManage}
            onClick={props.onRetry}
          >
            重试失败分片
          </Button>
        ) : item.transferStatus === "failed" &&
          item.sourceType === "OBJECT_STORAGE_REFERENCE" ? (
          <Button
            size="small"
            icon={<RotateCcw aria-hidden="true" size={13} />}
            disabled={!props.canManage}
            onClick={props.onResume}
          >
            重试提交
          </Button>
        ) : item.transferStatus === "failed" && item.sessionId ? (
          <Button
            size="small"
            icon={<RotateCcw aria-hidden="true" size={13} />}
            disabled={!props.canManage}
            onClick={props.onResume}
          >
            继续未完成上传
          </Button>
        ) : null}
        {mayCancel ? (
          <Popconfirm
            title="取消此次上传？"
            description="已上传分片将由服务端中止；此操作不影响采集任务。"
            okText="取消上传"
            cancelText="返回"
            onConfirm={props.onCancel}
          >
            <Button
              size="small"
              danger
              icon={<X aria-hidden="true" size={13} />}
              disabled={!props.canManage || cancellationBlocked}
            >
              取消
            </Button>
          </Popconfirm>
        ) : null}
        {item.transferStatus === "committed" ? (
          <span className={styles.queueCommitted}>
            <CircleCheck size={14} aria-hidden="true" /> 已提交到服务端
          </span>
        ) : null}
      </footer>
    </article>
  );
}

export function UploadQueuePanel(props: {
  readonly scope?: Scope | null;
  readonly items: readonly UploadQueueItem[];
  readonly recovering: boolean;
  readonly recoveryProblem: UploadProblemCopy | null;
  readonly folderBatch: FolderBatchProgress | null;
  readonly canManage: boolean;
  readonly onPause: (id: string) => void;
  readonly onResume: (id: string) => void;
  readonly onRetry: (id: string) => void;
  readonly onCancel: (id: string) => void;
  readonly onReattach: (id: string, file: File) => void;
  readonly onClearSettled: () => void;
  readonly onContinueUpload: () => void;
  readonly onViewRecords: () => void;
  readonly onRecover: () => void;
}) {
  const totalCount = props.items.length;
  const uploadedCount = props.items.filter(
    (item) => item.transferStatus === "committed",
  ).length;
  const cancelledCount = props.items.filter(
    (item) => item.transferStatus === "cancelled",
  ).length;
  const settled = props.items.some((item) =>
    ["committed", "cancelled"].includes(item.transferStatus),
  );
  const allSettled =
    totalCount > 0 && uploadedCount + cancelledCount === totalCount;
  const allUploaded = totalCount > 0 && uploadedCount === totalCount;
  const hasFailed = props.items.some(
    (item) => item.transferStatus === "failed",
  );
  const sessionExpired = props.recoveryProblem?.status === 401;
  const overallPercent =
    totalCount > 0
      ? Number(((uploadedCount / totalCount) * 100).toFixed(1))
      : 0;
  return (
    <section
      className={`${styles.uploadPanel} ${styles.queuePanel}`}
      aria-labelledby="upload-queue-heading"
    >
      <header className={styles.panelHeader}>
        <span className={styles.stepBadge} aria-hidden="true">
          4
        </span>
        <div>
          <h2 id="upload-queue-heading">
            上传队列 <small>（{totalCount}）</small>
          </h2>
        </div>
      </header>
      {totalCount > 0 ? (
        <div className={styles.queueOverall} aria-live="polite">
          <div className={styles.queueOverallHeader}>
            <strong>{allUploaded ? "上传已完成" : "上传进度"}</strong>
            <span className={styles.queueOverallCount}>
              已上传 {uploadedCount} / {totalCount}
            </span>
          </div>
          <Progress
            aria-label={`整批上传进度：已上传 ${uploadedCount} / ${totalCount}`}
            percent={overallPercent}
            showInfo={false}
            size="small"
            status={
              allUploaded ? "success" : hasFailed ? "exception" : "active"
            }
          />
        </div>
      ) : null}
      {props.recoveryProblem ? (
        <div className={styles.queueFailure} role="alert">
          <CircleAlert size={14} aria-hidden="true" />
          <div>
            <strong>{props.recoveryProblem.title}</strong>
            <span>{props.recoveryProblem.detail}</span>
            {props.recoveryProblem.requestId ? (
              <small>
                请求 ID：
                <code translate="no">{props.recoveryProblem.requestId}</code>
              </small>
            ) : null}
            {!sessionExpired ? (
              <Button size="small" onClick={props.onRecover}>
                重新恢复队列
              </Button>
            ) : null}
          </div>
        </div>
      ) : null}
      {props.folderBatch ? (
        <p className={styles.queueNotice} aria-live="polite">
          <UploadCloud size={14} aria-hidden="true" /> 目录批量上传：已处理
          {props.folderBatch.completed} / {props.folderBatch.total}
          {props.folderBatch.failed > 0
            ? `，其中 ${props.folderBatch.failed} 个待人工处理`
            : ""}
          {props.folderBatch.status === "offline"
            ? "；网络恢复后将继续当前数据包和其余目录。"
            : props.folderBatch.status === "completed"
              ? "；目录中的数据包已全部处理。"
              : props.folderBatch.activeDataPackageId
                ? `；当前：${props.folderBatch.activeDataPackageId}`
                : "。"}
        </p>
      ) : null}
      {props.items.some(
        (item) =>
          ["BROWSER_MULTIPART", "LEROBOT_NATIVE"].includes(item.sourceType) &&
          !["committed", "cancelled"].includes(item.transferStatus),
      ) ? (
        <p className={styles.queueBrowserWarning} role="note">
          切换平台页面不会停止上传，任务会继续显示在同一队列中。浏览器刷新或关闭会中断直传；服务端仍会保留已成功的文件和分片。
        </p>
      ) : null}
      {allSettled ? (
        <div
          className={styles.queueCompletion}
          data-outcome={allUploaded ? "success" : "partial"}
          role="status"
          aria-live="polite"
        >
          <span className={styles.queueCompletionIcon} aria-hidden="true">
            {allUploaded ? (
              <CircleCheck size={32} />
            ) : (
              <CircleAlert size={32} />
            )}
          </span>
          <div>
            <h3>{allUploaded ? "上传已完成" : "本批上传已结束"}</h3>
            <p>
              {allUploaded
                ? `本批 ${totalCount} 个数据包均已提交到服务端。`
                : `本批已上传 ${uploadedCount} 个，已取消 ${cancelledCount} 个。`}
            </p>
            <small>
              文件保存与处理进度可在“上传记录”查看；处理完成后的数据可在“数据集”查看。
            </small>
          </div>
          <div className={styles.queueCompletionActions}>
            <Button type="primary" onClick={props.onViewRecords}>
              查看上传记录
            </Button>
            <Button onClick={props.onContinueUpload}>继续上传</Button>
          </div>
        </div>
      ) : (
        <div className={styles.queueList} aria-live="polite">
          {props.items.map((item) => (
            <QueueItemCard
              scope={props.scope}
              key={item.id}
              item={item}
              canManage={props.canManage}
              onPause={() => props.onPause(item.id)}
              onResume={() => props.onResume(item.id)}
              onRetry={() => props.onRetry(item.id)}
              onCancel={() => props.onCancel(item.id)}
              onReattach={(file) => props.onReattach(item.id, file)}
            />
          ))}
          {props.items.length === 0 ? (
            <div className={styles.queueEmpty}>
              <UploadCloud size={30} aria-hidden="true" />
              <strong>
                {props.recovering
                  ? "正在恢复上传队列"
                  : props.recoveryProblem
                    ? "暂时无法读取上传队列"
                    : "队列为空"}
              </strong>
              <span>
                {props.recovering
                  ? "正在核对服务端已确认分片…"
                  : sessionExpired
                    ? "当前登录已失效，系统正在引导你重新登录。"
                    : props.recoveryProblem
                      ? "请根据上方提示处理后，再重新读取服务端上传状态。"
                      : "选择并确认采集文件夹后，平台预检通过的任务会出现在这里。"}
              </span>
            </div>
          ) : null}
        </div>
      )}
      {settled && !allSettled ? (
        <Button
          className={styles.clearQueueButton}
          type="text"
          size="small"
          icon={<Trash2 aria-hidden="true" size={13} />}
          onClick={props.onClearSettled}
        >
          清除已完成
        </Button>
      ) : null}
    </section>
  );
}
