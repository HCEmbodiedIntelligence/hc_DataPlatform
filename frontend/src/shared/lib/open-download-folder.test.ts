// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { canOpenDownloadFolder, openDownloadFolder } from "./open-download-folder";

afterEach(() => {
  vi.restoreAllMocks();
  delete (window as { showOpenFilePicker?: unknown }).showOpenFilePicker;
  delete (window as { showDirectoryPicker?: unknown }).showDirectoryPicker;
});

describe("openDownloadFolder", () => {
  it("uses showOpenFilePicker starting in downloads when supported", async () => {
    const showOpenFilePicker = vi.fn().mockResolvedValue([]);
    (window as { showOpenFilePicker?: unknown }).showOpenFilePicker = showOpenFilePicker;
    expect(canOpenDownloadFolder()).toBe(true);

    const result = await openDownloadFolder("mcap_2.zip");
    expect(result).toEqual({ opened: true });
    expect(showOpenFilePicker).toHaveBeenCalledWith(
      expect.objectContaining({ id: "hc-downloads", startIn: "downloads" }),
    );
  });

  it("treats AbortError from picker as benign opened=true", async () => {
    const showOpenFilePicker = vi
      .fn()
      .mockRejectedValue(new DOMException("aborted", "AbortError"));
    (window as { showOpenFilePicker?: unknown }).showOpenFilePicker = showOpenFilePicker;

    await expect(openDownloadFolder("mcap_2.zip")).resolves.toEqual({ opened: true });
  });

  it("falls back to showDirectoryPicker when showOpenFilePicker is absent", async () => {
    const showDirectoryPicker = vi.fn().mockResolvedValue({});
    (window as { showDirectoryPicker?: unknown }).showDirectoryPicker = showDirectoryPicker;

    await expect(openDownloadFolder("mcap_2.zip")).resolves.toEqual({ opened: true });
    expect(showDirectoryPicker).toHaveBeenCalledWith(
      expect.objectContaining({ id: "hc-downloads", startIn: "downloads", mode: "read" }),
    );
  });

  it("copies filename and returns shortcut hint when pickers are unsupported", async () => {
    expect(canOpenDownloadFolder()).toBe(false);
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });

    const result = await openDownloadFolder("mcap_31_20261224.zip");
    expect(result.opened).toBe(false);
    if (!result.opened) {
      expect(result.reason).toBe("unsupported");
      expect(result.copiedFilename).toBe(true);
      expect(result.hint).toContain("mcap_31_20261224.zip");
      expect(result.hint).toMatch(/Ctrl\+J|⌘\+Shift\+J/);
    }
    expect(writeText).toHaveBeenCalledWith("mcap_31_20261224.zip");
  });
});
