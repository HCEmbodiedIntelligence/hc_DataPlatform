import { Badge, Menu, type MenuProps } from "antd";
import {
  Bot,
  BotMessageSquare,
  Box,
  ClipboardList,
  Clock3,
  CloudUpload,
  Cpu,
  Database,
  Download,
  Gamepad2,
  HardDrive,
  History,
  House,
  ListChecks,
  Scissors,
  ScrollText,
  ServerCog,
  ShieldAlert,
  ShieldCheck,
  SlidersHorizontal,
  Tags,
  UserRound,
} from "lucide-react";
import { useMemo, type ReactNode } from "react";
import { Link, matchPath, useLocation, useNavigate } from "react-router-dom";
import hangchaLogo from "../../../assets/hangcha-logo.png";
import { useUploadQueueStore } from "../../../features/ingest/upload/upload-queue-store";
import type { NavigationManifest } from "../navigation/navigation-manifest";
import { preloadNavigationPage } from "../../router/page-catalog";
import styles from "../PlatformShell.module.css";

const pageIcons: Readonly<Record<string, ReactNode>> = {
  P01: <House aria-hidden="true" size={18} strokeWidth={1.8} />,
  P20: <ClipboardList aria-hidden="true" size={18} strokeWidth={1.8} />,
  P02: <Database aria-hidden="true" size={18} strokeWidth={1.8} />,
  P03: <CloudUpload aria-hidden="true" size={18} strokeWidth={1.8} />,
  P23: <Scissors aria-hidden="true" size={18} strokeWidth={1.8} />,
  P31: <Scissors aria-hidden="true" size={18} strokeWidth={1.8} />,
  P32: <ShieldCheck aria-hidden="true" size={18} strokeWidth={1.8} />,
  P05: <Box aria-hidden="true" size={18} strokeWidth={1.8} />,
  P30: <Cpu aria-hidden="true" size={18} strokeWidth={1.8} />,
  P08: <Tags aria-hidden="true" size={18} strokeWidth={1.8} />,
  P21: <Download aria-hidden="true" size={18} strokeWidth={1.8} />,
  P28: <History aria-hidden="true" size={18} strokeWidth={1.8} />,
  P09: <ShieldAlert aria-hidden="true" size={18} strokeWidth={1.8} />,
  P10Q: <ListChecks aria-hidden="true" size={18} strokeWidth={1.8} />,
  P12: <HardDrive aria-hidden="true" size={18} strokeWidth={1.8} />,
  P13: <Clock3 aria-hidden="true" size={18} strokeWidth={1.8} />,
  P14: <Bot aria-hidden="true" size={18} strokeWidth={1.8} />,
  P25: <Gamepad2 aria-hidden="true" size={18} strokeWidth={1.8} />,
  P26: <Cpu aria-hidden="true" size={18} strokeWidth={1.8} />,
  P24: <SlidersHorizontal aria-hidden="true" size={18} strokeWidth={1.8} />,
  P29: <Tags aria-hidden="true" size={18} strokeWidth={1.8} />,
  P27: <ListChecks aria-hidden="true" size={18} strokeWidth={1.8} />,
  P15: <BotMessageSquare aria-hidden="true" size={18} strokeWidth={1.8} />,
  P18: <UserRound aria-hidden="true" size={18} strokeWidth={1.8} />,
  P19: <ScrollText aria-hidden="true" size={18} strokeWidth={1.8} />,
  P22: <ServerCog aria-hidden="true" size={18} strokeWidth={1.8} />,
};

export function BrandMark() {
  return (
    <span className={styles.brandMark}>
      <img alt="杭叉集团" height="62" src={hangchaLogo} width="106" />
    </span>
  );
}

export function NavigationMenu({
  manifest,
  id,
  collapsed = false,
  label,
  onNavigate,
}: {
  manifest: NavigationManifest;
  id?: string;
  collapsed?: boolean;
  label: string;
  onNavigate?: () => void;
}) {
  const location = useLocation();
  const navigate = useNavigate();
  const activeUploadCount = useUploadQueueStore((state) =>
    state.items.reduce(
      (count, item) =>
        !["committed", "cancelled"].includes(item.transferStatus)
          ? count + 1
          : count,
      0,
    ),
  );
  const uploadNeedsAttention = useUploadQueueStore((state) =>
    state.items.some((item) =>
      ["paused", "offline", "failed", "needs-file"].includes(
        item.transferStatus,
      ),
    ),
  );
  const activeItem = manifest
    .flatMap((group) => group.items)
    .find((item) =>
      item.activePatterns.some((pattern) =>
        Boolean(matchPath({ path: pattern, end: true }, location.pathname)),
      ),
    );
  const itemByPageId = useMemo(
    () =>
      new Map(
        manifest
          .flatMap((group) => group.items)
          .map((item) => [item.pageId, item]),
      ),
    [manifest],
  );
  const menuItems = useMemo<MenuProps["items"]>(() => {
    const groups: NonNullable<MenuProps["items"]> = [];
    for (const group of manifest) {
      const items: NonNullable<MenuProps["items"]> = group.items.map(
        (item) => ({
          key: item.pageId,
          icon:
            item.pageId === "P03" && activeUploadCount > 0 ? (
              <Badge
                dot
                status={uploadNeedsAttention ? "warning" : "processing"}
                aria-hidden="true"
              >
                {pageIcons[item.pageId]}
              </Badge>
            ) : (
              pageIcons[item.pageId]
            ),
          label: (
            <Link
              to={item.path}
              onPointerEnter={() => preloadNavigationPage(item.path)}
              onFocus={() => preloadNavigationPage(item.path)}
              onTouchStart={() => preloadNavigationPage(item.path)}
              title={
                item.pageId === "P03" && activeUploadCount > 0
                  ? `${activeUploadCount} 个上传任务${uploadNeedsAttention ? "需要处理" : "正在进行"}`
                  : undefined
              }
            >
              <span className={styles.navigationItemLabel}>
                <span>{item.label}</span>
                {item.pageId === "P03" && activeUploadCount > 0 ? (
                  <Badge
                    aria-hidden="true"
                    className={styles.uploadActivityBadge}
                    count={activeUploadCount}
                    overflowCount={99}
                    color={
                      uploadNeedsAttention
                        ? "var(--hc-color-warning, #d97706)"
                        : "var(--hc-color-primary, #2563EB)"
                    }
                  />
                ) : null}
              </span>
            </Link>
          ),
          title: item.label,
        }),
      );
      if (group.groupId === "dashboard") groups.push(...items);
      else {
        groups.push({
          key: `group:${group.groupId}`,
          type: "group" as const,
          label: group.label,
          children: items,
        });
      }
    }
    return groups;
  }, [activeUploadCount, manifest, uploadNeedsAttention]);

  return (
    <nav aria-label={label} className={styles.navigation} id={id}>
      <Menu
        key={`${label}:${collapsed ? "collapsed" : "expanded"}`}
        items={menuItems}
        mode="inline"
        inlineCollapsed={collapsed}
        selectedKeys={activeItem ? [activeItem.pageId] : []}
        onClick={({ key, domEvent }) => {
          const item = itemByPageId.get(key);
          if (item === undefined) return;
          onNavigate?.();
          const target = domEvent.target;
          if (target instanceof Element && target.closest("a") !== null) return;
          void navigate(item.path);
        }}
      />
    </nav>
  );
}
