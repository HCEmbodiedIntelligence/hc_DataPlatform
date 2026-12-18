import { useManagementAccess } from "../../shared/auth/use-management-access";
import {
  lazy,
  Suspense,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
const ReturnedProcessingRecord = lazy(
  () => import("../../features/ingest/processing/ReturnedProcessingRecord"),
);
import { useQuery } from "@tanstack/react-query";
import {
  Bell,
  ChevronDown,
  FolderKanban,
  HardDrive,
  House,
  LogOut,
  Menu as MenuIcon,
  PanelLeftClose,
  PanelLeftOpen,
  Search,
  Settings,
  X,
} from "lucide-react";
import {
  Alert,
  Avatar,
  Badge,
  Button,
  Drawer,
  Dropdown,
  Layout,
  Select,
  Space,
} from "antd";
import {
  Link,
  Outlet,
  useLocation,
  useNavigate,
} from "react-router-dom";
import type { AuthorizationSnapshot } from "../../entities/capability";
import type { Scope } from "../../shared/scope/model";
import { useCapabilities, expandGrantedCapabilities } from "../../shared/auth/use-capabilities";
import { useShellStore } from "../../shared/scope/shell-store";
import { useScope } from "../providers/ScopeProvider";
import { useToast } from "../../shared/ui/feedback/ToastProvider";
import {
  filterNavigationManifest,
  navigationManifest,
  type PageAvailability,
} from "./navigation/navigation-manifest";
import styles from "./PlatformShell.module.css";
import { ShellLoadingPage } from "./ShellLoadingPage";
import { datasetContextKind } from "./context/dataset-context";
import { useUnreadNotificationCount } from "../../features/notifications/api";
import { getPlatformObjectStoreLocation } from "../../features/platform-operations/api";
import { BrandMark, NavigationMenu } from "./components/ShellNavigationMenu";
import { joinProjectOption, ScopeSelectors } from "./components/ShellScopeSelectors";
import {
  e02VisualFixtureEnabled,
  e02VisualPrincipal,
  e02VisualScope,
  e02VisualScopeOptions,
  e02VisualStorageLocation,
  isStudioWorkbenchRoute,
  persistNavigationCollapsedPreference,
  readNavigationCollapsedPreference,
  useShellViewportMode,
  type ScopeOption,
} from "./context/use-shell-viewport";

const { Content, Header, Sider } = Layout;
const DatasetContextSelector = lazy(() => import("./context/DatasetContextSelector"));
const NotificationInbox = lazy(
  () => import("../../features/notifications/NotificationInbox"),
);
const GlobalRobotSearchDialog = lazy(
  () => import("../../features/global-search/GlobalRobotSearchDialog"),
);

interface PlatformShellProps {
  scopeOptions?: readonly ScopeOption[];
  pageAvailability?: PageAvailability;
  authorizationLoader?: (
    scope: Scope,
    signal: AbortSignal,
  ) => Promise<AuthorizationSnapshot>;
  navigationReloader?: (scope: Scope, signal: AbortSignal) => Promise<void>;
  logoutPending?: boolean;
  onLogout?: () => void;
}

const noPages: PageAvailability = {};
function focusMainContent(event: React.MouseEvent<HTMLAnchorElement>) {
  event.preventDefault();
  document.getElementById("main-content")?.focus();
}
export function PlatformShell({
  scopeOptions = [],
  pageAvailability = noPages,
  authorizationLoader,
  navigationReloader,
  logoutPending = false,
  onLogout,
}: PlatformShellProps) {
  const { projects: managesAnyScope } = useManagementAccess();
  const storedPrincipal = useShellStore((state) => state.principal);
  const sessionToken = useShellStore((state) => state.sessionToken);
  const storedScope = useShellStore((state) => state.scope);
  const authorization = useShellStore((state) => state.authorization);
  const platformCapabilities = useShellStore(
    (state) => state.platformCapabilities,
  );
  const scopeChanging = useShellStore((state) => state.scopeChanging);
  const { loading: capabilitiesLoading, failed: capabilitiesFailed } =
    useCapabilities();
  const { switchScope } = useScope();
  const { showToast } = useToast();
  const navigate = useNavigate();
  const location = useLocation();
  const viewportMode = useShellViewportMode();
  const [mobileOpen, setMobileOpen] = useState(false);
  const [notificationsOpen, setNotificationsOpen] = useState(false);
  const [globalSearchOpen, setGlobalSearchOpen] = useState(false);
  const [storageSelectorOpened, setStorageSelectorOpened] = useState(false);
  const [navigationCollapsed, setNavigationCollapsed] = useState(
    readNavigationCollapsedPreference,
  );
  const [studioNavOverride, setStudioNavOverride] = useState<{
    pathname: string;
    collapsed: boolean;
  } | null>(null);
  const mobileMenuButtonRef = useRef<HTMLButtonElement>(null);
  const mobileCloseButtonRef = useRef<HTMLButtonElement>(null);
  const previousPathnameRef = useRef(location.pathname);
  const useVisualFixture = e02VisualFixtureEnabled && storedPrincipal === null;
  const principal = useVisualFixture ? e02VisualPrincipal : storedPrincipal;
  const scope = useVisualFixture ? e02VisualScope : storedScope;
  const availableScopeOptions = useVisualFixture
    ? e02VisualScopeOptions
    : scopeOptions;
  const objectStoreLocation = useQuery({
    queryKey: ["platform-operations", "object-store-location",principal?.actorId,scope?.organizationId],
    queryFn: ({ signal }) => getPlatformObjectStoreLocation(signal,scope?.organizationId),
    enabled:
      storageSelectorOpened && sessionToken !== null && !useVisualFixture,
    retry: false,
    staleTime: 60_000,
  });
  const availableStorageLocation = useVisualFixture
    ? e02VisualStorageLocation
    : (objectStoreLocation.data ?? null);
  const unreadNotifications = useUnreadNotificationCount();

  const inStudioRoute = isStudioWorkbenchRoute(location.pathname);
  const studioCollapsed = inStudioRoute
    ? (studioNavOverride?.pathname === location.pathname
        ? studioNavOverride.collapsed
        : true)
    : null;
  const shellNavigationCollapsed =
    viewportMode !== "mobile" &&
    (studioCollapsed ?? navigationCollapsed ?? viewportMode === "compact");
  const grantedCapabilities = useMemo(() => {
    const expanded = new Set(
      expandGrantedCapabilities([
        ...(capabilitiesLoading || capabilitiesFailed
          ? []
          : (authorization?.capabilities ?? [])),
        ...platformCapabilities,
      ]),
    );
    if (
      managesAnyScope ||
      expanded.has("access.download_approval.manage") ||
      platformCapabilities.includes("platform.account.read") ||
      platformCapabilities.includes("platform.account.manage")
    ) {
      expanded.add("access.read");
    }
    if (platformCapabilities.includes("platform.account.manage")) {
      expanded.add("access.manage");
    }
    return expanded;
  }, [
    managesAnyScope,
    authorization,
    capabilitiesFailed,
    capabilitiesLoading,
    platformCapabilities,
  ]);
  const visibleManifest = useMemo(() => {
    if (useVisualFixture) return navigationManifest;
    return filterNavigationManifest(grantedCapabilities, pageAvailability);
  }, [grantedCapabilities, pageAvailability, useVisualFixture]);
  const showProjectFeatures = scope?.projectId !== undefined;
  const showDatasetSelector =
    showProjectFeatures && datasetContextKind(location.pathname) !== null;

  useEffect(() => {
    if (viewportMode !== "mobile") setMobileOpen(false);
  }, [viewportMode]);

  useEffect(() => {
    if (previousPathnameRef.current === location.pathname) return undefined;
    previousPathnameRef.current = location.pathname;
    const frame = globalThis.requestAnimationFrame(() => {
      document.getElementById("main-content")?.focus({ preventScroll: true });
    });
    return () => globalThis.cancelAnimationFrame(frame);
  }, [location.pathname]);

  useEffect(() => {
    if (!mobileOpen) return undefined;
    const timer = globalThis.setTimeout(
      () => mobileCloseButtonRef.current?.focus(),
      0,
    );
    return () => globalThis.clearTimeout(timer);
  }, [mobileOpen]);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (!(event.metaKey || event.ctrlKey) || event.key.toLowerCase() !== "k")
        return;
      event.preventDefault();
      if (showProjectFeatures) setGlobalSearchOpen(true);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [showProjectFeatures]);

  const closeMobileNavigation = () => {
    setMobileOpen(false);
    globalThis.setTimeout(() => mobileMenuButtonRef.current?.focus(), 0);
  };

  const selectScope = async (next: Scope) => {
    if (useVisualFixture) return;
    if (authorizationLoader === undefined) {
      showToast({
        title: "无法切换作用域",
        message: "授权状态加载器尚未配置",
        tone: "error",
      });
      return;
    }
    try {
      await switchScope(next, authorizationLoader, {
        ...(navigationReloader ? { reloadNavigation: navigationReloader } : {}),
        resolveLegalPath: (snapshot) => {
          const allowed = new Set(snapshot.capabilities);
          return (
            filterNavigationManifest(allowed, pageAvailability)[0]?.items[0]
              ?.path ?? "/dashboard"
          );
        },
        navigate: (path) => void navigate(path),
      });
    } catch {
      showToast({
        title: "作用域切换失败",
        message: "旧作用域数据已清理，当前授权按失败关闭处理。",
        tone: "error",
      });
    }
  };

  const scopeSelectors =
    showProjectFeatures && availableScopeOptions.length > 0 ? (
      <ScopeSelectors
        disabled={
          scopeChanging ||
          (authorizationLoader === undefined && !useVisualFixture)
        }
        scope={scope}
        scopeOptions={availableScopeOptions}
        storageLocation={availableStorageLocation}
        storageLoading={objectStoreLocation.isFetching}
        onJoinProject={() => void navigate("/account/settings?tab=memberships")}
        onSelect={(next) => void selectScope(next)}
        onStorageOpen={() => setStorageSelectorOpened(true)}
      />
    ) : (
      <div
        aria-label="当前作用域"
        className={`${styles.scopePanel} ${styles.unscopedScopePanel}`}
        role="group"
      >
        <label
          className={`${styles.scopeField} ${styles.projectField}`}
          data-scope-slot="project"
        >
          <FolderKanban
            aria-hidden="true"
            className={styles.scopeIcon}
            size={17}
            strokeWidth={1.8}
          />
          <span className={styles.srOnly}>当前项目</span>
          <Select
            aria-label="当前项目"
            options={[{ value: joinProjectOption, label: "加入项目" }]}
            placeholder="尚未加入项目"
            value={undefined}
            onChange={() => void navigate("/account/settings?tab=memberships")}
          />
        </label>
        <label
          className={`${styles.scopeField} ${styles.regionField}`}
          data-scope-slot="storage"
        >
          <HardDrive
            aria-hidden="true"
            className={styles.scopeIcon}
            size={17}
            strokeWidth={1.8}
          />
          <span className={styles.srOnly}>当前存储地址</span>
          <Select
            aria-label="当前存储地址"
            disabled
            options={[]}
            placeholder="请先加入并选择项目"
          />
        </label>
      </div>
    );

  return (
    <Layout
      className={styles.shell}
      data-scope-changing={scopeChanging || undefined}
      data-navigation-collapsed={shellNavigationCollapsed || undefined}
      data-viewport={viewportMode}
    >
      <a
        className={styles.skipLink}
        href="#main-content"
        onClick={focusMainContent}
      >
        跳到主要内容
      </a>
      <Header className={styles.header}>
        {viewportMode === "mobile" ? (
          <Button
            ref={mobileMenuButtonRef}
            aria-expanded={mobileOpen}
            aria-label="打开导航"
            icon={<MenuIcon aria-hidden="true" />}
            title="打开导航"
            type="text"
            onClick={() => setMobileOpen(true)}
          />
        ) : null}

        <Link
          aria-label="杭叉集团 HC 数据平台工作台"
          className={`${styles.brand} ${shellNavigationCollapsed ? styles.brandCollapsed : ""}`}
          to="/"
        >
          <BrandMark />
          <span className={styles.brandFull}>HC 数据平台</span>
          <span className={styles.brandShort}>HC</span>
        </Link>

        {viewportMode !== "mobile" ? (
          <div className={styles.headerScope}>{scopeSelectors}</div>
        ) : null}

        {showDatasetSelector && viewportMode !== "mobile" ? (
          <div className={styles.headerDataset}>
            <Suspense
              fallback={
                <span className={styles.contextLoading}>加载数据集…</span>
              }
            >
              <DatasetContextSelector />
            </Suspense>
          </div>
        ) : null}

        {showProjectFeatures && viewportMode !== "mobile" ? (
          <Button
            aria-expanded={globalSearchOpen}
            aria-haspopup="dialog"
            aria-label="全局搜索"
            className={styles.globalSearch}
            icon={<Search aria-hidden="true" size={17} strokeWidth={1.8} />}
            type="text"
            onClick={() => setGlobalSearchOpen(true)}
          >
            <span>全局搜索</span>
          </Button>
        ) : null}

        <Space className={styles.headerActions} size={4}>
          {viewportMode !== "mobile" ? (
            <Button
              aria-expanded={notificationsOpen}
              aria-haspopup="dialog"
              aria-label={
                unreadNotifications.data && unreadNotifications.data > 0
                  ? `通知，${unreadNotifications.data} 条未读`
                  : "通知"
              }
              className={styles.notificationAction}
              icon={
                <Badge
                  count={unreadNotifications.data}
                  overflowCount={99}
                  size="small"
                >
                  <Bell aria-hidden="true" size={18} strokeWidth={1.8} />
                </Badge>
              }
              type="text"
              onClick={() => setNotificationsOpen(true)}
            >
              <span>通知</span>
            </Button>
          ) : null}
          <Dropdown
            menu={{
              items: [
                {
                  key: "account",
                  label: <Link to="/account">个人主页</Link>,
                  icon: <House aria-hidden="true" />,
                },
                ...(viewportMode === "mobile"
                  ? [
                      {
                        key: "notifications",
                        label: "通知",
                        icon: <Bell aria-hidden="true" />,
                        onClick: () => setNotificationsOpen(true),
                      },
                    ]
                  : []),
                {
                  key: "settings",
                  label: <Link to="/account/settings">账户设置</Link>,
                  icon: <Settings aria-hidden="true" />,
                },
                ...(onLogout
                  ? [
                      {
                        key: "logout",
                        label: logoutPending ? "正在退出…" : "退出登录",
                        icon: <LogOut aria-hidden="true" />,
                        disabled: logoutPending,
                        onClick: onLogout,
                      },
                    ]
                  : []),
              ],
            }}
            placement="bottomRight"
            rootClassName={styles.accountDropdown}
            trigger={["click"]}
          >
            <Button
              aria-label="账户菜单"
              className={styles.accountButton}
              type="text"
            >
              <Avatar className={styles.accountAvatar} size={32}>
                {(principal?.displayName ?? "未").trim().slice(0, 1)}
              </Avatar>
              <span className={styles.accountName}>
                {principal?.displayName ?? "未登录"}
              </span>
              <ChevronDown aria-hidden="true" size={15} />
            </Button>
          </Dropdown>
        </Space>
      </Header>

      <Layout className={styles.body}>
        {viewportMode !== "mobile" ? (
          <Sider
            className={styles.sider}
            collapsed={shellNavigationCollapsed}
            collapsedWidth={56}
            data-navigation-collapsed={shellNavigationCollapsed || undefined}
            theme="light"
            trigger={null}
            width="var(--hc-shell-navigation-width)"
          >
            <NavigationMenu
              collapsed={shellNavigationCollapsed}
              id="platform-primary-navigation"
              label={shellNavigationCollapsed ? "折叠主导航" : "主导航"}
              manifest={visibleManifest}
            />
            <Button
              aria-label={shellNavigationCollapsed ? "展开导航" : "折叠导航"}
              aria-controls="platform-primary-navigation"
              aria-expanded={!shellNavigationCollapsed}
              className={styles.collapseNavigation}
              icon={
                shellNavigationCollapsed ? (
                  <PanelLeftOpen aria-hidden="true" size={17} />
                ) : (
                  <PanelLeftClose aria-hidden="true" size={17} />
                )
              }
              type="text"
              title={shellNavigationCollapsed ? "展开导航" : "折叠导航"}
              onClick={() => {
                const next = !shellNavigationCollapsed;
                if (inStudioRoute) {
                  setStudioNavOverride({ pathname: location.pathname, collapsed: next });
                } else {
                  setNavigationCollapsed(next);
                  persistNavigationCollapsedPreference(next);
                }
              }}
            />
          </Sider>
        ) : null}

        <Content
          aria-busy={scopeChanging}
          className={styles.content}
          id="main-content"
          role="main"
          tabIndex={-1}
        >
          {scope !== null && capabilitiesFailed && !useVisualFixture ? (
            <Alert
              className={styles.authorizationWarning}
              role="alert"
              showIcon
              title="授权状态不可用，当前作用域已按失败关闭处理。"
              type="warning"
            />
          ) : null}
          {useVisualFixture ? <ShellLoadingPage /> : <Outlet />}
          {!useVisualFixture &&
            new URLSearchParams(location.search).has("rawSource") && (
              <Suspense fallback={null}>
                <ReturnedProcessingRecord />
              </Suspense>
            )}
        </Content>
      </Layout>

      <Drawer
        className={styles.mobileDrawer}
        closable={false}
        destroyOnHidden
        keyboard
        open={mobileOpen}
        placement="left"
        rootClassName={styles.mobileDrawerRoot}
        size="min(360px, 92vw)"
        title="导航"
        onClose={closeMobileNavigation}
      >
        <Button
          ref={mobileCloseButtonRef}
          aria-label="关闭导航"
          className={styles.mobileClose}
          icon={<X aria-hidden="true" />}
          type="text"
          onClick={closeMobileNavigation}
        >
          关闭
        </Button>
        <div className={styles.mobileScope}>
          {showDatasetSelector ? (
            <div className={styles.mobileDataset}>
              <span>数据集</span>
              <Suspense
                fallback={
                  <span className={styles.contextLoading}>加载数据集…</span>
                }
              >
                <DatasetContextSelector />
              </Suspense>
            </div>
          ) : null}
          {scopeSelectors}
        </div>
        <NavigationMenu
          label="移动端导航"
          manifest={visibleManifest}
          onNavigate={closeMobileNavigation}
        />
      </Drawer>

      <Drawer
        destroyOnHidden
        open={notificationsOpen}
        placement="right"
        rootClassName={styles.notificationDrawerRoot}
        size="min(448px, 100vw)"
        title="通知"
        onClose={() => setNotificationsOpen(false)}
      >
        <Suspense
          fallback={<span className={styles.contextLoading}>加载通知…</span>}
        >
          <NotificationInbox />
        </Suspense>
      </Drawer>

      {showProjectFeatures && globalSearchOpen ? (
        <Suspense fallback={null}>
          <GlobalRobotSearchDialog
            open={globalSearchOpen}
            onClose={() => setGlobalSearchOpen(false)}
          />
        </Suspense>
      ) : null}
    </Layout>
  );
}
