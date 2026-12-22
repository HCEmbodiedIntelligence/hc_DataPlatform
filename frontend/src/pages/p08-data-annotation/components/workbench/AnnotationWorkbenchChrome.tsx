import {
  useEffect,
  useRef,
  useState,
} from "react";
import type {
  JSX,
  KeyboardEvent as ReactKeyboardEvent,
  ReactNode,
} from "react";
import { Tooltip } from "antd";
import {
  Check,
  CircleAlert,
  Eye,
  Info,
  LoaderCircle,
  LockKeyhole,
  PencilLine,
  RefreshCw,
  RotateCcw,
  Save,
  Send,
  ShieldCheck,
  Tags,
  Wrench,
} from "lucide-react";
import type {
  AnnotationWorkbenchMode, RuntimeAnnotationBundle, RuntimeAnnotationTag, RuntimeReviewDecision,
} from "../../../../features/annotation/runtime/contracts";
import { buildTagSchemaIndex } from "../../model/tagging/tag-validation";
import styles from "../../workbench.module.css";
import { memo } from "react";
import type { AnnotationWorkbenchPermissions } from "./AnnotationWorkbenchView";
import { PathCrumbs, PreSubmitCheckPanel } from "./AnnotationWorkbenchInspectors";
import {
  displayRevisionTime,
  idlePreSubmitCheck,
  intervalHierarchyRows,
  intervalTagLabel,
  reviewDecisionLabels,
  type AnnotationWorkspaceMode,
  type DialogDecision,
  type PendingAction,
  type PreSubmitCheckState,
} from "../../model/workbench/annotation-workbench-helpers";

interface WorkspaceModeItem {
  readonly id: AnnotationWorkspaceMode;
  readonly label: string;
  readonly description: string;
  readonly icon: ReactNode;
  readonly available: boolean;
  readonly unavailableReason?: string;
}

function TooltipAction(props: {
  readonly className?: string;
  readonly busy?: boolean;
  readonly disabled: boolean;
  readonly label: string;
  readonly tooltip: string;
  readonly children: ReactNode;
  readonly onClick: () => void;
}): JSX.Element {
  return (
    <Tooltip title={props.tooltip} trigger={["hover", "focus"]}
      classNames={{ root: styles.actionTooltip }} mouseEnterDelay={0.3}
      motion={{ motionName: "" }}>
      <span
        aria-label={
          props.disabled ? `${props.label}：${props.tooltip}` : undefined
        }
        className={styles.actionTooltipTarget}
        tabIndex={props.disabled ? 0 : undefined}
      >
        <button
          aria-busy={props.busy || undefined}
          className={props.className}
          disabled={props.disabled}
          type="button"
          onClick={props.onClick}
        >
          {props.children}
        </button>
      </span>
    </Tooltip>
  );
}

