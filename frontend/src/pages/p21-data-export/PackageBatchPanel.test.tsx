import { mockSavePicker } from "../../shared/lib/test-save-picker";
// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { useShellStore } from "../../shared/scope/shell-store";
import { exportToOss } from "../../features/exports/oss-export";
vi.mock("../../features/exports/oss-export", () => ({ exportToOss: vi.fn() }));
import { clearEpisodeBundleExport } from "../../features/exports/episode-bundle-export";
import { PackageBatchPanel } from "./PackageBatchPanel";
import {
  createPackageBatch,
  downloadEpisodeBundle,
  loadUploadCandidates,
  type PackageExportFilter,
  downloadPackageJob,
  listPackageJobs,
  loadExportFormats,
  loadExportAnnotationOptions,
  loadPackageCandidates,
  loadPackageJob,
  loadCollectionAnnotationHistory,
  type PackageJob,
} from "../../features/exports/package-deliveries";
import { loadEpisodeOverview } from "../../features/datasets/episodes/episode-detail";
import { episodeDetailFixture } from "../p06-dataset-detail/testing/episode-detail-fixture";
import { packageDeliveryFixture } from "./testing/package-delivery-fixture";

vi.mock("../../features/exports/package-deliveries", () => ({
  createPackageBatch: vi.fn(),
  listPackageJobs: vi.fn(),
  loadExportFormats: vi.fn(),
  loadExportAnnotationOptions: vi.fn(),
  EXPORT_ANNOTATION_BATCH_SIZE: 100,
  loadPackageCandidates: vi.fn(),
  loadPackageJob: vi.fn(),
  commandPackageJob: vi.fn(),
  downloadEpisodeBundle: vi.fn(),
  loadUploadCandidates: vi.fn(),
  downloadPackageJob: vi.fn(),
  loadCollectionAnnotationHistory: vi.fn(),
}));
vi.mock("../../features/datasets/episodes/episode-detail", () => ({
  loadEpisodeOverview: vi.fn(),
}));
afterEach(() => {
  cleanup();
  clearEpisodeBundleExport();
  useShellStore.getState().clearSensitiveState();
  window.localStorage.clear();
  vi.restoreAllMocks();
  vi.resetAllMocks();
  vi.unstubAllGlobals();
});
function mount(annotated = false, canDownload = true, filter?: PackageExportFilter,
  datasets?: { id: string; name: string }[]) {
  Object.defineProperty(window, "matchMedia", {
    configurable: true,
    value: vi.fn().mockReturnValue({
      matches: false,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    }),
  });
  const f = packageDeliveryFixture(annotated);
  vi.mocked(loadPackageCandidates).mockResolvedValue(f.candidates);
  vi.mocked(loadUploadCandidates).mockResolvedValue({
    total: 1,
    items: [{ data: f.data, batch_numbers: [882] }],
    next_after: null,
  });
  vi.mocked(listPackageJobs).mockResolvedValue([]);
  vi.mocked(loadExportFormats).mockResolvedValue([]);
  vi.mocked(loadPackageJob).mockResolvedValue(f.job);
  vi.mocked(downloadPackageJob).mockResolvedValue({
    job_id: f.job.job_id,
    artifact_sha256: f.job.artifact_sha256!,
    size_bytes: f.job.size_bytes!,
    url: "https://objects.example/export.zip",
    expires_seconds: 300,
  });
  const { close, picker, browserDownloads } = mockSavePicker();
  vi.stubGlobal("fetch", vi.fn(async () => new Response(new Uint8Array(f.job.size_bytes!))));
  const overview = episodeDetailFixture().view;
  vi.mocked(loadEpisodeOverview).mockResolvedValue({
    ...overview,
    data: f.data,
    annotation: {
      ...overview.annotation,
      availability: "AVAILABLE",
      task_id: f.annotation.task.task_id,
    },
  });
  vi.mocked(loadCollectionAnnotationHistory).mockResolvedValue(
    { ...f.annotation.history, task: { ...f.annotation.history.task,
      status: "APPROVED", approved_revision: f.annotation.revision.revision } },
  );
  vi.mocked(loadExportAnnotationOptions).mockImplementation(async (_scope, items) =>
    items.map((data) => ({
      data_version_id: data.data_version_id,
      tasks: [{
        task_id: f.annotation.task.task_id,
        revision: f.annotation.revision.revision,
        tags: f.annotation.revision.tags,
      }],
    })),
  );
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const rendered = render(
    <QueryClientProvider client={client}>
      <PackageBatchPanel
        scope={f.scope}
        datasets={datasets ?? [{ id: f.data.identity.dataset_id, name: "演示数据" }]}
        filter={filter}
        annotated={annotated}
        canReadAnnotations={true}
        canCreate={true}
        canDownload={canDownload}
      />
    </QueryClientProvider>,
  );
  return { ...f, client, close, picker, browserDownloads, unmount: rendered.unmount };
}
it("publishes the ready collection to the chosen destination and displays the OSS URI", async () => {
  const f = mount();
  const user = userEvent.setup();
  useShellStore.getState().setSession({ actorId: "exporter", displayName: "Exporter", roleIds: [] }, "test-session");
  vi.mocked(listPackageJobs).mockResolvedValue([f.job]);
  const uri = "oss://managed/exports/project/lerobot.zip";
  vi.mocked(createPackageBatch).mockResolvedValue(f.job);
  vi.mocked(exportToOss).mockResolvedValue({ kind: "oss", uri, bytes: 75 });
  await user.click(await screen.findByRole("checkbox", { name: new RegExp(f.data.identity.episode_id) }));
  await user.click(screen.getByRole("radio", { name: "保存到云端 OSS" }).closest("label")!);
  await user.click(screen.getByRole("button", { name: "导出" }));
  expect((await screen.findAllByText(uri))[0]).toBeVisible();
  await user.click(screen.getByRole("button", { name: "关闭导出提示" }));
  expect(screen.queryByText("已导出到 OSS")).toBeNull();
  await user.click(await screen.findByRole("button", { name: "复制 OSS 地址" }));
  expect(await navigator.clipboard.readText()).toBe(uri);
  expect(exportToOss).toHaveBeenCalledWith(f.scope, { kind: "job", job_id: f.job.job_id },
    expect.any(AbortSignal), expect.any(Function));
  expect(downloadPackageJob).not.toHaveBeenCalled();
});

