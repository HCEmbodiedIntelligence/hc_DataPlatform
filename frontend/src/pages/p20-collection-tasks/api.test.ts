// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  configureRuntime,
  resetRuntimeConfigForTests,
} from "../../shared/config/runtime";
import { useShellStore } from "../../shared/scope/shell-store";
import { collectionTaskGateway, type CollectionTaskScope } from "../../features/collection-tasks/api";

const scope: CollectionTaskScope = {
  organizationId: "org-a",
  projectId: "project-a",
  regionCode: "cn-test",
};

const taskResponse = {
  schema_version: "1",
  collection_task_id: "task-a",
  organization_id: scope.organizationId,
  project_id: scope.projectId,
  task_code: "00000001",
  name: "采集任务",
  type: "抓取采集",
  scenario: "测试工位",
  description: "",
  target: null,
  quality_threshold: null,
  status: "ACTIVE",
} as const;

beforeEach(() => {
  configureRuntime({
    apiBaseUrl: "/api/v1",
    sseBaseUrl: "/api/v1",
    buildVersion: "p20-test",
    releaseEnv: "test",
  });
  useShellStore
    .getState()
    .setSession(
      { actorId: "actor-a", displayName: "测试用户", roleIds: [] },
      "session-token",
    );
  useShellStore.getState().setScope(scope);
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  resetRuntimeConfigForTests();
});

