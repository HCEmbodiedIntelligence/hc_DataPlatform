import { useQuery } from "@tanstack/react-query";
import { Alert, Button, Card, Empty, Space, Tag } from "antd";
import { GitBranch } from "lucide-react";
import type { Scope } from "../../shared/scope/model";
import { loadTaskLineage, loadTaskLineages } from "./api";

export interface TaskLineagePanelProps {
  readonly scope: Scope;
  readonly focusTaskId: string | null;
  readonly onSelectTask: (taskId: string) => void;
}

export function TaskLineagePanel({
  scope,
  focusTaskId,
  onSelectTask,
}: Readonly<TaskLineagePanelProps>) {
  const graphQuery = useQuery({
    queryKey: ["trace-task-lineage", scope, focusTaskId],
    enabled: Boolean(focusTaskId),
    queryFn: ({ signal }) => loadTaskLineage(scope, focusTaskId!, signal),
  });
  const familiesQuery = useQuery({
    queryKey: ["trace-task-lineages", scope],
    enabled: !focusTaskId,
    queryFn: ({ signal }) => loadTaskLineages(scope, signal),
  });

  if (focusTaskId) {
    const graph = graphQuery.data;
    const byId = new Map((graph?.nodes ?? []).map((n) => [n.collection_task_id, n]));
    return (
      <Card
        size="small"
        title={
          <Space size={6}>
            <GitBranch size={15} aria-hidden="true" />
            <span>DAgger 任务补采谱系</span>
          </Space>
        }
        extra={
          <Button size="small" type="link" onClick={() => onSelectTask("")}>
            查看全部谱系
          </Button>
        }
      >
        {graphQuery.error ? (
          <Alert
            type="warning"
            showIcon
            title="任务谱系读取失败"
            description={graphQuery.error instanceof Error ? graphQuery.error.message : "请稍后重试"}
          />
        ) : graphQuery.isPending ? (
          <span>正在加载谱系…</span>
        ) : graph ? (
          <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
            {graph.nodes.map((node) => {
              const parent = node.parent_task_spec_id ? byId.get(node.parent_task_spec_id) : null;
              const fpMismatch =
                parent?.scene_fingerprint &&
                node.scene_fingerprint &&
                parent.scene_fingerprint !== node.scene_fingerprint;
              const isFocus = node.collection_task_id === graph.focus_task_id;
              return (
                <div
                  key={node.collection_task_id}
                  style={{
                    marginLeft: Math.min(node.depth, 6) * 20,
                    padding: "8px 12px",
                    borderRadius: 6,
                    border: isFocus
                      ? "1px solid var(--hc-color-primary, #1677ff)"
                      : "1px solid var(--hc-color-border, #e5e7eb)",
                    background: isFocus
                      ? "var(--hc-color-primary-bg, #e6f4ff)"
                      : "var(--hc-color-surface, #fff)",
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    gap: 8,
                    flexWrap: "wrap",
                  }}
                >
                  <Space size={6} wrap>
                    <code>#{node.task_code.replace(/^0+(?=\d)/u, "")}</code>
                    <Button
                      type="link"
                      size="small"
                      style={{ paddingInline: 0, fontWeight: isFocus ? 600 : 400 }}
                      onClick={() => onSelectTask(node.collection_task_id)}
                    >
                      {node.name}
                    </Button>
                    <Tag color={node.depth === 0 ? "blue" : "purple"} style={{ marginInlineEnd: 0 }}>
                      {node.depth === 0 ? "基线" : `DAgger R${node.depth}`}
                    </Tag>
                    <Tag style={{ marginInlineEnd: 0 }}>{node.episode_count} 条</Tag>
                    {node.scene_fingerprint ? (
                      <Tag
                        color={fpMismatch ? "error" : "default"}
                        style={{ marginInlineEnd: 0 }}
                        title={fpMismatch ? `与父任务指纹 (${parent?.scene_fingerprint}) 不一致` : node.scene_fingerprint}
                      >
                        {fpMismatch ? `指纹不一致: ${node.scene_fingerprint}` : node.scene_fingerprint}
                      </Tag>
                    ) : null}
                  </Space>
                  <Tag style={{ marginInlineEnd: 0 }}>{node.status}</Tag>
                </div>
              );
            })}
          </div>
        ) : null}
      </Card>
    );
  }

  return (
    <Card
      size="small"
      title={
        <Space size={6}>
          <GitBranch size={15} aria-hidden="true" />
          <span>DAgger 增量补采谱系</span>
        </Space>
      }
    >
      {familiesQuery.error ? (
        <Alert
          type="warning"
          showIcon
          title="谱系列表读取失败"
          description={familiesQuery.error instanceof Error ? familiesQuery.error.message : "请稍后重试"}
        />
      ) : familiesQuery.isPending ? (
        <span>正在加载谱系列表…</span>
      ) : familiesQuery.data?.length ? (
        <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
          {familiesQuery.data.map((fam) => (
            <div
              key={fam.root_task_id}
              style={{
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                gap: 8,
                padding: "6px 10px",
                borderRadius: 6,
                border: "1px solid var(--hc-color-border, #e5e7eb)",
                flexWrap: "wrap",
              }}
            >
              <Space size={6} wrap>
                <code>#{fam.root_task_code.replace(/^0+(?=\d)/u, "")}</code>
                <Button
                  type="link"
                  size="small"
                  style={{ paddingInline: 0 }}
                  onClick={() => onSelectTask(fam.root_task_id)}
                >
                  {fam.root_task_name}
                </Button>
                <Tag color="purple" style={{ marginInlineEnd: 0 }}>
                  {fam.total_tasks} 个任务 · 最大 R{fam.max_depth}
                </Tag>
                <Tag style={{ marginInlineEnd: 0 }}>{fam.total_episodes} 条 Episode</Tag>
                {fam.scene_fingerprint_mismatch ? (
                  <Tag color="error" style={{ marginInlineEnd: 0 }}>标定指纹不一致</Tag>
                ) : null}
              </Space>
            </div>
          ))}
        </div>
      ) : (
        <Empty
          image={Empty.PRESENTED_IMAGE_SIMPLE}
          description="暂无已关联父任务的 DAgger 增量补采谱系（在采集任务中设置「父任务」即可自动形成谱系）"
        />
      )}
    </Card>
  );
}
