import { Alert, Button, Descriptions, Flex, Space, Typography } from "antd";
import {
  canMutateDataSource,
  isUnknownEnum,
  type DataSourceDetail,
} from "../../../entities/data-source";
import { useAsyncJob } from "../../../shared/jobs/use-async-job";
import {
  EntityDrawer,
  PageState,
  StatusTag,
  type PageStateKind,
} from "../../../shared/ui";
import { requestId, safeOperationError } from "../external-helpers";
import styles from "../styles.module.css";

function ConnectionJob({
  jobId,
  error,
}: {
  readonly jobId: string;
  readonly error: unknown;
}) {
  const job = useAsyncJob(jobId);
  if (error)
    return <Alert type="error" showIcon title={safeOperationError(error)} />;
  if (!jobId) return null;
  return (
    <Alert
      type="info"
      showIcon
      title={
        <span role="status">
          连接测试：{job.data?.status ?? "QUEUED"}
          {job.connectionStatus !== "connected"
            ? `（${job.connectionStatus}）`
            : ""}
        </span>
      }
    />
  );
}

export interface ExternalSourceInspectorProps {
  readonly open: boolean;
  readonly loading: boolean;
  readonly detailState: PageStateKind | null;
  readonly detailError: unknown;
  readonly isFetching: boolean;
  readonly source: DataSourceDetail | undefined;
  readonly robotPending: boolean;
  readonly robot?: {
    readonly id: string;
    readonly displayName: string;
    readonly effectiveModelBinding?: {
      readonly robotModelVersionId?: string | null;
    } | null;
  };
  readonly canManage: boolean;
  readonly canEdit: boolean;
  readonly connectionJobId: string;
  readonly testConnectionPending: boolean;
  readonly testConnectionError: unknown;
  readonly onClose: () => void;
  readonly onRefetch: () => void;
  readonly onOpenEdit: () => void;
  readonly onOpenRotate: () => void;
  readonly onTestConnection: () => void;
  readonly onOpenState: () => void;
  readonly onOpenDelete: () => void;
}

