import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Scope } from "../../entities/scope";
import {
  configureRuntime,
  resetRuntimeConfigForTests,
} from "../config/runtime";
import { useShellStore } from "../scope/shell-store";
import { isSafeBearerToken, request, requestWithResponse } from "./http-client";
import { cancelActiveTransports } from "./transport-lifecycle";
import {
  createDomainError,
  isDomainError,
  type DomainError,
} from "./domain-error";

const activeScope: Scope = {
  organizationId: "org-a",
  projectId: "project-a",
  regionCode: "region-a",
};

const otherScope: Scope = {
  organizationId: "org-b",
  projectId: "project-b",
  regionCode: "region-b",
};

function installExplicitGrants() {
  useShellStore.getState().setSessionScopes(
    [activeScope, otherScope].map((scope) => ({
      organizationId: scope.organizationId,
      projectId: scope.projectId!,
      regionCodes: [scope.regionCode!],
      projectWide: false,
      capabilities: [],
    })),
    1,
  );
}

function explicitRequest(scope: Scope = activeScope, signal?: AbortSignal) {
  return request({
    method: "GET",
    path: `/projects/${scope.projectId ?? "project-a"}/storage/capacity`,
    scopeMode: "explicit",
    scope,
    ...(signal ? { signal } : {}),
  });
}

describe("explicit workspace HTTP requests", () => {
  it.each(["CAPABILITY_REQUIRED", "DATA_POLICY_DENIED"])(
    "refreshes authorization only for explicit capability denial: %s",
    async (code) => {
      const original = useShellStore.getState();
      vi.stubGlobal(
        "fetch",
        vi
          .fn()
          .mockResolvedValue(
            new Response(JSON.stringify({ code, detail: "Denied" }), {
              status: 403,
              headers: { "Content-Type": "application/json" },
            }),
          ),
      );
      await expect(explicitRequest()).rejects.toMatchObject({
        httpStatus: 403,
        problemCode: code,
      });
      const next = useShellStore.getState();
      expect(next.sessionToken).toBe(original.sessionToken);
      expect(next.bootstrapLoaded).toBe(code !== "CAPABILITY_REQUIRED");
      expect(next.sessionRevision).toBe(
        original.sessionRevision + (code === "CAPABILITY_REQUIRED" ? 1 : 0),
      );
    },
  );
  beforeEach(() => {
    configureTestRuntime();
    installExplicitGrants();
  });
  afterEach(() => {
    resetTestRuntime();
    useShellStore.getState().setSession(null, null);
  });

  it("keeps an authorized workspace independent from active selection and scope cancellation", async () => {
    let complete!: (response: Response) => void;
    let capturedSignal!: AbortSignal;
    const fetchMock = vi.fn((_input: unknown, init?: RequestInit) => {
      capturedSignal = init!.signal!;
      return new Promise<Response>((resolve) => {
        complete = resolve;
      });
    });
    vi.stubGlobal("fetch", fetchMock);
    const pending = explicitRequest();
    useShellStore.getState().beginScopeChange();
    useShellStore.getState().clearActiveScopeState();
    useShellStore.getState().setScope(otherScope);
    await cancelActiveTransports();
    expect(capturedSignal.aborted).toBe(false);
    const headers = new Headers(fetchMock.mock.calls[0]?.[1]?.headers);
    expect(headers.get("X-Organization-Id")).toBe(activeScope.organizationId);
    expect(headers.get("X-Project-Id")).toBe(activeScope.projectId);
    expect(headers.get("X-Region-Code")).toBe(activeScope.regionCode);
    complete(new Response(JSON.stringify({ workspace: "a" })));
    await expect(pending).resolves.toEqual({ workspace: "a" });
  });

  it("allows writes to an explicitly authorized project while the UI switches", async () => {
    stubResponse(new Response(JSON.stringify({ created: true })));
    useShellStore.getState().beginScopeChange();
    useShellStore.getState().setScope(otherScope);
    await expect(
      request({
        method: "POST",
        path: "/projects/project-a/storage/lifecycle-policies",
        scopeMode: "explicit",
        scope: activeScope,
        body: {},
      }),
    ).resolves.toEqual({ created: true });
  });

  it.each([
    { organizationId: "unknown" },
    { ...activeScope, projectId: "unknown" },
    { ...activeScope, regionCode: "unknown" },
  ])("rejects an ungranted scope before transport: %j", async (scope) => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    await expect(explicitRequest(scope)).rejects.toMatchObject({
      code: "PRECONDITION_FAILED",
      blockedReasons: [{ code: "SCOPE_NOT_GRANTED" }],
    });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("does not treat a selected but ungranted project as authorization", async () => {
    useShellStore.getState().setSessionScopes([], 2);
    vi.stubGlobal("fetch", vi.fn());
    await expect(explicitRequest()).rejects.toMatchObject({
      blockedReasons: [{ code: "SCOPE_NOT_GRANTED" }],
    });
    expect(fetch).not.toHaveBeenCalled();
  });

  it("aborts and rejects work when its grant is revoked, even if fetch ignores abort", async () => {
    let complete!: (response: Response) => void;
    let signal!: AbortSignal;
    vi.stubGlobal(
      "fetch",
      vi.fn((_input, init: RequestInit) => {
        signal = init.signal!;
        return new Promise<Response>((resolve) => {
          complete = resolve;
        });
      }),
    );
    const pending = explicitRequest();
    useShellStore.getState().setSessionScopes([], 2);
    expect(signal.aborted).toBe(true);
    complete(new Response(JSON.stringify({ stale: true })));
    await expect(pending).rejects.toMatchObject({
      blockedReasons: [{ code: "SCOPE_NOT_GRANTED" }],
    });
  });

  it("checks session identity again after a slow response body", async () => {
    let complete!: (body: string) => void;
    let signal!: AbortSignal;
    let bodyStarted!: () => void;
    const started = new Promise<void>((resolve) => {
      bodyStarted = resolve;
    });
    vi.stubGlobal(
      "fetch",
      vi.fn((_input, init: RequestInit) => {
        signal = init.signal!;
        return Promise.resolve({
          ok: true,
          status: 200,
          headers: new Headers(),
          text: () => {
            bodyStarted();
            return new Promise<string>((resolve) => {
              complete = resolve;
            });
          },
        } as Response);
      }),
    );
    const pending = explicitRequest();
    await started;
    useShellStore
      .getState()
      .setSession(
        { actorId: "new-actor", displayName: "new", roleIds: [] },
        "new-token",
      );
    installExplicitGrants();
    expect(signal.aborted).toBe(true);
    complete(JSON.stringify({ stale: true }));
    await expect(pending).rejects.toMatchObject({
      blockedReasons: [{ code: "SESSION_CHANGED" }],
    });
  });

  it("honors its owner's cancellation independently of UI cancellation", async () => {
    const owner = new AbortController();
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        owner.abort();
        return new Response(JSON.stringify({ ignoredAbort: true }));
      }),
    );
    await expect(
      explicitRequest(activeScope, owner.signal),
    ).rejects.toMatchObject({ code: "NETWORK_ERROR", retryable: false });
  });

  it("exposes ETag through the guarded transport and releases completed subscriptions", async () => {
    let signal!: AbortSignal;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_input, init: RequestInit) => {
        signal = init.signal!;
        return new Response(JSON.stringify({ version: 1 }), {
          headers: { ETag: '"version:1"' },
        });
      }),
    );
    const response = await requestWithResponse({
      method: "GET",
      path: "/projects/project-a/storage/capacity",
      scopeMode: "explicit",
      scope: activeScope,
    });
    expect(response.data).toEqual({ version: 1 });
    expect(response.headers.get("ETag")).toBe('"version:1"');
    useShellStore.getState().setSession(null, null);
    expect(signal.aborted).toBe(false);
  });
});

