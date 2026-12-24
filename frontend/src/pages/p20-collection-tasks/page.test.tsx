// @vitest-environment jsdom

import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ProviderHarness } from "../../app/providers";
import { makeScopeKey } from "../../entities/scope";
import {
  createDomainError,
  type DomainErrorCode,
} from "../../shared/api/domain-error";
import { useShellStore } from "../../shared/scope/shell-store";
import type {
  CollectionTask,
  CollectionTaskGateway,
  CollectionTaskProgress,
} from "../../features/collection-tasks/api";
import { CollectionTaskPage } from "./page";
import { focusManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  configureRuntime,
  resetRuntimeConfigForTests,
} from "../../shared/config/runtime";
import type { components } from "../../shared/api/generated/platform";

// The page tests isolate task HTTP/lifecycle behavior. Shared selection is covered by capture-schemes/flows.test.tsx.
vi.mock("../../features/capture-schemes/components/associations/TaskPlanSelector", async () => {
  const { useEffect } = await import("react");
  return {
    TaskPlanSelector: ({ onChange }: { onChange: (p: unknown) => void }) => {
      useEffect(() => {
        onChange({
          expected_revision: 0,
          scheme: {
            scheme_id: "shared",
            version: 1,
            content_sha256: "a".repeat(64),
          },
        });
      }, [onChange]);
      return <span>已选择测试方案 v1</span>;
    },
  };
});

const scope = {
  organizationId: "org-test",
  projectId: "project-test",
  regionCode: "cn-test",
} as const;

const task: CollectionTask = {
  schema_version: "1",
  collection_task_id: "task-1",
  dataset_id: "dataset_task_test_1",
  organization_id: scope.organizationId,
  project_id: scope.projectId,
  task_code: "00000001",
  name: "透明件抓取采集",
  type: "",
  collection_description: "抓取采集",
  scenario: "透明工件工位",
  description: "覆盖反光与遮挡条件。",
  target: { package_count: 20, duration_seconds: 1200 },
  quality_threshold: 0.9,
  status: "ACTIVE",
};

const progress: CollectionTaskProgress = {
  schema_version: "1",
  collection_task_id: task.collection_task_id,
  organization_id: scope.organizationId,
  project_id: scope.projectId,
  status: "ACTIVE",
  as_of: "2026-08-18T05:30:00Z",
  received_package_count: 8,
  captured_duration_seconds: 600,
  duration_observed_package_count: 5,
  duration_unknown_package_count: 0,
  qc: {
    evaluated_count: 7,
    pass_count: 6,
    risk_count: 1,
    reject_count: 0,
    pending_count: 1,
    pass_rate: { numerator: 6, denominator: 7, value: 6 / 7 },
  },
  attainment: {
    status: "IN_PROGRESS",
    package_count: {
      actual: 8,
      target: 20,
      progress: 0.4,
      status: "IN_PROGRESS",
    },
    duration_seconds: {
      actual: 600,
      target: 1200,
      progress: 0.5,
      status: "IN_PROGRESS",
    },
    quality_threshold: 0.9,
    quality_status: "PENDING_QC",
  },
  observed_sources: {
    device_ids: ["robot-7"],
    camera_ids: ["cam-a"],
    topic_names: [],
  },
};

function makeGateway() {
  return {
    listAssignableDatasets: vi.fn(async () => [
      {
        datasetId: "dataset_shared_night",
        name: "夜班采集",
        folderPath: ["机器人", "G1"],
      },
    ]),
    list: vi.fn(async () => ({ items: [task], next_cursor: null })),
    progress: vi.fn(async () => progress),
    packages: vi.fn(async () => ({
      schema_version: "1" as const,
      collection_task_id: task.collection_task_id,
      organization_id: task.organization_id,
      project_id: task.project_id,
      as_of: "2026-08-26T12:00:00Z",
      items: [],
    })),
    detail: vi.fn(async () => ({ task, etag: '"v1"' })),
    create: vi.fn(async (_scope, command, _idempotencyKey: string) => ({
      ...task,
      name: command.name,
      type: command.type ?? "",
      scenario: command.scenario,
      description: command.description,
      target: command.target ?? null,
      quality_threshold: command.quality_threshold ?? null,
    })),
    update: vi.fn(async (_scope, _taskId, command) => ({
      ...task,
      ...command,
    })),
    close: vi.fn(async () => ({ ...task, status: "CLOSED" as const })),
    cancel: vi.fn(async () => ({ ...task, status: "CANCELLED" as const })),
    delete: vi.fn(async () => ({
      status: "DELETED",
      deleted_objects: 3,
      deleted_bytes: 1024,
    })),
    reopen: vi.fn(async () => ({ ...task, status: "ACTIVE" as const })),
  } satisfies CollectionTaskGateway;
}

it("permanently deletes task data only after confirmation and retains the retry identity", async () => {
  const gateway = makeGateway();
  gateway.delete.mockRejectedValueOnce(new Error("storage unavailable"));
  const user = userEvent.setup();
  renderPage(gateway);
  await screen.findByText(task.name);
  await chooseTaskAction(user, "删除任务及数据");
  await waitFor(() =>
    expect(screen.getByText("永久删除任务及全部数据？")).toBeVisible(),
  );
  expect(gateway.delete).not.toHaveBeenCalled();
  await user.click(screen.getByRole("button", { name: "永久删除任务及数据" }));
  await waitFor(() => expect(gateway.delete).toHaveBeenCalledTimes(1));
  await screen.findByRole("alert");
  await user.click(screen.getByRole("button", { name: "永久删除任务及数据" }));
  await waitFor(() => expect(gateway.delete).toHaveBeenCalledTimes(2));
  expect(gateway.delete.mock.calls[1]).toEqual(gateway.delete.mock.calls[0]);
  expect(gateway.delete).toHaveBeenCalledWith(
    scope,
    task.collection_task_id,
    '"v1"',
    expect.stringMatching(/^delete-/u),
  );
  await screen.findByText("采集任务及数据已删除");
});

