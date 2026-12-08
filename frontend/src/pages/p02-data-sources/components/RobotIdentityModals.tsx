import {
  Alert,
  Button,
  Checkbox,
  Flex,
  Form,
  Input,
  InputNumber,
  Modal,
  Select,
} from "antd";
import { Check, CircleOff, Copy, RotateCcw, ShieldCheck } from "lucide-react";
import type { Dispatch, SetStateAction } from "react";
import type { IngestScope } from "../../../entities/data-source";
import type {
  IssuedRobotCredential,
  RobotIdentity,
} from "../../../features/robot-ingest/model";
import { copyText } from "../../../shared/lib/copy-text";
import {
  errorMessage,
  formatOptions,
  policyFrom,
  type PolicyDraft,
} from "./robot-identity-helpers";
import styles from "../styles.module.css";

interface ScopedMutation<TPayload, TResult = unknown> {
  readonly isPending: boolean;
  readonly error: unknown;
  readonly mutate: (
    payload: TPayload,
    options?: { readonly onSuccess?: (result: TResult) => void },
  ) => void;
  readonly reset: () => void;
}

export interface RobotIdentityModalsProps {
  readonly scope: IngestScope;
  readonly canManage: boolean;
  readonly selectedIdentity: RobotIdentity | null;
  readonly availableRobots: readonly {
    readonly id: string;
    readonly displayName: string;
  }[];
  readonly robotsLoading: boolean;
  readonly createOpen: boolean;
  readonly setCreateOpen: (open: boolean) => void;
  readonly createRobotId: string | null;
  readonly setCreateRobotId: (id: string | null) => void;
  readonly createFormats: readonly string[];
  readonly setCreateFormats: (formats: readonly string[]) => void;
  readonly createIdentity: ScopedMutation<
    {
      readonly scope: IngestScope;
      readonly robotId: string;
      readonly displayName: string | null;
      readonly allowedFormats: readonly string[];
      readonly allowedTransports: readonly string[];
    },
    { readonly data: RobotIdentity }
  >;
  readonly onCreatedIdentity: (identityId: string) => void;
  readonly policyDraft: PolicyDraft | null;
  readonly setPolicyDraft: Dispatch<SetStateAction<PolicyDraft | null>>;
  readonly updateIdentity: ScopedMutation<{
    readonly scope: IngestScope;
    readonly identityId: string;
    readonly allowedFormats: readonly string[];
    readonly allowedTransports: readonly string[];
    readonly uploadPolicy: ReturnType<typeof policyFrom>;
  }>;
  readonly credentialMode: "issue" | "rotate" | null;
  readonly setCredentialMode: (mode: "issue" | "rotate" | null) => void;
  readonly credentialExpiry: string;
  readonly setCredentialExpiry: (value: string) => void;
  readonly credentialKey: string;
  readonly issuedCredential: IssuedRobotCredential | null;
  readonly setIssuedCredential: (credential: IssuedRobotCredential | null) => void;
  readonly copied: boolean;
  readonly setCopied: (copied: boolean) => void;
  readonly closeCredential: () => void;
  readonly issueCredential: ScopedMutation<
    {
      readonly scope: IngestScope;
      readonly identityId: string;
      readonly idempotencyKey: string;
      readonly rotate: boolean;
      readonly expiresAt: string | null;
    },
    { readonly credential: IssuedRobotCredential }
  >;
  readonly deleteTarget: {
    readonly identity: RobotIdentity;
    readonly scope: IngestScope;
  } | null;
  readonly setDeleteTarget: (
    target: { readonly identity: RobotIdentity; readonly scope: IngestScope } | null,
  ) => void;
  readonly deleteIdentity: ScopedMutation<{
    readonly scope: IngestScope;
    readonly identityId: string;
  }>;
  readonly onDeletedIdentity: () => void;
  readonly stateConfirmation: boolean;
  readonly setStateConfirmation: (open: boolean) => void;
  readonly enableIdentity: ScopedMutation<{
    readonly scope: IngestScope;
    readonly identityId: string;
  }>;
  readonly disableIdentity: ScopedMutation<{
    readonly scope: IngestScope;
    readonly identityId: string;
  }>;
  readonly deleteCredentialId: string | null;
  readonly setDeleteCredentialId: (id: string | null) => void;
  readonly deleteCredential: ScopedMutation<{
    readonly scope: IngestScope;
    readonly identityId: string;
    readonly credentialId: string;
  }>;
  readonly revokeCredentialId: string | null;
  readonly setRevokeCredentialId: (id: string | null) => void;
  readonly revokeCredential: ScopedMutation<{
    readonly scope: IngestScope;
    readonly identityId: string;
    readonly credentialId: string;
  }>;
}

