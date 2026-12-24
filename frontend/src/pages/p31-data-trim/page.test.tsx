// @vitest-environment jsdom

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useShellStore } from "../../shared/scope/shell-store";

const mockEpisodes = [
  {
    task_id: "task-1",
    dataset_id: "ds-1",
    data_version_id: "dv-1",
    episode_id: "ep-1",
    label: "任务 8 · teleop_001",
    collection_task_id: "ct-8",
    collection_task_code: "0008",
    collection_task_name: "翻包采集",
    source_file_name: "teleop_001",
    source_display_name: "teleop_001",
    duration_sec: 18.5,
    annotation_status: "DRAFT",
    tag_count: 0,
    excluded_frames: 0,
    has_exclusions: false,
    uploads: [{ batch_number: 37, uploaded_at: "2026-12-21T10:00:00Z" }],
  },
  {
    task_id: "task-2",
    dataset_id: "ds-2",
    data_version_id: "dv-2",
    episode_id: "ep-2",
    label: "任务 8 · teleop_002",
    collection_task_id: "ct-8",
    collection_task_code: "0008",
    collection_task_name: "翻包采集",
    source_file_name: "teleop_002",
    source_display_name: "teleop_002",
    duration_sec: 20.0,
    annotation_status: "APPROVED",
    tag_count: 2,
    excluded_frames: 24,
    has_exclusions: true,
    uploads: [{ batch_number: 37, uploaded_at: "2026-12-21T10:05:00Z" }],
  },
];

const previewFrameTrimMock = vi.fn(async (_scope, body) => ({
  threshold_rad: body.threshold_rad,
  head_buffer_frames: body.head_buffer_frames,
  tail_buffer_frames: body.tail_buffer_frames,
  total_episodes: body.data_version_ids.length,
  affected_episodes: 1,
  approved_episodes: 0,
  skipped_episodes: 0,
  failed_episodes: 0,
  total_frames_before: 600,
  total_frames_after: 540,
  total_head_trimmed: 40,
  total_tail_trimmed: 20,
  items: [
    {
      dataset_id: "ds-1",
      episode_id: "ep-1",
      data_version_id: "dv-1",
      task_id: "task-1",
      total_frames: 600,
      arm_joint_count: 14,
      keep_start: 40,
      keep_end: 580,
      head_trimmed: 40,
      tail_trimmed: 20,
      kept_frames: 540,
      status: "WILL_TRIM" as const,
    },
  ],
}));

const applyFrameTrimMock = vi.fn(async (_scope, body) => ({
  ...(await previewFrameTrimMock(_scope, body)),
  items: [
    {
      dataset_id: "ds-1",
      episode_id: "ep-1",
      data_version_id: "dv-1",
      task_id: "task-1",
      total_frames: 600,
      arm_joint_count: 14,
      keep_start: 40,
      keep_end: 580,
      head_trimmed: 40,
      tail_trimmed: 20,
      kept_frames: 540,
      status: "TRIMMED" as const,
    },
  ],
}));

vi.mock("../../features/quality/model-qc-api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../features/quality/model-qc-api")>();
  return {
    ...actual,
    listModelQcEpisodes: vi.fn(async () => mockEpisodes),
    previewFrameTrim: (...args: Parameters<typeof previewFrameTrimMock>) => previewFrameTrimMock(...args),
    applyFrameTrim: (...args: Parameters<typeof applyFrameTrimMock>) => applyFrameTrimMock(...args),
  };
});

import { Component as DataTrimPage } from "./page";

function renderPage(capabilities: string[]) {
  useShellStore.setState({
    scope: { organizationId: "org-1", projectId: "proj-1", regionCode: "cn-1" },
    scopeKey: "org-1/proj-1/cn-1" as ReturnType<typeof useShellStore.getState>["scopeKey"],
    authorization: {
      scopeKey: "org-1/proj-1/cn-1" as ReturnType<typeof useShellStore.getState>["scopeKey"],
      roleVersion: "1",
      capabilities,
      fetchedAt: "2026-12-23T00:00:00Z",
    },
  });
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <DataTrimPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("P31 Data Trim page", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    class MockResizeObserver {
      observe() {}
      unobserve() {}
      disconnect() {}
    }
    globalThis.ResizeObserver = MockResizeObserver as unknown as typeof ResizeObserver;
    Object.defineProperty(window, "matchMedia", {
      writable: true,
      value: vi.fn().mockImplementation((query: string) => ({
        matches: false,
        media: query,
        onchange: null,
        addListener: vi.fn(),
        removeListener: vi.fn(),
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
        dispatchEvent: vi.fn(),
      })),
    });
  });

  afterEach(() => cleanup());

  it("uses 4 clean tabs without annotation status, previews selected items, and opens detail view", async () => {
    const user = userEvent.setup();
    renderPage(["dataset.read", "annotation_task.read", "annotation.save"]);

    expect(await screen.findByText(/teleop_001/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: /^已审核/ })).toBeNull();
    expect(screen.queryByText("已审核")).toBeNull();

    await user.click(screen.getByRole("button", { name: /^待裁剪/ }));
    expect(screen.getByText(/teleop_001/)).toBeTruthy();
    expect(screen.queryByText(/teleop_002/)).toBeNull();

    await user.click(screen.getByRole("button", { name: "选择全部匹配项" }));
    await user.click(screen.getByRole("button", { name: /预览裁剪效果/ }));

    await waitFor(() =>
      expect(previewFrameTrimMock).toHaveBeenCalledWith(
        { organizationId: "org-1", projectId: "proj-1", regionCode: "cn-1" },
        expect.objectContaining({
          dataset_ids: ["ds-1"],
          data_version_ids: ["dv-1"],
          auto_approve: false,
        }),
        expect.any(AbortSignal),
      ),
    );
    expect(await screen.findByText(/预览完成 · 需裁剪 1 \/ 1/)).toBeTruthy();

    await user.click(screen.getByRole("button", { name: /查看裁剪明细/ }));
    expect(await screen.findByText("裁剪预览明细")).toBeTruthy();
    expect(screen.getByRole("button", { name: /确认应用以上裁剪/ })).toBeTruthy();
  });

  it("shows auto-approve option under collapsed advanced settings when authorized", async () => {
    const user = userEvent.setup();
    renderPage([
      "dataset.read",
      "annotation_task.read",
      "annotation.save",
      "annotation.submit",
      "annotation.review",
    ]);

    expect(await screen.findByText(/teleop_001/)).toBeTruthy();
    await user.click(screen.getByText("高级选项"));
    expect(await screen.findByText(/应用后立即生效于数据导出/)).toBeTruthy();

    await user.click(screen.getByRole("button", { name: /^待裁剪/ }));
    await user.click(screen.getByRole("button", { name: "选择全部匹配项" }));
    await user.click(screen.getByRole("button", { name: /应用数据裁剪/ }));

    await waitFor(() =>
      expect(applyFrameTrimMock).toHaveBeenCalledWith(
        expect.anything(),
        expect.objectContaining({
          dataset_ids: ["ds-1"],
          data_version_ids: ["dv-1"],
        }),
        expect.any(AbortSignal),
      ),
    );
  });
});
