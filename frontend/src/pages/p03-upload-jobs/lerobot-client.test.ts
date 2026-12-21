// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createDomainError } from "../../shared/api/domain-error";
import type { LeRobotFolderSelection } from "../../features/ingest/upload/upload-contract";
import {
  buildLeRobotImportManifest,
  LEROBOT_MULTIPART_BYTES,
  LeRobotUploadFailure,
  MAX_SAME_ORIGIN_PROXY_PARTS,
  uploadNativeLeRobot,
  type LeRobotImportAccepted,
  type LeRobotUploadProgress,
} from "../../features/ingest/upload/lerobot-client";

const { requestMock } = vi.hoisted(() => ({ requestMock: vi.fn() }));

vi.mock("../../shared/api/http-client", () => ({ request: requestMock }));

const scope = {
  organizationId: "org-a",
  projectId: "project-a",
  regionCode: "cn-hz",
};
const binding = {
  datasetId: "dataset-a",
  collectionTaskId: "task-a",
  robotId: "robot-a",
};
const importId = "a".repeat(32);
const root = "/projects/project-a/regions/cn-hz/lerobot-imports";

function oneFileSelection(): LeRobotFolderSelection {
  const file = new File(["raw"], "info.json");
  return {
    format: "lerobot",
    version: "v3.0",
    robotType: "unitree_g1",
    rootDirectory: "source",
    info: { total_episodes: 1 },
    episodeCount: 1,
    sourceFiles: [{ file, path: "meta/info.json" }],
    sourceBytes: file.size,
  };
}

function accepted(): LeRobotImportAccepted {
  return {
    schema_version: "lerobot-web-import-accepted/v1",
    import_id: importId,
    status: "EPISODES_QUEUED",
    episode_count: 1,
    source_file_count: 1,
    episode_task_count: 1,
    episode_plan_key: "derived/plan.json",
  };
}

class FailingDirectUpload {
  status = 0;
  timeout = 0;
  upload = { onprogress: null as ((event: ProgressEvent) => void) | null };
  onload: (() => void) | null = null;
  onerror: (() => void) | null = null;
  onabort: (() => void) | null = null;
  ontimeout: (() => void) | null = null;

  open(): void {}

  send(): void {
    this.onerror?.();
  }
}

