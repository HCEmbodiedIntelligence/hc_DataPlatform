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

describe("P08 hierarchy, capabilities and conflicts", () => {
  it("uses the annotation dock for joint curves instead of Tag summary or automatic annotation", async () => {
    const user = userEvent.setup();
    renderWorkbench({
      cameraCount: 1,
      autoAnnotationPanel: <section aria-label="自动标注测试面板" />,
    });

    expect(screen.getByRole("article", { name: "关节位置变化" })).toBeVisible();
    expect(screen.queryByLabelText("自动标注测试面板")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("当前 Tag 概要")).not.toBeInTheDocument();
    await user.click(workspaceTab("查看"));
    expect(screen.getByRole("article", { name: "关节位置变化" })).toBeVisible();
    expect(screen.queryByLabelText("自动标注测试面板")).not.toBeInTheDocument();
    await user.click(workspaceTab("数据修订"));
    expect(screen.queryByLabelText("自动标注测试面板")).not.toBeInTheDocument();
    await user.click(workspaceTab("标注"));
    expect(screen.getByRole("article", { name: "关节位置变化" })).toBeVisible();
    expect(screen.queryByLabelText("自动标注测试面板")).not.toBeInTheDocument();
  });

  it("switches view, annotation, and immutable history inside one workbench", async () => {
    const user = userEvent.setup();
    const { onOpenRevisions } = renderWorkbench({ cameraCount: 1 });

    await user.click(workspaceTab("查看"));
    expect(screen.getByLabelText("机器人姿态同步视图")).toBeVisible();
    expect(screen.getAllByRole("slider")).toHaveLength(1);
    await user.click(screen.getByRole("button", { name: "数据信息" }));
    // Ant Design uses the same test-only ID for the tab tooltip and drawer.
    const drawer = await screen.findByRole("dialog");
    expect(within(drawer).getByText("数据信息", { exact: true })).toBeVisible();
    expect(screen.getByRole("heading", { name: "数据查看" })).toBeVisible();
    expect(
      screen.getByText(/媒体、数值流和时间轴继续使用同一工作台/u),
    ).toBeVisible();
    expect(screen.getAllByRole("slider")).toHaveLength(1);

    await user.click(within(drawer).getByRole("button", { name: /close/i }));

    await user.click(workspaceTab("标注"));
    expect(screen.getByRole("heading", { name: "多级 Tag" })).toBeVisible();

    await user.click(workspaceTab("数据修订"));
    expect(
      screen.getByRole("heading", { name: "不可变数据修订" }),
    ).toBeVisible();
    expect(
      screen.getByRole("list", { name: "不可变数据修订历史" }),
    ).toBeVisible();
    expect(onOpenRevisions).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: "打开全局修订列表" }));
    expect(onOpenRevisions).toHaveBeenCalledOnce();
  });

  it("offers only the tags selected by the task's scheme", () => {
    renderWorkbench({ cameraCount: 1, allowedTags: ["抓取"] });
    const picker = screen.getByRole("combobox", { name: "Tag 名称 *" });
    expect(within(picker).getAllByRole("option").map((option) => option.textContent))
      .toEqual(["选择方案标签", "抓取"]);
  });

  it("disables Tag creation when the scheme has no tags", () => {
    renderWorkbench({ cameraCount: 1, allowedTags: [] });
    expect(screen.getByRole("combobox", { name: "Tag 名称 *" })).toBeDisabled();
    expect(screen.getByText("请先在标签库配置标注方案")).toBeVisible();
    expect(screen.getByRole("button", { name: "创建 Tag" })).toBeDisabled();
  });

  it("keeps Tag creation to one compact row without manual hierarchy controls", () => {
    renderWorkbench({ cameraCount: 4 });
    expect(
      screen.getByLabelText("Tag 名称 *", { selector: "#manual-tag-label" }),
    ).toHaveRole("combobox");
    expect(screen.getByRole("option", { name: "选择方案标签" })).toBeInTheDocument();
    expect(screen.getByText("拖选后自动分级")).toBeVisible();
    expect(screen.queryByLabelText(/当前 Tag · 共/u)).not.toBeInTheDocument();
    expect(screen.queryByLabelText("父级")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("开始步 *")).not.toBeInTheDocument();
    expect(
      screen.queryByLabelText("结束步（开区间）*"),
    ).not.toBeInTheDocument();
  });

  it("starts every synchronized view from the clicked Tag boundary", async () => {
    const user = userEvent.setup();
    renderWorkbench({ cameraCount: 4 });
    const tag = screen.getByRole("button", {
      name: /从“操作阶段 \/ 抓取动作 \/ 抓取成功”起点同步播放全部视频和关节数据/u,
    });

    await user.click(tag);

    await waitFor(() => expect(tag).toHaveAttribute("aria-current", "time"));
    const currentSeconds = Number.parseFloat(
      screen.getByTestId("viewer-clock-text").getAttribute("title") ?? "0",
    );
    expect(currentSeconds).toBeGreaterThanOrEqual(10.03);
    expect(currentSeconds).toBeLessThan(11);
    expect(screen.getByText(/点击 Tag 从起点同步播放/u)).toBeVisible();
    await user.click(screen.getByRole("button", { name: "暂停" }));
  });

  it.each([
    [600, 700],
    [330, 420],
    [250, 500],
  ])(
    "creates an independent Tag at %i–%i after selecting tag1",
    async (startStep, endStep) => {
      const user = userEvent.setup();
      const bundle = createVisualAnnotationBundle({
        mode: "annotation",
        cameraCount: 1,
      });
      const original = {
        ...bundle.draft!.tags[0]!,
        ...(startStep === 330 ? { start_step: 0, end_step: bundle.task.base_step_count! } : {}),
        label: "tag1",
        path: [bundle.draft!.tags[0]!.tag_id],
      };
      let latestTags: readonly RuntimeAnnotationTag[] = [original];
      function Harness(): JSX.Element {
        const [tags, setTags] = useState(latestTags);
        return (
          <AnnotationWorkbenchView
            bundle={bundle}
            dirty
            mode="annotation"
            renderPanel={panel}
            scope={visualAnnotationScope}
            tags={tags}
            permissions={{
              hasAnnotationDraft: true,
              canCreate: false,
              canEdit: true,
              canSave: true,
              canSubmit: true,
              canReview: false,
              canRevise: true,
            }}
            onReview={() => Promise.resolve()}
            onSave={() => Promise.resolve()}
            onSubmit={() => Promise.resolve()}
            onTagsChange={(next) => {
              latestTags = next;
              setTags(next);
            }}
          />
        );
      }
      render(<Harness />);
      await user.click(screen.getByRole("button", { name: /从“tag1”起点/ }));
      expect(screen.getByLabelText("Tag 名称 *")).toHaveValue("tag1");
      const slider = screen.getByRole("slider", { name: "共享播放位置" });
      vi.spyOn(slider, "getBoundingClientRect").mockReturnValue({
        bottom: 28,
        height: 28,
        left: 0,
        right: 26_787,
        top: 0,
        width: 26_787,
        x: 0,
        y: 0,
        toJSON: () => ({}),
      });
      const dragRange = (target: HTMLElement, start: number, end: number) => {
        fireEvent.pointerDown(target, { button: 0, clientX: start + 0.5, pointerId: 7 });
        fireEvent.pointerMove(target, { clientX: end + 0.5, pointerId: 7 });
        fireEvent.pointerUp(target, { clientX: end + 0.5, pointerId: 7 });
      };
      const selectionBody = () =>
        within(slider).getByRole("button", { name: "拖选新 Tag 区间" });
      dragRange(startStep === 330 ? selectionBody() : slider, startStep, endStep);
      expect(latestTags).toEqual([original]);
      expect(screen.getByLabelText("编辑已有 Tag")).toHaveValue("");
      expect(screen.getByLabelText("Tag 名称 *")).toHaveValue("");
      await user.selectOptions(screen.getByLabelText("Tag 名称 *"), "tag2");
      await user.click(screen.getByRole("button", { name: "创建 Tag" }));
      expect(latestTags).toHaveLength(2);
      expect(latestTags[0]).toMatchObject({
        annotation_id: original.annotation_id,
        label: "tag1",
        start_step: original.start_step,
        end_step: original.end_step,
      });
      expect(latestTags[1]).toMatchObject({
        label: "tag2",
        start_step: startStep,
        end_step: endStep,
      });
      expect(latestTags[1]!.annotation_id).not.toBe(original.annotation_id);
      expect(latestTags[1]!.tag_id).not.toBe(original.tag_id);
      if (startStep === 250) {
        expect(latestTags[0]!.parent_annotation_id).toBe(
          latestTags[1]!.annotation_id,
        );
        expect(latestTags[1]!.parent_annotation_id).toBeNull();
      } else if (startStep === 330) {
        expect(latestTags[1]!.parent_annotation_id).toBe(
          original.annotation_id,
        );
        const child = latestTags[1]!;
        await user.selectOptions(screen.getByLabelText("编辑已有 Tag"), child.annotation_id);
        dragRange(selectionBody(), 350, 380);
        await user.selectOptions(screen.getByLabelText("Tag 名称 *"), "tag3");
        await user.click(screen.getByRole("button", { name: "创建 Tag" }));
        expect(latestTags).toHaveLength(3);
        expect(latestTags.slice(0, 2)).toEqual([original, child]);
        expect(latestTags[2]).toMatchObject({
          label: "tag3",
          start_step: 350,
          end_step: 380,
          parent_annotation_id: child.annotation_id,
          path: [...child.path, latestTags[2]!.tag_id],
        });
      } else {
        expect(latestTags.every((tag) => !tag.parent_annotation_id)).toBe(true);
      }
    },
  );

  it("creates hierarchical Tags, edits their names and intervals, and deletes a parent while keeping its children", async () => {
    const user = userEvent.setup();
    const bundle = createVisualAnnotationBundle({
      mode: "annotation",
      cameraCount: 1,
    });
    let latestTags = bundle.draft?.tags ?? [];

    function ManualTagHarness(): JSX.Element {
      const [tags, setTags] =
        useState<readonly RuntimeAnnotationTag[]>(latestTags);
      return (
        <AnnotationWorkbenchView
          bundle={bundle}
          dirty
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
          renderPanel={panel}
          scope={visualAnnotationScope}
          tags={tags}
          onReview={() => Promise.resolve()}
          onSave={() => Promise.resolve()}
          onSubmit={() => Promise.resolve()}
          onTagsChange={(nextTags) => {
            const mutableTags = [...nextTags];
            latestTags = mutableTags;
            setTags(mutableTags);
          }}
        />
      );
    }

    render(<ManualTagHarness />);
    const slider = screen.getByRole("slider", { name: "共享播放位置" });
    Object.defineProperty(slider, "getBoundingClientRect", {
      value: () => ({
        bottom: 28,
        height: 28,
        left: 0,
        right: 26_787,
        top: 0,
        width: 26_787,
        x: 0,
        y: 0,
        toJSON: () => ({}),
      }),
    });
    Object.defineProperty(slider, "setPointerCapture", { value: vi.fn() });
    const selectSteps = (startStep: number, endStep: number) => {
      fireEvent.pointerDown(slider, {
        button: 0,
        clientX: startStep + 0.5,
        pointerId: 7,
      });
      fireEvent.pointerMove(slider, { clientX: endStep + 0.5, pointerId: 7 });
      fireEvent.pointerUp(slider, { clientX: endStep + 0.5, pointerId: 7 });
    };

    selectSteps(330, 420);
    const rangeStatus = screen.getByText("当前选区").closest('[role="status"]');
    expect(rangeStatus).toHaveTextContent("自动 L2 · 父级 抓取成功");
    await user.selectOptions(
      screen.getByLabelText("Tag 名称 *", { selector: "#manual-tag-label" }),
      "夹爪闭合",
    );
    await user.click(screen.getByRole("button", { name: "创建 Tag" }));

    const parent = latestTags.find(
      (tag) => tag.annotation_id === "annotation-grasp-01",
    );
    const child = latestTags.find((tag) => tag.label === "夹爪闭合");
    expect(child).toMatchObject({
      parent_annotation_id: parent?.annotation_id,
    });
    expect(child?.path).toEqual([...(parent?.path ?? []), child?.tag_id]);

    selectSteps(600, 700);
    expect(rangeStatus).toHaveTextContent("自动 L1");
    await user.selectOptions(
      screen.getByLabelText("Tag 名称 *", { selector: "#manual-tag-label" }),
      "搬运阶段",
    );
    await user.click(screen.getByRole("button", { name: "创建 Tag" }));

    expect(latestTags.find((tag) => tag.label === "搬运阶段")).toMatchObject({
      parent_annotation_id: null,
    });

    const count = latestTags.length;
    await user.selectOptions(
      screen.getByLabelText("编辑已有 Tag"),
      child!.annotation_id,
    );
    const labelInput = screen.getByLabelText("Tag 名称 *", {
      selector: "#manual-tag-label",
    });
    expect(labelInput).toHaveValue("夹爪闭合");
    expect(
      screen.getByRole("button", { name: "应用 Tag 修改" }),
    ).toBeDisabled();
    await user.selectOptions(labelInput, "");
    expect(
      screen.getByRole("button", { name: "应用 Tag 修改" }),
    ).toBeDisabled();
    await user.selectOptions(labelInput, "夹爪抓紧");
    for (const [boundary, step] of [
      ["标注开始", 280],
      ["标注结束", 500],
    ] as const) {
      fireEvent.pointerDown(
        screen.getByRole("button", { name: new RegExp(boundary) }),
        {
          button: 0,
          clientX: step + 0.5,
          pointerId: 7,
        },
      );
      fireEvent.pointerMove(slider, { clientX: step + 0.5, pointerId: 7 });
      fireEvent.pointerUp(slider, { clientX: step + 0.5, pointerId: 7 });
    }
    await user.click(screen.getByRole("button", { name: "应用 Tag 修改" }));
    expect(latestTags).toHaveLength(count);
    expect(
      latestTags.find((tag) => tag.annotation_id === child!.annotation_id),
    ).toEqual({
      ...child,
      label: "夹爪抓紧",
      start_step: 280,
      end_step: 500,
      parent_annotation_id: null,
      path: [child!.tag_id],
    });
    expect(
      screen.getByRole("button", { name: "应用 Tag 修改" }),
    ).toBeDisabled();

    const parentSegment = screen.getByRole("button", {
      name: /从“夹爪抓紧 \/ 抓取成功”起点/u,
    });
    fireEvent.contextMenu(parentSegment, { clientX: 40, clientY: 40 });
    await user.click(screen.getByRole("menuitem", { name: /删除 Tag/u }));
    expect(latestTags).toHaveLength(count - 1);
    expect(
      latestTags.some((tag) => tag.annotation_id === parent!.annotation_id),
    ).toBe(false);
    expect(
      latestTags.find((tag) => tag.annotation_id === child!.annotation_id),
    ).toMatchObject({
      label: "夹爪抓紧",
      parent_annotation_id: null,
      path: [child!.tag_id],
      start_step: 280,
      end_step: 500,
    });
    expect(screen.getByLabelText("Tag 名称 *")).toHaveValue("");
    expect(screen.getByRole("button", { name: "创建 Tag" })).toBeVisible();
    await user.click(screen.getByRole("button", { name: "撤销删除" }));
    expect(latestTags).toHaveLength(count);
    expect(
      latestTags.find((tag) => tag.annotation_id === child!.annotation_id)
        ?.parent_annotation_id,
    ).toBeNull();
    await user.click(
      screen.getByRole("button", {
        name: /从“夹爪抓紧 \/ 抓取成功”起点/u,
      }),
    );
    fireEvent.keyDown(screen.getByLabelText("Tag 名称 *"), { key: "Delete" });
    expect(latestTags).toHaveLength(count);
    fireEvent.keyDown(
      screen.getByRole("button", {
        name: /从“夹爪抓紧 \/ 抓取成功”起点/u,
      }),
      { key: "Delete" },
    );
    expect(latestTags).toHaveLength(count - 1);
  });

  it("cancels edits without mutating Tags and ignores Enter during Chinese composition", async () => {
    const user = userEvent.setup();
    const { onTagsChange } = renderWorkbench({ cameraCount: 1 });
    await user.selectOptions(
      screen.getByLabelText("编辑已有 Tag"),
      "annotation-grasp-01",
    );
    const input = screen.getByLabelText("Tag 名称 *", {
      selector: "#manual-tag-label",
    });
    await user.selectOptions(input, "夹爪抓紧");
    fireEvent.keyDown(input, { key: "Enter", isComposing: true });
    expect(onTagsChange).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "取消编辑 Tag" }));
    expect(screen.getByLabelText("Tag 名称 *")).toHaveValue("");
    expect(onTagsChange).not.toHaveBeenCalled();
  });

  it("becomes read-only when edit capabilities are revoked", () => {
    renderWorkbench({ cameraCount: 1, editable: false });
    expect(screen.getByText("测试：权限已撤销")).toBeInTheDocument();
    expect(workspaceTab("查看")).toHaveAttribute("aria-selected", "true");
    expect(
      screen.queryByRole("button", { name: "保存修改" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "提交审核" }),
    ).not.toBeInTheDocument();
    expect(screen.queryByLabelText("开始步 *")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "设为入点" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "设为出点" }),
    ).not.toBeInTheDocument();
  });

  it("shows a true 409 conflict and keeps writes disabled", () => {
    const error = createDomainError({
      code: "VERSION_CONFLICT",
      problemCode: "ANNOTATION_CONCURRENT_UPDATE",
      message: "If-Match 已过期",
      fieldErrors: [],
      operationErrors: [],
      blockedReasons: [],
      requestId: "request-409",
      retryable: false,
      httpStatus: 409,
    });
    renderWorkbench({ cameraCount: 4, externalError: error });
    expect(screen.getByText("并发版本冲突，写操作已暂停")).toBeInTheDocument();
    expect(screen.getByText(/request-409/u)).toBeInTheDocument();
    expect(workspaceTab("标注")).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("button", { name: "保存修改" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "提交审核" })).toBeDisabled();
    expect(screen.getByLabelText("编辑已有 Tag")).toBeDisabled();
    expect(
      screen.getByLabelText("Tag 名称 *", { selector: "#manual-tag-label" }),
    ).toBeDisabled();
  });

  it("can return a task with only a correction request", async () => {
    const user = userEvent.setup();
    const { onReview } = renderWorkbench({ cameraCount: 1, mode: "tag-review" });
    await user.click(screen.getByRole("button", { name: "退回修改" }));
    const dialog = within(screen.getByRole("dialog", { name: "退回修改" }));
    const confirm = dialog.getByRole("button", { name: "确认退回修改" });
    expect(confirm).toBeDisabled();
    await user.type(dialog.getByRole("textbox", { name: "修改要求" }), "缺少放置 Tag");
    await user.click(confirm);
    expect(onReview).toHaveBeenCalledWith("NEEDS_REVISION", "缺少放置 Tag");
  });

  it("blocks approval while issues are marked and permits returning the task", async () => {
    const user = userEvent.setup();
    renderWorkbench({ cameraCount: 4, mode: "tag-review" });
    const approve = screen.getByRole("button", { name: "审核通过" });
    expect(approve).toBeEnabled();
    await user.click(screen.getByRole("button", { name: "问题与意见" }));
    await user.click(screen.getByRole("checkbox", { name: /^标记问题：/u }));
    expect(approve).toBeDisabled();
    expect(screen.getByRole("button", { name: "退回修改" })).toBeEnabled();
  });

  it("explains invalid state separately from version conflicts and refreshes without losing review notes", async () => {
    const user = userEvent.setup();
    const error = createDomainError({ code: "VERSION_CONFLICT", problemCode: "ANNOTATION_INVALID_STATE",
      message: "only a submitted revision may be reviewed", fieldErrors: [], operationErrors: [], blockedReasons: [],
      requestId: "review-state-request", retryable: false, httpStatus: 409 });
    const onReview = vi.fn().mockRejectedValue(error);
    const onRefresh = vi.fn().mockRejectedValueOnce(new Error("暂时离线")).mockResolvedValue(undefined);
    renderWorkbench({ cameraCount: 1, mode: "tag-review", onReview, onRefresh });
    await user.click(screen.getByRole("button", { name: "问题与意见" }));
    await user.type(screen.getByLabelText(/补充审核意见/), "请检查夹爪标签");
    await user.click(screen.getByRole("button", { name: "退回修改" }));
    await user.click(screen.getByRole("button", { name: "确认退回修改" }));
    expect(await screen.findByText("任务状态已变化")).toBeVisible();
    expect(screen.queryByText("并发版本冲突，写操作已暂停")).not.toBeInTheDocument();
    expect(screen.getByText(/review-state-request/)).toBeVisible();
    expect(screen.getByRole("button", { name: "退回修改" })).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "刷新任务状态" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "刷新任务状态" })).toBeEnabled());
    expect(screen.getByText("任务状态已变化")).toBeVisible();
    expect(screen.getByRole("button", { name: "退回修改" })).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "刷新任务状态" }));
    await waitFor(() => expect(screen.queryByText("任务状态已变化")).not.toBeInTheDocument());
    expect(onRefresh).toHaveBeenCalledTimes(2);
    expect(onReview).toHaveBeenCalledOnce();
    expect(screen.getByLabelText(/补充审核意见/)).toHaveValue("请检查夹爪标签");
  });

  it("saves directly without confirmation and blocks duplicate saves while pending", async () => {
    const user = userEvent.setup();
    let finishSave!: () => void;
    const onSave = vi.fn(() => new Promise<void>((resolve) => { finishSave = resolve; }));
    renderWorkbench({ cameraCount: 1, dirty: true, onSave });
    const save = screen.getByRole("button", { name: "保存修改" });
    const slider = screen.getByRole("slider", { name: "共享播放位置" });
    fireEvent.keyDown(slider, { key: "ArrowRight" });
    await waitFor(() => expect(slider).not.toHaveAttribute("aria-valuenow", "0"));
    const position = slider.getAttribute("aria-valuenow");

    await user.click(save);

    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(onSave).toHaveBeenCalledOnce();
    expect(save).toBeDisabled();
    await user.click(save);
    expect(onSave).toHaveBeenCalledOnce();

    await act(async () => finishSave());
    expect(save).toBeEnabled();
    expect(screen.getByRole("slider", { name: "共享播放位置" })).toBe(slider);
    expect(slider).toHaveAttribute("aria-valuenow", position);
  });

  it("keeps the workbench and edited input available after a direct save fails", async () => {
    const user = userEvent.setup();
    const onSave = vi.fn().mockRejectedValue(new Error("保存服务暂时不可用"));
    renderWorkbench({ cameraCount: 1, dirty: true, onSave });
    const input = screen.getByLabelText("Tag 名称 *", { selector: "#manual-tag-label" });
    await user.selectOptions(input, "搬运阶段");
    await user.click(screen.getByRole("button", { name: "保存修改" }));

    expect(await screen.findByText(/保存服务暂时不可用；当前数据已保留/u)).toBeVisible();
    expect(input).toHaveValue("搬运阶段");
    expect(screen.getByRole("button", { name: "保存修改" })).toBeEnabled();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("restores a selected historical data revision only after explicit confirmation", async () => {
    const user = userEvent.setup();
    const { onRestoreRevision } = renderWorkbench({ cameraCount: 1 });

    await user.click(workspaceTab("数据修订"));
    await user.selectOptions(screen.getByLabelText("回退目标修订"), "1");
    await user.click(screen.getByRole("button", { name: "回退为该修订" }));

    const dialog = screen.getByRole("dialog", { name: "回退标注数据修订" });
    expect(dialog).toHaveTextContent("新的不可变数据修订");
    expect(onRestoreRevision).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: "确认回退为 r1" }));
    expect(onRestoreRevision).toHaveBeenCalledWith(1);
  });

  it("blocks navigation until an immutable restore and authoritative refetch finish", async () => {
    const user = userEvent.setup();
    let finishRestore: (() => void) | undefined;
    const pendingRestore = new Promise<void>((resolvePromise) => {
      finishRestore = resolvePromise;
    });
    const onRestoreRevision = vi.fn(() => pendingRestore);
    const { onOpenRevisions } = renderWorkbench({
      cameraCount: 1,
      onRestoreRevision,
    });

    await user.click(workspaceTab("数据修订"));
    await user.selectOptions(screen.getByLabelText("回退目标修订"), "1");
    await user.click(screen.getByRole("button", { name: "回退为该修订" }));
    await user.click(screen.getByRole("button", { name: "确认回退为 r1" }));

    const revisionHistory = workspaceTab("数据修订");
    expect(revisionHistory).toHaveAttribute("aria-disabled", "true");
    await user.click(revisionHistory);
    expect(onOpenRevisions).not.toHaveBeenCalled();

    finishRestore?.();
    await waitFor(() =>
      expect(revisionHistory).toHaveAttribute("aria-disabled", "false"),
    );
    expect(
      screen.getByRole("heading", { name: "不可变数据修订" }),
    ).toBeVisible();
    await user.click(screen.getByRole("button", { name: "打开全局修订列表" }));
    expect(onOpenRevisions).toHaveBeenCalledOnce();
  });

  it("lets annotators pick an annotation tag scheme and its tags even when capture scheme tags are empty", async () => {
    const user = userEvent.setup();
    const { onTagsChange } = renderWorkbench({
      cameraCount: 1,
      allowedTags: [],
      tagSchemes: [
        { name: "通用抓取方案", description: "", tags: ["接近", "抓取"], instructions: "", prompt: "" },
        { name: "整理桌面方案", description: "", tags: ["推开", "归位"], instructions: "", prompt: "" },
      ],
    });

    const schemePicker = screen.getByRole("combobox", { name: "标注方案" });
    expect(schemePicker).toHaveValue("通用抓取方案");
    const labelPicker = screen.getByRole("combobox", { name: "Tag 名称 *" });
    expect(labelPicker).toBeEnabled();
    expect(within(labelPicker).getAllByRole("option").map((option) => option.textContent))
      .toEqual(["选择方案标签", "接近", "抓取"]);

    await user.selectOptions(schemePicker, "整理桌面方案");
    expect(within(labelPicker).getAllByRole("option").map((option) => option.textContent))
      .toEqual(["选择方案标签", "推开", "归位"]);

    await user.selectOptions(labelPicker, "归位");
    expect(labelPicker).toHaveValue("归位");
    expect(screen.getByRole("button", { name: "创建 Tag" })).toBeDisabled();
    expect(onTagsChange).not.toHaveBeenCalled();
  });

  it("auto-matches a non-first annotation tag scheme from existing episode tags", () => {
    const bundle = createVisualAnnotationBundle({
      mode: "annotation",
      cameraCount: 1,
    });
    const existingLabel = bundle.draft!.tags[0]!.label ?? "抓取成功";
    render(
      <AnnotationWorkbenchView
        bundle={{ ...bundle, task: { ...bundle.task, allowed_tags: [] } }}
        dirty={false}
        mode="annotation"
        renderPanel={panel}
        scope={visualAnnotationScope}
        tagSchemes={[
          { name: "空匹配方案", description: "", tags: [" unrelated "], instructions: "", prompt: "" },
          { name: "匹配方案", description: "", tags: [existingLabel, "结束"], instructions: "", prompt: "" },
        ]}
        tags={bundle.draft!.tags}
        permissions={{
          hasAnnotationDraft: true,
          canCreate: false,
          canEdit: true,
          canSave: true,
          canSubmit: true,
          canReview: false,
          canRevise: true,
        }}
        onReview={() => Promise.resolve()}
        onSave={() => Promise.resolve()}
        onSubmit={() => Promise.resolve()}
        onTagsChange={() => undefined}
      />,
    );

    expect(screen.getByRole("combobox", { name: "标注方案" })).toHaveValue("匹配方案");
    const labelPicker = screen.getByRole("combobox", { name: "Tag 名称 *" });
    expect(within(labelPicker).getAllByRole("option").map((option) => option.textContent))
      .toEqual(["选择方案标签", existingLabel, "结束"]);
  });

  it("preserves the selected annotation tag scheme when selecting and deselecting an existing tag", async () => {
    const user = userEvent.setup();
    renderWorkbench({
      cameraCount: 1,
      allowedTags: ["采集标签"],
      tagSchemes: [
        { name: "方案甲", description: "", tags: ["甲一"], instructions: "", prompt: "" },
        { name: "方案乙", description: "", tags: ["乙一", "乙二"], instructions: "", prompt: "" },
      ],
    });

    const schemePicker = screen.getByRole("combobox", { name: "标注方案" });
    await user.selectOptions(schemePicker, "方案乙");
    expect(schemePicker).toHaveValue("方案乙");

    const existingTagPicker = screen.getByRole("combobox", { name: "编辑已有 Tag" });
    const firstTagOption = within(existingTagPicker)
      .getAllByRole("option")
      .find((option) => (option as HTMLOptionElement).value !== "") as HTMLOptionElement;
    await user.selectOptions(existingTagPicker, firstTagOption.value);
    expect(screen.getByRole("combobox", { name: "标注方案" })).toHaveValue("方案乙");

    await user.click(screen.getByRole("button", { name: "取消编辑 Tag" }));
    expect(screen.getByRole("combobox", { name: "标注方案" })).toHaveValue("方案乙");
    const labelPicker = screen.getByRole("combobox", { name: "Tag 名称 *" });
    expect(within(labelPicker).getAllByRole("option").map((option) => option.textContent))
      .toEqual(["选择方案标签", "乙一", "乙二"]);
  });
});

