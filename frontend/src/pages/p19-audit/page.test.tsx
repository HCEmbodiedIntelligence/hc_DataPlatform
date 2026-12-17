// @vitest-environment jsdom

import "@testing-library/jest-dom/vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { makeScopeKey } from "../../entities/scope";
import { useShellStore } from "../../shared/scope/shell-store";
import { canonicalAuditEventNames } from "../../features/audit/event-catalog";
import type {
  AuditBootstrap,
  AuditEventPage,
  AuditEventView,
  AuditFacets,
  AuditIntegrityCheck,
  AuditRetentionPolicy,
} from "../../features/audit/types";
import { AuditPage } from "./page";

const mockState = vi.hoisted(() => ({
  eventsPage: null as AuditEventPage | null,
  retentionPolicy: null as AuditRetentionPolicy | null,
}));

vi.mock("../../shared/auth/use-capabilities", () => ({
  useCapabilities: () => ({
    loading: false,
    failed: false,
    has: () => true,
  }),
}));

vi.mock("../../features/audit/api/queries", () => {
  const idleMutation = () => ({
    isPending: false,
    error: null,
    variables: undefined,
    mutate: vi.fn(),
    mutateAsync: vi.fn(),
  });
  const bootstrap: AuditBootstrap = {
    metrics: { today: 12n, highRisk: 1n, failed: 0n, activeActors: 3n },
    asOf: "2026-08-29T08:00:00Z",
    catalogVersion: "p19-v2-backend-aligned",
    policyVersion: "pol-v1",
    integrity: "PASSED",
    allowedActions: ["audit.read", "audit.export", "audit.governance.write"],
    blockedReasons: [],
    requestId: "req-boot-12345678",
  };
  const integrity: AuditIntegrityCheck = {
    status: "PASSED",
    version: "v1",
    checkedAt: "2026-08-29T08:00:00Z",
    checkedEventCount: 120n,
    checkedChainCount: 12n,
    verifiedThrough: "2026-08-29T07:55:00Z",
    requestId: "req-int-12345678",
  };
  const facets: AuditFacets = {
    eventNames: canonicalAuditEventNames,
    actorIds: ["operator-01"],
    resourceTypes: ["annotation_task", "dashboard"],
    outcomes: ["SUCCEEDED", "DENIED", "FAILED", "PARTIAL"],
    riskLevels: ["LOW", "MEDIUM", "HIGH", "CRITICAL"],
    hasUnknownEventName: true,
    requestId: "req-facet-12345678",
  };

  return {
    useAuditBootstrap: () => ({
      isPending: false,
      isFetching: false,
      error: null,
      data: bootstrap,
      refetch: vi.fn(),
    }),
    useAuditIntegrity: () => ({
      isPending: false,
      isFetching: false,
      error: null,
      data: integrity,
      refetch: vi.fn(),
    }),
    useAuditFacets: () => ({
      isPending: false,
      isFetching: false,
      error: null,
      data: facets,
      refetch: vi.fn(),
    }),
    useAuditEvents: () => ({
      isPending: false,
      isFetching: false,
      error: null,
      data: mockState.eventsPage,
      refetch: vi.fn(),
    }),
    useAuditEvent: () => ({
      isPending: false,
      isError: false,
      error: null,
      data: undefined,
      refetch: vi.fn(),
    }),
    useAuditRetentionPolicy: () => ({
      isPending: false,
      error: null,
      data: mockState.retentionPolicy,
      refetch: vi.fn(),
    }),
    useAuditLegalHolds: () => ({
      isPending: false,
      error: null,
      data: [],
      refetch: vi.fn(),
    }),
    useAuditExport: () => ({ data: undefined }),
    useUpdateAuditRetentionPolicy: idleMutation,
    useCreateAuditLegalHold: idleMutation,
    useReleaseAuditLegalHold: idleMutation,
    useCreateAuditExport: idleMutation,
    useCancelAuditExport: idleMutation,
    useRetryAuditExport: idleMutation,
    useAuthorizeAuditExportDownload: idleMutation,
  };
});

function makeEvent(overrides: Partial<AuditEventView> = {}): AuditEventView {
  return {
    schemaVersion: 1,
    eventId: "0195c8aa-1111-7222-8333-000000000001",
    eventName: "annotation.task.created",
    eventNameKnown: true,
    occurredAt: "2026-08-29T08:10:00Z",
    recordedAt: "2026-08-29T08:10:01Z",
    actor: {
      type: "USER",
      principalId: "operator-01",
      displayName: "张工",
      roles: ["PROJECT_DATA_PROCESSOR"],
      hasUnknownRole: false,
    },
    scope: {
      organizationId: "org-01",
      projectId: "proj-01",
      regionCode: "cn-beijing",
    },
    resource: {
      type: "annotation_task",
      id: "task-001",
      displayName: "抓取任务 #001",
      parentRefs: [],
      historicalOnly: false,
    },
    request: {
      requestId: "abcdef12-3456-7890-abcd-ef1234567890",
      jobId: null,
      clientType: "WEB",
      ipAddress: "127.0.0.1",
      deviceSummary: null,
    },
    outcome: { status: "SUCCEEDED", reasonCode: null, httpStatus: 201 },
    risk: { level: "LOW", signalCodes: [] },
    change: null,
    retention: {
      className: "STANDARD",
      policyVersion: "pol-v1",
      retainUntil: null,
      legalHold: false,
    },
    integrity: {
      status: "PASSED",
      version: "v1",
      recordDigest: "sha256:abc",
      checkpointId: null,
    },
    allowedActions: ["audit.read"],
    readOnly: true,
    hasUnknownEnum: false,
    ...overrides,
  };
}

