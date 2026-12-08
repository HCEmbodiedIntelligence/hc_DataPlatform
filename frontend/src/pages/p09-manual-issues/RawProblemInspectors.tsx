import { Alert, Space } from "antd";
import { lazy, Suspense } from "react";
import type { IngestScope } from "../../entities/data-source";
import { AutoQualityProblemActions } from "../../features/cleaning/AutoQualityProblemActions";
import {
  type AutoQualityProblem,
  progressNotice,
} from "../../features/cleaning/api";
import { ActionGapPreview } from "../../features/quality/ActionGapPreview";
import { RecordingProcessingDetails } from "../../features/quality/RecordingProcessingDetails";
import { VideoPreviewModal } from "../../features/viewer/VideoPreviewModal";
import { EntityDrawer, PageState } from "../../shared/ui";
import { RawDiagnosticActions } from "./RawDiagnosticActions";

const OriginalSourceBrowser = lazy(
  () => import("../../features/ingest/browser/OriginalSourceBrowser"),
);

export function RawProblemInspectors({
  scope,
  rawScopeKey,
  rawProblem,
  problemType,
  canManage,
  canReadDataset,
  onClose,
}: Readonly<{
  scope: IngestScope | null;
  rawScopeKey: string | null;
  rawProblem: AutoQualityProblem | null;
  problemType: string | undefined;
  canManage: boolean;
  canReadDataset: boolean;
  onClose: () => void;
}>) {
  if (!scope || !rawProblem) return null;

  return (
    <>
      {rawProblem.recordingId ? (
        <EntityDrawer
          open
          title="问题数据处理"
          onClose={onClose}
          width="min(960px, 95vw)"
        >
          <Space orientation="vertical" style={{ width: "100%" }}>
            <strong>
              {rawProblem.sourceFileName ?? "原始录制"} ·{" "}
              {rawProblem.recordingEpisodeId ?? "整段录制"}
            </strong>
            {problemType === "MCAP_INTERIOR_ACTION_MISSING" &&
            rawProblem.findingCodes.includes("MCAP_INTERIOR_ACTION_MISSING") ? (
              <ActionGapPreview
                key={rawProblem.reportSha256}
                scope={scope}
                problem={rawProblem}
              />
            ) : null}
            {rawProblem.progress !== "OPEN" ? (
              <Alert type="info" title={progressNotice(rawProblem)} />
            ) : (
              <AutoQualityProblemActions
                key={`${rawScopeKey}:${rawProblem.id}`}
                scope={scope}
                problem={rawProblem}
                canManage={!rawProblem.discarded && canManage}
                canReadDataset={canReadDataset}
                onDeleted={onClose}
              />
            )}
            <RecordingProcessingDetails
              diagnosticCode={problemType}
              reportSha256={rawProblem.reportSha256}
              showActions={false}
              scope={scope}
              recordingId={rawProblem.recordingId}
              episodeId={rawProblem.recordingEpisodeId ?? undefined}
            />
          </Space>
        </EntityDrawer>
      ) : null}

      {rawProblem.sourceImportId && rawProblem.sourceEpisodeIndex != null ? (
        <VideoPreviewModal
          open
          title={`问题数据处理 · Episode ${rawProblem.sourceEpisodeIndex}`}
          onCancel={onClose}
        >
          <Space orientation="vertical" size="middle" style={{ width: "100%" }}>
            {rawProblem.progress === "OPEN" ? (
              <RawDiagnosticActions
                key={`${rawScopeKey}:${rawProblem.id}`}
                scope={scope}
                problem={rawProblem}
                canManage={!rawProblem.discarded && canManage}
                canReadDataset={canReadDataset}
                onDeleted={onClose}
              />
            ) : (
              <Alert type="info" title={progressNotice(rawProblem)} />
            )}
            <Suspense fallback={<PageState state="loading" label="原始数据" />}>
              <OriginalSourceBrowser
                key={`${scope.organizationId}:${scope.projectId}:${scope.regionCode}:${rawProblem.sourceImportId}:${rawProblem.sourceEpisodeIndex}`}
                scope={scope}
                importId={rawProblem.sourceImportId}
                target={
                  problemType
                    ? {
                        report: rawProblem.reportSha256,
                        code: problemType,
                        rolloutId: rawProblem.rolloutId,
                      }
                    : undefined
                }
                initialEpisodeIndex={rawProblem.sourceEpisodeIndex}
              />
            </Suspense>
          </Space>
        </VideoPreviewModal>
      ) : null}
    </>
  );
}
