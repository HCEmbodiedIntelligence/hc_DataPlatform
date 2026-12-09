import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { access } from "node:fs/promises";
import path from "node:path";
import { createInterface } from "node:readline";
import { fileURLToPath } from "node:url";
import { chromium, expect } from "@playwright/test";

const frontend = fileURLToPath(new URL("../", import.meta.url));
const build = path.resolve(process.argv[2] ?? path.join(frontend, "dist"));
await access(path.join(build, "index.html"));
const backend = path.join(frontend, "../backend");

// Isolate both browser logins and all API state from any configured platform.
const fixture = spawn(
  process.env.HC_TEST_PYTHON ?? "python3",
  [
    "-u",
    "-c",
    `
import socket, sys, uvicorn
from pathlib import Path
from starlette.responses import FileResponse
from starlette.staticfiles import StaticFiles
from hc_data_platform.core.app import create_app
from hc_data_platform.core.config import Settings

build = Path(sys.argv[1])
app = create_app(settings=Settings(environment="test", runtime_backend="memory", _env_file=None))
app.mount("/assets", StaticFiles(directory=build / "assets"))
@app.get("/{page:path}", include_in_schema=False)
def fallback(page: str):
    return FileResponse(build / (page if page in {"startup.js", "config.js"} else "index.html"))

with socket.socket() as sock:
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    print("FIXTURE_PORT=" + str(sock.getsockname()[1]), flush=True)
    uvicorn.Server(uvicorn.Config(app, log_level="warning")).run(sockets=[sock])
`,
    build,
  ],
  {
    cwd: backend,
    env: {
      ...process.env,
      PYTHONPATH: path.join(backend, "src"),
      HC_ENVIRONMENT: "test",
      HC_RUNTIME_BACKEND: "memory",
    },
    stdio: ["ignore", "pipe", "inherit"],
  },
);
const finished = once(fixture, "exit");
const output = createInterface({ input: fixture.stdout });
let browser;
try {
  let origin;
  for await (const line of output) {
    if (/^FIXTURE_PORT=\d+$/.test(line)) {
      origin = "http://127.0.0.1:" + Number(line.slice("FIXTURE_PORT=".length));
      break;
    }
  }
  assert.ok(origin, "isolated memory API did not start");
  browser = await chromium.launch();
  const user = {
    username: "owner-session-test",
    password: "Isolated fixture login passphrase",
  };
  const registration = await fetch(origin + "/api/v1/auth/registrations", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(user),
  });
  assert.equal(registration.status, 201);
  const pages = [];
  for (let i = 0; i < 2; i++) {
    const context = await browser.newContext();
    const page = await context.newPage();
    pages.push(page);
    await page.route("**/config.js", (route) =>
      route.fulfill({
        contentType: "application/javascript",
        body:
          "globalThis.__HC_RUNTIME_CONFIG__ = " +
          JSON.stringify({
            VITE_API_BASE_URL: "/api/v1",
            VITE_SSE_BASE_URL: "/api/v1/events",
            VITE_MOCK_MODE: "off",
            VITE_BUILD_VERSION: "session-test",
            VITE_RELEASE_ENV: "test",
            VITE_GIT_COMMIT: "unknown",
            VITE_PLATFORM_VERSION: "0.2.0",
            VITE_CHART_VERSION: "0.2.0",
            VITE_RELEASE_MANIFEST_DIGEST: "unreleased",
            VITE_COMPONENT_IMAGE_DIGEST: "unreleased",
            VITE_MIGRATION_MANIFEST_DIGEST: "unreleased",
          }),
      }),
    );
    await page.goto(origin + "/auth/login");
    await page.locator("#auth-login-username").fill(user.username);
    await page.locator("#auth-login-password").fill(user.password);
    const login = page.waitForResponse(
      (r) =>
        r.url().endsWith("/auth/sessions") && r.request().method() === "POST",
    );
    await page.locator("button[type=submit]").click();
    assert.equal((await login).status(), 201);
    await page.waitForURL((url) => url.pathname !== "/auth/login");
    await page.goto(origin + "/account/settings?tab=sessions");
    await expect(page.getByText("当前会话", { exact: true })).toBeVisible();
  }
  const [old, current] = pages;
  const closePeer = current.getByRole("button", { name: /关闭登录于/ });
  await expect(closePeer).toHaveCount(1);
  await closePeer.click();
  await current.getByRole("button", { name: /取\s*消/ }).click();
  await closePeer.click();
  const removed = current.waitForResponse(
    (r) =>
      r.request().method() === "DELETE" &&
      r.url().includes("/account/sessions/"),
  );
  await current.getByRole("button", { name: "确认关闭" }).click();
  assert.equal((await removed).status(), 204);
  await expect(closePeer).toHaveCount(0);
  const refused = old.waitForResponse(
    (r) => r.url().includes("/api/v1/") && r.status() === 401,
  );
  await old.reload();
  assert.equal((await refused).status(), 401);
  await current.reload();
  await expect(current.getByText("当前会话", { exact: true })).toBeVisible();
  console.log(
    "PASS: two Chromium logins, cancel, close selected session, old login rejected and current login retained.",
  );
} finally {
  await browser?.close();
  output.close();
  fixture.kill();
  await finished;
}
