// @vitest-environment jsdom
import {
  act,
  bundleLogicalFixture,
  bundleWithoutDraft,
  createDomainError,
  createVisualAnnotationBundle,
  describe,
  expect,
  failedPreSubmitChecks,
  fireEvent,
  it,
  logicalApi,
  panel,
  passedPreSubmitChecks,
  registerWorkbenchTestEnvironment,
  render,
  renderWorkbench,
  screen,
  userEvent,
  vi,
  visualAnnotationScope,
  waitFor,
  within,
  workspaceTab,
  type AnnotationWorkbenchPermissions,
  type DataIssueReportInput,
  type RuntimeAnnotationBundle,
  type RuntimeAnnotationTag,
  type RuntimeReviewDecision,
  type TagReviewCheckResult,
  type ViewerPanelRenderContext,
} from "./workbench-test-harness";
import { StrictMode, useState, type JSX } from "react";
import { AnnotationWorkbenchView } from "./AnnotationWorkbenchView";

registerWorkbenchTestEnvironment();

describe("P08 page-level workspace navigation", () => {
  it("keeps editing and navigation available while preparing a slow destination", async () => {
    const user = userEvent.setup();
    let ready!: () => void;
    const loading = new Promise<void>(resolve => { ready = resolve; });
    const onPrepareTask = vi.fn(() => loading);
    const onSelectTask = vi.fn();
    renderWorkbench({ cameraCount: 1, onPrepareTask, onSelectTask });
    const input = screen.getByLabelText("Tag 名称 *");
    await user.click(screen.getByRole("button", { name: "下一条待标注" }));
    expect(onSelectTask).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "提交审核" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "下一条待标注" })).toBeEnabled();
    expect(input).toBeEnabled();
    expect(screen.getByText("加载中")).toBeVisible();
    await act(async () => ready());
    expect(onSelectTask).toHaveBeenCalledWith("annotation-task-0143");
    expect(screen.getByLabelText("Tag 名称 *")).toBe(input);
  });

  it("only switches to the last requested destination when preparation finishes out of order", async () => {
    const user = userEvent.setup();
    let finishFirst!: () => void;
    let finishSecond!: () => void;
    const first = new Promise<void>(resolve => { finishFirst = resolve; });
    const second = new Promise<void>(resolve => { finishSecond = resolve; });
    const onSelectTask = vi.fn();
    renderWorkbench({ cameraCount: 1, onSelectTask,
      onPrepareTask: id => id === "annotation-task-0143" ? first : second });
    await user.click(screen.getByRole("button", { name: "下一条待标注" }));
    const rail = screen.getByRole("complementary", { name: "标注数据切换" });
    await user.click(within(rail).getByRole("button", { name: /切换到标注数据.*0144/u }));
    await act(async () => finishSecond());
    expect(onSelectTask).toHaveBeenCalledExactlyOnceWith("annotation-task-0144");
    await act(async () => finishFirst());
    expect(onSelectTask).toHaveBeenCalledOnce();
  });

  it("asks to retain edits made while the destination is loading", async () => {
    const user = userEvent.setup();
    let finish!: () => void;
    const loading = new Promise<void>(resolve => { finish = resolve; });
    const onPrepareTask = () => loading;
    const onSelectTask = vi.fn();
    const bundle = createVisualAnnotationBundle({ mode: "annotation", cameraCount: 1 });
    const view = (dirty: boolean) => <AnnotationWorkbenchView bundle={bundle} mode="annotation"
      scope={visualAnnotationScope} dirty={dirty} tags={bundle.draft!.tags} renderPanel={panel}
      permissions={{ hasAnnotationDraft: true, canCreate: false, canEdit: true, canSave: true,
        canSubmit: true, canReview: false, canRevise: false }}
      onPrepareTask={onPrepareTask} onSelectTask={onSelectTask}
      onSave={async () => {}} onSubmit={async () => {}} onReview={async () => {}} onTagsChange={() => {}} />;
    const { rerender } = render(view(false));
    await user.click(screen.getByRole("button", { name: "下一条待标注" }));
    rerender(view(true));
    await act(async () => finish());
    expect(onSelectTask).not.toHaveBeenCalled();
    await waitFor(() => expect(screen.getByRole("dialog", { name: "当前数据有未保存的标注" })).toBeVisible());
    await user.click(screen.getByRole("button", { name: "继续标注" }));
    expect(onSelectTask).not.toHaveBeenCalled();
  });

  it("retains the current editable task when loading another task fails", async () => {
    const user = userEvent.setup();
    const onSelectTask = vi.fn();
    renderWorkbench({ cameraCount: 1, onSelectTask,
      onPrepareTask: async () => { throw new Error("Offline"); } });
    await user.click(screen.getByRole("button", { name: "下一条待标注" }));
    expect(await screen.findByText(/下一条数据加载失败/)).toHaveAttribute("role", "alert");
    expect(onSelectTask).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "提交审核" })).toBeEnabled();
    expect(screen.getByLabelText("Tag 名称 *")).toBeEnabled();
  });

  it("does not let a previous task's delayed save error interrupt the next task's save", async () => {
    const user = userEvent.setup();
    const first = createVisualAnnotationBundle({ mode: "annotation", cameraCount: 1 });
    const next = { ...first, task: { ...first.task, task_id: "next-task-during-save" } };
    let rejectFirst!: (error: Error) => void;
    let finishNext!: () => void;
    const saveFirst = vi.fn(() => new Promise<void>((_, reject) => { rejectFirst = reject; }));
    const saveNext = vi.fn(() => new Promise<void>(resolve => { finishNext = resolve; }));
    const view = (bundle: RuntimeAnnotationBundle, onSave: () => Promise<void>) => <AnnotationWorkbenchView
      bundle={bundle} mode="annotation" scope={visualAnnotationScope} dirty
      tags={bundle.draft!.tags} renderPanel={panel}
      permissions={{ hasAnnotationDraft: true, canCreate: false, canEdit: true, canSave: true,
        canSubmit: false, canReview: false, canRevise: false }}
      onSave={onSave} onSubmit={async () => {}} onReview={async () => {}} onTagsChange={() => {}} />;
    const { rerender } = render(view(first, saveFirst));
    await user.click(screen.getByRole("button", { name: "保存修改" }));
    rerender(view(next, saveNext));
    await user.click(screen.getByRole("button", { name: "保存修改" }));
    await act(async () => rejectFirst(new Error("上一条数据保存失败")));
    expect(screen.queryByText(/上一条数据保存失败/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "保存修改" })).toBeDisabled();
    await act(async () => finishNext());
    expect(screen.getByRole("button", { name: "保存修改" })).toBeEnabled();
  });

  it.each(["annotation", "tag-review"] as const)("keeps the %s workspace and camera choice while clearing the previous task's input", async mode => {
    const user = userEvent.setup();
    const first = createVisualAnnotationBundle({ mode, cameraCount: 1 });
    const next = { ...first, task: { ...first.task, task_id: "another-task" } };
    const view = (bundle: RuntimeAnnotationBundle) => <AnnotationWorkbenchView
      bundle={bundle} mode={mode} scope={visualAnnotationScope} dirty={false}
      tags={bundle.history.revisions.at(-1)!.tags} renderPanel={panel}
      permissions={{ hasAnnotationDraft: mode === "annotation", canCreate: false,
        canEdit: mode === "annotation", canSave: mode === "annotation", canSubmit: mode === "annotation",
        canReview: mode === "tag-review", canRevise: false }}
      onSave={async () => {}} onSubmit={async () => {}} onReview={async () => {}} onTagsChange={() => {}} />;
    const { container, rerender } = render(view(first));
    const frame = container.querySelector('[data-episode-workbench]');
    await user.selectOptions(screen.getByLabelText("显示视频"), "__all__");
    if (mode === "annotation") {
      await user.selectOptions(screen.getByLabelText("编辑已有 Tag"), first.history.revisions.at(-1)!.tags[0]!.annotation_id);
      await user.selectOptions(screen.getByLabelText("Tag 名称 *"), "夹爪闭合");
    } else {
      await user.click(screen.getByRole("button", { name: "问题与意见" }));
      await user.type(screen.getByLabelText(/补充审核意见/), "夹爪闭合");
      await user.click(screen.getByRole("checkbox", { name: /^标记问题：/ }));
    }
    rerender(view(next));
    expect(container.querySelector('[data-episode-workbench]')).toBe(frame);
    expect(screen.getByLabelText("显示视频")).toHaveValue("__all__");
    if (mode === "annotation") expect(screen.getByLabelText("Tag 名称 *")).toHaveValue("");
    else {
      expect(screen.getByLabelText(/补充审核意见/)).toHaveValue("");
      expect(screen.getByRole("checkbox", { name: /^标记问题：/ })).not.toBeChecked();
    }
  });

  it.each(["annotation", "tag-review"] as const)("reopens a completed result from %s and enables editing", async mode => {
    const user = userEvent.setup();
    const draft = createVisualAnnotationBundle({ mode: "annotation", cameraCount: 1 });
    let finish!: () => void;
    const reopen = vi.fn(() => new Promise<void>(resolve => { finish = resolve; }));
    const switchMode = vi.fn();
    function Harness() {
      const [reopened, setReopened] = useState(false);
      const bundle = reopened ? draft : { ...draft,
        task: { ...draft.task, status: "APPROVED" as const, approved_revision: draft.task.current_revision },
      };
      return <AnnotationWorkbenchView
        bundle={bundle} dirty={false} mode={mode} renderPanel={panel}
        scope={visualAnnotationScope} tags={draft.draft!.tags}
        permissions={{ hasAnnotationDraft: true, canCreate: false, canEdit: reopened,
          canSave: reopened, canSubmit: reopened, canReview: false, canRevise: reopened, canReopen: !reopened }}
        onReopenAnnotation={async () => { await reopen(); setReopened(true); }}
        onSwitchMode={switchMode} onReview={async () => {}} onSave={async () => {}}
        onSubmit={async () => {}} onTagsChange={() => {}}
      />;
    }
    render(<Harness />);
    expect(workspaceTab("查看")).toHaveAttribute("aria-selected", "true");
    expect(screen.queryByRole("button", { name: "保存修改" })).toBeNull();
    await user.dblClick(screen.getByRole("button", { name: "修改标注" }));
    expect(reopen).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: "修改标注" })).toBeDisabled();
    await act(async () => finish());
    await waitFor(() => expect(workspaceTab("标注")).toHaveAttribute("aria-selected", "true"));
    expect(screen.getByRole("button", { name: "保存修改" })).toBeVisible();
    expect(screen.queryByRole("button", { name: "修改标注" })).toBeNull();
    if (mode === "tag-review") expect(switchMode).toHaveBeenCalledWith("annotation");
  });

  it.each(["annotation", "tag-review"] as const)(
    "keeps ordinary wheels available for page scrolling in %s while allowing modified model zoom",
    (mode) => {
      renderWorkbench({ cameraCount: 4, mode });
      const pose = screen.getByLabelText("机器人姿态同步视图");
      const canvas = document.createElement("canvas");
      pose.append(canvas);
      // Emulate the native wheel listener installed by OrbitControls.
      const zoom = vi.fn((event: WheelEvent) => event.preventDefault());
      canvas.addEventListener("wheel", zoom);

      expect(
        canvas.dispatchEvent(
          new WheelEvent("wheel", {
            bubbles: true,
            cancelable: true,
            deltaY: 120,
          }),
        ),
      ).toBe(true);
      expect(zoom).not.toHaveBeenCalled();

      for (const modifier of ["ctrlKey", "metaKey"]) {
        expect(
          canvas.dispatchEvent(
            new WheelEvent("wheel", {
              bubbles: true,
              cancelable: true,
              deltaY: 120,
              [modifier]: true,
            }),
          ),
        ).toBe(false);
      }
      expect(zoom).toHaveBeenCalledTimes(2);
    },
  );

  it("places work modes above the three-column body and keeps camera tools local", () => {
    renderWorkbench({ cameraCount: 4, mode: "tag-review" });

    const workspace = screen.getByLabelText("页面工作模式与操作");
    const media = screen.getByLabelText("相机与同步信号");
    expect(
      within(workspace).getByRole("tablist", { name: "数据标注工作模式" }),
    ).toBeVisible();
    expect(within(media).queryByRole("tablist")).not.toBeInTheDocument();
    expect(within(media).getByLabelText("显示视频")).toBeVisible();
    expect(
      within(workspace).queryByLabelText("显示视频"),
    ).not.toBeInTheDocument();
  });

  it("explains read-only access without offering a create step when the task cannot be claimed", async () => {
    const user = userEvent.setup();
    const { onCreateAnnotation } = renderWorkbench({
      cameraCount: 1,
      noDraft: true,
      permissions: {
        canCreate: false,
        annotationUnavailableReason: "该标注任务已由其他标注人员领取。",
        readOnlyReason: "该标注任务已由其他标注人员领取。",
        reviewUnavailableReason: "创建并提交标注后才能进入审核。",
        revisionUnavailableReason: "标注草稿尚未就绪。",
      },
    });

    const view = workspaceTab("查看");
    const annotation = workspaceTab("标注");
    const review = workspaceTab("Tag 审核");
    expect(view).toHaveAttribute("aria-selected", "true");
    expect(annotation).toHaveAttribute("aria-disabled", "true");
    expect(review).toHaveAttribute("aria-disabled", "true");
    expect(screen.getByText("查看模式")).toBeVisible();
    expect(screen.queryByRole("button", { name: "创建标注" })).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "保存修改" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "提交审核" }),
    ).not.toBeInTheDocument();

    annotation.focus();
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "该标注任务已由其他标注人员领取。",
    );
    await user.click(annotation);
    expect(view).toHaveAttribute("aria-selected", "true");
    expect(screen.getAllByText("该标注任务已由其他标注人员领取。").length).toBeGreaterThan(0);
    expect(onCreateAnnotation).not.toHaveBeenCalled();
  });

  it("automatically prepares the task once in StrictMode and enables annotation when the draft arrives", async () => {
    const fullBundle = createVisualAnnotationBundle({
      mode: "annotation",
      cameraCount: 1,
    });
    const emptyBundle = bundleWithoutDraft(fullBundle);
    let finishCreate: (() => void) | undefined;
    const createRequest = vi.fn(
      () =>
        new Promise<void>((resolvePromise) => {
          finishCreate = resolvePromise;
        }),
    );

    function CreateHarness(): JSX.Element {
      const [created, setCreated] = useState(false);
      const bundle = created ? fullBundle : emptyBundle;
      return (
        <AnnotationWorkbenchView
          bundle={bundle}
          dirty={false}
          mode="annotation"
          permissions={{
            hasAnnotationDraft: created,
            canCreate: !created,
            canEdit: created,
            canSave: created,
            canSubmit: created,
            canReview: false,
            canRevise: created,
            annotationUnavailableReason: "正在准备标注。",
          }}
          renderPanel={panel}
          scope={visualAnnotationScope}
          tags={bundle.draft?.tags ?? []}
          onCreateAnnotation={async () => {
            await createRequest();
            setCreated(true);
          }}
          onReview={() => Promise.resolve()}
          onSave={() => Promise.resolve()}
          onSubmit={() => Promise.resolve()}
          onTagsChange={() => undefined}
        />
      );
    }

    render(<StrictMode><CreateHarness /></StrictMode>);
    expect(createRequest).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("button", { name: "创建标注" })).not.toBeInTheDocument();
    expect(screen.getByText("正在准备标注…")).toBeVisible();
    expect(workspaceTab("标注")).toHaveAttribute("aria-selected", "true");
    expect(screen.getByLabelText("Tag 名称 *", { selector: "#manual-tag-label" })).toBeDisabled();

    await act(async () => finishCreate?.());
    await waitFor(() =>
      expect(workspaceTab("标注")).toHaveAttribute("aria-selected", "true"),
    );
    expect(screen.getByRole("heading", { name: "多级 Tag" })).toBeVisible();
    expect(screen.getByLabelText("Tag 名称 *", { selector: "#manual-tag-label" })).toBeEnabled();
    expect(createRequest).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("正在准备标注…")).not.toBeInTheDocument();
  });

  it("offers a retry after automatic preparation fails without looping or discarding the page", async () => {
    const user = userEvent.setup();
    const onCreateAnnotation = vi.fn().mockRejectedValueOnce(new Error("准备标注暂时失败")).mockResolvedValue(undefined);
    renderWorkbench({ cameraCount: 1, noDraft: true, onCreateAnnotation });
    expect(await screen.findByText(/准备标注暂时失败；当前数据已保留/u)).toBeVisible();
    expect(onCreateAnnotation).toHaveBeenCalledOnce();
    expect(screen.queryByRole("button", { name: "创建标注" })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "重试进入标注" }));
    expect(onCreateAnnotation).toHaveBeenCalledTimes(2);
  });

  it("enters annotation when edit permission arrives late and still allows explicitly viewing", async () => {
    const user = userEvent.setup();
    const bundle = createVisualAnnotationBundle({ mode: "annotation", cameraCount: 1 });
    function Harness() {
      const [ready, setReady] = useState(false);
      return <>
        <button onClick={() => setReady(true)}>完成加载</button>
        <AnnotationWorkbenchView bundle={bundle} dirty={false} mode="annotation" renderPanel={panel}
          scope={visualAnnotationScope} tags={bundle.draft!.tags}
          permissions={{ hasAnnotationDraft: ready, canCreate: false, canEdit: ready, canSave: ready,
            canSubmit: ready, canReview: false, canRevise: ready }}
          onReview={async () => {}} onSave={async () => {}} onSubmit={async () => {}} onTagsChange={() => {}} />
      </>;
    }
    render(<Harness />);
    expect(workspaceTab("查看")).toHaveAttribute("aria-selected", "true");
    await user.click(screen.getByRole("button", { name: "完成加载" }));
    expect(workspaceTab("标注")).toHaveAttribute("aria-selected", "true");
    expect(screen.getByLabelText("Tag 名称 *", { selector: "#manual-tag-label" })).toBeEnabled();
    await user.click(workspaceTab("查看"));
    expect(workspaceTab("查看")).toHaveAttribute("aria-selected", "true");
  });

  it("keeps view mode hard read-only across controls, drag events, and shortcuts", () => {
    const { onCreateAnnotation, onSave, onSubmit, onTagsChange } =
      renderWorkbench({ cameraCount: 1, noDraft: true, permissions: { canCreate: false } });
    const timeline = screen.getByLabelText("共享视频时间轴区域");
    const surface = timeline.querySelector(".viewer-timeline__surface");
    expect(surface).not.toBeNull();

    fireEvent.pointerDown(surface!, { clientX: 20, pointerId: 1 });
    fireEvent.pointerMove(surface!, { clientX: 160, pointerId: 1 });
    fireEvent.pointerUp(surface!, { clientX: 160, pointerId: 1 });
    fireEvent.keyDown(document, { key: "[" });
    fireEvent.keyDown(document, { key: "]" });
    expect(
      screen.queryByRole("button", { name: "设为入点" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "设为出点" }),
    ).not.toBeInTheDocument();

    expect(onTagsChange).not.toHaveBeenCalled();
    expect(onSave).not.toHaveBeenCalled();
    expect(onSubmit).not.toHaveBeenCalled();
    expect(onCreateAnnotation).not.toHaveBeenCalled();
  });

  it("supports roving arrow-key mode changes and skips locked modes", async () => {
    const user = userEvent.setup();
    renderWorkbench({ cameraCount: 1 });
    const annotation = workspaceTab("标注");
    annotation.focus();
    await user.keyboard("{ArrowLeft}");
    expect(workspaceTab("查看")).toHaveAttribute("aria-selected", "true");
    await user.keyboard("{ArrowRight}");
    expect(annotation).toHaveAttribute("aria-selected", "true");
    expect(annotation).toHaveFocus();
  });

  it("protects dirty mode changes with continue, discard, and save choices", async () => {
    const user = userEvent.setup();
    const onDiscardChanges = vi.fn();
    let finishSave: (() => void) | undefined;
    const onSave = vi.fn(
      () =>
        new Promise<void>((resolvePromise) => {
          finishSave = resolvePromise;
        }),
    );
    renderWorkbench({
      cameraCount: 1,
      dirty: true,
      onDiscardChanges,
      onSave,
    });

    await user.click(workspaceTab("查看"));
    let dialog = screen
      .getByRole("button", { name: "继续编辑" })
      .closest('[role="dialog"]') as HTMLElement;
    expect(dialog).not.toBeNull();
    expect(
      within(dialog).getByRole("button", { name: "继续编辑" }),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByRole("button", { name: "放弃修改" }),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByRole("button", { name: "保存后切换" }),
    ).toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "继续编辑" }));
    expect(workspaceTab("标注")).toHaveAttribute("aria-selected", "true");

    await user.click(workspaceTab("查看"));
    dialog = screen
      .getByRole("button", { name: "继续编辑" })
      .closest('[role="dialog"]') as HTMLElement;
    expect(dialog).not.toBeNull();
    await user.click(within(dialog).getByRole("button", { name: "放弃修改" }));
    expect(onDiscardChanges).toHaveBeenCalledOnce();
    expect(workspaceTab("查看")).toHaveAttribute("aria-selected", "true");

    await user.click(workspaceTab("标注"));
    await user.click(workspaceTab("数据修订"));
    dialog = screen
      .getByRole("button", { name: "继续编辑" })
      .closest('[role="dialog"]') as HTMLElement;
    expect(dialog).not.toBeNull();
    await user.click(
      within(dialog).getByRole("button", { name: "保存后切换" }),
    );
    expect(onSave).toHaveBeenCalledOnce();
    expect(
      within(dialog).getByRole("button", { name: "保存后切换" }),
    ).toBeDisabled();
    expect(
      within(dialog).getByRole("button", { name: "保存后切换" }),
    ).toHaveAttribute("aria-busy", "true");
    expect(workspaceTab("标注")).toHaveAttribute("aria-selected", "true");
    await act(async () => finishSave?.());
    await waitFor(() =>
      expect(workspaceTab("数据修订")).toHaveAttribute("aria-selected", "true"),
    );
  });

  it("approves the submitted revision through the explicit approval action", async () => {
    const user = userEvent.setup();
    const { onReview } = renderWorkbench({
      cameraCount: 1,
      mode: "tag-review",
    });
    const workspace = screen.getByLabelText("页面工作模式与操作");
    const dock = screen.getByLabelText("共享视频时间轴区域");
    const submit = within(workspace).getByRole("button", {
      name: "审核通过",
    });
    expect(submit).toBeEnabled();
    expect(
      within(workspace).getAllByRole("button", { name: "审核通过" }),
    ).toHaveLength(1);
    expect(
      within(dock).queryByRole("button", { name: "审核通过" }),
    ).not.toBeInTheDocument();

    await user.click(submit);
    const dialog = screen.getByRole("dialog", { name: "审核通过" });
    expect(dialog).toHaveTextContent("未标记问题");
    await user.click(
      within(dialog).getByRole("button", { name: "确认审核通过" }),
    );
    expect(onReview).toHaveBeenCalledWith("APPROVE", "");
  });

  it("labels a submitted task as pending review and explains how to resume reviewing from view", async () => {
    const user = userEvent.setup();
    renderWorkbench({ cameraCount: 1, mode: "tag-review" });
    await user.click(workspaceTab("查看"));
    const toolbar = screen.getByLabelText("页面工作模式与操作");
    expect(within(toolbar).getByText("待审核", { exact: true })).toBeVisible();
    expect(within(toolbar).queryByText("审核中", { exact: true })).not.toBeInTheDocument();
    expect(within(toolbar).getByText("标注已提交，等待审核。点击“Tag 审核”可检查标注并提交审核结果。")).toBeVisible();
    await user.click(workspaceTab("Tag 审核"));
    expect(within(toolbar).getByRole("button", { name: "审核通过" })).toBeEnabled();
  });

  it("restores review mode when a submitted task becomes reviewable without overriding a later choice to view", async () => {
    const user = userEvent.setup();
    const bundle = createVisualAnnotationBundle({ mode: "tag-review", cameraCount: 1 });
    const baseProps = {
      bundle, dirty: false, mode: "tag-review" as const, scope: visualAnnotationScope,
      tags: bundle.history.revisions.at(-1)!.tags, renderPanel: panel,
      onReview: vi.fn().mockResolvedValue(undefined), onSave: vi.fn().mockResolvedValue(undefined),
      onSubmit: vi.fn().mockResolvedValue(undefined), onTagsChange: vi.fn(),
    };
    const permissions = {
      hasAnnotationDraft: false, canCreate: false, canEdit: false, canSave: false,
      canSubmit: false, canReview: false, canRevise: false,
    };
    const view = render(<AnnotationWorkbenchView {...baseProps} permissions={permissions} />);
    expect(workspaceTab("查看")).toHaveAttribute("aria-selected", "true");
    const ready = { ...permissions, canReview: true };
    view.rerender(<AnnotationWorkbenchView {...baseProps} permissions={ready} />);
    expect(workspaceTab("Tag 审核")).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("button", { name: "审核通过" })).toBeEnabled();
    await user.click(workspaceTab("查看"));
    view.rerender(<AnnotationWorkbenchView {...baseProps} permissions={{ ...ready }} />);
    expect(workspaceTab("查看")).toHaveAttribute("aria-selected", "true");
    expect(baseProps.onReview).not.toHaveBeenCalled();
  });

  it("returns the task for modification with the selected annotation location", async () => {
    const user = userEvent.setup();
    const { onReview } = renderWorkbench({
      cameraCount: 1,
      mode: "tag-review",
    });
    const expand = screen.getByRole("button", { name: "问题与意见" });
    expect(expand).toHaveAttribute("aria-expanded", "false");
    expect(
      screen.queryByRole("checkbox", { name: /^标记问题：/u }),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "标记当前 Tag" })).toBeDisabled();
    await user.click(expand);
    const issue = screen.getByRole("checkbox", { name: /^标记问题：/u });
    await user.click(issue);
    await user.type(
      screen.getByRole("textbox", { name: /^补充审核意见/u }),
      "边界需要重新确认",
    );

    expect(screen.getByText("1 处")).toBeVisible();
    await user.click(expand);
    expect(expand).toHaveAttribute("aria-expanded", "false");
    expect(screen.getByText("1 处问题")).toBeVisible();
    expect(screen.getByText("已填写意见")).toBeVisible();
    expect(screen.getByLabelText(/^补充审核意见/u)).not.toBeVisible();
    await user.click(screen.getByRole("button", { name: "取消当前标记" }));
    expect(screen.getByText("0 处问题")).toBeVisible();
    await user.click(screen.getByRole("button", { name: "标记当前 Tag" }));
    await user.click(expand);
    expect(issue).toBeChecked();
    expect(screen.getByLabelText(/^补充审核意见/u)).toHaveValue(
      "边界需要重新确认",
    );
    await user.click(expand);
    await user.click(screen.getByRole("button", { name: "退回修改" }));
    const dialog = screen.getByRole("dialog", { name: "退回修改" });
    expect(dialog).toHaveTextContent("进入“待修改”");
    await user.click(
      within(dialog).getByRole("button", { name: "确认退回修改" }),
    );
    expect(onReview).toHaveBeenCalledWith(
      "NEEDS_REVISION",
      expect.stringMatching(
        /标注问题：1 处[\s\S]*步区间 \[301, 451\)[\s\S]*边界需要重新确认/u,
      ),
    );
  });

  it("shows a reasoned empty review state instead of disabled review actions", () => {
    renderWorkbench({
      cameraCount: 1,
      mode: "tag-review",
      editable: false,
      permissions: {
        hasAnnotationDraft: false,
        canReview: false,
        reviewUnavailableReason: "标注尚未提交。",
      },
    });
    expect(
      screen.getByText("标注尚未提交。"),
    ).toBeVisible();
    expect(
      screen.queryByRole("button", { name: "提交审核" }),
    ).not.toBeInTheDocument();
  });
});

