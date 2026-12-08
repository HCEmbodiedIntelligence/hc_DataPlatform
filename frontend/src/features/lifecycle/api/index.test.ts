// @vitest-environment jsdom

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import { createElement, type ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { request } from "../../../shared/api/http-client";
import { useShellStore } from "../../../shared/scope/shell-store";
import { useLifecyclePolicies } from ".";

vi.mock("../../../shared/api/http-client", () => ({ request: vi.fn() }));

const requestMock = vi.mocked(request);
const scope = {
  organizationId: "organization-a",
  projectId: "project-a",
  regionCode: "cn-test",
} as const;
const pageInfo = {
  has_next_page: false,
  has_previous_page: false,
  start_cursor: null,
  end_cursor: null,
} as const;

function createQueryWrapper() {
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });
  return function QueryWrapper({ children }: { readonly children: ReactNode }) {
    return createElement(QueryClientProvider, { client }, children);
  };
}

describe("lifecycle execution and schedule API", () => {
  beforeEach(() => {
    requestMock.mockReset();
    useShellStore.setState({ scope });
  });


  it("forwards non-empty policy filter parameters to listLifecyclePolicies", async () => {
    requestMock.mockResolvedValue({
      project_id: "project-a",
      items: [],
      page_info: pageInfo,
    });
    const { result } = renderHook(
      () =>
        useLifecyclePolicies(undefined, 50, true, {
          q: "  cache  ",
          state: "ENABLED",
          object_role: "REBUILDABLE_DERIVATIVE",
        }),
      { wrapper: createQueryWrapper() },
    );

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(requestMock).toHaveBeenCalledWith(
      expect.objectContaining({
        method: "GET",
        path: "/projects/project-a/storage/lifecycle-policies",
        query: {
          cursor: undefined,
          limit: 50,
          q: "cache",
          state: "ENABLED",
          object_role: "REBUILDABLE_DERIVATIVE",
        },
      }),
    );
  });
});