it.each([false, true])("shows only the latest QC OSS receipt (earlier bundle still running: %s)", async (overlap) => {
  const filter = { stage: "qc_passed" as const, batch_numbers: [882] };
  const { data } = packageDeliveryFixture();
  const second = { ...data, data_version_id: "dv_" + "2".repeat(64),
    identity: { ...data.identity, episode_id: "episode-second" } };
  vi.mocked(loadExportFormats).mockResolvedValueOnce([{
    id: "holobrain", title: "HoloBrain", archive_format: "holobrain_collection_zip/9",
    supports_annotations: true, requires_originals: false,
  }]);
  vi.mocked(loadUploadCandidates).mockResolvedValueOnce({
    total: 2, next_after: null, items: [data, second].map(item => ({ data: item, batch_numbers: [882] })),
  });
  const f = mount(false, true, filter);
  const mcapUri = "oss://managed/MCAP.zip";
  const holoUri = "oss://managed/HoloBrain.zip";
  const origUri = "oss://managed/Original.zip";
  const mcapJob: PackageJob = { ...f.job, job_id: "ed_" + "1".repeat(64) };
  const holoJob: PackageJob = { ...f.job, job_id: "ed_" + "2".repeat(64) };
  const origJob: PackageJob = { ...f.job, job_id: "ed_" + "3".repeat(64) };
  let finishMcap!: (job: PackageJob) => void;
  vi.mocked(createPackageBatch)
    .mockResolvedValueOnce({ ...mcapJob, status: "PENDING", phase: "queued" })
    .mockResolvedValueOnce(holoJob)
    .mockResolvedValueOnce(origJob);
  vi.mocked(loadPackageJob).mockImplementationOnce(
    () => new Promise(resolve => { finishMcap = resolve; }),
  );
  vi.mocked(exportToOss).mockImplementation(async (_scope, target) => ({
    kind: "oss",
    bytes: 10,
    uri: "job_id" in target && target.job_id === mcapJob.job_id ? mcapUri
      : "job_id" in target && target.job_id === holoJob.job_id ? holoUri : origUri,
  }));
  const user = userEvent.setup();
  await user.click(await screen.findByRole("checkbox", { name: "全选筛选结果" }));
  await user.click(screen.getByRole("radio", { name: "保存到云端 OSS" }).closest("label")!);
  await user.click(screen.getByRole("radio", { name: /MCAP/ }).closest("label")!);
  const submit = screen.getByRole("button", { name: "导出" });
  await user.click(submit);
  await waitFor(() => expect(loadPackageJob).toHaveBeenCalledTimes(1));
  if (!overlap) {
    await act(async () => finishMcap(mcapJob));
    expect(await screen.findByText(mcapUri)).toBeVisible();
  }
  await user.click(screen.getByRole("radio", { name: "HoloBrain" }).closest("label")!);
  await user.click(submit);
  if (overlap) {
    await waitFor(() => expect(createPackageBatch).toHaveBeenCalledTimes(2));
    await act(async () => finishMcap(mcapJob));
  }
  expect(await screen.findByText(holoUri)).toBeVisible();
  expect(screen.queryByText(mcapUri)).toBeNull();
  expect(screen.getAllByText("已导出到 OSS")).toHaveLength(1);

  await user.click(screen.getByRole("radio", { name: /原始文件/ }).closest("label")!);
  await user.click(submit);
  expect(await screen.findByText(origUri)).toBeVisible();
  expect(screen.queryByText(holoUri)).toBeNull();
  expect(vi.mocked(createPackageBatch).mock.calls.map((c) => c[2])).toEqual(["mcap", "holobrain", "original"]);
  expect(downloadEpisodeBundle).not.toHaveBeenCalled();
});

it("exports the entire QC selection as one HoloBrain collection", async () => {
  const { data, scope } = packageDeliveryFixture();
  const second = { ...data, data_version_id: "dv_" + "2".repeat(64),
    identity: { ...data.identity, episode_id: "episode-second" } };
  const filter = { stage: "qc_passed" as const, batch_numbers: [882] };
  vi.mocked(loadExportFormats).mockResolvedValueOnce([{
    id: "holobrain", title: "HoloBrain", archive_format: "holobrain_collection_zip/6",
    supports_annotations: true, requires_originals: false,
  }]);
  vi.mocked(loadUploadCandidates)
    .mockResolvedValueOnce({ total: 2, items: [{ data, batch_numbers: [882] }], next_after: "next" })
    .mockResolvedValueOnce({ total: 2, items: [{ data: second, batch_numbers: [882] }], next_after: null });
  mount(false, true, filter);
  const user = userEvent.setup();
  await user.click((await screen.findByRole("radio", { name: "HoloBrain" })).closest("label")!);
  await user.click(await screen.findByRole("checkbox", { name: "全选筛选结果" }));
  await user.click(screen.getByRole("button", { name: "导出" }));
  await waitFor(() => expect(createPackageBatch).toHaveBeenCalledTimes(1));
  const [selectedScope, members, mode, , , selectedFilter] = vi.mocked(createPackageBatch).mock.calls[0]!;
  expect([selectedScope, mode, selectedFilter]).toEqual([scope, "holobrain", filter]);
  expect(members.map((member) => member.data)).toEqual(expect.arrayContaining([data, second]));
  expect(members).toHaveLength(2);
  expect(downloadEpisodeBundle).not.toHaveBeenCalled();
});

