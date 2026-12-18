import { Button, Descriptions, Flex, Space, Tabs, Tag } from "antd";
import { Bot, Pencil, Trash2 } from "lucide-react";
import type { Robot } from "../../../entities/robot";
import { RobotSchemeAssociations } from "../../../features/capture-schemes/components/associations/RobotSchemeAssociations";
import { CameraCalibrationEditor } from "../../../features/robots/CameraCalibrationEditor";
import { EntityDrawer, PageState, StatusTag } from "../../../shared/ui";
import {
  lifecycleLabels,
  lifecycleTransitions,
  modelLabel,
} from "./robot-instance-helpers";
import styles from "../instances-styles.module.css";

export interface RobotInstanceDrawerProps {
  readonly open: boolean;
  readonly loading: boolean;
  readonly isError: boolean;
  readonly selected: Robot | null;
  readonly section: string;
  readonly organizationId: string | null;
  readonly canManage: boolean;
  readonly canBindModel: boolean;
  readonly versionLabels: ReadonlyMap<string, string>;
  readonly onClose: () => void;
  readonly onRetry: () => void;
  readonly onSelectSection: (robotId: string, section: string) => void;
  readonly onOpenRename: (robot: Robot) => void;
  readonly onOpenLifecycle: () => void;
  readonly onOpenBind: (robot: Robot) => void;
  readonly onOpenDelete: (robotId: string) => void;
}

export function RobotInstanceDrawer({
  open,
  loading,
  isError,
  selected,
  section,
  organizationId,
  canManage,
  canBindModel,
  versionLabels,
  onClose,
  onRetry,
  onSelectSection,
  onOpenRename,
  onOpenLifecycle,
  onOpenBind,
  onOpenDelete,
}: RobotInstanceDrawerProps) {
  return (
      <EntityDrawer
        open={open}
        title={selected?.displayName ?? "机器人实例详情"}
        loading={loading}
        width="min(1060px, 96vw)"
        onClose={onClose}
      >
        {isError ? (
          <PageState
            state="error"
            label="机器人实例详情"
            onRetry={onRetry}
          />
        ) : selected ? (
          <Space orientation="vertical" size="middle" className={styles.detail}>
            {!["processing", "camera"].includes(section) && (
              <div className={styles.detailHero}>
                <span className={styles.detailAvatar} aria-hidden="true">
                  <Bot size={24} />
                </span>
                <div>
                  <strong>{selected.displayName}</strong>
                  <span>序列号 {selected.serialNo}</span>
                </div>
                <StatusTag
                  status={selected.lifecycle}
                  label={lifecycleLabels[selected.lifecycle]}
                  known={selected.lifecycle !== "UNKNOWN"}
                  tone={selected.lifecycle === "ACTIVE" ? "success" : "warning"}
                />
              </div>
            )}
            <Tabs
              activeKey={
                section === "processing"
                  ? "processing"
                  : section === "camera"
                    ? "camera"
                    : "overview"
              }
              onChange={(nextSection) => onSelectSection(selected.id, nextSection)}
              items={[
                {
                  key: "overview",
                  label: "概览",
                  children: (
                    <>
                      <Descriptions
                        size="small"
                        column={1}
                        className={styles.descriptions}
                      >
                        <Descriptions.Item label="实例 ID">
                          {selected.id}
                        </Descriptions.Item>
                        <Descriptions.Item label="连接状态">
                          {selected.connectivity.state}
                        </Descriptions.Item>
                        <Descriptions.Item label="绑定模型">
                          {modelLabel(
                            selected.effectiveModelBinding
                              ?.robotModelVersionId ?? null,
                            versionLabels,
                          )}
                        </Descriptions.Item>
                        <Descriptions.Item label="上传格式">
                          <Tag>按每次上传识别</Tag>
                        </Descriptions.Item>
                      </Descriptions>
                      <div className={styles.detailSection}>
                        <span className={styles.sectionLabel}>实例操作</span>
                        <Flex gap={8} wrap>
                          <Button href="/ingest/sources?sourceType=ROBOT">
                            数据源与上传身份
                          </Button>
                          {canManage ? (
                            <Button
                              icon={<Pencil size={15} aria-hidden="true" />}
                              onClick={() => onOpenRename(selected)}
                            >
                              编辑名称
                            </Button>
                          ) : null}
                          {canManage &&
                          lifecycleTransitions[selected.lifecycle].length >
                            0 ? (
                            <Button onClick={onOpenLifecycle}>
                              变更生命周期
                            </Button>
                          ) : null}
                          {canManage && canBindModel ? (
                            <Button onClick={() => onOpenBind(selected)}>
                              重新绑定模型
                            </Button>
                          ) : null}
                        </Flex>
                      </div>
                      {canManage ? (
                        <div className={styles.dangerZone}>
                          <div>
                            <strong>删除机器人实例</strong>
                            <span>
                              模型绑定会一并移除；存在业务数据时系统会阻止删除。
                            </span>
                          </div>
                          <Button
                            danger
                            icon={<Trash2 size={15} aria-hidden="true" />}
                            onClick={() => onOpenDelete(selected.id)}
                          >
                            删除实例
                          </Button>
                        </div>
                      ) : null}
                    </>
                  ),
                },
                {
                  key: "processing",
                  label: "采集方案",
                  children: organizationId && (
                    <RobotSchemeAssociations
                      key={organizationId + selected.id}
                      organizationId={organizationId}
                      robotId={selected.id}
                      canManage={canManage}
                      modelVersionId={
                        selected.effectiveModelBinding?.robotModelVersionId
                      }
                    />
                  ),
                },
                {
                  key: "camera",
                  label: "相机标定",
                  children: organizationId && (
                    <CameraCalibrationEditor
                      key={organizationId + selected.id}
                      organizationId={organizationId}
                      robotId={selected.id}
                      canManage={canManage}
                    />
                  ),
                },
              ]}
            />
          </Space>
        ) : null}
      </EntityDrawer>
  );
}
