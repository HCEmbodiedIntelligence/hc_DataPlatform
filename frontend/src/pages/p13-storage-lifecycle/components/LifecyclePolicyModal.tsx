import { Alert, Button, Form, Input, InputNumber, Modal, Select, Space } from "antd";
import type { FormInstance } from "antd";
import { cachePolicies, isCacheAction } from "../cache-policies";
import {
  actionOptions,
  categoryOptions,
  formRoleOptions,
  type LifecyclePolicy,
  type LifecyclePolicyAction,
  type PolicyFormValues,
} from "../lifecycle-labels";
import styles from "../styles.module.css";

export interface LifecyclePolicyModalProps {
  readonly editing: LifecyclePolicy | "create" | null;
  readonly form: FormInstance<PolicyFormValues>;
  readonly selectedAction: LifecyclePolicyAction | undefined;
  readonly pending: boolean;
  readonly onCancel: () => void;
  readonly onFinish: (values: PolicyFormValues) => void;
}

export function LifecyclePolicyModal({
  editing,
  form,
  selectedAction,
  pending,
  onCancel,
  onFinish,
}: LifecyclePolicyModalProps) {
  return (
      <Modal
        open={editing !== null}
        title={editing === "create" ? "新建生命周期策略" : "编辑生命周期策略"}
        footer={null}
        destroyOnHidden
        onCancel={onCancel}
      >
        <Form
          form={form}
          layout="vertical"
          onFinish={onFinish}
          requiredMark="optional"
        >
          <Form.Item
            name="name"
            label="策略名称"
            rules={[
              { required: true, message: "请输入策略名称" },
              { max: 256 },
            ]}
          >
            <Input autoComplete="off" name="lifecycle-policy-name" />
          </Form.Item>
          <div className={styles.formGrid}>
            <Form.Item
              name="business_category"
              label={isCacheAction(selectedAction) ? "适用范围" : "业务容量分类"}
              rules={[{ required: true }]}
            >
              <Select options={isCacheAction(selectedAction) ? [{ value: "PENDING_ANNOTATION", label: "当前项目的对应数据（不按标注状态区分）" }] : categoryOptions} disabled={isCacheAction(selectedAction)} />
            </Form.Item>
            <Form.Item
              name="action"
              label="策略动作"
              rules={[{ required: true }]}
            >
              <Select
                options={actionOptions}
                onChange={(value: LifecyclePolicyAction) => {
                  if (isCacheAction(value)) {
                    form.setFieldsValue({ business_category: "PENDING_ANNOTATION", minimum_age_days: cachePolicies[value].days });
                  }
                  if ((value === "CLEAN_REBUILDABLE_CACHE" || isCacheAction(value)))
                    form.setFieldValue("object_role", "REBUILDABLE_DERIVATIVE");
                }}
              />
            </Form.Item>
            <Form.Item
              name="object_role"
              label="对象角色"
              rules={[{ required: true }]}
            >
              <Select
                options={formRoleOptions.map((option) => ({
                  ...option,
                  disabled:
                    (selectedAction === "CLEAN_REBUILDABLE_CACHE" || isCacheAction(selectedAction)) &&
                    option.value !== "REBUILDABLE_DERIVATIVE",
                }))}
              />
            </Form.Item>
            <Form.Item
              name="minimum_age_days"
              label={isCacheAction(selectedAction) ? `${cachePolicies[selectedAction].clock}保留天数` : "最小年龄（天）"}
              extra={isCacheAction(selectedAction) ? `${cachePolicies[selectedAction].detail} 多个同类策略启用时采用最长保留期；全部暂停后停止自动回收。` : undefined}
              rules={[{ required: true }]}
            >
              <InputNumber
                min={isCacheAction(selectedAction) && selectedAction !== "CLEAN_INVENTORY_DETAILS" && selectedAction !== "CLEAN_SUPERSEDED_MCAP_BATCHES" ? 1 : 0}
                max={36_500}
                precision={0}
                className={styles.fullWidth}
              />
            </Form.Item>
            <Form.Item
              name="priority"
              label="优先级"
              rules={[{ required: true }]}
            >
              <InputNumber
                min={0}
                max={10_000}
                precision={0}
                className={styles.fullWidth}
              />
            </Form.Item>
          </div>
          {selectedAction === "CLEAN_REBUILDABLE_CACHE" ? (
            <Alert
              className={styles.formAlert}
              type="warning"
              showIcon
              title="仅可清理已验证可重建的缓存对象"
            />
          ) : null}
          <Space className={styles.formActions}>
            <Button onClick={onCancel}>取消</Button>
            <Button
              type="primary"
              htmlType="submit"
              loading={pending}
            >
              保存策略
            </Button>
          </Space>
        </Form>
      </Modal>
  );
}
