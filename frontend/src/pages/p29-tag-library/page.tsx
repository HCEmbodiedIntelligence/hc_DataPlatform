import { Alert, Button, Form, Input, Space, Table, Tag } from "antd";
import { RefreshCw, Search } from "lucide-react";
import { useMemo, useState } from "react";
import {
  useCreateLibraryTag,
  useLibraryTags,
} from "../../features/capture-schemes/model/api";
import { captureError } from "../../features/capture-schemes/model/presentation";
import { useOrganizationCapabilities } from "../../shared/auth/use-capabilities";
import { useCurrentOrganizationId } from "../../shared/scope/current-organization";
import { StandardPageScaffold } from "../../shared/ui";

export function Component() {
  const org = useCurrentOrganizationId();
  return org ? (
    <Library key={org} org={org} />
  ) : (
    <Alert type="info" title="请先选择组织" />
  );
}

function Library({ org }: { org: string }) {
  const rights = useOrganizationCapabilities(org);
  const list = useLibraryTags(org, rights.has("robot.read"));
  const create = useCreateLibraryTag(org);
  const [name, setName] = useState("");
  const [query, setQuery] = useState("");
  const trimmed = name.trim();
  const duplicate = Boolean(trimmed && list.data?.includes(trimmed));
  const rows = useMemo(() => {
    const q = query.trim().toLocaleLowerCase("zh-CN");
    return (list.data ?? [])
      .filter((tagName) => !q || tagName.toLocaleLowerCase("zh-CN").includes(q))
      .map((tagName) => ({ name: tagName }));
  }, [list.data, query]);

  return (
    <StandardPageScaffold
      header={{
        title: "标签库",
        breadcrumbs: [
          { key: "governance", label: "治理与资产" },
          { key: "tags", label: "标签库" },
        ],
        description:
          "在采集方案中选用这里的标签，供标注员标记任务中的数据片段。",
        actions: (
          <Button
            icon={<RefreshCw aria-hidden="true" size={16} />}
            loading={list.isFetching}
            onClick={() => void list.refetch()}
          >
            刷新
          </Button>
        ),
      }}
    >
      <div style={{ maxWidth: 960 }}>
        {rights.has("tag.manage") && (
          <Form
            layout="inline"
            style={{ gap: 8, alignItems: "flex-start", flexWrap: "wrap" }}
            onFinish={() => {
              if (trimmed && !duplicate && !create.isPending) {
                create.mutate(trimmed, { onSuccess: () => setName("") });
              }
            }}
          >
            <Form.Item
              label="标签名称"
              htmlFor="library-tag-name"
              validateStatus={duplicate ? "warning" : undefined}
              help={duplicate ? "该标签名称已存在，请更换名称" : "输入标签名称后即可创建，用于采集方案和标注筛选"}
            >
              <Input
                id="library-tag-name"
                placeholder="请输入标签名称，例如：抓取成功"
                maxLength={100}
                style={{ width: 280 }}
                value={name}
                disabled={create.isPending}
                onChange={(e) => {
                  setName(e.target.value);
                  create.reset();
                }}
              />
            </Form.Item>
            <Form.Item>
              <Button
                htmlType="submit"
                type="primary"
                loading={create.isPending}
                disabled={!trimmed || duplicate}
              >
                创建标签
              </Button>
            </Form.Item>
          </Form>
        )}
        <Space orientation="vertical" size={12} style={{ width: "100%", marginTop: 16 }}>
          {create.error && (
            <Alert type="error" title={captureError(create.error)} />
          )}
          {create.isSuccess && (
            <Alert type="success" title={`标签「${create.data.name}」已保存`} />
          )}
          {list.error && (
            <Alert
              type="error"
              title={captureError(list.error)}
              action={<Button onClick={() => void list.refetch()}>重试</Button>}
            />
          )}
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 12, flexWrap: "wrap" }}>
            <Input
              allowClear
              aria-label="搜索标签"
              placeholder="搜索已有标签名称"
              prefix={<Search aria-hidden="true" size={14} />}
              style={{ maxWidth: 300 }}
              value={query}
              onChange={(e) => setQuery(e.target.value)}
            />
            <span style={{ color: "var(--hc-color-text-muted, #64748B)", fontSize: 13 }}>
              共 {rows.length} 个标签
            </span>
          </div>
          <Table
            rowKey="name"
            loading={list.isFetching}
            dataSource={rows}
            pagination={{
              defaultPageSize: 15,
              showSizeChanger: true,
              showTotal: (total) => `共 ${total} 条`,
            }}
            columns={[
              {
                title: "标签名称",
                dataIndex: "name",
                render: (value: string) => <span style={{ fontWeight: 500 }}>{value}</span>,
              },
              {
                title: "用途",
                width: 240,
                render: () => <span style={{ color: "var(--hc-color-text-muted, #64748B)" }}>采集方案 / 片段标注</span>,
              },
              {
                title: "状态",
                width: 120,
                render: () => <Tag color="success">可用</Tag>,
              },
            ]}
            locale={{ emptyText: list.error ? "标签读取失败" : query ? "没有匹配的标签" : "标签库为空" }}
          />
        </Space>
      </div>
    </StandardPageScaffold>
  );
}
