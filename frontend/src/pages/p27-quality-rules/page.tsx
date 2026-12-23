import { Alert, Button, Input, Select, Space, Table, Tabs, Tag, Tooltip, Typography } from "antd";
import { ChevronDown, ChevronRight, RefreshCw } from "lucide-react";
import { useState } from "react";
import { useSearchParams } from "react-router-dom";
import { useQualityRules } from "../../features/capture-schemes/model/api";
import { captureError } from "../../features/capture-schemes/model/presentation";
import {
  parameterLabel,
  parameterScale,
  type Values,
} from "../../features/capture-schemes/components/quality/QualityParameters";
import { qualityFindingText } from "../../shared/lib/quality-presentation";
import { useCurrentOrganizationId } from "../../shared/scope/current-organization";
import { useOrganizationCapabilities } from "../../shared/auth/use-capabilities";
import { StandardPageScaffold } from "../../shared/ui";
import { inspectionDescriptions } from "./inspection-descriptions";
import { AddRuleDialog } from "./AddRuleDialog";
import { ModelQcSchemeManager } from "./ModelQcSchemeManager";

const categories = [
  "自定义规则",
  "质检引擎",
  "录制检查",
  "MCAP 原始文件",
] as const;
type Row = {
  name: string;
  code: string;
  category: (typeof categories)[number];
  description?: string;
  parameters?: Values;
};

function duplicateLimits(values: Values) {
  const risk = values.maximum_duplicate_timestamps_risk;
  const reject = values.maximum_duplicate_timestamps_reject;
  return `同一通道重复超过 ${risk} 次时提示。` +
    (typeof reject === "number" ? `超过 ${reject} 次时拒绝，优先按拒绝判定。` : "未设拒绝次数，仅凭重复次数不会拒绝。");
}

function ThresholdToggle({
  values,
  label,
}: {
  values: Values;
  label: string;
}) {
  const [open, setOpen] = useState(false);
  return (
    <div>
      <Button
        type="link"
        size="small"
        style={{ paddingInline: 0, height: "auto" }}
        icon={open ? <ChevronDown aria-hidden="true" size={14} /> : <ChevronRight aria-hidden="true" size={14} />}
        onClick={() => setOpen((v) => !v)}
      >
        {open ? "收起阈值" : label}
      </Button>
      {open ? (
        <div style={{ marginTop: 6 }}>
          <Thresholds values={values} />
        </div>
      ) : null}
    </div>
  );
}

function Thresholds({ values }: { values: Values }) {
  return (
    <div>
      {Object.entries(values).map(([key, raw]) => {
        const value =
          typeof raw === "number"
            ? (key.includes("ratio") || key.includes("drop_rate") || key.includes("area_threshold")) ? `${Number((raw * 100).toFixed(6))}%` : raw / parameterScale(key)
            : raw === null
              ? "不限制"
              : raw
                ? "启用"
                : "关闭";
        return (
          <div key={key}>
            {parameterLabel(key)}：{value}
          </div>
        );
      })}
    </div>
  );
}

export function Component() {
  const org = useCurrentOrganizationId();
  const [searchParams, setSearchParams] = useSearchParams();
  const activeTab =
    searchParams.get("tab") === "model-qc" ? "model-qc" : "rules";
  const handleTabChange = (nextKey: string) => {
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        if (nextKey === "model-qc") next.set("tab", "model-qc");
        else next.delete("tab");
        return next;
      },
      { replace: true },
    );
  };
  if (!org) {
    return <Alert type="info" title="请先选择组织" />;
  }
  return (
    <Tabs
      activeKey={activeTab}
      onChange={handleTabChange}
      style={{ paddingInline: 24, paddingTop: 12 }}
      items={[
        {
          key: "rules",
          label: "L1 质检规则库",
          children: <Library key={org} org={org} />,
        },
        {
          key: "model-qc",
          label: "模型质检方案",
          children: <ModelQcSchemeManager />,
        },
      ]}
    />
  );
}

