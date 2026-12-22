// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import type { BatchJobStatus } from "../../features/model-annotation/api";
import {
  configureRuntime,
  resetRuntimeConfigForTests,
} from "../../shared/config/runtime";
import { useShellStore } from "../../shared/scope/shell-store";
import { Component } from "./page";

vi.mock("../../shared/api/generated/platform-operations", async (importOriginal) => {
  const actual = await importOriginal<
    typeof import("../../shared/api/generated/platform-operations")
  >();
  return {
    runtimeOperations: [
      ...actual.runtimeOperations,
      { method: "GET", path: "/projects/{project_id}/regions/{region_code}/model-annotation/jobs" },
      { method: "POST", path: "/projects/{project_id}/regions/{region_code}/model-annotation/jobs" },
      { method: "POST", path: "/projects/{project_id}/regions/{region_code}/model-annotation/jobs/{job_id}/cancel" },
      { method: "POST", path: "/projects/{project_id}/regions/{region_code}/model-annotation/jobs/{job_id}/retry" },
    ],
  };
});


afterEach(() => {
  cleanup();
  useShellStore.getState().clearSensitiveState();
  resetRuntimeConfigForTests();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

function setupEnv() {
  const scope = {
    organizationId: "org",
    projectId: "project",
    regionCode: "region",
  };
  const caps = ["annotation_task.read", "annotation.save"] as const;
  const store = useShellStore.getState();
  store.setSession(
    { actorId: "alice", displayName: "Alice", roleIds: [] },
    "session-model",
  );
  store.setSessionScopes(
    [
      {
        ...scope,
        regionCodes: ["region"],
        projectWide: false,
        capabilities: [...caps],
      },
    ],
    1,
  );
  store.setScope(scope);
  store.setAuthorization({
    scopeKey: useShellStore.getState().scopeKey,
    roleVersion: "1",
    capabilities: [...caps],
    fetchedAt: new Date().toISOString(),
  });
  configureRuntime({
    apiBaseUrl: "http://localhost/api/v1",
    sseBaseUrl: "http://localhost/api/v1/events",
    buildVersion: "test",
    releaseEnv: "test",
  });
  vi.stubGlobal("matchMedia", () => ({
    matches: false,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  }));
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  );
  const styles = window.getComputedStyle.bind(window);
  vi.spyOn(window, "getComputedStyle").mockImplementation((el) => styles(el));
}

function makeEpisodes() {
  const task = {
    task_id: "anno",
    collection_task_id: "collection-a",
    collection_task_code: "030",
    display_label: "任务 30 · Episode 1",
    project_id: "project",
    region_code: "region",
    dataset_id: "shared",
    data_ref: { identity: { episode_id: "ep-a" } },
    allowed_tags: ["抓取"],
    etag: "rev0",
    current_revision: 0,
    status: "DRAFT",
    assignee_id: "alice",
  };
  const episode = {
    ...task,
    label: task.display_label,
    episode_id: "ep-a",
    tag_count: 0,
    uploads: [{ batch_number: 5, uploaded_at: "2020-02-01T15:00:00Z" }],
  };
  const recent = {
    batch_number: 6,
    uploaded_at: new Date(Date.now() - 3600000).toISOString(),
  };
  return [
    episode,
    {
      ...episode,
      task_id: "second",
      label: "任务 31 · Episode 2",
      episode_id: "ep-b",
      tag_count: 2,
      collection_task_id: "collection-b",
      collection_task_code: "031",
      uploads: [recent],
    },
    {
      ...episode,
      task_id: "blocked",
      label: "任务 30 · Episode 3",
      allowed_tags: [],
      uploads: [recent, ...episode.uploads],
    },
  ];
}

function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <MemoryRouter>
      <QueryClientProvider client={client}>
        <Component />
      </QueryClientProvider>
    </MemoryRouter>,
  );
}

