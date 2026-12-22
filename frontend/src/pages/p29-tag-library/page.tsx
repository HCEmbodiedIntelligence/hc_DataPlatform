import { Alert, Button, Form, Input, Popconfirm, Select, Space, Table, Tabs, Tag } from "antd";
import { Pencil, RefreshCw, Search, Trash2 } from "lucide-react";
import { useMemo, useState } from "react";
import {
  type TagScheme,
  useCreateLibraryTag,
  useDeleteTagScheme,
  useLibraryTags,
  useSaveTagScheme,
  useTagSchemes,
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
  const canRead = rights.has("robot.read");
  const canManage = rights.has("tag.manage");
  const list = useLibraryTags(org, canRead);
  const schemes = useTagSchemes(org, canRead);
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
          "维护组织级标签并组合成标注方案，在采集方案中一键套用，无需逐个点选。",
        actions: (
          <Button
            icon={<RefreshCw aria-hidden="true" size={16} />}
            loading={list.isFetching || schemes.isFetching}
            onClick={() => {
              void list.refetch();
              void schemes.refetch();
            }}
          >
            刷新
          </Button>
        ),
      }}
    >
      <div style={{ maxWidth: 960 }}>
        <Tabs
          defaultActiveKey="tags"
          items={[
            {
              key: "tags",
              label: `标签列表（${list.data?.length ?? 0}）`,
              children: (
                <>
                  {canManage && (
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
                </>
              ),
            },
            {
              key: "schemes",
              label: `标注方案（${schemes.data?.length ?? 0}）`,
              children: (
                <TagSchemesPanel
                  org={org}
                  canManage={canManage}
                  availableTags={list.data ?? []}
                  schemes={schemes}
                />
              ),
            },
          ]}
        />
      </div>
    </StandardPageScaffold>
  );
}

