// @vitest-environment jsdom

import {
  act,
  cleanup,
  fireEvent,
  render as renderBase,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import "@testing-library/jest-dom/vitest";
import {
  afterAll,
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import { StrictMode, useState, type ReactElement } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { JSX } from "react";
import * as logicalApi from "../../../../features/datasets/api/logical/logical-data";
import { bundleLogicalFixture } from "../../testing/annotation-logical-fixture";
import { createDomainError } from "../../../../shared/api/domain-error";
import type { TagScheme } from "../../../../features/capture-schemes/model/api";
import type { ViewerPanelRenderContext } from "../../../../features/viewer";
import { AnnotationWorkbenchView } from "./AnnotationWorkbenchView";
import type { AnnotationWorkbenchPermissions } from "./AnnotationWorkbenchView";
import type { DataIssueReportInput } from "./AnnotationWorkbenchView";
import type {
  RuntimeAnnotationBundle, RuntimeAnnotationTag, RuntimeReviewDecision,
} from "../../../../features/annotation/runtime/contracts";
import type { TagReviewCheckResult } from "../../model/tagging/tag-validation";
import {
  createVisualAnnotationBundle,
  visualAnnotationScope,
} from "../../testing/annotation-fixture";

export function render(node: ReactElement) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return renderBase(node, {
    wrapper: ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    ),
  });
}

