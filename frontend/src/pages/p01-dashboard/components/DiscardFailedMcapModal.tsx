import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Alert, Modal } from "antd";
import { useRef } from "react";
import { captureError } from "../../../features/capture-schemes/model/presentation";
import type { DashboardScope } from "../../../features/dashboard/types";
import { nativeRoot } from "../../../features/ingest/processing/lerobot-processing";
import { request } from "../../../shared/api/http-client";

export interface DiscardMcapTarget {
  importId: string;
  processingId: string;
  label: string;
}

async function mapTargets<T, R>(rows: readonly T[], run: (row: T) => Promise<R>) {
  const results: R[] = [];
  const queue = rows.entries();
  async function worker() {
    for (const [index, row] of queue) results[index] = await run(row);
  }
  await Promise.all(Array.from({ length: Math.min(4, rows.length) }, worker));
  return results;
}

export function DiscardFailedMcapModal({
  scope,
  targets,
  onDiscarded,
  onClose,
}: {
  scope: DashboardScope;
  targets: DiscardMcapTarget[];
  onDiscarded: (processingIds: string[]) => void;
  onClose: () => void;
}) {
  const client = useQueryClient();
  const submitting = useRef(false);
  const discard = useMutation({
    retry: false,
    mutationFn: () =>
      mapTargets(targets, async (target) => {
        try {
          await request({
            method: "POST",
            scope,
            path: `${nativeRoot(scope)}/${encodeURIComponent(target.importId)}:discard-mcap`,
            body: { processing_id: target.processingId },
          });
          return { ...target, error: null };
        } catch (error) {
          return { ...target, error: captureError(error) };
        }
      }),
    onSuccess: (results) => {
      onDiscarded(results.filter((row) => !row.error).map((row) => row.processingId));
      for (const key of [
        "dashboard",
        "capture-progress",
        "mcap-preparation",
        "native-processing",
        "native-processing-detail",
        "failed-mcap",
        "collection-task-progress",
        "continuous-recordings",
      ]) {
        void client.invalidateQueries({ queryKey: [key] });
      }
    },
  });
  const completed = discard.data;
  const errors = completed?.filter((row) => row.error) ?? [];
  return (
    <Modal
      open
      title={targets.length > 1 ? "批量删除处理失败数据" : "删除这条处理失败的数据？"}
      cancelText="关闭"
      okText={completed ? "完成" : `确认删除（${targets.length}）`}
      okButtonProps={{
        danger: !completed,
        disabled: !completed && !targets.length,
      }}
      cancelButtonProps={{ disabled: discard.isPending }}
      confirmLoading={discard.isPending}
      closable={!discard.isPending}
      onCancel={() => {
        if (!submitting.current || completed) onClose();
      }}
      onOk={() => {
        if (completed) return onClose();
        if (!submitting.current && targets.length) {
          submitting.current = true;
          discard.mutate();
        }
      }}
    >
      {completed ? (
        <Alert
          showIcon
          type={errors.length ? "warning" : "success"}
          title={`已删除 ${completed.length - errors.length} 条失败记录，失败 ${errors.length} 条`}
          description={
            errors.length > 0 && (
              <ul>
                {errors.map((row) => (
                  <li key={`${row.importId}:${row.processingId}`}>
                    {row.label} · {row.error}
                  </li>
                ))}
              </ul>
            )
          }
        />
      ) : (
        <p>
          已选 {targets.length} 条处理失败的数据。确认后，这些记录将退出待处理与异常列表，失败产生的中间缓存将被清理（原始上传回执保留）。
        </p>
      )}
      {!completed && (
        <ul style={{ maxHeight: 240, overflow: "auto", overflowWrap: "anywhere" }}>
          {targets.map((row) => (
            <li key={`${row.importId}:${row.processingId}`}>{row.label}</li>
          ))}
        </ul>
      )}
    </Modal>
  );
}
