// @vitest-environment jsdom

import "@testing-library/jest-dom/vitest";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, useLocation } from "react-router-dom";
import { AnnotationQueuePage, TagReviewQueuePage } from "./AnnotationQueuePage";
import { annotationQueueQueryCodec } from "../../features/annotation/query-codec";
import type { AnnotationQueueStage } from "../../features/annotation/query-codec";
import type { RuntimeAnnotationTask } from "../../features/annotation/runtime/runtime-annotation-adapter";

const { grantedCapabilities, listTasksMock, claimTaskMock, reopenTaskMock } = vi.hoisted(
  () => ({
    grantedCapabilities: new Set<string>(),
    listTasksMock: vi.fn(),
    claimTaskMock: vi.fn(),
    reopenTaskMock: vi.fn(),
  }),
);

vi.mock("../../shared/auth/use-capabilities", async (importOriginal) => {
  const { expandGrantedCapabilities } =
    await importOriginal<typeof import("../../shared/auth/use-capabilities")>();
  return {
    useCapabilities: () => ({
      has: (capability: string) => expandGrantedCapabilities([...grantedCapabilities]).has(capability),
      loading: false,
      failed: false,
    }),
  };
});

vi.mock("../../shared/scope/shell-store", () => ({
  useShellStore: Object.assign((selector: (state: object) => unknown) =>
    selector({
      principal: {
        actorId: "annotator-current",
        displayName: "当前标注员",
        roleIds: [],
      },
      scope: {
        organizationId: "org-fe13",
        projectId: "project-fe13",
        regionCode: "cn-shanghai",
      },
    }), { subscribe: () => () => {} }),
}));

vi.mock(
  "../../features/annotation/runtime/runtime-annotation-adapter",
  async (importOriginal) => {
    const actual =
      await importOriginal<
        typeof import("../../features/annotation/runtime/runtime-annotation-adapter")
      >();
    return {
      ...actual,
      listRuntimeAnnotationTasks: listTasksMock,
      claimRuntimeAnnotationTask: claimTaskMock,
      reopenRuntimeAnnotationTask: reopenTaskMock,
    };
  },
);

function task(
  status: AnnotationQueueStage,
  overrides: Partial<RuntimeAnnotationTask> = {},
): RuntimeAnnotationTask {
  const slug = status.toLocaleLowerCase("en-US");
  const submitted = status === "SUBMITTED";
  return {
    task_id: `task-${slug}`,
    project_id: "project-fe13",
    region_code: "cn-shanghai",
    dataset_id: `dataset-${slug}`,
    dataset_version: 8,
    rollout_id: `rollout-${slug}`,
    base_lance_version: 12,
    base_step_count: 900,
    tag_schema_id: `schema-${slug}`,
    tag_schema_version: 3,
    task_kind: "TAGGING",
    creation_source: "SYSTEM_LANCE",
    source_workflow_id: `ingest/${slug}`,
    assignee_id: status === "DRAFT" ? null : "annotator-current",
    current_revision: submitted ? 2 : 1,
    state_version: 4,
    current_submission_id: submitted ? `submission-${slug}` : null,
    submitted_revision: submitted ? 2 : null,
    submitted_by: submitted ? "annotator-other" : null,
    approved_revision: status === "APPROVED" ? 1 : null,
    approved_review_id: status === "APPROVED" ? `review-${slug}` : null,
    status,
    schema_version: "1",
    etag: `"${slug}-v4"`,
    created_at: "2026-08-20T08:00:00Z",
    updated_at: "2026-08-24T09:30:00Z",
    ...overrides,
  };
}

function CurrentLocation() {
  const location = useLocation();
  return (
    <output aria-label="当前位置">{location.pathname + location.search}</output>
  );
}

function renderQueue(
  mode: "annotation" | "tag-review",
  path = mode === "annotation"
    ? "/annotations/annotate"
    : "/annotations/tag-review",
) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const Component =
    mode === "annotation" ? AnnotationQueuePage : TagReviewQueuePage;
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[path]}>
        <Component />
        <CurrentLocation />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", class {
    observe() {}
    unobserve() {}
    disconnect() {}
  });
  vi.stubGlobal(
    "matchMedia",
    vi.fn().mockImplementation(() => ({
      matches: false,
      addListener: vi.fn(),
      removeListener: vi.fn(),
    })),
  );
  grantedCapabilities.clear();
  grantedCapabilities.add("annotation_task.read");
  grantedCapabilities.add("episode.read");
  listTasksMock.mockReset();
  listTasksMock.mockResolvedValue([]);
  claimTaskMock.mockReset();
  reopenTaskMock.mockReset();
  claimTaskMock.mockResolvedValue(
    task("DRAFT", { assignee_id: "annotator-current" }),
  );
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
});

