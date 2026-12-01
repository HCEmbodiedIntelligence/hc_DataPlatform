// @vitest-environment jsdom

import "@testing-library/jest-dom/vitest";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { makeScopeKey } from "../../entities/scope";
import * as authApi from "../../features/account/session/api";
import { useShellStore } from "../../shared/scope/shell-store";
import { ProviderHarness } from "../providers";
import { RuntimePlatformShell } from "./RuntimePlatformShell";
import { RouteCapabilityGuard } from "../router/RouteCapabilityGuard";

const scope = {
  organizationId: "runtime-shell-organization",
  projectId: "runtime-shell-project",
  regionCode: "runtime-shell-region",
} as const;

function installAuthenticatedSession(): void {
  const store = useShellStore.getState();
  store.setSession(
    {
      actorId: "runtime-shell-user",
      displayName: "Runtime Shell User",
      roleIds: [],
    },
    "hcs_runtime-shell-session",
  );
  store.setScope(scope);
  store.setSessionScopes(
    [
      {
        organizationId: scope.organizationId,
        projectId: scope.projectId,
        regionCodes: [scope.regionCode],
        projectWide: false,
        capabilities: [],
      },
    ],
    1,
  );
  store.setAuthorization({
    scopeKey: makeScopeKey(scope),
    roleVersion: "runtime-shell-role-v1",
    capabilities: [],
    fetchedAt: "2026-08-20T00:00:00Z",
  });
}

function renderAuthenticatedShell() {
  render(
    <ProviderHarness>
      <MemoryRouter initialEntries={["/dashboard"]}>
        <Routes>
          <Route
            path="/"
            element={<RuntimePlatformShell pageAvailability={{ P01: true }} />}
          >
            <Route path="*" element={<h1>受保护页面</h1>} />
          </Route>
          <Route path="/auth/login" element={<h1>登录</h1>} />
          <Route path="/auth/session-expired" element={<h1>会话已失效</h1>} />
        </Routes>
      </MemoryRouter>
    </ProviderHarness>,
  );
}

