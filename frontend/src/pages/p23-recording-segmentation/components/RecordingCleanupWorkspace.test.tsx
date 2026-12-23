// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type {
  ModelQcJobStatus,
  ModelQcScheme,
  ModelQcStatusResponse,
} from "../../../features/quality/model-qc-api";
import { useShellStore } from "../../../shared/scope/shell-store";
import type { RecordingGateway } from "../model/api";
import { RecordingListPage } from "../RecordingListPage";
import { RecordingCleanupWorkspace } from "./RecordingCleanupWorkspace";

const mocks = vi.hoisted(() => ({
  fetchDatasets: vi.fn(),
  getModelQcStatus: vi.fn(),
  listModelQcSchemes: vi.fn(),
  listModelQcJobs: vi.fn(),
  getModelQcJob: vi.fn(),
  enqueueModelQcJob: vi.fn(),
  cancelModelQcJob: vi.fn(),
  syncModelQcToAnnotation: vi.fn(),
}));

vi.mock("../../../features/datasets/api", () => ({
  fetchDatasets: (...args: unknown[]) => mocks.fetchDatasets(...args),
}));

vi.mock("../../../features/quality/model-qc-api", () => ({
  getModelQcStatus: (...args: unknown[]) => mocks.getModelQcStatus(...args),
  listModelQcSchemes: (...args: unknown[]) => mocks.listModelQcSchemes(...args),
  listModelQcJobs: (...args: unknown[]) => mocks.listModelQcJobs(...args),
  getModelQcJob: (...args: unknown[]) => mocks.getModelQcJob(...args),
  enqueueModelQcJob: (...args: unknown[]) => mocks.enqueueModelQcJob(...args),
  cancelModelQcJob: (...args: unknown[]) => mocks.cancelModelQcJob(...args),
  syncModelQcToAnnotation: (...args: unknown[]) => mocks.syncModelQcToAnnotation(...args),
}));

const scope = {
  organizationId: "org-1",
  projectId: "proj-1",
  regionCode: "cn-beijing",
};

const sampleScheme: ModelQcScheme = {
  name: "X1L 翻包三层清洗方案",
  revision: 2,
  model_name: null,
  instructions: "先信号过滤再帧裁剪再语义质检。",
  prompt: "X1L 翻包任务：抓取并翻转目标包体，若中途掉落后重抓成功则保留 A-Recovery。",
  enable_l1: true,
  enable_l2: true,
  enable_l3: true,
  thresholds: {
    threshold_rad: 0.03,
    head_buffer_frames: 6,
    tail_buffer_frames: 12,
  },
};

const doneJob: ModelQcJobStatus = {
  job_id: "job-done-12345678",
  status: "done",
  created_at: 1766450000,
  updated_at: 1766450120,
  processed_episodes: 2,
  total_episodes: 2,
  error: null,
  config: {
    dataset_ids: ["ds-1"],
    scheme_name: sampleScheme.name,
    enable_l1: true,
    enable_l2: true,
    enable_l3: true,
    task_prompt: sampleScheme.prompt,
  },
  items: [
    {
      dataset_id: "ds-1",
      episode_id: "ep-1",
      data_version_id: "ver-1",
      source_file_name: "ep_good.mcap",
      task_id: "task-1",
      fps: 30,
      tier: "A-Standard",
      tier_reasons: ["ok"],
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
        start_pose_max_dev_rad: 0.01,
      },
      l2: {
        repaired: true,
        total_frames: 120,
        keep_start: 10,
        keep_end: 110,
        head_trimmed: 10,
        tail_trimmed: 10,
        kept_frames: 100,
        exclusions: [[0, 10]],
        mid_stall: false,
        mid_stall_span: null,
        status: "TRIMMED",
      },
      l3: {
        executed: true,
        skipped_reason: null,
        task_success: true,
        confidence: 0.94,
        has_recovery: false,
        start_scene_valid: true,
        visual_anomaly: "none",
        object_cluster: "box-a",
        progress_scores: [0, 0.5, 1],
        progress_recovery_triggered: false,
        sampled_frame_indices: [0, 50, 100],
        reasoning: "完整翻包成功",
      },
      error: null,
    },
    {
      dataset_id: "ds-1",
      episode_id: "ep-2",
      data_version_id: "ver-2",
      source_file_name: "ep_bad.mcap",
      task_id: null,
      fps: 30,
      tier: "Reject",
      tier_reasons: ["black_screen"],
      l1: {
        passed: false,
        hard_reject_reasons: ["black_screen"],
        flags: [],
        nan_inf_count: 0,
        video_frame_mismatches: {},
        max_dt_sec: 0.033,
        dead_frame_cameras: [],
        brightness_issue_cameras: ["head"],
        max_obs_jump_rad: 0.02,
        max_act_jump_rad: 0.02,
        max_tracking_runaway_sec: 0,
        start_pose_max_dev_rad: 0.01,
      },
      l2: null,
      l3: null,
      error: null,
    },
  ],
  report: {
    total_episodes: 2,
    tier_counts: {
      "A-Standard": 1,
      "A-Recovery": 0,
      Review: 0,
      Reject: 1,
    },
    tier_ratios: { "A-Standard": 0.5, Reject: 0.5 },
    l2_repaired_count: 1,
    top_reject_reasons: [{ reason: "black_screen", count: 1 }],
    static_joints: [],
    recovery_ratio: 0,
    recovery_warning: null,
    object_cluster_distribution: [],
    long_tail_clusters: [],
    markdown: "# Report",
  },
};

