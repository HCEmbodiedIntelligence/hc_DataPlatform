import { RobotDeletionDialog } from "../../features/robots/RobotDeletionDialog";
import {
  Alert,
  Button,
  Descriptions,
  Dropdown,
  Flex,
  Input,
  Modal,
  Select,
  Space,
  Table,
  Tabs,
  Tag,
} from "antd";
import {
  Bot,
  Boxes,
  Cable,
  Eye,
  Link2,
  MoreHorizontal,
  Pencil,
  Plus,
  RefreshCw,
  Trash2,
} from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { RobotSchemeAssociations } from "../../features/capture-schemes/RobotSchemeAssociations";
import { CameraCalibrationEditor } from "../../features/robots/CameraCalibrationEditor";
import type { Robot, RobotLifecycle } from "../../entities/robot";
import {
  useScopedBindRobotModelVersion,
  useScopedRobotModels,
} from "../../features/robot-models/api/hooks";
import {
  useScopedCreateRobot,
  useScopedDeleteRobot,
  useScopedRobotBootstrap,
  useScopedRobots,
  useScopedTransitionRobotLifecycle,
  useScopedUpdateRobot,
} from "../../features/robots/api/hooks";
import { useScopedRobotBootstraps } from "../../features/robots/api/hooks";
import { useCurrentOrganizationId } from "../../shared/scope/current-organization";
import { createMutationIntentKey } from "../../features/ingest/mutation-machine";
import { isDomainError } from "../../shared/api/domain-error";
import { useCapabilities } from "../../shared/auth/use-capabilities";
import {
  EntityDrawer,
  PageState,
  StandardPageScaffold,
  StatusTag,
} from "../../shared/ui";
import styles from "./instances-styles.module.css";

const lifecycleLabels: Readonly<Record<RobotLifecycle, string>> = {
  DRAFT: "草稿",
  ACTIVE: "已启用",
  MAINTENANCE: "维护中",
  DISABLED: "已停用",
  RETIRED: "已退役",
  UNKNOWN: "未知",
};

const lifecycleTransitions: Readonly<
  Record<
    RobotLifecycle,
    readonly Exclude<RobotLifecycle, "DRAFT" | "UNKNOWN">[]
  >
> = {
  DRAFT: ["ACTIVE", "RETIRED"],
  ACTIVE: ["MAINTENANCE", "DISABLED", "RETIRED"],
  MAINTENANCE: ["ACTIVE", "DISABLED", "RETIRED"],
  DISABLED: ["ACTIVE", "RETIRED"],
  RETIRED: [],
  UNKNOWN: [],
};

function operationError(error: unknown): string | null {
  if (!error) return null;
  if (isDomainError(error)) {
    const message =
      error.problemCode === "ROBOT_SERIAL_CONFLICT"
        ? "该序列号已对应另一台机器人，请查看并关联已有实例。"
        : error.message;
    return error.requestId ? `${message} 请求 ID：${error.requestId}` : message;
  }
  return error instanceof Error ? error.message : "操作未完成，请稍后重试。";
}

function modelLabel(
  versionId: string | null,
  versions: ReadonlyMap<string, string>,
): string {
  if (!versionId) return "未绑定";
  return versions.get(versionId) ?? versionId;
}