function problemResponse(
  body: unknown,
  status: number,
  headers?: HeadersInit,
): Response {
  const responseHeaders = new Headers(headers);
  responseHeaders.set("Content-Type", "application/problem+json");
  return new Response(JSON.stringify(body), {
    status,
    headers: responseHeaders,
  });
}

function stubResponse(response: Response): void {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response));
}

function scopedRequest(
  method: "GET" | "POST" = "GET",
  signal?: AbortSignal,
): Promise<unknown> {
  return request({
    method,
    path:
      method === "GET"
        ? "/projects/project-a/storage/capacity"
        : "/projects/project-a/storage/lifecycle-policies",
    scope: activeScope,
    signal,
  });
}

async function rejectedDomainError(
  promise: Promise<unknown>,
): Promise<DomainError & Error> {
  let caught: unknown;
  try {
    await promise;
  } catch (error) {
    caught = error;
  }
  expect(isDomainError(caught)).toBe(true);
  if (!isDomainError(caught))
    throw new Error("Expected a DomainError rejection");
  return caught;
}

function configureTestRuntime(): void {
  configureRuntime({
    apiBaseUrl: "/api/v1",
    sseBaseUrl: "/api/v1",
    buildVersion: "test-build",
    releaseEnv: "test",
  });
  const shell = useShellStore.getState();
  shell.finishScopeChange();
  shell.setSession(
    { actorId: "actor-a", displayName: "Actor A", roleIds: [] },
    "test-token",
  );
  shell.setScope(activeScope);
}

function resetTestRuntime(): void {
  vi.unstubAllGlobals();
  resetRuntimeConfigForTests();
}