it("preserves the QC selection on failure and triggers direct browser download on retry without picker", async () => {
  const f = mount(false, true, { stage: "qc_passed", batch_numbers: [882] });
  const user = userEvent.setup();
  const episode = await screen.findByRole("checkbox", { name: new RegExp(f.data.identity.episode_id) });
  await user.click(episode);
  await user.click(screen.getByRole("radio", { name: /MCAP/ }).closest("label")!);
  const button = screen.getByRole("button", { name: "导出" });
  vi.mocked(createPackageBatch)
    .mockRejectedValueOnce(new Error("连接中断"))
    .mockResolvedValueOnce(f.job);
  await user.click(button);
  expect(await screen.findByText("连接中断")).toBeVisible();
  expect(episode).toBeChecked();
  expect(f.picker).not.toHaveBeenCalled();
  await user.click(button);
  expect(await screen.findByText(/已开始浏览器直连下载/)).toBeVisible();
  expect(f.picker).not.toHaveBeenCalled();
  expect(f.browserDownloads).toEqual([{ url: "https://objects.example/export.zip", name: expect.stringMatching(/^mcap_.*\.zip$/) }]);
  expect(vi.mocked(createPackageBatch).mock.calls.map((c) => c[2])).toEqual(["mcap", "mcap"]);
  expect(downloadEpisodeBundle).not.toHaveBeenCalled();
});

it("continues the same Episode bundle across page visits and retains the finished ZIP", async () => {
  const filter = { stage: "qc_passed" as const, batch_numbers: [882] };
  const first = mount(false, true, filter);
  const user = userEvent.setup();
  const runningJob: PackageJob = {
    ...first.job,
    status: "RUNNING",
    phase: "archiving",
    processed_files: 1,
    total_files: 2,
    processed_bytes: 512,
    total_bytes: 1024,
    uploaded_bytes: 0,
    size_bytes: null,
    artifact_sha256: null,
  };
  let complete!: (job: PackageJob) => void;
  vi.mocked(createPackageBatch).mockResolvedValueOnce(runningJob);
  vi.mocked(loadPackageJob).mockImplementationOnce(
    () => new Promise((resolve) => { complete = resolve; }),
  );
  try {
    await user.click(await screen.findByRole("checkbox", { name: /全选筛选结果/ }));
    await user.click(screen.getByRole("radio", { name: /MCAP/ }).closest("label")!);
    await user.click(screen.getByRole("button", { name: "导出" }));
    await waitFor(() => expect(loadPackageJob).toHaveBeenCalledTimes(1));
    const [selectedScope, members, mode, , signal] = vi.mocked(createPackageBatch).mock.calls[0]!;
    expect(selectedScope).toEqual(first.scope);
    expect(members).toEqual([{ data: first.data, annotation: null }]);
    expect(mode).toBe("mcap");
    first.unmount();
    expect(signal?.aborted).toBe(false);

    const second = mount(false, true, { stage: "qc_passed" });
    expect(await screen.findByText(/服务器正在归档文件 · 1\/2 个文件/)).toBeVisible();
    await user.click(await screen.findByRole("checkbox", { name: new RegExp(first.data.identity.episode_id) }));
    expect(screen.getByRole("button", { name: /导出$/ })).toBeEnabled();
    second.unmount();
    await act(async () => complete(first.job));

    mount(false, true, filter);
    expect(await screen.findByText(/已开始浏览器直连下载：mcap_.*\.zip/)).toBeVisible();
    expect(screen.queryByRole("link", { name: "下载 ZIP" })).toBeNull();
    expect(downloadEpisodeBundle).not.toHaveBeenCalled();
  } finally {
    clearEpisodeBundleExport();
  }
});

