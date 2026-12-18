import { Alert, Button, Checkbox, Collapse, Form, InputNumber, Select, Space, Typography } from "antd";
import { RefreshCw } from "lucide-react";
import { isDomainError } from "../../../shared/api/domain-error";
import { captureError } from "../../../features/capture-schemes/model/presentation";
import styles from "../styles.module.css";
import { errorTitle } from "./collection-task-drawer-helpers";

export function CollectionTaskGovernanceSection() {
  return (
            <Collapse
              size="small"
              style={{ marginBottom: 16 }}
              items={[
                {
                  key: "governance",
                  label: "采集防抖与分级抽检（选填）",
                  children: (
                    <div>
                      <Form.Item name="enableGovernance" valuePropName="checked">
                        <Checkbox>启用场景多样性检查与分级抽检配置</Checkbox>
                      </Form.Item>
                      <Form.Item noStyle shouldUpdate={(prev, next) => prev.enableGovernance !== next.enableGovernance}>
                        {({ getFieldValue }) =>
                          getFieldValue("enableGovernance") ? (
                            <Space direction="vertical" size={8} style={{ width: "100%" }}>
                              <Form.Item label="当前验收阶段" name="acceptanceStage">
                                <Select
                                  options={[
                                    { label: "试采全检（100% 人工全检 · T+1 反馈）", value: "PILOT_FULL" },
                                    { label: "正式抽检（机检时长 × 抽检通过率结算）", value: "PRODUCTION_SAMPLING" },
                                  ]}
                                />
                              </Form.Item>
                              <Space wrap size={12}>
                                <Form.Item label="抽检比例（%）" name="samplingRatioPercent">
                                  <InputNumber min={1} max={100} precision={1} suffix="%" />
                                </Form.Item>
                                <Form.Item label="最小抽检样本数" name="minSampleCount">
                                  <InputNumber min={1} max={10000} precision={0} suffix="条" />
                                </Form.Item>
                                <Form.Item label="回退全检合格率阈值（%）" name="rollbackThresholdPercent">
                                  <InputNumber min={0} max={100} precision={1} suffix="%" />
                                </Form.Item>
                              </Space>
                              <Space wrap size={12}>
                                <Form.Item label="试采反馈周期（天）" name="pilotSlaDays">
                                  <InputNumber min={1} max={90} precision={0} suffix="天" />
                                </Form.Item>
                                <Form.Item label="正式反馈周期（天）" name="productionSlaDays">
                                  <InputNumber min={1} max={90} precision={0} suffix="天" />
                                </Form.Item>
                                <Form.Item label="同类场地数量上限" name="maxVenuesPerSupplierType">
                                  <InputNumber min={1} max={1000} precision={0} suffix="个" />
                                </Form.Item>
                                <Form.Item label="场景变动步长" name="variationBatchSize">
                                  <InputNumber min={1} max={1000} precision={0} suffix="条" />
                                </Form.Item>
                              </Space>
                              <Form.Item name="disallowPseudoVariation" valuePropName="checked">
                                <Checkbox>禁止仅换桌布/背景板/固定道具桌摆拍</Checkbox>
                              </Form.Item>
                              <Form.Item name="disallowConnectedPhone" valuePropName="checked">
                                <Checkbox>禁止外接设备手机入镜</Checkbox>
                              </Form.Item>
                            </Space>
                          ) : null
                        }
                      </Form.Item>
                    </div>
                  ),
                },
              ]}
            />
  );
}

export function CollectionTaskDrawerErrorAlert({
  error,
  conflict,
  onReload,
}: {
  error: unknown;
  conflict: boolean;
  onReload?: () => void;
}) {
  if (!error) return null;
  return (
    <Alert
      className={styles.formError}
      role="alert"
      showIcon
      title={errorTitle(error)}
      description={
        <Space orientation="vertical" size={4}>
          <span>{captureError(error)}</span>
          {isDomainError(error) && error.fieldErrors.length > 0 ? (
            <ul className={styles.fieldErrorList}>
              {error.fieldErrors.map((fieldError) => (
                <li key={`${fieldError.path}:${fieldError.code}`}>
                  {fieldError.message}
                </li>
              ))}
            </ul>
          ) : null}
          {isDomainError(error) && error.requestId ? (
            <Typography.Text code translate="no">
              请求 ID：{error.requestId}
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
                : "请先核对字段、作用域或资源版本。"}
            </span>
          ) : null}
          {conflict && onReload ? (
            <Button
              icon={<RefreshCw aria-hidden="true" size={15} />}
              size="small"
              onClick={onReload}
            >
              重新加载最新任务
            </Button>
          ) : null}
        </Space>
      }
      type="error"
    />
  );
}
