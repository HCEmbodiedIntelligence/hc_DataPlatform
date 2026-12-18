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

describe("P08 submit precheck timing", () => {
  it("does not run or render the precheck during initialization, editing, or save", async () => {
    const user = userEvent.setup();
    const onPreSubmitCheck = vi
      .fn<() => Promise<readonly TagReviewCheckResult[]>>()
      .mockResolvedValue(passedPreSubmitChecks);
    renderWorkbench({ cameraCount: 1, dirty: true, onPreSubmitCheck });

    expect(
      screen.queryByRole("heading", { name: "提交前检查" }),
    ).not.toBeInTheDocument();
    expect(onPreSubmitCheck).not.toHaveBeenCalled();

    await user.selectOptions(
      screen.getByLabelText("Tag 名称 *", { selector: "#manual-tag-label" }),
      "夹爪抓紧",
    );
    expect(onPreSubmitCheck).not.toHaveBeenCalled();
    expect(
      screen.queryByRole("heading", { name: "提交前检查" }),
    ).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "保存修改" }));
    expect(onPreSubmitCheck).not.toHaveBeenCalled();
  });

  it("starts once on submit click, shows loading, then continues to confirmation", async () => {
    const user = userEvent.setup();
    let finishCheck!: (checks: readonly TagReviewCheckResult[]) => void;
    const onPreSubmitCheck = vi.fn(
      () =>
        new Promise<readonly TagReviewCheckResult[]>((resolvePromise) => {
          finishCheck = resolvePromise;
        }),
    );
    let finishSubmit!: () => void;
    const onSubmit = vi.fn(
      () =>
        new Promise<void>((resolvePromise) => {
          finishSubmit = resolvePromise;
        }),
    );
    renderWorkbench({
      cameraCount: 1,
      onPreSubmitCheck,
      onSubmit,
    });

    const submit = screen.getByRole("button", { name: "提交审核" });
    await user.dblClick(submit);

    expect(onPreSubmitCheck).toHaveBeenCalledTimes(1);
    expect(screen.getByText("正在检查当前已保存草稿，请稍候…")).toBeVisible();
    expect(submit).toBeDisabled();
    expect(submit).toHaveAttribute("aria-busy", "true");
    expect(onSubmit).not.toHaveBeenCalled();

    finishCheck(passedPreSubmitChecks);
    const dialog = await screen.findByRole("dialog", {
      name: "确认提交审核？",
    });
    expect(dialog).toHaveTextContent("检查已通过");
    expect(onSubmit).not.toHaveBeenCalled();

    await user.dblClick(
      within(dialog).getByRole("button", { name: "确认提交审核" }),
    );
    expect(onSubmit).toHaveBeenCalledTimes(1);
    finishSubmit();
  });

  it("blocks submission and exposes failure reasons until the user edits", async () => {
    const user = userEvent.setup();
    const onPreSubmitCheck = vi
      .fn<() => Promise<readonly TagReviewCheckResult[]>>()
      .mockResolvedValue(failedPreSubmitChecks);
    const onSubmit = vi.fn<() => Promise<void>>().mockResolvedValue();
    renderWorkbench({ cameraCount: 1, onPreSubmitCheck, onSubmit });

    await user.click(screen.getByRole("button", { name: "提交审核" }));

    expect(
      await screen.findByRole("heading", { name: "提交前检查未通过" }),
    ).toBeVisible();
    expect(
      screen.getByText("annotation-grasp-01 缺少 acts_on 对象关系"),
    ).toBeVisible();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(
      screen.getByLabelText("Tag 名称 *", { selector: "#manual-tag-label" }),
    ).toBeEnabled();
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it("fails closed on a precheck exception and allows an explicit retry", async () => {
    const user = userEvent.setup();
    const onPreSubmitCheck = vi
      .fn<() => Promise<readonly TagReviewCheckResult[]>>()
      .mockRejectedValueOnce(new Error("gateway unavailable"))
      .mockResolvedValueOnce(passedPreSubmitChecks);
    const onSubmit = vi.fn<() => Promise<void>>().mockResolvedValue();
    renderWorkbench({ cameraCount: 1, onPreSubmitCheck, onSubmit });

    await user.click(screen.getByRole("button", { name: "提交审核" }));
    expect(await screen.findByText("提交前检查失败，请稍后重试")).toBeVisible();
    expect(onSubmit).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: "提交审核" }));
    expect(
      await screen.findByRole("dialog", { name: "确认提交审核？" }),
    ).toHaveTextContent("检查已通过");
    expect(onPreSubmitCheck).toHaveBeenCalledTimes(2);
    expect(onSubmit).not.toHaveBeenCalled();
  });
});