it("offers one LeRobot export and retains the key after an interrupted request", async () => {
  const f = mount();
  vi.mocked(createPackageBatch)
    .mockRejectedValueOnce(new Error("响应中断"))
    .mockResolvedValue(f.job);
  const user = userEvent.setup();
  await user.click(
    await screen.findByRole("checkbox", {
      name: new RegExp(f.data.identity.episode_id),
    }),
  );
  await user.click(
    screen
      .getByRole("radio", { name: "LeRobot（RGB，默认）" })
      .closest("label")!,
  );
  expect(
    screen.getByRole("radio", { name: "LeRobot（RGB，默认）" }),
  ).toBeChecked();
  const create = screen.getByRole("button", { name: "导出" });
  await user.click(create);
  expect(await screen.findByText("响应中断")).toBeVisible();
  await user.click(create);
  await waitFor(() => expect(createPackageBatch).toHaveBeenCalledTimes(2));
  const calls = vi.mocked(createPackageBatch).mock.calls;
  expect(calls[0]![2]).toBe("lerobot");
  expect(calls[0]![3]).toBe(calls[1]![3]);
  expect(calls[0]![1]).toEqual([{ data: f.data, annotation: null }]);
});
it("requests only completed candidates and exports approved annotations after selecting an Episode", async () => {
  const f = mount(true),
    user = userEvent.setup();
  await user.click(
    await screen.findByRole("checkbox", {
      name: new RegExp(f.data.identity.episode_id),
    }),
  );
  const create = screen.getByRole("button", { name: "导出" });
  await waitFor(() => expect(create).toBeEnabled());
  expect(loadPackageCandidates).toHaveBeenCalledWith(f.scope, f.data.identity.dataset_id, expect.any(AbortSignal), undefined, "annotated");
  expect(screen.getByText("标注完成 1 条 · 已选 1 条")).toBeVisible();
  vi.mocked(createPackageBatch).mockResolvedValue(f.job);
  await user.click(create);
  await waitFor(() =>
    expect(createPackageBatch).toHaveBeenCalledWith(
      f.scope,
      [
        {
          data: f.data,
          annotation: expect.objectContaining({
            task_id: f.annotation.task.task_id,
            revision: f.annotation.revision.revision,
            allow_unreviewed: false,
            track: expect.objectContaining({ annotation_ids: [] }),
          }),
        },
      ],
      "lerobot",
      expect.any(String),
      expect.any(AbortSignal),
      undefined,
      { mergeGripperIntoAction: true, includeWaist: false },
    ),
  );
  expect(
    screen.queryByRole("radio", { name: /独立标准包/ }),
  ).not.toBeInTheDocument();
});
it("selects across datasets and pages without a second dataset picker", async () => {
  const f = packageDeliveryFixture(true);
  const other = { ...f.data, data_version_id: "other-version",
    identity: { ...f.data.identity, dataset_id: "other-dataset", episode_id: "other-episode" } };
  const later = { ...other, data_version_id: "later-version",
    identity: { ...other.identity, episode_id: "later-episode" } };
  const second = { ...f.candidates, dataset_id: other.identity.dataset_id,
    collection_version_id: "cv_other", total: 2 };
  vi.mocked(loadPackageCandidates)
    .mockResolvedValueOnce(f.candidates)
    .mockResolvedValueOnce({ ...second, items: [other], next_offset: 1 })
    .mockResolvedValueOnce({ ...second, items: [later] });
  mount(true, true, undefined, [
    { id: f.data.identity.dataset_id, name: "第一数据集" },
    { id: other.identity.dataset_id, name: "第二数据集" },
  ]);
  const user = userEvent.setup();
  expect(await screen.findByText("标注完成 3 条 · 已选 0 条")).toBeVisible();
  expect(screen.queryByRole("combobox", { name: "标准包数据集" })).toBeNull();
  await user.click(screen.getByRole("checkbox", { name: /第一数据集/ }));
  await user.click(screen.getByRole("button", { name: "加载更多数据" }));
  await user.click(await screen.findByRole("checkbox", { name: /later-episode/ }));
  expect(loadPackageCandidates).toHaveBeenCalledTimes(3);
  expect(loadPackageCandidates).toHaveBeenLastCalledWith(f.scope, "other-dataset",
    expect.any(AbortSignal), { collectionId: "cv_other", offset: 1 }, "annotated");
  expect(screen.getByText("标注完成 3 条 · 已选 2 条")).toBeVisible();
  const create = screen.getByRole("button", { name: "导出" });
  await waitFor(() => expect(create).toBeEnabled());
  vi.mocked(createPackageBatch).mockResolvedValue(f.job);
  await user.click(create);
  await waitFor(() => expect(createPackageBatch).toHaveBeenCalledTimes(1));
  expect(vi.mocked(createPackageBatch).mock.calls[0]![1].map(member => member.data))
    .toEqual(expect.arrayContaining([f.data, later]));
});
it("keeps export disabled if the selected Episode's annotation cannot be loaded", async () => {
  const f = mount(true),
    user = userEvent.setup();
  vi.mocked(loadCollectionAnnotationHistory).mockRejectedValue(
    new Error("读取失败"),
  );
  await user.click(
    await screen.findByRole("checkbox", {
      name: new RegExp(f.data.identity.episode_id),
    }),
  );
  expect(await screen.findByText("标注读取失败")).toBeVisible();
  expect(screen.getByRole("button", { name: "导出" })).toBeDisabled();
  expect(createPackageBatch).not.toHaveBeenCalled();
});
it.each([undefined, { stage: "qc_passed" } as const])(
  "shows candidates and job history to a reader without enabling downloads", async (filter) => {
    const f = mount(false, false, filter);
    expect(await screen.findByRole("checkbox", { name: new RegExp(f.data.identity.episode_id) })).toBeDisabled();
    expect(screen.getByRole("button", { name: "导出" })).toBeDisabled();
    expect(listPackageJobs).toHaveBeenCalled();
    expect(loadPackageJob).not.toHaveBeenCalled();
  },
);

function withoutDepth(job: PackageJob): PackageJob {
  if (job.plan.format !== "hc-collection-delivery-plan/1")
    throw new Error("fixture");
  return {
    ...job,
    job_id: "ed_" + "d".repeat(64),
    plan: {
      ...job.plan,
      modalities: "rgb",
      members: job.plan.members.map((member) => ({
        ...member,
        selected_depth_profiles: {},
        excluded_depth_features: Object.keys(member.selected_depth_profiles),
      })),
    },
  };
}