function WorkspaceToolbarInner(props: {
  readonly requestedRouteMode: AnnotationWorkbenchMode;
  readonly mode: AnnotationWorkspaceMode;
  readonly taskStatus: RuntimeAnnotationBundle["task"]["status"];
  readonly navigationPermissions: AnnotationWorkbenchPermissions;
  readonly permissions: AnnotationWorkbenchPermissions;
  readonly pending: PendingAction;
  readonly dirty: boolean;
  readonly isDeleteSubmission?: boolean;
  readonly reviewBlocked: boolean;
  readonly reviewIssueCount: number;
  readonly restoreCandidates: readonly {
    readonly revision: number;
    readonly origin: string;
  }[];
  readonly restoreTargetRevision: number | null;
  readonly preparationFailed: boolean;
  readonly onRequestMode: (mode: AnnotationWorkspaceMode) => void;
  readonly onCreate: () => void;
  readonly onReopen: () => void;
  readonly onSave: () => void;
  readonly onSaveAndSubmit?: () => void;
  readonly onOpenSubmit: () => void;
  readonly onOpenReview: (decision: RuntimeReviewDecision) => void;
  readonly onRestoreTargetChange: (revision: number | null) => void;
  readonly onOpenRestore: (revision: number) => void;
  readonly utilityActions?: ReactNode;
}): JSX.Element {
  const [lockedMessage, setLockedMessage] = useState<string | null>(null);
  useEffect(() => setLockedMessage(null), [props.taskStatus, props.mode]);
  const modeRefs = useRef<
    Partial<Record<AnnotationWorkspaceMode, HTMLButtonElement | null>>
  >({});
  const items: readonly WorkspaceModeItem[] = [
    {
      id: "view",
      label: "查看",
      description: "浏览原始数据",
      icon: <Eye aria-hidden="true" size={18} />,
      available: true,
    },
    {
      id: "annotation",
      label: "标注",
      description: "创建或编辑标注",
      icon: <Tags aria-hidden="true" size={18} />,
      available:
        props.navigationPermissions.hasAnnotationDraft &&
        props.navigationPermissions.canEdit,
      unavailableReason:
        props.navigationPermissions.annotationUnavailableReason ??
        "标注尚未就绪，请稍后重试。",
    },
    {
      id: "tag-review",
      label: "Tag 审核",
      description: "检查并审批标注",
      icon: <ShieldCheck aria-hidden="true" size={18} />,
      available: props.navigationPermissions.canReview,
      unavailableReason:
        props.navigationPermissions.reviewUnavailableReason ??
        "当前没有可审核的提交。",
    },
    {
      id: "revisions",
      label: "数据修订",
      description: "修正数据问题",
      icon: <Wrench aria-hidden="true" size={18} />,
      available: props.navigationPermissions.canRevise,
      unavailableReason:
        props.navigationPermissions.revisionUnavailableReason ??
        "当前状态不允许写入数据修订。",
    },
  ];
  const status =
    props.mode === "annotation"
      ? { label: "编辑模式", icon: <PencilLine aria-hidden="true" size={14} /> }
      : props.mode === "tag-review"
        ? {
            label: "审核模式",
            icon: <ShieldCheck aria-hidden="true" size={14} />,
          }
        : props.mode === "revisions"
          ? { label: "修订模式", icon: <Wrench aria-hidden="true" size={14} /> }
          : props.taskStatus === "SUBMITTED"
            ? {
                label: "待审核",
                icon: <ShieldCheck aria-hidden="true" size={14} />,
              }
            : props.taskStatus === "APPROVED"
              ? {
                  label: "已通过",
                  icon: <Check aria-hidden="true" size={14} />,
                }
              : props.taskStatus === "NEEDS_REVISION"
                ? {
                    label: "要求修改",
                    icon: <PencilLine aria-hidden="true" size={14} />,
                  }
                : props.taskStatus === "REJECTED"
                  ? {
                      label: "已拒绝",
                      icon: <CircleAlert aria-hidden="true" size={14} />,
                    }
                  : {
                      label: "查看模式",
                      icon: <Eye aria-hidden="true" size={14} />,
                    };
  const hint =
    props.taskStatus === "APPROVED"
      ? {
          tone: "view",
          text: props.navigationPermissions.canReopen
            ? "标注已完成。点击“修改标注”后恢复为待标注，保留原有内容和历史记录；修改后需重新提交审核。"
            : props.navigationPermissions.reopenUnavailableReason ?? "标注已完成，当前账号可查看标注结果。",
        }
      : props.requestedRouteMode === "tag-review" &&
    !props.navigationPermissions.canReview
      ? {
          tone: "empty",
          text: props.navigationPermissions.reviewUnavailableReason ?? "当前没有可审核的提交。",
        }
      : props.mode === "annotation"
        ? {
            tone: "edit",
            text: props.pending === "create"
              ? "正在准备标注，完成后即可直接编辑。"
              : "正在编辑标注草稿。请保存修改后再提交审核。",
          }
        : props.mode === "tag-review"
          ? {
              tone: "review",
              text: props.isDeleteSubmission
                ? "该任务已提交删除申请。核实后请选择“确认删除”或“退回（保留数据）”。"
                : props.reviewIssueCount > 0
                  ? `已标记 ${props.reviewIssueCount} 处问题，请退回给标注员修改。`
                  : "检查 Tag 后请选择审核通过或退回修改。",
            }
          : props.mode === "revisions"
            ? {
                tone: "revision",
                text: "正在查看不可变数据修订。回退会创建新修订，不会覆盖历史版本。",
              }
            : props.taskStatus === "SUBMITTED"
              ? {
                  tone: "view",
                  text: props.navigationPermissions.canReview
                    ? "标注已提交，等待审核。点击“Tag 审核”可检查标注并提交审核结果。"
                    : props.navigationPermissions.reviewUnavailableReason ?? "标注已提交，等待有审核权限的人员处理。",
                }
            : {
                tone: "view",
                text: props.navigationPermissions.readOnlyReason
                  ? "当前任务仅可查看。"
                  : "当前处于查看模式，可切换到标注模式继续编辑。",
              };

  const requestMode = (item: WorkspaceModeItem) => {
    if (!item.available) {
      const reason = item.unavailableReason ?? "当前模式不可用。";
      setLockedMessage(reason);
      return;
    }
    setLockedMessage(null);
    props.onRequestMode(item.id);
  };
  const onModeKeyDown = (
    event: ReactKeyboardEvent<HTMLButtonElement>,
    currentIndex: number,
  ) => {
    if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
    event.preventDefault();
    const direction = event.key === "ArrowRight" ? 1 : -1;
    for (let offset = 1; offset <= items.length; offset += 1) {
      const index =
        (currentIndex + direction * offset + items.length) % items.length;
      const item = items[index];
      if (!item?.available) continue;
      modeRefs.current[item.id]?.focus();
      requestMode(item);
      break;
    }
  };
  const busy = props.pending !== null;
  const pendingAnnouncement =
    props.pending === "refresh"
      ? "正在刷新任务状态"
      : props.pending === "reopen"
      ? "正在重新打开标注"
      : props.pending === "create"
      ? "正在准备标注"
      : props.pending === "save"
        ? "正在保存标注修改"
        : props.pending === "precheck"
          ? "正在执行提交前检查"
          : props.pending === "submit"
            ? "正在提交审核"
            : props.pending === "delete"
              ? "正在提交删除审核"
            : props.pending === "restore"
              ? "正在写入数据修订"
              : props.pending
                ? `正在处理${reviewDecisionLabels[props.pending]}`
                : "";

  return (
    <div className={styles.workspaceCard}>
      <div className={styles.workspaceBar}>
        <div
          aria-label="数据标注工作模式"
          className={styles.workspaceModes}
          role="tablist"
        >
          {items.map((item, index) => (
            <Tooltip
              key={item.id}
              title={item.available ? item.description : item.unavailableReason}
              trigger={["hover", "focus"]}
            >
              <button
                aria-disabled={!item.available || busy}
                aria-selected={props.mode === item.id}
                className={styles.workspaceMode}
                data-locked={!item.available || undefined}
                ref={(node) => {
                  modeRefs.current[item.id] = node;
                }}
                role="tab"
                tabIndex={props.mode === item.id || !item.available ? 0 : -1}
                type="button"
                onClick={() => {
                  if (!busy) requestMode(item);
                }}
                onKeyDown={(event) => onModeKeyDown(event, index)}
              >
                <span className={styles.workspaceModeIcon}>
                  {item.available ? (
                    item.icon
                  ) : (
                    <LockKeyhole aria-hidden="true" size={17} />
                  )}
                </span>
                <span className={styles.workspaceModeCopy}>
                  <strong>{item.label}</strong>
                  <small>{item.description}</small>
                </span>
                {props.mode === item.id ? (
                  <Check
                    aria-hidden="true"
                    className={styles.workspaceModeCheck}
                    size={14}
                  />
                ) : null}
              </button>
            </Tooltip>
          ))}
        </div>
        <div className={styles.workspaceContext}>
          <span
            className={styles.workspaceStatus}
            data-mode={props.mode}
            data-task-status={props.taskStatus}
            title={hint.text}
          >
            {status.icon}
            {status.label}
          </span>
          <div className={styles.workspaceActions}>
            {props.utilityActions}
            {props.pending === "create" ? (
              <span role="status">
                <LoaderCircle aria-hidden="true" className={styles.loadingIcon} size={15} />
                正在准备标注…
              </span>
            ) : props.preparationFailed && props.permissions.canCreate ? (
              <TooltipAction label="重试进入标注" tooltip="重新准备当前任务的标注草稿。" disabled={busy} onClick={props.onCreate}>
                <RefreshCw aria-hidden="true" size={15} />
                重试进入标注
              </TooltipAction>
            ) : null}
            {props.mode === "tag-review" ? (
              <>
                <TooltipAction
                  className={styles.requestChangesAction}
                  busy={props.pending === "NEEDS_REVISION"}
                  disabled={!props.permissions.canReview || busy}
                  label={props.isDeleteSubmission ? "退回（保留数据）" : "退回修改"}
                  tooltip={
                    props.isDeleteSubmission
                      ? "拒绝删除申请并退回给标注员，保留该数据继续标注。"
                      : "将当前任务退回给标注员，修改后可再次提交审核。"
                  }
                  onClick={() => props.onOpenReview("NEEDS_REVISION")}
                >
                  <RotateCcw aria-hidden="true" size={15} />
                  {props.isDeleteSubmission ? "退回（保留数据）" : "退回修改"}
                </TooltipAction>
                <TooltipAction
                  className={
                    props.isDeleteSubmission
                      ? styles.deleteConfirmAction
                      : styles.approveAction
                  }
                  busy={props.pending === "APPROVE"}
                  disabled={
                    !props.permissions.canReview ||
                    (!props.isDeleteSubmission &&
                      (props.reviewBlocked || props.reviewIssueCount > 0)) ||
                    busy
                  }
                  label={props.isDeleteSubmission ? "确认删除" : "审核通过"}
                  tooltip={
                    props.isDeleteSubmission
                      ? "审核通过删除申请，将此 Episode 从标注队列、数据集与导出中移除。"
                      : props.reviewBlocked || props.reviewIssueCount > 0
                        ? "当前有待解决的问题，请退回修改。"
                        : "确认当前提交的 Tag 并完成标注。"
                  }
                  onClick={() => props.onOpenReview("APPROVE")}
                >
                  <Check aria-hidden="true" size={15} />
                  {props.isDeleteSubmission ? "确认删除" : "审核通过"}
                </TooltipAction>
              </>
            ) : props.mode === "annotation" ? (
              <>
                <TooltipAction
                  busy={props.pending === "save"}
                  disabled={!props.permissions.canSave || !props.dirty || busy}
                  label="保存修改"
                  tooltip={
                    !props.dirty
                      ? "暂无需要保存的修改（Ctrl+S / ⌘S）"
                      : "保存当前修改为草稿，不会进入审核（Ctrl+S / ⌘S）。"
                  }
                  onClick={props.onSave}
                >
                  {props.pending === "save" ? (
                    <LoaderCircle
                      aria-hidden="true"
                      className={styles.loadingIcon}
                      size={15}
                    />
                  ) : (
                    <Save aria-hidden="true" size={15} />
                  )}
                  保存修改
                </TooltipAction>
                {props.dirty &&
                props.permissions.canSave &&
                props.permissions.canSubmit &&
                props.onSaveAndSubmit ? (
                  <TooltipAction
                    busy={
                      props.pending === "save" ||
                      props.pending === "precheck" ||
                      props.pending === "submit"
                    }
                    className={styles.submitAction}
                    disabled={busy}
                    label="保存并提交"
                    tooltip="先保存当前修改，再执行提交前检查并提交审核。"
                    onClick={props.onSaveAndSubmit}
                  >
                    <Send aria-hidden="true" size={15} />
                    保存并提交
                  </TooltipAction>
                ) : null}
                <TooltipAction
                  busy={
                    props.pending === "precheck" || props.pending === "submit"
                  }
                  className={styles.submitAction}
                  disabled={!props.permissions.canSubmit || props.dirty || busy}
                  label="提交审核"
                  tooltip={
                    props.dirty
                      ? "请先保存当前修改"
                      : "提交后将进入审核流程，可能无法继续编辑。"
                  }
                  onClick={props.onOpenSubmit}
                >
                  {props.pending === "precheck" ||
                  props.pending === "submit" ? (
                    <LoaderCircle
                      aria-hidden="true"
                      className={styles.loadingIcon}
                      size={15}
                    />
                  ) : (
                    <Send aria-hidden="true" size={15} />
                  )}
                  提交审核
                </TooltipAction>
              </>
            ) : props.mode === "revisions" ? (
              <>
                <label
                  className={styles.restoreSelect}
                  htmlFor="annotation-restore-revision"
                >
                  <span className={styles.srOnly}>回退目标修订</span>
                  <select
                    id="annotation-restore-revision"
                    name="annotation-restore-revision"
                    value={props.restoreTargetRevision ?? ""}
                    onChange={(event) => {
                      const selected = event.target.value;
                      props.onRestoreTargetChange(
                        selected === "" ? null : Number(selected),
                      );
                    }}
                  >
                    <option value="">选择历史修订</option>
                    {props.restoreCandidates.map((revision) => (
                      <option key={revision.revision} value={revision.revision}>
                        r{revision.revision} · {revision.origin}
                      </option>
                    ))}
                  </select>
                </label>
                <TooltipAction
                  busy={props.pending === "restore"}
                  disabled={
                    !props.permissions.canRevise ||
                    props.dirty ||
                    busy ||
                    props.restoreTargetRevision === null
                  }
                  label="回退为该修订"
                  tooltip={
                    props.dirty
                      ? "请先保存当前修改"
                      : "回退会创建新的不可变数据修订。"
                  }
                  onClick={() => {
                    if (props.restoreTargetRevision !== null)
                      props.onOpenRestore(props.restoreTargetRevision);
                  }}
                >
                  {props.pending === "restore" ? (
                    <LoaderCircle
                      aria-hidden="true"
                      className={styles.loadingIcon}
                      size={15}
                    />
                  ) : (
                    <RotateCcw aria-hidden="true" size={14} />
                  )}
                  回退为该修订
                </TooltipAction>
              </>
            ) : props.taskStatus === "APPROVED" ? (
              <TooltipAction
                busy={props.pending === "reopen"}
                disabled={!props.permissions.canReopen || busy}
                label="修改标注"
                tooltip={props.permissions.canReopen
                  ? "保留已完成的标注内容，创建新草稿并重新提交审核。"
                  : props.permissions.reopenUnavailableReason ?? "当前账号不能修改此标注。"}
                onClick={props.onReopen}
              >
                {props.pending === "reopen" ? (
                  <LoaderCircle aria-hidden="true" className={styles.loadingIcon} size={15} />
                ) : (
                  <PencilLine aria-hidden="true" size={15} />
                )}
                修改标注
              </TooltipAction>
            ) : null}
          </div>
        </div>
      </div>
      <div
        aria-live="polite"
        className={styles.workspaceHint}
        data-tone={lockedMessage ? "locked" : hint.tone}
        role={lockedMessage || hint.tone === "empty" ? "status" : undefined}
      >
        {lockedMessage ? (
          <LockKeyhole aria-hidden="true" size={15} />
        ) : hint.tone === "empty" ? (
          <CircleAlert aria-hidden="true" size={15} />
        ) : (
          <Info aria-hidden="true" size={15} />
        )}
        <span>{lockedMessage ?? hint.text}</span>
      </div>
      <span aria-live="polite" className={styles.srOnly}>
        {pendingAnnouncement}
      </span>
    </div>
  );
}

