import { useMemo, useState } from "react";
import {
  CameraViewToolbar,
  DataVisualizationWorkbench,
  formatCameraDisplayName,
  isDepthStream,
  selectCameraStreams,
  type StreamDescriptor,
} from "../../../features/viewer";
import { usePlaybackClock } from "../../../features/viewer/model/playback/use-playback-clock";
import { VideoPreviewModal } from "../../../features/viewer/components/scene/VideoPreviewModal";
import type { EditableSlice } from "../model/model";

/** Uses the annotation player, bounded to the selected Episode's original time range. */
export function EpisodePreview({
  slice,
  streams,
  onClose,
}: {
  readonly slice: EditableSlice;
  readonly streams: readonly StreamDescriptor[];
  readonly onClose: () => void;
}) {
  const [cameraView, setCameraView] = useState("__all__");
  const [showDepth, setShowDepth] = useState(false);
  const clock = usePlaybackClock(String(slice.startNs), String(slice.endNs), slice.episodeId);
  const hasDepthCameras = useMemo(
    () => streams.some(isDepthStream),
    [streams],
  );
  const cameraStreams = useMemo(
    () => selectCameraStreams(streams, cameraView, clock, { showDepth }),
    [streams, cameraView, clock, showDepth],
  );
  return (
    <VideoPreviewModal
      open
      title={`查看 ${slice.title || slice.episodeId}`}
      onCancel={onClose}
    >
      <p>播放此 Episode 选定的录制区间。</p>
      <DataVisualizationWorkbench
        layout="preview"
        showNavigation={false}
        adapter={{
          id: `episode-preview-${slice.episodeId}`,
          mode: "episode-slicing",
          title: "视频预览",
          readOnly: true,
          clock,
          cameraStreams,
          collectionItems: [],
          findings: [],
          timelineTracks: [],
          actions: [],
        }}
        slots={{
          mediaHeader: () => (
            <CameraViewToolbar
              view={cameraView}
              cameras={streams.map((stream) => ({
                id: stream.id,
                label: formatCameraDisplayName(stream),
              }))}
              visibleStreams={cameraStreams}
              onViewChange={setCameraView}
              hasDepthCameras={hasDepthCameras}
              showDepth={showDepth}
              onShowDepthChange={setShowDepth}
            />
          ),
        }}
      />
    </VideoPreviewModal>
  );
}