function Library({ org }: { org: string }) {
  const rights = useOrganizationCapabilities(org);
  const list = useQualityRules(org, rights.has("robot.read"));
  const [adding, setAdding] = useState(false);
  const [query, setQuery] = useState("");
  const [category, setCategory] = useState<Row["category"]>();
  const [saved, setSaved] = useState("");
  const data = list.data;
  const rows: Row[] = data
    ? [
        ...data.custom_rules.map((rule) => ({
          name: rule.name,
          code: rule.code,
          category: categories[0],
          description: qualityFindingText(rule.code).description,
          parameters: rule.parameters,
        })),
        ...data.engine_rules.map((rule) => ({
          name: qualityFindingText(rule.code).title,
          code: rule.code,
          description: qualityFindingText(rule.code).description,
          category: categories[1],
          parameters: rule.defaults,
        })),
        ...Object.entries(data.recording_checks).map(([code, name]) => ({
          name,
          code,
          category: categories[2],
          description: inspectionDescriptions[code],
        })),
        ...Object.entries(data.verification_checks).map(([code, name]) => ({
          name,
          code,
          category: categories[3],
          description: inspectionDescriptions[code],
        })),
      ]
    : [];
  const term = query.trim().toLowerCase();
  const filtered = rows.filter(
    (row) =>
      (!category || row.category === category) &&
      [row.name, row.code, row.description ?? ""].some((v) =>
        v.toLowerCase().includes(term),
      ),
  );
  return (
    <StandardPageScaffold
      header={{
        title: "质检规则",
        breadcrumbs: [
          { key: "governance", label: "治理与资产" },
          { key: "rules", label: "质检规则" },
        ],
        description:
          "查看各阶段的检查项。自定义规则保存到当前组织，应用到采集方案并发布后生效。",
        actions: (
          <Space>
            <Button
              icon={<RefreshCw aria-hidden="true" size={16} />}
              loading={list.isFetching}
              disabled={!rights.has("robot.read")}
              onClick={() => void list.refetch()}
            >
              刷新
            </Button>
            {rights.has("quality.manage") && (
              <Button
                type="primary"
                disabled={!data}
                onClick={() => setAdding(true)}
              >
                新增质检规则
              </Button>
            )}
          </Space>
        ),
      }}
      filters={
        <Space wrap>
          <Input
            aria-label="搜索质检规则"
            placeholder="搜索规则名称或代码"
            allowClear
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
          <Select
            aria-label="规则来源"
            placeholder="全部来源"
            allowClear
            value={category}
            style={{ minWidth: 170 }}
            options={categories
              .filter((value) => value !== categories[3] || Object.keys(data?.verification_checks ?? {}).length > 0)
              .map((value) => ({ value, label: value }))}
            onChange={setCategory}
          />
        </Space>
      }
    >
      {saved && (
        <Alert type="success" showIcon title={`已保存规则「${saved}」`} />
      )}
      {list.error && (
        <Alert
          type="error"
          showIcon
          title={captureError(list.error)}
          action={
            <Button size="small" onClick={() => void list.refetch()}>
              重试
            </Button>
          }
        />
      )}
      <Table<Row>
        rowKey={(row) => JSON.stringify([row.category, row.code, row.name])}
        loading={list.isFetching}
        dataSource={filtered}
        scroll={{ x: 780 }}
        pagination={{
          defaultPageSize: 15,
          showSizeChanger: true,
          showTotal: (total) => `共 ${total} 条`,
        }}
        locale={{ emptyText: list.error ? "规则读取失败" : "没有匹配的规则" }}
        columns={[
          {
            title: "规则名称",
            dataIndex: "name",
            render: (name: string, row: Row) => (
              <Space orientation="vertical" size={2}>
                <Tooltip title={`检查代码：${row.code}`}>
                  <span style={{ fontWeight: 500 }}>{name}</span>
                </Tooltip>
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  {row.code}
                </Typography.Text>
              </Space>
            ),
          },
          {
            title: "来源",
            dataIndex: "category",
            width: 140,
            render: (value) => <Tag>{value}</Tag>,
          },
          {
            title: "规则参数",
            width: 240,
            render: (_, row) =>
              row.parameters && Object.keys(row.parameters).length ? (
                <ThresholdToggle
                  values={row.parameters}
                  label={row.category === categories[0] ? "查看阈值" : "查看默认阈值"}
                />
              ) : row.code === "QC_JOINT_OUT_OF_RANGE" ? (
                "按方案关节配置"
              ) : (
                "系统检查"
              ),
          },
        ]}
        expandable={{
          columnWidth: 48,
          expandIcon: ({ expanded, onExpand, record }) =>
            record.description ? (
              <Button
                type="text"
                size="small"
                aria-label={expanded ? `收起 ${record.name} 说明` : `展开 ${record.name} 说明`}
                aria-expanded={expanded}
                icon={
                  expanded ? (
                    <ChevronDown aria-hidden="true" size={15} />
                  ) : (
                    <ChevronRight aria-hidden="true" size={15} />
                  )
                }
                onClick={(e) => onExpand(record, e)}
              />
            ) : null,
          rowExpandable: (row) => !!row.description,
          expandedRowRender: (row) => (
            <div>
              <p>{row.description}</p>
              {row.parameters && Object.keys(row.parameters).length > 0 && (
                <div>
                  <strong>{row.category === categories[0] ? "此模板的阈值" : "默认阈值"}</strong>
                  {row.code === "QC_TIMESTAMP_DUPLICATE" ? (
                    <p>{duplicateLimits(row.parameters)}</p>
                  ) : <Thresholds values={row.parameters} />}
                </div>
              )}
            </div>
          ),
        }}
      />
      {adding && data && (
        <AddRuleDialog
          org={org}
          rules={data.engine_rules}
          onClose={() => setAdding(false)}
          onSaved={(name) => {
            setSaved(name);
            setAdding(false);
            setCategory(categories[0]);
            setQuery(name);
          }}
        />
      )}
    </StandardPageScaffold>
  );
}