function renderAuditPage(initialEntry = "/settings/audit") {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[initialEntry]}>
        <Routes>
          <Route path="/settings/audit" element={<AuditPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("P19 AuditPage readability overhaul", () => {
  beforeEach(() => {
    const scope = {
      organizationId: "org-01",
      projectId: "proj-01",
      regionCode: "cn-beijing",
    };
    useShellStore.setState({
      scope,
      scopeKey: makeScopeKey(scope),
      bootstrapLoaded: true,
    });
    Object.defineProperty(window, "matchMedia", {
      configurable: true,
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
    vi.stubGlobal(
      "ResizeObserver",
      class ResizeObserverStub {
        observe() {}
        unobserve() {}
        disconnect() {}
      },
    );
    mockState.retentionPolicy = {
      scope: {
        organizationId: "org-01",
        projectId: "proj-01",
        regionCode: "cn-beijing",
      },
      policyVersion: 1,
      standardDays: 180,
      securityDays: 365,
      etag: "etag-1",
      updatedBy: "system",
      updatedAt: "1970-01-01T00:00:00Z",
    };
    mockState.eventsPage = {
      items: [
        makeEvent(),
        makeEvent({
          eventId: "0195c8aa-1111-7222-8333-000000000002",
          eventName: "dashboard.query",
          eventNameKnown: false,
          hasUnknownEnum: true,
          resource: {
            type: "dashboard",
            id: "overview",
            displayName: "数据总览",
            parentRefs: [],
            historicalOnly: false,
          },
          request: {
            requestId: "99887766-5544-3322-1100-aabbccddeeff",
            jobId: null,
            clientType: "WEB",
            ipAddress: "127.0.0.1",
            deviceSummary: null,
          },
        }),
      ],
      pageInfo: {
        hasNextPage: false,
        hasPreviousPage: false,
        startCursor: null,
        endCursor: null,
      },
      snapshotAt: "2026-08-29T08:11:00Z",
      redactionPolicyVersion: "red-v1",
      omittedFieldClasses: [],
      requestId: "req-page-1",
      hasUnknownEnum: true,
    };
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("renders Chinese event labels immediately on load, can filter read-view noise, truncates requestId, and avoids unknown-enum warnings", async () => {
    const user = userEvent.setup();
    renderAuditPage();

    // No unknown-enum alert noise even when API flags hasUnknownEnum/hasUnknownEventName
    expect(screen.queryByText(/审计事件未知枚举/)).not.toBeInTheDocument();
    expect(screen.queryByText(/审计 Facet 未登记事件/)).not.toBeInTheDocument();
    expect(screen.queryByText(/未登记事件/)).not.toBeInTheDocument();

    // Both business mutation and read-view events are visible immediately by default
    expect(screen.getByText("创建标注任务")).toBeVisible();
    expect(screen.getByText("查看工作台统计")).toBeVisible();
    expect(screen.getByRole("columnheader", { name: "操作人" })).toBeVisible();
    expect(screen.getByRole("columnheader", { name: "操作对象" })).toBeVisible();
    const truncatedReq = screen.getByText("abcdef12");
    expect(truncatedReq).toBeVisible();
    expect(truncatedReq).toHaveAttribute(
      "title",
      "abcdef12-3456-7890-abcd-ef1234567890",
    );
    expect(screen.getByText("99887766")).toHaveAttribute(
      "title",
      "99887766-5544-3322-1100-aabbccddeeff",
    );

    // Checking the filter toggle hides read-view noise
    await user.click(
      screen.getByRole("checkbox", { name: /仅看关键业务操作/ }),
    );
    expect(screen.queryByText("查看工作台统计")).not.toBeInTheDocument();
    expect(screen.getByText(/已隐藏 1 条高频浏览记录/)).toBeVisible();
  });

  it("still shows matching read-view events when explicitly filtered by eventName", () => {
    mockState.eventsPage = {
      ...mockState.eventsPage!,
      items: [
        makeEvent({
          eventId: "0195c8aa-1111-7222-8333-000000000002",
          eventName: "dashboard.query",
          eventNameKnown: false,
          resource: {
            type: "dashboard",
            id: "overview",
            displayName: "数据总览",
            parentRefs: [],
            historicalOnly: false,
          },
        }),
      ],
    };

    renderAuditPage("/settings/audit?eventName=dashboard.query");
    expect(screen.getByText("查看工作台统计")).toBeVisible();
    expect(screen.getByText(/已按选定事件显示/)).toBeVisible();
  });

  it("renders 安全与审计 breadcrumb, moves governance to secondary tab with localized 合规冻结, and opens drawer instead of inline split", async () => {
    const user = userEvent.setup();
    renderAuditPage();
    expect(screen.getByText("安全与审计")).toBeVisible();
    expect(screen.queryByRole("link", { name: "系统管理" })).not.toBeInTheDocument();
    expect(screen.queryByRole("complementary")).not.toBeInTheDocument();

    await user.click(screen.getByRole("tab", { name: "治理与导出" }));
    expect(screen.getByText("合规冻结")).toBeVisible();
    expect(screen.getByText("默认留存策略（尚未自定义修改）")).toBeVisible();
  });
});