/** Detail drawer showing source configuration metadata, binding target, and lifecycle actions. */
export function ExternalSourceInspector({
  open,
  loading,
  detailState,
  detailError,
  isFetching,
  source,
  robotPending,
  robot,
  canManage,
  canEdit,
  connectionJobId,
  testConnectionPending,
  testConnectionError,
  onClose,
  onRefetch,
  onOpenEdit,
  onOpenRotate,
  onTestConnection,
  onOpenState,
  onOpenDelete,
}: Readonly<ExternalSourceInspectorProps>) {
  const mutable = source ? canMutateDataSource(source) : false;
  return (
    <EntityDrawer
      open={open}
      title={source?.name ?? "数据源详情"}
      loading={loading}
      width={330}
      onClose={onClose}
    >
      <aside className={styles.inspector} aria-label="数据源详情">
        {detailState ? (
          <PageState
            state={detailState}
            label="数据源详情"
            requestId={requestId(detailError)}
            onRetry={onRefetch}
          />
        ) : source ? (
          <Space
            orientation="vertical"
            size="middle"
            className={styles.inspectorStack}
          >
            <Typography.Text code>{source.id}</Typography.Text>
            <Descriptions bordered column={1} size="small">
              <Descriptions.Item label="连接状态">
                <StatusTag
                  status={
                    typeof source.connectivity.state === "string"
                      ? source.connectivity.state
                      : source.connectivity.state.raw
                  }
                  known={
                    typeof source.connectivity.state === "string" &&
                    source.connectivity.state !== "UNKNOWN"
                  }
                  tone={
                    source.connectivity.state === "ONLINE"
                      ? "success"
                      : "warning"
                  }
                />
              </Descriptions.Item>
              <Descriptions.Item label="来源类型">
                {typeof source.sourceType === "string"
                  ? source.sourceType
                  : source.sourceType.raw}
              </Descriptions.Item>
              <Descriptions.Item label="数据格式">
                {source.sourceFormat}
              </Descriptions.Item>
              <Descriptions.Item label="绑定对象">
                {source.binding.kind === "ROBOT"
                  ? robot
                    ? `${robot.displayName} · ${robot.id}`
                    : `机器人 ${source.binding.robotId}`
                  : source.binding.kind === "EDGE_AGENT"
                    ? `边缘代理 ${source.binding.agentId}`
                    : source.binding.kind === "OSS_IMPORT"
                      ? `OSS 导入 ${source.binding.sourceAlias}`
                      : "未提供"}
              </Descriptions.Item>
              {source.binding.kind === "ROBOT" ? (
                <Descriptions.Item label="机器人模型">
                  {robotPending
                    ? "加载中"
                    : (robot?.effectiveModelBinding?.robotModelVersionId ??
                      "尚未绑定模型")}
                </Descriptions.Item>
              ) : null}
              <Descriptions.Item label="配置版本">
                {source.configVersion}
              </Descriptions.Item>
              <Descriptions.Item label="凭据">
                {source.credential.configured ? "已配置" : "未配置"}{" "}
                {source.credential.maskedHint}
              </Descriptions.Item>
              <Descriptions.Item label="更新时间">
                <time dateTime={source.updatedAt}>{source.updatedAt}</time>
              </Descriptions.Item>
              <Descriptions.Item label="最近心跳">
                {source.heartbeat?.lastSeenAt ? (
                  <time dateTime={source.heartbeat.lastSeenAt}>
                    {source.heartbeat.lastSeenAt}
                  </time>
                ) : (
                  "暂无心跳"
                )}
              </Descriptions.Item>
              <Descriptions.Item label="最近上传">
                {source.lastUpload ? (
                  <time dateTime={source.lastUpload.completedAt}>
                    {source.lastUpload.completedAt}
                  </time>
                ) : (
                  "暂无上传"
                )}
              </Descriptions.Item>
            </Descriptions>
            {isUnknownEnum(source.sourceType) ? (
              <Alert
                type="warning"
                showIcon
                title="未知连接器类型"
                description="当前仅支持只读查看；编辑、凭据轮换、测试与启停全部禁用。"
              />
            ) : null}
            {source.binding.kind === "ROBOT" ? (
              <Alert
                type="info"
                showIcon
                title="下一步：绑定真实机器人"
                description={`在上方“机器人上传身份”中为 ${source.binding.robotId} 创建身份并签发一次性凭据，然后把凭据配置到真实机器人。`}
              />
            ) : null}
            <Flex gap="small" wrap="wrap">
              <Button
                disabled={
                  !canManage ||
                  !canEdit ||
                  isFetching ||
                  !source.allowedActions.includes("EDIT_CONFIGURATION")
                }
                onClick={onOpenEdit}
              >
                编辑
              </Button>
              <Button
                disabled={
                  !canManage ||
                  !mutable ||
                  isFetching ||
                  !source.allowedActions.includes("ROTATE_CREDENTIAL")
                }
                onClick={onOpenRotate}
              >
                轮换凭据
              </Button>
              <Button
                disabled={
                  !canManage ||
                  !mutable ||
                  !source.allowedActions.includes("TEST_CONNECTION") ||
                  testConnectionPending
                }
                loading={testConnectionPending}
                onClick={onTestConnection}
              >
                测试连接
              </Button>
              <Button
                disabled={
                  !canManage ||
                  !mutable ||
                  isFetching ||
                  !source.allowedActions.includes(
                    source.administrativeState === "ENABLED"
                      ? "DISABLE"
                      : "ENABLE",
                  )
                }
                onClick={onOpenState}
              >
                {source.administrativeState === "ENABLED" ? "停用" : "启用"}
              </Button>
              {source.allowedActions.includes("DELETE") ? (
                <Button danger onClick={onOpenDelete}>
                  删除
                </Button>
              ) : null}
            </Flex>
            <ConnectionJob
              jobId={connectionJobId}
              error={testConnectionError}
            />
          </Space>
        ) : null}
      </aside>
    </EntityDrawer>
  );
}
