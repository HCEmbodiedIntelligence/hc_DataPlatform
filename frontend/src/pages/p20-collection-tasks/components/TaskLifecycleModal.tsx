import { Alert, Modal, Space, Typography } from "antd";
import { isDomainError } from "../../../shared/api/domain-error";
import { domainErrorRequestId } from "../../../shared/ui";
import type { LifecycleAction, LifecycleTarget } from "../model/task-page-helpers";
import styles from "../styles.module.css";

export interface TaskLifecycleModalProps {
  readonly lifecycleTarget: LifecycleTarget | null;
  readonly lifecycleAction: LifecycleAction;
  readonly lifecycleTitle: string;
  readonly lifecycleConfirm: string;
  readonly isPending: boolean;
  readonly error: unknown;
  readonly onCancel: () => void;
  readonly onConfirm: (target: LifecycleTarget) => void;
}

export function TaskLifecycleModal({
  lifecycleTarget,
  lifecycleAction,
  lifecycleTitle,
  lifecycleConfirm,
  isPending,
  error,
  onCancel,
  onConfirm,
}: TaskLifecycleModalProps) {
  return (
      <Modal
        cancelText="取消"
        closable={!isPending}
        keyboard={!isPending}
        mask={{ closable: false }}
        okButtonProps={{
          danger: lifecycleAction !== "reopen",
          disabled: isPending,
          loading: isPending,
        }}
        okText={
          isPending
            ? lifecycleAction === "delete"
              ? "正在删除…"
              : lifecycleAction === "close"
                ? "正在关闭…"
                : lifecycleAction === "cancel"
                  ? "正在取消…"
                  : "正在重新开启…"
            : error &&
                isDomainError(error) &&
                (error.code === "VERSION_CONFLICT" ||
                  error.code === "PRECONDITION_FAILED")
              ? lifecycleAction === "delete"
                ? "重新加载并删除"
                : `重新加载并${lifecycleAction === "reopen" ? "开启" : lifecycleAction === "cancel" ? "取消" : "关闭"}`
              : lifecycleConfirm
        }
        open={lifecycleTarget !== null}
        title={lifecycleTitle}
        onCancel={onCancel}
        onOk={() => {
          if (lifecycleTarget) onConfirm(lifecycleTarget);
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
            {error ? (
              <Alert
                role="alert"
                showIcon
                title={
                  isDomainError(error) && error.code === "RATE_LIMITED"
                    ? "请求频率受限"
                    : lifecycleAction === "delete"
                      ? "任务删除未完成"
                      : "任务状态未更新"
                }
                description={
                  <Space orientation="vertical" size={4}>
                    <span>
                      {isDomainError(error)
                        ? error.message
                        : "请稍后重试。"}
                    </span>
                    {domainErrorRequestId(error) ? (
                      <Typography.Text code translate="no">
                        请求 ID：{domainErrorRequestId(error)}
                      </Typography.Text>
                    ) : null}
                    {isDomainError(error) && error.problemCode ? (
                      <Typography.Text code translate="no">
                        问题代码：{error.problemCode}
                      </Typography.Text>
                    ) : null}
                    {isDomainError(error) ? (
                      <span>
                        {error.retryable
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
  );
}
