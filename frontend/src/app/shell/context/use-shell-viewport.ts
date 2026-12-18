import { useEffect, useState } from "react";
import type { PlatformObjectStoreLocation } from "../../../features/platform-operations/api";
import type { Scope } from "../../../shared/scope/model";

export interface ScopeOption extends Scope {
  organizationName: string;
  projectName?: string;
  regionName?: string;
  projectWide?: boolean;
}

export type ShellViewportMode = "desktop" | "compact" | "mobile";

const tabletQuery = "(min-width: 768px)";
const desktopQuery = "(min-width: 1360px)";
const navigationPreferenceKey = "hc-platform-navigation-collapsed";
export const e02VisualFixtureEnabled =
  import.meta.env.VITE_E02_VISUAL_FIXTURE === "loading";
export const e02VisualScope: Scope = Object.freeze({
  organizationId: "org_e02_visual",
  projectId: "project_e02_visual",
  regionCode: "cn-east-01",
});
export const e02VisualScopeOptions: readonly ScopeOption[] = Object.freeze([
  {
    ...e02VisualScope,
    organizationName: "杭叉集团",
    projectName: "双臂采集一期",
    regionName: "华东-01",
  },
]);
export const e02VisualStorageLocation: PlatformObjectStoreLocation = Object.freeze({
  format_version: "hc-object-store-location/v1",
  configured: true,
  provider: "oss",
  public_endpoint: "https://oss-cn-hangzhou.aliyuncs.com",
  region: "cn-east-01",
});
export const e02VisualPrincipal = Object.freeze({
  actorId: "actor_e02_visual",
  displayName: "张驰",
  roleIds: ["PROJECT_ADMIN"],
});


function readViewportMode(): ShellViewportMode {
  if (
    typeof window === "undefined" ||
    typeof window.matchMedia !== "function"
  ) {
    return "desktop";
  }
  if (window.matchMedia(desktopQuery).matches) return "desktop";
  if (window.matchMedia(tabletQuery).matches) return "compact";
  return "mobile";
}

export function useShellViewportMode(): ShellViewportMode {
  const [mode, setMode] = useState<ShellViewportMode>(readViewportMode);

  useEffect(() => {
    if (typeof window.matchMedia !== "function") return undefined;
    const desktopMedia = window.matchMedia(desktopQuery);
    const tabletMedia = window.matchMedia(tabletQuery);
    const update = () => {
      setMode(
        desktopMedia.matches
          ? "desktop"
          : tabletMedia.matches
            ? "compact"
            : "mobile",
      );
    };
    desktopMedia.addEventListener("change", update);
    tabletMedia.addEventListener("change", update);
    update();
    return () => {
      desktopMedia.removeEventListener("change", update);
      tabletMedia.removeEventListener("change", update);
    };
  }, []);

  return mode;
}

export function readNavigationCollapsedPreference(): boolean | null {
  if (typeof window === "undefined") return null;
  try {
    const preference = window.localStorage.getItem(navigationPreferenceKey);
    return preference === "true" ? true : preference === "false" ? false : null;
  } catch {
    return null;
  }
}

export function persistNavigationCollapsedPreference(collapsed: boolean): void {
  try {
    window.localStorage.setItem(navigationPreferenceKey, String(collapsed));
  } catch {
    // Navigation remains usable when storage is unavailable or blocked.
  }
}

export function isStudioWorkbenchRoute(pathname: string): boolean {
  return (
    /^\/datasets\/[^/]+\/(?:(?:versions|data-versions)\/[^/]+\/)?episodes\//.test(
      pathname,
    ) ||
    /^\/datasets\/[^/]+\/data-versions\//.test(pathname) ||
    /^\/annotations(\/|$)/.test(pathname) ||
    /^\/recordings\/[^/]+\/slice(\/|$)/.test(pathname)
  );
}