it("keeps selections across filters, filters failed items into the table, and supports single-item retry", async () => {
  setupEnv();
  const episodes = makeEpisodes();
  let jobsList: BatchJobStatus[] = [];
  const createBodies: Record<string, unknown>[] = [];
  const retryBodies: Record<string, unknown>[] = [];

  vi.stubGlobal("fetch", async (input: string, init: RequestInit = {}) => {
    const path = new URL(input).pathname;
    const method = (init.method ?? "GET").toUpperCase();
    if (path.endsWith("/annotation-tag-schemes")) return Response.json([]);
    if (path.endsWith("/annotation-tasks")) return Response.json([]);
    if (path.endsWith("/model-annotation/episodes")) return Response.json(episodes);
    if (path.endsWith("/model-annotation/guides")) {
      return Response.json([
        {
          name: "拿取规范",
          revision: 4,
          instructions: "从接触到松开",
          prompt: "辨认抓取阶段",
        },
      ]);
    }
    if (path.endsWith("/model-annotation/jobs") && method === "GET") {
      return Response.json(jobsList);
    }
    if (path.endsWith("/model-annotation/jobs") && method === "POST") {
      const body = JSON.parse(String(init.body));
      createBodies.push(body);
      const created: BatchJobStatus = {
        job_id: "job-1",
        created_at: 1000,
        updated_at: 1000,
        status: "done",
        method: body.method,
        guide_name: body.guide ?? null,
        guide_revision: body.guide_revision ?? null,
        tag_scheme: body.tag_scheme ?? null,
        total: 2,
        queued: 0,
        running: 0,
        succeeded: 1,
        failed: 1,
        cancelled: 0,
        items: [
          { task_id: "anno", status: "done", revision: 1, added: 3, attempts: 1 },
          {
            task_id: "second",
            status: "failed",
            error: "模型视频标注超时",
            error_code: "MODEL_VIDEO_TIMEOUT",
            attempts: 1,
          },
        ],
      };
      jobsList = [created];
      return Response.json(created, { status: 202 });
    }
    if (path.endsWith("/model-annotation/jobs/job-1/retry") && method === "POST") {
      const body = JSON.parse(String(init.body));
      retryBodies.push(body);
      const prev = jobsList[0]!;
      const updated: BatchJobStatus = {
        ...prev,
        updated_at: 2000,
        succeeded: 2,
        failed: 0,
        items: [
          { task_id: "anno", status: "done", revision: 1, added: 3, attempts: 1 },
          { task_id: "second", status: "done", revision: 2, added: 4, attempts: 2 },
        ],
      };
      jobsList = [updated];
      return Response.json(updated, { status: 202 });
    }
    throw Error(`${method} ${path}`);
  });

  const user = userEvent.setup();
  renderPage();

  async function choose(name: string, value: string | RegExp) {
    await user.click(screen.getByRole("combobox", { name }));
    const option = await screen.findByText(value, {
      selector: ".ant-select-item-option-content",
    });
    await user.click(option);
  }
  const check = (n: number) =>
    screen.queryByRole("checkbox", {
      name: `选择 任务 ${n === 2 ? 31 : 30} · Episode ${n}`,
    });

  expect(
    await screen.findByRole("checkbox", {
      name: "选择 任务 30 · Episode 3",
    }),
  ).toBeDisabled();
  expect(screen.queryByText(/部分数据的采集方案尚未配置可用标签/)).toBeNull();
  expect(screen.queryByText("未配标签")).toBeNull();
  expect(check(3)!.closest("[title]")).toHaveAttribute(
    "title",
    expect.stringContaining("采集方案尚未配置可用标签"),
  );

  await choose("采集任务", "任务 30");
  await user.click(screen.getByRole("button", { name: "未标注" }));
  expect(check(2)).toBeNull();
  await user.click(screen.getByRole("button", { name: "选择全部匹配项" }));
  expect(check(1)).toBeChecked();
  expect(check(3)).not.toBeChecked();
  await user.click(screen.getByRole("button", { name: "重置筛选" }));
  await choose("上传批次", /^批次 5 · /);
  await user.keyboard("{Escape}");
  await user.click(screen.getByPlaceholderText("开始时间"));
  await user.click(await screen.findByText("最近 7 天"));
  expect(check(1)).toBeNull();
  expect(check(3)).toBeNull();
  expect(await screen.findByText("没有符合筛选条件的 Episode")).toBeVisible();
  await user.click(screen.getByRole("button", { name: "重置筛选" }));
  await user.click(screen.getByRole("button", { name: "已有标注" }));
  expect(check(1)).toBeNull();
  await user.click(check(2)!);
  await choose("项目标注规范", "拿取规范");
  expect(screen.getByText("辨认抓取阶段")).toBeVisible();

  await user.click(screen.getByRole("button", { name: "开始模型预标注" }));
  expect(await screen.findByText("最近批次 · 成功 1，失败 1")).toBeVisible();
  expect(createBodies[0]).toMatchObject({
    task_ids: ["anno", "second"],
    method: "sampled_frames",
    guide: "拿取规范",
    guide_revision: 4,
  });

  // Failed item must be sorted to the top of the batch result list.
  const progressSection = screen.getByRole("region", { name: "后台执行进度" });
  const rows = within(progressSection).getAllByRole("listitem");
  const firstRow = rows[0]!;
  expect(firstRow).toHaveTextContent("任务 31 · Episode 2");
  expect(firstRow).toHaveTextContent("模型视频标注超时");
  expect(within(firstRow).getByRole("button", { name: "重试" })).toBeVisible();
  expect(within(firstRow).getByRole("button", { name: "定位" })).toBeVisible();
  expect(within(firstRow).getByRole("link", { name: "查看" })).toHaveAttribute(
    "href",
    "/annotations/tasks/second",
  );

  // Clicking "查看失败数据 (1)" filters the left EpisodePicker table to ONLY the failed item.
  await user.click(within(progressSection).getByRole("button", { name: "查看失败数据 (1)" }));
  const picker = screen.getByRole("region", { name: "Episode 列表" });
  expect(await within(picker).findByText(/当前仅显示：最近批次失败的 1 条数据/)).toBeVisible();
  expect(check(1)).toBeNull();
  expect(check(2)).toBeInTheDocument();
  expect(within(picker).getByText("失败 · 模型视频标注超时")).toBeVisible();

  // "显示全部" restores all rows.
  await user.click(within(picker).getByRole("button", { name: "显示全部" }));
  expect(check(1)).toBeInTheDocument();
  expect(check(2)).toBeInTheDocument();

  // Re-open via the "最近失败 (1)" status tab and retry the failed item directly from the row.
  await user.click(within(picker).getByRole("button", { name: "最近失败 (1)" }));
  expect(check(1)).toBeNull();
  await user.click(within(picker).getByRole("button", { name: "重试" }));
  expect(await screen.findByText("最近批次 · 成功 2，失败 0")).toBeVisible();
  expect(retryBodies).toEqual([{ task_ids: ["second"] }]);
});

