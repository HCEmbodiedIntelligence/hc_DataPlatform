import type { IngestScope } from "../../../entities/data-source";
import type { components } from "../../../shared/api/generated/platform";
import { request } from "../../../shared/api/http-client";

export type FormalQcReport = components["schemas"]["QcReportV1"];

export function getFormalRolloutQuality(
  scope: IngestScope,
  rolloutId: string,
  signal?: AbortSignal,
): Promise<FormalQcReport> {
  return request<FormalQcReport>({
    method: "GET",
    path: `/projects/${encodeURIComponent(scope.projectId)}/regions/${encodeURIComponent(scope.regionCode)}/rollouts/${encodeURIComponent(rolloutId)}/quality`,
    scope,
    scopeMode: "explicit",
    signal,
  });
}