it("reloads the task version after a deletion conflict and shows deletion while pending", async () => {
  const gateway = makeGateway();
  gateway.detail
    .mockResolvedValueOnce({ task, etag: '"v1"' })
    .mockResolvedValueOnce({ task, etag: '"v2"' });
  let finishDeletion!: (
    result: Awaited<ReturnType<CollectionTaskGateway["delete"]>>,
  ) => void;
  gateway.delete
    .mockRejectedValueOnce(
      createDomainError({
        code: "PRECONDITION_FAILED",
        problemCode: "ETAG_MISMATCH",
        message: "The resource changed after it was read.",
        fieldErrors: [],
        operationErrors: [],
        blockedReasons: [],
        requestId: "delete-conflict",
        retryable: false,
        httpStatus: 412,
      }),
    )
    .mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finishDeletion = resolve;
        }),
    );
  const user = userEvent.setup();
  renderPage(gateway);
  await screen.findByText(task.name);
  await chooseTaskAction(user, "删除任务及数据");
  await user.click(screen.getByRole("button", { name: "永久删除任务及数据" }));
  expect(await screen.findByText("任务删除未完成")).toBeVisible();
  expect(gateway.delete).toHaveBeenCalledTimes(1);
  await user.click(screen.getByRole("button", { name: "重新加载并删除" }));
  await waitFor(() => expect(gateway.delete).toHaveBeenCalledTimes(2));
  expect(gateway.detail).toHaveBeenCalledTimes(2);
  expect(gateway.delete).toHaveBeenNthCalledWith(
    2,
    scope,
    task.collection_task_id,
    '"v2"',
    expect.stringMatching(/^delete-/u),
  );
  expect(
    await screen.findByRole("button", { name: /正在删除…/u }),
  ).toBeDisabled();
  expect(gateway.close).not.toHaveBeenCalled();
  await act(async () =>
    finishDeletion({ status: "DELETED", deleted_objects: 0, deleted_bytes: 0 }),
  );
  expect(await screen.findByText("采集任务及数据已删除")).toBeVisible();
});

function renderPage(
  gateway: CollectionTaskGateway,
  capabilityOverride: "manage" | "read-only" | null = "manage",
  initialEntry = "/collection-tasks",
) {
  return render(
    <ProviderHarness>
      <MemoryRouter initialEntries={[initialEntry]}>
        <Routes>
          <Route
            path="/collection-tasks"
            element={
              <CollectionTaskPage
                {...(capabilityOverride === null ? {} : { capabilityOverride })}
                gateway={gateway}
              />
            }
          />
          <Route path="*" element={null} />
        </Routes>
        <LocationProbe />
      </MemoryRouter>
    </ProviderHarness>,
  );
}

it("opens an exact linked task outside the list window, then returns to all tasks", async () => {
  const gateway = makeGateway();
  gateway.list.mockResolvedValue({ items: [], next_cursor: null });
  renderPage(gateway, "manage", "/collection-tasks?taskId=task-1");
  expect(await screen.findByText(task.name)).toBeVisible();
  expect(gateway.detail).toHaveBeenCalledWith(
    scope,
    "task-1",
    expect.any(AbortSignal),
  );
  expect(gateway.list).not.toHaveBeenCalled();
  expect(screen.getByText(/已定位任务 1 条/)).toBeVisible();
  await userEvent.click(screen.getByRole("button", { name: "查看全部任务" }));
  await waitFor(() => expect(gateway.list).toHaveBeenCalled());
  expect(screen.getByTestId("location")).not.toHaveTextContent("taskId=");
});

it("allows a read-only account to inspect an exact task without edit controls", async () => {
  const gateway = makeGateway();
  renderPage(gateway, "read-only", "/collection-tasks?taskId=task-1");
  expect(await screen.findByText(task.name)).toBeVisible();
  expect(
    screen.queryByRole("button", { name: "更多操作" }),
  ).not.toBeInTheDocument();
  expect(gateway.delete).not.toHaveBeenCalled();
});

function LocationProbe() {
  const location = useLocation();
  return (
    <output data-testid="location">
      {location.pathname}
      {location.search}
    </output>
  );
}

async function fillMinimumCreateForm(user: ReturnType<typeof userEvent.setup>) {
  const drawer = screen.getByRole("dialog", { name: "新建采集任务" });
  await user.type(within(drawer).getByLabelText("任务名称"), "夜班工位采集");
  const adv = within(drawer).getByTestId("advanced-config-section");
  if (!adv.hasAttribute("open")) {
    await user.click(adv.querySelector("summary")!);
  }
  await user.type(within(drawer).getByLabelText("排期 / 运营备注（选填）"), "抓取采集");
  await user.type(within(drawer).getByLabelText("采集场景"), "夜间灯光条件");
}

async function chooseTaskAction(
  user: ReturnType<typeof userEvent.setup>,
  name: "编辑任务" | "关闭任务" | "取消任务" | "重新开启" | "删除任务及数据",
) {
  await user.click(screen.getByRole("button", { name: "更多操作" }));
  await user.click(await screen.findByRole("menuitem", { name }));
}

