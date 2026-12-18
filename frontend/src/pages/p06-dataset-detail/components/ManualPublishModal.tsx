import { Alert, Input, Modal, Typography } from "antd";
import type { DatasetVersionId } from "../../../entities/dataset-version";
import styles from "../styles.module.css";

export interface ManualPublishModalProps {
  readonly open: boolean;
  readonly workingVersionId: DatasetVersionId | null | undefined;
  readonly publicationVersion: string;
  readonly baseLanceVersion: string | null | undefined;
  readonly isPending: boolean;
  readonly isError: boolean;
  readonly error: unknown;
  readonly onChangeVersion: (value: string) => void;
  readonly onResetError: () => void;
  readonly onCancel: () => void;
  readonly onConfirm: () => void;
}

export function ManualPublishModal({
  open,
  workingVersionId,
  publicationVersion,
  baseLanceVersion,
  isPending,
  isError,
  error,
  onChangeVersion,
  onResetError,
  onCancel,
  onConfirm,
}: ManualPublishModalProps) {
  return (
      <Modal
        title="手动发布数据集版本"
        open={open}
        okText="发布并定版"
        cancelText="取消"
        confirmLoading={isPending}
        okButtonProps={{
          disabled: !publicationVersion.trim() || !baseLanceVersion,
        }}
        onCancel={onCancel}
        onOk={onConfirm}
      >
        <Typography.Paragraph>
          发布会冻结当前工作快照 <code>{workingVersionId ?? "—"}</code>{" "}
          及其已审核 Episode 版本；不会复制底层 Lance
          数据，也不以质检结果生成版本号。
        </Typography.Paragraph>
        <label className={styles.filterField}>
          版本名称
          <Input
            autoFocus
            maxLength={64}
            placeholder="例如 v1.0.0"
            value={publicationVersion}
            onChange={(event) => {
              onChangeVersion(event.target.value);
              if (isError) onResetError();
            }}
          />
        </label>
        {isError ? (
          <Alert
            type="error"
            showIcon
            message="发布失败"
            description={
              error instanceof Error
                ? error.message
                : "请检查发布条件后重试。"
            }
          />
        ) : null}
      </Modal>
  );
}
