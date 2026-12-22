import { expect, it } from "vitest";
import {
  BlobWriter,
  TextReader,
  ZipWriter,
} from "@zip.js/zip.js/lib/zip-core-native.js";
import {
  prepareCaptureFiles,
  withRelativePath,
} from "../../features/ingest/upload/capture-files";
import { inspectLocalUploadSelection } from "./upload-flow";
import { buildLeRobotImportManifest } from "../../features/ingest/upload/lerobot-client";

async function zip(entries: string[]) {
  const writer = new ZipWriter(new BlobWriter(), { useWebWorkers: false });
  for (const path of entries)
    await writer.add(path, new TextReader("captured bytes"));
  return new File([await writer.close()], "recording.ZIP");
}

it("inspects compressed ROS2 files as one native capture and preserves their bytes", async () => {
  const files = await prepareCaptureFiles([
    await zip(["capture/metadata.yaml", "capture/sensors/record.db3"]),
  ]);
  expect(files.map((f) => f.webkitRelativePath)).toEqual([
    "capture/metadata.yaml",
    "capture/sensors/record.db3",
  ]);
  expect(await files[1]!.text()).toBe("captured bytes");
  const selection = await inspectLocalUploadSelection({
    files,
    sourceType: "BROWSER_MULTIPART",
    browserSelectionMode: "folder",
    objectStorageUri: "",
  });
  expect(selection.problems).toEqual([]);
  expect(selection.lerobot?.format).toBe("rosbag");
});

it("rejects invalid ZIP selections before returning any files", async () => {
  await expect(prepareCaptureFiles([await zip([])])).rejects.toThrow(
    "没有可上传",
  );
  await expect(
    prepareCaptureFiles([new File(["broken"], "broken.zip")]),
  ).rejects.toThrow("ZIP 读取");
  await expect(
    prepareCaptureFiles([new File(["broken"], "broken.7z")]),
  ).rejects.toThrow("目前支持 ZIP");
  await expect(
    prepareCaptureFiles([await zip(["a.mcap"]), new File(["b"], "b.mcap")]),
  ).rejects.toThrow("一次选择一个");
});

it("preserves a ZIP that is part of a selected folder", async () => {
  const file = withRelativePath(
    new File(["auxiliary"], "extra.zip"),
    "source/extra.zip",
  );
  expect(await prepareCaptureFiles([file])).toEqual([file]);
});

it("submits both topic-video recordings with their original sidecars", async () => {
  const paths = ["a", "b"].flatMap((name) =>
    [
      "manifest.json",
      "raw.mcap",
      "session.json",
      "videos/color.mp4",
      "videos/depth.mkv",
    ].map((member) => name + "/" + member),
  );
  paths.push("b/takeovers.json");
  const writer = new ZipWriter(new BlobWriter(), { useWebWorkers: false });
  for (const path of paths) {
    const content = path.endsWith("/session.json")
      ? JSON.stringify({ schema_version: "hc-topic-video/v1" })
      : "captured bytes";
    await writer.add("capture_bundle/" + path, new TextReader(content));
  }
  const files = await prepareCaptureFiles([
    new File([await writer.close()], "capture.zip"),
  ]);
  const selection = await inspectLocalUploadSelection({
    files,
    sourceType: "BROWSER_MULTIPART",
    browserSelectionMode: "folder",
    objectStorageUri: "",
  });
  expect(selection.problems).toEqual([]);
  expect(selection.manifestFiles).toEqual([]);
  const manifest = buildLeRobotImportManifest(selection.lerobot!, {
    datasetId: "test",
    collectionTaskId: "task",
    robotId: "robot",
    processingMode: "PROCESS",
  });
  expect(manifest.source_format).toBe("MCAP");
  expect(manifest.files.map(({ path }) => path)).toEqual(paths);
});

it("preserves bundle directory name for a single-bundle topic-video ZIP", async () => {
  const members = [
    "manifest.json",
    "raw.mcap",
    "session.json",
    "videos/color.mp4",
    "videos/depth.mkv",
  ].map((member) => `teleop_20261216_101146/${member}`);
  const writer = new ZipWriter(new BlobWriter(), { useWebWorkers: false });
  for (const path of members) {
    const content = path.endsWith("/session.json")
      ? JSON.stringify({ schema_version: "hc-topic-video/v1" })
      : "captured bytes";
    await writer.add(path, new TextReader(content));
  }
  const files = await prepareCaptureFiles([
    new File([await writer.close()], "teleop_20261216_101146.zip"),
  ]);
  const selection = await inspectLocalUploadSelection({
    files,
    sourceType: "BROWSER_MULTIPART",
    browserSelectionMode: "folder",
    objectStorageUri: "",
  });
  expect(selection.problems).toEqual([]);
  expect(selection.manifestFiles).toEqual([]);
  const manifest = buildLeRobotImportManifest(selection.lerobot!, {
    datasetId: "test",
    collectionTaskId: "task",
    robotId: "robot",
    processingMode: "PROCESS",
  });
  expect(manifest.source_format).toBe("MCAP");
  expect(manifest.files.map(({ path }) => path)).toEqual(members);
  expect(manifest.files.map(({ path }) => path)).toContain(
    "teleop_20261216_101146/raw.mcap",
  );
});

