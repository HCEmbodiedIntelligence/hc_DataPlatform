import { describe, expect, it } from "vitest";
import { createDomainError } from "../../shared/api/domain-error";
import {
  MAX_PACKAGE_BYTES,
  MIN_MULTIPART_BYTES,
  partBounds,
  planUploadParts,
  uploadProblemCopy,
} from "../../features/ingest/upload/upload-contract";

describe("P03 upload contract helpers", () => {
  it("plans every supported package into bounded multipart numbers", () => {
    expect(planUploadParts(1)).toEqual({
      partSize: MIN_MULTIPART_BYTES,
      partCount: 1,
      partNumbers: [1],
    });
    expect(partBounds(1, planUploadParts(12 * 1024 ** 2), 12 * 1024 ** 2)).toEqual({
      start: 0,
      end: MIN_MULTIPART_BYTES,
    });
    const maxPlan = planUploadParts(MAX_PACKAGE_BYTES);
    expect(maxPlan.partCount).toBeLessThanOrEqual(10_000);
    expect(maxPlan.partSize * maxPlan.partCount).toBeGreaterThanOrEqual(
      MAX_PACKAGE_BYTES,
    );
  });

  it.each([
    [403, "FORBIDDEN", "当前授权不能上传", "请确认项目、区域和上传权限后重试。"],
    [409, "VERSION_CONFLICT", "数据包事实发生冲突", "该数据包标识、内容或来源已存在冲突，请核对数据清单和上传记录。"],
    [429, "RATE_LIMITED", "请求频率受限", "请按服务端重试提示等待，不要连续重复提交。"],
  ] as const)(
    "keeps HTTP %s failures visible without a Mock fallback",
    (status, code, title, expectedDetail) => {
      const problem = uploadProblemCopy(
        createDomainError({
          code,
          problemCode: `HTTP_${status}`,
          message: `real api ${status}`,
          fieldErrors: [],
          operationErrors: [],
          blockedReasons: [],
          requestId: `req-${status}`,
          retryable: status === 429,
          httpStatus: status,
        }),
      );
      expect(problem.title).toBe(title);
      expect(problem.detail).toBe(expectedDetail);
      expect(problem.requestId).toBe(`req-${status}`);
    },
  );
});