beforeEach(() => {
  sessionStorage.clear();
  useShellStore.getState().setScope(scope);
  useShellStore.setState({
    authorization: null,
    authorizationFailed: false,
    authorizationLoading: false,
    scopeChanging: false,
  });
  Object.defineProperty(window, "matchMedia", {
    configurable: true,
    value: vi.fn().mockImplementation((query: string) => ({
      matches: false,
      media: query,
      onchange: null,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      addListener: vi.fn(),
      removeListener: vi.fn(),
      dispatchEvent: vi.fn(),
    })),
  });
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
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  focusManager.setFocused(undefined);
  resetRuntimeConfigForTests();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

it("reads idle progress once per minute and refreshes it immediately on user request", async () => {
  vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
  const gateway = makeGateway();
  gateway.progress.mockResolvedValue({ ...progress, qc: { ...progress.qc, pending_count: 0 } });
  renderPage(gateway);
  await screen.findByText("8 包 / 20 包");
  await act(async () => vi.advanceTimersByTimeAsync(30_000));
  expect(gateway.progress).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByRole("button", { name: "刷新采集任务" }));
  await waitFor(() => expect(gateway.progress).toHaveBeenCalledTimes(2));
  await act(async () => vi.advanceTimersByTimeAsync(60_000));
  await waitFor(() => expect(gateway.progress).toHaveBeenCalledTimes(3));
});

it("polls live work quickly, pauses while hidden, and slows down when processing finishes", async () => {
  vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
  const gateway = makeGateway();
  gateway.progress
    .mockResolvedValueOnce(progress)
    .mockResolvedValue({ ...progress, qc: { ...progress.qc, pending_count: 0 } });
  const view = renderPage(gateway);
  await screen.findByText("8 包 / 20 包");
  focusManager.setFocused(false);
  await act(async () => vi.advanceTimersByTimeAsync(30_000));
  expect(gateway.progress).toHaveBeenCalledTimes(1);
  focusManager.setFocused(true);
  await act(async () => vi.advanceTimersByTimeAsync(5_000));
  await waitFor(() => expect(gateway.progress).toHaveBeenCalledTimes(2));
  await act(async () => vi.advanceTimersByTimeAsync(55_000));
  expect(gateway.progress).toHaveBeenCalledTimes(2);
  await act(async () => vi.advanceTimersByTimeAsync(5_000));
  await waitFor(() => expect(gateway.progress).toHaveBeenCalledTimes(3));
  view.unmount();
  await act(async () => vi.advanceTimersByTimeAsync(60_000));
  expect(gateway.progress).toHaveBeenCalledTimes(3);
});

it("stops polling a missing task until the user retries", async () => {
  vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
  const gateway = makeGateway();
  gateway.progress.mockRejectedValueOnce(createDomainError({
    code: "NOT_FOUND", problemCode: "COLLECTION_TASK_NOT_FOUND", message: "任务已不存在。",
    fieldErrors: [], operationErrors: [], blockedReasons: [], requestId: "missing-task",
    retryable: false, httpStatus: 404,
  }));
  renderPage(gateway);
  await screen.findByLabelText(/COLLECTION_TASK_NOT_FOUND.*missing-task/u);
  await act(async () => vi.advanceTimersByTimeAsync(120_000));
  expect(gateway.progress).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByRole("button", { name: "重试" }));
  await screen.findByText("8 包 / 20 包");
  expect(gateway.progress).toHaveBeenCalledTimes(2);
});

it("respects Retry-After instead of repeating a rate-limited request every five seconds", async () => {
  vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
  const gateway = makeGateway();
  gateway.progress.mockRejectedValueOnce(createDomainError({
    code: "RATE_LIMITED", message: "请稍后刷新。",
    fieldErrors: [], operationErrors: [], blockedReasons: [], requestId: "slow-progress",
    retryable: true, retryAfterSeconds: 120, httpStatus: 429,
  }));
  renderPage(gateway);
  await screen.findByLabelText(/slow-progress/u);
  await act(async () => vi.advanceTimersByTimeAsync(119_000));
  expect(gateway.progress).toHaveBeenCalledTimes(1);
  await act(async () => vi.advanceTimersByTimeAsync(1_000));
  await screen.findByText("8 包 / 20 包");
  expect(gateway.progress).toHaveBeenCalledTimes(2);
});

it("keeps capture records open when task progress and task-list reads refresh", async () => {
  const gateway = makeGateway();
  const client = new QueryClient();
  configureRuntime({
    apiBaseUrl: "/api/v1",
    sseBaseUrl: "/api/v1",
    buildVersion: "capture-refresh-test",
    releaseEnv: "test",
  });
  const captures: components["schemas"]["CaptureProgress"][] = Array.from(
    { length: 11 },
    (_, index) => ({
      upload_id: `upload-${index}`,
      recording_id: `recording-${index}`,
      robot_id: `robot-${index}`,
      collection_task_id: task.collection_task_id,
      dataset_id: task.dataset_id,
      data_package_id: `package-${index}`,
      rollout_id: `rollout-${index}`,
      capture_mode: "CONTINUOUS",
      created_at: "2026-10-10T05:00:00Z",
      stage: "AWAITING_SLICE",
      upload_state: "COMPLETED",
      received: true,
      episode_count: 0,
      ready_episode_count: 0,
      failed_episode_count: 0,
      blocked_episode_count: 0,
    }),
  );
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://platform.test");
      const offset = Number(url.searchParams.get("offset"));
      const body = url.pathname.includes("/continuous-recordings/") && !url.pathname.endsWith("/episodes")
        ? { data: { recording_id: captures[0]!.recording_id, quality_summary: null } }
        : url.pathname.endsWith("/episodes")
        ? { items: [], qc_reports: [] }
        : {
            items: captures.slice(offset, offset + 10),
            total: 11,
            counts: {
              upload_count: 11,
              received_count: 11,
              awaiting_slice_count: 11,
              processing_count: 0,
              blocked_count: 0,
              episode_count: 0,
              ready_episode_count: 0,
              failed_episode_count: 0,
              failed_count: 0,
            },
          };
      return new Response(JSON.stringify(body), {
        headers: { "Content-Type": "application/json" },
      });
    }),
  );
  render(
    <ProviderHarness>
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <CollectionTaskPage gateway={gateway} capabilityOverride="manage" />
        </MemoryRouter>
      </QueryClientProvider>
    </ProviderHarness>,
  );
  fireEvent.click(await screen.findByRole("button", { name: "采集记录" }));
  const panel = await screen.findByRole("region", {
    name: "采集上传与入库进度",
  });
  await screen.findByText("robot-0");
  fireEvent.click(within(panel).getByTitle("2"));
  const secondPageRecord = await screen.findByText("robot-10");
  fireEvent.click(within(panel).getByRole("button", { name: "处理详情" }));
  const detail = await screen.findByText("尚未生成 Episode");
  await act(async () => {
    await client.refetchQueries({ queryKey: ["collection-task-progress"] });
  });
  expect(gateway.progress).toHaveBeenCalledTimes(2);
  expect(panel).toBeVisible();
  expect(screen.getByRole("region", { name: "采集上传与入库进度" })).toBe(
    panel,
  );
  expect(screen.getByText("robot-10")).toBe(secondPageRecord);
  expect(screen.getByText("尚未生成 Episode")).toBe(detail);
  for (const fail of [false, true, false]) {
    if (fail) gateway.list.mockRejectedValueOnce(new Error("暂时离线"));
    await act(async () => {
      await client.refetchQueries({ queryKey: ["collection-tasks"] });
    });
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "刷新采集任务" }),
      ).toBeEnabled(),
    );
    expect(screen.getByRole("region", { name: "采集上传与入库进度" })).toBe(
      panel,
    );
    expect(screen.getByText("robot-10")).toBe(secondPageRecord);
    expect(screen.getByText("尚未生成 Episode")).toBe(detail);
  }
  await act(async () => {
    await client.refetchQueries({ queryKey: ["capture-progress"] });
  });
  expect(screen.getByText("robot-10")).toBe(secondPageRecord);
  expect(screen.getByText("尚未生成 Episode")).toBe(detail);
  act(() =>
    useShellStore
      .getState()
      .setScope({ ...scope, projectId: "another-project" }),
  );
  await waitFor(() => expect(panel).not.toBeInTheDocument());
  client.clear();
});