export function Component() {
  const organizationId = useCurrentOrganizationId();
  const capabilities = useCapabilities();
  const canRead = capabilities.has("robot.read");
  const canManage = capabilities.has("robot.manage");
  const canBindModel = capabilities.has("robot_model.manage");
  const [queryDraft, setQueryDraft] = useState("");
  const [query, setQuery] = useState("");
  useEffect(() => {
    const trimmed = queryDraft.trim();
    if (!trimmed) {
      setQuery("");
      return;
    }
    const timer = window.setTimeout(() => setQuery(trimmed), 300);
    return () => window.clearTimeout(timer);
  }, [queryDraft]);
  const [lifecycle, setLifecycle] = useState("");
  const robots = useScopedRobots(organizationId, {
    ...(query.trim() ? { q: query.trim() } : {}),
    ...(lifecycle ? { lifecycle_status: lifecycle } : {}),
  });
  const models = useScopedRobotModels(organizationId);
  const items = robots.data?.items ?? [];
  const missingBindingRobotIds = useMemo(
    () =>
      items
        .filter((robot) => robot.effectiveModelBinding === undefined)
        .map((robot) => robot.id),
    [items],
  );
  const bootstraps = useScopedRobotBootstraps(
    organizationId,
    missingBindingRobotIds,
  );
  const bootstrapById = new Map(
    bootstraps.flatMap((result, index) => {
      const robotId = missingBindingRobotIds[index];
      return result.data && robotId ? [[robotId, result.data] as const] : [];
    }),
  );
  const bindingFor = (robot: (typeof items)[number]) =>
    robot.effectiveModelBinding !== undefined
      ? robot.effectiveModelBinding
      : (bootstrapById.get(robot.id)?.effectiveModelBinding ?? null);
  const versionLabels = useMemo(
    () =>
      new Map(
        (models.data?.items ?? []).flatMap((model) =>
          model.currentPublishedVersionId
            ? [
                [
                  model.currentPublishedVersionId,
                  `${model.displayName}${[model.manufacturer, model.modelCode].filter((v) => v && v !== "未指定" && v !== "unknown").length ? ` · ${[model.manufacturer, model.modelCode].filter((v) => v && v !== "未指定" && v !== "unknown").join("/")}` : ""}`,
                ] as const,
              ]
            : [],
        ),
      ),
    [models.data?.items],
  );

  const [params, setParams] = useSearchParams();
  const [selectedId, setSelectedId] = useState<string | null>(
    params.get("robot"),
  );
  const [deleteNotice, setDeleteNotice] = useState("");
  const closeDetail = () => {
    setSelectedId(null);
    const next = new URLSearchParams(params);
    for (const key of [
      "robot",
      "section",
      "scheme",
      "sample",
      "file",
      "returnTo",
    ])
      next.delete(key);
    setParams(next, { replace: true });
  };
  useEffect(() => {
    setSelectedId(params.get("robot"));
  }, [params]);
  const openDetail = (robotId: string, section = "overview") => {
    setSelectedId(robotId);
    const next = new URLSearchParams(params);
    for (const key of ["scheme", "sample", "file", "returnTo"])
      next.delete(key);
    next.set("robot", robotId);
    next.set("section", section);
    setParams(next);
  };
  const detail = useScopedRobotBootstrap(organizationId, selectedId);
  const selected = detail.data ?? null;
  const createRobot = useScopedCreateRobot(organizationId);
  const bindModel = useScopedBindRobotModelVersion(organizationId);
  const updateRobot = useScopedUpdateRobot(organizationId);
  const transitionRobot = useScopedTransitionRobotLifecycle(organizationId);
  const deleteRobot = useScopedDeleteRobot(organizationId);

  const [createOpen, setCreateOpen] = useState(false);
  const [createName, setCreateName] = useState("");
  const [createSerial, setCreateSerial] = useState("");
  const [createModelVersion, setCreateModelVersion] = useState("");
  const [createAttempt, setCreateAttempt] = useState<Robot | null>(null);
  const [createFlowError, setCreateFlowError] = useState<string | null>(null);
  const existingSerial = items.find(
    (robot) => robot.serialNo === createSerial.trim(),
  );
  const createPending = createRobot.isPending || bindModel.isPending;

  const resetCreate = () => {
    setCreateOpen(false);
    setCreateName("");
    setCreateSerial("");
    setCreateModelVersion("");
    setCreateAttempt(null);
    setCreateFlowError(null);
    createRobot.reset();
    bindModel.reset();
  };

  const closeCreate = () => {
    if (createPending) return;
    resetCreate();
  };

  const submitCreate = async () => {
    if (existingSerial) {
      closeCreate();
      openDetail(existingSerial.id, "processing");
      return;
    }
    if (!createName.trim() || !createSerial.trim() || !createModelVersion)
      return;
    setCreateFlowError(null);
    try {
      const robot =
        createAttempt ??
        (await createRobot.mutateAsync({
          displayName: createName.trim(),
          serialNo: createSerial.trim(),
          lifecycleStatus: "ACTIVE",
          connectivityState: "OFFLINE",
          connectivitySource: "robot-instance-console",
          connectivityReasonCode: "AWAITING_DEVICE_BINDING",
          idempotencyKey: createMutationIntentKey(),
        }));
      setCreateAttempt(robot);
      if (
        robot.effectiveModelBinding?.robotModelVersionId !== createModelVersion
      ) {
        await bindModel.mutateAsync({
          versionId: createModelVersion,
          robotId: robot.id,
          robotEtag: robot.etag,
          idempotencyKey: createMutationIntentKey(),
        });
      }
      resetCreate();
      openDetail(robot.id, "processing");
    } catch (error) {
      setCreateFlowError(operationError(error));
    }
  };

  const [renameOpen, setRenameOpen] = useState(false);
  const [renameTargetId, setRenameTargetId] = useState<string | null>(null);
  const [renameValue, setRenameValue] = useState("");
  const [lifecycleOpen, setLifecycleOpen] = useState(false);
  const [lifecycleTarget, setLifecycleTarget] = useState<
    Exclude<RobotLifecycle, "DRAFT" | "UNKNOWN"> | ""
  >("");
  const [lifecycleReason, setLifecycleReason] = useState("");
  const [bindOpen, setBindOpen] = useState(false);
  const [bindTargetId, setBindTargetId] = useState<string | null>(null);
  const [bindVersion, setBindVersion] = useState("");
  const [deleteTargetId, setDeleteTargetId] = useState<string | null>(null);
  const deleteTarget = items.find((item) => item.id === deleteTargetId) ?? null;
  const activeActionRobotId = renameTargetId ?? bindTargetId;
  const activeActionBootstrap = useScopedRobotBootstrap(
    organizationId,
    activeActionRobotId && activeActionRobotId !== selectedId
      ? activeActionRobotId
      : null,
  );
  const renameTarget =
    (selected?.id === renameTargetId ? selected : null) ??
    (activeActionBootstrap.data?.id === renameTargetId
      ? activeActionBootstrap.data
      : null) ??
    (renameTargetId ? bootstrapById.get(renameTargetId) : null) ??
    null;
  const bindTarget =
    (selected?.id === bindTargetId ? selected : null) ??
    (activeActionBootstrap.data?.id === bindTargetId
      ? activeActionBootstrap.data
      : null) ??
    (bindTargetId ? bootstrapById.get(bindTargetId) : null) ??
    null;

  const openRename = (robot: (typeof items)[number]) => {
    setRenameTargetId(robot.id);
    setRenameValue(robot.displayName);
    updateRobot.reset();
    setRenameOpen(true);
  };

  const openBinding = (robotId: string) => {
    setBindTargetId(robotId);
    setBindVersion("");
    bindModel.reset();
    setBindOpen(true);
  };

  const openDelete = (robotId: string) => {
    deleteRobot.reset();
    setDeleteTargetId(robotId);
  };

  const publishedModelOptions = (models.data?.items ?? []).flatMap((model) =>
    model.currentPublishedVersionId
      ? [
          {
            value: model.currentPublishedVersionId,
            label: `${model.displayName}${[model.manufacturer, model.modelCode].filter((v) => v && v !== "未指定" && v !== "unknown").length ? ` · ${[model.manufacturer, model.modelCode].filter((v) => v && v !== "未指定" && v !== "unknown").join("/")}` : ""}`,
          },
        ]
      : [],
  );

  const table = (
    <Table
      className={styles.table}
      rowKey="id"
      pagination={false}
      dataSource={items}
      scroll={{ x: 1280 }}
      rowClassName={styles.tableRow}
      title={() => (
        <div className={styles.tableTitle}>
          <div className={styles.tableTitleCopy}>
            <strong>实例目录</strong>
            <span>{items.length} 个实例 · 管理真实机器人身份、模型绑定和生命周期</span>
          </div>
          <div className={styles.tableHeaderFilters}>
            <Input.Search
              allowClear
              aria-label="搜索机器人实例"
              placeholder="搜索名称或序列号"
              style={{ width: 240 }}
              value={queryDraft}
              onChange={(event) => setQueryDraft(event.target.value)}
              onSearch={(value) => {
                setQueryDraft(value);
                setQuery(value.trim());
              }}
            />
            <Select
              aria-label="生命周期筛选"
              style={{ width: 148 }}
              value={lifecycle}
              onChange={setLifecycle}
              options={[
                { label: "全部生命周期", value: "" },
                ...(
                  [
                    "DRAFT",
                    "ACTIVE",
                    "MAINTENANCE",
                    "DISABLED",
                    "RETIRED",
                  ] as const
                ).map((value) => ({ label: lifecycleLabels[value], value })),
              ]}
            />
          </div>
        </div>
      )}
      columns={[
        {
          title: "机器人实例",
          key: "robot",
          width: 250,
          render: (_value, robot) => (
            <div className={styles.instanceCell}>
              <span className={styles.instanceAvatar} aria-hidden="true">
                <Bot size={18} />
              </span>
              <div>
                <Button
                  type="link"
                  className={styles.instanceName}
                  title={`实例 ID：${robot.id}`}
                  onClick={() => openDetail(robot.id)}
                >
                  {robot.displayName}
                </Button>
              </div>
            </div>
          ),
        },
        {
          title: "真实机器人序列号",
          dataIndex: "serialNo",
          key: "serialNo",
          width: 170,
          render: (value: string) => (
            <code className={styles.serial}>{value}</code>
          ),
        },
        {
          title: "绑定模型",
          key: "model",
          width: 260,
          render: (_value, robot) => {
            const label = modelLabel(
              bindingFor(robot)?.robotModelVersionId ?? null,
              versionLabels,
            );
            return (
              <div className={styles.modelCell}>
                <Boxes size={16} aria-hidden="true" />
                <span className={label === "未绑定" ? styles.muted : undefined}>
                  {label}
                </span>
              </div>
            );
          },
        },
        {
          title: "生命周期",
          key: "lifecycle",
          width: 120,
          render: (_value, robot) => (
            <StatusTag
              status={robot.lifecycle}
              label={lifecycleLabels[robot.lifecycle]}
              known={robot.lifecycle !== "UNKNOWN"}
              tone={robot.lifecycle === "ACTIVE" ? "success" : "warning"}
            />
          ),
        },
        {
          title: "连接状态",
          key: "connectivity",
          width: 120,
          render: (_value, robot) => (
            <StatusTag
              status={robot.connectivity}
              label={{ ONLINE: "在线", OFFLINE: "离线", DEGRADED: "降级", UNKNOWN: "未知" }[robot.connectivity]}
              known={robot.connectivity !== "UNKNOWN"}
              tone={robot.connectivity === "ONLINE" ? "success" : "neutral"}
            />
          ),
        },
        {
          title: "操作",
          key: "actions",
          width: 196,
          fixed: "right",
          render: (_value, robot) => {
            const moreItems = [
              ...(canManage
                ? [
                    {
                      key: "rename",
                      label: "编辑名称",
                      icon: <Pencil size={14} aria-hidden="true" />,
                      onClick: () => openRename(robot),
                    },
                  ]
                : []),
              ...(canManage && canBindModel
                ? [
                    {
                      key: "bind",
                      label: "绑定模型",
                      icon: <Link2 size={14} aria-hidden="true" />,
                      onClick: () => openBinding(robot.id),
                    },
                  ]
                : []),
              ...(canManage
                ? [
                    { type: "divider" as const },
                    {
                      key: "delete",
                      label: "删除实例",
                      icon: <Trash2 size={14} aria-hidden="true" />,
                      danger: true,
                      onClick: () => openDelete(robot.id),
                    },
                  ]
                : []),
            ];
            return (
              <Flex className={styles.rowActions} gap={4} align="center" wrap={false}>
                <Button
                  type="text"
                  size="small"
                  icon={<Eye size={14} aria-hidden="true" />}
                  onClick={() => openDetail(robot.id)}
                >
                  查看
                </Button>
                <Button
                  type="link"
                  size="small"
                  onClick={() => openDetail(robot.id, "processing")}
                >
                  采集配置
                </Button>
                {moreItems.length > 0 ? (
                  <Dropdown
                    trigger={["click"]}
                    placement="bottomRight"
                    menu={{ items: moreItems }}
                  >
                    <Button
                      type="text"
                      size="small"
                      aria-label={`更多操作：${robot.displayName}`}
                      icon={<MoreHorizontal size={16} aria-hidden="true" />}
                    />
                  </Dropdown>
                ) : null}
              </Flex>
            );
          },
        },
      ]}
    />
  );

  if (!canRead) return <PageState state="forbidden" label="机器人实例" />;

  return (
    <div className={styles.page} data-page-id="P15">
      {deleteNotice && (
        <Alert
          type="success"
          showIcon
          title={deleteNotice}
          closable
          onClose={() => setDeleteNotice("")}
        />
      )}
      <StandardPageScaffold
        header={{
          title: "机器人实例",
          breadcrumbs: [
            { key: "assets", label: "治理与资产" },
            { key: "robots", label: "机器人实例" },
          ],
          actions: (
            <Flex gap={8} wrap>
              <Button
                icon={<RefreshCw aria-hidden="true" size={16} />}
                loading={robots.isFetching}
                onClick={() => void robots.refetch()}
              >
                刷新
              </Button>
              {canManage && canBindModel ? (
                <Button
                  type="primary"
                  icon={<Plus aria-hidden="true" size={16} />}
                  onClick={() => setCreateOpen(true)}
                >
                  新建实例
                </Button>
              ) : null}
            </Flex>
          ),
        }}
        summary={
          <div className={styles.overview}>
            <div className={styles.overviewIntro}>
              <span className={styles.overviewIcon} aria-hidden="true">
                <Bot size={22} />
              </span>
              <div>
                <strong>一台真实机器人，对应一个实例</strong>
                <p>
                  实例负责机器人身份和模型绑定；LeRobot、MCAP
                  等格式在上传时识别。
                </p>
              </div>
            </div>
            <div className={styles.metrics} aria-label="实例统计">
              <div>
                <Bot aria-hidden="true" size={17} />
                <span>全部实例</span>
                <strong>{items.length}</strong>
              </div>
              <div>
                <Cable aria-hidden="true" size={17} />
                <span>在线</span>
                <strong>
                  {
                    items.filter((item) => item.connectivity === "ONLINE")
                      .length
                  }
                </strong>
              </div>
              <div>
                <Boxes aria-hidden="true" size={17} />
                <span>已绑定模型</span>
                <strong>
                  {bootstraps.some((item) => item.isPending)
                    ? "—"
                    : items.filter((robot) => Boolean(bindingFor(robot))).length}
                </strong>
              </div>
            </div>
          </div>
        }
        
        state={
          robots.isPending ? (
            <PageState state="loading" label="机器人实例" />
          ) : robots.isError ? (
            <PageState
              state="error"
              label="机器人实例"
              onRetry={() => void robots.refetch()}
            />
          ) : items.length === 0 ? (
            <PageState
              state={query || lifecycle ? "filtered-empty" : "empty"}
              label="机器人实例"
              action={
                canManage && canBindModel ? (
                  <Button type="primary" onClick={() => setCreateOpen(true)}>
                    新建实例
                  </Button>
                ) : undefined
              }
            />
          ) : (
            table
          )
        }
      />

      <EntityDrawer
        open={selectedId !== null}
        title={selected?.displayName ?? "机器人实例详情"}
        loading={detail.isPending}
        width="min(1060px, 96vw)"
        onClose={closeDetail}
      >
        {detail.isError ? (
          <PageState
            state="error"
            label="机器人实例详情"
            onRetry={() => void detail.refetch()}
          />
        ) : selected ? (
          <Space orientation="vertical" size="middle" className={styles.detail}>
            {!["processing", "camera"].includes(
              params.get("section") ?? "",
            ) && (
              <div className={styles.detailHero}>
                <span className={styles.detailAvatar} aria-hidden="true">
                  <Bot size={24} />
                </span>
                <div>
                  <strong>{selected.displayName}</strong>
                  <span>序列号 {selected.serialNo}</span>
                </div>
                <StatusTag
                  status={selected.lifecycle}
                  label={lifecycleLabels[selected.lifecycle]}
                  known={selected.lifecycle !== "UNKNOWN"}
                  tone={selected.lifecycle === "ACTIVE" ? "success" : "warning"}
                />
              </div>
            )}
            <Tabs
              activeKey={
                params.get("section") === "processing"
                  ? "processing"
                  : params.get("section") === "camera"
                    ? "camera"
                    : "overview"
              }
              onChange={(section) => {
                const next = new URLSearchParams(params);
                next.set("robot", selected.id);
                next.set("section", section);
                setParams(next);
              }}
              items={[
                {
                  key: "overview",
                  label: "概览",
                  children: (
                    <>
                      <Descriptions
                        size="small"
                        column={1}
                        className={styles.descriptions}
                      >
                        <Descriptions.Item label="实例 ID">
                          {selected.id}
                        </Descriptions.Item>
                        <Descriptions.Item label="连接状态">
                          {selected.connectivity.state}
                        </Descriptions.Item>
                        <Descriptions.Item label="绑定模型">
                          {modelLabel(
                            selected.effectiveModelBinding
                              ?.robotModelVersionId ?? null,
                            versionLabels,
                          )}
                        </Descriptions.Item>
                        <Descriptions.Item label="上传格式">
                          <Tag>按每次上传识别</Tag>
                        </Descriptions.Item>
                      </Descriptions>
                      <div className={styles.detailSection}>
                        <span className={styles.sectionLabel}>实例操作</span>
                        <Flex gap={8} wrap>
                          <Button href="/ingest/sources?sourceType=ROBOT">
                            数据源与上传身份
                          </Button>
                          {canManage ? (
                            <Button
                              icon={<Pencil size={15} aria-hidden="true" />}
                              onClick={() => {
                                setRenameTargetId(selected.id);
                                setRenameValue(selected.displayName);
                                updateRobot.reset();
                                setRenameOpen(true);
                              }}
                            >
                              编辑名称
                            </Button>
                          ) : null}
                          {canManage &&
                          lifecycleTransitions[selected.lifecycle].length >
                            0 ? (
                            <Button onClick={() => setLifecycleOpen(true)}>
                              变更生命周期
                            </Button>
                          ) : null}
                          {canManage && canBindModel ? (
                            <Button
                              onClick={() => {
                                setBindTargetId(selected.id);
                                setBindVersion("");
                                bindModel.reset();
                                setBindOpen(true);
                              }}
                            >
                              重新绑定模型
                            </Button>
                          ) : null}
                        </Flex>
                      </div>
                      {canManage ? (
                        <div className={styles.dangerZone}>
                          <div>
                            <strong>删除机器人实例</strong>
                            <span>
                              模型绑定会一并移除；存在业务数据时系统会阻止删除。
                            </span>
                          </div>
                          <Button
                            danger
                            icon={<Trash2 size={15} aria-hidden="true" />}
                            onClick={() => openDelete(selected.id)}
                          >
                            删除实例
                          </Button>
                        </div>
                      ) : null}
                    </>
                  ),
                },
                {
                  key: "processing",
                  label: "采集方案",
                  children: organizationId && (
                    <RobotSchemeAssociations
                      key={organizationId + selected.id}
                      organizationId={organizationId}
                      robotId={selected.id}
                      canManage={canManage}
                      modelVersionId={
                        selected.effectiveModelBinding?.robotModelVersionId
                      }
                    />
                  ),
                },
                {
                  key: "camera",
                  label: "相机标定",
                  children: organizationId && (
                    <CameraCalibrationEditor
                      key={organizationId + selected.id}
                      organizationId={organizationId}
                      robotId={selected.id}
                      canManage={canManage}
                    />
                  ),
                },
              ]}
            />
          </Space>
        ) : null}
      </EntityDrawer>

      <Modal
        open={createOpen}
        title="新建机器人实例"
        okText={existingSerial ? "查看已有实例" : "创建并绑定模型"}
        cancelText="取消"
        confirmLoading={createPending}
        okButtonProps={{
          disabled:
            !existingSerial &&
            (!createName.trim() || !createSerial.trim() || !createModelVersion),
        }}
        onCancel={closeCreate}
        onOk={() => void submitCreate()}
      >
        <div className={styles.form}>
          {createFlowError ? (
            <Alert type="error" showIcon title={createFlowError} />
          ) : null}
          <Alert
            type="info"
            showIcon
            title="一个实例对应一台真实机器人"
            description="实例只绑定机器人模型，不绑定 LeRobot、MCAP 等数据格式；格式在每次上传时识别。"
          />
          <label>
            <span>实例名称</span>
            <Input
              value={createName}
              onChange={(event) => setCreateName(event.target.value)}
            />
          </label>
          <label>
            <span>真实机器人序列号</span>
            <Input
              value={createSerial}
              onChange={(event) => setCreateSerial(event.target.value)}
            />
          </label>
          {existingSerial ? (
            <Alert
              type="warning"
              showIcon
              title={`序列号已对应实例“${existingSerial.displayName}”`}
              description="不会重复创建；确认后打开已有实例。"
            />
          ) : null}
          <label>
            <span>机器人模型</span>
            <Select
              showSearch
              optionFilterProp="label"
              value={createModelVersion || undefined}
              placeholder="请选择已发布模型"
              options={publishedModelOptions}
              onChange={setCreateModelVersion}
            />
          </label>
          {publishedModelOptions.length === 0 ? (
            <Alert
              type="warning"
              showIcon
              title="暂无已发布机器人模型"
              action={
                <Button href="/settings/robot-models">管理机器人模型</Button>
              }
            />
          ) : null}
        </div>
      </Modal>

      <Modal
        open={renameOpen}
        zIndex={1100}
        title="编辑实例名称"
        okText="保存"
        confirmLoading={updateRobot.isPending}
        onCancel={() => {
          setRenameOpen(false);
          setRenameTargetId(null);
        }}
        onOk={() =>
          renameTarget &&
          updateRobot.mutate(
            {
              robotId: renameTarget.id,
              etag: renameTarget.etag,
              displayName: renameValue.trim(),
            },
            {
              onSuccess: () => {
                setRenameOpen(false);
                setRenameTargetId(null);
              },
            },
          )
        }
        okButtonProps={{ disabled: !renameTarget || !renameValue.trim() }}
      >
        {updateRobot.error ? (
          <Alert
            type="error"
            showIcon
            title={operationError(updateRobot.error)}
          />
        ) : null}
        <Input
          aria-label="实例名称"
          value={renameValue}
          onChange={(event) => setRenameValue(event.target.value)}
        />
      </Modal>

      <Modal
        open={lifecycleOpen}
        zIndex={1100}
        title="变更机器人生命周期"
        okText="确认变更"
        confirmLoading={transitionRobot.isPending}
        onCancel={() => setLifecycleOpen(false)}
        onOk={() =>
          selected &&
          lifecycleTarget &&
          transitionRobot.mutate(
            {
              robotId: selected.id,
              etag: selected.etag,
              lifecycleStatus: lifecycleTarget,
              reason: lifecycleReason.trim(),
            },
            {
              onSuccess: () => {
                setLifecycleOpen(false);
                setLifecycleTarget("");
                setLifecycleReason("");
              },
            },
          )
        }
        okButtonProps={{
          disabled: !lifecycleTarget || !lifecycleReason.trim(),
        }}
      >
        <div className={styles.form}>
          {transitionRobot.error ? (
            <Alert
              type="error"
              showIcon
              title={operationError(transitionRobot.error)}
            />
          ) : null}
          <label>
            <span>目标状态</span>
            <Select
              value={lifecycleTarget || undefined}
              options={(selected
                ? lifecycleTransitions[selected.lifecycle]
                : []
              ).map((value) => ({ value, label: lifecycleLabels[value] }))}
              onChange={setLifecycleTarget}
            />
          </label>
          <label>
            <span>变更原因</span>
            <Input.TextArea
              rows={3}
              value={lifecycleReason}
              onChange={(event) => setLifecycleReason(event.target.value)}
            />
          </label>
        </div>
      </Modal>

      <Modal
        open={bindOpen}
        zIndex={1100}
        title="重新绑定机器人模型"
        okText="绑定"
        confirmLoading={bindModel.isPending}
        onCancel={() => {
          setBindOpen(false);
          setBindTargetId(null);
        }}
        onOk={() =>
          bindTarget &&
          bindVersion &&
          bindModel.mutate(
            {
              versionId: bindVersion,
              robotId: bindTarget.id,
              robotEtag: bindTarget.etag,
              idempotencyKey: createMutationIntentKey(),
            },
            {
              onSuccess: () => {
                setBindOpen(false);
                setBindTargetId(null);
                setBindVersion("");
                void detail.refetch();
              },
            },
          )
        }
        okButtonProps={{ disabled: !bindTarget || !bindVersion }}
      >
        <div className={styles.form}>
          {bindModel.error ? (
            <Alert
              type="error"
              showIcon
              title={operationError(bindModel.error)}
            />
          ) : null}
          <label>
            <span>已发布模型</span>
            <Select
              showSearch
              optionFilterProp="label"
              value={bindVersion || undefined}
              options={publishedModelOptions}
              onChange={setBindVersion}
            />
          </label>
        </div>
      </Modal>

      {deleteTarget && organizationId && (
        <RobotDeletionDialog
          key={organizationId + deleteTarget.id}
          organizationId={organizationId}
          robot={deleteTarget}
          canManage={canManage}
          pending={deleteRobot.isPending}
          error={deleteRobot.error}
          onCancel={() => setDeleteTargetId(null)}
          onDelete={() =>
            deleteRobot.mutate(deleteTarget.id, {
              onSuccess: () => {
                setDeleteNotice(`机器人“${deleteTarget.displayName}”已删除。`);
                if (selectedId === deleteTarget.id) closeDetail();
                setDeleteTargetId(null);
              },
            })
          }
        />
      )}
    </div>
  );
}

export default Component;
