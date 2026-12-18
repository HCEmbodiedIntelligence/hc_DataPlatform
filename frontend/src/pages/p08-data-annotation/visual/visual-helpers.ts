import { mkdirSync, writeFileSync } from "node:fs";
import { resolve } from "node:path";
import { expect, test, type Page, type TestInfo } from "@playwright/test";

interface AxeResult {
  violations: readonly unknown[];
}

export const artifactRoot = resolve(
  process.cwd(),
  process.env.HC_REAL_API_E2E_RUN_OWNER === "fe16"
    ? "../artifacts/visual/e01-e10/FE16-final/fixture"
    : process.env.HC_REAL_API_E2E_RUN_OWNER === "fe14"
      ? "../artifacts/visual/e01-e10/FE14-final/fixture"
      : process.env.HC_REAL_API_E2E_RUN_OWNER === "fe13"
        ? "../artifacts/visual/e01-e10/FE13-fixes"
        : process.env.HC_REAL_API_E2E_RUN_OWNER === "fe12"
          ? "../artifacts/visual/e01-e10/FE12-final"
          : "../artifacts/visual/e01-e10",
);

export async function mountFixture(
  page: Page,
  options: {
    readonly mode: "annotation" | "tag-review";
    readonly cameraCount?: number;
    readonly scenario?: "reference" | "empty-cameras" | "conflict";
  },
): Promise<void> {
  await page.addInitScript(() => {
    window.localStorage.setItem("hc-platform-navigation-collapsed", "true");
  });
  await page.goto("/storage/overview?mockScenario=management%3Ahappy");
  await page.locator("#main-content").waitFor({ state: "attached" });
  await page.evaluate(async (fixtureOptions) => {
    const main = document.getElementById("main-content");
    if (!main) throw new Error("Missing PlatformShell main content");
    for (const child of Array.from(main.children))
      child.setAttribute("hidden", "");
    const host = document.createElement("div");
    host.dataset.p08VisualHost = "true";
    main.append(host);
    type VisualModule = {
      mountAnnotationVisualFixture(
        element: HTMLElement,
        value: {
          readonly mode: "annotation" | "tag-review";
          readonly cameraCount?: number;
          readonly scenario?: "reference" | "empty-cameras" | "conflict";
        },
      ): void;
    };
    const load = new Function(
      'return import("/src/pages/p08-data-annotation/testing/AnnotationVisualFixture.tsx")',
    ) as () => Promise<VisualModule>;
    const module = await load();
    module.mountAnnotationVisualFixture(host, fixtureOptions);
  }, options);
  await expect(
    page.getByRole("heading", {
      level: 1,
      name: options.mode === "annotation" ? "数据标注" : "Tag 审核",
    }),
  ).toBeVisible();
}

export async function mountQueueFixture(page: Page): Promise<void> {
  const baseTask = {
    task_id:
      "annotation-task-fe13-with-a-deliberately-long-auditable-identifier",
    project_id: "project_fe13_visual",
    region_code: "cn-east-01",
    dataset_id: "dataset-fe13-with-a-very-long-name-that-must-remain-contained",
    dataset_version: 18,
    rollout_id:
      "rollout-fe13-production-cell-with-an-extremely-long-readable-name",
    base_lance_version: 42,
    base_step_count: 26787,
    tag_schema_id: "robot-operation-schema-fe13",
    tag_schema_version: 7,
    task_kind: "TAGGING",
    creation_source: "SYSTEM_LANCE",
    source_workflow_id: "ingest/fe13/visual",
    assignee_id: null,
    current_revision: 0,
    state_version: 1,
    current_submission_id: null,
    submitted_revision: null,
    submitted_by: null,
    approved_revision: null,
    approved_review_id: null,
    status: "DRAFT",
    schema_version: "1",
    etag: '"annotation-task-fe13-v1"',
    created_at: "2026-08-18T08:00:00Z",
    updated_at: "2026-08-18T08:42:00Z",
  };
  const queueTasks = [
    baseTask,
    {
      ...baseTask,
      task_id: "annotation-task-fe13-submitted",
      rollout_id: "rollout-fe13-submitted",
      assignee_id: "annotator-fe13",
      current_revision: 2,
      current_submission_id: "submission-fe13-2",
      submitted_revision: 2,
      submitted_by: "annotator-fe13",
      status: "SUBMITTED",
      updated_at: "2026-08-19T09:10:00Z",
    },
    {
      ...baseTask,
      task_id: "annotation-task-fe13-needs-revision",
      rollout_id: "rollout-fe13-needs-revision",
      assignee_id: "actor_fe13_visual",
      current_revision: 3,
      status: "NEEDS_REVISION",
      updated_at: "2026-08-20T10:20:00Z",
    },
    {
      ...baseTask,
      task_id: "annotation-task-fe13-approved",
      rollout_id: "rollout-fe13-approved",
      assignee_id: "annotator-fe13",
      current_revision: 4,
      approved_revision: 4,
      approved_review_id: "review-fe13-approved",
      status: "APPROVED",
      updated_at: "2026-08-21T11:30:00Z",
    },
    {
      ...baseTask,
      task_id: "annotation-task-fe13-rejected",
      rollout_id: "rollout-fe13-rejected",
      assignee_id: "annotator-fe13",
      current_revision: 2,
      status: "REJECTED",
      updated_at: "2026-08-22T12:40:00Z",
    },
  ];
  await page.route(
    "**/api/v1/projects/project_fe13_visual/annotation-tasks**",
    async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify(queueTasks),
      });
    },
  );
  await page.goto("/dashboard");
  await page.locator("#main-content").waitFor({ state: "attached" });
  await page.evaluate(async (tasks) => {
    const main = document.getElementById("main-content");
    if (!main) throw new Error("Missing PlatformShell main content");
    const originalFetch = window.fetch.bind(window);
    window.fetch = (input, init) => {
      const url =
        typeof input === "string"
          ? input
          : input instanceof URL
            ? input.href
            : input.url;
      if (
        url.includes("/api/v1/projects/project_fe13_visual/annotation-tasks")
      ) {
        return Promise.resolve(
          new Response(JSON.stringify(tasks), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }),
        );
      }
      return originalFetch(input, init);
    };
    main.setAttribute("role", "presentation");
    for (const child of Array.from(main.children))
      child.setAttribute("hidden", "");
    const host = document.createElement("div");
    host.dataset.fe13AnnotationQueueHost = "true";
    main.append(host);
    type QueueVisualModule = {
      mountAnnotationQueueVisualFixture(
        element: HTMLElement,
        mode: "annotation" | "tag-review",
      ): void;
    };
    const load = new Function(
      'return import("/src/pages/p08-data-annotation/testing/AnnotationQueueVisualFixture.tsx")',
    ) as () => Promise<QueueVisualModule>;
    (await load()).mountAnnotationQueueVisualFixture(host, "annotation");
  }, queueTasks);
  await expect(
    page.getByRole("heading", { level: 1, name: "数据标注" }),
  ).toBeVisible();
  await expect(page.getByText(/rollout-fe13-production-cell/u)).toBeVisible();
}