it("exports the current RGB selection and automatically downloads that job once, leaving old RGB-D archives alone", async () => {
  const f = mount(),
    user = userEvent.setup();
  const ready = withoutDepth(f.job);
  const queued: PackageJob = { ...ready, status: "PENDING", phase: "queued" };
  vi.mocked(listPackageJobs).mockResolvedValue([f.job]);
  vi.mocked(createPackageBatch).mockResolvedValue(queued);
  let complete!: (job: PackageJob) => void;
  vi.mocked(loadPackageJob).mockImplementation(
    () =>
      new Promise((resolve) => {
        complete = resolve;
      }),
  );
  await user.click(
    await screen.findByRole("checkbox", {
      name: new RegExp(f.data.identity.episode_id),
    }),
  );
  await user.click(
    screen
      .getByRole("radio", { name: "LeRobot（RGB，默认）" })
      .closest("label")!,
  );
  const button = screen.getByRole("button", { name: "导出" });
  await user.click(button);
  await waitFor(() => expect(loadPackageJob).toHaveBeenCalled());
  expect(button).toBeEnabled();
  expect(downloadPackageJob).not.toHaveBeenCalled();
  expect(
    screen.queryByRole("button", { name: "下载 ZIP" }),
  ).not.toBeInTheDocument();
  expect(
    screen.queryByRole("button", { name: "开始导出" }),
  ).not.toBeInTheDocument();
  expect(screen.getByText("已排除 1 项深度数据")).toBeVisible();
  await act(async () => {
    complete(ready);
  });
  await waitFor(() =>
    expect(downloadPackageJob).toHaveBeenCalledExactlyOnceWith(
      f.scope,
      ready,
      expect.any(AbortSignal),
      undefined,
    ),
  );
  expect(f.picker).not.toHaveBeenCalled();
  expect(f.browserDownloads).toHaveLength(1);
  expect(
    await screen.findByText(
      /已开始浏览器直连下载：.+\.zip/,
    ),
  ).toBeVisible();
  await user.click(screen.getByRole("button", { name: "刷新状态" }));
  await waitFor(() => expect(button).toBeEnabled());
  expect(downloadPackageJob).toHaveBeenCalledTimes(1);
  expect(createPackageBatch).toHaveBeenCalledExactlyOnceWith(
    f.scope,
    [{ data: f.data, annotation: null }],
    "lerobot",
    expect.any(String),
    expect.any(AbortSignal),
    undefined,
    { mergeGripperIntoAction: true, includeWaist: false },
  );
});

it("queues and downloads directly without popping up a directory picker, and supports select-all/clear in unfiltered mode", async () => {
  const f = mount();
  const user = userEvent.setup();
  vi.mocked(createPackageBatch).mockResolvedValue(f.job);
  const selectAllLoaded = await screen.findByRole("checkbox", { name: "全选当前列表" });
  await user.click(selectAllLoaded);
  expect(screen.getByRole("checkbox", { name: new RegExp(f.data.identity.episode_id) })).toBeChecked();
  await user.click(screen.getByRole("button", { name: "清空已选" }));
  expect(screen.getByRole("checkbox", { name: new RegExp(f.data.identity.episode_id) })).not.toBeChecked();
  await user.click(selectAllLoaded);
  await user.click(screen.getByRole("button", { name: "导出" }));
  await waitFor(() => expect(f.browserDownloads).toHaveLength(1));
  expect(f.picker).not.toHaveBeenCalled();
  expect(createPackageBatch).toHaveBeenCalledOnce();
  expect(downloadPackageJob).toHaveBeenCalledOnce();
});

it("automatically downloads an already prepared export and offers a retry if download authorization fails", async () => {
  const f = mount(),
    user = userEvent.setup();
  vi.mocked(createPackageBatch).mockResolvedValue(f.job);
  vi.mocked(listPackageJobs).mockResolvedValue([f.job]);
  vi.mocked(downloadPackageJob).mockRejectedValueOnce(
    new Error("下载授权暂时失败"),
  );
  await user.click(
    await screen.findByRole("checkbox", {
      name: new RegExp(f.data.identity.episode_id),
    }),
  );
  await user.click(screen.getByRole("button", { name: "导出" }));
  expect(
    await screen.findByText(/下载授权暂时失败/),
  ).toBeVisible();
  expect(f.browserDownloads).toHaveLength(0);
  await user.click(await screen.findByRole("button", { name: "重新下载" }));
  await waitFor(() => expect(f.browserDownloads).toHaveLength(1));
  expect(createPackageBatch).toHaveBeenCalledTimes(1);
  expect(downloadPackageJob).toHaveBeenCalledTimes(2);
});

it.each(["FAILED", "CANCELLED"] as const)(
  "does not download a %s export",
  async (status) => {
    const f = mount(),
      user = userEvent.setup();
    const queued: PackageJob = { ...f.job, status: "PENDING", phase: "queued" };
    const stopped: PackageJob = {
      ...f.job,
      status,
      phase: status === "FAILED" ? "failed" : "cancelled",
      error_code: status === "FAILED" ? "EXPORT_FAILED" : null,
    };
    vi.mocked(createPackageBatch).mockResolvedValue(queued);
    vi.mocked(loadPackageJob).mockResolvedValue(stopped);
    vi.mocked(listPackageJobs).mockResolvedValue([stopped]);
    await user.click(
      await screen.findByRole("checkbox", {
        name: new RegExp(f.data.identity.episode_id),
      }),
    );
    const button = screen.getByRole("button", { name: "导出" });
    await user.click(button);
    await waitFor(() => expect(loadPackageJob).toHaveBeenCalled());
    await waitFor(() => expect(button).toBeEnabled());
    expect(downloadPackageJob).not.toHaveBeenCalled();
    expect(f.close).not.toHaveBeenCalled();
  },
);

