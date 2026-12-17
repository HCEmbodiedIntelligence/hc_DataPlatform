import { describe, expect, it } from "vitest";
import { friendlyErrorMessage, sanitizeErrorText } from "./error-copy";

describe("error-copy", () => {
  it("strips English messages, HTTP codes, and stack traces to plain Chinese", () => {
    expect(sanitizeErrorText("Internal Server Error", 500)).toBe("服务暂时开小差，请稍后刷新重试");
    expect(sanitizeErrorText("Failed to fetch", null, "NETWORK_ERROR")).toBe("网络连接异常，请检查网络后重试");
    expect(sanitizeErrorText("请求失败 HTTP 502 Bad Gateway", 502)).toBe("服务连接异常，请稍后刷新重试");
    expect(sanitizeErrorText("TypeError: Cannot read properties at foo.ts:12")).toBe("操作未能完成，请稍后重试");
    expect(sanitizeErrorText("该采集方案已被任务引用，无法删除。", 409)).toBe("该采集方案已被任务引用，无法删除。");
  });

  it("formats unknown error objects safely", () => {
    expect(friendlyErrorMessage({ message: "Unauthorized", httpStatus: 401 })).toBe("登录状态已失效，请重新登录");
    expect(friendlyErrorMessage(null)).toBe("操作未能完成，请稍后重试");
  });
});
