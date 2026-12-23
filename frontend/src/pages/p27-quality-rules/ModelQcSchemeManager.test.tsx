// @vitest-environment jsdom

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useShellStore } from "../../shared/scope/shell-store";

vi.mock("../../features/quality/model-qc-api", () => ({
  getModelQcStatus: vi.fn(async () => ({
    model_configured: true,
    model_name: "gpt-4o",
    endpoint: "https://example.com",
  })),
  listModelQcSchemes: vi.fn(async () => [
    {
      name: "通用模型语义质检方案（自动继承任务指令）",
      revision: 1,
      model_name: null,
      instructions: "自动继承采集任务指令并保护 A-Recovery 恢复样本",
      prompt: "",
      enable_l1: false,
      enable_l2: false,
      enable_l3: true,
      thresholds: {
        sample_fps: 1.5,
        min_sample_frames: 12,
        max_sample_frames: 24,
        recovery_ratio_warn_threshold: 0.15,
      },
      is_default: true,
    },
  ]),
  saveModelQcScheme: vi.fn(),
  deleteModelQcScheme: vi.fn(),
}));

import { ModelQcSchemeManager } from "./ModelQcSchemeManager";

describe("ModelQcSchemeManager", () => {
  beforeEach(() => {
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
      scope: {
        organizationId: "org-1",
        projectId: "proj-1",
        regionCode: "cn-1",
      },
      scopeKey: "org-1/proj-1/cn-1" as ReturnType<typeof useShellStore.getState>["scopeKey"],
    });
  });

  afterEach(() => {
    cleanup();
  });

  it("renders pure semantic model QC preset without L1/L2/L3 layer tags", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter>
          <ModelQcSchemeManager />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(await screen.findByText("通用模型语义质检方案（自动继承任务指令）")).toBeTruthy();
    expect(screen.getByText("内置预设")).toBeTruthy();
    expect(screen.getByText("抽帧与预警")).toBeTruthy();
    expect(screen.queryByText("启用层级")).toBeNull();
    expect(screen.queryByText("L1")).toBeNull();
    expect(screen.queryByText("L2")).toBeNull();
    expect(screen.queryByText("L3")).toBeNull();
    expect(screen.getByText("前往模型质检")).toBeTruthy();
    expect(screen.getByText("新建模型质检方案")).toBeTruthy();
  });
});