describe("P20 collection tasks", () => {
  it("renders the normal zero-row task table without tenant requests", () => {
    useShellStore.setState({
      scope: null,
      scopeKey: makeScopeKey({ organizationId: "unscoped" }),
      authorization: null,
      authorizationLoading: false,
      authorizationFailed: false,
      bootstrapLoaded: true,
    });
    const gateway = makeGateway();

    renderPage(gateway, null);

    expect(screen.getByRole("heading", { name: "采集任务" })).toBeVisible();
    expect(screen.getByLabelText("采集任务筛选")).toBeVisible();
    expect(
      screen.getByRole("columnheader", { name: "任务信息" }),
    ).toBeVisible();
    expect(screen.getByText("共 0 条")).toBeVisible();
    expect(screen.queryByText("无权访问")).toBeNull();
    expect(gateway.list).not.toHaveBeenCalled();
  });

  it("opens the task-scoped dataset route from the identity link", async () => {
    const user = userEvent.setup();
    renderPage(makeGateway());

    await screen.findByText("目标进行中");
    const link = await screen.findByRole("link", {
      name: `查看采集任务 ${task.name}（${task.task_code}）的数据集`,
    });
    const target = new URL(link.getAttribute("href")!, "http://platform.test");
    expect(target.pathname).toBe(`/datasets/${task.dataset_id}`);
    expect(target.searchParams.get("tab")).toBe("episodes");
    expect(target.searchParams.get("collectionTaskId")).toBe(
      task.collection_task_id,
    );

    await user.click(link);
    expect(screen.getByTestId("location")).toHaveTextContent(
      `/datasets/${task.dataset_id}`,
    );
  });

  it("keeps task rows compact and shows complete progress facts on demand", async () => {
    const user = userEvent.setup();
    configureRuntime({
      apiBaseUrl: "/api/v1",
      sseBaseUrl: "/api/v1",
      buildVersion: "compact-task-test",
      releaseEnv: "test",
    });
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async () =>
          new Response(JSON.stringify({ items: [], total: 0 }), {
            headers: { "Content-Type": "application/json" },
          }),
      ),
    );
    renderPage(makeGateway());

    await screen.findByText("目标进行中");
    expect(screen.getByTitle("原始任务码：00000001")).toHaveTextContent(
      "#1",
    );
    expect(screen.getByText("8 包 / 20 包")).toBeVisible();
    expect(screen.getByText("已入库时长 10 分钟")).toBeVisible();
    expect(screen.getByText("通过率 85.7%")).toBeVisible();
    expect(screen.getByText("1 待质检")).toBeVisible();
    expect(screen.queryByText(task.scenario)).not.toBeInTheDocument();
    expect(screen.queryByText(task.dataset_id)).not.toBeInTheDocument();
    expect(screen.queryByText(/已入库成片时长未知/u)).not.toBeInTheDocument();
    expect(screen.queryByText("1 设备 · 1 相机")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("columnheader", { name: "数据截至" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText("搜索与类型仅筛选当前游标窗口"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText("任务码用于数据归类，不是数据包 ID。"),
    ).not.toBeInTheDocument();
    const href = screen
      .getByRole("link", { name: "查看数据集" })
      .getAttribute("href")!;
    expect(new URL(href, "http://platform.test").searchParams.get("tab")).toBe(
      "episodes",
    );
    expect(screen.queryByLabelText("当前项目")).not.toBeInTheDocument();
    expect(screen.queryByText(/SAVED/u)).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "采集记录" }));
    await user.click(await screen.findByRole("tab", { name: "任务详情" }));
    const details = within(screen.getByRole("region", { name: "任务详情" }));
    expect(details.getByText(task.collection_description!)).toBeVisible();
    expect(details.getByText(task.scenario)).toBeVisible();
    expect(details.getByText(task.dataset_id)).toBeVisible();
    expect(details.getByText("8 包 / 20 包")).toBeVisible();
    expect(details.getByText("10 分钟 / 20 分钟")).toBeVisible();
    expect(details.getByText("已入库时长")).toBeVisible();
    expect(
      details.getByLabelText("Pass 6，Risk 1，Reject 0，未出质检 1"),
    ).toBeVisible();
    expect(details.getByText("存在未出质检包")).toBeVisible();
    expect(details.getByText("1 设备 · 1 相机")).toBeVisible();
  });

  it("uses the API quality status for a low pass rate", async () => {
    const gateway = makeGateway();
    gateway.progress.mockResolvedValueOnce({
      ...progress,
      qc: {
        evaluated_count: 10,
        pass_count: 2,
        risk_count: 3,
        reject_count: 5,
        pending_count: 0,
        pass_rate: { numerator: 2, denominator: 10, value: 0.2 },
      },
      attainment: {
        ...progress.attainment,
        quality_status: "NOT_MET",
      },
    });
    renderPage(gateway);

    expect(await screen.findByText("通过率 20%")).toBeVisible();
    expect(screen.getByText("未达到阈值")).toBeVisible();
    expect(screen.queryByText("达到阈值")).not.toBeInTheDocument();
  });

  it("keeps window filters reproducible in the URL and resets the cursor", async () => {
    const user = userEvent.setup();
    renderPage(makeGateway(), "manage", "/collection-tasks?cursor=window-2");

    await screen.findByText(task.name);
    await user.type(
      screen.getByRole("textbox", {
        name: "搜索任务名称或编号",
      }),
      "透明",
    );
    await waitFor(() => {
      const location = screen.getByTestId("location").textContent ?? "";
      expect(location).toContain("q=%E9%80%8F%E6%98%8E");
      expect(location).not.toContain("cursor=");
    });

    await user.type(
      screen.getByRole("textbox", { name: "筛选采集描述" }),
      "抓取",
    );
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(
        "notes=%E6%8A%93%E5%8F%96",
      ),
    );

    const statusFilter = screen.getByRole("combobox", { name: "任务状态" });
    fireEvent.mouseDown(statusFilter);
    await user.click(
      await screen.findByText("已关闭", {
        selector: ".ant-select-item-option-content",
      }),
    );
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent("status=CLOSED"),
    );

    await user.click(screen.getByRole("button", { name: "重置" }));
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(
        "/collection-tasks",
      ),
    );
    expect(screen.getByTestId("location").textContent).not.toContain("?");
  });

  it("does not navigate when task lifecycle or edit actions are clicked", async () => {
    const user = userEvent.setup();
    renderPage(makeGateway());

    await screen.findByText(task.name);
    await chooseTaskAction(user, "编辑任务");
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/collection-tasks",
    );
    await user.click(screen.getByRole("button", { name: "关闭任务抽屉" }));

    expect(
      screen.queryByRole("menuitem", { name: "关闭任务" }),
    ).not.toBeInTheDocument();
    await chooseTaskAction(user, "关闭任务");
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/collection-tasks",
    );
    await user.click(screen.getByRole("button", { name: /^取\s*消$/u }));

    await chooseTaskAction(user, "取消任务");
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/collection-tasks",
    );
  });

  it("opens and dismisses the more-actions menu from the keyboard", async () => {
    const user = userEvent.setup();
    renderPage(makeGateway());

    await screen.findByText(task.name);
    const moreActions = screen.getByRole("button", { name: "更多操作" });
    moreActions.focus();
    await user.keyboard("{Enter}");
    await waitFor(() =>
      expect(screen.getByRole("menuitem", { name: "关闭任务" })).toBeVisible(),
    );

    await user.keyboard("{Escape}");
    await waitFor(() =>
      expect(
        screen.queryByRole("menuitem", { name: "关闭任务" }),
      ).not.toBeInTheDocument(),
    );

    moreActions.focus();
    await user.keyboard(" ");
    await waitFor(() =>
      expect(screen.getByRole("menuitem", { name: "取消任务" })).toBeVisible(),
    );
    await user.click(document.body);
    await waitFor(() =>
      expect(
        screen.queryByRole("menuitem", { name: "取消任务" }),
      ).not.toBeInTheDocument(),
    );
  });

  it("creates a task without a category", async () => {
    const user = userEvent.setup();
    const gateway = makeGateway();
    renderPage(gateway);
    await screen.findByText(task.name);
    await user.click(screen.getByRole("button", { name: "新建采集任务" }));
    const drawer = screen.getByRole("dialog", { name: "新建采集任务" });
    await user.type(within(drawer).getByLabelText("任务名称"), "未分类任务");
    await user.type(within(drawer).getByLabelText("采集场景"), "桌面抓取");
    const adv = within(drawer).getByTestId("advanced-config-section");
    expect(adv).not.toHaveAttribute("open");
    await user.click(adv.querySelector("summary")!);
    expect(within(drawer).getByLabelText("排期 / 运营备注（选填）")).toHaveValue("");
    expect(within(drawer).getByLabelText("目标成片数（Episode）")).toBeInTheDocument();
    await user.click(within(drawer).getByRole("button", { name: "填入 4 段标准判据模板" }));
    expect(
      (within(drawer).getByLabelText("采集 / 质检判据") as HTMLTextAreaElement).value,
    ).toContain("A-Recovery 恢复定义");
    await user.click(screen.getByRole("button", { name: "创建任务" }));
    await waitFor(() => expect(gateway.create).toHaveBeenCalledTimes(1));
    expect(gateway.create).toHaveBeenCalledWith(
      scope,
      expect.objectContaining({ name: "未分类任务", collection_description: "", scenario: "桌面抓取" }),
      expect.any(String),
    );
  });

  it("creates once from the confirmed schema and renders no disabled fields", async () => {
    const user = userEvent.setup();
    const gateway = makeGateway();
    let resolveCreate: ((value: CollectionTask) => void) | undefined;
    gateway.create.mockImplementationOnce(
      () =>
        new Promise<CollectionTask>((resolve) => {
          resolveCreate = resolve;
        }),
    );
    renderPage(gateway);

    await screen.findByText(task.name);
    await user.click(screen.getByRole("button", { name: "新建采集任务" }));
    expect(screen.getByRole("dialog", { name: "新建采集任务" })).toBeVisible();
    const drawer = screen.getByRole("dialog", { name: "新建采集任务" });
    expect(within(drawer).getByLabelText("项目")).toHaveValue(scope.projectId);
    expect(within(drawer).getByLabelText("任务编号（自动生成）")).toHaveValue(
      "保存后由系统生成",
    );
    for (const forbidden of [
      "分派",
      "人员",
      "PICO",
      "机器人",
      "开始时间",
      "结束时间",
      "暂停",
      "继续",
      "模态",
      "Topic",
    ]) {
      expect(
        screen.queryByText(new RegExp(forbidden, "iu")),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByLabelText(new RegExp(forbidden, "iu")),
      ).not.toBeInTheDocument();
    }

    const datasetSelector = within(drawer).getByLabelText("关联数据集");
    await user.click(datasetSelector);
    await user.type(datasetSelector, "dataset_shared_night");
    await user.click(
      await screen.findByText("夜班采集 · dataset_shared_night"),
    );

    await fillMinimumCreateForm(user);
    await user.click(within(drawer).getByRole("button", { name: "添加按日采集记录" }));
    fireEvent.change(within(drawer).getByLabelText("上传日期"), { target: { value: "2026-11-12" } });
    await user.type(within(drawer).getByLabelText("当日采集记录"), "补采透明件");
    await user.type(
      within(drawer).getByLabelText("模型指令（中文）"),
      "抓起水瓶，放到指定区域。",
    );
    await user.type(
      within(drawer).getByLabelText("模型指令（英文 / EN）"),
      "Pick up the bottle and place it in the zone.",
    );
    await user.type(
      within(drawer).getByLabelText("采集 / 质检判据"),
      "必须稳定放置，滑落重抓标 A-Recovery。",
    );
    await user.dblClick(screen.getByRole("button", { name: "创建任务" }));
    await waitFor(() => expect(gateway.create).toHaveBeenCalledTimes(1));
    expect(gateway.create).toHaveBeenCalledWith(
      scope,
      {
        name: "夜班工位采集",
        dataset_id: "dataset_shared_night",
        capture_plan: {
          expected_revision: 0,
          scheme: {
            scheme_id: "shared",
            version: 1,
            content_sha256: "a".repeat(64),
          },
        },
        type: "",
        collection_description: "抓取采集",
        upload_day_notes: { "2026-11-12": "补采透明件" },
        scenario: "夜间灯光条件",
        description: "",
        model_instruction_zh: "抓起水瓶，放到指定区域。",
        model_instruction_en: "Pick up the bottle and place it in the zone.",
        qc_criteria: "必须稳定放置，滑落重抓标 A-Recovery。",
        parent_task_spec_id: null,
        target: null,
        quality_threshold: null,
      },
      expect.stringMatching(/^create-/u),
    );

    await act(async () => {
      resolveCreate?.({ ...task, name: "夜班工位采集" });
      await Promise.resolve();
    });
    await waitFor(() =>
      expect(
        screen.queryByRole("dialog", { name: "新建采集任务" }),
      ).not.toBeInTheDocument(),
    );
  });

  it("allows submitting with blank or incomplete upload day notes even when collapsed", async () => {
    const user = userEvent.setup();
    const gateway = makeGateway();
    renderPage(gateway);

    await screen.findByText(task.name);
    await user.click(screen.getByRole("button", { name: "新建采集任务" }));
    const drawer = screen.getByRole("dialog", { name: "新建采集任务" });
    await user.type(within(drawer).getByLabelText("任务名称"), "空日志可创建任务");
    await user.type(within(drawer).getByLabelText("采集场景"), "桌面抓取");
    const adv = within(drawer).getByTestId("advanced-config-section") as HTMLDetailsElement;
    await user.click(adv.querySelector("summary")!);
    await user.click(within(drawer).getByRole("button", { name: "添加按日采集记录" }));
    await user.click(adv.querySelector("summary")!);
    expect(adv).not.toHaveAttribute("open");

    await user.click(screen.getByRole("button", { name: "创建任务" }));
    await waitFor(() => expect(gateway.create).toHaveBeenCalledTimes(1));
    expect(gateway.create).toHaveBeenCalledWith(
      scope,
      expect.objectContaining({
        name: "空日志可创建任务",
        upload_day_notes: {},
      }),
      expect.any(String),
    );
    expect(within(drawer).queryByText("请选择上传日期。")).not.toBeInTheDocument();
    expect(within(drawer).queryByText("请填写当日采集记录。")).not.toBeInTheDocument();
  });

  it("omits half-filled upload day notes and auto-expands advanced config on duplicate dates", async () => {
    const user = userEvent.setup();
    const gateway = makeGateway();
    renderPage(gateway);

    await screen.findByText(task.name);
    await user.click(screen.getByRole("button", { name: "新建采集任务" }));
    const drawer = screen.getByRole("dialog", { name: "新建采集任务" });
    await user.type(within(drawer).getByLabelText("任务名称"), "半填日志任务");
    await user.type(within(drawer).getByLabelText("采集场景"), "桌面抓取");
    const adv = within(drawer).getByTestId("advanced-config-section") as HTMLDetailsElement;
    await user.click(adv.querySelector("summary")!);
    await user.click(within(drawer).getByRole("button", { name: "添加按日采集记录" }));
    const firstDate = within(drawer).getByLabelText("上传日期");
    fireEvent.change(firstDate, { target: { value: "2026-11-12" } });
    await user.click(screen.getByRole("button", { name: "创建任务" }));
    await waitFor(() => expect(gateway.create).toHaveBeenCalledTimes(1));
    expect(gateway.create).toHaveBeenCalledWith(
      scope,
      expect.objectContaining({
        name: "半填日志任务",
        upload_day_notes: {},
      }),
      expect.any(String),
    );

    // Reopen and verify duplicate complete rows auto-expand collapsed advanced config
    await user.click(screen.getByRole("button", { name: "新建采集任务" }));
    const drawer2 = screen.getByRole("dialog", { name: "新建采集任务" });
    await user.type(within(drawer2).getByLabelText("任务名称"), "重复日期校验");
    await user.type(within(drawer2).getByLabelText("采集场景"), "桌面抓取");
    const adv2 = within(drawer2).getByTestId("advanced-config-section") as HTMLDetailsElement;
    await user.click(adv2.querySelector("summary")!);
    await user.click(within(drawer2).getByRole("button", { name: "添加按日采集记录" }));
    await user.click(within(drawer2).getByRole("button", { name: "添加按日采集记录" }));
    const dates = within(drawer2).getAllByLabelText("上传日期");
    const notes = within(drawer2).getAllByLabelText("当日采集记录");
    fireEvent.change(dates[0]!, { target: { value: "2026-11-12" } });
    fireEvent.change(dates[1]!, { target: { value: "2026-11-12" } });
    await user.type(notes[0]!, "记录一");
    await user.type(notes[1]!, "记录二");
    await user.click(adv2.querySelector("summary")!);
    expect(adv2).not.toHaveAttribute("open");

    await user.click(screen.getByRole("button", { name: "创建任务" }));
    await waitFor(() => expect(adv2.open).toBe(true));
    expect(await within(drawer2).findByText("同一天的说明请写在一条记录里。")).toBeVisible();
    expect(gateway.create).toHaveBeenCalledTimes(1);
  });

  it("edits with the current ETag and closes with a fresh detail precondition", async () => {
    const user = userEvent.setup();
    const gateway = makeGateway();
    renderPage(gateway);

    await screen.findByText(task.name);
    await chooseTaskAction(user, "编辑任务");
    const editDrawer = screen.getByRole("dialog", { name: "编辑采集任务" });
    expect(within(editDrawer).getByText("采集 / 质检判据")).toBeVisible();
    const qcCriteria = within(editDrawer).getByLabelText("采集 / 质检判据");
    await user.clear(qcCriteria);
    await user.type(qcCriteria, "更新后的长线质检判据");
    await user.click(screen.getByRole("button", { name: "保存修改" }));

    await waitFor(() => expect(gateway.update).toHaveBeenCalledTimes(1));
    expect(gateway.update).toHaveBeenCalledWith(
      scope,
      task.collection_task_id,
      expect.objectContaining({ qc_criteria: "更新后的长线质检判据" }),
      '"v1"',
    );
    await waitFor(() =>
      expect(
        screen.queryByRole("dialog", { name: "编辑采集任务" }),
      ).not.toBeInTheDocument(),
    );

    await chooseTaskAction(user, "编辑任务");
    await screen.findByRole("dialog", { name: "编辑采集任务" });
    await waitFor(() => expect(gateway.detail).toHaveBeenCalledTimes(2));
    await user.click(screen.getByRole("button", { name: "关闭任务抽屉" }));
    await waitFor(() =>
      expect(
        screen.queryByRole("dialog", { name: "编辑采集任务" }),
      ).not.toBeInTheDocument(),
    );

    await chooseTaskAction(user, "关闭任务");
    const closeDialog = screen
      .getByText("确认关闭任务？")
      .closest('[role="dialog"]');
    expect(closeDialog).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "确认关闭任务" }));
    await waitFor(() => expect(gateway.close).toHaveBeenCalledTimes(1));
    expect(gateway.close).toHaveBeenCalledWith(
      scope,
      task.collection_task_id,
      '"v1"',
      expect.stringMatching(/^close-/u),
    );
    expect(gateway.detail).toHaveBeenCalledTimes(3);
    expect(await screen.findByText("采集任务已关闭")).toBeVisible();
  });

  it("requires explicit confirmation to cancel and reopen without deriving status from progress", async () => {
    const user = userEvent.setup();
    const cancelGateway = makeGateway();
    renderPage(cancelGateway);

    await screen.findByText(task.name);
    expect(screen.getByText("目标进行中")).toBeVisible();
    await chooseTaskAction(user, "取消任务");
    expect(
      screen.getByText("确认取消任务？").closest('[role="dialog"]'),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "确认取消任务" }));
    await waitFor(() => expect(cancelGateway.cancel).toHaveBeenCalledTimes(1));
    expect(cancelGateway.cancel).toHaveBeenCalledWith(
      scope,
      task.collection_task_id,
      '"v1"',
      expect.stringMatching(/^cancel-/u),
    );
    expect(await screen.findByText("采集任务已取消")).toBeVisible();

    const cancelledTask: CollectionTask = { ...task, status: "CANCELLED" };
    const reopenGateway = makeGateway();
    reopenGateway.list.mockResolvedValueOnce({
      items: [cancelledTask],
      next_cursor: null,
    });
    reopenGateway.detail.mockResolvedValueOnce({
      task: cancelledTask,
      etag: '"v2"',
    });
    cleanup();
    renderPage(reopenGateway);

    await screen.findByText("已取消");
    await chooseTaskAction(user, "重新开启");
    expect(
      screen.getByText("重新开启采集任务").closest('[role="dialog"]'),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "确认重新开启" }));
    await waitFor(() => expect(reopenGateway.reopen).toHaveBeenCalledTimes(1));
    expect(reopenGateway.reopen).toHaveBeenCalledWith(
      scope,
      task.collection_task_id,
      '"v2"',
      expect.stringMatching(/^reopen-/u),
    );
  });

  it.each<{
    code: DomainErrorCode;
    status: number;
    title: string;
    fieldMessage?: string;
  }>([
    {
      code: "VERSION_CONFLICT",
      status: 409,
      title: "服务器事实已变化",
    },
    {
      code: "VALIDATION_ERROR",
      status: 422,
      title: "请检查任务字段",
      fieldMessage: "任务名称与现有任务冲突。",
    },
    {
      code: "RATE_LIMITED",
      status: 429,
      title: "请求频率受限",
    },
  ])(
    "keeps form values for $status responses",
    async ({ code, fieldMessage, status, title }) => {
      const user = userEvent.setup();
      const gateway = makeGateway();
      gateway.create.mockRejectedValueOnce(
        createDomainError({
          code,
          problemCode: `TEST_${status}`,
          message: `服务端返回 ${status}。请按提示处理。`,
          fieldErrors: fieldMessage
            ? [{ path: "/name", code: "INVALID", message: fieldMessage }]
            : [],
          operationErrors: [],
          blockedReasons: [],
          requestId: `request-${status}`,
          retryable: status === 429,
          httpStatus: status,
        }),
      );
      renderPage(gateway);

      await screen.findByText(task.name);
      await user.click(screen.getByRole("button", { name: "新建采集任务" }));
      await fillMinimumCreateForm(user);
      await user.click(screen.getByRole("button", { name: "创建任务" }));

      expect(await screen.findByText(title)).toBeVisible();
      expect(screen.getByText(`请求 ID：request-${status}`)).toBeVisible();
      expect(screen.getByText(`问题代码：TEST_${status}`)).toBeVisible();
      expect(
        screen.getByText(
          status === 429
            ? "服务端允许重试。"
            : "请先核对字段、作用域或资源版本。",
        ),
      ).toBeVisible();
      const drawer = screen.getByRole("dialog", { name: "新建采集任务" });
      expect(within(drawer).getByLabelText("任务名称")).toHaveValue(
        "夜班工位采集",
      );
      if (fieldMessage) expect(screen.getByText(fieldMessage)).toBeVisible();
      if (status === 429) {
        const firstKey = gateway.create.mock.calls[0]?.[2];
        gateway.create.mockResolvedValueOnce({
          ...task,
          name: "夜班工位采集",
        });
        await user.click(
          within(drawer).getByRole("button", { name: "创建任务" }),
        );
        await waitFor(() => expect(gateway.create).toHaveBeenCalledTimes(2));
        expect(gateway.create.mock.calls[1]?.[2]).toBe(firstKey);
      }
    },
  );

  it("keeps list and progress Problem Details visible instead of collapsing them", async () => {
    const user = userEvent.setup();
    const listGateway = makeGateway();
    listGateway.list.mockRejectedValueOnce(
      createDomainError({
        code: "FORBIDDEN",
        problemCode: "PROJECT_SCOPE_DENIED",
        message: "当前身份不能读取此项目的采集任务。",
        fieldErrors: [],
        operationErrors: [],
        blockedReasons: [],
        requestId: "request-list-forbidden",
        retryable: false,
        httpStatus: 403,
      }),
    );
    const first = renderPage(listGateway);

    expect(await screen.findByText("无权访问")).toBeVisible();
    expect(screen.getByText("问题代码：PROJECT_SCOPE_DENIED")).toBeVisible();
    expect(screen.getByText("request-list-forbidden")).toBeVisible();
    expect(screen.getByText("请先核对作用域或资源状态。")).toBeVisible();
    first.unmount();

    const progressGateway = makeGateway();
    progressGateway.progress.mockRejectedValueOnce(
      createDomainError({
        code: "RATE_LIMITED",
        problemCode: "P20_PROGRESS_RATE_LIMITED",
        message: "任务进度请求频率受限。",
        fieldErrors: [],
        operationErrors: [],
        blockedReasons: [],
        requestId: "request-progress-429",
        retryable: true,
        httpStatus: 429,
      }),
    );
    renderPage(progressGateway);

    expect(
      await screen.findByLabelText(
        /P20_PROGRESS_RATE_LIMITED.*request-progress-429.*服务端允许重试/u,
      ),
    ).toBeVisible();
    await user.click(screen.getByRole("button", { name: "重试" }));
    await waitFor(() =>
      expect(progressGateway.progress).toHaveBeenCalledTimes(2),
    );
    expect(await screen.findByText("8 包 / 20 包")).toBeVisible();
  });

  it("keeps long task content inspectable and honors read-only capability", async () => {
    const gateway = makeGateway();
    const longName = `长名称${"采".repeat(190)}`;
    gateway.list.mockResolvedValueOnce({
      items: [{ ...task, name: longName }],
      next_cursor: null,
    });
    useShellStore.getState().setAuthorization({
      scopeKey: useShellStore.getState().scopeKey,
      roleVersion: "read-only-v1",
      capabilities: ["upload.read"],
      fetchedAt: "2026-08-18T05:30:00Z",
    });
    renderPage(gateway, null);

    expect(await screen.findByText(longName)).toHaveAttribute(
      "title",
      longName,
    );
    expect(screen.getByText("只读")).toBeVisible();
    expect(
      screen.queryByRole("button", { name: "新建采集任务" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "编辑任务" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "关闭任务" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "更多操作" }),
    ).not.toBeInTheDocument();
    expect(gateway.list).toHaveBeenCalledTimes(1);
  });

  it("forwards search q and notes filters to gateway.list", async () => {
    const user = userEvent.setup();
    const gateway = makeGateway();
    renderPage(gateway);

    await screen.findByText(task.name);
    await user.type(
      screen.getByRole("textbox", {
        name: "搜索任务名称或编号",
      }),
      "透明",
    );
    await waitFor(() =>
      expect(gateway.list).toHaveBeenCalledWith(
        expect.anything(),
        expect.objectContaining({ q: "透明", limit: 20 }),
        expect.anything(),
      ),
    );

    await user.type(
      screen.getByRole("textbox", { name: "筛选采集描述" }),
      "抓取",
    );
    await waitFor(() =>
      expect(gateway.list).toHaveBeenCalledWith(
        expect.anything(),
        expect.objectContaining({ q: "透明", notes: "抓取", limit: 20 }),
        expect.anything(),
      ),
    );
  });
});

