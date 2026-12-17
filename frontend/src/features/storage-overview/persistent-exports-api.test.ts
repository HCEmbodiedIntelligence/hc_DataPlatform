// @vitest-environment jsdom

import "@testing-library/jest-dom/vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { createElement } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { request } from "../../shared/api/http-client";
import {
  useDeletePersistentExport,
  usePersistentExports,
} from "./persistent-exports-api";

vi.mock("../../shared/api/http-client", () => ({ request: vi.fn() }));

const requestMock = vi.mocked(request);
const scope = {
  organizationId: "01",
  projectId: "01",
  regionCode: "global",
} as const;

describe("persistent-exports-api", () => {
  beforeEach(() => {
    requestMock.mockReset();
  });

  afterEach(cleanup);

  it("queries persistent exports via shared http-client with explicit scope and cache no-store", async () => {
    requestMock.mockResolvedValueOnce({
      project_id: "01",
      items: [
        {
          object_key: "exports/01/01/global/job-1/bundle.zip",
          filename: "bundle.zip",
          size_bytes: 1024,
          last_modified: "2026-12-17T01:00:00Z",
          oss_uri: "oss://bucket/exports/01/01/global/job-1/bundle.zip",
        },
      ],
    });

    function Probe() {
      const q = usePersistentExports(scope, true);
      if (q.isPending) return createElement("span", null, "loading");
      return createElement("span", null, `count:${q.data?.items.length ?? 0}`);
    }

    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      createElement(
        QueryClientProvider,
        { client },
        createElement(Probe),
      ),
    );

    expect(await screen.findByText("count:1")).toBeVisible();
    expect(requestMock).toHaveBeenCalledWith(
      expect.objectContaining({
        method: "GET",
        path: "/projects/01/storage/persistent-exports",
        scope,
        cache: "no-store",
      }),
    );
  });

  it("deletes a persistent export via shared http-client", async () => {
    requestMock.mockResolvedValueOnce({
      project_id: "01",
      object_key: "exports/01/01/global/job-1/bundle.zip",
      reclaimed_bytes: 1024,
    });

    function Probe() {
      const mut = useDeletePersistentExport(scope);
      return createElement(
        "button",
        {
          onClick: () =>
            mut.mutate("exports/01/01/global/job-1/bundle.zip"),
        },
        mut.isSuccess ? "deleted" : "idle",
      );
    }

    const client = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    render(
      createElement(
        QueryClientProvider,
        { client },
        createElement(Probe),
      ),
    );

    screen.getByRole("button").click();
    await waitFor(() =>
      expect(screen.getByRole("button")).toHaveTextContent("deleted"),
    );
    expect(requestMock).toHaveBeenCalledWith({
      method: "DELETE",
      path: "/projects/01/storage/persistent-exports",
      scope,
      query: { object_key: "exports/01/01/global/job-1/bundle.zip" },
    });
  });
});
