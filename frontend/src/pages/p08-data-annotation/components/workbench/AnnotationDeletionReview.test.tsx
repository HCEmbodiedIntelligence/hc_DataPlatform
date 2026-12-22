// @vitest-environment jsdom
import {
  AnnotationWorkbenchView,
  createVisualAnnotationBundle,
  describe,
  expect,
  it,
  registerWorkbenchTestEnvironment,
  render,
  screen,
  userEvent,
  vi,
  visualAnnotationScope,
  waitFor,
  within,
  type AnnotationWorkbenchPermissions,
  type RuntimeAnnotationBundle,
  type RuntimeReviewDecision,
} from "./workbench-test-harness";
import { annotationTaskStatusLabel } from "../../../../features/annotation/runtime/contracts";

registerWorkbenchTestEnvironment();

function deleteReviewBundle(): RuntimeAnnotationBundle {
  const base = createVisualAnnotationBundle({ cameraCount: 1 });
  const submission = {
    submission_id: "sub-del-1",
    task_id: base.task.task_id,
    episode_version: 1,
    revision: base.task.current_revision,
    submitted_by: "annotator-1",
    base_lance_version: base.task.base_lance_version,
    data_ref: base.task.data_ref ?? null,
    tag_schema_id: base.task.tag_schema_id,
    tag_schema_version: base.task.tag_schema_version,
    tag_schema_hash: base.schema.content_hash,
    revision_content_hash: base.history.revisions.at(-1)?.content_hash ?? "a".repeat(64),
    submission_kind: "DELETE_DATA" as const,
    submission_reason: "镜头严重遮挡",
    checks: [
      { kind: "HIERARCHY" as const, status: "PASS" as const, evidence: "Deletion review submission" },
      { kind: "BOUNDARY" as const, status: "PASS" as const, evidence: "Deletion review submission" },
      { kind: "REQUIRED_ATTRIBUTES" as const, status: "PASS" as const, evidence: "Deletion review submission" },
      { kind: "MUTUAL_EXCLUSION" as const, status: "PASS" as const, evidence: "Deletion review submission" },
      { kind: "OBJECT_RELATIONS" as const, status: "PASS" as const, evidence: "Deletion review submission" },
      { kind: "SCHEMA_VERSION" as const, status: "PASS" as const, evidence: "Deletion review submission" },
    ],
    created_at: "2026-12-22T01:00:00Z",
  };
  const task = {
    ...base.task,
    status: "SUBMITTED" as const,
    submitted_revision: base.task.current_revision,
    submitted_by: "annotator-1",
    current_submission_id: submission.submission_id,
    current_submission_kind: "DELETE_DATA" as const,
    approved_revision: null,
    approved_review_id: null,
  };
  return {
    ...base,
    task,
    draft: null,
    history: {
      ...base.history,
      task,
      submissions: [submission],
    },
    tasks: [task],
  };
}

describe("Annotation deletion review workflow", () => {
  it("formats deletion review status labels accurately", () => {
    expect(annotationTaskStatusLabel("SUBMITTED", "DELETE_DATA")).toBe("待审核·删除");
    expect(annotationTaskStatusLabel("REJECTED", "DELETE_DATA")).toBe("已删除");
    expect(annotationTaskStatusLabel("SUBMITTED", "ANNOTATION")).toBe("待审核");
    expect(annotationTaskStatusLabel("SUBMITTED")).toBe("待审核");
    expect(annotationTaskStatusLabel("REJECTED")).toBe("已拒绝");
  });

  it("renders 删除数据 beside the edit badge and submits a deletion request even when dirty", async () => {
    const user = userEvent.setup();
    const bundle = createVisualAnnotationBundle({ cameraCount: 1 });
    const onRequestDelete = vi.fn<(reason: string) => Promise<void>>().mockResolvedValue(undefined);
    const permissions: AnnotationWorkbenchPermissions = {
      hasAnnotationDraft: true,
      canCreate: false,
      canEdit: true,
      canSave: true,
      canSubmit: false,
      canRequestDelete: true,
      canReview: false,
      canRevise: false,
    };

    render(
      <AnnotationWorkbenchView
        bundle={bundle}
        scope={visualAnnotationScope}
        mode="annotation"
        tags={[]}
        dirty={true}
        permissions={permissions}
        onTagsChange={vi.fn()}
        onSave={vi.fn().mockResolvedValue(undefined)}
        onSubmit={vi.fn().mockResolvedValue(undefined)}
        onRequestDelete={onRequestDelete}
        onReview={vi.fn().mockResolvedValue(undefined)}
      />,
    );

    const deleteButton = screen.getByRole("button", { name: "删除数据" });
    const header = deleteButton.closest("header");
    expect(header).not.toBeNull();
    expect(within(header!).getByText("可编辑")).toBeInTheDocument();
    expect(deleteButton).toBeEnabled();

    await user.click(deleteButton);
    const dialog = screen.getByRole("dialog", { name: "申请删除此数据并提交审核？" });
    await user.click(within(dialog).getByRole("button", { name: "画面异常/遮挡" }));
    await user.click(within(dialog).getByRole("button", { name: "确认提交删除审核" }));

    await waitFor(() => {
      expect(onRequestDelete).toHaveBeenCalledWith("画面异常/遮挡");
    });
  });

  it("shows deletion review banner and actions, and approves or returns the request", async () => {
    const user = userEvent.setup();
    const bundle = deleteReviewBundle();
    const onReview = vi
      .fn<(decision: RuntimeReviewDecision, comment: string) => Promise<void>>()
      .mockResolvedValue(undefined);
    const permissions: AnnotationWorkbenchPermissions = {
      hasAnnotationDraft: false,
      canCreate: false,
      canEdit: false,
      canSave: false,
      canSubmit: false,
      canRequestDelete: false,
      canReview: true,
      canRevise: false,
    };

    render(
      <AnnotationWorkbenchView
        bundle={bundle}
        scope={visualAnnotationScope}
        mode="tag-review"
        tags={[]}
        dirty={false}
        permissions={permissions}
        onTagsChange={vi.fn()}
        onSave={vi.fn().mockResolvedValue(undefined)}
        onSubmit={vi.fn().mockResolvedValue(undefined)}
        onRequestDelete={vi.fn().mockResolvedValue(undefined)}
        onReview={onReview}
      />,
    );

    expect(screen.getByText("删除审核申请")).toBeInTheDocument();
    expect(screen.getByText(/镜头严重遮挡/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "已提交删除审核" })).toBeDisabled();

    // Approve deletion
    await user.click(screen.getByRole("button", { name: "确认删除" }));
    const approveDialog = screen.getByRole("dialog", { name: "确认审核通过并删除此数据？" });
    await user.click(within(approveDialog).getByRole("button", { name: "确认审核通过并删除" }));
    await waitFor(() => {
      expect(onReview).toHaveBeenCalledWith("APPROVE", "");
    });

    // Return (keep data)
    await user.click(screen.getByRole("button", { name: "退回（保留数据）" }));
    const returnDialog = screen.getByRole("dialog", { name: "退回删除申请（保留数据）" });
    await user.type(within(returnDialog).getByLabelText("退回原因"), "画面清晰，保留数据");
    await user.click(within(returnDialog).getByRole("button", { name: "确认退回（保留数据）" }));
    await waitFor(() => {
      expect(onReview).toHaveBeenCalledWith("NEEDS_REVISION", "画面清晰，保留数据");
    });
  });
});
