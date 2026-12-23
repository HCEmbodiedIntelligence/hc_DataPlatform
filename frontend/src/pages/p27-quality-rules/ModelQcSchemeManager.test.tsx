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
      name: "X1L 翻包三层清洗方案",
      revision: 1,
      model_name: null,
      instructions: "L1→L2→L3 保护恢复样本",
      prompt: "判定翻包完成及是否包含恢复行为",
      enable_l1: true,
      enable_l2: true,
      enable_l3: true,
      thresholds: { threshold_rad: 0.02, head_buffer_frames: 5, tail_buffer_frames: 10 },
      is_default: true,
    },
  ]),
  saveModelQcScheme: vi.fn(),
  deleteModelQcScheme: vi.fn(),
}));

import { ModelQcSchemeManager } from "./ModelQcSchemeManager";

describe("ModelQcSchemeManager", () => {
  beforeEach(() => {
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

  it("renders built-in scheme preset, model status, and shortcut to P23 cleanup", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter>
          <ModelQcSchemeManager />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(await screen.findByText("X1L 翻包三层清洗方案")).toBeTruthy();
    expect(screen.getByText("内置预设")).toBeTruthy();
    expect(screen.getByText("前往录制切片运行清理任务")).toBeTruthy();
    expect(screen.getByText("新建模型质检方案")).toBeTruthy();
  });
});