describe("RuntimePlatformShell", () => {
  it("removes an already rendered protected viewer while refreshing denied capabilities", async () => {
    installAuthenticatedSession();
    useShellStore
      .getState()
      .setAuthorization({
        scopeKey: makeScopeKey(scope),
        roleVersion: "1",
        capabilities: ["dataset_version.read"],
        fetchedAt: new Date().toISOString(),
      });
    let resolveBootstrap!: (value: authApi.SessionBootstrap) => void;
    const bootstrap = vi
      .spyOn(authApi, "getSessionBootstrap")
      .mockImplementation(
        () =>
          new Promise((resolve) => {
            resolveBootstrap = resolve;
          }),
      );
    render(
      <ProviderHarness>
        <MemoryRouter initialEntries={["/viewer"]}>
          <Routes>
            <Route element={<RuntimePlatformShell pageAvailability={{}} />}>
              <Route
                element={
                  <RouteCapabilityGuard
                    requiredCapabilities={["dataset_version.read"]}
                  />
                }
              >
                <Route path="viewer" element={<h1>已缓存的关节样本</h1>} />
              </Route>
            </Route>
          </Routes>
        </MemoryRouter>
      </ProviderHarness>,
    );
    expect(
      await screen.findByRole("heading", { name: "已缓存的关节样本" }),
    ).toBeVisible();
    act(() => {
      const store = useShellStore.getState();
      store.invalidateAuthorization(
        store.sessionToken!,
        store.sessionRevision,
        store.capabilityRevision,
      );
    });
    await waitFor(() => expect(bootstrap).toHaveBeenCalledOnce());
    expect(
      screen.queryByRole("heading", { name: "已缓存的关节样本" }),
    ).toBeNull();
    await act(async () =>
      resolveBootstrap({
        principal: {
          principal_id: "runtime-shell-user",
          username: "runtime-shell-user",
          display_name: "Runtime Shell User",
          status: "ACTIVE",
          created_at: "2026-08-24T00:00:00Z",
        },
        available_scopes: [
          {
            organization_id: scope.organizationId,
            project_id: scope.projectId,
            region_codes: [scope.regionCode],
            project_wide: false,
            capabilities: [],
          },
        ],
        platform_capabilities: [],
        capability_revision: 2,
      }),
    );
    expect(
      await screen.findByText(
        "当前授权状态不允许读取此页面；页面未发起领域请求。",
      ),
    ).toBeVisible();
    expect(
      screen.queryByRole("heading", { name: "已缓存的关节样本" }),
    ).toBeNull();
    expect(useShellStore.getState().sessionToken).toBe(
      "hcs_runtime-shell-session",
    );
    expect(useShellStore.getState().capabilityRevision).toBe(2);
    expect(bootstrap).toHaveBeenCalledOnce();
  });
  beforeEach(() => {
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
    window.sessionStorage.clear();
    useShellStore.getState().setSession(null, null);
  });

  afterEach(() => {
    cleanup();
    useShellStore.getState().setSession(null, null);
    window.sessionStorage.clear();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("redirects an unauthenticated business route to the login page", async () => {
    render(
      <ProviderHarness>
        <MemoryRouter initialEntries={["/dashboard"]}>
          <Routes>
            <Route
              path="/dashboard"
              element={<RuntimePlatformShell pageAvailability={{}} />}
            />
            <Route path="/auth/login" element={<h1>登录</h1>} />
          </Routes>
        </MemoryRouter>
      </ProviderHarness>,
    );

    expect(await screen.findByRole("heading", { name: "登录" })).toBeVisible();
  });

  it("redirects an expired authenticated session to the re-login page", async () => {
    const store = useShellStore.getState();
    store.setSession(
      {
        actorId: "runtime-shell-user",
        displayName: "Runtime Shell User",
        roleIds: [],
      },
      "expired-runtime-token",
    );
    store.expireSession("expired-runtime-token");

    render(
      <ProviderHarness>
        <MemoryRouter initialEntries={["/dashboard"]}>
          <Routes>
            <Route
              path="/dashboard"
              element={<RuntimePlatformShell pageAvailability={{}} />}
            />
            <Route path="/auth/login" element={<h1>登录</h1>} />
            <Route path="/auth/session-expired" element={<h1>会话已失效</h1>} />
          </Routes>
        </MemoryRouter>
      </ProviderHarness>,
    );

    expect(
      await screen.findByRole("heading", { name: "会话已失效" }),
    ).toBeVisible();
  });

  it("never renders a stale persisted project and corrects it from authorized session scopes", async () => {
    const store = useShellStore.getState();
    store.setSession(
      {
        actorId: "runtime-shell-user",
        displayName: "Runtime Shell User",
        roleIds: [],
      },
      "hcs_runtime-shell-session",
    );
    store.setScope({
      organizationId: "stale-organization",
      projectId: "stale-private-project",
      regionCode: "stale-region",
    });
    vi.spyOn(authApi, "getSessionBootstrap").mockResolvedValue({
      principal: {
        principal_id: "runtime-shell-user",
        username: "runtime-shell-user",
        display_name: "Runtime Shell User",
        status: "ACTIVE",
        created_at: "2026-08-24T00:00:00Z",
      },
      available_scopes: [
        {
          organization_id: scope.organizationId,
          organization_name: "杭叉集团",
          project_id: scope.projectId,
          project_name: "双臂采集一期",
          region_codes: [scope.regionCode],
          project_wide: false,
          capabilities: [],
        },
      ],
      platform_capabilities: [],
      capability_revision: 2,
    });

    renderAuthenticatedShell();

    expect(
      screen.queryByText(/stale-private-project/u),
    ).not.toBeInTheDocument();
    expect(await screen.findByText("杭叉集团 / 双臂采集一期")).toBeVisible();
    await waitFor(() => expect(useShellStore.getState().scope).toEqual(scope));
    expect(
      screen.queryByText(/stale-private-project/u),
    ).not.toBeInTheDocument();
  });

  it("loads an empty bootstrap once and keeps the personal shell usable", async () => {
    const store = useShellStore.getState();
    store.setSession(
      {
        actorId: "runtime-shell-user",
        displayName: "Runtime Shell User",
        roleIds: [],
      },
      "hcs_runtime-shell-session",
    );
    const bootstrapSpy = vi
      .spyOn(authApi, "getSessionBootstrap")
      .mockResolvedValue({
        principal: {
          principal_id: "runtime-shell-user",
          username: "runtime-shell-user",
          display_name: "Runtime Shell User",
          status: "ACTIVE",
          created_at: "2026-08-24T00:00:00Z",
        },
        available_organizations: [
          {
            organization_id: "organization-without-project",
            organization_name: "仅加入的组织",
            member_status: "ACTIVE",
          },
        ],
        available_scopes: [],
        platform_capabilities: [],
        capability_revision: 2,
      });

    renderAuthenticatedShell();

    expect(await screen.findByText("尚未加入项目")).toBeVisible();
    expect(screen.queryByText("仅加入的组织")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("link", { name: "个人主页" }),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "通知" })).toBeEnabled();
    expect(screen.getByRole("link", { name: "工作台" })).toBeVisible();
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "账户菜单" }));
    expect(
      await screen.findByRole("link", { name: "个人主页" }),
    ).toHaveAttribute("href", "/account");
    expect(screen.getByRole("link", { name: "账户设置" })).toHaveAttribute(
      "href",
      "/account/settings",
    );
    await waitFor(() => expect(bootstrapSpy).toHaveBeenCalledTimes(1));
    expect(useShellStore.getState().authorization).toBeNull();
    expect(useShellStore.getState().bootstrapLoaded).toBe(true);
  });

  it("revokes the server session, clears local credentials, and redirects to login", async () => {
    installAuthenticatedSession();
    const logoutSpy = vi
      .spyOn(authApi, "logoutSession")
      .mockResolvedValue(undefined);
    const user = userEvent.setup();
    renderAuthenticatedShell();

    await user.click(screen.getByRole("button", { name: "账户菜单" }));
    await user.click(await screen.findByRole("menuitem", { name: "退出登录" }));

    await waitFor(() => expect(logoutSpy).toHaveBeenCalledTimes(1));
    await waitFor(() =>
      expect(useShellStore.getState().sessionToken).toBeNull(),
    );
    expect(await screen.findByRole("heading", { name: "登录" })).toBeVisible();
    expect(useShellStore.getState().sessionToken).toBeNull();
    expect(useShellStore.getState().principal).toBeNull();
    expect(
      window.sessionStorage.getItem("hc-platform-current-session"),
    ).toBeNull();
  });

  it("keeps the session and reports an explicit error when revocation fails", async () => {
    installAuthenticatedSession();
    vi.spyOn(authApi, "logoutSession").mockRejectedValue(
      new Error("network unavailable"),
    );
    const user = userEvent.setup();
    renderAuthenticatedShell();

    await user.click(screen.getByRole("button", { name: "账户菜单" }));
    await user.click(await screen.findByRole("menuitem", { name: "退出登录" }));

    expect(await screen.findByText("退出未完成")).toBeVisible();
    expect(screen.getByRole("heading", { name: "受保护页面" })).toBeVisible();
    await waitFor(() =>
      expect(useShellStore.getState().sessionToken).toBe(
        "hcs_runtime-shell-session",
      ),
    );
    expect(
      window.sessionStorage.getItem("hc-platform-current-session"),
    ).toContain("hcs_runtime-shell-session");
  });
});

it.each([
  ["/teleoperation", true, "workstation"],
  ["/teleoperation", false, "ordinary"],
  ["/dashboard", true, "ordinary"],
] as const)(
  "preserves workstation login intent only for a paired launch (%s, %s)",
  async (path, paired, expected) => {
    useShellStore.getState().setSession(null, null);
    if (paired) sessionStorage.setItem("hc.teleop.ticket", "a".repeat(32));
    function Destination() {
      const { state } = useLocation();
      return <output>{state?.workstationLaunch === true ? "workstation" : "ordinary"}</output>;
    }
    try {
      render(
        <ProviderHarness>
          <MemoryRouter initialEntries={[path]}>
            <Routes>
              <Route path={path} element={<RuntimePlatformShell pageAvailability={{}} />} />
              <Route path="/auth/login" element={<Destination />} />
            </Routes>
          </MemoryRouter>
        </ProviderHarness>,
      );
      expect(await screen.findByText(expected)).toBeVisible();
    } finally {
      sessionStorage.removeItem("hc.teleop.ticket");
      cleanup();
    }
  },
);
