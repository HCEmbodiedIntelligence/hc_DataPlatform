// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { useShellStore } from "../../shared/scope/shell-store";
import { connectRobot, onlineRobots } from "./runtime/connection";
import { Component } from "./page";
import {
  PairingRequired,
  readWorkstation,
  type LocalState,
} from "./runtime/workstation";

vi.mock("./runtime/connection", () => ({
  connectRobot: vi.fn(),
  onlineRobots: vi.fn(),
}));
vi.mock("./runtime/workstation", async (original) => ({
  ...(await original<typeof import("./runtime/workstation")>()),
  readWorkstation: vi.fn(),
}));

const org = "test-org";
const actor = "test-operator";
const scope = JSON.stringify([actor, org]);
const originalXr = Object.getOwnPropertyDescriptor(navigator, "xr");
const readXr = vi.fn(() => ({
  isSessionSupported: vi.fn(async () => false),
  addEventListener: vi.fn(),
  removeEventListener: vi.fn(),
}));

beforeEach(() => {
  const shell = useShellStore.getState();
  shell.setSession(
    { actorId: actor, displayName: "Operator", roleIds: [] },
    "test-session",
  );
  shell.setSessionScopes(
    [],
    1,
    [],
    [
      {
        organizationId: org,
        organizationName: "Test Org",
        memberStatus: "ACTIVE",
        capabilities: ["teleoperation.connect"],
      },
    ],
  );
  shell.setScope({ organizationId: org });
  shell.setAuthorization({
    scopeKey: useShellStore.getState().scopeKey,
    roleVersion: "test",
    capabilities: ["teleoperation.connect"],
    fetchedAt: new Date().toISOString(),
  });
  vi.mocked(onlineRobots).mockResolvedValue([
    { robot_id: "robot-test", name: "Test RealMan", busy: false, last_seen: 1 },
  ]);
  vi.stubGlobal("isSecureContext", true);
  Object.defineProperty(navigator, "xr", { configurable: true, get: readXr });
});

afterEach(() => {
  cleanup();
  useShellStore.getState().clearSensitiveState();
  sessionStorage.clear();
  if (originalXr) Object.defineProperty(navigator, "xr", originalXr);
  else Reflect.deleteProperty(navigator, "xr");
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

function openPage() {
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <Component />
    </QueryClientProvider>,
  );
}

it("connects the selected robot through the paired PICO workstation and keeps the Windows preview visible", async () => {
  const local: LocalState = {
    pico_video: true,
    version: 1,
    workstation: "Test Windows",
    peer: "",
    error: "",
    age_ms: null,
    sent_ms: Date.now(),
    frame: null,
  };
  const grant = "local-test-grant";
  sessionStorage.setItem("hc.teleop.grant", JSON.stringify({ scope, grant }));
  vi.mocked(readWorkstation).mockImplementation(async (_, _signal, update) =>
    update(local),
  );
  vi.mocked(connectRobot).mockImplementation(
    (_org, _robot, life) =>
      new Promise<void>((resolve) =>
        life.addEventListener("abort", () => resolve(), { once: true }),
      ),
  );
  const { container } = openPage();
  expect(await screen.findByText("Test Windows")).toBeVisible();
  for (const name of [
    "电脑屏幕",
    "PICO 原应用",
    "PICO 工位转接",
    "头显 VR",
    "检测设备",
  ]) {
    expect(screen.queryByRole("button", { name })).not.toBeInTheDocument();
  }
  fireEvent.click(await screen.findByRole("button", { name: /^连\s*接$/ }));
  await waitFor(() => expect(connectRobot).toHaveBeenCalledOnce());
  const [assignedOrg, robot, life, , , desktop] =
    vi.mocked(connectRobot).mock.calls[0]!;
  expect([assignedOrg, robot]).toEqual([org, "robot-test"]);
  expect(desktop?.pico).toMatchObject({ path: "workstation", grant });
  expect(desktop?.latest()).toBe(local);
  const preview = container.querySelector("video");
  expect(preview).toBeVisible();
  expect(desktop?.video).toBe(preview);
  expect(readXr).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "断开连接" }));
  await waitFor(() => expect(life.aborted).toBe(true));
});

it("keeps an unpaired workstation out of the platform session and shows the pairing guidance", async () => {
  vi.mocked(readWorkstation).mockRejectedValue(
    new PairingRequired("请先配对本机客户端"),
  );
  openPage();
  fireEvent.click(await screen.findByRole("button", { name: /^连\s*接$/ }));
  expect(await screen.findByText(/打开平台模式并配对本机/)).toBeVisible();
  expect(connectRobot).not.toHaveBeenCalled();
  expect(readXr).not.toHaveBeenCalled();
});
