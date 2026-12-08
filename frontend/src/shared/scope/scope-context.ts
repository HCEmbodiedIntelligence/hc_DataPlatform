import { createContext, useContext } from "react";
import type { AuthorizationSnapshot } from "../auth/contracts";
import type { Scope } from "./model";

export interface ScopeSwitchHooks {
  clearPageState?: () => void | Promise<void>;
  reloadNavigation?: (
    scope: Scope,
    signal: AbortSignal,
  ) => void | Promise<void>;
  resolveLegalPath?: (snapshot: AuthorizationSnapshot) => string | null;
  navigate?: (path: string) => void;
}

export interface ScopeContextValue {
  switchScope: (
    nextScope: Scope,
    loadAuthorization: (
      scope: Scope,
      signal: AbortSignal,
    ) => Promise<AuthorizationSnapshot>,
    hooks?: ScopeSwitchHooks,
  ) => Promise<void>;
}

export const ScopeContext = createContext<ScopeContextValue | null>(null);

export function useScope(): ScopeContextValue {
  const context = useContext(ScopeContext);
  if (context === null)
    throw new Error("useScope must be used inside ScopeProvider");
  return context;
}