it("prefixes flat single-bundle topic-video ZIP entries with the archive stem", async () => {
  const members = [
    "manifest.json",
    "raw.mcap",
    "session.json",
    "videos/color.mp4",
  ];
  const writer = new ZipWriter(new BlobWriter(), { useWebWorkers: false });
  for (const path of members) {
    const content =
      path === "session.json"
        ? JSON.stringify({ schema_version: "hc-topic-video/v1" })
        : "captured bytes";
    await writer.add(path, new TextReader(content));
  }
  const files = await prepareCaptureFiles([
    new File([await writer.close()], "teleop_20261216_101146.zip"),
  ]);
  const selection = await inspectLocalUploadSelection({
    files,
    sourceType: "BROWSER_MULTIPART",
    browserSelectionMode: "folder",
    objectStorageUri: "",
  });
  expect(selection.problems).toEqual([]);
  expect(selection.manifestFiles).toEqual([]);
  const manifest = buildLeRobotImportManifest(selection.lerobot!, {
    datasetId: "test",
    collectionTaskId: "task",
    robotId: "robot",
    processingMode: "PROCESS",
  });
  expect(manifest.source_format).toBe("MCAP");
  expect(manifest.files.map(({ path }) => path)).toEqual(
    members.map((member) => `teleop_20261216_101146/${member}`),
  );
  expect(manifest.files.map(({ path }) => path)).toContain(
    "teleop_20261216_101146/raw.mcap",
  );
});

it("extracts stored ZIP64 topic-video bundles via zero-copy slice without size cap", async () => {
  const paths = ["a", "b"].flatMap((name) =>
    [
      "manifest.json",
      "raw.mcap",
      "session.json",
      "videos/color.mp4",
      "videos/depth.mkv",
    ].map((member) => `${name}/${member}`),
  );
  const writer = new ZipWriter(new BlobWriter(), {
    useWebWorkers: false,
    level: 0,
    zip64: true,
  });
  for (const path of paths) {
    const content = path.endsWith("/session.json")
      ? JSON.stringify({ schema_version: "hc-topic-video/v1" })
      : `stored bytes for ${path}`;
    await writer.add(`capture_bundle/${path}`, new TextReader(content));
  }
  const archive = new File([await writer.close()], "stored-zip64.zip");
  const files = await prepareCaptureFiles([archive]);
  expect(files.map((file) => file.webkitRelativePath)).toEqual(
    paths.map((path) => `capture_bundle/${path}`),
  );
  expect(
    await files.find((f) => f.webkitRelativePath.endsWith("a/raw.mcap"))!.text(),
  ).toBe("stored bytes for a/raw.mcap");
  const selection = await inspectLocalUploadSelection({
    files,
    sourceType: "BROWSER_MULTIPART",
    browserSelectionMode: "folder",
    objectStorageUri: "",
  });
  expect(selection.problems).toEqual([]);
  const manifest = buildLeRobotImportManifest(selection.lerobot!, {
    datasetId: "test",
    collectionTaskId: "task",
    robotId: "robot",
    processingMode: "PROCESS",
  });
  expect(manifest.source_format).toBe("MCAP");
  expect(manifest.files.map(({ path }) => path)).toEqual(paths);
});

it("still extracts deflated ZIP entries accurately via getData fallback", async () => {
  const writer = new ZipWriter(new BlobWriter(), { useWebWorkers: false });
  const payload = "deflated payload ".repeat(64);
  await writer.add("capture/raw.mcap", new TextReader(payload), { level: 5 });
  const archive = new File([await writer.close()], "deflated.zip");
  const files = await prepareCaptureFiles([archive]);
  expect(files.map((file) => file.webkitRelativePath)).toEqual([
    "capture/raw.mcap",
  ]);
  expect(await files[0]!.text()).toBe(payload);
});
