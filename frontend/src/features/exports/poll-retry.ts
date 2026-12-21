import { isDomainError } from "../../shared/api/domain-error";

export const TRANSIENT_POLL_BACKOFF_MS = [1500, 2000, 3000, 4000, 5000] as const;
export const MAX_TRANSIENT_POLL_ERRORS = 12;
export const MAX_NON_DOMAIN_POLL_ERRORS = 3;
export const MAX_TRANSIENT_AUTHORIZE_ERRORS = 5;

export function isTransientDeliveryError(error: unknown): boolean {
  if (!isDomainError(error)) return false;
  return (
    error.retryable ||
    error.code === "NETWORK_ERROR" ||
    error.code === "SERVER_ERROR" ||
    error.code === "RATE_LIMITED"
  );
}

export function isPermanentDomainError(error: unknown): boolean {
  return isDomainError(error) && !isTransientDeliveryError(error);
}

export function pollRetryDelayMs(attempt: number, error: unknown): number {
  if (isDomainError(error) && error.retryAfterSeconds !== null) {
    return Math.min(Math.max(error.retryAfterSeconds * 1000, 1000), 15_000);
  }
  const index = Math.min(Math.max(attempt - 1, 0), TRANSIENT_POLL_BACKOFF_MS.length - 1);
  return TRANSIENT_POLL_BACKOFF_MS[index]!;
}

export function sleepAbortable(ms: number, signal?: AbortSignal): Promise<void> {
  if (signal?.aborted) {
    return Promise.reject(signal.reason ?? new DOMException("Aborted", "AbortError"));
  }
  return new Promise<void>((resolve, reject) => {
    const cancel = () => {
      clearTimeout(timer);
      reject(signal?.reason ?? new DOMException("Aborted", "AbortError"));
    };
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", cancel);
      resolve();
    }, ms);
    signal?.addEventListener("abort", cancel, { once: true });
    if (signal?.aborted) cancel();
  });
}

export async function withTransientDeliveryRetry<T>(
  run: () => Promise<T>,
  options: {
    signal?: AbortSignal;
    checkpoint?: () => Promise<void>;
    onRetry?: (attempt: number, error: unknown) => void;
    maxAttempts?: number;
  } = {},
): Promise<T> {
  const { signal, checkpoint, onRetry, maxAttempts = MAX_TRANSIENT_AUTHORIZE_ERRORS } = options;
  let attempt = 0;
  for (;;) {
    signal?.throwIfAborted();
    if (checkpoint) await checkpoint();
    try {
      return await run();
    } catch (error) {
      signal?.throwIfAborted();
      if (!isTransientDeliveryError(error) || attempt >= maxAttempts) {
        throw error;
      }
      attempt += 1;
      onRetry?.(attempt, error);
      await sleepAbortable(pollRetryDelayMs(attempt, error), signal);
    }
  }
}