const failedJob: ModelQcJobStatus = {
  job_id: "job-fail-87654321",
  status: "failed",
  created_at: 1766449000,
  updated_at: 1766449050,
  processed_episodes: 0,
  total_episodes: 2,
  error: "VLM 服务连接超时",
  config: {
    dataset_ids: ["ds-1"],
    scheme_name: sampleScheme.name,
    enable_l1: true,
    enable_l2: false,
    enable_l3: true,
    task_prompt: sampleScheme.prompt,
  },
  items: [],
  report: null,
};

function setupDefaultMocks(overrides?: {
  status?: ModelQcStatusResponse;
  jobs?: readonly ModelQcJobStatus[];
}) {
  mocks.fetchDatasets.mockResolvedValue({
    items: [
      {
        datasetId: "ds-1",
        folderPath: [],
        collectionTaskId: null,
        name: "X1L_Flip_Batch_01",
        availability: "AVAILABLE",
        datasetCreatedAt: "2026-12-20T00:00:00Z",
        datasetActivityAt: "2026-12-22T00:00:00Z",
        currentVersion: null,
        episodeCount: "15",
        pendingReviewVersionCount: "0",
        returnedVersionCount: "0",
        actionableDraftCount: "0",
        allowedActions: [],
      },
    ],
    pageInfo: { after: null, before: null, hasNextPage: false, hasPreviousPage: false },
    snapshotAt: "2026-12-22T00:00:00Z",
    snapshotId: "snap-1",
    scope,
    requestId: "req-1",
  });
  mocks.getModelQcStatus.mockResolvedValue(
    overrides?.status ?? {
      model_configured: true,
      model_name: "gpt-6.3-astra",
      endpoint: "https://vlm.example.com",
    },
  );
  mocks.listModelQcSchemes.mockResolvedValue([sampleScheme]);
  const jobs = overrides?.jobs ?? [];
  mocks.listModelQcJobs.mockResolvedValue(jobs);
  mocks.getModelQcJob.mockImplementation((_s, jobId: string) => {
    const found = jobs.find((j) => j.job_id === jobId);
    return Promise.resolve(found ?? doneJob);
  });
}

function makeGateway(): RecordingGateway {
  return {
    list: vi.fn().mockResolvedValue({
      items: [],
      total: 2749,
      page: 1,
      page_size: 20,
    }),
    detail: vi.fn(),
    saveDraft: vi.fn(),
    submit: vi.fn(),
  } as unknown as RecordingGateway;
}

