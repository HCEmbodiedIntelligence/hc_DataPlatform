// @vitest-environment jsdom

import "@testing-library/jest-dom/vitest";
import {
  cleanup,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { ProviderHarness } from "../providers";
import { makeScopeKey } from "../../entities/scope";
import { useShellStore } from "../../shared/scope/shell-store";
import {
  configureReleaseIdentity,
  resetReleaseIdentityForTests,
} from "../../shared/config/release-identity";
import {
  configureRuntime,
  resetRuntimeConfigForTests,
} from "../../shared/config/runtime";
import { PlatformShell } from "./PlatformShell";
import type { ScopeOption } from "./context/use-shell-viewport";
import {
  resetUploadQueueStoreForTests,
  useUploadQueueStore,
} from "../../features/ingest/upload/upload-queue-store";

const scope = {
  organizationId: "org-shell-test",
  projectId: "project-shell-test",
  regionCode: "cn-shanghai",
} as const;

function LocationProbe() {
  const location = useLocation();
  return <output data-testid="location">{location.pathname}</output>;
}

beforeEach(() => {
  resetUploadQueueStoreForTests();
  const getComputedStyle = window.getComputedStyle.bind(window);
  vi.spyOn(window, "getComputedStyle").mockImplementation((element) =>
    getComputedStyle(element),
  );
  Object.defineProperty(globalThis, "ResizeObserver", {
    configurable: true,
    value: class ResizeObserver {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  });
  Object.defineProperty(window, "matchMedia", {
    configurable: true,
    value: vi.fn().mockImplementation((query: string) => ({
      matches: query.includes("1360"),
      media: query,
      onchange: null,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      addListener: vi.fn(),
      removeListener: vi.fn(),
      dispatchEvent: vi.fn(),
    })),
  });
  useShellStore.getState().setSession(
    {
      actorId: "actor-shell-test",
      displayName: "测试用户",
      roleIds: ["PROJECT_DEVELOPER"],
    },
    "session-shell-test",
  );
  useShellStore.getState().setScope(scope);
  useShellStore.getState().setAuthorization({
    scopeKey: makeScopeKey(scope),
    roleVersion: "role-shell-test",
    capabilities: [
      "upload.read",
      "episode.read",
      "annotation_task.read",
      "manual_issue.read",
      "robot.read",
    ],
    fetchedAt: "2026-08-17T00:00:00Z",
  });
  configureReleaseIdentity({
    format_version: "hc-platform-release-identity/v1",
    release_id: "platform-v0.1.0-shell-test",
    semantic_version: "0.1.0",
    git_commit: "1".repeat(40),
    chart_version: "0.1.0",
    release_manifest_digest: `sha256:${"a".repeat(64)}`,
    migration_manifest_digest: `sha256:${"b".repeat(64)}`,
    component: "frontend",
    component_image_digest: `sha256:${"c".repeat(64)}`,
  });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  window.localStorage.clear();
  resetReleaseIdentityForTests();
  resetRuntimeConfigForTests();
  resetUploadQueueStoreForTests();
  useShellStore.setState({
    principal: null,
    sessionToken: null,
    scope: null,
    scopeKey: makeScopeKey({ organizationId: "unscoped" }),
    scopeChanging: false,
    authorization: null,
    authorizationLoading: false,
    authorizationFailed: false,
  });
});

it("keeps runtime release metadata out of the application navigation", () => {
  renderShell();
  expect(
    screen.queryByText("platform-v0.1.0-shell-test"),
  ).not.toBeInTheDocument();
  expect(screen.queryByText("清单 sha256:aaaaaaaa…")).not.toBeInTheDocument();
});

const defaultScopeOptions = [
  {
    ...scope,
    organizationName: "杭叉集团",
    projectName: "双臂采集一期",
    regionName: "华东-01",
  },
] as const;

function renderShell(
  onLogout?: () => void,
  scopeOptions: readonly ScopeOption[] = defaultScopeOptions,
  initialPath = "/dashboard",
) {
  render(
    <ProviderHarness>
      <MemoryRouter initialEntries={[initialPath]}>
        <Routes>
          <Route
            path="/"
            element={
              <PlatformShell
                authorizationLoader={async (selectedScope) => ({
                  scopeKey: makeScopeKey(selectedScope),
                  roleVersion: "role-shell-test",
                  capabilities: [
                    "upload.read",
                    "episode.read",
                    "annotation_task.read",
                    "manual_issue.read",
                    "robot.read",
                  ],
                  fetchedAt: "2026-08-17T00:00:00Z",
                })}
                pageAvailability={{
                  P01: true,
                  P03: true,
                  P31: true,
                  P32: true,
                  P08: true,
                  P09: true,
                }}
                {...(onLogout ? { onLogout } : {})}
                scopeOptions={scopeOptions}
              />
            }
          >
            <Route path="*" element={<LocationProbe />} />
          </Route>
        </Routes>
      </MemoryRouter>
    </ProviderHarness>,
  );
}

describe("PlatformShell", () => {
  it("keeps active upload status visible while the user is on another page", () => {
    useUploadQueueStore.setState({
      scopeKey: `${scope.organizationId}/${scope.projectId}/${scope.regionCode}`,
      items: [
        {
          id: "lerobot-shell-1",
          scopeKey: `${scope.organizationId}/${scope.projectId}/${scope.regionCode}`,
          sessionId: "a".repeat(32),
          sourceType: "LEROBOT_NATIVE",
          fileName: "factory-run",
          dataPackageId: "dataset-a",
          totalBytes: 100,
          uploadedBytes: 30,
          completedParts: 3,
          totalParts: 10,
          speedBytesPerSecond: null,
          remainingSeconds: null,
          transferStatus: "uploading",
          serverStatus: null,
          failedParts: [],
          failedPartTransfers: [],
          failureCode: null,
          failureMessage: null,
          requestId: null,
          createdAt: "2026-09-01T00:00:00Z",
          robotId: "robot-a",
          collectionTaskId: "task-a",
        },
      ],
    });

    renderShell(undefined, defaultScopeOptions, "/dashboard");

    const uploadLink = screen.getByRole("link", { name: "数据上传" });
    expect(uploadLink).toHaveAttribute("title", "1 个上传任务正在进行");
    expect(within(uploadLink).getByText("1")).toBeVisible();
  });

  it("does not report a failed project snapshot in platform-only account mode", () => {
    useShellStore.setState({
      scope: null,
      authorization: null,
      authorizationFailed: false,
      platformCapabilities: ["platform.account.read"],
    });

    renderShell();

    expect(
      screen.queryByText("授权状态不可用，当前作用域已按失败关闭处理。"),
    ).not.toBeInTheDocument();
  });

  it("uses the official fixed-size brand asset and consolidated function navigation", async () => {
    renderShell();

    const brandLink = screen.getByRole("link", {
      name: "杭叉集团 HC 数据平台工作台",
    });
    const logo = screen.getByRole("img", { name: "杭叉集团" });
    expect(brandLink).toHaveAttribute("href", "/");
    expect(logo).toHaveAttribute(
      "src",
      expect.stringContaining("hangcha-logo.png"),
    );
    expect(logo).toHaveAttribute("width", "106");
    expect(logo).toHaveAttribute("height", "62");
    expect(screen.getByRole("link", { name: "数据上传" })).toHaveAttribute(
      "href",
      "/ingest/uploads/new",
    );
    expect(screen.getByRole("link", { name: "数据标注" })).toHaveAttribute(
      "href",
      "/annotations/annotate",
    );
    const trimLink = screen.getByRole("link", { name: "数据裁剪" });
    expect(trimLink).toHaveAttribute("href", "/data-trim");
    expect(trimLink.closest("li")?.querySelector("svg")).not.toBeNull();
    const qcLink = screen.getByRole("link", { name: "模型质检" });
    expect(qcLink).toHaveAttribute("href", "/model-qc");
    expect(qcLink.closest("li")?.querySelector("svg")).not.toBeNull();
    expect(screen.getByText("采集与接收")).toBeVisible();
    expect(screen.getByText("数据生产")).toBeVisible();
    expect(screen.queryByText("数据清洗")).not.toBeInTheDocument();
    expect(screen.queryByText("清洗草稿")).not.toBeInTheDocument();
  });

  it("shows project and storage selectors and exposes the account notification inbox", () => {
    renderShell();

    expect(screen.getByRole("combobox", { name: "当前项目" })).toBeEnabled();
    expect(
      screen.getByRole("combobox", { name: "当前存储地址" }),
    ).toBeEnabled();
    expect(screen.getByText(/双臂采集一期/u)).toBeVisible();
    expect(screen.queryByText("到账户设置管理")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "全局搜索" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "通知" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "账户菜单" })).toBeEnabled();
  });

  it("loads the administrator-provided OSS address only when its selector opens", async () => {
    configureRuntime({
      apiBaseUrl: "/api/v1",
      sseBaseUrl: "/api/v1",
      buildVersion: "platform-shell-test",
      releaseEnv: "test",
    });
    const fetchMock = vi
      .spyOn(globalThis, "fetch")
      .mockImplementation(async (input) => {
        const url = String(input);
        if (url.includes("/platform/object-store-location")) {
          return new Response(
            JSON.stringify({
              format_version: "hc-object-store-location/v1",
              configured: true,
              provider: "oss",
              public_endpoint: "https://oss-cn-shanghai.aliyuncs.com",
              region: "cn-shanghai",
            }),
            {
              status: 200,
              headers: { "Content-Type": "application/json" },
            },
          );
        }
        return new Response("{}", {
          status: 404,
          headers: { "Content-Type": "application/json" },
        });
      });
    const user = userEvent.setup();
    renderShell();

    expect(
      fetchMock.mock.calls.some(([input]) =>
        String(input).includes("/platform/object-store-location"),
      ),
    ).toBe(false);
    const storageSelector = screen.getByRole("combobox", {
      name: "当前存储地址",
    });
    await user.click(storageSelector);

    await waitFor(() =>
      expect(storageSelector.parentElement).toHaveTextContent(
        "OSS · cn-shanghai · oss-cn-shanghai.aliyuncs.com",
      ),
    );
  });

  it("keeps the project region when displaying a MinIO signing region", async () => {
    configureRuntime({
      apiBaseUrl: "/api/v1",
      sseBaseUrl: "/api/v1",
      buildVersion: "test",
      releaseEnv: "test",
    });
    vi.spyOn(globalThis, "fetch").mockImplementation(
      async (input) =>
        new Response(
          JSON.stringify(
            String(input).includes("/platform/object-store-location")
              ? {
                  format_version: "hc-object-store-location/v1",
                  configured: true,
                  provider: "s3",
                  public_endpoint: "http://127.0.0.1:9000",
                  region: "us-east-1",
                }
              : {},
          ),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
    );
    const user = userEvent.setup();
    renderShell();
    const selector = screen.getByRole("combobox", { name: "当前存储地址" });
    await user.click(selector);
    await waitFor(() =>
      expect(selector.parentElement).toHaveTextContent(
        "S3 · us-east-1 · 127.0.0.1:9000",
      ),
    );
    await user.click(
      document.querySelector(".ant-select-item-option-content")!,
    );
    expect(useShellStore.getState().scope).toEqual(scope);
  });

  it("switches duplicate project ids across organizations by their composite identity", async () => {
    const user = userEvent.setup();
    renderShell(undefined, [
      defaultScopeOptions[0],
      {
        organizationId: "org-shell-other",
        organizationName: "组织乙",
        projectId: scope.projectId,
        projectName: "双臂采集一期",
        regionCode: "eu-central",
        regionName: "欧洲-01",
      },
    ]);

    await user.click(screen.getByRole("combobox", { name: "当前项目" }));
    await user.click(await screen.findByText("双臂采集一期 · 组织乙"));

    await waitFor(() =>
      expect(useShellStore.getState().scope).toEqual({
        organizationId: "org-shell-other",
        projectId: scope.projectId,
        regionCode: "eu-central",
      }),
    );
  });

  it("lists only authorized projects and never restores a stale active project", async () => {
    const user = userEvent.setup();
    useShellStore.getState().setScope({
      organizationId: "stale-organization",
      projectId: "stale-private-project",
      regionCode: "stale-region",
    });
    renderShell();

    expect(
      screen.queryByText(/stale-private-project/u),
    ).not.toBeInTheDocument();
    await user.click(screen.getByRole("combobox", { name: "当前项目" }));

    expect(
      await screen.findByRole("option", { name: /双臂采集一期/u }),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/stale-private-project/u),
    ).not.toBeInTheDocument();
  });

  it("lets a multi-region project select its business data independently of storage", async () => {
    const user = userEvent.setup();
    renderShell(undefined, [
      defaultScopeOptions[0],
      { ...defaultScopeOptions[0], regionCode: "cn-beijing" },
    ]);
    await user.click(screen.getByRole("combobox", { name: "当前数据区域" }));
    await user.click(await screen.findByText("cn-beijing"));
    await waitFor(() =>
      expect(useShellStore.getState().scope).toEqual({
        ...scope,
        regionCode: "cn-beijing",
      }),
    );
  });

  it("chooses a new project's business region without copying another project's region", async () => {
    const user = userEvent.setup();
    renderShell(undefined, [
      defaultScopeOptions[0],
      {
        organizationId: "org-new",
        organizationName: "新组织",
        projectId: "project-new",
        projectName: "本地新项目",
        projectWide: true,
      },
    ]);
    await user.click(screen.getByRole("combobox", { name: "当前项目" }));
    await user.click(await screen.findByText("本地新项目 · 新组织"));
    await waitFor(() =>
      expect(useShellStore.getState().scope).toEqual({
        organizationId: "org-new",
        projectId: "project-new",
        regionCode: "global",
      }),
    );
  });

  it("keeps the full personal shell usable without a project scope", async () => {
    useShellStore.setState({
      scope: null,
      authorization: null,
      authorizationLoading: false,
      authorizationFailed: false,
      sessionScopes: [],
      bootstrapLoaded: true,
    });
    const user = userEvent.setup();
    renderShell(vi.fn(), []);

    const scopeGroup = screen.getByRole("group", { name: "当前作用域" });
    const scopeSlots = scopeGroup.querySelectorAll("[data-scope-slot]");
    expect(scopeSlots).toHaveLength(2);
    expect(scopeSlots[0]).toHaveAttribute("data-scope-slot", "project");
    expect(scopeSlots[1]).toHaveAttribute("data-scope-slot", "storage");
    expect(
      within(scopeGroup).getByRole("combobox", { name: "当前项目" }),
    ).toBeVisible();
    expect(screen.getByText("尚未加入项目")).toBeVisible();
    expect(
      screen.queryByRole("link", { name: "个人主页" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("link", { name: "到账户设置管理" }),
    ).not.toBeInTheDocument();
    expect(
      within(scopeGroup).getByRole("combobox", { name: "当前存储地址" }),
    ).toBeDisabled();
    await user.click(
      within(scopeGroup).getByRole("combobox", { name: "当前项目" }),
    );
    await screen.findByRole("option", { name: "加入项目" });
    const joinProject = screen.getByText("加入项目");
    expect(joinProject).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "全局搜索" }),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "工作台" })).toBeVisible();
    expect(screen.getByRole("link", { name: "数据上传" })).toBeVisible();
    expect(screen.getByRole("link", { name: "数据标注" })).toBeVisible();
    expect(screen.getByRole("link", { name: "问题数据" })).toBeVisible();
    expect(
      screen.queryByRole("link", { name: "审计日志" }),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "通知" })).toBeEnabled();

    await user.click(screen.getByRole("button", { name: "账户菜单" }));
    expect(
      await screen.findByRole("link", { name: "个人主页" }),
    ).toHaveAttribute("href", "/account");
    expect(screen.getByRole("link", { name: "账户设置" })).toHaveAttribute(
      "href",
      "/account/settings",
    );
    expect(
      await screen.findByRole("menuitem", { name: "退出登录" }),
    ).toBeEnabled();
  });

  it("opens the lazy global search dialog from the button and Ctrl+K", async () => {
    const user = userEvent.setup();
    renderShell();

    await user.click(screen.getByRole("button", { name: "全局搜索" }));
    expect(
      await screen.findByRole("dialog", {}, { timeout: 3_000 }),
    ).toBeVisible();
    await user.keyboard("{Escape}");
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );

    await user.keyboard("{Control>}k{/Control}");
    expect(
      await screen.findByRole("dialog", {}, { timeout: 3_000 }),
    ).toBeVisible();
  });

  it("exposes the real logout action for authenticated runtime shells", async () => {
    const user = userEvent.setup();
    const onLogout = vi.fn();
    renderShell(onLogout);

    await user.click(screen.getByRole("button", { name: "账户菜单" }));
    const logout = await screen.findByRole("menuitem", { name: "退出登录" });
    expect(logout).toBeEnabled();
    await user.click(logout);

    expect(onLogout).toHaveBeenCalledTimes(1);
  });

  it("links authenticated users to their account settings", async () => {
    const user = userEvent.setup();
    renderShell();

    expect(
      screen.queryByRole("link", { name: "账户设置" }),
    ).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "账户菜单" }));

    expect(
      await screen.findByRole("link", { name: "账户设置" }),
    ).toHaveAttribute("href", "/account/settings");
  });

  it("keeps problem data selected on its Raw diagnostic route", () => {
    renderShell(
      undefined,
      defaultScopeOptions,
      "/manual/issues/raw-diagnostic/session-a",
    );

    expect(
      screen.getByRole("link", { name: "问题数据" }).closest("li"),
    ).toHaveClass("ant-menu-item-selected");
    expect(
      screen.getByRole("link", { name: "数据上传" }).closest("li"),
    ).not.toHaveClass("ant-menu-item-selected");
  });

  it("supports skip navigation and keyboard activation of navigation links", async () => {
    const user = userEvent.setup();
    renderShell();

    await user.tab();
    const skipLink = screen.getByRole("link", { name: "跳到主要内容" });
    expect(skipLink).toHaveFocus();
    await user.keyboard("{Enter}");
    expect(screen.getByRole("main")).toHaveFocus();

    const uploadLink = screen.getByRole("link", { name: "数据上传" });
    uploadLink.focus();
    await user.keyboard("{Enter}");
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/ingest/uploads/new",
    );
    await waitFor(() => expect(screen.getByRole("main")).toHaveFocus());
  });

  it("auto-collapses navigation on dataset episode viewer and data-version studio routes even when expanded preference is stored", async () => {
    const user = userEvent.setup();
    window.localStorage.setItem("hc-platform-navigation-collapsed", "false");
    renderShell(
      undefined,
      defaultScopeOptions,
      "/datasets/ds-1/versions/v-1/episodes/ep-1/view",
    );

    const sider = document.querySelector("[data-navigation-collapsed]");
    expect(sider).toHaveAttribute("data-navigation-collapsed", "true");

    const toggle = screen.getByRole("button", { name: /展开导航/ });
    await user.click(toggle);
    expect(sider).not.toHaveAttribute("data-navigation-collapsed");

    cleanup();
    renderShell(
      undefined,
      defaultScopeOptions,
      "/datasets/ds-1/data-versions/dv-1",
    );
    expect(
      document.querySelector("[data-navigation-collapsed]"),
    ).toHaveAttribute("data-navigation-collapsed", "true");
  });
});
