import { isDomainError } from "../../api/domain-error";
import type { PageStateKind } from "./contracts";

export function pageStateForDomainError(
  error: unknown,
  fallback: PageStateKind = "error",
): PageStateKind {
  if (!isDomainError(error)) return fallback;
  switch (String(error.code)) {
    case "AUTHENTICATION_REQUIRED":
    case "CAPABILITY_REQUIRED":
    case "PROJECT_SCOPE_DENIED":
    case "SERVICE_SCOPE_REQUIRED":
    case "FORBIDDEN":
    case "UNAUTHENTICATED":
      return "forbidden";
    case "NOT_FOUND":
      return "not-found";
    case "GONE":
      return "gone";
    case "INVALID_CURSOR":
    case "VERSION_CONFLICT":
    case "PRECONDITION_FAILED":
      return "conflict";
    case "RATE_LIMITED":
      return "rate-limited";
    case "NETWORK_ERROR":
      return "offline";
    case "CONTRACT_MISMATCH":
      return "contract-mismatch";
    default:
      return "error";
  }
}

export function domainErrorRequestId(error: unknown): string | null {
  return isDomainError(error) ? error.requestId : null;
}