function renderWithProviders(ui: React.ReactElement, initialEntry = "/recordings?stage=CLEANUP") {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[initialEntry]}>
        <Routes>
          <Route path="/recordings" element={ui} />
          <Route path="*" element={ui} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("RecordingCleanupWorkspace & P23 CLEANUP shell", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    Object.defineProperty(window, "matchMedia", {
      configurable: true,
      value: (query: string) => ({
        matches: false,
        media: query,
        onchange: null,
        addListener: () => {},
        removeListener: () => {},
        addEventListener: () => {},
        removeEventListener: () => {},
        dispatchEvent: () => false,
      }),
    });
    vi.stubGlobal(
      "ResizeObserver",
      class ResizeObserverStub {
        observe() {}
        unobserve() {}
        disconnect() {}
      },
    );
    useShellStore.getState().setScope(scope);
    useShellStore.setState({
      authorization: null,
      authorizationLoading: false,
      authorizationFailed: false,
      bootstrapLoaded: true,
    });
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("renders CLEANUP inside RecordingListPage without fake counts, recording search bar, or duplicate trim button", async () => {
    setupDefaultMocks({ jobs: [] });
    renderWithProviders(
      <RecordingListPage gateway={makeGateway()} capabilityOverride="manage" />,
    );

    await waitFor(() => {
      expect(screen.getByText("步骤 1 · 配置清理任务")).toBeTruthy();
    });

    expect(screen.queryByText(/1 条录制/)).toBeNull();
    expect(screen.queryByPlaceholderText("搜索文件名 / 机器人 / 任务编号…")).toBeNull();
    expect(screen.queryByRole("button", { name: "帧级裁剪" })).toBeNull();
    expect(screen.getByText("数据生产")).toBeTruthy();
    expect(screen.queryByText("采集与接收")).toBeNull();
    expect(screen.getByRole("link", { name: /管理质检方案/ })).toHaveAttribute(
      "href",
      "/settings/quality-rules?tab=model-qc",
    );
  });

  it("validates dataset selection, layer selection, and disables L3 when VLM is not configured", async () => {
    setupDefaultMocks({
      status: { model_configured: false, model_name: null, endpoint: null },
      jobs: [],
    });
    renderWithProviders(
      <RecordingCleanupWorkspace scope={scope} onOpenQuickTrim={vi.fn()} />,
    );

    await waitFor(() => {
      expect(screen.getByText("请先选择至少 1 个需要清理的数据集")).toBeTruthy();
    });

    const startBtn = screen.getByRole("button", { name: /开始清理任务/ });
    expect(startBtn).toBeDisabled();

    const l3Checkbox = screen.getByRole("checkbox", { name: /L3 模型语义质检/ });
    expect(l3Checkbox).toBeDisabled();
    expect(screen.getByText("需先配置项目 VLM")).toBeTruthy();
    expect(screen.getByText("尚无清理任务记录")).toBeTruthy();
    expect(screen.getByText("批次体检报告")).toBeTruthy();
  });

  it("shows selected episode total, validates empty layers, and forwards context to quick trim", async () => {
    setupDefaultMocks({ jobs: [] });
    const onOpenQuickTrim = vi.fn();
    renderWithProviders(
      <RecordingCleanupWorkspace scope={scope} onOpenQuickTrim={onOpenQuickTrim} />,
    );

    await waitFor(() => {
      expect(screen.getByText(/L3 模型语义质检/)).toBeTruthy();
    });

    const select = screen.getByRole("combobox", { name: "目标数据集" });
    fireEvent.mouseDown(select);
    const option = await screen.findByText("X1L_Flip_Batch_01");
    fireEvent.click(option);

    await waitFor(() => {
      expect(screen.getByText(/约 15 条回合/)).toBeTruthy();
    });

    fireEvent.click(screen.getByRole("button", { name: /L2 快速预览裁剪/ }));
    expect(onOpenQuickTrim).toHaveBeenCalledWith({
      datasetIds: ["ds-1"],
      thresholds: sampleScheme.thresholds,
    });

    fireEvent.click(screen.getByRole("checkbox", { name: /L1 确定性信号硬过滤/ }));
    fireEvent.click(screen.getByRole("checkbox", { name: /L2 通用帧级自动裁剪/ }));
    fireEvent.click(screen.getByRole("checkbox", { name: /L3 模型语义质检/ }));

    expect(screen.getByText("请至少启用 L1 / L2 / L3 中的一项")).toBeTruthy();
    expect(screen.getByRole("button", { name: /开始清理任务/ })).toBeDisabled();
  });

  it("renders job switcher, Chinese status, failed error, KPI filtering, top reject reasons, and valid annotation links", async () => {
    setupDefaultMocks({ jobs: [doneJob, failedJob] });
    renderWithProviders(
      <RecordingCleanupWorkspace scope={scope} onOpenQuickTrim={vi.fn()} />,
    );

    await waitFor(() => {
      expect(screen.getByText("已完成")).toBeTruthy();
    });

    expect(screen.getByText("Top 拒收原因：")).toBeTruthy();
    expect(screen.getByText("black_screen (1)")).toBeTruthy();
    expect(screen.getByText("ep_good.mcap")).toBeTruthy();
    expect(screen.getByText("ep_bad.mcap")).toBeTruthy();

    // Verify all annotation links use valid routes (no /annotation or /model-annotation dead links)
    const links = screen.getAllByRole("link");
    for (const link of links) {
      const href = link.getAttribute("href") ?? "";
      expect(href).not.toMatch(/^\/annotation(\/|$)/);
      expect(href).not.toBe("/model-annotation");
    }
    expect(screen.getByRole("link", { name: "前往数据标注审核" })).toHaveAttribute(
      "href",
      "/annotations/annotate",
    );
    expect(screen.getByRole("link", { name: "前往模型标注" })).toHaveAttribute(
      "href",
      "/annotations/model",
    );
    expect(screen.getByRole("link", { name: "查看标注" })).toHaveAttribute(
      "href",
      "/annotations/tasks/task-1",
    );

    // Click Reject KPI tile to filter
    fireEvent.click(screen.getByRole("button", { name: /Reject（建议剔除）/ }));
    expect(screen.queryByText("ep_good.mcap")).toBeNull();
    expect(screen.getByText("ep_bad.mcap")).toBeTruthy();

    // Switch to failed job tab
    const tabs = screen.getAllByRole("tab");
    expect(tabs).toHaveLength(2);
    fireEvent.click(tabs[1]!);

    await waitFor(() => {
      expect(screen.getByText("清理任务执行失败")).toBeTruthy();
    });
    expect(screen.getByText("VLM 服务连接超时")).toBeTruthy();
    expect(screen.getByText("失败")).toBeTruthy();
  });

  it("allows reviewers to enable auto-approve L2 trim and sends auto_approve_l2_trim=true", async () => {
    setupDefaultMocks({ jobs: [doneJob] });
    mocks.syncModelQcToAnnotation.mockResolvedValue({
      trimmed_count: 1,
      auto_approved_count: 1,
      recovery_tagged_count: 0,
      deletion_submitted_count: 0,
      skipped_count: 0,
      failed_count: 0,
    });
    const currentScopeKey = useShellStore.getState().scopeKey;
    useShellStore.setState({
      authorization: {
        scopeKey: currentScopeKey,
        capabilities: ["annotation.review", "annotation.submit"],
      } as never,
      authorizationLoading: false,
      authorizationFailed: false,
      bootstrapLoaded: true,
    });

    renderWithProviders(
      <RecordingCleanupWorkspace scope={scope} onOpenQuickTrim={vi.fn()} />,
    );

    const autoApproveCheckbox = await screen.findByRole("checkbox", {
      name: /同步并自动审核通过 L2 裁剪/,
    });
    fireEvent.click(autoApproveCheckbox);

    const syncButton = screen.getByRole("button", {
      name: /同步并自动通过 L2 裁剪/,
    });
    fireEvent.click(syncButton);

    await waitFor(() => {
      expect(mocks.syncModelQcToAnnotation).toHaveBeenCalledWith(
        scope,
        doneJob.job_id,
        expect.objectContaining({
          apply_l2_trim: true,
          auto_approve_l2_trim: true,
        }),
      );
    });
    expect(await screen.findByText(/自动通过 1 条/)).toBeTruthy();
  });
});
