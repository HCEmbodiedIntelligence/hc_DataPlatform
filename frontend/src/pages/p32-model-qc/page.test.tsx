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
    duration_sec: 19.0,
    annotation_status: "DRAFT",
    tag_count: 0,
    excluded_frames: 0,
    has_exclusions: false,
    uploads: [{ batch_number: 37, uploaded_at: "2026-12-21T10:00:00Z" }],
  },
];

const mockJob = {
  job_id: "mqc_1",
  status: "done" as const,
  created_at: 1798000000,
  updated_at: 1798000010,
  processed_episodes: 1,
  total_episodes: 1,
  error: null,
  config: {
    dataset_ids: ["ds-1"],
    data_version_ids: ["dv-1"],
    scheme_name: "默认语义质检方案",
    enable_l1: true,
    enable_l2: false,
    enable_l3: true,
    task_prompt: "",
  },
  items: [
    {
      dataset_id: "ds-1",
      episode_id: "ep-1",
      data_version_id: "dv-1",
      source_file_name: "teleop_001",
      task_id: "task-1",
      fps: 30,
      tier: "A-Recovery" as const,
      tier_reasons: ["检测到失败后重试恢复"],
      l1: {
        passed: true,
        hard_reject_reasons: [],
        flags: [],
        nan_inf_count: 0,
        video_frame_mismatches: {},
        max_dt_sec: 0.033,
        dead_frame_cameras: [],
        brightness_issue_cameras: [],
        max_obs_jump_rad: 0.05,
        max_act_jump_rad: 0.05,
        max_tracking_runaway_sec: 0,
        start_pose_max_dev_rad: 0.02,
      },
      l2: null,
      l3: null,
      error: null,
    },
  ],
  report: {
    total_episodes: 1,
    tier_counts: { "A-Recovery": 1 },
    tier_ratios: { "A-Recovery": 1.0 },
    l2_repaired_count: 0,
    top_reject_reasons: [],
    static_joints: [],
    recovery_ratio: 1.0,
    recovery_warning: null,
    object_cluster_distribution: [],
    long_tail_clusters: [],
    markdown: "# 批次质检体检报告\n- 总数: 1",
  },
};

const enqueueMock = vi.fn(async () => mockJob);
const syncMock = vi.fn(async () => ({
  trimmed_count: 0,
  recovery_tagged_count: 1,
  deletion_submitted_count: 0,
  skipped_count: 0,
  failed_count: 0,
}));

vi.mock("../../features/quality/model-qc-api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../features/quality/model-qc-api")>();
  return {
    ...actual,
    listModelQcEpisodes: vi.fn(async () => mockEpisodes),
    getModelQcStatus: vi.fn(async () => ({
      model_configured: true,
      model_name: "gpt-4o",
      endpoint: "https://example.com",
    })),
    listModelQcSchemes: vi.fn(async () => [
      {
        name: "默认语义质检方案",
        revision: 1,
        model_name: null,
        instructions: "自动继承任务指令",
        prompt: "",
        enable_l1: true,
        enable_l2: false,
        enable_l3: true,
        thresholds: {},
        is_default: true,
      },
    ]),
    listModelQcJobs: vi.fn(async () => [mockJob]),
    enqueueModelQcJob: (...args: Parameters<typeof enqueueMock>) => enqueueMock(...args),
    syncModelQcToAnnotation: (...args: Parameters<typeof syncMock>) => syncMock(...args),
    cancelModelQcJob: vi.fn(async () => mockJob),
  };
});

import { Component as ModelQcPage } from "./page";

describe("P32 Model QC page", () => {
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
    useShellStore.setState({
      scope: { organizationId: "org-1", projectId: "proj-1", regionCode: "cn-1" },
      scopeKey: "org-1/proj-1/cn-1" as ReturnType<typeof useShellStore.getState>["scopeKey"],
      authorization: {
        scopeKey: "org-1/proj-1/cn-1" as ReturnType<typeof useShellStore.getState>["scopeKey"],
        roleVersion: "1",
        capabilities: [
          "dataset.read",
          "annotation_task.read",
          "annotation.save",
          "annotation.submit",
        ],
        fetchedAt: "2026-12-23T00:00:00Z",
      },
    });
  });

  afterEach(() => cleanup());

  it("enqueues pure semantic model QC with enable_l1=false and enable_l2=false and syncs without L2 trim", async () => {
    const user = userEvent.setup();
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter>
          <ModelQcPage />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect((await screen.findAllByText(/teleop_001/)).length).toBeGreaterThan(0);
    expect(screen.queryByText(/L1 确定性信号/)).toBeNull();
    expect(screen.queryByText(/应用 L2/)).toBeNull();

    await user.click(screen.getByRole("button", { name: "选择全部匹配项" }));
    await user.click(screen.getByRole("button", { name: /开始模型质检/ }));

    await waitFor(() =>
      expect(enqueueMock).toHaveBeenCalledWith(
        { organizationId: "org-1", projectId: "proj-1", regionCode: "cn-1" },
        expect.objectContaining({
          dataset_ids: ["ds-1"],
          data_version_ids: ["dv-1"],
          enable_l1: false,
          enable_l2: false,
          enable_l3: true,
        }),
      ),
    );

    await user.click(screen.getByRole("button", { name: "同步质检结果到标注" }));
    await waitFor(() =>
      expect(syncMock).toHaveBeenCalledWith(
        { organizationId: "org-1", projectId: "proj-1", regionCode: "cn-1" },
        "mqc_1",
        expect.objectContaining({
          apply_l2_trim: false,
          auto_approve_l2_trim: false,
          tag_recovery: true,
          tag_sku: true,
          auto_approve: false,
        }),
      ),
    );

    await user.click(screen.getByRole("button", { name: /查看批次体检报告/ }));
    expect(await screen.findByText("批次质检体检报告")).toBeTruthy();
  });
});