it("uses batchProgress in one request for visible tasks when supported by gateway", async () => {
  const secondTask: CollectionTask = {
    ...task,
    collection_task_id: "task-second",
    task_code: "00000002",
    name: "第二批采集",
  };
  const gateway = makeGateway();
  gateway.list.mockResolvedValue({
    items: [task, secondTask],
    next_cursor: null,
  });
  const batchProgress = vi.fn(async () => ({
    schema_version: "1" as const,
    items: {
      [task.collection_task_id]: progress,
      [secondTask.collection_task_id]: {
        ...progress,
        collection_task_id: secondTask.collection_task_id,
        received_package_count: 12,
        attainment: {
          ...progress.attainment,
          package_count: {
            actual: 12,
            target: 20,
            progress: 0.6,
            status: "IN_PROGRESS" as const,
          },
        },
      },
    },
  }));
  renderPage({ ...gateway, batchProgress });
  expect((await screen.findAllByText("8 包 / 20 包")).length).toBeGreaterThan(0);
  expect((await screen.findAllByText("12 包 / 20 包")).length).toBeGreaterThan(0);
  expect(batchProgress).toHaveBeenCalledTimes(1);
  expect(batchProgress).toHaveBeenCalledWith(
    scope,
    [task.collection_task_id, secondTask.collection_task_id],
    expect.any(AbortSignal),
  );
  expect(gateway.progress).not.toHaveBeenCalled();
});
