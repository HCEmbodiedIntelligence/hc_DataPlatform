import { useMemo, type ReactNode } from "react";
import { useQueryClient } from "@tanstack/react-query";
import {
  ScopeContext,
  useScope,
  type ScopeContextValue,
} from "../../shared/scope/scope-context";
import { executeScopeSwitch } from "../shell/context/scope-transaction";

export function ScopeProvider({ children }: { children: ReactNode }) {
  const queryClient = useQueryClient();
  const value = useMemo<ScopeContextValue>(
    () => ({
      switchScope: (nextScope, loadAuthorization, hooks = {}) =>
        executeScopeSwitch(queryClient, nextScope, loadAuthorization, hooks),
    }),
    [queryClient],
  );
  return <ScopeContext.Provider value={value}>{children}</ScopeContext.Provider>;
}

export { useScope };