function ActionDockInner(props: {
  readonly bundle: RuntimeAnnotationBundle;
  readonly surface: AnnotationWorkspaceMode;
  readonly tags: readonly RuntimeAnnotationTag[];
  readonly dirty: boolean;
  readonly permissions: AnnotationWorkbenchPermissions;
  readonly preSubmitCheck: PreSubmitCheckState;
  readonly onOpenRevisionLedger?: () => void;
}): JSX.Element {
  const tag = props.tags[0] ?? null;
  const schemaIndex = buildTagSchemaIndex(props.bundle.schema);
  const hierarchyRows = intervalHierarchyRows(props.tags, schemaIndex);
  const displayPath = tag
    ? (hierarchyRows.find((row) => row.tag.annotation_id === tag.annotation_id)
        ?.displayPath ?? [intervalTagLabel(tag, schemaIndex)])
    : [];
  const summary = (
    <section
      className={styles.dockSummary}
      aria-label={
        props.surface === "tag-review" ? "提交版本概要" : "当前 Tag 概要"
      }
    >
      <h3>
        {props.surface === "tag-review" ? "提交版本概要" : "当前 Tag 概要"}
      </h3>
      {tag ? (
        <>
          <PathCrumbs path={displayPath} />
          <dl>
            <div>
              <dt>数据结构</dt>
              <dd>
                {props.bundle.schema.schema_id} v{props.bundle.schema.version}
              </dd>
            </div>
            <div>
              <dt>区间</dt>
              <dd>
                <code>
                  [{tag.start_step}, {tag.end_step})
                </code>
              </dd>
            </div>
            {Object.entries(tag.attributes ?? {}).map(([key, value]) => (
              <div key={key}>
                <dt>{key}</dt>
                <dd>{String(value)}</dd>
              </div>
            ))}
            {tag.relations.map((relation) => (
              <div
                key={`${relation.relation_type}:${relation.target.object_id}`}
              >
                <dt>{relation.relation_type}</dt>
                <dd>
                  {relation.target.object_type} /{" "}
                  {relation.target.object_id || "未填写"}
                </dd>
              </div>
            ))}
          </dl>
        </>
      ) : (
        <p>当前没有 Tag 区间。</p>
      )}
    </section>
  );
  if (props.surface === "tag-review") {
    return (
      <section className={styles.actionDock} aria-label="Tag 审核提交概要">
        {summary}
        <p>
          <LockKeyhole aria-hidden="true" size={13} />
          审核主操作位于页面顶部工作台栏，只对固定提交版本创建不可变记录。
        </p>
        {props.permissions.readOnlyReason ? (
          <small>{props.permissions.readOnlyReason}</small>
        ) : null}
      </section>
    );
  }
  if (props.surface === "view") {
    return (
      <section className={styles.actionDock} aria-label="数据查看状态">
        {summary}
        <p>
          <LockKeyhole aria-hidden="true" size={13} />
          查看状态不会修改 Tag、数据操作或不可变修订。
        </p>
        {props.permissions.readOnlyReason ? (
          <small>{props.permissions.readOnlyReason}</small>
        ) : null}
      </section>
    );
  }
  if (props.surface === "revisions") {
    return (
      <section className={styles.actionDock} aria-label="数据修订概要">
        {summary}
        <p>
          <LockKeyhole aria-hidden="true" size={13} />
          修订选择与回退操作已集中到页面顶部工作台栏。
        </p>
        {props.onOpenRevisionLedger ? (
          <button type="button" onClick={props.onOpenRevisionLedger}>
            打开全局修订列表
          </button>
        ) : null}
      </section>
    );
  }
  return (
    <section className={styles.actionDock} aria-label="标注草稿动作">
      {summary}
      {props.preSubmitCheck.status !== "idle" &&
      props.preSubmitCheck.status !== "passed" ? (
        <PreSubmitCheckPanel state={props.preSubmitCheck} />
      ) : null}
      <p data-dirty={props.dirty || undefined}>
        {props.dirty ? "有未保存的更改" : "草稿已与服务器同步"}
      </p>
      {props.permissions.readOnlyReason ? (
        <small>{props.permissions.readOnlyReason}</small>
      ) : null}
    </section>
  );
}

export const WorkspaceToolbar = memo(WorkspaceToolbarInner);
export const ActionDock = memo(ActionDockInner);