it("retries all failed items in a batch with one click", async () => {
  setupEnv();
  const episodes = makeEpisodes();
  let jobsList: BatchJobStatus[] = [
    {
      job_id: "job-timeout",
      created_at: 1000,
      updated_at: 1000,
      status: "done",
      method: "codex_rgb_video",
      total: 2,
      queued: 0,
      running: 0,
      succeeded: 0,
      failed: 2,
      cancelled: 0,
      items: [
        { task_id: "anno", status: "failed", error: "模型视频标注超时", attempts: 1 },
        { task_id: "second", status: "failed", error: "模型视频标注超时", attempts: 1 },
      ],
    },
  ];
  const retryBodies: Record<string, unknown>[] = [];

  vi.stubGlobal("fetch", async (input: string, init: RequestInit = {}) => {
    const path = new URL(input).pathname;
    if (path.endsWith("/annotation-tag-schemes")) return Response.json([]);
    if (path.endsWith("/annotation-tasks")) return Response.json([]);
    if (path.endsWith("/model-annotation/episodes")) return Response.json(episodes);
    if (path.endsWith("/model-annotation/guides")) return Response.json([]);
    if (path.endsWith("/model-annotation/jobs") && (init.method ?? "GET").toUpperCase() === "GET") {
      return Response.json(jobsList);
    }
    if (path.endsWith("/model-annotation/jobs/job-timeout/retry") && (init.method ?? "GET").toUpperCase() === "POST") {
      retryBodies.push(JSON.parse(String(init.body)));
      const prev = jobsList[0]!;
      const updated: BatchJobStatus = {
        ...prev,
        status: "done",
        succeeded: 2,
        failed: 0,
        items: [
          { task_id: "anno", status: "done", revision: 1, added: 2, attempts: 2 },
          { task_id: "second", status: "done", revision: 2, added: 3, attempts: 2 },
        ],
      };
      jobsList = [updated];
      return Response.json(updated, { status: 202 });
    }
    throw Error(`${init.method ?? "GET"} ${path}`);
  });

  const user = userEvent.setup();
  renderPage();
  const retryAll = await screen.findByRole("button", { name: "重试全部失败 (2)" });
  await user.click(retryAll);
  expect(await screen.findByText("最近批次 · 成功 2，失败 0")).toBeVisible();
  expect(retryBodies).toEqual([{}]);
});


