import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Button,
  Form,
  Input,
  InputNumber,
  Modal,
  Popconfirm,
  Space,
  Table,
  Tag,
  Typography,
} from "antd";
import type { ColumnsType } from "antd/es/table";
import { Play, Plus, RefreshCw } from "lucide-react";
import { useState } from "react";
import { Link } from "react-router-dom";
import {
  deleteModelQcScheme,
  getModelQcStatus,
  listModelQcSchemes,
  saveModelQcScheme,
  type ModelQcScheme,
  type ModelQcScope,
} from "../../features/quality/model-qc-api";
import { useShellStore } from "../../shared/scope/shell-store";

const EMPTY_SCHEME: ModelQcScheme = {
  name: "",
  revision: 0,
  model_name: null,
  instructions:
    "基于已入库 Episode 执行模型语义质检，重点识别任务成功与失败恢复（A-Recovery）回合。",
  prompt: "",
  enable_l1: false,
  enable_l2: false,
  enable_l3: true,
  thresholds: {
    sample_fps: 1.5,
    min_sample_frames: 12,
    max_sample_frames: 24,
    review_confidence_low: 0.4,
    review_confidence_high: 0.7,
    progress_end_threshold: 0.85,
    progress_recovery_drop: 0.2,
    recovery_ratio_warn_threshold: 0.15,
  },
};