describe("AnnotationQueuePage status architecture", () => {
  it.each([
    ["DRAFT", "待标注"],
    ["SUBMITTED", "待审核"],
    ["NEEDS_REVISION", "待修改"],
    ["APPROVED", "标注完成"],
  ] as const)(
    "maps backend %s to the %s queue without merging semantics",
    async (status, label) => {
      listTasksMock.mockResolvedValue([task(status)]);
      const query = status === "DRAFT" ? "" : `?stage=${status}`;
      renderQueue("annotation", `/annotations/annotate${query}`);

      const statusNavigation = await screen.findByRole("navigation", {
        name: "标注任务状态",
      });
      const selected = within(statusNavigation.parentElement!).getByRole(
        "link",
        { name: new RegExp(`^${label}，`) },
      );
      expect(selected).toHaveAttribute("aria-current", "page");
      const table = screen.getByRole("table", {
        name: `${label}任务列表`,
      });
      expect(within(table).getByText(label)).toBeVisible();
    },
  );

  it("applies the update interval before pagination and preserves it across stages", async () => {
    listTasksMock.mockResolvedValue([
      task("DRAFT", { display_label: "Inside" }),
      task("DRAFT", { task_id: "task-end", display_label: "Exclusive end", updated_at: "2026-08-25T00:00:00Z" }),
    ]);
    renderQueue("annotation", "/annotations/annotate?from=2026-08-24T09:30:00Z&to=2026-08-25T00:00:00Z");
    expect(await screen.findByText("Inside")).toBeVisible();
    expect(screen.queryByText("Exclusive end")).toBeNull();
    expect(screen.getByRole("link", { name: /^待审核，/ })).toHaveAttribute("href", expect.stringContaining("from="));
  });

  it("does not expose rejected submissions as a task queue", async () => {
    listTasksMock.mockResolvedValue([task("REJECTED")]);
    renderQueue("annotation");

    await screen.findByRole("navigation", { name: "标注任务状态" });
    expect(
      screen.queryByRole("link", { name: /^已拒绝，/ }),
    ).not.toBeInTheDocument();
  });

  it("defaults /annotations/annotate to DRAFT and the historical tag-review route to SUBMITTED", async () => {
    renderQueue("annotation");
    expect(
      await screen.findByRole("link", {
        name: /^待标注，.*当前队列$/,
      }),
    ).toHaveAttribute("aria-current", "page");
    cleanup();

    renderQueue("tag-review");
    expect(
      await screen.findByRole("link", {
        name: /^待审核，.*当前队列$/,
      }),
    ).toHaveAttribute("aria-current", "page");
  });

  it("round-trips only legal stage values through the query codec", () => {
    const approved = annotationQueueQueryCodec.parse("?stage=APPROVED&q=robot");
    expect(approved.stage).toBe("APPROVED");
    expect(annotationQueueQueryCodec.build(approved)).toContain(
      "stage=APPROVED",
    );
    expect(
      annotationQueueQueryCodec.parse("?stage=PUBLISH_PENDING").stage,
    ).toBe("DRAFT");
    expect(
      annotationQueueQueryCodec.parse("?stage=invalid", false, "SUBMITTED")
        .stage,
    ).toBe("SUBMITTED");
  });

  it("exposes stage deep links and keeps revisions as a separate record entry", async () => {
    renderQueue("annotation");

    expect(
      await screen.findByRole("link", { name: /^待审核，/ }),
    ).toHaveAttribute("href", "/annotations/annotate?stage=SUBMITTED");
    expect(screen.getByRole("link", { name: "修订记录" })).toHaveAttribute(
      "href",
      "/annotations/revisions",
    );
    expect(screen.queryByRole("link", { name: "Tag 审核" })).toBeNull();
    expect(screen.queryByRole("link", { name: "数据修订" })).toBeNull();
  });

  it("does not expose publishing as an annotation task state", async () => {
    listTasksMock.mockResolvedValue([
      task("APPROVED"),
      task("APPROVED", { task_id: "task-approved-2" }),
    ]);
    renderQueue("annotation", "/annotations/annotate?stage=APPROVED");

    expect(
      await screen.findByRole("link", { name: /^标注完成，.*2 项/u }),
    ).toHaveAttribute("aria-current", "page");
    expect(screen.queryByText(/待发布/u)).toBeNull();
    expect(screen.queryByText("流程边界")).toBeNull();
  });

  it.each(["annotator-current", "annotator-other"])(
    "shows view-only submission by %s without annotation.review",
    async (submittedBy) => {
      listTasksMock.mockResolvedValue([
        task("SUBMITTED", { submitted_by: submittedBy }),
      ]);
      renderQueue("tag-review");

      expect(
        await screen.findByRole("link", { name: "查看提交" }),
      ).toHaveAttribute("href", "/annotations/tag-review/task-submitted");
      expect(screen.queryByRole("link", { name: "开始审核" })).toBeNull();
    },
  );

  it.each(["annotator-current", "annotator-other"])(
    "allows reviewing submissions by %s with annotation.review",
    async (submittedBy) => {
      grantedCapabilities.add("annotation.review");
      listTasksMock.mockResolvedValue([
        task("SUBMITTED", { submitted_by: submittedBy }),
      ]);
      renderQueue("tag-review");

      expect(
        await screen.findByRole("link", { name: "开始审核" }),
      ).toHaveAttribute("href", "/annotations/tag-review/task-submitted");
    },
  );

  it.each([
    [
      "DRAFT",
      "/annotations/annotate",
      { assignee_id: null },
      ["annotation_task.claim"],
      "进入标注",
    ],
    [
      "DRAFT",
      "/annotations/annotate",
      { assignee_id: "annotator-current" },
      ["annotation.edit", "annotation_draft.edit"],
      "继续标注",
    ],
    [
      "NEEDS_REVISION",
      "/annotations/annotate?stage=NEEDS_REVISION",
      { assignee_id: "annotator-current" },
      ["annotation.edit", "annotation_draft.edit"],
      "修改标注",
    ],
    ["REJECTED", "/annotations/annotate?stage=REJECTED", {}, [], "查看驳回"],
    ["APPROVED", "/annotations/annotate?stage=APPROVED", {}, [], "查看结果"],
  ] as const)(
    "derives the %s operation from status, assignment and capabilities",
    async (status, path, overrides, capabilities, label) => {
      for (const capability of capabilities)
        grantedCapabilities.add(capability);
      listTasksMock.mockResolvedValue([task(status, overrides)]);
      renderQueue("annotation", path);

      expect(
        await screen.findByRole(label === "进入标注" ? "button" : "link", {
          name: label,
        }),
      ).toBeVisible();
    },
  );

  it("keeps an empty queue inside the task container with a recovery path", async () => {
    renderQueue("annotation");

    expect(await screen.findByText("待标注队列为空")).toBeVisible();
    expect(screen.getByRole("button", { name: "重新检查队列" })).toBeVisible();
  });
});