it("continues a selected download when leaving the page", async () => {
  const f = mount(),
    user = userEvent.setup();
  vi.mocked(createPackageBatch).mockResolvedValue({
    ...f.job,
    status: "PENDING",
    phase: "queued",
  });
  let complete!: (job: PackageJob) => void;
  vi.mocked(loadPackageJob).mockImplementation(
    () =>
      new Promise((resolve) => {
        complete = resolve;
      }),
  );
  await user.click(
    await screen.findByRole("checkbox", {
      name: new RegExp(f.data.identity.episode_id),
    }),
  );
  await user.click(screen.getByRole("button", { name: "导出" }));
  await waitFor(() => expect(loadPackageJob).toHaveBeenCalled());
  f.unmount();
  await act(async () => {
    complete(f.job);
  });
  await waitFor(() => expect(f.browserDownloads).toHaveLength(1));
  expect(downloadPackageJob).toHaveBeenCalledOnce();
});
it.each(["success", "failure"])("starts a second selection before the first settles (%s), keeping its format and destination", async (outcome) => {
  const f = mount(false, true, { stage: "qc_passed", all_batches: true });
  const user = userEvent.setup();
  const started: string[] = [];
  const origJob: PackageJob = { ...f.job, job_id: "ed_" + "4".repeat(64) };
  const mcapJob: PackageJob = { ...f.job, job_id: "ed_" + "5".repeat(64) };
  let settleFirst!: (job: PackageJob) => void;
  let rejectFirst!: (err: Error) => void;
  vi.mocked(createPackageBatch).mockImplementation(async (_scope, _members, mode) => {
    started.push(mode);
    return mode === "original" ? { ...origJob, status: "PENDING", phase: "queued" } : mcapJob;
  });
  vi.mocked(loadPackageJob).mockImplementationOnce(
    () => new Promise<PackageJob>((resolve, reject) => {
      settleFirst = resolve;
      rejectFirst = reject;
    }),
  );
  await user.click(await screen.findByRole("checkbox", { name: new RegExp(f.data.identity.episode_id) }));
  await user.click(screen.getByRole("radio", { name: /原始文件/ }).closest("label")!);
  await user.click(screen.getByRole("button", { name: "导出" }));
  await waitFor(() => expect(loadPackageJob).toHaveBeenCalledTimes(1));
  await user.click(screen.getByRole("radio", { name: /MCAP/ }).closest("label")!);
  await user.click(screen.getByRole("button", { name: "导出" }));
  await waitFor(() => expect(started).toEqual(["original", "mcap"]));
  expect(await screen.findByText(/已开始浏览器直连下载：mcap_.*\.zip/)).toBeVisible();
  await act(async () => {
    if (outcome === "failure") rejectFirst(new Error("第一项失败"));
    else settleFirst(origJob);
  });
  await waitFor(() => expect(downloadPackageJob).toHaveBeenCalledTimes(outcome === "failure" ? 1 : 2));
  expect(downloadEpisodeBundle).not.toHaveBeenCalled();
});

it("displays active server export jobs in ExportTaskList after a page refresh", async () => {
  const base = packageDeliveryFixture();
  const runningJob: PackageJob = {
    ...base.job,
    job_id: "ed_" + "e".repeat(64),
    status: "RUNNING",
    phase: "archiving",
    processed_files: 3,
    total_files: 10,
    processed_bytes: 300,
    total_bytes: 1000,
    uploaded_bytes: 0,
    size_bytes: null,
    artifact_sha256: null,
  };
  vi.mocked(listPackageJobs).mockResolvedValueOnce([runningJob]);
  mount();
  expect(await screen.findByText("1 个当前任务")).toBeVisible();
  expect(await screen.findByText(/服务端导出/)).toBeVisible();
  expect(screen.getAllByText(/归档文件 · 3\/10 个文件/).length).toBeGreaterThanOrEqual(2);
  expect(screen.getAllByRole("button", { name: "取消导出" }).length).toBeGreaterThanOrEqual(2);
});

it.each(["annotated", "qc_passed"] as const)(
  "exports matching segments across %s pages and blocks overlapping selections", async (stage) => {
    const f = packageDeliveryFixture(true);
    const episode = (id: string) => ({
      ...f.data,
      data_version_id: "dv_" + id.repeat(64),
      identity: { ...f.data.identity, episode_id: "episode-" + id },
    });
    const page = (data: typeof f.data[], next_after: string | null) => ({
      total: 3, next_after, items: data.map((item) => ({ data: item, batch_numbers: [882] })),
    });
    vi.mocked(loadUploadCandidates)
      .mockResolvedValueOnce(page([episode("a")], "page-two"))
      .mockResolvedValueOnce(page([episode("b"), episode("c")], null));
    const filter = { stage, batch_numbers: [882] };
    const { scope } = mount(stage === "annotated", true, filter);
    const revision = f.annotation.revision;
    const tag = (id: string, label: string, start: number, end: number, tagId = label) => ({
      ...revision.tags[0]!, annotation_id: id, tag_id: tagId, label, start_step: start, end_step: end,
    });
    const tagsByEpisode = new Map([
      ["episode-a", [tag("a1", "抓取", 0, 2), tag("a2", "抓取", 2, 4), tag("cross", "移动", 1, 3)]],
      ["episode-b", [tag("b1", "", 0, 2, "抓取")]],
      ["episode-c", [tag("c1", "松开", 0, 2)]],
    ]);
    vi.mocked(loadExportAnnotationOptions).mockImplementation(async (_scope, items) =>
      items.map((data) => ({
        data_version_id: data.data_version_id,
        tasks: [{
          task_id: "task-" + data.identity.episode_id,
          revision: revision.revision,
          tags: tagsByEpisode.get(data.identity.episode_id) ?? [],
        }],
      })),
    );
    vi.mocked(createPackageBatch).mockResolvedValue(f.job);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("checkbox", { name: "全选筛选结果" }));
    expect(await screen.findByText(/3 条 · 已选 3 条/)).toBeVisible();
    expect(loadUploadCandidates).toHaveBeenLastCalledWith(scope, filter, [], [], expect.any(AbortSignal), "page-two");
    const submit = screen.getByRole("button", { name: "导出" });
    const pick = await screen.findByRole("checkbox", { name: /^抓取/ });
    await waitFor(() => expect(submit).toBeEnabled());
    await user.click(pick);
    await waitFor(() => expect(submit).toBeEnabled());
    const move = screen.getByRole("checkbox", { name: /^移动/ });
    await user.click(move);
    await waitFor(() => expect(submit).toBeDisabled());
    await user.click(submit);
    expect(createPackageBatch).not.toHaveBeenCalled();
    await user.click(move);
    await waitFor(() => expect(submit).toBeEnabled());
    await user.click(submit);
    await waitFor(() => expect(createPackageBatch).toHaveBeenCalledTimes(1));
    const [selectedScope, members, mode, , , selectedFilter] = vi.mocked(createPackageBatch).mock.calls[0]!;
    expect([selectedScope, mode, selectedFilter]).toEqual([scope, "lerobot", filter]);
    expect(downloadEpisodeBundle).not.toHaveBeenCalled();
    expect(members.map(({ data, annotation }) => [data.identity.episode_id, annotation?.track.annotation_ids]))
      .toEqual([["episode-a", ["a1", "a2"]], ["episode-b", ["b1"]]]);
  },
);