describe("P20 generated-contract gateway", () => {
  it("sends only confirmed create fields with scope and idempotency headers", async () => {
    const fetchMock = vi.fn(
      async (_input: RequestInfo | URL, _init?: RequestInit) =>
        new Response(JSON.stringify(taskResponse), {
          status: 201,
          headers: { "Content-Type": "application/json" },
        }),
    );
    vi.stubGlobal("fetch", fetchMock);

    await collectionTaskGateway.create(
      scope,
      {
        name: "采集任务",
        type: "抓取采集",
        scenario: "测试工位",
        description: "",
        target: null,
        quality_threshold: null,
      },
      "create-idempotency-key",
    );

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0] ?? [];
    expect(url).toBe("/api/v1/projects/project-a/collection-tasks");
    const headers = new Headers(init?.headers);
    expect(headers.get("Authorization")).toBe("Bearer session-token");
    expect(headers.get("Idempotency-Key")).toBe("create-idempotency-key");
    expect(headers.get("X-Project-Id")).toBe(scope.projectId);
    expect(headers.get("X-Region-Code")).toBe(scope.regionCode);
    const body = JSON.parse(String(init?.body)) as Record<string, unknown>;
    expect(Object.keys(body).sort()).toEqual([
      "description",
      "name",
      "quality_threshold",
      "scenario",
      "target",
      "type",
    ]);
    for (const forbidden of [
      "assignment",
      "assignee",
      "person",
      "pico",
      "robot",
      "device",
      "start_at",
      "end_at",
      "pause",
      "resume",
      "required_modalities",
      "required_topics",
      "topics",
    ]) {
      expect(body).not.toHaveProperty(forbidden);
    }
  });

  it.each([
    [409, "VERSION_CONFLICT", "数据状态刚发生变化，请刷新页面后重试"],
    [422, "VALIDATION_ERROR", "提交的信息未通过格式校验，请核对后重试"],
    [429, "RATE_LIMITED", "操作过于频繁，请稍候再试"],
  ] as const)(
    "preserves RFC 9457 details for HTTP %s",
    async (status, code, expectedMessage) => {
      vi.stubGlobal(
        "fetch",
        vi.fn(
          async (_input: RequestInfo | URL, _init?: RequestInit) =>
            new Response(
              JSON.stringify({
                type: "about:blank",
                title: "Request rejected",
                status,
                detail: `P20 ${status} detail`,
                code: `P20_${status}`,
                request_id: `request-${status}`,
                retryable: status === 429,
              }),
              {
                status,
                headers: { "Content-Type": "application/problem+json" },
              },
            ),
        ),
      );

      await expect(
        collectionTaskGateway.create(
          scope,
          {
            name: "采集任务",
            type: "抓取采集",
            scenario: "测试工位",
            description: "",
            target: null,
            quality_threshold: null,
          },
          `create-${status}`,
        ),
      ).rejects.toMatchObject({
        code,
        problemCode: `P20_${status}`,
        message: expectedMessage,
        requestId: `request-${status}`,
        httpStatus: status,
      });
    },
  );

  it("requires the detail ETag before edit or close can proceed", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async (_input: RequestInfo | URL, _init?: RequestInit) =>
          new Response(JSON.stringify(taskResponse), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }),
      ),
    );

    await expect(
      collectionTaskGateway.detail(scope, taskResponse.collection_task_id),
    ).rejects.toMatchObject({
      code: "CONTRACT_MISMATCH",
      blockedReasons: [
        { code: "ETAG_MISSING", message: "服务端未返回 ETag。" },
      ],
    });
  });

  it("fetches batch progress once with deduplicated task ids and checks scope", async () => {
    const fetchMock = vi.fn(
      async (_input: RequestInfo | URL, _init?: RequestInit) =>
        new Response(
          JSON.stringify({
            schema_version: "1",
            items: {
              "task-a": {
                schema_version: "1",
                collection_task_id: "task-a",
                organization_id: scope.organizationId,
                project_id: scope.projectId,
                status: "ACTIVE",
                as_of: "2026-06-01T00:00:00Z",
                received_package_count: 1,
                captured_duration_seconds: 10,
                duration_observed_package_count: 1,
                duration_unknown_package_count: 0,
                qc: {
                  evaluated_count: 1,
                  pass_count: 1,
                  risk_count: 0,
                  reject_count: 0,
                  pending_count: 0,
                  pass_rate: { numerator: 1, denominator: 1, value: 1 },
                },
                attainment: {
                  status: "IN_PROGRESS",
                  quality_status: "NOT_CONFIGURED",
                },
                observed_sources: { device_ids: [], camera_ids: [], topic_names: [] },
              },
            },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
    );
    vi.stubGlobal("fetch", fetchMock);

    const res = await collectionTaskGateway.batchProgress!(scope, ["task-a", "task-a"]);
    expect(Object.keys(res.items)).toEqual(["task-a"]);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0] ?? [];
    expect(url).toBe(
      `/api/v1/projects/${scope.projectId}/regions/${scope.regionCode}/collection-tasks:batch-progress`,
    );
    expect(init?.method).toBe("POST");
    expect(JSON.parse(String(init?.body))).toEqual({
      collection_task_ids: ["task-a"],
    });
  });

  it("uses generated cancel and reopen operations with ETag and idempotency", async () => {
    const fetchMock = vi.fn(
      async (_input: RequestInfo | URL, _init?: RequestInit) =>
        new Response(JSON.stringify(taskResponse), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
    );
    vi.stubGlobal("fetch", fetchMock);

    await collectionTaskGateway.cancel(
      scope,
      taskResponse.collection_task_id,
      '"v1"',
      "cancel-key",
    );
    await collectionTaskGateway.reopen(
      scope,
      taskResponse.collection_task_id,
      '"v2"',
      "reopen-key",
    );

    expect(fetchMock).toHaveBeenCalledTimes(2);
    for (const [index, suffix, etag, key] of [
      [0, ":cancel", '"v1"', "cancel-key"],
      [1, ":reopen", '"v2"', "reopen-key"],
    ] as const) {
      const [url, init] = fetchMock.mock.calls[index] ?? [];
      expect(url).toBe(
        `/api/v1/projects/project-a/collection-tasks/task-a${suffix}`,
      );
      expect(init?.method).toBe("POST");
      expect(init?.body).toBeUndefined();
      const headers = new Headers(init?.headers);
      expect(headers.get("If-Match")).toBe(etag);
      expect(headers.get("Idempotency-Key")).toBe(key);
    }
  });
});
