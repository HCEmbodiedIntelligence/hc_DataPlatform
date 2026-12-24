// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ExportReceipt, JobOssPaths } from "./ExportHistoryDetails";

afterEach(() => {
  vi.restoreAllMocks();
  delete (window as { showOpenFilePicker?: unknown }).showOpenFilePicker;
});

describe("ExportHistoryDetails", () => {
  it("shows persisted OSS exports and distinct artifact OSS path, deduplicating matches", async () => {
    const persistedUri = "oss://oss-hc-agi-beijing-sim/hc_datdaplaform/exports/01/01/global/u1/mcap_31.zip";
    const artifactUri = "oss://oss-hc-agi-beijing-sim/hc_datdaplaform/episode-deliveries/ed_abc.zip";
    render(
      <JobOssPaths
        ossExports={[{ oss_uri: persistedUri, filename: "mcap_31.zip", exported_at: "2026-12-24T03:00:00Z" }]}
        artifactOssUri={artifactUri}
      />,
    );
    expect(screen.getByText("持久化 OSS")).toBeVisible();
    expect(screen.getByText(persistedUri)).toBeVisible();
    expect(screen.getByText("归档 OSS")).toBeVisible();
    expect(screen.getByText(artifactUri)).toBeVisible();
    expect(screen.getByRole("button", { name: "复制 OSS 地址" })).toBeVisible();
    expect(screen.getByRole("button", { name: "复制归档 OSS 路径" })).toBeVisible();

    const { container } = render(
      <JobOssPaths
        ossExports={[{ oss_uri: persistedUri, filename: "mcap_31.zip", exported_at: "2026-12-24T03:00:00Z" }]}
        artifactOssUri={persistedUri}
      />,
    );
    expect(container.textContent).not.toContain("归档 OSS");
  });

  it("renders open-folder action on ZIP download receipt", async () => {
    const showOpenFilePicker = vi.fn().mockResolvedValue([]);
    (window as { showOpenFilePicker?: unknown }).showOpenFilePicker = showOpenFilePicker;
    const user = userEvent.setup();

    render(
      <ExportReceipt
        scope={{ organizationId: "01", projectId: "01", regionCode: "global" }}
        showContents={false}
        record={{
          id: "zip-1",
          filename: "mcap_2_20261224_1117.zip",
          created: Date.parse("2026-12-24T03:18:00Z"),
          source: "job",
          jobId: "ed_" + "0".repeat(64),
        }}
      />,
    );
    expect(screen.getByText("mcap_2_20261224_1117.zip")).toBeVisible();
    await user.click(screen.getByRole("button", { name: "打开文件夹" }));
    expect(showOpenFilePicker).toHaveBeenCalledWith(
      expect.objectContaining({ id: "hc-downloads", startIn: "downloads" }),
    );
  });
});