export function ModelQcSchemeManager() {
  const queryClient = useQueryClient();
  const shellScope = useShellStore((s) => s.scope);
  const scopeKey = useShellStore((s) => s.scopeKey);

  const scope: ModelQcScope | null =
    shellScope?.organizationId && shellScope?.projectId && shellScope?.regionCode
      ? {
          organizationId: shellScope.organizationId,
          projectId: shellScope.projectId,
          regionCode: shellScope.regionCode,
        }
      : null;

  const [editing, setEditing] = useState<ModelQcScheme | null>(null);
  const [formState, setFormState] = useState<ModelQcScheme>(EMPTY_SCHEME);

  const statusQuery = useQuery({
    queryKey: ["model-qc-status", scopeKey],
    queryFn: ({ signal }) => getModelQcStatus(scope!, signal),
    enabled: scope !== null,
    staleTime: 30_000,
  });

  const schemesQuery = useQuery({
    queryKey: ["model-qc-schemes", scopeKey],
    queryFn: ({ signal }) => listModelQcSchemes(scope!, signal),
    enabled: scope !== null,
    staleTime: 15_000,
  });

  const saveMutation = useMutation({
    mutationFn: (scheme: ModelQcScheme) =>
      saveModelQcScheme(scope!, {
        ...scheme,
        enable_l1: false,
        enable_l2: false,
        enable_l3: true,
      }),
    onSuccess: () => {
      setEditing(null);
      void queryClient.invalidateQueries({ queryKey: ["model-qc-schemes", scopeKey] });
    },
  });

  const deleteMutation = useMutation({
    mutationFn: (name: string) => deleteModelQcScheme(scope!, name),
    onSuccess: () =>
      void queryClient.invalidateQueries({ queryKey: ["model-qc-schemes", scopeKey] }),
  });

  if (!scope) {
    return (
      <Alert
        type="info"
        showIcon
        title="请先在顶部选择组织、项目和 Region 后管理模型质检方案"
      />
    );
  }

  const openCreate = () => {
    setFormState({ ...EMPTY_SCHEME, thresholds: { ...EMPTY_SCHEME.thresholds } });
    setEditing({ ...EMPTY_SCHEME });
  };

  const openEdit = (scheme: ModelQcScheme) => {
    setFormState({
      ...scheme,
      // Editing the built-in preset creates a persisted project scheme (revision 0).
      revision: scheme.is_default ? 0 : scheme.revision,
      enable_l1: false,
      enable_l2: false,
      enable_l3: true,
      thresholds: {
        ...EMPTY_SCHEME.thresholds,
        ...scheme.thresholds,
      },
    });
    setEditing(scheme);
  };

  const updateThreshold = (key: string, val: number | null) => {
    if (typeof val !== "number" || !Number.isFinite(val)) return;
    setFormState((prev) => ({
      ...prev,
      thresholds: { ...prev.thresholds, [key]: val },
    }));
  };

  const columns: ColumnsType<ModelQcScheme> = [
    {
      title: "方案名称",
      dataIndex: "name",
      width: 260,
      render: (name: string, row) => (
        <Space wrap size={[6, 4]}>
          <strong>{name}</strong>
          {row.is_default ? <Tag color="blue">内置预设</Tag> : null}
        </Space>
      ),
    },
    {
      title: "质检模型",
      dataIndex: "model_name",
      width: 180,
      render: (val: string | null) =>
        val ? (
          <Tag color="geekblue">{val}</Tag>
        ) : (
          <Typography.Text type="secondary">
            默认（{statusQuery.data?.model_name ?? "项目已配置模型"}）
          </Typography.Text>
        ),
    },
    {
      title: "抽帧与预警",
      key: "sampling",
      width: 230,
      render: (_, row) => {
        const fps = row.thresholds.sample_fps ?? 1.5;
        const minF = row.thresholds.min_sample_frames ?? 12;
        const maxF = row.thresholds.max_sample_frames ?? 24;
        const warnPct = Math.round((row.thresholds.recovery_ratio_warn_threshold ?? 0.15) * 100);
        return (
          <Typography.Text type="secondary">
            {fps} FPS · {minF}-{maxF} 帧 · 恢复占比预警 &lt;{warnPct}%
          </Typography.Text>
        );
      },
    },
    {
      title: "提示词 / 说明",
      key: "summary",
      ellipsis: true,
      render: (_, row) => (
        <Typography.Text type="secondary">
          {row.prompt || row.instructions || "自动继承采集任务指令"}
        </Typography.Text>
      ),
    },
    {
      title: "操作",
      key: "actions",
      width: 140,
      render: (_, row) => (
        <Space size={8}>
          <Button type="link" size="small" onClick={() => openEdit(row)}>
            编辑
          </Button>
          {!row.is_default ? (
            <Popconfirm
              title={`确定删除方案「${row.name}」吗？`}
              okText="删除"
              cancelText="取消"
              onConfirm={() => deleteMutation.mutate(row.name)}
            >
              <Button type="link" size="small" danger>
                删除
              </Button>
            </Popconfirm>
          ) : null}
        </Space>
      ),
    },
  ];

  return (
    <Space orientation="vertical" size={14} style={{ width: "100%", paddingBlock: 8 }}>
      <Alert
        type="info"
        showIcon
        title="配置可复用的模型质检方案（类似模型标注方案）"
        description={
          statusQuery.data?.model_configured
            ? `当前项目默认模型服务：${statusQuery.data.model_name}。方案内留空“质检模型”将自动复用此配置；如需切换其他模型可直接填写模型名。帧级静止段裁剪请在「数据裁剪」页独立操作。`
            : "当前项目尚未配置 VLM 模型服务，请先在模型标注/平台设置中配置 HTTPS 模型服务后再运行模型语义质检。"
        }
        action={
          <Link to="/model-qc">
            <Button type="primary" icon={<Play aria-hidden="true" size={14} />}>
              前往模型质检
            </Button>
          </Link>
        }
      />

      <Space>
        <Button
          type="primary"
          icon={<Plus aria-hidden="true" size={14} />}
          onClick={openCreate}
        >
          新建模型质检方案
        </Button>
        <Button
          icon={<RefreshCw aria-hidden="true" size={14} />}
          onClick={() => {
            void schemesQuery.refetch();
            void statusQuery.refetch();
          }}
        >
          刷新
        </Button>
      </Space>

      {schemesQuery.isError ? (
        <Alert
          type="error"
          showIcon
          title="加载模型质检方案失败"
          description={
            schemesQuery.error instanceof Error
              ? schemesQuery.error.message
              : "请稍后重试"
          }
        />
      ) : null}

      <Table<ModelQcScheme>
        rowKey="name"
        loading={schemesQuery.isLoading}
        dataSource={[...(schemesQuery.data ?? [])]}
        columns={columns}
        pagination={false}
        size="middle"
      />

      <Modal
        open={editing !== null}
        title={editing?.name && !editing.is_default ? "编辑模型质检方案" : "新建模型质检方案"}
        width={640}
        okText="保存方案"
        cancelText="取消"
        confirmLoading={saveMutation.isPending}
        onCancel={() => setEditing(null)}
        onOk={() => {
          if (!formState.name.trim()) return;
          saveMutation.mutate(formState);
        }}
      >
        {saveMutation.isError ? (
          <Alert
            type="error"
            showIcon
            style={{ marginBottom: 12 }}
            title={
              saveMutation.error instanceof Error
                ? saveMutation.error.message
                : "保存失败"
            }
          />
        ) : null}
        <Form layout="vertical">
          <Form.Item label="方案名称" required>
            <Input
              value={formState.name}
              placeholder="例如：通用模型语义质检方案"
              onChange={(e) => setFormState((p) => ({ ...p, name: e.target.value }))}
            />
          </Form.Item>
          <Form.Item label="质检模型（留空自动使用项目默认模型）">
            <Input
              value={formState.model_name ?? ""}
              placeholder={statusQuery.data?.model_name ?? "例如：gpt-4o / qwen-vl-max"}
              onChange={(e) =>
                setFormState((p) => ({
                  ...p,
                  model_name: e.target.value.trim() ? e.target.value : null,
                }))
              }
            />
          </Form.Item>
          <Form.Item label="质检说明（补充规则与防误杀提示）">
            <Input.TextArea
              rows={2}
              value={formState.instructions}
              onChange={(e) => setFormState((p) => ({ ...p, instructions: e.target.value }))}
            />
          </Form.Item>
          <Form.Item label="模型提示词（留空自动读取所属采集任务的 ZH/EN 指令）">
            <Input.TextArea
              rows={3}
              placeholder="留空将自动读取所属采集任务的模型指令（ZH/EN）与采集/质检判据"
              value={formState.prompt}
              onChange={(e) => setFormState((p) => ({ ...p, prompt: e.target.value }))}
            />
          </Form.Item>
          <Form.Item label="语义质检参数">
            <Space wrap size={12}>
              <span>
                抽帧 FPS:{" "}
                <InputNumber
                  min={0.5}
                  max={5}
                  step={0.5}
                  value={formState.thresholds.sample_fps ?? 1.5}
                  onChange={(v) => updateThreshold("sample_fps", v)}
                />
              </span>
              <span>
                最少抽帧:{" "}
                <InputNumber
                  min={2}
                  max={24}
                  value={formState.thresholds.min_sample_frames ?? 12}
                  onChange={(v) => updateThreshold("min_sample_frames", v)}
                />
              </span>
              <span>
                最多抽帧:{" "}
                <InputNumber
                  min={4}
                  max={48}
                  value={formState.thresholds.max_sample_frames ?? 24}
                  onChange={(v) => updateThreshold("max_sample_frames", v)}
                />
              </span>
              <span>
                复核置信度下限:{" "}
                <InputNumber
                  min={0}
                  max={1}
                  step={0.05}
                  value={formState.thresholds.review_confidence_low ?? 0.4}
                  onChange={(v) => updateThreshold("review_confidence_low", v)}
                />
              </span>
              <span>
                复核置信度上限:{" "}
                <InputNumber
                  min={0}
                  max={1}
                  step={0.05}
                  value={formState.thresholds.review_confidence_high ?? 0.7}
                  onChange={(v) => updateThreshold("review_confidence_high", v)}
                />
              </span>
              <span>
                A-Recovery 预警阈值:{" "}
                <InputNumber
                  min={0}
                  max={1}
                  step={0.05}
                  value={formState.thresholds.recovery_ratio_warn_threshold ?? 0.15}
                  onChange={(v) => updateThreshold("recovery_ratio_warn_threshold", v)}
                />
              </span>
            </Space>
          </Form.Item>
        </Form>
      </Modal>
    </Space>
  );
}