it("edits the whole Episode result independently of Tag tools", async () => {
  const onChange = vi.fn();
  renderWorkbench({ cameraCount: 2, onEpisodeOutcomeChange: onChange });
  expect(screen.getByText("成功")).toBeInTheDocument();
  expect(screen.getByRole("combobox", { name: "Episode 结果" })).toHaveAttribute("readonly");
  fireEvent.mouseDown(screen.getByRole("combobox", { name: "Episode 结果" }));
  fireEvent.click(await screen.findByText("失败"));
  expect(onChange).toHaveBeenCalledWith("fail", expect.anything());
});

it.each(["annotation", "tag-review"] as const)("keeps the Episode result read only in %s without edit permission", mode => {
  renderWorkbench({ cameraCount: 2, mode, editable: false, episodeOutcome: "fail", onEpisodeOutcomeChange: vi.fn() });
  expect(screen.getByRole("combobox", { name: "Episode 结果" })).toBeDisabled();
  expect(screen.getByText("失败")).toBeInTheDocument();
});


describe("P08 keyboard save and one-click save-and-submit", () => {
  it("triggers save on Ctrl+S / Cmd+S only when dirty in annotation mode and prevents default", async () => {
    const onSave = vi.fn<() => Promise<void>>().mockResolvedValue();
    renderWorkbench({ cameraCount: 1, dirty: true, onSave });

    const ctrlEvent = new KeyboardEvent("keydown", {
      key: "s",
      ctrlKey: true,
      bubbles: true,
      cancelable: true,
    });
    expect(window.dispatchEvent(ctrlEvent)).toBe(false);
    expect(onSave).toHaveBeenCalledTimes(1);

    await act(async () => {});

    const metaEvent = new KeyboardEvent("keydown", {
      key: "S",
      metaKey: true,
      bubbles: true,
      cancelable: true,
    });
    expect(window.dispatchEvent(metaEvent)).toBe(false);
    await waitFor(() => expect(onSave).toHaveBeenCalledTimes(2));
  });

  it("prevents browser save dialog without calling onSave when clean", () => {
    const onSave = vi.fn<() => Promise<void>>().mockResolvedValue();
    renderWorkbench({ cameraCount: 1, dirty: false, onSave });

    const event = new KeyboardEvent("keydown", {
      key: "s",
      ctrlKey: true,
      bubbles: true,
      cancelable: true,
    });
    expect(window.dispatchEvent(event)).toBe(false);
    expect(onSave).not.toHaveBeenCalled();
  });

  it("saves then runs precheck and opens confirmation on one-click 保存并提交", async () => {
    const user = userEvent.setup();
    const order: string[] = [];
    const onSave = vi.fn<() => Promise<void>>(async () => {
      order.push("save");
    });
    const onPreSubmitCheck = vi.fn<() => Promise<readonly TagReviewCheckResult[]>>(
      async () => {
        order.push("precheck");
        return passedPreSubmitChecks;
      },
    );
    renderWorkbench({
      cameraCount: 1,
      dirty: true,
      onSave,
      onPreSubmitCheck,
    });

    await user.click(screen.getByRole("button", { name: "保存并提交" }));

    expect(
      await screen.findByRole("dialog", { name: "确认提交审核？" }),
    ).toBeVisible();
    expect(order).toEqual(["save", "precheck"]);
  });

  it("stops before precheck when 保存并提交 fails during save", async () => {
    const user = userEvent.setup();
    const onSave = vi.fn().mockRejectedValue(new Error("save failed"));
    const onPreSubmitCheck = vi
      .fn<() => Promise<readonly TagReviewCheckResult[]>>()
      .mockResolvedValue(passedPreSubmitChecks);
    renderWorkbench({
      cameraCount: 1,
      dirty: true,
      onSave,
      onPreSubmitCheck,
    });

    await user.click(screen.getByRole("button", { name: "保存并提交" }));

    expect(
      await screen.findByText(/save failed；当前数据已保留/u),
    ).toBeVisible();
    expect(onPreSubmitCheck).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });
});
