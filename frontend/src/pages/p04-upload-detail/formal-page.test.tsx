// @vitest-environment jsdom

import "@testing-library/jest-dom/vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it } from "vitest";
import "../../app/router/page-catalog";
import RawDiagnosticRoute from "../p09-manual-issues/raw-diagnostic-route";
import FormalUploadDetailPage from "./formal-page";

afterEach(() => {
  cleanup();
});

describe("Retired Gen-1 UploadDetailView routes", () => {
  it("renders retired notice on P04 route and links safely back", () => {
    render(
      <MemoryRouter
        initialEntries={["/ingest/uploads/session-a?returnTo=%2Fcleaning%2Fissues"]}
      >
        <Routes>
          <Route path="/ingest/uploads/:uploadId" element={<FormalUploadDetailPage />} />
        </Routes>
      </MemoryRouter>,
    );
    expect(screen.getByText("旧版上传会话详情入口已下线")).toBeInTheDocument();
    expect(screen.getByText(/session-a/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "返回记录列表" })).toHaveAttribute(
      "href",
      "/cleaning/issues",
    );
  });

  it("ignores unsafe returnTo targets and falls back to upload records on raw diagnostic route", () => {
    render(
      <MemoryRouter
        initialEntries={["/cleaning/raw/session-b?returnTo=//evil.example"]}
      >
        <Routes>
          <Route path="/cleaning/raw/:uploadId" element={<RawDiagnosticRoute />} />
        </Routes>
      </MemoryRouter>,
    );
    expect(screen.getByText("旧版上传会话详情入口已下线")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "返回记录列表" })).toHaveAttribute(
      "href",
      "/ingest/uploads/records",
    );
  });
});