export async function runAxe(
  page: Page,
  testInfo: TestInfo,
  rootSelector: string,
  outputPath: string,
) {
  const axePath = process.env.AXE_CORE_PATH;
  if (!axePath)
    throw new Error("AXE_CORE_PATH is required for FE13 visual checks");
  await page.addScriptTag({ path: axePath });
  const result = await page.evaluate(
    async ({ selector }) => {
      const axe = (
        window as Window & { axe?: { run(root: Element): Promise<AxeResult> } }
      ).axe;
      const root = document.querySelector(selector);
      if (!axe || !root) throw new Error("axe-core or audit root did not load");
      return axe.run(root);
    },
    { selector: rootSelector },
  );
  const report = JSON.stringify({ violations: result.violations }, null, 2);
  writeFileSync(outputPath, report);
  await testInfo.attach("axe-p08-report", {
    body: report,
    contentType: "application/json",
  });
  expect(result.violations).toEqual([]);
}

export async function expectGeometry(
  page: Page,
  mode: "view" | "annotation" | "tag-review",
): Promise<void> {
  await expect(page.getByLabel("采集条目导航")).toHaveCount(0);
  const boxes = await Promise.all([
    page.getByLabel("相机与同步信号").boundingBox(),
    page.getByLabel("模式工具与发现").boundingBox(),
  ]);
  expect(boxes.every(Boolean)).toBe(true);
  const widths = boxes.map((box) => box?.width ?? 0);
  const total = widths.reduce((sum, width) => sum + width, 0);
  expect(widths[0]! / total).toBeCloseTo(3 / 5, 2);
  const frame = await page
    .locator(`[data-workspace-mode="${mode}"]`)
    .boundingBox();
  const timeline = await page.getByLabel("共享视频时间轴区域").boundingBox();
  const telemetry = await page.getByLabel("诊断动作边界").boundingBox();
  expect(timeline!.width).toBeCloseTo(total + 12, 0);
  expect(timeline!.width).toBeCloseTo(frame!.width, 0);
  expect(timeline!.y).toBeGreaterThanOrEqual(0);
  expect(timeline!.y + timeline!.height).toBeLessThanOrEqual(
    page.viewportSize()!.height + 1,
  );
  expect(
    await page.getByLabel("共享视频时间轴区域").evaluate((element) => {
      const style = getComputedStyle(element);
      return { position: style.position, bottom: style.bottom, top: style.top };
    }),
  ).toEqual({ position: "sticky", bottom: "0px", top: "auto" });
  expect(telemetry!.x).toBeCloseTo(boxes[1]!.x, 0);
  expect(telemetry!.y).toBeGreaterThan(boxes[1]!.y + boxes[1]!.height);
  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - window.innerWidth,
  );
  expect(overflow).toBeLessThanOrEqual(0);
  await expect(page.getByRole("slider", { name: "共享播放位置" })).toHaveCount(
    1,
  );
  await expect(page.getByRole("button", { name: "数据信息" })).toHaveAttribute(
    "aria-expanded",
    "false",
  );
}