function TagSchemesPanel({
  org,
  canManage,
  availableTags,
  schemes,
}: {
  org: string;
  canManage: boolean;
  availableTags: string[];
  schemes: ReturnType<typeof useTagSchemes>;
}) {
  const save = useSaveTagScheme(org);
  const remove = useDeleteTagScheme(org);
  const [schemeName, setSchemeName] = useState("");
  const [description, setDescription] = useState("");
  const [selectedTags, setSelectedTags] = useState<string[]>([]);
  const [instructions, setInstructions] = useState("");
  const [prompt, setPrompt] = useState("");
  const [editing, setEditing] = useState<string | null>(null);
  const [query, setQuery] = useState("");

  const trimmedName = schemeName.trim();
  const canSubmit = Boolean(trimmedName && selectedTags.length > 0 && !save.isPending);

  const resetForm = () => {
    setSchemeName("");
    setDescription("");
    setSelectedTags([]);
    setInstructions("");
    setPrompt("");
    setEditing(null);
  };

  const rows = useMemo(() => {
    const q = query.trim().toLocaleLowerCase("zh-CN");
    return (schemes.data ?? []).filter(
      (item) =>
        !q ||
        item.name.toLocaleLowerCase("zh-CN").includes(q) ||
        item.description.toLocaleLowerCase("zh-CN").includes(q) ||
        item.tags.some((t) => t.toLocaleLowerCase("zh-CN").includes(q)),
    );
  }, [schemes.data, query]);

  return (
    <Space orientation="vertical" size={16} style={{ width: "100%" }}>
      {canManage && (
        <Form
          layout="vertical"
          onFinish={() => {
            if (!canSubmit) return;
            save.mutate(
              {
                name: trimmedName,
                description: description.trim(),
                tags: selectedTags,
                instructions: instructions.trim(),
                prompt: prompt.trim(),
              },
              { onSuccess: resetForm },
            );
          }}
        >
          <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(220px, 1fr))", gap: 12 }}>
            <Form.Item label={editing ? `编辑方案：${editing}` : "方案名称"} required style={{ marginBottom: 8 }}>
              <Input
                aria-label="标注方案名称"
                placeholder="例如：抓取放置通用方案"
                maxLength={100}
                value={schemeName}
                disabled={save.isPending || editing !== null}
                onChange={(e) => {
                  setSchemeName(e.target.value);
                  save.reset();
                }}
              />
            </Form.Item>
            <Form.Item label="说明（可选）" style={{ marginBottom: 8 }}>
              <Input
                aria-label="标注方案说明"
                placeholder="简要说明适用任务"
                maxLength={300}
                value={description}
                disabled={save.isPending}
                onChange={(e) => {
                  setDescription(e.target.value);
                  save.reset();
                }}
              />
            </Form.Item>
          </div>
          <Form.Item label="包含标签" required style={{ marginBottom: 12 }}>
            <Select
              aria-label="方案包含标签"
              mode="multiple"
              placeholder={availableTags.length ? "从标签库选择多个标签" : "请先在「标签列表」中创建标签"}
              value={selectedTags}
              disabled={save.isPending || availableTags.length === 0}
              options={availableTags.map((tag) => ({ value: tag, label: tag }))}
              onChange={(values: string[]) => {
                setSelectedTags(values);
                save.reset();
              }}
            />
          </Form.Item>
          <Form.Item label="标注规范（可选，供模型标注直接引用）" style={{ marginBottom: 8 }}>
            <Input.TextArea
              aria-label="标注方案规范"
              placeholder="例如：请将动作划分为接近、抓取、上提、移动放物品、复位五个阶段..."
              maxLength={12000}
              rows={3}
              value={instructions}
              disabled={save.isPending}
              onChange={(e) => {
                setInstructions(e.target.value);
                save.reset();
              }}
            />
          </Form.Item>
          <Form.Item label="标注提示词（可选，供模型标注直接引用）" style={{ marginBottom: 12 }}>
            <Input.TextArea
              aria-label="标注方案提示词"
              placeholder="例如：按时间顺序找出各阶段转折帧，阶段末尾帧作为关键帧..."
              maxLength={12000}
              rows={3}
              value={prompt}
              disabled={save.isPending}
              onChange={(e) => {
                setPrompt(e.target.value);
                save.reset();
              }}
            />
          </Form.Item>
          <Space>
            <Button htmlType="submit" type="primary" loading={save.isPending} disabled={!canSubmit}>
              {editing ? "更新方案" : "保存方案"}
            </Button>
            {editing && (
              <Button disabled={save.isPending} onClick={resetForm}>
                取消编辑
              </Button>
            )}
          </Space>
        </Form>
      )}
      {save.error && <Alert type="error" title={captureError(save.error)} />}
      {save.isSuccess && (
        <Alert type="success" title={`标注方案「${save.data.name}」已保存`} />
      )}
      {remove.error && <Alert type="error" title={captureError(remove.error)} />}
      {schemes.error && (
        <Alert
          type="error"
          title={captureError(schemes.error)}
          action={<Button onClick={() => void schemes.refetch()}>重试</Button>}
        />
      )}
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 12, flexWrap: "wrap" }}>
        <Input
          allowClear
          aria-label="搜索标注方案"
          placeholder="搜索方案名称或包含的标签"
          prefix={<Search aria-hidden="true" size={14} />}
          style={{ maxWidth: 300 }}
          value={query}
          onChange={(e) => setQuery(e.target.value)}
        />
        <span style={{ color: "var(--hc-color-text-muted, #64748B)", fontSize: 13 }}>
          共 {rows.length} 个方案
        </span>
      </div>
      <Table<TagScheme>
        rowKey="name"
        loading={schemes.isFetching}
        dataSource={rows}
        pagination={{
          defaultPageSize: 10,
          showSizeChanger: true,
          showTotal: (total) => `共 ${total} 条`,
        }}
        columns={[
          {
            title: "方案名称",
            dataIndex: "name",
            width: 180,
            render: (value: string) => <span style={{ fontWeight: 500 }}>{value}</span>,
          },
          {
            title: "包含标签",
            dataIndex: "tags",
            render: (items: string[]) => (
              <Space wrap size={[4, 4]}>
                {items.map((tag) => (
                  <Tag key={tag}>{tag}</Tag>
                ))}
              </Space>
            ),
          },
          {
            title: "说明",
            dataIndex: "description",
            width: 180,
            render: (value: string) => value || <span style={{ color: "var(--hc-color-text-muted, #64748B)" }}>-</span>,
          },
          ...(canManage
            ? [
                {
                  title: "操作",
                  width: 140,
                  render: (_: unknown, record: TagScheme) => (
                    <Space size={4}>
                      <Button
                        size="small"
                        type="text"
                        icon={<Pencil aria-hidden="true" size={14} />}
                        onClick={() => {
                          setEditing(record.name);
                          setSchemeName(record.name);
                          setDescription(record.description);
                          setSelectedTags(record.tags);
                          setInstructions(record.instructions ?? "");
                          setPrompt(record.prompt ?? "");
                          save.reset();
                        }}
                      >
                        编辑
                      </Button>
                      <Popconfirm
                        title={`确定删除方案「${record.name}」吗？`}
                        description="不会影响已保存采集方案中的标签。"
                        okText="删除"
                        cancelText="取消"
                        onConfirm={() => {
                          remove.mutate(record.name, {
                            onSuccess: () => {
                              if (editing === record.name) resetForm();
                            },
                          });
                        }}
                      >
                        <Button
                          size="small"
                          type="text"
                          danger
                          loading={remove.isPending}
                          icon={<Trash2 aria-hidden="true" size={14} />}
                        >
                          删除
                        </Button>
                      </Popconfirm>
                    </Space>
                  ),
                },
              ]
            : []),
        ]}
        locale={{ emptyText: schemes.error ? "标注方案读取失败" : query ? "没有匹配的方案" : "暂无标注方案，可将常用标签组合成方案以便复用" }}
      />
    </Space>
  );
}
