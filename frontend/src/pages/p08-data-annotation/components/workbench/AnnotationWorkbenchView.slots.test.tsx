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

describe("P08 viewer-slot composition", () => {
  it.each(["annotation", "tag-review"] as const)(
    "keeps the synchronized layout and read-only Tag behavior when %s falls back to viewing",
    async (mode) => {
      const user = userEvent.setup();
      const { onTagsChange, onSave, onReview } = renderWorkbench({
        cameraCount: 4,
        mode,
        editable: false,
      });
      expect(workspaceTab("查看")).toHaveAttribute("aria-selected", "true");
      const pose = screen.getByLabelText("机器人姿态同步视图");
      expect(pose.closest('[data-workspace-mode="view"]')).toHaveAttribute(
        "data-workspace-layout",
        "synchronized",
      );
      expect(
        screen.getByRole("article", { name: "关节位置变化" }),
      ).toBeVisible();
      const cameras = screen.getByLabelText("数据清单相机视图");
      expect(cameras.querySelectorAll(".viewer-panel").length).toBeGreaterThanOrEqual(3);
      expect(cameras.querySelector(".viewer-robot-panel")).toBeNull();
      expect(screen.getAllByRole("slider")).toHaveLength(1);
      expect(screen.queryByLabelText("Tag 名称 *")).not.toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: "问题与意见" }),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: "保存修改" }),
      ).not.toBeInTheDocument();
      const tag = screen.getAllByRole("button", {
        name: /起点同步播放全部视频和关节数据/u,
      })[0]!;
      await user.click(tag);
      await user.keyboard("{Delete}");
      expect(onTagsChange).not.toHaveBeenCalled();
      expect(onSave).not.toHaveBeenCalled();
      expect(onReview).not.toHaveBeenCalled();

      await user.click(screen.getByRole("button", { name: "数据信息" }));
      const drawer = screen.getByRole("dialog", { name: /数据信息/u });
      expect(
        within(drawer).getByRole("heading", { name: "数据查看" }),
      ).toBeVisible();
      expect(within(drawer).getByText("当前数据身份")).toBeVisible();
      await user.click(within(drawer).getByRole("button", { name: /close/i }));
      await waitFor(() =>
        expect(
          screen.queryByRole("dialog", { name: /数据信息/u }),
        ).not.toBeInTheDocument(),
      );
    },
  );

  it.each([true, false])("reports the selected interval using fixed stream timestamps (preset %s)", async (preset) => {
    const user = userEvent.setup();
    const onReportDataIssue = vi
      .fn<(input: DataIssueReportInput) => Promise<void>>()
      .mockResolvedValue();
    const samples = vi.spyOn(logicalApi, "fetchLogicalSamples").mockResolvedValue([{
      sample_id: "frame", sample_index: 0, timestamp_ns: "3211234567", value: {},
      valid: true, repeated: false, source_timestamps_ns: [], time_error_ns: null,
    }]);
    renderWorkbench({
      useLogicalData: true,
      cameraCount: 1,
      onReportDataIssue,
    });
    const timeline = screen.getByRole("slider", { name: /播放位置/u });
    Object.defineProperties(timeline, {
      setPointerCapture: { configurable: true, value: vi.fn() },
      releasePointerCapture: { configurable: true, value: vi.fn() },
      hasPointerCapture: { configurable: true, value: () => true },
    });
    vi.spyOn(timeline, "getBoundingClientRect").mockReturnValue({
      x: 0,
      y: 0,
      left: 0,
      top: 0,
      right: 100,
      bottom: 76,
      width: 100,
      height: 76,
      toJSON: () => ({}),
    });

    fireEvent.pointerDown(timeline, { pointerId: 9, button: 0, clientX: 20 });
    fireEvent.pointerMove(timeline, { pointerId: 9, clientX: 100 });
    fireEvent.pointerUp(timeline, { pointerId: 9, clientX: 100 });

    const reportButton = screen.getByRole("button", {
      name: "报告数据问题",
    });
    expect(reportButton).toBeEnabled();
    await user.click(reportButton);
    const dialog = await screen.findByRole("dialog");
    await waitFor(() =>
      expect(within(dialog).getByText("报告数据问题")).toBeVisible(),
    );
    expect(within(dialog).queryByRole("combobox")).not.toBeInTheDocument();
    if (preset) {
      await user.click(within(dialog).getByRole("button", { name: "画面缺帧" }));
    } else {
      await user.type(within(dialog).getByRole("textbox", { name: "问题说明" }), "自动质检漏掉了这一段连续缺帧。");
      await user.click(within(dialog).getByRole("button", { name: "登记到问题数据" }));
    }

    await waitFor(() => expect(onReportDataIssue).toHaveBeenCalledTimes(1));
    expect(samples).toHaveBeenCalledTimes(1);
    const [, , stream, startStep, endStep] = samples.mock.calls[0]!;
    expect(startStep).toBeGreaterThan(0);
    expect(endStep).toEqual(startStep + 1);
    expect(onReportDataIssue).toHaveBeenCalledWith(
      expect.objectContaining({
        streamRef: stream.stream_id,
        relativeStartNs: "3211234567",
        relativeEndNs: stream.end_ns,
        issueType: preset ? "MISSING_FRAME" : "OTHER",
        severity: "MEDIUM",
        note: preset ? "画面缺帧" : "自动质检漏掉了这一段连续缺帧。",
      }),
    );
    expect(await screen.findByText(/已登记为问题数据/u)).toBeVisible();
  });

  it.each(
    (["annotation", "tag-review"] as const).flatMap((mode) =>
      [0, 1, 4, 8].map((cameraCount) => ({ mode, cameraCount })),
    ),
  )(
    "$mode keeps $cameraCount Manifest cameras on one shared timeline",
    ({ mode, cameraCount }) => {
      const { bundle } = renderWorkbench({ cameraCount, mode });
      const nonDepthCameras = (bundle.manifest?.cameras ?? []).filter(
        (camera) => !camera.encoding?.includes("depth") && !/depth|深度/iu.test(camera.camera_id),
      );
      const expected = nonDepthCameras.length
        ? nonDepthCameras
        : (bundle.manifest?.cameras ?? []);
      const cameraPanels = screen
        .getByLabelText("数据清单相机视图")
        .querySelectorAll(".viewer-panel:not(.viewer-robot-panel)");
      expect(cameraPanels).toHaveLength(expected.length);
      expect(
        Array.from(cameraPanels).map((panel) =>
          panel.getAttribute("aria-label"),
        ),
      ).toEqual(expected.map((camera) => `${camera.camera_id} test panel`));
      expect(
        screen
          .getByLabelText("数据清单相机视图")
          .querySelector(".viewer-robot-panel"),
      ).not.toBeInTheDocument();
      expect(
        screen
          .getByLabelText("机器人姿态同步视图")
          .querySelector(".viewer-robot-panel"),
      ).toBeInTheDocument();
      expect(screen.getAllByRole("slider")).toHaveLength(1);
      expect(
        screen.getByText(
          cameraCount === 0
            ? "无相机数据 · 使用关节曲线与时间切片"
            : `多路视图 · 当前 ${expected.length} 路`,
        ),
      ).toBeInTheDocument();
      expect(
        screen.getByText(/视频、机器人姿态和信号共用时间轴/u),
      ).toBeInTheDocument();
    },
  );

  it("reuses camera, pose and curve panels for review without an audit checklist", async () => {
    const user = userEvent.setup();
    const { bundle, onTagsChange } = renderWorkbench({
      cameraCount: 8,
      mode: "tag-review",
    });
    const cameraPanels = () =>
      screen
        .getByLabelText("数据清单相机视图")
        .querySelectorAll(".viewer-panel:not(.viewer-robot-panel)");
    const selector = screen.getByLabelText("显示视频");
    expect(cameraPanels()).toHaveLength(7);
    expect(selector.querySelectorAll("option")).toHaveLength(9);
    await user.click(screen.getByLabelText("显示深度图"));
    expect(cameraPanels()).toHaveLength(8);
    expect(screen.getAllByRole("slider")).toHaveLength(1);
    expect(
      screen.getByRole("article", { name: "关节位置变化" }),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("机器人姿态同步视图")).toBeInTheDocument();
    expect(screen.queryByText("六项审核清单")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "保存修改" }),
    ).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Tag 名称 *")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "问题与意见" }));
    const issue = screen.getByRole("checkbox", { name: /^标记问题：/u });
    await user.click(issue);
    await user.selectOptions(selector, "__all__");
    expect(cameraPanels()).toHaveLength(8);
    await user.selectOptions(selector, bundle.manifest!.cameras[5]!.camera_id);
    expect(cameraPanels()).toHaveLength(1);
    expect(cameraPanels()[0]).toHaveAttribute(
      "aria-label",
      `${bundle.manifest!.cameras[5]!.camera_id} test panel`,
    );
    await user.selectOptions(selector, "__all__");
    expect(cameraPanels()).toHaveLength(8);
    expect(issue).toBeChecked();
    expect(onTagsChange).not.toHaveBeenCalled();
    await user.click(screen.getByText("当前 Tag 与版本对比"));
    expect(screen.getByText("原始 / 修订差异")).toBeInTheDocument();
  });

  it("keeps a camera media binding stable across unrelated local UI changes", async () => {
    const user = userEvent.setup();
    const observedStreams: unknown[] = [];
    const stablePanel = (context: ViewerPanelRenderContext): JSX.Element => {
      observedStreams.push(context.stream);
      return <article aria-label="稳定媒体面板" />;
    };
    const bundle = createVisualAnnotationBundle({
      mode: "annotation",
      cameraCount: 1,
    });

    render(
      <AnnotationWorkbenchView
        bundle={bundle}
        dirty={false}
        mode="annotation"
        permissions={{
          hasAnnotationDraft: true,
          canCreate: false,
          canEdit: true,
          canSave: true,
          canSubmit: true,
          canReview: false,
          canRevise: true,
        }}
        renderPanel={stablePanel}
        scope={visualAnnotationScope}
        tags={bundle.draft?.tags ?? []}
        onReview={() => Promise.resolve()}
        onSave={() => Promise.resolve()}
        onSubmit={() => Promise.resolve()}
        onTagsChange={() => undefined}
      />,
    );

    const initialStream = observedStreams.at(-1);
    await user.selectOptions(
      screen.getByLabelText("Tag 名称 *", { selector: "#manual-tag-label" }),
      "夹爪闭合",
    );
    await user.click(screen.getByRole("button", { name: "数据信息" }));
    const dataInfoDrawer = screen.getByRole("dialog", { name: /数据信息/u });
    await user.click(
      within(dataInfoDrawer).getByRole("button", { name: /close/i }),
    );

    expect(observedStreams.at(-1)).toBe(initialStream);
  });

  it("filters pending reviews from the annotation sidebar and switches directly", async () => {
    const user = userEvent.setup();
    const onSelectTask = vi.fn<(taskId: string) => void>();
    const { bundle } = renderWorkbench({ cameraCount: 1, onSelectTask });
    const rail = screen.getByRole("complementary", { name: "标注数据切换" });
    await user.click(within(rail).getByRole("radio", { name: "待审核" }).closest("label")!);
    expect(within(rail).getAllByRole("button", { name: /切换到标注数据/u })).toHaveLength(2);
    await user.click(within(rail).getByRole("button", { name: "下一条待审核" }));
    expect(onSelectTask).toHaveBeenCalledWith(bundle.tasks.find(task => task.status === "SUBMITTED")!.task_id);
    await user.click(within(rail).getByRole("radio", { name: "待标注" }).closest("label")!);
    expect(within(rail).getByRole("button", { name: "下一条待标注" })).toBeEnabled();
  });

  it("shows a task rail and preserves the detailed collection drawer", async () => {
    const user = userEvent.setup();
    const onSelectTask = vi.fn<(taskId: string) => void>();
    renderWorkbench({ cameraCount: 4, onSelectTask });

    expect(
      screen.getByRole("complementary", { name: "标注数据切换" }),
    ).toBeVisible();
    expect(screen.queryByLabelText("采集条目导航")).not.toBeInTheDocument();
    const trigger = screen.getByRole("button", { name: "数据信息" });
    expect(trigger).toHaveAttribute("aria-expanded", "false");
    expect(
      screen.queryByRole("dialog", { name: /数据信息/u }),
    ).not.toBeInTheDocument();

    await user.click(trigger);

    expect(trigger).toHaveAttribute("aria-expanded", "true");
    const drawer = screen.getByRole("dialog", { name: /数据信息/u });
    expect(
      within(drawer).getByRole("heading", { name: "采集条目" }),
    ).toBeVisible();
    expect(within(drawer).getAllByText("待标注").length).toBeGreaterThan(0);
    expect(within(drawer).getByText("任务 ID")).toBeVisible();
    expect(within(drawer).getByText("数据结构")).toBeVisible();
    expect(within(drawer).getByText("数据基线")).toBeVisible();
    expect(within(drawer).getByText("区间")).toBeVisible();
    expect(within(drawer).getByText("26,787 步")).toBeVisible();

    await user.click(
      within(drawer).getByRole("button", {
        name: /rollout-2026-08-18-0143/u,
      }),
    );
    expect(onSelectTask).toHaveBeenCalledWith("annotation-task-0143");

    const close = within(drawer).getByRole("button", { name: /close/i });
    close.focus();
    await user.click(close);
    await waitFor(() =>
      expect(
        screen.queryByRole("dialog", { name: /数据信息/u }),
      ).not.toBeInTheDocument(),
    );
    expect(trigger).toHaveFocus();
  });

  it("keeps unsaved tags when navigation is cancelled and saves before switching", async () => {
    const user = userEvent.setup();
    const onSelectTask = vi.fn();
    let finishSave: (() => void) | undefined;
    const onSave = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          finishSave = resolve;
        }),
    );
    renderWorkbench({ cameraCount: 1, dirty: true, onSelectTask, onSave });
    await user.click(screen.getByRole("button", { name: "下一条待标注" }));
    expect(onSelectTask).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "继续标注" }));
    expect(
      screen.queryByRole("dialog", { name: "当前数据有未保存的标注" }),
    ).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "下一条待标注" }));
    const dialog = screen.getByRole("dialog", {
      name: "当前数据有未保存的标注",
    });
    await user.click(
      within(dialog).getByRole("button", { name: "保存后切换" }),
    );
    expect(onSave).toHaveBeenCalledOnce();
    expect(onSelectTask).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "下一条待标注" })).toBeDisabled();
    await act(async () => {
      finishSave?.();
    });
    await waitFor(() =>
      expect(onSelectTask).toHaveBeenCalledWith("annotation-task-0143"),
    );
  });

  it("stays on the current task and displays a save failure in the switch dialog", async () => {
    const user = userEvent.setup();
    const onSelectTask = vi.fn();
    renderWorkbench({
      cameraCount: 1,
      dirty: true,
      onSelectTask,
      onSave: vi.fn().mockRejectedValue(new Error("保存服务暂时不可用")),
    });
    await user.click(screen.getByRole("button", { name: "下一条待标注" }));
    const dialog = screen.getByRole("dialog", {
      name: "当前数据有未保存的标注",
    });
    await user.click(
      within(dialog).getByRole("button", { name: "保存后切换" }),
    );
    expect(
      await within(dialog).findByText(/保存服务暂时不可用/u),
    ).toBeVisible();
    expect(onSelectTask).not.toHaveBeenCalled();
    expect(
      within(dialog).getByRole("button", { name: "继续标注" }),
    ).toBeEnabled();
  });

  it("discards only after explicit selection in the switch dialog", async () => {
    const user = userEvent.setup();
    const onSelectTask = vi.fn();
    const onDiscardChanges = vi.fn();
    const { onSave } = renderWorkbench({
      cameraCount: 1,
      dirty: true,
      onSelectTask,
      onDiscardChanges,
    });
    await user.click(screen.getByRole("button", { name: "下一条" }));
    expect(onDiscardChanges).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "放弃修改并切换" }));
    expect(onDiscardChanges).toHaveBeenCalledOnce();
    expect(onSelectTask).toHaveBeenCalledWith("annotation-task-0143");
    expect(onSave).not.toHaveBeenCalled();
  });
});

