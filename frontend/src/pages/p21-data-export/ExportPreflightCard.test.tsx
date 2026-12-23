// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ExportPreflightCard } from "./ExportPreflightCard";
import { loadExportPreflightPreview, type PackageData } from "../../features/exports/package-deliveries";

vi.mock("../../features/exports/package-deliveries", async () => {
  const actual = await vi.importActual<typeof import("../../features/exports/package-deliveries")>(
    "../../features/exports/package-deliveries",
  );
  return {
    ...actual,
    loadExportPreflightPreview: vi.fn(),
  };
});

const scope = { organizationId: "org_1", projectId: "prj_1", regionCode: "cn-bj" };
const sampleData: PackageData = {
  identity: {
    organization_id: "org_1",
    project_id: "prj_1",
    region_code: "cn-bj",
    dataset_id: "ds_1",
    episode_id: "ep_1",
    rollout_id: "roll_1",
  },
  data_version_id: "dv_1",
  version: 1,
  content_hash: "a".repeat(64),
  storage_format: "lerobot_v3",
  schema_snapshot_id: "snap_1",
  package_prefix: "pkg/1",
  frame_count: 30,
};

afterEach(() => cleanup());

describe("ExportPreflightCard", () => {
  it("renders dims, approved exclusions, static joint warnings, fingerprint mismatch and val split", async () => {
    vi.mocked(loadExportPreflightPreview).mockResolvedValueOnce({
      selected_episodes: 10,
      sampled_episodes: 10,
      robot_type: "x1l",
      fps: 30,
      state_dim: 14,
      state_names: ["Joint1_R"],
      action_dim: 16,
      action_names: ["Joint1_R", "left_grip", "right_grip"],
      stripped_waist_joints: ["JGJ_Joint", "QGJ_Joint", "YGJ_Joint", "QG_Joint"],
      approved_exclusions_episode_count: 3,
      approved_exclusions_span_count: 4,
      approved_exclusions_frame_count: 120,
      pending_deletion_episode_count: 2,
      latest_model_qc_reject_episode_count: 1,
      static_joints: [{ index: 2, name: "Joint3_R", std_rad: 0.0001 }],
      scene_fingerprints: ["fp-a", "fp-b"],
      scene_fingerprint_mismatch: true,
      resolved_task_instructions: ["Pick and flip the box"],
      split_preview: {
        val_split_ratio: 0.1,
        train_count: 9,
        val_count: 1,
        sku_groups: [{ sku: "box-a", total: 10, train: 9, val: 1 }],
      },
      warnings: ["命中 1 个死轴预警"],
    });

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <ExportPreflightCard
          scope={scope}
          selections={[sampleData]}
          mode="lerobot"
          mergeGripperIntoAction={true}
          includeWaist={false}
          valSplitRatio={0.1}
        />
      </QueryClientProvider>,
    );

    expect(await screen.findByTestId("preflight-dims")).toHaveTextContent("state[14] / action[16]");
    expect(screen.getByTestId("preflight-exclusions")).toHaveTextContent("生效 3/10 条");
    expect(screen.getByTestId("preflight-static-joints")).toHaveTextContent("Joint3_R");
    expect(screen.getByTestId("preflight-split")).toHaveTextContent("val 1（10%）");
    expect(screen.getByTestId("preflight-split-hint")).toHaveTextContent("lerobot-train");
    expect(screen.getByTestId("preflight-split-hint")).toHaveTextContent("--dataset.episodes");
    expect(screen.getByTestId("preflight-split-hint")).toHaveTextContent("0:9");
    expect(screen.getByText(/指纹混库风险/)).toBeInTheDocument();
    expect(screen.getByTestId("preflight-risk-episodes")).toHaveTextContent("待删除审核 2 条");
    expect(screen.getByTestId("preflight-risk-episodes")).toHaveTextContent("模型质检 Reject 1 条");
  });

  it("omits the lerobot-train split hint when val_count is 0", async () => {
    vi.mocked(loadExportPreflightPreview).mockResolvedValueOnce({
      selected_episodes: 1,
      sampled_episodes: 1,
      robot_type: "x1l",
      fps: 30,
      state_dim: 14,
      state_names: ["Joint1_R"],
      action_dim: 16,
      action_names: ["Joint1_R", "left_grip", "right_grip"],
      stripped_waist_joints: [],
      approved_exclusions_episode_count: 0,
      approved_exclusions_span_count: 0,
      approved_exclusions_frame_count: 0,
      pending_deletion_episode_count: 0,
      latest_model_qc_reject_episode_count: 0,
      static_joints: [],
      scene_fingerprints: [],
      scene_fingerprint_mismatch: false,
      resolved_task_instructions: [],
      split_preview: {
        val_split_ratio: 0.1,
        train_count: 1,
        val_count: 0,
        sku_groups: [{ sku: "box-a", total: 1, train: 1, val: 0 }],
      },
      warnings: [],
    });

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <ExportPreflightCard
          scope={scope}
          selections={[sampleData]}
          mode="lerobot"
          mergeGripperIntoAction={true}
          includeWaist={false}
          valSplitRatio={0.1}
        />
      </QueryClientProvider>,
    );

    expect(await screen.findByTestId("preflight-split")).toHaveTextContent("val 0（10%）");
    expect(screen.queryByTestId("preflight-split-hint")).not.toBeInTheDocument();
  });
});