export {
  act,
  cleanup,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
export { default as userEvent } from "@testing-library/user-event";
export {
  afterAll,
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";
export { StrictMode, useState } from "react";
export * as logicalApi from "../../../../features/datasets/api/logical/logical-data";
export { bundleLogicalFixture } from "../../testing/annotation-logical-fixture";
export { createDomainError } from "../../../../shared/api/domain-error";
export type { ViewerPanelRenderContext } from "../../../../features/viewer";
export { AnnotationWorkbenchView } from "./AnnotationWorkbenchView";
export type {
  AnnotationWorkbenchPermissions,
  DataIssueReportInput,
} from "./AnnotationWorkbenchView";
export type {
  RuntimeAnnotationBundle,
  RuntimeAnnotationTag,
  RuntimeReviewDecision,
} from "../../../../features/annotation/runtime/contracts";
export type { TagReviewCheckResult } from "../../model/tagging/tag-validation";
export {
  createVisualAnnotationBundle,
  visualAnnotationScope,
} from "../../testing/annotation-fixture";

export function registerWorkbenchTestEnvironment() {
  beforeAll(() => {
    // Ant Design's test mode gives every tooltip and dialog the same ARIA ID.
    // Use its real React IDs so queries and focus checks see the correct title.
    vi.stubEnv("NODE_ENV", "development");
    Object.defineProperty(HTMLElement.prototype, "setPointerCapture", {
      configurable: true,
      value: () => undefined,
    });
    if (!window.PointerEvent) {
      class TestPointerEvent extends MouseEvent {
        readonly pointerId: number;

        constructor(type: string, init: PointerEventInit = {}) {
          super(type, init);
          this.pointerId = init.pointerId ?? 0;
        }
      }
      Object.defineProperty(window, "PointerEvent", {
        configurable: true,
        value: TestPointerEvent,
      });
    }
  });

  afterAll(() => vi.unstubAllEnvs());

  beforeEach(() => {
    window.localStorage.clear();
    const getComputedStyle = window.getComputedStyle.bind(window);
    vi.spyOn(window, "getComputedStyle").mockImplementation((element) =>
      getComputedStyle(element),
    );
    vi.stubGlobal(
      "ResizeObserver",
      class {
        observe() {}
        unobserve() {}
        disconnect() {}
      },
    );
    vi.stubGlobal(
      "matchMedia",
      vi.fn().mockImplementation((query: string) => ({
        matches: false,
        media: query,
        onchange: null,
        addListener: vi.fn(),
        removeListener: vi.fn(),
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
        dispatchEvent: vi.fn(),
      })),
    );
  });

  afterEach(() => {
    cleanup();
    window.localStorage.clear();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

}

export function panel(context: ViewerPanelRenderContext): JSX.Element {
  return (
    <article
      className="viewer-panel"
      aria-label={`${context.stream.displayName} test panel`}
    />
  );
}

export function workspaceTab(label: "查看" | "标注" | "Tag 审核" | "数据修订") {
  const tab = screen
    .getAllByRole("tab")
    .find(
      (candidate) => candidate.querySelector("strong")?.textContent === label,
    );
  if (!tab) throw new Error(`Workspace tab ${label} was not rendered`);
  return tab;
}

export function bundleWithoutDraft(
  bundle: RuntimeAnnotationBundle,
): RuntimeAnnotationBundle {
  return {
    ...bundle,
    task: {
      ...bundle.task,
      assignee_id: null,
      current_revision: 0,
      status: "DRAFT",
    },
    draft: null,
    history: {
      ...bundle.history,
      revisions: [],
      submissions: [],
      reviews: [],
    },
  };
}

export function renderWorkbench(input: {
  readonly allowedTags?: string[];
  readonly tagSchemes?: readonly TagScheme[];
  readonly tagSchemesLoading?: boolean;
  readonly episodeOutcome?: "success" | "fail";
  readonly onEpisodeOutcomeChange?: (value: "success" | "fail") => void;
  readonly cameraCount: number;
  readonly mode?: "annotation" | "tag-review";
  readonly editable?: boolean;
  readonly dirty?: boolean;
  readonly externalError?: unknown;
  readonly autoAnnotationPanel?: JSX.Element;
  readonly onSelectTask?: (taskId: string) => void;
  readonly onPrepareTask?: (taskId: string) => Promise<void>;
  readonly onPreSubmitCheck?: () => Promise<readonly TagReviewCheckResult[]>;
  readonly onRestoreRevision?: (targetRevision: number) => Promise<void>;
  readonly onSave?: () => Promise<void>;
  readonly onRefresh?: () => Promise<void>;
  readonly onSubmit?: () => Promise<void>;
  readonly onCreateAnnotation?: () => Promise<void>;
  readonly onReview?: (
    decision: RuntimeReviewDecision,
    comment: string,
  ) => Promise<void>;
  readonly onDiscardChanges?: () => void;
  readonly onReportDataIssue?: (input: DataIssueReportInput) => Promise<void>;
  readonly useLogicalData?: boolean;
  readonly noDraft?: boolean;
  readonly permissions?: Partial<AnnotationWorkbenchPermissions>;
}) {
  const mode = input.mode ?? "annotation";
  const baseFixture = createVisualAnnotationBundle({
    mode,
    cameraCount: input.cameraCount,
  });
  // These layout tests expect a joint panel. Declare its source topic explicitly;
  // the shared no-joint fixture continues testing real missing-data behavior.
  const view = bundleLogicalFixture(baseFixture, visualAnnotationScope);
  const fixed = view.snapshot.selection;
  const fixture = {
    ...baseFixture,
    ...(input.useLogicalData && {
      logical: {
        selection: {
          scope: visualAnnotationScope, datasetId: fixed.dataset_id, versionId: fixed.version_id,
          revisionId: fixed.revision_id, episodeId: view.snapshot.episode_id,
          contentSha256: view.snapshot.content_sha256, snapshotToken: view.snapshot_token,
        },
        view, streams: [],
      },
    }),
    manifest: {
      ...baseFixture.manifest!,
      topics: [
        ...baseFixture.manifest!.topics,
        {
          name: "/robot/joint_states",
          required: true,
          schema_name: "sensor_msgs/msg/JointState",
        },
      ],
    },
  };
  const source = input.noDraft ? bundleWithoutDraft(fixture) : fixture;
  const bundle = input.allowedTags
    ? { ...source, task: { ...source.task, allowed_tags: input.allowedTags } }
    : source;
  const tags =
    mode === "annotation"
      ? (bundle.draft?.tags ?? [])
      : (bundle.history.revisions.at(-1)?.tags ?? []);
  const onTagsChange = vi.fn<(tags: readonly RuntimeAnnotationTag[]) => void>();
  const onSave =
    input.onSave ?? vi.fn<() => Promise<void>>().mockResolvedValue();
  const onRestoreRevision =
    input.onRestoreRevision ??
    vi.fn<(targetRevision: number) => Promise<void>>().mockResolvedValue();
  const onOpenRevisions = vi.fn<() => void>();
  const onSubmit =
    input.onSubmit ?? vi.fn<() => Promise<void>>().mockResolvedValue();
  const onCreateAnnotation =
    input.onCreateAnnotation ??
    vi.fn<() => Promise<void>>().mockResolvedValue();
  const onReview =
    input.onReview ??
    vi
      .fn<(decision: RuntimeReviewDecision, comment: string) => Promise<void>>()
      .mockResolvedValue();
  const defaultEditable =
    input.editable ?? (mode === "annotation" && !input.noDraft);
  const permissions: AnnotationWorkbenchPermissions = {
    hasAnnotationDraft: mode === "annotation" && !input.noDraft,
    canCreate: Boolean(input.noDraft),
    canEdit: defaultEditable,
    canSave: defaultEditable,
    canSubmit: defaultEditable,
    canReview: mode === "tag-review" && input.editable !== false,
    canRevise: defaultEditable,
    ...(input.editable === false ? { readOnlyReason: "测试：权限已撤销" } : {}),
    ...input.permissions,
  };
  render(
    <AnnotationWorkbenchView
      {...(input.onPreSubmitCheck
        ? { onPreSubmitCheck: input.onPreSubmitCheck }
        : {})}
      episodeOutcome={input.episodeOutcome}
      onEpisodeOutcomeChange={input.onEpisodeOutcomeChange}
      autoAnnotationPanel={input.autoAnnotationPanel}
      bundle={bundle}
      dirty={input.dirty ?? false}
      externalError={input.externalError}
      mode={mode}
      permissions={permissions}
      canReportDataIssue={Boolean(input.onReportDataIssue)}
      renderPanel={panel}
      scope={visualAnnotationScope}
      {...(input.tagSchemes ? { tagSchemes: input.tagSchemes } : {})}
      {...(input.tagSchemesLoading !== undefined
        ? { tagSchemesLoading: input.tagSchemesLoading }
        : {})}
      tags={tags}
      onCreateAnnotation={onCreateAnnotation}
      onDiscardChanges={input.onDiscardChanges}
      onReportDataIssue={input.onReportDataIssue}
      onReview={onReview}
      onOpenRevisions={onOpenRevisions}
      onRestoreRevision={onRestoreRevision}
      onSave={onSave}
      onRefresh={input.onRefresh}
      onSelectTask={input.onSelectTask}
      onPrepareTask={input.onPrepareTask}
      onSubmit={onSubmit}
      onTagsChange={onTagsChange}
    />,
  );
  return {
    bundle,
    onCreateAnnotation,
    onOpenRevisions,
    onReview,
    onRestoreRevision,
    onSave,
    onSubmit,
    onTagsChange,
  };
}

export const passedPreSubmitChecks: readonly TagReviewCheckResult[] = [
  {
    kind: "BOUNDARY",
    label: "标签区间边界准确",
    status: "PASS",
    evidence: "区间位于固定基线范围内",
  },
];

export const failedPreSubmitChecks: readonly TagReviewCheckResult[] = [
  ...passedPreSubmitChecks,
  {
    kind: "OBJECT_RELATIONS",
    label: "动作与对象关系合理",
    status: "FAIL",
    evidence: "annotation-grasp-01 缺少 acts_on 对象关系",
  },
];

