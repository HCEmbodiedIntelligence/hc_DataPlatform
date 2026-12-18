// @vitest-environment jsdom

import "@testing-library/jest-dom/vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { components } from "../../shared/api/generated/platform";
import type {
  CacheCleanupPreview,
  CacheCleanupRunResponse,
} from "../../features/lifecycle/api";
import { createDomainError } from "../../shared/api/domain-error";
import { cachePolicies } from "./cache-policies";
import { CacheCleanupSection } from "./components/CacheCleanupSection";
import { LifecyclePolicyTable, LifecycleProtectionSummary } from "./components/LifecyclePolicyTable";
import { storageLifecycleQueryCodec, updateLifecycleSearch } from "./query-codec";

type LifecyclePolicy = components["schemas"]["LifecyclePolicy"];

afterEach(cleanup);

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

class ResizeObserverStub {
  observe() {}
  unobserve() {}
  disconnect() {}
}
vi.stubGlobal("ResizeObserver", ResizeObserverStub);

const policy: LifecyclePolicy = {
  policy_id: "policy-protected-raw",
  project_id: "project-a",
  name: "Raw 永久保留",
  business_category: "RAW",
  object_role: "RAW",
  action: "RETAIN",
  minimum_age_days: 0,
  priority: 1,
  state: "ENABLED",
  version: 3,
  etag: '"v3"',
  created_at: "2026-08-17T02:30:00Z",
  updated_at: "2026-08-17T02:30:00Z",
};