it("discovers labels on the second batch and disables export when the last matching Episode is removed", async () => {
  const { data } = packageDeliveryFixture(true);
  const records = Array.from({ length: 101 }, (_, i) => ({
    ...data, data_version_id: "dv_" + i.toString(16).padStart(64, "0"),
    identity: { ...data.identity, episode_id: "record-" + i },
  }));
  const page = (items: typeof records, next_after: string | null) => ({
    total: records.length, next_after, items: items.map(data => ({ data, batch_numbers: [4] })),
  });
  vi.mocked(loadUploadCandidates)
    .mockResolvedValueOnce(page(records.slice(0, 100), "next"))
    .mockResolvedValueOnce(page(records.slice(100), null));
  mount(false, true, { stage: "qc_passed", batch_numbers: [4] });
  vi.mocked(loadExportAnnotationOptions).mockImplementation(async (_scope, refs) => refs.map(ref => ({
    data_version_id: ref.data_version_id,
    tasks: ref.identity.episode_id === "record-100" ? [{
      task_id: "task-100", revision: 1,
      tags: [{ annotation_id: "tag-100", tag_id: "grasp", label: "抓取", start_step: 0, end_step: 2 }],
    }] : [],
  })));
  const user = userEvent.setup();
  await user.click(await screen.findByRole("checkbox", { name: "全选筛选结果" }));
  await user.click(await screen.findByRole("checkbox", { name: "抓取" }));
  expect(vi.mocked(loadExportAnnotationOptions).mock.calls.map(([, refs]) => refs.length)).toEqual([100, 1]);
  expect(await screen.findByText("已选 101 条数据，匹配 1 条，共 1 个标签片段。")).toBeVisible();
  await user.click(screen.getByText("查看已选数据（101）"));
  await user.click(screen.getByRole("button", { name: "移除 record-100" }));
  expect(await screen.findByText("已选 100 条数据，匹配 0 条，共 0 个标签片段。")).toBeVisible();
  expect(screen.getByRole("button", { name: "导出" })).toBeDisabled();
  expect(downloadEpisodeBundle).not.toHaveBeenCalled();
  expect(createPackageBatch).not.toHaveBeenCalled();
});


it("displays the 16-DOF label for holobrain_collection_zip/9 jobs", async () => {
  const f = mount();
  expect(await screen.findByText("暂无导出记录")).toBeVisible();
  f.job.plan.archive_format = "holobrain_collection_zip/9";
  vi.mocked(listPackageJobs).mockResolvedValue([f.job]);
  await userEvent.setup().click(screen.getByRole("button", { name: "刷新状态" }));
  expect(await screen.findByText(/HoloBrain（16维，双臂和夹爪）/)).toBeVisible();
});

it("displays the dynamic dual-arm label for holobrain_collection_zip/10 jobs", async () => {
  const f = mount();
  expect(await screen.findByText("暂无导出记录")).toBeVisible();
  f.job.plan.archive_format = "holobrain_collection_zip/10";
  vi.mocked(listPackageJobs).mockResolvedValue([f.job]);
  await userEvent.setup().click(screen.getByRole("button", { name: "刷新状态" }));
  expect(await screen.findByText(/HoloBrain（双臂和夹爪）/)).toBeVisible();
});

it("displays original upload filenames in upload-filtered candidate and selected lists", async () => {
  const f = packageDeliveryFixture();
  vi.mocked(loadUploadCandidates).mockResolvedValueOnce({
    total: 1,
    items: [{ data: f.data, batch_numbers: [795], source_file_name: "teleop_20261118_091410" }],
    next_after: null,
  });
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  Object.defineProperty(window, "matchMedia", {
    configurable: true,
    value: vi.fn().mockReturnValue({
      matches: false,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    }),
  });
  vi.mocked(listPackageJobs).mockResolvedValue([]);
  vi.mocked(loadExportFormats).mockResolvedValue([]);
  vi.mocked(loadExportAnnotationOptions).mockResolvedValue([]);
  render(
    <QueryClientProvider client={client}>
      <PackageBatchPanel
        scope={f.scope}
        datasets={[{ id: f.data.identity.dataset_id, name: "演示数据" }]}
        filter={{ stage: "qc_passed" }}
        annotated={false}
        canReadAnnotations={true}
        canCreate={true}
        canDownload={true}
      />
    </QueryClientProvider>,
  );
  const candidate = await screen.findByRole("checkbox", { name: /teleop_20261118_091410/ });
  expect(screen.getByText("teleop_20261118_091410")).toBeVisible();
  const user = userEvent.setup();
  await user.click(candidate);
  await user.click(screen.getByText("查看已选数据（1）"));
  expect(screen.getAllByText(/teleop_20261118_091410/).length).toBeGreaterThanOrEqual(2);
});