describe("AnnotationQueuePage row entry", () => {
  it("keeps viewing read-only and reopens a completed task once from its edit button", async () => {
    for (const capability of ["annotation.edit", "annotation_draft.edit", "annotation.save"])
      grantedCapabilities.add(capability);
    const completed = task("APPROVED");
    listTasksMock.mockResolvedValue([completed]);
    let finish!: () => void;
    reopenTaskMock.mockImplementation(() => new Promise<void>(resolve => { finish = resolve; }));
    const path = "/annotations/annotate?stage=APPROVED";
    renderQueue("annotation", path);
    const edit = await screen.findByRole("button", { name: "修改标注" });
    expect(edit).toBeEnabled();
    expect(screen.getByRole("link", { name: "查看结果" })).toBeVisible();
    expect(reopenTaskMock).not.toHaveBeenCalled();
    fireEvent.click(edit);
    fireEvent.click(edit);
    expect(reopenTaskMock).toHaveBeenCalledTimes(1);
    expect(reopenTaskMock).toHaveBeenCalledWith(expect.objectContaining({ projectId: "project-fe13" }), completed);
    expect(edit).toBeDisabled();
    listTasksMock.mockResolvedValue([task("DRAFT", { task_id: completed.task_id })]);
    await act(async () => finish());
    await waitFor(() => expect(screen.getByLabelText("当前位置").textContent).toBe(
      `/annotations/tasks/${completed.task_id}?returnTo=${encodeURIComponent(path)}`,
    ));
    expect(listTasksMock).toHaveBeenCalledTimes(2);
  });

  it.each(["permission", "assignment"])("disables completed editing without %s", async reason => {
    for (const capability of ["annotation.edit", "annotation_draft.edit", "annotation.save"])
      grantedCapabilities.add(capability);
    if (reason === "permission") grantedCapabilities.delete("annotation.save");
    listTasksMock.mockResolvedValue([task("APPROVED", reason === "assignment" ? { assignee_id: "someone-else" } : {})]);
    renderQueue("annotation", "/annotations/annotate?stage=APPROVED");
    const edit = await screen.findByRole("button", { name: "修改标注" });
    expect(edit).toBeDisabled();
    fireEvent.click(edit);
    expect(reopenTaskMock).not.toHaveBeenCalled();
  });

  it("retains the completed result and reports a failed reopen", async () => {
    for (const capability of ["annotation.edit", "annotation_draft.edit", "annotation.save"])
      grantedCapabilities.add(capability);
    listTasksMock.mockResolvedValue([task("APPROVED")]);
    reopenTaskMock.mockRejectedValue(new Error("任务版本已更新，请刷新后重试。"));
    renderQueue("annotation", "/annotations/annotate?stage=APPROVED");
    fireEvent.click(await screen.findByRole("button", { name: "修改标注" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("任务版本已更新");
    expect(screen.getByLabelText("当前位置")).toHaveTextContent("/annotations/annotate?stage=APPROVED");
    expect(screen.getByRole("link", { name: "查看结果" })).toBeVisible();
  });

  it("claims an unassigned task once from a cell click, then opens it with the queue return location", async () => {
    const draft = task("DRAFT");
    const claimed = task("DRAFT", { assignee_id: "annotator-current" });
    grantedCapabilities.add("annotation_task.claim");
    listTasksMock.mockResolvedValue([draft]);
    let finishClaim!: (value: RuntimeAnnotationTask) => void;
    claimTaskMock.mockReturnValue(
      new Promise<RuntimeAnnotationTask>((resolve) => {
        finishClaim = resolve;
      }),
    );
    const queuePath = "/annotations/annotate?q=rollout-draft";
    renderQueue("annotation", queuePath);

    const row = (
      await screen.findByRole("button", { name: "进入标注" })
    ).closest("tr")!;
    const cell = within(row).getByText("30 秒");
    fireEvent.click(cell);
    fireEvent.click(cell);

    expect(claimTaskMock).toHaveBeenCalledTimes(1);
    expect(claimTaskMock).toHaveBeenCalledWith(
      expect.objectContaining({
        projectId: "project-fe13",
        regionCode: "cn-shanghai",
      }),
      draft,
    );
    expect(row).toHaveAttribute("aria-busy", "true");
    expect(
      within(row).getByRole("button", { name: "正在进入…" }),
    ).toBeDisabled();
    expect(screen.getByLabelText("当前位置").textContent).toBe(queuePath);

    listTasksMock.mockResolvedValue([claimed]);
    await act(async () => finishClaim(claimed));
    await waitFor(() =>
      expect(screen.getByLabelText("当前位置").textContent).toBe(
        `/annotations/tasks/task-draft?returnTo=${encodeURIComponent(queuePath)}`,
      ),
    );
    expect(listTasksMock).toHaveBeenCalledTimes(2);
  });

  it("keeps the queue open when claiming fails and lets the entry button retry", async () => {
    grantedCapabilities.add("annotation_task.claim");
    listTasksMock.mockResolvedValue([task("DRAFT")]);
    claimTaskMock.mockRejectedValueOnce(
      new Error("任务暂时无法领取，请重试。"),
    );
    renderQueue("annotation");

    fireEvent.click(await screen.findByRole("button", { name: "进入标注" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "任务暂时无法领取，请重试。",
    );
    expect(screen.getByLabelText("当前位置").textContent).toBe(
      "/annotations/annotate",
    );
    expect(claimTaskMock).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: "进入标注" }));
    await waitFor(() =>
      expect(screen.getByLabelText("当前位置").textContent).toContain(
        "/annotations/tasks/task-draft?",
      ),
    );
    expect(claimTaskMock).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it.each(["Enter", " "])(
    "opens an assigned row with the %s key without claiming again",
    async (key) => {
      listTasksMock.mockResolvedValue([
        task("DRAFT", { assignee_id: "annotator-current" }),
      ]);
      renderQueue("annotation");

      const row = (
        await screen.findByRole("link", { name: "打开任务" })
      ).closest("tr")!;
      expect(row).toHaveAttribute("tabindex", "0");
      fireEvent.keyDown(row, { key });
      await waitFor(() =>
        expect(screen.getByLabelText("当前位置").textContent).toContain(
          "/annotations/tasks/task-draft?",
        ),
      );
      expect(claimTaskMock).not.toHaveBeenCalled();
    },
  );

  it("opens the submitted row in review and preserves the action link", async () => {
    listTasksMock.mockResolvedValue([task("SUBMITTED")]);
    renderQueue("tag-review");

    const link = await screen.findByRole("link", { name: "查看提交" });
    expect(link).toHaveAttribute(
      "href",
      "/annotations/tag-review/task-submitted",
    );
    fireEvent.click(within(link.closest("tr")!).getByText("30 秒"));
    await waitFor(() =>
      expect(screen.getByLabelText("当前位置").textContent).toBe(
        "/annotations/tag-review/task-submitted",
      ),
    );
    expect(claimTaskMock).not.toHaveBeenCalled();
  });

  it("opens an unassigned task for viewing without claim permission", async () => {
    listTasksMock.mockResolvedValue([task("DRAFT")]);
    renderQueue("annotation");

    const row = (
      await screen.findByRole("button", { name: "查看任务" })
    ).closest("tr")!;
    fireEvent.click(within(row).getByText("30 秒"));
    await waitFor(() =>
      expect(screen.getByLabelText("当前位置").textContent).toContain(
        "/annotations/tasks/task-draft?",
      ),
    );
    expect(claimTaskMock).not.toHaveBeenCalled();
  });

  it("does not claim or open a row without detail read permission", async () => {
    grantedCapabilities.add("annotation_task.claim");
    grantedCapabilities.delete("episode.read");
    listTasksMock.mockResolvedValue([task("DRAFT")]);
    renderQueue("annotation");

    const entry = await screen.findByRole("button", { name: "进入标注" });
    const row = entry.closest("tr")!;
    expect(entry).toBeDisabled();
    expect(row).not.toHaveAttribute("tabindex");
    fireEvent.click(within(row).getByText("30 秒"));
    fireEvent.keyDown(row, { key: "Enter" });
    expect(screen.getByLabelText("当前位置").textContent).toBe(
      "/annotations/annotate",
    );
    expect(claimTaskMock).not.toHaveBeenCalled();
  });
});

describe("AnnotationQueuePage search and authorization semantics", () => {
  it("gives the task search a stable label, name, autocomplete and ellipsis", async () => {
    renderQueue("annotation");

    const search = await screen.findByLabelText(
      "搜索任务、Rollout、Dataset、数据结构或动作标签",
    );
    expect(search).toHaveAttribute("name", "annotation-task-search");
    expect(search).toHaveAttribute("autocomplete", "off");
    expect(search).toHaveAttribute(
      "placeholder",
      "搜索任务 / Rollout / Dataset / 动作标签…",
    );
  });

  it("finds a task by a saved action label within the current stage", async () => {
    listTasksMock.mockResolvedValue([
      task("DRAFT", { display_label: "Episode 1", current_tag_labels: ["左手抓取"] }),
      task("DRAFT", { task_id: "draft-2", display_label: "Episode 2", allowed_tags: ["左手抓取"] }),
      task("APPROVED", { display_label: "Episode 3", current_tag_labels: ["抓取"] }),
    ]);
    renderQueue("annotation");
    await screen.findByText("Episode 2");
    fireEvent.change(screen.getByRole("searchbox"), { target: { value: "抓取" } });
    expect(await screen.findByText("第 1–1 条，共 1 条")).toBeVisible();
    expect(screen.getByText("Episode 1")).toBeVisible();
    expect(screen.queryByText("Episode 2")).toBeNull();
    expect(screen.queryByText("Episode 3")).toBeNull();
  });

  it("keeps the queue unavailable without annotation_task.read", async () => {
    grantedCapabilities.clear();
    renderQueue("annotation");

    expect(
      await screen.findByText("你没有访问此标注资源的权限。"),
    ).toBeVisible();
    expect(screen.queryByRole("navigation")).not.toBeInTheDocument();
  });
});

describe("AnnotationQueuePage pagination", () => {
  function tasks(status: AnnotationQueueStage, count: number) {
    return Array.from({ length: count }, (_, index) =>
      task(status, {
        task_id: `${status}-task-${index + 1}`,
        rollout_id: `${status}-rollout-${index + 1}`,
        assignee_id: "annotator-current",
      }),
    );
  }

  it("sorts the first page by the labels returned with the task list", async () => {
    const rows = tasks("DRAFT", 23).map((row, index) => ({
      ...row, display_label: `任务 30 · Episode ${23 - index}`,
    }));
    listTasksMock.mockResolvedValue(rows);
    renderQueue("annotation", "/annotations/annotate?sort=task_episode");

    const table = await screen.findByRole("table");
    const first = within(table).getAllByRole("row")[1]!;
    expect(within(first).getByRole("rowheader")).toHaveTextContent("任务 30 · Episode 1");
    expect(within(first).getByRole("link")).toHaveAttribute("href", expect.stringContaining("DRAFT-task-23?"));
    fireEvent.click(screen.getByTitle("2"));
    expect(await screen.findByText("任务 30 · Episode 21")).toBeVisible();
  });

  it("filters all pages by collection task and preserves the selection when changing stage", async () => {
    const drafts = tasks("DRAFT", 25).map((row, index) => ({
      ...row,
      collection_task_id: index < 23 ? "capture-24" : "capture-31",
      collection_task_code: index < 23 ? "00000024" : "00000031",
      display_label: `Episode ${index + 1}`,
    }));
    listTasksMock.mockResolvedValue([
      ...drafts,
      task("SUBMITTED", { collection_task_id: "capture-31", collection_task_code: "00000031", display_label: "Review 31" }),
      task("SUBMITTED", { task_id: "review-24", collection_task_id: "capture-24", collection_task_code: "00000024", display_label: "Review 24" }),
    ]);
    renderQueue("annotation", "/annotations/annotate?page=2&sort=task_episode");
    await screen.findByText("第 21–25 条，共 25 条");
    const picker = screen.getByRole("combobox", { name: "采集任务" });
    expect(within(picker).getAllByRole("option")).toHaveLength(3);
    fireEvent.change(picker, { target: { value: "capture-31" } });

    expect(await screen.findByText("第 1–2 条，共 2 条")).toBeVisible();
    expect(screen.getByText("Episode 24")).toBeVisible();
    expect(screen.getByText("Episode 25")).toBeVisible();
    expect(screen.getByLabelText("当前位置")).not.toHaveTextContent("page=");
    const review = screen.getByRole("link", { name: /^待审核，.*1 项/ });
    fireEvent.click(review);
    expect(await screen.findByText("Review 31")).toBeVisible();
    expect(screen.queryByText("Review 24")).toBeNull();
    expect(picker).toHaveValue("capture-31");
    expect(screen.getByRole("combobox", { name: "排序方式" })).toHaveValue("task_episode");
    fireEvent.change(picker, { target: { value: "" } });
    expect(await screen.findByText("Review 24")).toBeVisible();
  });

  it("sorts all pages by upload time in both directions and puts unknown times last", async () => {
    const rows = tasks("DRAFT", 23).map((row, index) => ({
      ...row,
      collection_task_id: "capture-31",
      collection_task_code: "00000031",
      display_label: `Episode ${index + 1}`,
      uploaded_at: index === 0 ? null : `2026-08-${String(index + 1).padStart(2, "0")}T10:00:00Z`,
      updated_at: `2026-09-${String(23 - index).padStart(2, "0")}T10:00:00Z`,
    }));
    listTasksMock.mockResolvedValue(rows);
    renderQueue("annotation", "/annotations/annotate?collectionTaskId=capture-31");
    const table = await screen.findByRole("table");
    const rowHeaders = () => within(table).getAllByRole("rowheader");
    const sort = screen.getByRole("combobox", { name: "排序方式" });
    expect(sort).toHaveValue("uploaded_at_desc");
    expect(rowHeaders()[0]).toHaveTextContent("Episode 23");

    fireEvent.click(screen.getByTitle("2"));
    expect(await screen.findByText("第 21–23 条，共 23 条")).toBeVisible();
    expect(rowHeaders().at(-1)).toHaveTextContent("Episode 1");
    fireEvent.change(sort, { target: { value: "uploaded_at_asc" } });
    expect(await screen.findByText("第 1–20 条，共 23 条")).toBeVisible();
    expect(rowHeaders()[0]).toHaveTextContent("Episode 2");
    expect(screen.queryByText("Episode 1")).toBeNull();
    const queueLocation = screen.getByLabelText("当前位置").textContent!;
    expect(queueLocation).toContain("collectionTaskId=capture-31");
    expect(queueLocation).toContain("sort=uploaded_at_asc");
    expect(within(rowHeaders()[0]!.closest("tr")!).getByRole("link")).toHaveAttribute(
      "href", `/annotations/tasks/DRAFT-task-2?returnTo=${encodeURIComponent(queueLocation)}`,
    );
    fireEvent.click(screen.getByTitle("2"));
    expect(await screen.findByText("第 21–23 条，共 23 条")).toBeVisible();
    expect(rowHeaders()[0]).toHaveTextContent("Episode 22");
    expect(rowHeaders().at(-1)).toHaveTextContent("Episode 1");
    fireEvent.change(sort, { target: { value: "uploaded_at_desc" } });
    expect(await screen.findByText("第 1–20 条，共 23 条")).toBeVisible();
    expect(rowHeaders()[0]).toHaveTextContent("Episode 23");
  });

  it("filters on upload time even when annotation updates fall outside the selected interval", async () => {
    const rows = tasks("DRAFT", 4).map((row, index) => ({
      ...row,
      display_label: `Episode ${index + 1}`,
      updated_at: index === 0 ? "2026-09-10T09:15:00Z" : "2026-09-01T09:15:00Z",
      uploaded_at: [
        "2026-09-01T09:00:00Z", "2026-09-01T10:00:00Z", "2026-08-30T09:15:00Z", null,
      ][index],
    }));
    listTasksMock.mockResolvedValue(rows);
    renderQueue("annotation", "/annotations/annotate?uploadedFrom=2026-09-01T09:00:00Z&uploadedTo=2026-09-01T10:00:00Z");
    expect(await screen.findByText("第 1–1 条，共 1 条")).toBeVisible();
    expect(screen.getByText("Episode 1")).toBeVisible();
    expect(screen.getByRole("link", { name: /^待审核，/ })).toHaveAttribute("href", expect.stringContaining("uploadedFrom="));
  });

  it("selects Beijing upload days and batches within the collection task, including earlier uploads", async () => {
    const user = userEvent.setup();
    const b896 = { batch_number: 896, uploaded_at: "2026-12-01T16:10:00Z" };
    const b897 = { batch_number: 897, uploaded_at: "2026-12-02T16:10:00Z" };
    const b898 = { batch_number: 898, uploaded_at: "2026-12-02T17:00:00Z" };
    const b999 = { batch_number: 999, uploaded_at: "2026-12-03T20:00:00Z" };
    const rows = [ [b896, b897], [b896], [b897], [b898], [b999] ].map((batches, index) => task("DRAFT", {
      task_id: index === 4 ? "f6147724-d277-4966-998e-230f297f35e2" : `annotation-${index}`,
      display_label: `Episode ${index + 1}`,
      collection_task_id: index === 4 ? "collection-30" : "collection-24",
      collection_task_code: index === 4 ? "00000030" : "00000024",
      upload_batches: batches, uploaded_at: batches.at(-1)!.uploaded_at,
    }));
    listTasksMock.mockResolvedValue(rows);
    renderQueue("annotation", "/annotations/annotate?q=24");
    const collection = await screen.findByRole("combobox", { name: "采集任务" });
    expect(collection).toHaveValue("collection-24");
    expect(await screen.findByText("第 1–4 条，共 4 条")).toBeVisible();
    expect(screen.queryByText("Episode 5")).toBeNull();
    const dayPicker = screen.getByRole("combobox", { name: "上传日期（北京时间）" });
    const batchPicker = screen.getByRole("combobox", { name: "上传批次" });
    const option = (label: string) => screen.getByText(label, { selector: ".ant-select-item-option-content" });
    await user.click(dayPicker);
    expect(screen.queryByText("2026-12-04 · 1 个批次")).toBeNull();
    await user.click(option("2026-12-02 · 1 个批次"));
    expect(await screen.findByText("第 1–2 条，共 2 条")).toBeVisible();
    expect(screen.getByText("Episode 1")).toBeVisible();
    expect(screen.getByText("Episode 2")).toBeVisible();
    await user.click(option("2026-12-03 · 2 个批次"));
    expect(await screen.findByText("第 1–4 条，共 4 条")).toBeVisible();
    await user.keyboard("{Escape}");
    await user.click(batchPicker);
    await user.click(option("第 896 次上传 · 2026-12-02"));
    await user.click(option("第 897 次上传 · 2026-12-03"));
    expect(await screen.findByText("第 1–3 条，共 3 条")).toBeVisible();
    expect(screen.getByLabelText("当前位置")).toHaveTextContent("batch=897");
    await user.keyboard("{Escape}");
    await user.click(dayPicker);
    await user.click(option("2026-12-02 · 1 个批次"));
    expect(await screen.findByText("第 1–2 条，共 2 条")).toBeVisible();
    expect(screen.queryByText("Episode 2")).toBeNull();
    expect(screen.getByLabelText("当前位置")).not.toHaveTextContent("batch=896");
    await user.keyboard("{Escape}");
    await user.selectOptions(collection, "collection-30");
    expect(await screen.findByText("Episode 5")).toBeVisible();
    const location = screen.getByLabelText("当前位置");
    expect(location).not.toHaveTextContent("uploadDay=");
    expect(location).not.toHaveTextContent("batch=");
    expect(location).not.toHaveTextContent("q=24");
  });

  it("requires one upload to match the selected batch, date and time range together", async () => {
    const first = { batch_number: 896, uploaded_at: "2026-12-01T17:00:00Z" };
    const second = { batch_number: 897, uploaded_at: "2026-12-02T17:00:00Z" };
    listTasksMock.mockResolvedValue([task("DRAFT", {
      display_label: "Repeated upload", uploaded_at: second.uploaded_at, upload_batches: [first, second],
    })]);
    renderQueue("annotation", "/annotations/annotate?uploadDay=2026-12-03&batch=896&uploadedFrom=2026-12-02T16:00:00Z&uploadedTo=2026-12-03T16:00:00Z");
    expect(await screen.findByText("没有匹配的任务")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "清除筛选" }));
    expect(await screen.findByText("Repeated upload")).toBeVisible();
    expect(screen.getByLabelText("当前位置")).toHaveTextContent(/^\/annotations\/annotate$/);
  });

  it("pages through all tasks, keeps totals and return links, and omits the schema column", async () => {
    listTasksMock.mockResolvedValue(tasks("DRAFT", 45));
    renderQueue("annotation");

    const table = await screen.findByRole("table");
    expect(within(table).getAllByRole("row")).toHaveLength(21);
    expect(screen.queryByRole("columnheader", { name: "标签结构" })).toBeNull();
    expect(screen.getByText("第 1–20 条，共 45 条")).toBeVisible();
    expect(
      screen.getByRole("link", { name: /^待标注，.*45 项/ }),
    ).toBeVisible();

    fireEvent.click(screen.getByTitle("2"));
    const task21 = await within(table).findByRole("row", {
      name: /DRAFT-rollout-21 /,
    });
    expect(within(table).queryByText("DRAFT-rollout-1")).toBeNull();
    expect(screen.getByText("第 21–40 条，共 45 条")).toBeVisible();
    expect(within(task21).getByRole("link")).toHaveAttribute(
      "href",
      "/annotations/tasks/DRAFT-task-21?returnTo=%2Fannotations%2Fannotate%3Fpage%3D2",
    );

    fireEvent.click(screen.getByTitle("3"));
    expect(await screen.findByText("第 41–45 条，共 45 条")).toBeVisible();
    expect(within(table).getAllByRole("row")).toHaveLength(6);
  });

  it("searches across pages and resets pagination when the search or stage changes", async () => {
    listTasksMock.mockResolvedValue([
      ...tasks("DRAFT", 45),
      ...tasks("APPROVED", 25),
    ]);
    renderQueue("annotation", "/annotations/annotate?page=2");

    await screen.findByText("第 21–40 条，共 45 条");
    const search = screen.getByRole("searchbox");
    fireEvent.change(search, { target: { value: "DRAFT-rollout-44" } });
    expect(await screen.findByText("第 1–1 条，共 1 条")).toBeVisible();
    expect(screen.getByText("DRAFT-rollout-44")).toBeVisible();
    fireEvent.change(search, { target: { value: "" } });
    expect(await screen.findByText("第 1–20 条，共 45 条")).toBeVisible();

    fireEvent.click(screen.getByTitle("2"));
    fireEvent.click(screen.getByRole("link", { name: /^标注完成，/ }));
    expect(await screen.findByText("第 1–20 条，共 25 条")).toBeVisible();
    expect(screen.getByText("APPROVED-rollout-1")).toBeVisible();
  });

  it("clamps stale page links to the last page and honors the requested page size", async () => {
    listTasksMock.mockResolvedValue(tasks("DRAFT", 55));
    renderQueue("annotation", "/annotations/annotate?page=999&limit=50");

    const table = await screen.findByRole("table");
    expect(screen.getByText("第 51–55 条，共 55 条")).toBeVisible();
    expect(within(table).getAllByRole("row")).toHaveLength(6);
    fireEvent.click(screen.getByTitle("1"));
    expect(await screen.findByText("第 1–50 条，共 55 条")).toBeVisible();
    expect(within(table).getAllByRole("row")).toHaveLength(51);
  });
});