describe("P13 storage lifecycle contracts", () => {
  it("documents cloud storage, processing cache, qc failure cleanup, and retired episode cleanup", () => {
    expect(cachePolicies.CLEAN_PROCESSING_CACHE.detail).toContain("解析视频");
    expect(cachePolicies.CLEAN_PROCESSING_CACHE.detail).toContain("质检未通过");
    expect(cachePolicies.CLEAN_PROCESSING_CACHE.detail).toContain("已丢弃成片");
    expect(cachePolicies.CLEAN_EXPORT_ARCHIVES.detail).toContain("导出分片缓存");
    expect(cachePolicies.CLEAN_EPISODE_PREVIEWS.detail).toContain("云端对象存储");
  });

  it("keeps all protected objects visible and enforces read-only table permissions", () => {
    render(<LifecycleProtectionSummary />);
    expect(screen.getByText("原始采集数据")).toBeVisible();
    expect(screen.getByText("数据清单")).toBeVisible();
    expect(screen.getByText("已发布数据清单")).toBeVisible();

    render(
      <LifecyclePolicyTable
        items={[policy]}
        canManage={false}
        refreshing={false}
        onEdit={vi.fn()}
        onConfirm={vi.fn()}
      />,
    );
    expect(screen.getByText("永久保护")).toBeVisible();
    expect(screen.getByRole("button", { name: "编辑策略" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "暂停策略" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "删除策略" })).toBeDisabled();
  });

  it("keeps filters shareable and resets invalidated cursors", () => {
    const filtered = updateLifecycleSearch(
      {
        query: "",
        state: "ALL",
        role: "ALL",
        policyCursor: "policy-next",
        auditCursor: "audit-next",
        limit: 50,
      },
      { state: "ENABLED" },
    );
    expect(filtered.policyCursor).toBeUndefined();
    expect(filtered.auditCursor).toBe("audit-next");
    expect(storageLifecycleQueryCodec.build(filtered).toString()).toContain("state=ENABLED");
  });

  it("renders cache cleanup preview, enforces permissions, and handles immediate run + errors", async () => {
    const samplePreview: CacheCleanupPreview = {
      project_id: "project-a",
      generated_at: "2026-08-17T03:00:00Z",
      total_reclaimable_bytes: 5 * 1024 * 1024,
      total_object_count: 7,
      categories: [
        {
          category: "qc_failed",
          label: "质检失败缓存",
          reclaimable_bytes: 2 * 1024 * 1024,
          object_count: 2,
          item_count: 1,
          policy_enabled: true,
          minimum_age_days: 7,
          description: "质检失败残留缓存",
        },
        {
          category: "retired_episodes",
          label: "已退役片段",
          reclaimable_bytes: 3 * 1024 * 1024,
          object_count: 5,
          item_count: 2,
          policy_enabled: true,
          minimum_age_days: 1,
          description: "已退役物理片段",
        },
        {
          category: "preview_and_deliveries",
          label: "预览与导出交付缓存",
          reclaimable_bytes: 0,
          object_count: 0,
          item_count: 0,
          policy_enabled: false,
          minimum_age_days: null,
          description: "预览及导出分片",
        },
        {
          category: "processing",
          label: "处理中间缓存",
          reclaimable_bytes: 0,
          object_count: 0,
          item_count: 0,
          policy_enabled: true,
          minimum_age_days: 7,
          description: "派生转码缓存",
        },
        {
          category: "superseded_batches",
          label: "旧解析批次",
          reclaimable_bytes: 0,
          object_count: 0,
          item_count: 0,
          policy_enabled: false,
          minimum_age_days: null,
          description: "旧 MCAP 批次",
        },
      ],
    };

    const readOnlyProps = {
      canManage: false,
      preview: samplePreview,
      previewLoading: false,
      previewError: null,
      running: false,
      runResult: undefined,
      runError: null,
      onRefresh: vi.fn(),
      onRun: vi.fn(),
    };
    render(<CacheCleanupSection {...readOnlyProps} />);
    expect(screen.getByText(/5\.00 MiB/)).toBeVisible();
    expect(screen.getByText("质检失败缓存")).toBeVisible();
    expect(screen.getByText("已退役片段")).toBeVisible();
    expect(screen.getByRole("button", { name: /立即清理/ })).toBeDisabled();

    cleanup();
    const onRun = vi.fn();
    const runResult: CacheCleanupRunResponse = {
      project_id: "project-a",
      executed_at: "2026-08-17T03:01:00Z",
      reclaimed_bytes: 5 * 1024 * 1024,
      deleted_objects: 7,
      retired_episodes_cleaned: 2,
      audit_events_recorded: 3,
      duration_ms: 42,
      summary: "已清理 7 个缓存对象（释放 5242880 字节），回收 2 条退役片段。",
    };
    const { rerender } = render(
      <CacheCleanupSection
        canManage={true}
        preview={samplePreview}
        previewLoading={false}
        previewError={null}
        running={false}
        runResult={undefined}
        runError={null}
        onRefresh={vi.fn()}
        onRun={onRun}
      />,
    );

    const cleanupButton = screen.getByRole("button", { name: /立即清理/ });
    expect(cleanupButton).toBeEnabled();
    fireEvent.click(cleanupButton);
    const confirmBtn = await screen.findByRole("button", { name: /确认清理/ });
    fireEvent.click(confirmBtn);
    expect(onRun).toHaveBeenCalledTimes(1);

    rerender(
      <CacheCleanupSection
        canManage={true}
        preview={samplePreview}
        previewLoading={false}
        previewError={null}
        running={false}
        runResult={runResult}
        runError={createDomainError({
          code: "SERVER_ERROR",
          problemCode: "PLATFORM_MAINTENANCE",
          message: "平台维护中，暂停写操作",
          fieldErrors: [],
          operationErrors: [],
          blockedReasons: [],
          requestId: "req-1",
          retryable: true,
          httpStatus: 503,
        })}
        onRefresh={vi.fn()}
        onRun={onRun}
      />,
    );
    expect(screen.getByText("缓存清理已完成")).toBeVisible();
    expect(screen.getByText(/已清理 7 个缓存对象/)).toBeVisible();
    expect(screen.getByText("立即清理执行失败")).toBeVisible();
    expect(screen.getByText("平台维护中，暂停写操作")).toBeVisible();
  });
});
