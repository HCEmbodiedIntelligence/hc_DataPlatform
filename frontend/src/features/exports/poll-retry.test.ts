// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest";
import { createDomainError } from "../../shared/api/domain-error";
import { testDownloadFolder } from "../../shared/lib/test-save-picker";
import { packageDeliveryFixture } from "../../pages/p21-data-export/testing/package-delivery-fixture";
import { clearExportTask } from "./export-tasks";
import { createPackageBatch, downloadPackageJob, loadPackageJob } from "./package-deliveries";
import { startPackageExport } from "./package-export-task";
import { sleepAbortable } from "./poll-retry";
import { exportQueuedCollection } from "./queued-holobrain";

vi.mock("./package-deliveries", () => ({
  createPackageBatch: vi.fn(),
  commandPackageJob: vi.fn(),
  downloadPackageJob: vi.fn(),
  loadPackageJob: vi.fn(),
}));

function domainErr(code: "SERVER_ERROR" | "NETWORK_ERROR" | "FORBIDDEN" | "NOT_FOUND", status: number | null) {
  return createDomainError({
    code,
    message: code === "SERVER_ERROR" ? "请求未成功完成" : `error:${code}`,
    fieldErrors: [],
    operationErrors: [],
    blockedReasons: [],
    requestId: null,
    retryable: false,
    httpStatus: status,
  });
}

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.resetAllMocks();
  clearExportTask();
});

it("startPackageExport survives 5 consecutive 502 SERVER_ERROR polls and downloads on recovery", async () => {
  vi.useFakeTimers();
  const f = packageDeliveryFixture();
  const pending = { ...f.job, status: "PENDING" as const, phase: "queued" as const };
  const ready = { ...f.job, status: "READY" as const, phase: "completed" as const };
  vi.mocked(createPackageBatch).mockResolvedValueOnce(pending);
  let calls = 0;
  vi.mocked(loadPackageJob).mockImplementation(async () => {
    calls += 1;
    if (calls <= 5) throw domainErr("SERVER_ERROR", 502);
    return ready;
  });
  vi.mocked(downloadPackageJob).mockResolvedValueOnce({
    job_id: ready.job_id,
    url: "https://objects.example/export.zip",
    expires_seconds: 300,
    artifact_sha256: ready.artifact_sha256!,
    size_bytes: ready.size_bytes!,
  });
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});

  const task = startPackageExport({
    scope: f.scope,
    label: "export",
    mode: "mcap",
    selections: [{ data: f.data, annotation: null }],
    destination: "zip",
    action: "create",
    saveMode: "browser",
    onJob: vi.fn(),
    key: "k-1",
  });

  await vi.runAllTimersAsync();
  await task;

  expect(loadPackageJob).toHaveBeenCalledTimes(6);
  expect(downloadPackageJob).toHaveBeenCalledTimes(1);
  expect(click).toHaveBeenCalledTimes(1);
});

it.each([
  ["FORBIDDEN", 403],
  ["NOT_FOUND", 404],
] as const)("startPackageExport fails immediately on permanent %s error", async (code, status) => {
  vi.useFakeTimers();
  const f = packageDeliveryFixture();
  const pending = { ...f.job, status: "PENDING" as const, phase: "queued" as const };
  vi.mocked(createPackageBatch).mockResolvedValueOnce(pending);
  vi.mocked(loadPackageJob).mockRejectedValueOnce(domainErr(code, status));

  const task = startPackageExport({
    scope: f.scope,
    label: "export",
    mode: "mcap",
    selections: [{ data: f.data, annotation: null }],
    destination: "zip",
    action: "create",
    saveMode: "browser",
    onJob: vi.fn(),
    key: "k-perm",
  });

  await vi.runAllTimersAsync();
  await task;

  expect(loadPackageJob).toHaveBeenCalledTimes(1);
  expect(downloadPackageJob).not.toHaveBeenCalled();
});

it("startPackageExport retries transient 502 on downloadPackageJob after READY", async () => {
  vi.useFakeTimers();
  const f = packageDeliveryFixture();
  const ready = { ...f.job, status: "READY" as const, phase: "completed" as const };
  vi.mocked(createPackageBatch).mockResolvedValueOnce(ready);
  vi.mocked(downloadPackageJob)
    .mockRejectedValueOnce(domainErr("SERVER_ERROR", 502))
    .mockResolvedValueOnce({
      job_id: ready.job_id,
      url: "https://objects.example/export.zip",
      expires_seconds: 300,
      artifact_sha256: ready.artifact_sha256!,
      size_bytes: ready.size_bytes!,
    });
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});

  const task = startPackageExport({
    scope: f.scope,
    label: "export",
    mode: "mcap",
    selections: [{ data: f.data, annotation: null }],
    destination: "zip",
    action: "create",
    saveMode: "browser",
    onJob: vi.fn(),
    key: "k-auth",
  });

  await vi.runAllTimersAsync();
  await task;

  expect(downloadPackageJob).toHaveBeenCalledTimes(2);
  expect(click).toHaveBeenCalledTimes(1);
});

it("exportQueuedCollection survives transient NETWORK_ERROR and SERVER_ERROR polls", async () => {
  vi.useFakeTimers();
  const f = packageDeliveryFixture();
  const folder = testDownloadFolder({ write: vi.fn(), close: vi.fn(), abort: vi.fn() });
  vi.stubGlobal("window", { showDirectoryPicker: vi.fn(async () => folder.directory), location: new URL("https://test.local"), setTimeout });
  vi.stubGlobal("fetch", vi.fn(async () => new Response("abc")));
  const pending = { ...f.job, status: "PENDING" as const, phase: "queued" as const };
  const ready = { ...f.job, status: "READY" as const, phase: "completed" as const };
  vi.mocked(createPackageBatch).mockResolvedValueOnce(pending);
  vi.mocked(loadPackageJob)
    .mockRejectedValueOnce(domainErr("NETWORK_ERROR", null))
    .mockRejectedValueOnce(domainErr("SERVER_ERROR", 502))
    .mockResolvedValueOnce(ready);
  vi.mocked(downloadPackageJob).mockResolvedValueOnce({
    job_id: ready.job_id,
    url: "/sample.zip",
    expires_seconds: 300,
    artifact_sha256: "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
    size_bytes: 3,
  });
  const report = vi.fn();

  const promise = exportQueuedCollection(
    f.scope,
    [f.data],
    "holobrain",
    { stage: "qc_passed", all_batches: true },
    "zip",
    new AbortController().signal,
    report,
    "sample.zip",
    async () => {},
  );

  await vi.runAllTimersAsync();
  await expect(promise).resolves.toMatchObject({ kind: "saved", bytes: 3, filename: "sample.zip" });
  expect(loadPackageJob).toHaveBeenCalledTimes(3);
  expect(report).toHaveBeenCalledWith(expect.stringContaining("服务短暂不可用，正在重试读取导出进度"));
});

it("sleepAbortable rejects immediately when AbortSignal aborts", async () => {
  vi.useFakeTimers();
  const controller = new AbortController();
  const pending = sleepAbortable(60_000, controller.signal);
  controller.abort(new DOMException("stop", "AbortError"));
  await expect(pending).rejects.toMatchObject({ name: "AbortError" });
});
