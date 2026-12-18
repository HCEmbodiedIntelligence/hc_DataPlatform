import { describe, expect, it } from "vitest";
import { pageCatalog } from "./page-catalog";
import { safeReturnTo } from "../../shared/routing/route-registry";

describe("application page catalog", () => {
  it("discovers ingestion and account pages alongside all enabled business pages", () => {
    expect(pageCatalog.routes).toHaveLength(40);
    expect(pageCatalog.routes.map((route) => route.path)).toEqual(
      expect.arrayContaining(["/teleoperation", "/model-training", "/annotations/model", "/settings/access/management", "/settings/quality-rules", "/settings/annotation-tags", "/data-trace"]),
    );
    expect(pageCatalog.availability).toMatchObject({
      P02: true,
      P03: true,
      P04: true,
      ACCOUNT: true,
      ACCOUNT_SETTINGS: true,
    });
    expect(pageCatalog.availability.P16).toBeUndefined();
    expect(pageCatalog.availability.P17).toBeUndefined();
    expect(
      pageCatalog.routes.every((route) => typeof route.lazy === "function"),
    ).toBe(true);
  });

  it("uses one model navigation entry for the preview and keeps instance management separate", () => {
    const entries = pageCatalog.navigation.flatMap((group) => group.items);
    expect(
      entries
        .filter((item) => item.label === "机器人模型")
        .map((item) => item.path),
    ).toEqual(["/settings/robot-models"]);
    expect(entries.find((item) => item.label === "机器人实例")?.path).toBe(
      "/settings/robot-instances",
    );
  });

  it("registers only real enabled routes as return destinations", () => {
    for (const path of [
      "/collection-tasks",
      "/annotations/tag-review/task-1",
      "/manual/issues",
      "/account/settings",
    ]) {
      expect(safeReturnTo(`${path}?source=previous#details`)).toBe(
        `${path}?source=previous#details`,
      );
    }
    for (const path of [
      "/settings/calibrations",
      "/settings/data-schemas",
      "/annotation-tasks",
      "/collection-tasks/nonexistent",
      "//attacker.invalid/account",
    ]) {
      expect(safeReturnTo(path)).toBeNull();
    }
  });

  it("preserves the export, viewer and page-owned access boundaries", () => {
    const permissions = (path: string) =>
      pageCatalog.routes.find((route) => route.path === path)
        ?.requiredCapabilities;
    expect(permissions("/exports")).toEqual(["export.read"]);
    expect(
      permissions(
        "/datasets/:datasetId/versions/:versionId/episodes/:episodeId/view",
      ),
    ).toEqual(["episode.workspace"]);
    expect(permissions("/settings/access")).toEqual([]);
    expect(permissions("/manual/issues")).toEqual(["manual_issue.read"]);
  });
});
