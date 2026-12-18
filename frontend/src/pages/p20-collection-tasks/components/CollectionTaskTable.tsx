import { TaskDataRequirements } from "../../../features/robots/TaskDataRequirements";
import { CaptureProgressPanel } from "../../../features/collection-tasks/CaptureProgressPanel";
import { useIngestScope } from "../../../features/ingest/use-ingest-scope";
import type { CellContext, ColumnDef } from "@tanstack/react-table";
import type { DatasetId } from "../../../entities/dataset";
import {
  Button,
  Drawer,
  Dropdown,
  Tabs,
  Tag,
  Tooltip,
  type MenuProps,
} from "antd";
import { StatusTag } from "../../../shared/ui/state/StatusTag";
import {
  ArrowUpRight,
  Ban,
  CircleAlert,
  MoreHorizontal,
  Pencil,
  RotateCcw,
  Trash2,
  XCircle,
} from "lucide-react";
import { createContext, useContext, useMemo, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { routes } from "../../../features/datasets/model/routing";
import { DataTable } from "../../../shared/ui/data/DataTable";
import { useCompactLayout } from "../../../shared/ui/layout/responsive";
import { PageState } from "../../../shared/ui/state/PageState";
import type {
  CollectionTask,
  CollectionTaskProgress,
} from "../../../features/collection-tasks/api";
import {
  dropdownContainer,
  formatTaskCode,
  ProgressTime,
  ProgressUnavailable,
  QualityProgress,
  ReceivedProgress,
  TaskDetails,
  TaskIdentity,
  taskStatusCopy,
} from "./collection-task-cells";
import styles from "../styles.module.css";

export interface TaskProgressState {
  readonly data?: CollectionTaskProgress;
  readonly pending: boolean;
  readonly error?: unknown;
  readonly retry?: () => void;
}

export interface CollectionTaskTableProps {
  readonly tasks: readonly CollectionTask[];
  readonly progressByTaskId: ReadonlyMap<string, TaskProgressState>;
  readonly loading?: boolean;
  readonly canManage: boolean;
  readonly canDelete?: (task: CollectionTask) => boolean;
  readonly filtered: boolean;
  readonly onEdit: (task: CollectionTask) => void;
  readonly onClose: (task: CollectionTask) => void;
  readonly onCancel: (task: CollectionTask) => void;
  readonly onReopen: (task: CollectionTask) => void;
  readonly onDelete: (task: CollectionTask) => void;
}


function TaskActions({
  canManage,
  canDelete,
  onCancel,
  onClose,
  onEdit,
  onReopen,
  onDelete,
  progress,
  task,
}: Readonly<{
  canManage: boolean;
  canDelete?: (task: CollectionTask) => boolean;
  task: CollectionTask;
  progress: TaskProgressState | undefined;
  onEdit: (task: CollectionTask) => void;
  onClose: (task: CollectionTask) => void;
  onCancel: (task: CollectionTask) => void;
  onReopen: (task: CollectionTask) => void;
  onDelete: (task: CollectionTask) => void;
}>) {
  const [menuOpen, setMenuOpen] = useState(false);
  const [capturesOpen, setCapturesOpen] = useState(false);
  const scope = useIngestScope();
  const moreActionsRef = useRef<HTMLAnchorElement | HTMLButtonElement>(null);
  const menuItems = useMemo<MenuProps["items"]>(() => {
    const run = (action: (selectedTask: CollectionTask) => void) => {
      moreActionsRef.current?.focus();
      action(task);
    };
    const deleteItem = {
      key: "delete",
      danger: true,
      icon: <Trash2 aria-hidden="true" size={16} />,
      label: "删除任务及数据",
      onClick: () => run(onDelete),
    };
    const deletion = canDelete?.(task) ? [deleteItem] : [];
    if (!canManage) return deletion;
    if (task.status !== "ACTIVE") {
      return [
        {
          key: "reopen",
          icon: <RotateCcw aria-hidden="true" size={16} />,
          label: "重新开启",
          onClick: () => run(onReopen),
        },
        ...deletion,
      ];
    }
    return [
      {
        key: "edit",
        icon: <Pencil aria-hidden="true" size={16} />,
        label: "编辑任务",
        onClick: () => run(onEdit),
      },
      { type: "divider" },
      {
        key: "close",
        danger: true,
        icon: <XCircle aria-hidden="true" size={16} />,
        label: "关闭任务",
        onClick: () => run(onClose),
      },
      {
        key: "cancel",
        danger: true,
        icon: <Ban aria-hidden="true" size={16} />,
        label: "取消任务",
        onClick: () => run(onCancel),
      },
      ...deletion,
    ];
  }, [canManage, canDelete, onCancel, onClose, onEdit, onReopen, onDelete, task]);

  return (
    <div className={styles.taskActions}>
      <Button size="small" type="link" onClick={() => setCapturesOpen(true)}>
        采集记录
      </Button>
      <Drawer
        title={`${task.name} · 采集记录`}
        open={capturesOpen}
        size="large"
        styles={{ wrapper: { maxWidth: "100vw" } }}
        onClose={() => setCapturesOpen(false)}
        destroyOnHidden
      >
        {capturesOpen && (
          <Tabs
            defaultActiveKey="captures"
            items={[
              {
                key: "captures",
                label: "采集记录",
                children: scope ? (
                  <CaptureProgressPanel
                    scope={scope}
                    taskId={task.collection_task_id}
                  />
                ) : null,
              },
              {
                key: "details",
                label: "任务详情",
                children: <TaskDetails task={task} progress={progress} />,
              },
            ]}
          />
        )}
      </Drawer>
      <Link
        className={styles.viewDataAction}
        to={routes.datasetDetail.build({
          datasetId: task.dataset_id as DatasetId,
          tab: "episodes",
          collectionTaskId: task.collection_task_id,
          returnTo: "/collection-tasks",
        })}
      >
        查看数据集
        <ArrowUpRight aria-hidden="true" size={15} />
      </Link>
      {canManage || canDelete?.(task) ? (
        <Tooltip title="更多操作" trigger={["hover", "focus"]}>
          <Dropdown
            autoFocus
            destroyOnHidden
            getPopupContainer={dropdownContainer}
            menu={{
              items: menuItems,
              onKeyDown: (event) => {
                if (event.key !== "Escape") return;
                event.stopPropagation();
                setMenuOpen(false);
                window.setTimeout(() => moreActionsRef.current?.focus(), 0);
              },
            }}
            open={menuOpen}
            placement="bottomRight"
            rootClassName={styles.taskActionDropdown}
            trigger={["click"]}
            onOpenChange={setMenuOpen}
          >
            <Button
              aria-expanded={menuOpen}
              aria-haspopup="menu"
              aria-label="更多操作"
              className={styles.moreTaskActions}
              icon={<MoreHorizontal aria-hidden="true" size={18} />}
              ref={moreActionsRef}
              type="text"
            />
          </Dropdown>
        </Tooltip>
      ) : null}
    </div>
  );
}

function TaskStatus({ task }: Readonly<{ task: CollectionTask }>) {
  return (
    <StatusTag
      label={taskStatusCopy(task.status)}
      status={task.status}
      tone={
        task.status === "ACTIVE"
          ? "success"
          : task.status === "CANCELLED"
            ? "danger"
            : "neutral"
      }
    />
  );
}

function MobileTaskList({
  canManage,
  canDelete,
  filtered,
  loading,
  onCancel,
  onClose,
  onEdit,
  onReopen,
  onDelete,
  progressByTaskId,
  tasks,
}: Readonly<CollectionTaskTableProps>) {
  if (loading) {
    return <PageState label="采集任务" layout="list" state="loading" />;
  }
  if (tasks.length === 0) {
    return (
      <PageState
        label="采集任务"
        layout="list"
        state={filtered ? "filtered-empty" : "empty"}
        description={
          filtered
            ? "当前数据窗口没有匹配结果，请调整筛选条件。"
            : "当前项目还没有采集任务；有管理权限时可新建任务。"
        }
      />
    );
  }

  return (
    <section aria-label="采集任务" className={styles.mobileTaskList}>
      {tasks.map((task) => {
        const progress = progressByTaskId.get(task.collection_task_id);
        return (
          <article
            className={styles.mobileTaskCard}
            key={task.collection_task_id}
          >
            <div className={styles.mobileTaskHeader}>
              <TaskIdentity task={task} />
              <TaskStatus task={task} />
            </div>
            <div className={styles.mobileTaskSummary}>
              <ReceivedProgress compact progress={progress} task={task} />
              <QualityProgress compact progress={progress} />
            </div>
            <TaskActions
              canManage={canManage}
      {...(canDelete ? { canDelete } : {})}
              task={task}
              progress={progress}
              onCancel={onCancel}
              onClose={onClose}
              onEdit={onEdit}
              onReopen={onReopen}
              onDelete={onDelete}
            />
          </article>
        );
      })}
    </section>
  );
}

const TaskTableContext = createContext<CollectionTaskTableProps | null>(null);

function useTaskTable() {
  const context = useContext(TaskTableContext);
  if (!context) throw new Error("Task cells require a CollectionTaskTable");
  return context;
}

function ProgressCell({ row, column }: CellContext<CollectionTask, unknown>) {
  const { progressByTaskId } = useTaskTable();
  const progress = progressByTaskId.get(row.original.collection_task_id);
  if (column.id === "received")
    return <ReceivedProgress compact progress={progress} task={row.original} />;
  return <QualityProgress compact progress={progress} />;
}

function ActionsCell({ row }: CellContext<CollectionTask, unknown>) {
  const {
    canManage,
  canDelete,
    onCancel,
    onClose,
    onEdit,
    onReopen,
    onDelete,
    progressByTaskId,
  } = useTaskTable();
  return (
    <TaskActions
      canManage={canManage}
      {...(canDelete ? { canDelete } : {})}
      task={row.original}
      progress={progressByTaskId.get(row.original.collection_task_id)}
      onCancel={onCancel}
      onClose={onClose}
      onEdit={onEdit}
      onReopen={onReopen}
      onDelete={onDelete}
    />
  );
}

// TanStack renders cell functions as component types. Keep those types stable
// and supply changing progress/actions via context so open drawers survive polls.
const columns: readonly ColumnDef<CollectionTask, unknown>[] = [
  {
    id: "identity",
    header: "任务信息",
    size: 250,
    cell: ({ row }) => <TaskIdentity task={row.original} />,
  },
  {
    id: "status",
    header: "状态",
    size: 100,
    cell: ({ row }) => <TaskStatus task={row.original} />,
  },
  {
    id: "received",
    header: "采集概况",
    size: 220,
    cell: ProgressCell,
  },
  {
    id: "quality",
    header: "质量结果",
    size: 150,
    cell: ProgressCell,
  },
  {
    id: "actions",
    header: "操作",
    size: 220,
    cell: ActionsCell,
  },
];

export function CollectionTaskTable(props: Readonly<CollectionTaskTableProps>) {
  const { filtered, loading = false, tasks } = props;
  const compact = useCompactLayout();

  if (compact) {
    return <MobileTaskList {...props} loading={loading} />;
  }

  return (
    <TaskTableContext.Provider value={props}>
      <DataTable
        caption="采集任务"
        columnLayout="stable"
        columns={columns}
        data={tasks}
        empty={
          <PageState
            label="采集任务"
            state={filtered ? "filtered-empty" : "empty"}
            description={
              filtered
                ? "当前数据窗口没有匹配结果，请调整筛选条件。"
                : "当前项目还没有采集任务；有管理权限时可新建任务。"
            }
          />
        }
        getRowId={(task) => task.collection_task_id}
        state={loading ? "loading" : undefined}
      />
    </TaskTableContext.Provider>
  );
}