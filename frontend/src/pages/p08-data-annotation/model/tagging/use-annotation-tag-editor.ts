import {
  useCallback,
  useMemo,
  useState,
  type MutableRefObject,
} from "react";
import {
  stepToTimelineNs,
  timelineNsToStep,
  type RuntimeAnnotationTag,
} from "../../../../features/annotation/runtime/contracts";
import type { PlaybackClock, ViewerTimelineSelection } from "../../../../features/viewer";
import type {
  AnnotationWorkspaceMode,
  StepSelection,
} from "../workbench/annotation-workbench-helpers";
import { removeIntervalTag, updateIntervalTag } from "./tag-editing";

export function useAnnotationTagEditor(input: {
  readonly canEdit: boolean;
  readonly workspaceMode: AnnotationWorkspaceMode;
  readonly actionInFlightRef: MutableRefObject<boolean>;
  readonly currentTagsRef: MutableRefObject<readonly RuntimeAnnotationTag[]>;
  readonly stepCount: number;
  readonly frequencyHz: number;
  readonly clock: PlaybackClock;
  readonly onTagsChange: (tags: readonly RuntimeAnnotationTag[]) => void;
}) {
  const [selection, setSelection] = useState<StepSelection | null>(null);
  const [selectedTagId, setSelectedTagId] = useState<string | null>(null);
  const [deletedTag, setDeletedTag] = useState<{
    before: readonly RuntimeAnnotationTag[];
    after: readonly RuntimeAnnotationTag[];
  } | null>(null);

  const timelineSelection = useMemo<ViewerTimelineSelection | undefined>(
    () =>
      selection
        ? {
            startNs: stepToTimelineNs(selection.startStep, input.frequencyHz),
            endNs: stepToTimelineNs(selection.endStep, input.frequencyHz),
            label: `${selection.startStep}–${selection.endStep} 步`,
          }
        : undefined,
    [input.frequencyHz, selection],
  );

  const onTagsChange = useCallback(
    (tags: readonly RuntimeAnnotationTag[]) => {
      if (
        !input.canEdit ||
        input.workspaceMode !== "annotation" ||
        input.actionInFlightRef.current
      )
        return;
      setDeletedTag(null);
      input.onTagsChange(tags);
    },
    [input],
  );

  const selectTag = useCallback(
    (tag: RuntimeAnnotationTag | null) => {
      if (
        !input.canEdit ||
        input.workspaceMode !== "annotation" ||
        input.actionInFlightRef.current
      )
        return;
      input.clock.pause();
      setSelectedTagId(tag?.annotation_id ?? null);
      setSelection(
        tag ? { startStep: tag.start_step, endStep: tag.end_step } : null,
      );
      if (tag)
        input.clock.seek(stepToTimelineNs(tag.start_step, input.frequencyHz));
    },
    [input],
  );

  const deleteTag = useCallback(
    (annotationId: string) => {
      if (
        !input.canEdit ||
        input.workspaceMode !== "annotation" ||
        input.actionInFlightRef.current
      )
        return;
      const before = input.currentTagsRef.current;
      if (!before.some((tag) => tag.annotation_id === annotationId)) return;
      const after = removeIntervalTag(before, annotationId);
      onTagsChange(after);
      setDeletedTag({ before, after });
      selectTag(null);
    },
    [input, onTagsChange, selectTag],
  );

  const commitTagRange = useCallback(
    (annotationId: string | null, startNs: string, endNs: string) => {
      if (
        !input.canEdit ||
        input.workspaceMode !== "annotation" ||
        input.actionInFlightRef.current
      )
        return;
      const startStep = Math.max(
        0,
        Math.min(
          input.stepCount - 1,
          timelineNsToStep(
            (BigInt(startNs) + 1n).toString(),
            input.frequencyHz,
          ),
        ),
      );
      const endStep = Math.max(
        startStep + 1,
        Math.min(
          input.stepCount,
          timelineNsToStep(
            (BigInt(endNs) + 1n).toString(),
            input.frequencyHz,
          ),
        ),
      );
      setSelection({ startStep, endStep });
      const tag = input.currentTagsRef.current.find(
        (candidate) => candidate.annotation_id === annotationId,
      );
      if (tag && (tag.start_step !== startStep || tag.end_step !== endStep)) {
        onTagsChange(
          updateIntervalTag(input.currentTagsRef.current, tag.annotation_id, {
            start_step: startStep,
            end_step: endStep,
          }),
        );
      }
    },
    [input, onTagsChange],
  );

  const onTimeRangeSelect = useCallback(
    (startNs: string, endNs: string) => {
      commitTagRange(selectedTagId, startNs, endNs);
    },
    [commitTagRange, selectedTagId],
  );

  const onTimeRangeCreate = useCallback(
    (startNs: string, endNs: string) => {
      if (
        !input.canEdit ||
        input.workspaceMode !== "annotation" ||
        input.actionInFlightRef.current
      )
        return;
      setSelectedTagId(null);
      commitTagRange(null, startNs, endNs);
    },
    [commitTagRange, input],
  );

  const resetTagEditor = useCallback(() => {
    setSelection(null);
    setSelectedTagId(null);
    setDeletedTag(null);
  }, []);

  return {
    selection,
    setSelection,
    selectedTagId,
    setSelectedTagId,
    deletedTag,
    timelineSelection,
    onTagsChange,
    selectTag,
    deleteTag,
    commitTagRange,
    onTimeRangeSelect,
    onTimeRangeCreate,
    resetTagEditor,
  };
}