describe("scoped HTTP requests", () => {
  beforeEach(configureTestRuntime);

  afterEach(resetTestRuntime);

  it("accepts only bounded visible-ASCII bearer tokens", () => {
    expect(isSafeBearerToken("!".repeat(4_096))).toBe(true);
    expect(isSafeBearerToken("")).toBe(false);
    expect(isSafeBearerToken("!".repeat(4_097))).toBe(false);
    expect(isSafeBearerToken("contains space")).toBe(false);
    expect(isSafeBearerToken("non-ascii-令牌")).toBe(false);
  });

  it("uses the bound scope for all scope headers", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );
    vi.stubGlobal("fetch", fetchMock);

    await request({
      method: "GET",
      path: "/projects/project-a/regions/region-a/data-sources/page",
      scope: activeScope,
    });

    const init = fetchMock.mock.calls[0]?.[1] as RequestInit | undefined;
    const headers = new Headers(init?.headers);
    expect(headers.get("X-Organization-Id")).toBe(activeScope.organizationId);
    expect(headers.get("X-Project-Id")).toBe(activeScope.projectId);
    expect(headers.get("X-Region-Code")).toBe(activeScope.regionCode);
  });

  it("sends a scoped binary upload body without JSON encoding", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue(new Response(null, { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);
    const body = new Blob(["raw-part"]);

    await request({
      method: "PUT",
      path: "/projects/project-a/regions/region-a/lerobot-imports/import-a/assets:upload-part",
      scope: activeScope,
      query: {
        datasetId: "dataset-a",
        path: "data/file.parquet",
        multipartUploadId: "upload-a",
        partNumber: 1,
      },
      binaryBody: body,
    });

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    const headers = new Headers(init.headers);
    expect(url).toContain("dataset_id=dataset-a");
    expect(url).toContain("path=data%2Ffile.parquet");
    expect(headers.get("Content-Type")).toBe("application/octet-stream");
    expect(headers.get("Authorization")).toBe("Bearer test-token");
    expect(init.body).toBe(body);
  });

  it("rejects mixed JSON and binary request bodies before fetch", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);

    await expect(
      request({
        method: "PUT",
        path: "/projects/project-a/regions/region-a/lerobot-imports/import-a/assets:upload-part",
        scope: activeScope,
        body: { invalid: true },
        binaryBody: new Blob(["raw-part"]),
      }),
    ).rejects.toThrow("mutually exclusive");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("rejects a stale bound scope before issuing a request", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);

    await expect(
      request({
        method: "GET",
        path: "/projects/project-b/regions/region-b/data-sources/page",
        scope: otherScope,
      }),
    ).rejects.toMatchObject({
      code: "PRECONDITION_FAILED",
      blockedReasons: [{ code: "SCOPE_CHANGED" }],
    });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("rejects a response when the active scope changes in flight", async () => {
    const fetchMock = vi.fn().mockImplementation(async () => {
      useShellStore.getState().setScope(otherScope);
      return problemResponse({ ok: true }, 200);
    });
    vi.stubGlobal("fetch", fetchMock);

    await expect(scopedRequest()).rejects.toMatchObject({
      code: "PRECONDITION_FAILED",
      problemCode: null,
      blockedReasons: [{ code: "SCOPE_CHANGED" }],
    });
    expect(fetchMock).toHaveBeenCalledOnce();
  });

  it("blocks writes while a scope transition is in progress", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    useShellStore.getState().beginScopeChange();

    await expect(scopedRequest("POST")).rejects.toMatchObject({
      code: "PRECONDITION_FAILED",
      problemCode: null,
      blockedReasons: [{ code: "SCOPE_SWITCH_IN_PROGRESS" }],
    });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("keeps session-scoped account requests independent from project changes", async () => {
    const fetchMock = vi.fn().mockImplementation(async () => {
      useShellStore.getState().setScope(otherScope);
      return new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });
    vi.stubGlobal("fetch", fetchMock);

    await expect(
      request({
        method: "GET",
        path: "/auth/session/bootstrap",
        scopeMode: "session",
      }),
    ).resolves.toEqual({ ok: true });

    const init = fetchMock.mock.calls[0]?.[1] as RequestInit;
    const headers = new Headers(init.headers);
    expect(headers.get("Authorization")).toBe("Bearer test-token");
    expect(headers.get("X-Organization-Id")).toBeNull();
    expect(headers.get("X-Project-Id")).toBeNull();
    expect(headers.get("X-Region-Code")).toBeNull();
  });

  it("uses an explicit session bearer instead of shell state without tenant headers", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );
    vi.stubGlobal("fetch", fetchMock);

    await request({
      method: "GET",
      path: "/auth/session/bootstrap",
      scopeMode: "session",
      bearerToken: "issued-session-token",
    });

    const init = fetchMock.mock.calls[0]?.[1] as RequestInit;
    const headers = new Headers(init.headers);
    expect(headers.get("Authorization")).toBe("Bearer issued-session-token");
    expect(headers.get("X-Organization-Id")).toBeNull();
    expect(headers.get("X-Project-Id")).toBeNull();
    expect(headers.get("X-Region-Code")).toBeNull();
  });

  it("rejects explicit bearers outside session mode or with unsafe characters", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);

    await expect(
      request({
        method: "GET",
        path: "/auth/config",
        scopeMode: "public",
        bearerToken: "issued-session-token",
      }),
    ).rejects.toThrow("Explicit bearer tokens require session scope mode");
    await expect(
      request({
        method: "GET",
        path: "/projects/project-a/storage/capacity",
        scope: activeScope,
        bearerToken: "issued-session-token",
      }),
    ).rejects.toThrow("Explicit bearer tokens require session scope mode");
    await expect(
      request({
        method: "GET",
        path: "/auth/session/bootstrap",
        scopeMode: "session",
        bearerToken: "unsafe token",
      }),
    ).rejects.toThrow("Explicit bearer tokens must contain visible ASCII only");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("honors caller aborts for explicit-token session bootstrap reads", async () => {
    const controller = new AbortController();
    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation(
        (_: string, init: RequestInit) =>
          new Promise<Response>((_, reject) => {
            init.signal?.addEventListener(
              "abort",
              () => reject(new DOMException("Aborted", "AbortError")),
              { once: true },
            );
          }),
      ),
    );

    const pending = request({
      method: "GET",
      path: "/auth/session/bootstrap",
      scopeMode: "session",
      bearerToken: "issued-session-token",
      signal: controller.signal,
    });
    controller.abort("route-unmounted");

    const error = await rejectedDomainError(pending);
    expect(error).toMatchObject({
      code: "NETWORK_ERROR",
      message: "请求已取消",
      retryable: false,
    });
  });

  it("omits bearer and tenant scope headers for public discovery", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );
    vi.stubGlobal("fetch", fetchMock);

    await request({
      method: "GET",
      path: "/auth/config",
      scopeMode: "public",
      cache: "no-store",
    });

    const init = fetchMock.mock.calls[0]?.[1] as RequestInit;
    const headers = new Headers(init.headers);
    expect(headers.get("Authorization")).toBeNull();
    expect(headers.get("X-Organization-Id")).toBeNull();
    expect(headers.get("X-Project-Id")).toBeNull();
    expect(headers.get("X-Region-Code")).toBeNull();
    expect(init.cache).toBe("no-store");
  });

  it("sends a bounded public challenge response without bearer or tenant headers", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );
    vi.stubGlobal("fetch", fetchMock);

    await request({
      method: "POST",
      path: "/auth/sessions",
      scopeMode: "public",
      authChallengeResponse: "opaque-turnstile-response",
      body: { username: "challenge-user", password: "independent-password" },
    });

    const headers = new Headers(
      (fetchMock.mock.calls[0]?.[1] as RequestInit).headers,
    );
    expect(headers.get("X-Auth-Challenge-Response")).toBe(
      "opaque-turnstile-response",
    );
    expect(headers.get("Authorization")).toBeNull();
    expect(headers.get("X-Organization-Id")).toBeNull();
    expect(headers.get("X-Project-Id")).toBeNull();
    expect(headers.get("X-Region-Code")).toBeNull();

    await expect(
      request({
        method: "POST",
        path: "/auth/sessions",
        scopeMode: "session",
        authChallengeResponse: "opaque-turnstile-response",
      }),
    ).rejects.toThrow(
      "Authentication challenge responses require public scope mode",
    );
    await expect(
      request({
        method: "POST",
        path: "/auth/sessions",
        scopeMode: "public",
        authChallengeResponse: "has space",
      }),
    ).rejects.toThrow(
      "Authentication challenge responses must be visible ASCII",
    );
  });

  it("cancels only active-scope requests during a project scope change", async () => {
    const pending: Array<{
      resolve: (response: Response) => void;
      signal: AbortSignal;
    }> = [];
    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation(
        (_: string, init: RequestInit) =>
          new Promise<Response>((resolve, reject) => {
            const signal = init.signal as AbortSignal;
            signal.addEventListener(
              "abort",
              () => reject(new DOMException("Aborted", "AbortError")),
              { once: true },
            );
            pending.push({ resolve, signal });
          }),
      ),
    );

    const activeRequest = scopedRequest();
    const publicRequest = request({
      method: "GET",
      path: "/auth/config",
      scopeMode: "public",
    });
    const sessionRequest = request({
      method: "GET",
      path: "/auth/session/bootstrap",
      scopeMode: "session",
    });
    expect(pending).toHaveLength(3);

    await cancelActiveTransports();
    expect(pending[0]?.signal.aborted).toBe(true);
    expect(pending.slice(1).every(({ signal }) => !signal.aborted)).toBe(true);
    const activeError = await rejectedDomainError(activeRequest);
    expect(activeError).toMatchObject({
      code: "NETWORK_ERROR",
      retryable: false,
    });
    for (const { resolve } of pending.slice(1)) {
      resolve(
        new Response(JSON.stringify({ ok: true }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      );
    }
    await expect(Promise.all([publicRequest, sessionRequest])).resolves.toEqual(
      [{ ok: true }, { ok: true }],
    );
  });
});

