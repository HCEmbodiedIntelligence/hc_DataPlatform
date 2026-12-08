import { isDomainError } from "../../shared/api/domain-error";
import type { PageStateKind } from "../../shared/ui";

export function errorState(error: unknown): PageStateKind {
  if (!isDomainError(error)) return "contract-mismatch";
  if (error.code === "FORBIDDEN" || error.code === "UNAUTHENTICATED")
    return "forbidden";
  if (error.code === "RATE_LIMITED") return "rate-limited";
  if (error.code === "NETWORK_ERROR") return "offline";
  if (error.code === "CONTRACT_MISMATCH") return "contract-mismatch";
  return "error";
}