/** Identity creation, policy editor, credential issuance/reveal/revoke/delete, and state dialogs. */
export function RobotIdentityModals({
  scope,
  canManage,
  selectedIdentity,
  availableRobots,
  robotsLoading,
  createOpen,
  setCreateOpen,
  createRobotId,
  setCreateRobotId,
  createFormats,
  setCreateFormats,
  createIdentity,
  onCreatedIdentity,
  policyDraft,
  setPolicyDraft,
  updateIdentity,
  credentialMode,
  setCredentialMode,
  credentialExpiry,
  setCredentialExpiry,
  credentialKey,
  issuedCredential,
  setIssuedCredential,
  copied,
  setCopied,
  closeCredential,
  issueCredential,
  deleteTarget,
  setDeleteTarget,
  deleteIdentity,
  onDeletedIdentity,
  stateConfirmation,
  setStateConfirmation,
  enableIdentity,
  disableIdentity,
  deleteCredentialId,
  setDeleteCredentialId,
  deleteCredential,
  revokeCredentialId,
  setRevokeCredentialId,
  revokeCredential,
}: Readonly<RobotIdentityModalsProps>) {
  const updatePolicyNumber = (
    key:
      | "maxAssetGiB"
      | "maxBatchGiB"
      | "maxAssets"
      | "partAuthorizationMinutes"
      | "retentionHours",
    value: number | null,
  ) => {
    setPolicyDraft((current) =>
      current && value ? { ...current, [key]: value } : current,
    );
  };

  return (
    <>
      <Modal
        open={createOpen}
        title="新建机器人上传身份"
        footer={null}
        destroyOnHidden
        mask={{ closable: false }}
        onCancel={() => {
          if (createIdentity.isPending) return;
          setCreateOpen(false);
          createIdentity.reset();
        }}
      >
        <form
          className={styles.robotIdentityForm}
          onSubmit={(event) => {
            event.preventDefault();
            const data = new FormData(event.currentTarget);
            const displayName = String(data.get("displayName") ?? "").trim();
            if (!createRobotId || createFormats.length === 0) return;
            createIdentity.mutate(
              {
                scope,
                robotId: createRobotId,
                displayName: displayName || null,
                allowedFormats: createFormats,
                allowedTransports: ["HTTPS"],
              },
              {
                onSuccess: (envelope) => {
                  onCreatedIdentity(envelope.data.ingest_identity_id);
                },
              },
            );
          }}
        >
          <Alert
            type="info"
            showIcon
            title="身份仅绑定组织与 robot_id"
            description="项目归属不会写入身份；上传时由 collection_task_id 决定。"
          />
          <Form.Item label="Robot ID" required>
            <Select
              showSearch
              value={createRobotId}
              loading={robotsLoading}
              placeholder="选择组织中的 ACTIVE 机器人"
              optionFilterProp="label"
              options={availableRobots.map((robot) => ({
                value: robot.id,
                label: `${robot.displayName} · ${robot.id}`,
              }))}
              notFoundContent="没有尚未绑定身份的 ACTIVE 机器人"
              onChange={setCreateRobotId}
            />
          </Form.Item>
          <Form.Item label="显示名称">
            <Input name="displayName" autoComplete="off" maxLength={200} />
          </Form.Item>
          <Form.Item label="允许格式" required>
            <Select
              mode="tags"
              value={createFormats}
              options={formatOptions}
              onChange={setCreateFormats}
              tokenSeparators={[","]}
            />
          </Form.Item>
          <Flex justify="end" gap="small">
            <Button
              disabled={createIdentity.isPending}
              onClick={() => setCreateOpen(false)}
            >
              取消
            </Button>
            <Button
              type="primary"
              htmlType="submit"
              loading={createIdentity.isPending}
            >
              创建并签发凭据
            </Button>
          </Flex>
        </form>
      </Modal>

      <Modal
        open={policyDraft !== null}
        title="格式与上传策略"
        footer={null}
        destroyOnHidden
        mask={{ closable: false }}
        onCancel={() => {
          if (!updateIdentity.isPending) setPolicyDraft(null);
        }}
      >
        {selectedIdentity && policyDraft ? (
          <form
            className={styles.robotIdentityForm}
            onSubmit={(event) => {
              event.preventDefault();
              if (policyDraft.allowedFormats.length === 0) return;
              updateIdentity.mutate(
                {
                  scope,
                  identityId: selectedIdentity.ingest_identity_id,
                  allowedFormats: policyDraft.allowedFormats,
                  allowedTransports: selectedIdentity.allowed_transports,
                  uploadPolicy: policyFrom(selectedIdentity, policyDraft),
                },
                { onSuccess: () => setPolicyDraft(null) },
              );
            }}
          >
            <Form.Item label="允许格式" required>
              <Select
                mode="tags"
                value={policyDraft.allowedFormats}
                options={formatOptions}
                tokenSeparators={[","]}
                onChange={(allowedFormats) =>
                  setPolicyDraft((current) =>
                    current ? { ...current, allowedFormats } : current,
                  )
                }
              />
            </Form.Item>
            <div className={styles.robotPolicyGrid}>
              <Form.Item label="单资产上限（GiB）" required>
                <InputNumber
                  min={0.001}
                  step={1}
                  value={policyDraft.maxAssetGiB}
                  onChange={(value) => updatePolicyNumber("maxAssetGiB", value)}
                />
              </Form.Item>
              <Form.Item label="单批上限（GiB）" required>
                <InputNumber
                  min={0.001}
                  step={1}
                  value={policyDraft.maxBatchGiB}
                  onChange={(value) => updatePolicyNumber("maxBatchGiB", value)}
                />
              </Form.Item>
              <Form.Item label="最多资产数" required>
                <InputNumber
                  min={1}
                  max={4096}
                  value={policyDraft.maxAssets}
                  onChange={(value) => updatePolicyNumber("maxAssets", value)}
                />
              </Form.Item>
              <Form.Item label="分片授权有效期（分钟）" required>
                <InputNumber
                  min={1}
                  max={1440}
                  value={policyDraft.partAuthorizationMinutes}
                  onChange={(value) =>
                    updatePolicyNumber("partAuthorizationMinutes", value)
                  }
                />
              </Form.Item>
              <Form.Item label="会话保留（小时）" required>
                <InputNumber
                  min={1}
                  max={8760}
                  value={policyDraft.retentionHours}
                  onChange={(value) =>
                    updatePolicyNumber("retentionHours", value)
                  }
                />
              </Form.Item>
            </div>
            <Flex gap="large" wrap="wrap">
              <Checkbox
                checked={policyDraft.requireSha256}
                onChange={(event) =>
                  setPolicyDraft((current) =>
                    current
                      ? { ...current, requireSha256: event.target.checked }
                      : current,
                  )
                }
              >
                必须校验 SHA-256
              </Checkbox>
              <Checkbox
                checked={policyDraft.requireCrc64}
                onChange={(event) =>
                  setPolicyDraft((current) =>
                    current
                      ? { ...current, requireCrc64: event.target.checked }
                      : current,
                  )
                }
              >
                必须校验 CRC64
              </Checkbox>
            </Flex>
            <Flex justify="end" gap="small">
              <Button
                disabled={updateIdentity.isPending}
                onClick={() => setPolicyDraft(null)}
              >
                取消
              </Button>
              <Button
                type="primary"
                htmlType="submit"
                loading={updateIdentity.isPending}
              >
                保存策略
              </Button>
            </Flex>
          </form>
        ) : null}
      </Modal>

      <Modal
        open={credentialMode !== null && issuedCredential === null}
        title={credentialMode === "rotate" ? "轮换平台凭据" : "签发平台凭据"}
        okText={credentialMode === "rotate" ? "轮换并撤销旧凭据" : "签发凭据"}
        cancelText="取消"
        confirmLoading={issueCredential.isPending}
        mask={{ closable: false }}
        onCancel={() => {
          if (issueCredential.isPending) return;
          setCredentialMode(null);
          setCredentialExpiry("");
          issueCredential.reset();
        }}
        onOk={() => {
          if (!selectedIdentity || !credentialMode) return;
          const expiresAt = credentialExpiry
            ? new Date(credentialExpiry).toISOString()
            : null;
          issueCredential.mutate(
            {
              scope,
              identityId: selectedIdentity.ingest_identity_id,
              idempotencyKey: credentialKey,
              rotate: credentialMode === "rotate",
              expiresAt,
            },
            {
              onSuccess: ({ credential }) => {
                setIssuedCredential(credential);
                setCopied(false);
              },
            },
          );
        }}
      >
        <Alert
          type={credentialMode === "rotate" ? "warning" : "info"}
          showIcon
          title={
            credentialMode === "rotate"
              ? "旧的活动凭据会立即撤销"
              : "凭据加密保存，可在列表中再次查看和复制"
          }
        />
        <Form.Item
          label="到期时间（可选）"
          className={styles.credentialExpiryField}
        >
          <Input
            type="datetime-local"
            value={credentialExpiry}
            onChange={(event) => setCredentialExpiry(event.target.value)}
          />
        </Form.Item>
      </Modal>

      <Modal
        open={issuedCredential !== null}
        title="机器人上传凭据"
        footer={null}
        destroyOnHidden
        mask={{ closable: false }}
        onCancel={closeCredential}
      >
        {issuedCredential ? (
          <div className={styles.credentialReveal}>
            <Alert
              type="info"
              showIcon
              title="可随时再次查看"
              description="关闭后可从凭据列表重新查看和复制。"
            />
            <Input.TextArea
              value={issuedCredential.token}
              readOnly
              autoSize={{ minRows: 3, maxRows: 5 }}
              data-sensitive="credential"
              aria-label="机器人平台凭据"
            />
            <Flex justify="space-between" gap="small" wrap="wrap">
              <Button
                icon={
                  copied ? (
                    <Check size={16} aria-hidden="true" />
                  ) : (
                    <Copy size={16} aria-hidden="true" />
                  )
                }
                onClick={() => {
                  void copyText(issuedCredential.token).then(setCopied);
                }}
              >
                {copied ? "已复制" : "复制 Token"}
              </Button>
              <Button type="primary" onClick={closeCredential}>
                关闭
              </Button>
            </Flex>
          </div>
        ) : null}
      </Modal>

      <Modal
        open={
          deleteTarget !== null &&
          deleteTarget.scope.organizationId === scope.organizationId &&
          deleteTarget.scope.projectId === scope.projectId &&
          deleteTarget.scope.regionCode === scope.regionCode
        }
        title="移除上传身份"
        okText="仅移除上传身份"
        cancelText="取消"
        okButtonProps={{ danger: true, disabled: !canManage }}
        cancelButtonProps={{ disabled: deleteIdentity.isPending }}
        confirmLoading={deleteIdentity.isPending}
        closable={!deleteIdentity.isPending}
        keyboard={!deleteIdentity.isPending}
        maskClosable={!deleteIdentity.isPending}
        onCancel={() => setDeleteTarget(null)}
        onOk={() => {
          if (!deleteTarget || !canManage || deleteIdentity.isPending) return;
          deleteIdentity.mutate(
            {
              scope: deleteTarget.scope,
              identityId: deleteTarget.identity.ingest_identity_id,
            },
            {
              onSuccess: () => {
                setDeleteTarget(null);
                onDeletedIdentity();
              },
            },
          );
        }}
      >
        <p>
          确定移除“
          {deleteTarget?.identity.display_name ||
            deleteTarget?.identity.robot_id}
          ”的上传身份？
        </p>
        <Alert
          type="warning"
          showIcon
          title="删除后旧凭据永久失效，机器人将无法继续使用该身份上传。"
          description="这不会删除机器人实例。已上传的数据、采集任务和历史记录保留。要删除整台机器人，请使用详情右上角的“删除机器人”。"
        />
        {deleteIdentity.error ? (
          <Alert
            type="error"
            showIcon
            title="删除未完成"
            description={errorMessage(deleteIdentity.error)}
          />
        ) : null}
      </Modal>

      <Modal
        open={stateConfirmation}
        title={
          selectedIdentity?.state === "ENABLED"
            ? "确认停用身份"
            : "确认启用身份"
        }
        okText={selectedIdentity?.state === "ENABLED" ? "确认停用" : "确认启用"}
        okButtonProps={{ danger: selectedIdentity?.state === "ENABLED" }}
        confirmLoading={enableIdentity.isPending || disableIdentity.isPending}
        onCancel={() => setStateConfirmation(false)}
        onOk={() => {
          if (!selectedIdentity) return;
          const mutation =
            selectedIdentity.state === "ENABLED"
              ? disableIdentity
              : enableIdentity;
          mutation.mutate(
            { scope, identityId: selectedIdentity.ingest_identity_id },
            { onSuccess: () => setStateConfirmation(false) },
          );
        }}
      >
        <Alert
          type={selectedIdentity?.state === "ENABLED" ? "warning" : "info"}
          showIcon
          icon={
            selectedIdentity?.state === "ENABLED" ? (
              <CircleOff size={18} />
            ) : (
              <ShieldCheck size={18} />
            )
          }
          title={
            selectedIdentity?.state === "ENABLED"
              ? "停用后所有该机器人凭据立即拒绝新请求"
              : "启用后仍需有效凭据和有效采集任务才能上传"
          }
        />
      </Modal>

      <Modal
        open={deleteCredentialId !== null}
        title="删除上传凭据"
        okText="确认删除凭据"
        cancelText="取消"
        okButtonProps={{ danger: true, disabled: !canManage }}
        confirmLoading={deleteCredential.isPending}
        cancelButtonProps={{ disabled: deleteCredential.isPending }}
        closable={!deleteCredential.isPending}
        mask={{ closable: false }}
        onCancel={() => setDeleteCredentialId(null)}
        onOk={() => {
          if (
            !selectedIdentity ||
            !deleteCredentialId ||
            deleteCredential.isPending
          )
            return;
          deleteCredential.mutate(
            {
              scope,
              identityId: selectedIdentity.ingest_identity_id,
              credentialId: deleteCredentialId,
            },
            { onSuccess: () => setDeleteCredentialId(null) },
          );
        }}
      >
        <p>删除这份已失效凭据并从列表移除。历史上传记录会保留。</p>
        {deleteCredential.error ? (
          <Alert type="error" title={errorMessage(deleteCredential.error)} />
        ) : null}
      </Modal>

      <Modal
        open={revokeCredentialId !== null}
        title="撤销平台凭据"
        okText="确认撤销"
        okButtonProps={{ danger: true }}
        confirmLoading={revokeCredential.isPending}
        onCancel={() => setRevokeCredentialId(null)}
        onOk={() => {
          if (!selectedIdentity || !revokeCredentialId) return;
          revokeCredential.mutate(
            {
              scope,
              identityId: selectedIdentity.ingest_identity_id,
              credentialId: revokeCredentialId,
            },
            { onSuccess: () => setRevokeCredentialId(null) },
          );
        }}
      >
        <Alert
          type="warning"
          showIcon
          icon={<RotateCcw size={18} />}
          title="撤销立即生效且不可恢复"
          description="历史认证、上传与 Raw 归属事实不会被删除。"
        />
      </Modal>
    </>
  );
}
