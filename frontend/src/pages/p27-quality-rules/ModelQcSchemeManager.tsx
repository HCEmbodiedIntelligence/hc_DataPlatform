import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Button,
  Checkbox,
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
    "L1 确定性信号硬过滤 → L2 通用帧级自动裁剪 → L3 模型语义质检（保护 A-Recovery 失败恢复回合）。",
  prompt:
    "X1L 翻包任务：双臂从头部视野外进入，抓取并翻转目标包体后稳定放置完成。若途中发生抓偏/滑落但随后人工接管重抓并最终成功，必须标记 task_success=true 且 has_recovery=true。",
  enable_l1: true,
  enable_l2: true,
  enable_l3: true,
  thresholds: {
    threshold_rad: 0.02,
    head_buffer_frames: 5,
    tail_buffer_frames: 10,
    mid_stall_seconds: 3.0,
    joint_jump_rad: 0.3,
    tracking_error_rad: 0.5,
    start_pose_outlier_rad: 0.25,
    sample_fps: 1.5,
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
    mutationFn: (scheme: ModelQcScheme) => saveModelQcScheme(scope!, scheme),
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
      thresholds: { ...scheme.thresholds },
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
      width: 220,
      render: (name: string, row) => (
        <Space>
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
      title: "启用层级",
      key: "layers",
      width: 180,
      render: (_, row) => (
        <Space size={[4, 4]} wrap>
          {row.enable_l1 ? <Tag color="success">L1</Tag> : null}
          {row.enable_l2 ? <Tag color="processing">L2</Tag> : null}
          {row.enable_l3 ? <Tag color="gold">L3</Tag> : null}
        </Space>
      ),
    },
    {
      title: "提示词摘要",
      dataIndex: "prompt",
      ellipsis: true,
    },
    {
      title: "操作",
      key: "actions",
      width: 160,
      render: (_, row) => (
        <Space>
          <Button type="link" size="small" onClick={() => openEdit(row)}>
            编辑
          </Button>
          {!row.is_default ? (
            <Popconfirm
              title={`确认删除方案「${row.name}」？`}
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
    <Space direction="vertical" size={14} style={{ width: "100%", paddingBlock: 8 }}>
      <Alert
        type="info"
        showIcon
        title="配置可复用的模型质检方案（类似模型标注方案）"
        description={
          statusQuery.data?.model_configured
            ? `当前项目默认模型服务：${statusQuery.data.model_name}。方案内留空“质检模型”将自动复用此配置；如需切换其他模型可直接填写模型名。`
            : "当前项目尚未配置 VLM 模型服务，请先在模型标注/平台设置中配置 HTTPS 模型服务后再运行 L3 模型语义质检。"
        }
        action={
          <Link to="/recordings?stage=CLEANUP">
            <Button type="primary" icon={<Play aria-hidden="true" size={14} />}>
              前往录制切片运行清理任务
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
          loading={schemesQuery.isFetching}
          onClick={() => void schemesQuery.refetch()}
        >
          刷新
        </Button>
      </Space>

      {saveMutation.error || deleteMutation.error ? (
        <Alert
          type="error"
          showIcon
          title="操作失败"
          description={
            (saveMutation.error ?? deleteMutation.error) instanceof Error
              ? (saveMutation.error ?? deleteMutation.error)!.message
              : "请稍后重试。"
          }
        />
      ) : null}

      <Table<ModelQcScheme>
        rowKey="name"
        size="middle"
        loading={schemesQuery.isPending}
        columns={columns}
        dataSource={[...(schemesQuery.data ?? [])]}
        pagination={false}
      />

      <Modal
        open={editing !== null}
        title={editing?.revision === 0 || editing?.is_default ? "新建 / 保存模型质检方案" : `编辑方案：${editing?.name}`}
        width={680}
        destroyOnHidden
        onCancel={() => setEditing(null)}
        onOk={() => saveMutation.mutate(formState)}
        confirmLoading={saveMutation.isPending}
        okButtonProps={{ disabled: !formState.name.trim() }}
        okText="保存方案"
        cancelText="取消"
      >
        <Form layout="vertical">
          <Form.Item label="方案名称" required>
            <Input
              value={formState.name}
              disabled={editing !== null && !editing.is_default && editing.revision > 0}
              placeholder="例如：X1L 翻包三层清洗方案"
              onChange={(e) => setFormState((p) => ({ ...p, name: e.target.value }))}
            />
          </Form.Item>
          <Form.Item label="质检模型（留空默认复用项目已配置的模型服务）">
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
          <Form.Item label="默认启用层级">
            <Space size={16}>
              <Checkbox
                checked={formState.enable_l1}
                onChange={(e) => setFormState((p) => ({ ...p, enable_l1: e.target.checked }))}
              >
                L1 确定性信号质检
              </Checkbox>
              <Checkbox
                checked={formState.enable_l2}
                onChange={(e) => setFormState((p) => ({ ...p, enable_l2: e.target.checked }))}
              >
                L2 通用帧级自动裁剪
              </Checkbox>
              <Checkbox
                checked={formState.enable_l3}
                onChange={(e) => setFormState((p) => ({ ...p, enable_l3: e.target.checked }))}
              >
                L3 模型语义质检
              </Checkbox>
            </Space>
          </Form.Item>
          <Form.Item label="质检说明（补充规则与防误杀提示）">
            <Input.TextArea
              rows={2}
              value={formState.instructions}
              onChange={(e) => setFormState((p) => ({ ...p, instructions: e.target.value }))}
            />
          </Form.Item>
          <Form.Item label="模型提示词（用于判定 task_success 与 has_recovery）">
            <Input.TextArea
              rows={3}
              value={formState.prompt}
              onChange={(e) => setFormState((p) => ({ ...p, prompt: e.target.value }))}
            />
          </Form.Item>
          <Form.Item label="核心阈值参数">
            <Space wrap size={12}>
              <span>
                位移阈值(rad):{" "}
                <InputNumber
                  min={0.005}
                  max={1}
                  step={0.005}
                  value={formState.thresholds.threshold_rad ?? 0.02}
                  onChange={(v) => updateThreshold("threshold_rad", v)}
                />
              </span>
              <span>
                开头缓冲(帧):{" "}
                <InputNumber
                  min={0}
                  max={120}
                  value={formState.thresholds.head_buffer_frames ?? 5}
                  onChange={(v) => updateThreshold("head_buffer_frames", v)}
                />
              </span>
              <span>
                结尾缓冲(帧):{" "}
                <InputNumber
                  min={0}
                  max={120}
                  value={formState.thresholds.tail_buffer_frames ?? 10}
                  onChange={(v) => updateThreshold("tail_buffer_frames", v)}
                />
              </span>
              <span>
                跳变阈值(rad):{" "}
                <InputNumber
                  min={0.05}
                  max={5}
                  step={0.05}
                  value={formState.thresholds.joint_jump_rad ?? 0.3}
                  onChange={(v) => updateThreshold("joint_jump_rad", v)}
                />
              </span>
              <span>
                抽帧FPS:{" "}
                <InputNumber
                  min={0.5}
                  max={5}
                  step={0.5}
                  value={formState.thresholds.sample_fps ?? 1.5}
                  onChange={(v) => updateThreshold("sample_fps", v)}
                />
              </span>
            </Space>
          </Form.Item>
        </Form>
      </Modal>
    </Space>
  );
}