it("displays source_file_names from package candidates and falls back when absent", async () => {
  const f = packageDeliveryFixture(true);
  const second = structuredClone(f.data);
  second.data_version_id = "dv_" + "9".repeat(64);
  second.identity.episode_id = "episode_009";
  vi.mocked(loadPackageCandidates).mockResolvedValueOnce({
    ...f.candidates,
    items: [f.data, second],
    total: 2,
    source_file_names: {
      [f.data.data_version_id]: "teleop_20261118_111944.mcap",
    },
  });
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  Object.defineProperty(window, "matchMedia", {
    configurable: true,
    value: vi.fn().mockReturnValue({
      matches: false,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    }),
  });
  vi.mocked(listPackageJobs).mockResolvedValue([]);
  vi.mocked(loadExportFormats).mockResolvedValue([]);
  vi.mocked(loadExportAnnotationOptions).mockResolvedValue([]);
  render(
    <QueryClientProvider client={client}>
      <PackageBatchPanel
        scope={f.scope}
        datasets={[{ id: f.data.identity.dataset_id, name: "演示数据" }]}
        annotated={true}
        canReadAnnotations={true}
        canCreate={true}
        canDownload={true}
      />
    </QueryClientProvider>,
  );
  expect(await screen.findByRole("checkbox", { name: /teleop_20261118_111944/ })).toBeInTheDocument();
  expect(screen.getByText("teleop_20261118_111944")).toBeVisible();
  expect(screen.getByRole("checkbox", { name: /Episode 9/ })).toBeInTheDocument();
  expect(screen.getByText("Episode 9")).toBeVisible();
});


it("handles omitted source_file_names (undefined) without crashing", async () => {
  const f = packageDeliveryFixture(true);
  vi.mocked(loadPackageCandidates).mockResolvedValueOnce({
    ...f.candidates,
    source_file_names: undefined,
  });
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  Object.defineProperty(window, "matchMedia", {
    configurable: true,
    value: vi.fn().mockReturnValue({
      matches: false,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    }),
  });
  vi.mocked(listPackageJobs).mockResolvedValue([]);
  vi.mocked(loadExportFormats).mockResolvedValue([]);
  vi.mocked(loadExportAnnotationOptions).mockResolvedValue([]);
  render(
    <QueryClientProvider client={client}>
      <PackageBatchPanel
        scope={f.scope}
        datasets={[{ id: f.data.identity.dataset_id, name: "演示数据" }]}
        annotated={true}
        canReadAnnotations={true}
        canCreate={true}
        canDownload={true}
      />
    </QueryClientProvider>,
  );
  expect(await screen.findByText("episode-fixed")).toBeVisible();
});


it.each([
  { label: "LeRobot（RGB，默认）", mode: "lerobot", archive: "lerobot_collection_zip/5" },
  { label: "LeRobot（RGB-D，含深度）", mode: "lerobot_rgbd", archive: "lerobot_rgbd_collection_zip/3" },
])("exports the entire QC selection as one merged $mode collection", async ({ label, mode, archive }) => {
  const { data, scope } = packageDeliveryFixture();
  const second = { ...data, data_version_id: "dv_" + "2".repeat(64),
    identity: { ...data.identity, episode_id: "episode-second" } };
  const filter = { stage: "qc_passed" as const, batch_numbers: [882] };
  vi.mocked(loadUploadCandidates).mockResolvedValueOnce({
    total: 2, next_after: null, items: [data, second].map(item => ({ data: item, batch_numbers: [882] })),
  });
  const f = mount(false, true, filter);
  const ready = {
    ...f.job,
    plan: {
      ...f.job.plan,
      archive_format: archive,
      merge_gripper_into_action: true,
      include_waist: false,
      modalities: mode === "lerobot" ? "rgb" as const : "rgbd" as const,
      members: [data, second].map((item) => ({
        ...f.job.plan.members[0]!,
        data: item,
        selected_depth_profiles: mode === "lerobot" ? {} : f.job.plan.members[0]!.selected_depth_profiles,
        excluded_depth_features: mode === "lerobot" ? ["observation.images.head_depth"] : [],
      })),
    },
    status: "READY" as const,
    phase: "completed" as const,
    processed_files: 2,
    total_files: 2,
    processed_bytes: 20,
    total_bytes: 20,
    uploaded_bytes: 20,
    size_bytes: 20,
    artifact_sha256: "a".repeat(64),
  };
  vi.mocked(createPackageBatch).mockResolvedValueOnce(ready);
  vi.mocked(downloadPackageJob).mockResolvedValueOnce({
    job_id: ready.job_id, url: "/merged.zip", expires_seconds: 300,
    artifact_sha256: "b".repeat(64), size_bytes: 20,
  });
  const user = userEvent.setup();
  await user.click(await screen.findByRole("checkbox", { name: "全选筛选结果" }));
  await user.click(screen.getByRole("radio", { name: label }).closest("label")!);
  await user.click(screen.getByRole("button", { name: "导出" }));
  await waitFor(() => expect(createPackageBatch).toHaveBeenCalledWith(
    scope,
    expect.arrayContaining([data, second].map(item => ({ data: item, annotation: null }))),
    mode,
    expect.any(String),
    expect.any(AbortSignal),
    filter,
    { mergeGripperIntoAction: true, includeWaist: false },
  ));
  expect(downloadEpisodeBundle).not.toHaveBeenCalled();
});
