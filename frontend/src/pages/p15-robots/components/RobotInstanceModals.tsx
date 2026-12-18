import { Alert, Button, Input, Modal, Select } from "antd";
import type { Robot, RobotLifecycle } from "../../../entities/robot";
import {
  lifecycleLabels,
  lifecycleTransitions,
  operationError,
} from "./robot-instance-helpers";
import styles from "../instances-styles.module.css";

interface ModelOption {
  readonly value: string;
  readonly label: string;
}

export interface RobotInstanceModalsProps {
  readonly selected: Robot | null;
  readonly publishedModelOptions: readonly ModelOption[];
  readonly createOpen: boolean;
  readonly createName: string;
  readonly createSerial: string;
  readonly createModelVersion: string;
  readonly existingSerial: Pick<Robot, "displayName"> | undefined;
  readonly createPending: boolean;
  readonly createFlowError: string | null;
  readonly onChangeCreateName: (value: string) => void;
  readonly onChangeCreateSerial: (value: string) => void;
  readonly onChangeCreateModelVersion: (value: string) => void;
  readonly onCloseCreate: () => void;
  readonly onSubmitCreate: () => void;
  readonly renameOpen: boolean;
  readonly renameValue: string;
  readonly renamePending: boolean;
  readonly renameError: unknown;
  readonly onChangeRenameValue: (value: string) => void;
  readonly onCancelRename: () => void;
  readonly onConfirmRename: () => void;
  readonly lifecycleOpen: boolean;
  readonly lifecycleTarget: Exclude<RobotLifecycle, "DRAFT" | "UNKNOWN"> | "";
  readonly lifecycleReason: string;
  readonly lifecyclePending: boolean;
  readonly lifecycleError: unknown;
  readonly onChangeLifecycleTarget: (
    value: Exclude<RobotLifecycle, "DRAFT" | "UNKNOWN">,
  ) => void;
  readonly onChangeLifecycleReason: (value: string) => void;
  readonly onCancelLifecycle: () => void;
  readonly onConfirmLifecycle: () => void;
  readonly bindOpen: boolean;
  readonly bindTarget: Robot | null;
  readonly bindVersion: string;
  readonly bindPending: boolean;
  readonly bindError: unknown;
  readonly onChangeBindVersion: (value: string) => void;
  readonly onCancelBind: () => void;
  readonly onConfirmBind: () => void;
}

export function RobotInstanceModals({
  selected,
  publishedModelOptions,
  createOpen,
  createName,
  createSerial,
  createModelVersion,
  existingSerial,
  createPending,
  createFlowError,
  onChangeCreateName,
  onChangeCreateSerial,
  onChangeCreateModelVersion,
  onCloseCreate,
  onSubmitCreate,
  renameOpen,
  renameValue,
  renamePending,
  renameError,
  onChangeRenameValue,
  onCancelRename,
  onConfirmRename,
  lifecycleOpen,
  lifecycleTarget,
  lifecycleReason,
  lifecyclePending,
  lifecycleError,
  onChangeLifecycleTarget,
  onChangeLifecycleReason,
  onCancelLifecycle,
  onConfirmLifecycle,
  bindOpen,
  bindTarget,
  bindVersion,
  bindPending,
  bindError,
  onChangeBindVersion,
  onCancelBind,
  onConfirmBind,
}: RobotInstanceModalsProps) {
  return (
    <>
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
        onCancel={onCloseCreate}
        onOk={onSubmitCreate}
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
              onChange={(event) => onChangeCreateName(event.target.value)}
            />
          </label>
          <label>
            <span>真实机器人序列号</span>
            <Input
              value={createSerial}
              onChange={(event) => onChangeCreateSerial(event.target.value)}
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
              options={[...publishedModelOptions]}
              onChange={onChangeCreateModelVersion}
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
        confirmLoading={renamePending}
        onCancel={onCancelRename}
        onOk={onConfirmRename}
        okButtonProps={{ disabled: !renameValue.trim() }}
      >
        {renameError ? (
          <Alert
            type="error"
            showIcon
            title={operationError(renameError)}
          />
        ) : null}
        <Input
          aria-label="实例名称"
          value={renameValue}
          onChange={(event) => onChangeRenameValue(event.target.value)}
        />
      </Modal>

      <Modal
        open={lifecycleOpen}
        zIndex={1100}
        title="变更机器人生命周期"
        okText="确认变更"
        confirmLoading={lifecyclePending}
        onCancel={onCancelLifecycle}
        onOk={onConfirmLifecycle}
        okButtonProps={{
          disabled: !lifecycleTarget || !lifecycleReason.trim(),
        }}
      >
        <div className={styles.form}>
          {lifecycleError ? (
            <Alert
              type="error"
              showIcon
              title={operationError(lifecycleError)}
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
              onChange={onChangeLifecycleTarget}
            />
          </label>
          <label>
            <span>变更原因</span>
            <Input.TextArea
              rows={3}
              value={lifecycleReason}
              onChange={(event) => onChangeLifecycleReason(event.target.value)}
            />
          </label>
        </div>
      </Modal>

      <Modal
        open={bindOpen}
        zIndex={1100}
        title="重新绑定机器人模型"
        okText="绑定"
        confirmLoading={bindPending}
        onCancel={onCancelBind}
        onOk={onConfirmBind}
        okButtonProps={{ disabled: !bindTarget || !bindVersion }}
      >
        <div className={styles.form}>
          {bindError ? (
            <Alert
              type="error"
              showIcon
              title={operationError(bindError)}
            />
          ) : null}
          <label>
            <span>已发布模型</span>
            <Select
              showSearch
              optionFilterProp="label"
              value={bindVersion || undefined}
              options={[...publishedModelOptions]}
              onChange={onChangeBindVersion}
            />
          </label>
        </div>
      </Modal>
    </>
  );
}
