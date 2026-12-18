import { RobotDeletionDialog } from "../../features/robots/RobotDeletionDialog";
import {
  Alert,
  Button,
  Dropdown,
  Flex,
  Input,
  Select,
  Table,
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
import type { Robot, RobotLifecycle } from "../../entities/robot";
import {
  useScopedBindRobotModelVersion,
  useScopedRobotModels,
} from "../../features/robot-models/api/hooks";
import {
  useScopedCreateRobot,
  useScopedDeleteRobot,
  useScopedRobotBootstrap,
  useScopedRobotBootstraps,
  useScopedRobots,
  useScopedTransitionRobotLifecycle,
  useScopedUpdateRobot,
} from "../../features/robots/api/hooks";
import { useCurrentOrganizationId } from "../../shared/scope/current-organization";
import { createMutationIntentKey } from "../../features/ingest/mutation-machine";
import { useCapabilities } from "../../shared/auth/use-capabilities";
import {
  PageState,
  StandardPageScaffold,
  StatusTag,
} from "../../shared/ui";
import styles from "./instances-styles.module.css";
import { RobotInstanceDrawer } from "./components/RobotInstanceDrawer";
import { RobotInstanceModals } from "./components/RobotInstanceModals";
import {
  lifecycleLabels,
  lifecycleTransitions,
  modelLabel,
  operationError,
} from "./components/robot-instance-helpers";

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

      <RobotInstanceDrawer
        open={selectedId !== null}
        loading={detail.isPending}
        isError={detail.isError}
        selected={selected}
        section={params.get("section") ?? ""}
        organizationId={organizationId}
        canManage={canManage}
        canBindModel={canBindModel}
        versionLabels={versionLabels}
        onClose={closeDetail}
        onRetry={() => void detail.refetch()}
        onSelectSection={(robotId, nextSection) => {
          const next = new URLSearchParams(params);
          next.set("robot", robotId);
          next.set("section", nextSection);
          setParams(next);
        }}
        onOpenRename={(robot) => {
          setRenameTargetId(robot.id);
          setRenameValue(robot.displayName);
          updateRobot.reset();
          setRenameOpen(true);
        }}
        onOpenLifecycle={() => setLifecycleOpen(true)}
        onOpenBind={(robot) => {
          setBindTargetId(robot.id);
          setBindVersion("");
          bindModel.reset();
          setBindOpen(true);
        }}
        onOpenDelete={openDelete}
      />

      <RobotInstanceModals
        selected={selected}
        publishedModelOptions={publishedModelOptions}
        createOpen={createOpen}
        createName={createName}
        createSerial={createSerial}
        createModelVersion={createModelVersion}
        existingSerial={existingSerial}
        createPending={createPending}
        createFlowError={createFlowError}
        onChangeCreateName={setCreateName}
        onChangeCreateSerial={setCreateSerial}
        onChangeCreateModelVersion={setCreateModelVersion}
        onCloseCreate={closeCreate}
        onSubmitCreate={() => void submitCreate()}
        renameOpen={renameOpen}
        renameValue={renameValue}
        renamePending={updateRobot.isPending}
        renameError={updateRobot.error}
        onChangeRenameValue={setRenameValue}
        onCancelRename={() => {
          setRenameOpen(false);
          setRenameTargetId(null);
        }}
        onConfirmRename={() =>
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
                void detail.refetch();
              },
            },
          )
        }
        lifecycleOpen={lifecycleOpen}
        lifecycleTarget={lifecycleTarget}
        lifecycleReason={lifecycleReason}
        lifecyclePending={transitionRobot.isPending}
        lifecycleError={transitionRobot.error}
        onChangeLifecycleTarget={setLifecycleTarget}
        onChangeLifecycleReason={setLifecycleReason}
        onCancelLifecycle={() => setLifecycleOpen(false)}
        onConfirmLifecycle={() =>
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
        bindOpen={bindOpen}
        bindTarget={bindTarget}
        bindVersion={bindVersion}
        bindPending={bindModel.isPending}
        bindError={bindModel.error}
        onChangeBindVersion={setBindVersion}
        onCancelBind={() => {
          setBindOpen(false);
          setBindTargetId(null);
        }}
        onConfirmBind={() =>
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
      />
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