describe("HTTP response handling", () => {
  it("streams downloads into a sink without collecting a Blob", async () => {
    const response = new Response(new Uint8Array([80, 75, 3, 4]));
    const blob = vi.spyOn(response, "blob");
    stubResponse(response);
    const write = vi.fn();
    const close = vi.fn();
    await request<void>({
      method: "POST",
      path: "/projects/project-a/regions/region-a/lerobot-imports/archive",
      scope: activeScope,
      body: { import_ids: ["source-a", "source-b"] },
      downloadTo: new WritableStream({ write, close }),
    });
    expect(write).toHaveBeenCalledWith(
      new Uint8Array([80, 75, 3, 4]),
      expect.anything(),
    );
    expect(close).toHaveBeenCalledOnce();
    expect(blob).not.toHaveBeenCalled();
  });

  it("cancels a streamed download and aborts its sink when the session ends", async () => {
    installExplicitGrants();
    const cancel = vi.fn();
    const abort = vi.fn();
    const write = vi.fn();
    stubResponse(
      new Response(
        new ReadableStream({
          start(controller) {
            controller.enqueue(new Uint8Array([80, 75]));
          },
          cancel,
        }),
      ),
    );
    const pending = request<void>({
      method: "POST",
      path: "/projects/project-a/regions/region-a/lerobot-imports/archive",
      scope: activeScope,
      scopeMode: "explicit",
      downloadTo: new WritableStream({ write, abort }),
    });
    const caught = rejectedDomainError(pending);
    await vi.waitFor(() => expect(write).toHaveBeenCalled());
    useShellStore.getState().setSession(null, null);
    expect(await caught).toMatchObject({
      code: "PRECONDITION_FAILED",
      blockedReasons: [{ code: "SESSION_CHANGED" }],
    });
    expect(abort).toHaveBeenCalledOnce();
    expect(cancel).toHaveBeenCalledOnce();
  });

  it("parses archive errors without writing the problem response to the download", async () => {
    stubResponse(
      problemResponse(
        { code: "RAW_SOURCE_NOT_FOUND", detail: "原始数据不存在" },
        404,
      ),
    );
    const write = vi.fn();
    const error = await rejectedDomainError(
      request({
        method: "POST",
        path: "/projects/project-a/regions/region-a/lerobot-imports/archive",
        scope: activeScope,
        downloadTo: new WritableStream({ write }),
      }),
    );
    expect(error.problemCode).toBe("RAW_SOURCE_NOT_FOUND");
    expect(write).not.toHaveBeenCalled();
  });

  it("preserves downloaded JSON bytes without parsing and reserializing them", async () => {
    const bytes = ' { "value": 1 }\n';
    stubResponse(
      new Response(bytes, { headers: { "Content-Type": "application/json" } }),
    );
    const result = await request<Blob>({
      method: "GET",
      path: "/annotation-tasks/task-a/annotation-file",
      scope: activeScope,
      responseType: "blob",
    });
    expect(await result.text()).toBe(bytes);
  });

  it("rejects a tenant switch while download bytes are being read", async () => {
    let finish!: (blob: Blob) => void;
    const response = new Response(null);
    vi.spyOn(response, "blob").mockReturnValue(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    stubResponse(response);
    const pending = request<Blob>({
      method: "GET",
      path: "/annotation-tasks/task-a/annotation-file",
      scope: activeScope,
      responseType: "blob",
    });
    await vi.waitFor(() => expect(response.blob).toHaveBeenCalled());
    useShellStore.getState().setScope(otherScope);
    finish(new Blob(["old-tenant-data"]));
    expect(await rejectedDomainError(pending)).toMatchObject({
      code: "PRECONDITION_FAILED",
      blockedReasons: [{ code: "SCOPE_CHANGED" }],
    });
  });

  it("parses download permission failures through the normal error contract", async () => {
    stubResponse(
      problemResponse(
        { code: "CAPABILITY_REQUIRED", detail: "No download permission" },
        403,
      ),
    );
    const error = await rejectedDomainError(
      request({
        method: "GET",
        path: "/annotation-tasks/task-a/annotation-file",
        scope: activeScope,
        responseType: "blob",
      }),
    );
    expect(error.problemCode).toBe("CAPABILITY_REQUIRED");
  });
  beforeEach(configureTestRuntime);
  afterEach(resetTestRuntime);

  it("fails closed before fetch for an operation absent from the runtime OpenAPI", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);

    await expect(
      request({
        method: "GET",
        path: "/projects/project-a/draft-only-endpoint",
      }),
    ).rejects.toMatchObject({
      code: "CONTRACT_MISMATCH",
      problemCode: "RUNTIME_OPERATION_UNDECLARED",
      blockedReasons: [{ code: "RUNTIME_OPERATION_UNDECLARED" }],
    });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("allows runtime routes with a parameter followed by an action suffix", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({
          request_id: "request-a",
          project_id: activeScope.projectId,
          status: "APPROVED",
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      ),
    );
    vi.stubGlobal("fetch", fetchMock);

    await expect(
      request({
        method: "POST",
        path: "/organizations/org-a/projects/project-a/membership-requests/request-a:approve",
        scope: activeScope,
        body: { reason: null },
      }),
    ).resolves.toMatchObject({ status: "APPROVED" });
    expect(fetchMock).toHaveBeenCalledOnce();
  });

  it("parses RFC 9457 403 responses without replacing the frontend classification", async () => {
    stubResponse(
      problemResponse(
        {
          type: "about:blank",
          title: "Forbidden",
          status: 403,
          detail: "当前账户缺少所需能力",
          code: "CAPABILITY_REQUIRED",
          request_id: "req-403",
          retryable: false,
          details: {},
        },
        403,
      ),
    );

    await expect(scopedRequest()).rejects.toMatchObject({
      code: "FORBIDDEN",
      problemCode: "CAPABILITY_REQUIRED",
      message: "当前账户缺少所需能力",
      requestId: "req-403",
      retryable: false,
      httpStatus: 403,
    });
  });

  it("parses RFC 9457 401 responses and preserves the stable problem code", async () => {
    stubResponse(
      problemResponse(
        {
          type: "about:blank",
          title: "Unauthorized",
          status: 401,
          code: "AUTHENTICATION_REQUIRED",
          retryable: false,
        },
        401,
      ),
    );

    await expect(scopedRequest()).rejects.toMatchObject({
      code: "UNAUTHENTICATED",
      problemCode: "AUTHENTICATION_REQUIRED",
      message: "登录状态已失效，请重新登录",
      httpStatus: 401,
    });
    expect(useShellStore.getState().sessionToken).toBeNull();
    expect(useShellStore.getState().sessionExpired).toBe(true);
  });

  it("does not invalidate the active shell session for a rejected explicit bearer", async () => {
    stubResponse(
      problemResponse(
        {
          title: "Unauthorized",
          status: 401,
          code: "AUTHENTICATION_REQUIRED",
        },
        401,
      ),
    );

    await expect(
      request({
        method: "GET",
        path: "/auth/session/bootstrap",
        scopeMode: "session",
        bearerToken: "newly-issued-token",
      }),
    ).rejects.toMatchObject({ httpStatus: 401 });

    expect(useShellStore.getState().sessionToken).toBe("test-token");
    expect(useShellStore.getState().sessionExpired).toBe(false);
  });

  it("parses and clamps only decimal Retry-After delay-seconds", async () => {
    const cases = [
      { status: 429, header: "30", body: 10, expected: 30 },
      { status: 429, header: "99999999999999999999", expected: 86_400 },
      { status: 503, header: "Wed, 21 Oct 2015 07:28:00 GMT", expected: null },
      { status: 429, header: "30.5", expected: null },
      { status: 429, header: "0", expected: null },
      { status: 403, header: "30", expected: null },
      { status: 503, body: 45, expected: 45 },
      { status: 429, body: 90_000, expected: 86_400 },
    ] as const;

    for (const testCase of cases) {
      stubResponse(
        problemResponse(
          {
            title: "Retry later",
            status: testCase.status,
            code: "RETRY_LATER",
            retry_after_seconds: "body" in testCase ? testCase.body : undefined,
          },
          testCase.status,
          "header" in testCase ? { "Retry-After": testCase.header } : undefined,
        ),
      );
      const error = await rejectedDomainError(scopedRequest());
      expect(error.retryAfterSeconds).toBe(testCase.expected);
    }
  });

  it("projects allowlisted field errors from RFC 9457 422 details", async () => {
    stubResponse(
      problemResponse(
        {
          type: "about:blank",
          title: "Validation Error",
          status: 422,
          detail: "请求字段无效",
          code: "REQUEST_VALIDATION_FAILED",
          retryable: false,
          details: {
            field_errors: [
              { path: "/timezone", code: "INVALID", message: "时区无效" },
            ],
            operation_errors: [
              {
                code: "QUERY_INVALID",
                message: "查询组合无效",
                operation_id: "dashboard-query",
              },
            ],
            blocked_reasons: [{ code: "POLICY_BLOCKED", message: "策略阻断" }],
          },
        },
        422,
      ),
    );

    await expect(scopedRequest()).rejects.toMatchObject({
      code: "VALIDATION_ERROR",
      problemCode: "REQUEST_VALIDATION_FAILED",
      fieldErrors: [
        { path: "/timezone", code: "INVALID", message: "时区无效" },
      ],
      operationErrors: [
        {
          code: "QUERY_INVALID",
          message: "查询组合无效",
          operationId: "dashboard-query",
        },
      ],
      blockedReasons: [{ code: "POLICY_BLOCKED", message: "策略阻断" }],
      httpStatus: 422,
    });
  });

  it("marks RFC 9457 429 responses retryable only when the value is exactly true", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        problemResponse(
          {
            title: "Too Many Requests",
            status: 429,
            detail: "请稍后重试",
            code: "DASHBOARD_QUERY_RATE_LIMITED",
            retryable: true,
          },
          429,
        ),
      )
      .mockResolvedValueOnce(
        problemResponse(
          {
            title: "Too Many Requests",
            status: 429,
            detail: "请稍后重试",
            code: "DASHBOARD_QUERY_RATE_LIMITED",
            retryable: "true",
          },
          429,
        ),
      );
    vi.stubGlobal("fetch", fetchMock);

    const retryableError = await rejectedDomainError(scopedRequest());
    expect(retryableError).toMatchObject({
      code: "RATE_LIMITED",
      problemCode: "DASHBOARD_QUERY_RATE_LIMITED",
      retryable: true,
      httpStatus: 429,
    });
    const malformedRetryableError = await rejectedDomainError(scopedRequest());
    expect(malformedRetryableError.retryable).toBe(false);
  });

  it("uses only the sanitized 500 detail and ignores unapproved nested fields", async () => {
    stubResponse(
      problemResponse(
        {
          type: "about:blank",
          title: "Internal Server Error",
          status: 500,
          detail: "服务暂时不可用",
          code: "INTERNAL_SERVER_ERROR",
          request_id: "req-500",
          retryable: false,
          details: {
            exception: "DatabasePasswordError",
            stack: "secret internal stack",
            signed_url: "https://storage.invalid/private?signature=secret",
            object_path: "private/project/object",
            nested: { password: "secret" },
          },
        },
        500,
      ),
    );

    const error = await rejectedDomainError(scopedRequest());
    expect(error).toMatchObject({
      code: "SERVER_ERROR",
      problemCode: "INTERNAL_SERVER_ERROR",
      message: "服务暂时不可用",
      requestId: "req-500",
      httpStatus: 500,
      fieldErrors: [],
      operationErrors: [],
      blockedReasons: [],
    });
    expect(JSON.stringify(error)).not.toContain("secret");
    expect(JSON.stringify(error)).not.toContain("private/project/object");
  });

  it("uses the real HTTP status when the Problem Details status disagrees", async () => {
    stubResponse(
      problemResponse(
        {
          title: "Forged server error",
          status: 500,
          detail: "权限不足",
          code: "CAPABILITY_REQUIRED",
          request_id: "req-mismatch",
          retryable: false,
        },
        403,
      ),
    );

    await expect(scopedRequest()).rejects.toMatchObject({
      code: "FORBIDDEN",
      problemCode: "CAPABILITY_REQUIRED",
      httpStatus: 403,
    });
  });

  it.each([
    ["an empty body", () => new Response(null, { status: 502 })],
    [
      "an HTML body",
      () =>
        new Response("<html><body>private upstream failure</body></html>", {
          status: 502,
          headers: { "Content-Type": "text/html" },
        }),
    ],
    ["JSON null", () => problemResponse(null, 502)],
    [
      "a JSON array",
      () => problemResponse([{ detail: "private array detail" }], 502),
    ],
    [
      "malformed JSON fields",
      () =>
        problemResponse(
          {
            title: ["private title"],
            status: 403,
            detail: { internal: "private detail" },
            code: { value: "PRIVATE_CODE" },
            request_id: ["private-request"],
            retryable: "true",
            details: ["private nested details"],
          },
          502,
        ),
    ],
  ])(
    "fails closed for %s without reporting a network error",
    async (_name, responseFactory) => {
      stubResponse(responseFactory());

      const error = await rejectedDomainError(scopedRequest());
      expect(error).toMatchObject({
        code: "SERVER_ERROR",
        problemCode: null,
        message: "请求未成功完成",
        fieldErrors: [],
        operationErrors: [],
        blockedReasons: [],
        requestId: null,
        retryable: false,
        httpStatus: 502,
      });
      expect(error.message).not.toContain("[object Object]");
      expect(error.message).not.toContain("private");
    },
  );

  it("keeps fetch failures as retryable GET network errors", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockRejectedValue(new TypeError("Failed to fetch")),
    );

    await expect(scopedRequest()).rejects.toMatchObject({
      code: "NETWORK_ERROR",
      problemCode: null,
      message: "网络连接失败",
      retryable: true,
      httpStatus: null,
    });
  });

  it("rethrows an existing DomainError without wrapping it", async () => {
    const original = createDomainError({
      code: "CONTRACT_MISMATCH",
      problemCode: "UPSTREAM_CONTRACT_MISMATCH",
      message: "合同不匹配",
      fieldErrors: [],
      operationErrors: [],
      blockedReasons: [],
      requestId: "req-existing",
      retryable: false,
      httpStatus: null,
    });
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(original));

    const caught = await rejectedDomainError(scopedRequest());
    expect(caught).toBe(original);
  });

  it("does not mark non-GET network failures as retryable", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockRejectedValue(new TypeError("Failed to fetch")),
    );

    await expect(scopedRequest("POST")).rejects.toMatchObject({
      code: "NETWORK_ERROR",
      problemCode: null,
      retryable: false,
      httpStatus: null,
    });
  });

  it("keeps aborted requests as non-retryable network errors", async () => {
    const controller = new AbortController();
    controller.abort("test-abort");
    vi.stubGlobal(
      "fetch",
      vi.fn().mockRejectedValue(new DOMException("Aborted", "AbortError")),
    );

    await expect(scopedRequest("GET", controller.signal)).rejects.toMatchObject(
      {
        code: "NETWORK_ERROR",
        problemCode: null,
        message: "请求已取消",
        retryable: false,
        httpStatus: null,
      },
    );
  });

  it("returns successful 200 JSON data unchanged", async () => {
    const data = { data: { id: "resource-1" }, request_id: "req-success" };
    stubResponse(
      new Response(JSON.stringify(data), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );

    await expect(scopedRequest()).resolves.toEqual(data);
  });

  it("normalizes omitted problem codes and recognizes created DomainErrors", () => {
    const error = createDomainError({
      code: "CONTRACT_MISMATCH",
      message: "合同不匹配",
      fieldErrors: [],
      operationErrors: [],
      blockedReasons: [],
      requestId: null,
      retryable: false,
      httpStatus: null,
    });

    expect(error.problemCode).toBeNull();
    expect(error.retryAfterSeconds).toBeNull();
    expect(isDomainError(error)).toBe(true);
  });
});


