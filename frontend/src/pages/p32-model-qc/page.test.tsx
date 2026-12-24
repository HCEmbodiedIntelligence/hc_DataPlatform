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
    annotation_status: "APPROVED",
    tag_count: 0,
    excluded_frames: 0,
    has_exclusions: false,
    uploads: [{ batch_number: 37, uploaded_at: "2026-12-21T10:00:00Z" }],
  },
  {
    task_id: "task-2",
    dataset_id: "ds-1",
    data_version_id: "dv-2",
    episode_id: "ep-2",
    label: "任务 8 · teleop_002",
    collection_task_id: "ct-8",
    collection_task_code: "0008",
    collection_task_name: "翻包采集",
    source_file_name: "teleop_002",
    source_display_name: "teleop_002",
    duration_sec: 15.0,
    annotation_status: "DRAFT",
    tag_count: 0,
    excluded_frames: 0,
    has_exclusions: false,
    uploads: [{ batch_number: 37, uploaded_at: "2026-12-21T10:02:00Z" }],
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
    scheme_name: "通用模型语义质检方案",
    enable_l1: false,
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
      tier: "Reject" as const,
      tier_reasons: ["l3_task_failed"],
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
      l3: {
        executed: true,
        skipped_reason: null,
        task_success: false,
        confidence: 0.91,
        has_recovery: false,
        start_scene_valid: true,
        visual_anomaly: "none" as const,
        object_cluster: null,
        progress_scores: [0.1, 0.2],
        progress_recovery_triggered: false,
        sampled_frame_indices: [0, 10],
        reasoning: "未完成抓取动作",
      },
      error: null,
    },
  ],
  report: {
    total_episodes: 1,
    tier_counts: { Reject: 1, "A-Standard": 0, "A-Recovery": 0, Review: 0 },
    tier_ratios: { Reject: 1.0, "A-Standard": 0, "A-Recovery": 0, Review: 0 },
    l2_repaired_count: 0,
    top_reject_reasons: [{ reason: "l3_task_failed", count: 1 }],
    static_joints: [],
    recovery_ratio: 0,
    recovery_warning: null,
    object_cluster_distribution: [],
    long_tail_clusters: [],
    markdown: "# 批次模型质检体检报表",
  },
};

const enqueueMock = vi.fn(async () => mockJob);
const syncMock = vi.fn(async () => ({
  trimmed_count: 0,
  recovery_tagged_count: 0,
  sku_tagged_count: 0,
  deletion_submitted_count: 1,
  auto_approved_count: 0,
  skipped_count: 0,
  failed_count: 0,
  items: [],
}));

vi.mock("../../features/quality/model-qc-api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../features/quality/model-qc-api")>();
  return {
    ...actual,
    listModelQcEpisodes: vi.fn(async () => mockEpisodes),
    getModelQcStatus: vi.fn(async () => ({
      model_configured: true,
      model_name: "qwen-vl",
      endpoint: "https://api.example.com",
    })),
    listModelQcSchemes: vi.fn(async () => [
      {
        name: "通用模型语义质检方案",
        revision: 1,
        model_name: null,
        instructions: "自动继承任务指令",
        prompt: "检查任务是否完成",
        enable_l1: false,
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

  it("uses 4 clean tabs without annotation statuses, displays Chinese reject reasons, and preserves reject deletion action", async () => {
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

    // Must not expose annotation workflow statuses in model QC
    expect(screen.queryByRole("button", { name: /^草稿/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /^待修改/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /^已审核/ })).toBeNull();
    expect(screen.queryByText("已审核")).toBeNull();
    expect(screen.getAllByText("任务未完成").length).toBeGreaterThan(0);

    // Primary tabs: 全部 / 待质检 / 已质检 / 质检报告
    await user.click(screen.getByRole("button", { name: /^待质检/ }));
    expect(screen.queryByText(/teleop_001/)).toBeNull();
    expect(screen.getByText(/teleop_002/)).toBeTruthy();

    await user.click(screen.getByRole("button", { name: /^已质检/ }));
    expect(screen.getByText(/teleop_001/)).toBeTruthy();
    expect(screen.queryByText(/teleop_002/)).toBeNull();
    expect(screen.getByRole("button", { name: "不合格 (1)" })).toBeTruthy();

    // Enqueue pure semantic QC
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

    // Switch to full-width 质检报告 tab and verify rejected-items table & Chinese reason
    await user.click(screen.getByRole("button", { name: "质检报告" }));
    expect(await screen.findByText(/不合格（已拒绝）数据明细/)).toBeTruthy();
    expect(screen.getByText("未完成抓取动作")).toBeTruthy();

    // Submit reject deletion via Popconfirm
    await user.click(screen.getByRole("button", { name: /提交剔除审核（1 条）/ }));
    await user.click(await screen.findByRole("button", { name: /确认提交/ }));
    await waitFor(() =>
      expect(syncMock).toHaveBeenCalledWith(
        { organizationId: "org-1", projectId: "proj-1", regionCode: "cn-1" },
        "mqc_1",
        expect.objectContaining({
          submit_reject_deletion: true,
          tag_recovery: false,
          tag_sku: false,
        }),
      ),
    );
  });
});
