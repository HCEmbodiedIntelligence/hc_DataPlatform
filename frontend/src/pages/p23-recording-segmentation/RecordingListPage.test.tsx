// @vitest-environment jsdom

import { act, cleanup, render } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useShellStore } from "../../shared/scope/shell-store";
import type { ContinuousRecording, RecordingGateway } from "./model/api";
import { RecordingListPage } from "./RecordingListPage";

const scope = {
  organizationId: "org-test",
  projectId: "project-test",
  regionCode: "cn-test",
} as const;

const baseRecording: ContinuousRecording = {
  schema_version: "continuous-recording/v2",
  ingest_mode: "WHOLE_RECORDING",
  default_task_labels: [],
  scope: {
    organization_id: scope.organizationId,
    project_id: scope.projectId,
    region_code: scope.regionCode,
  },
  recording_id: "recording_hist_qc_failed",
  file_name: "T1_20260831_090000_000.mcap",
  source_file_name: "raw.mcap",
  robot_name: "G1 测试机",
  task_code: "00000001",
  recording_upload_id: "11111111-1111-4111-8111-111111111111",
  upload_session_id: null,
  rollout_id: "rollout-1",
  data_package_id: "package-1",
  collection_task_id: "task-1",
  collection_job_id: "job-1",
  robot_id: "robot-g1",
  device_id: "device-1",
  capture_started_at: "2026-08-31T01:00:00Z",
  capture_ended_at: "2026-08-31T04:00:00Z",
  duration_ns: "10800000000000",
  source_sha256: "a".repeat(64),
  manifest_fingerprint: "b".repeat(64),
  video_asset_count: 1,
  status: "QC_FAILED",
  current_revision: 0,
  finalized_revision: null,
  whole_episode_status: null,
  etag: '"v1"',
};

function makeGateway(items: readonly ContinuousRecording[]): RecordingGateway {
  return {
    list: vi.fn(async () => ({ items: [...items], total: items.length })),
    detail: vi.fn(async (_scope, id) => ({
      data: items.find((item) => item.recording_id === id) ?? items[0]!,
      current_slice_revision: null,
    })),
    sensorTopics: vi.fn(async () => []),
    videoSources: vi.fn(async () => ({ sources: [] })),
    sensorWindow: vi.fn(async () => {
      throw new Error("not used");
    }),
    processing: vi.fn(async () => ({ items: [], total: 0, qc_reports: [] })),
    saveDraft: vi.fn(async () => {
      throw new Error("not used");
    }),
    finalize: vi.fn(async () => {
      throw new Error("not used");
    }),
  };
}

function renderList(
  gateway: RecordingGateway,
  queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } }),
) {
  return {
    queryClient,
    ...render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={["/recordings"]}>
          <RecordingListPage gateway={gateway} capabilityOverride="manage" />
        </MemoryRouter>
      </QueryClientProvider>,
    ),
  };
}

describe("RecordingListPage polling & cache", () => {
  beforeEach(() => {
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
    vi.useFakeTimers();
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
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("does not trigger 5s polling for historical WHOLE_RECORDING QC_FAILED or READY_FOR_SLICING with null whole_episode_status", async () => {
    const gateway = makeGateway([
      baseRecording,
      {
        ...baseRecording,
        recording_id: "recording_hist_ready_for_slicing",
        status: "READY_FOR_SLICING",
        whole_episode_status: null,
      },
      {
        ...baseRecording,
        recording_id: "recording_sliced_ready",
        status: "SLICED",
        whole_episode_status: "READY",
      },
    ]);

    renderList(gateway);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
    expect(gateway.list).toHaveBeenCalledTimes(1);

    // 10s passes without a 5s poll firing
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10_000);
    });
    expect(gateway.list).toHaveBeenCalledTimes(1);

    // Idle 30s background refresh fires after 30s total
    await act(async () => {
      await vi.advanceTimersByTimeAsync(21_000);
    });
    expect(gateway.list).toHaveBeenCalledTimes(2);
  });

  it("polls every 5s when a recording is actively in QC or aligning whole-episode ingest", async () => {
    const qcGateway = makeGateway([
      {
        ...baseRecording,
        recording_id: "recording_active_qc",
        ingest_mode: "SLICE_FIRST",
        status: "QC_RUNNING",
      },
    ]);

    const first = renderList(qcGateway);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
    expect(qcGateway.list).toHaveBeenCalledTimes(1);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_100);
    });
    expect(qcGateway.list).toHaveBeenCalledTimes(2);
    first.unmount();

    const aligningGateway = makeGateway([
      {
        ...baseRecording,
        recording_id: "recording_whole_aligning",
        ingest_mode: "WHOLE_RECORDING",
        status: "SLICED",
        whole_episode_status: "ALIGNING",
      },
    ]);

    renderList(aligningGateway);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
    expect(aligningGateway.list).toHaveBeenCalledTimes(1);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_100);
    });
    expect(aligningGateway.list).toHaveBeenCalledTimes(2);
  });

  it("uses 10s staleTime so immediate remounts reuse cached recordings without refetching", async () => {
    const gateway = makeGateway([baseRecording]);
    const sharedClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    const view = renderList(gateway, sharedClient);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
    expect(gateway.list).toHaveBeenCalledTimes(1);

    view.unmount();
    renderList(gateway, sharedClient);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
    expect(gateway.list).toHaveBeenCalledTimes(1);
  });
});