describe("native LeRobot upload contract", () => {
  it("preserves detected processing revisions and omits the field for historical manifests", () => {
    const selection = oneFileSelection();
    expect(
      buildLeRobotImportManifest(selection, {
        ...binding,
        processingCapabilityRevision: "server-profile/7",
      }).processing_capability_revision,
    ).toBe("server-profile/7");
    expect(buildLeRobotImportManifest(selection, binding)).not.toHaveProperty(
      "processing_capability_revision",
    );
  });
  beforeEach(() => {
    requestMock.mockReset();
  });
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
  });

  it("uses only the platform proxy when the local transport is configured", async () => {
    vi.stubEnv("VITE_LEROBOT_UPLOAD_TRANSPORT", "proxy");
    const direct = vi.fn(() => {
      throw new Error("direct object upload must not be used");
    });
    vi.stubGlobal("XMLHttpRequest", direct);
    requestMock.mockImplementation(
      async (options: { method: string; path: string }) => {
        if (options.path === root)
          return {
            import_id: importId,
            assets: [
              {
                path: "meta/info.json",
                multipart_upload_id: "upload-a",
                parts: [],
                completed: false,
              },
            ],
          };
        if (options.path.endsWith(":commit")) return accepted();
        if (options.path.endsWith("assets:authorize-parts"))
          return {
            path: "meta/info.json",
            completed: false,
            parts: [
              {
                part_number: 1,
                url: "http://127.0.0.1:9000/unused",
                expires_at: "2026-09-17T10:00:00Z",
              },
            ],
          };
        if (
          options.path.endsWith("assets:complete") ||
          options.method === "PUT"
        )
          return undefined;
        throw new Error(`Unexpected request ${options.path}`);
      },
    );
    await expect(
      uploadNativeLeRobot(scope, oneFileSelection(), binding, () => {}),
    ).resolves.toEqual(accepted());
    expect(direct).not.toHaveBeenCalled();
    expect(
      requestMock.mock.calls.some(([options]) => options.method === "PUT"),
    ).toBe(true);
  });

  it("declares original files and never invents an MCAP Raw", () => {
    const info = {
      codebase_version: "v3.0",
      robot_type: "unitree_g1",
      total_episodes: 1,
    };
    const video = new File(["video"], "file.mp4");
    Object.defineProperty(video, "size", {
      value: LEROBOT_MULTIPART_BYTES + 1,
    });
    const sourceFiles = [
      {
        file: new File([JSON.stringify(info)], "info.json"),
        path: "meta/info.json",
      },
      { file: new File(["meta"], "tasks.jsonl"), path: "meta/tasks.jsonl" },
      { file: video, path: "videos/camera/chunk-000/file-000.mp4" },
    ];
    const selection: LeRobotFolderSelection = {
      format: "lerobot",
      version: "v3.0",
      robotType: "unitree_g1",
      rootDirectory: "source",
      info,
      episodeCount: 1,
      sourceFiles,
      sourceBytes: sourceFiles.reduce(
        (total, item) => total + item.file.size,
        0,
      ),
    };

    const manifest = buildLeRobotImportManifest(selection, {
      datasetId: "dataset-a",
      collectionTaskId: "task-a",
      robotId: "robot-a",
    });

    expect(manifest.files.map((item) => item.path)).toEqual(
      sourceFiles.map((item) => item.path),
    );
    expect(manifest.files[2]?.part_count).toBe(2);
    expect(manifest.files.some((item) => item.path.endsWith(".mcap"))).toBe(
      false,
    );
  });

  it("falls back to the scoped platform route when object-store direct PUT fails", async () => {
    vi.stubGlobal(
      "XMLHttpRequest",
      FailingDirectUpload as unknown as typeof XMLHttpRequest,
    );
    requestMock.mockImplementation(
      async (options: { method: string; path: string }) => {
        if (options.method === "POST" && options.path === root) {
          return {
            schema_version: "lerobot-web-import-grant/v1",
            import_id: importId,
            assets: [
              {
                path: "meta/info.json",
                multipart_upload_id: "upload-a",
                parts: [],
                completed: false,
              },
            ],
          };
        }
        if (options.path.endsWith("assets:authorize-parts")) {
          return {
            path: "meta/info.json",
            completed: false,
            parts: [
              {
                part_number: 1,
                url: "https://oss.invalid/direct-part",
                expires_at: "2026-09-01T10:00:00Z",
              },
            ],
          };
        }
        if (options.method === "PUT") return undefined;
        if (options.path.endsWith("assets:complete")) return undefined;
        if (options.path.endsWith(":commit")) return accepted();
        throw new Error(`Unexpected request ${options.method} ${options.path}`);
      },
    );
    const progress: LeRobotUploadProgress[] = [];

    await expect(
      uploadNativeLeRobot(scope, oneFileSelection(), binding, (value) =>
        progress.push(value),
      ),
    ).resolves.toEqual(accepted());

    const proxyCall = requestMock.mock.calls.find(
      ([options]) => (options as { method: string }).method === "PUT",
    )?.[0] as
      | {
          path: string;
          query: Record<string, unknown>;
          binaryBody: Blob;
        }
      | undefined;
    expect(proxyCall?.path).toBe(`${root}/${importId}/assets:upload-part`);
    expect(proxyCall?.query).toEqual({
      datasetId: "dataset-a",
      path: "meta/info.json",
      multipartUploadId: "upload-a",
      partNumber: 1,
    });
    expect(proxyCall?.binaryBody.size).toBe(3);
    expect(progress.some((value) => value.transferMode === "proxy")).toBe(true);
  });

  it("automatically retries retryable platform proxy failures", async () => {
    vi.useFakeTimers();
    vi.stubGlobal(
      "XMLHttpRequest",
      FailingDirectUpload as unknown as typeof XMLHttpRequest,
    );
    let proxyAttempts = 0;
    requestMock.mockImplementation(
      async (options: { method: string; path: string }) => {
        if (options.method === "POST" && options.path === root) {
          return {
            schema_version: "lerobot-web-import-grant/v1",
            import_id: importId,
            assets: [
              {
                path: "meta/info.json",
                multipart_upload_id: "upload-a",
                parts: [],
                completed: false,
              },
            ],
          };
        }
        if (options.path.endsWith("assets:authorize-parts")) {
          return {
            path: "meta/info.json",
            completed: false,
            parts: [
              {
                part_number: 1,
                url: "https://oss.invalid/direct-part",
                expires_at: "2026-09-01T10:00:00Z",
              },
            ],
          };
        }
        if (options.method === "PUT") {
          proxyAttempts += 1;
          if (proxyAttempts < 3) {
            throw createDomainError({
              code: "SERVER_ERROR",
              problemCode: "INTERNAL_SERVER_ERROR",
              message: "The server could not complete the request.",
              fieldErrors: [],
              operationErrors: [],
              blockedReasons: [],
              requestId: `request-${proxyAttempts}`,
              retryable: true,
              httpStatus: 500,
            });
          }
          return undefined;
        }
        if (options.path.endsWith("assets:complete")) return undefined;
        if (options.path.endsWith(":commit")) return accepted();
        throw new Error(`Unexpected request ${options.method} ${options.path}`);
      },
    );

    const upload = uploadNativeLeRobot(
      scope,
      oneFileSelection(),
      binding,
      () => {},
    );
    await vi.runAllTimersAsync();

    await expect(upload).resolves.toEqual(accepted());
    expect(proxyAttempts).toBe(3);
  });

  it("skips parts already persisted in the resumed server session", async () => {
    requestMock.mockImplementation(
      async (options: { method: string; path: string }) => {
        if (options.method === "POST" && options.path === root) {
          return {
            schema_version: "lerobot-web-import-grant/v1",
            import_id: importId,
            assets: [
              {
                path: "meta/info.json",
                multipart_upload_id: "upload-a",
                parts: [],
                completed: false,
              },
            ],
          };
        }
        if (options.path.endsWith("assets:authorize-parts")) {
          return {
            path: "meta/info.json",
            completed: false,
            uploaded_part_numbers: [1],
            parts: [],
          };
        }
        if (options.path.endsWith("assets:complete")) return undefined;
        if (options.path.endsWith(":commit")) return accepted();
        throw new Error(`Unexpected request ${options.method} ${options.path}`);
      },
    );
    const progress: LeRobotUploadProgress[] = [];

    await expect(
      uploadNativeLeRobot(scope, oneFileSelection(), binding, (value) =>
        progress.push(value),
      ),
    ).resolves.toEqual(accepted());

    expect(
      requestMock.mock.calls.filter(
        ([options]) => (options as { method: string }).method === "PUT",
      ),
    ).toHaveLength(0);
    expect(progress.some((value) => value.uploadedBytes === 3)).toBe(true);
  });

  it("reserves same-origin request capacity while proxying multipart uploads", async () => {
    vi.stubGlobal(
      "XMLHttpRequest",
      FailingDirectUpload as unknown as typeof XMLHttpRequest,
    );
    const file = new File(["raw"], "video.mp4");
    Object.defineProperty(file, "size", {
      value: LEROBOT_MULTIPART_BYTES * 6,
    });
    const selection: LeRobotFolderSelection = {
      ...oneFileSelection(),
      sourceFiles: [{ file, path: "videos/camera/file.mp4" }],
      sourceBytes: file.size,
    };
    let activeProxyRequests = 0;
    let maximumActiveProxyRequests = 0;
    let proxyRequestCount = 0;

    requestMock.mockImplementation(
      async (options: {
        method: string;
        path: string;
        body?: { part_numbers?: number[] };
      }) => {
        if (options.method === "POST" && options.path === root) {
          return {
            schema_version: "lerobot-web-import-grant/v1",
            import_id: importId,
            assets: [
              {
                path: "videos/camera/file.mp4",
                multipart_upload_id: "upload-a",
                parts: [],
                completed: false,
              },
            ],
          };
        }
        if (options.path.endsWith("assets:authorize-parts")) {
          return {
            path: "videos/camera/file.mp4",
            completed: false,
            parts: (options.body?.part_numbers ?? []).map((partNumber) => ({
              part_number: partNumber,
              url: `https://oss.invalid/direct-part-${partNumber}`,
              expires_at: "2026-09-01T10:00:00Z",
            })),
          };
        }
        if (options.method === "PUT") {
          proxyRequestCount += 1;
          activeProxyRequests += 1;
          maximumActiveProxyRequests = Math.max(
            maximumActiveProxyRequests,
            activeProxyRequests,
          );
          await new Promise<void>((resolve) => queueMicrotask(resolve));
          activeProxyRequests -= 1;
          return undefined;
        }
        if (options.path.endsWith("assets:complete")) return undefined;
        if (options.path.endsWith(":commit")) return accepted();
        throw new Error(`Unexpected request ${options.method} ${options.path}`);
      },
    );

    await expect(
      uploadNativeLeRobot(scope, selection, binding, () => {}),
    ).resolves.toEqual(accepted());

    expect(proxyRequestCount).toBe(6);
    expect(maximumActiveProxyRequests).toBe(MAX_SAME_ORIGIN_PROXY_PARTS);
  });

  it("keeps the import session for retry and skips an already completed asset", async () => {
    vi.stubGlobal(
      "XMLHttpRequest",
      FailingDirectUpload as unknown as typeof XMLHttpRequest,
    );
    let proxyShouldFail = true;
    requestMock.mockImplementation(
      async (options: { method: string; path: string }) => {
        if (options.method === "POST" && options.path === root) {
          return {
            schema_version: "lerobot-web-import-grant/v1",
            import_id: importId,
            assets: [
              {
                path: "meta/info.json",
                multipart_upload_id: "upload-a",
                parts: [],
                completed: false,
              },
            ],
          };
        }
        if (options.path.endsWith("assets:authorize-parts")) {
          if (!proxyShouldFail)
            return { path: "meta/info.json", completed: true, parts: [] };
          return {
            path: "meta/info.json",
            completed: false,
            parts: [
              {
                part_number: 1,
                url: "https://oss.invalid/direct-part",
                expires_at: "2026-09-01T10:00:00Z",
              },
            ],
          };
        }
        if (options.method === "PUT") throw new Error("platform unavailable");
        if (options.path.endsWith(":commit")) return accepted();
        throw new Error(`Unexpected request ${options.method} ${options.path}`);
      },
    );

    let failure: unknown;
    try {
      await uploadNativeLeRobot(scope, oneFileSelection(), binding, () => {});
    } catch (error) {
      failure = error;
    }
    expect(failure).toBeInstanceOf(LeRobotUploadFailure);
    if (!(failure instanceof LeRobotUploadFailure)) return;
    expect(failure.resume).toMatchObject({
      importId,
      transferMode: "proxy",
    });

    proxyShouldFail = false;
    await expect(
      uploadNativeLeRobot(
        scope,
        oneFileSelection(),
        binding,
        () => {},
        failure.resume,
      ),
    ).resolves.toEqual(accepted());
    expect(
      requestMock.mock.calls.filter(
        ([options]) =>
          (options as { method: string; path: string }).method === "POST" &&
          (options as { path: string }).path === root,
      ),
    ).toHaveLength(1);
  });

  it("skips authorize-parts when begin grant already includes valid part URLs", async () => {
    let directCalls = 0;
    class OkDirectUpload {
      status = 200;
      timeout = 0;
      upload = { onprogress: null as ((event: ProgressEvent) => void) | null };
      onload: (() => void) | null = null;
      onerror: (() => void) | null = null;
      onabort: (() => void) | null = null;
      ontimeout: (() => void) | null = null;
      open(): void {}
      send(blob: Blob): void {
        directCalls += 1;
        this.upload.onprogress?.({
          lengthComputable: true,
          loaded: blob.size,
          total: blob.size,
        } as ProgressEvent);
        this.onload?.();
      }
    }
    vi.stubGlobal("XMLHttpRequest", OkDirectUpload as unknown as typeof XMLHttpRequest);
    requestMock.mockImplementation(async (options: { method: string; path: string }) => {
      if (options.method === "POST" && options.path === root) {
        return {
          schema_version: "lerobot-web-import-grant/v1",
          import_id: importId,
          assets: [
            {
              path: "meta/info.json",
              multipart_upload_id: "upload-a",
              parts: [
                {
                  part_number: 1,
                  url: "https://oss.invalid/preauthorized-1",
                  expires_at: new Date(Date.now() + 600_000).toISOString(),
                },
              ],
              completed: false,
            },
          ],
        };
      }
      if (options.path.endsWith("assets:authorize-parts")) {
        throw new Error("authorize-parts must not be called when initial grant is valid");
      }
      if (options.path.endsWith("assets:complete")) return undefined;
      if (options.path.endsWith(":commit")) return accepted();
      throw new Error(`Unexpected request ${options.method} ${options.path}`);
    });

    await expect(
      uploadNativeLeRobot(scope, oneFileSelection(), binding, () => {}),
    ).resolves.toEqual(accepted());
    expect(directCalls).toBe(1);
    expect(
      requestMock.mock.calls.some(([opts]) =>
        (opts as { path: string }).path.endsWith("assets:authorize-parts"),
      ),
    ).toBe(false);
  });

  it("uploads non-info files concurrently with single direct probe and emits proxy byte progress", async () => {
    let directProbeAttempts = 0;
    class SingleProbeFailXhr {
      status = 0;
      timeout = 0;
      upload = { onprogress: null as ((event: ProgressEvent) => void) | null };
      onload: (() => void) | null = null;
      onerror: (() => void) | null = null;
      onabort: (() => void) | null = null;
      ontimeout: (() => void) | null = null;
      open(): void {}
      send(): void {
        directProbeAttempts += 1;
        this.onerror?.();
      }
    }
    vi.stubGlobal("XMLHttpRequest", SingleProbeFailXhr as unknown as typeof XMLHttpRequest);

    const files = [
      { file: new File(["info"], "info.json"), path: "meta/info.json" },
      { file: new File(["aaaa"], "ep1.mcap"), path: "ep1.mcap" },
      { file: new File(["bbbb"], "ep2.mcap"), path: "ep2.mcap" },
      { file: new File(["cccc"], "ep3.mcap"), path: "ep3.mcap" },
    ];
    const selection: LeRobotFolderSelection = {
      ...oneFileSelection(),
      sourceFiles: files,
      sourceBytes: files.reduce((sum, item) => sum + item.file.size, 0),
    };

    const completionOrder: string[] = [];
    let activePuts = 0;
    let maxActivePuts = 0;
    const progressEvents: LeRobotUploadProgress[] = [];

    requestMock.mockImplementation(
      async (options: {
        method: string;
        path: string;
        body?: { path?: string };
        query?: { path?: string };
        onUploadProgress?: (loaded: number) => void;
      }) => {
        if (options.method === "POST" && options.path === root) {
          return {
            schema_version: "lerobot-web-import-grant/v1",
            import_id: importId,
            assets: files.map((item) => ({
              path: item.path,
              multipart_upload_id: `u-${item.path}`,
              parts: [
                {
                  part_number: 1,
                  url: `https://oss.invalid/${item.path}`,
                  expires_at: new Date(Date.now() + 600_000).toISOString(),
                },
              ],
              completed: false,
            })),
          };
        }
        if (options.method === "PUT") {
          activePuts += 1;
          maxActivePuts = Math.max(maxActivePuts, activePuts);
          options.onUploadProgress?.(2);
          await new Promise<void>((resolve) => setTimeout(resolve, 10));
          activePuts -= 1;
          return undefined;
        }
        if (options.path.endsWith("assets:complete")) {
          if (options.body?.path) completionOrder.push(options.body.path);
          return undefined;
        }
        if (options.path.endsWith(":commit")) return accepted();
        throw new Error(`Unexpected request ${options.method} ${options.path}`);
      },
    );

    await expect(
      uploadNativeLeRobot(scope, selection, binding, (p) =>
        progressEvents.push(p),
      ),
    ).resolves.toEqual(accepted());

    expect(directProbeAttempts).toBe(1);
    expect(maxActivePuts).toBe(3);
    expect(completionOrder.at(-1)).toBe("meta/info.json");
    expect(progressEvents.some((p) => p.transferMode === "proxy" && p.uploadedBytes > 0 && p.uploadedBytes < selection.sourceBytes)).toBe(true);
  });
});