it("prioritizes running job, switches between multiple batches, and surfaces job fetch errors", async () => {
  setupEnv();
  const episodes = makeEpisodes();
  const jobsList: BatchJobStatus[] = [
    {
      job_id: "job-done-newer",
      created_at: 2000,
      updated_at: 2000,
      status: "done",
      method: "codex_rgb_video",
      total: 1,
      queued: 0,
      running: 0,
      succeeded: 1,
      failed: 0,
      cancelled: 0,
      items: [{ task_id: "anno", status: "done", revision: 1, added: 2, attempts: 1 }],
    },
    {
      job_id: "job-running",
      created_at: 1900,
      updated_at: 1950,
      status: "running",
      method: "codex_rgb_video",
      total: 2,
      queued: 1,
      running: 1,
      succeeded: 0,
      failed: 0,
      cancelled: 0,
      items: [
        { task_id: "anno", status: "running", attempts: 1 },
        { task_id: "second", status: "queued", attempts: 1 },
      ],
    },
  ];
  vi.stubGlobal("fetch", async (input: string) => {
    const path = new URL(input).pathname;
    if (path.endsWith("/annotation-tag-schemes")) return Response.json([]);
    if (path.endsWith("/annotation-tasks")) return Response.json([]);
    if (path.endsWith("/model-annotation/episodes")) return Response.json(episodes);
    if (path.endsWith("/model-annotation/guides")) return Response.json([]);
    if (path.endsWith("/model-annotation/jobs")) return Response.json(jobsList);
    throw Error(path);
  });

  const user = userEvent.setup();
  const { unmount } = renderPage();
  const progressSection = await screen.findByRole("region", { name: "后台执行进度" });
  expect(within(progressSection).getByText("后台标注 0 / 2")).toBeVisible();

  const switcher = within(progressSection).getByRole("group", { name: "切换标注批次" });
  const buttons = within(switcher).getAllByRole("button");
  expect(buttons).toHaveLength(2);
  await user.click(buttons[0]!);
  expect(within(progressSection).getByText("最近批次 · 成功 1，失败 0")).toBeVisible();
  unmount();

  vi.stubGlobal("fetch", async (input: string) => {
    const path = new URL(input).pathname;
    if (path.endsWith("/annotation-tag-schemes")) return Response.json([]);
    if (path.endsWith("/annotation-tasks")) return Response.json([]);
    if (path.endsWith("/model-annotation/episodes")) return Response.json(episodes);
    if (path.endsWith("/model-annotation/guides")) return Response.json([]);
    if (path.endsWith("/model-annotation/jobs")) {
      return Response.json({ detail: "服务正在重启" }, { status: 503 });
    }
    throw Error(path);
  });

  renderPage();
  expect(
    await screen.findByText(/后台任务状态暂时获取失败，正在自动重试/, {}, { timeout: 10000 }),
  ).toBeVisible();
  expect(screen.getByRole("button", { name: "立即重试" })).toBeVisible();
});
