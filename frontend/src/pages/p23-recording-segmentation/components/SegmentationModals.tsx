import { Alert, Button, Drawer, Modal } from "antd";
import { lazy, Suspense } from "react";
import type { StreamDescriptor } from "../../../features/viewer";
import type { RecordingScope } from "../model/api";
import { EpisodePreview } from "./EpisodePreview";
import type { EditableSlice } from "../model/model";

const DatasetSourceFiles = lazy(
  () => import("../../../features/ingest/browser/DatasetSourceFiles"),
);

export function SegmentationModals({
  previewSlice,
  cameraStreams,
  onClosePreview,
  pendingNavigation,
  savePending,
  saveError,
  issuesCount,
  onDiscardAndNavigate,
  onCancelNavigation,
  onSaveAndNavigate,
  originalFilesOpen,
  onCloseOriginalFiles,
  canReadUpload,
  scope,
  scopeKey,
  recordingId,
}: Readonly<{
  previewSlice: EditableSlice | null;
  cameraStreams: readonly StreamDescriptor[];
  onClosePreview: () => void;
  pendingNavigation: string | null;
  savePending: boolean;
  saveError: boolean;
  issuesCount: number;
  onDiscardAndNavigate: (path: string) => void;
  onCancelNavigation: () => void;
  onSaveAndNavigate: (path: string) => void;
  originalFilesOpen: boolean;
  onCloseOriginalFiles: () => void;
  canReadUpload: boolean;
  scope: RecordingScope | null;
  scopeKey: string;
  recordingId: string;
}>) {
  return (
    <>
      {previewSlice && (
        <EpisodePreview
          slice={previewSlice}
          streams={[...cameraStreams]}
          onClose={onClosePreview}
        />
      )}
      <Modal
        title="当前录制有未保存的切片修改"
        open={pendingNavigation !== null}
        closable={!savePending}
        keyboard={!savePending}
        mask={{ closable: false }}
        onCancel={() => {
          if (!savePending) onCancelNavigation();
        }}
        footer={
          <>
            <Button
              danger
              disabled={savePending}
              onClick={() => {
                if (pendingNavigation) onDiscardAndNavigate(pendingNavigation);
              }}
            >
              放弃修改并切换
            </Button>
            <Button disabled={savePending} onClick={onCancelNavigation}>
              继续编辑
            </Button>
            <Button
              type="primary"
              loading={savePending}
              disabled={issuesCount > 0 || savePending}
              onClick={() => {
                if (pendingNavigation) onSaveAndNavigate(pendingNavigation);
              }}
            >
              保存草稿并切换
            </Button>
          </>
        }
      >
        <p>
          {issuesCount > 0
            ? "当前切片边界有问题，请返回修复后保存，或放弃本次修改再切换。"
            : "保存草稿后切换，可以稍后回来继续编辑。"}
        </p>
        {saveError && (
          <Alert type="error" title="保存失败，仍停留在当前录制，修改已保留" />
        )}
      </Modal>
      <Drawer
        title="原始文件"
        size="large"
        styles={{ wrapper: { maxWidth: "100vw" } }}
        open={originalFilesOpen}
        onClose={onCloseOriginalFiles}
        destroyOnHidden
      >
        {originalFilesOpen && scope && canReadUpload && (
          <div onKeyDown={(event) => event.stopPropagation()}>
            <Suspense fallback={<p>加载原始文件…</p>}>
              <DatasetSourceFiles
                key={scopeKey + recordingId}
                scope={scope}
                recordingId={recordingId}
              />
            </Suspense>
          </div>
        )}
      </Drawer>
    </>
  );
}