describe("binaryBody upload progress transport", () => {
  beforeEach(() => {
    configureTestRuntime();
    installExplicitGrants();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    resetTestRuntime();
    useShellStore.getState().setSession(null, null);
  });

  it("streams binaryBody via XHR with headers, progress events, and DomainError handling", async () => {
    const capturedHeaders: Record<string, string> = {};
    let shouldFail = false;

    class MockXhr {
      status = 200;
      statusText = "OK";
      response: unknown = "";
      responseType = "";
      upload = {
        onprogress: null as ((event: ProgressEvent) => void) | null,
      };
      onload: (() => void) | null = null;
      onerror: (() => void) | null = null;
      onabort: (() => void) | null = null;
      ontimeout: (() => void) | null = null;

      open(): void {}
      setRequestHeader(name: string, value: string): void {
        capturedHeaders[name.toLowerCase()] = value;
      }
      getAllResponseHeaders(): string {
        return shouldFail
          ? "content-type: application/problem+json\r\nx-request-id: req-xhr-500\r\n"
          : "content-type: application/json\r\netag: \"etag-1\"\r\n";
      }
      send(): void {
        this.upload.onprogress?.({
          lengthComputable: true,
          loaded: 4,
          total: 8,
        } as ProgressEvent);
        if (shouldFail) {
          this.status = 500;
          this.statusText = "Internal Server Error";
          this.response = JSON.stringify({
            code: "INTERNAL_SERVER_ERROR",
            detail: "Upstream failed",
            request_id: "req-xhr-500",
          });
        } else {
          this.status = 200;
          this.response = JSON.stringify({ ok: true });
        }
        this.onload?.();
      }
      abort(): void {
        this.onabort?.();
      }
    }

    vi.stubGlobal("XMLHttpRequest", MockXhr as unknown as typeof XMLHttpRequest);
    const seen: number[] = [];
    const okResponse = await requestWithResponse<{ ok: boolean }>({
      method: "PUT",
      path: "/projects/project-a/regions/region-a/lerobot-imports/imp-1/assets:upload-part",
      scopeMode: "explicit",
      scope: activeScope,
      binaryBody: new Blob(["12345678"]),
      onUploadProgress: (loaded) => seen.push(loaded),
    });

    expect(okResponse.status).toBe(200);
    expect(okResponse.data).toEqual({ ok: true });
    expect(okResponse.headers.get("etag")).toBe('"etag-1"');
    expect(seen).toEqual([4]);
    expect(capturedHeaders["content-type"]).toBe("application/octet-stream");
    expect(capturedHeaders["x-project-id"]).toBe("project-a");

    shouldFail = true;
    await expect(
      request({
        method: "PUT",
        path: "/projects/project-a/regions/region-a/lerobot-imports/imp-1/assets:upload-part",
        scopeMode: "explicit",
        scope: activeScope,
        binaryBody: new Blob(["12345678"]),
        onUploadProgress: () => {},
      }),
    ).rejects.toMatchObject({
      httpStatus: 500,
      problemCode: "INTERNAL_SERVER_ERROR",
      requestId: "req-xhr-500",
    });
  });
});
