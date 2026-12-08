import { defineConfig } from "vitest/config";
import react from "@vitejs/plugin-react";

const devProxyTarget = process.env.VITE_DEV_PROXY_TARGET;

export default defineConfig({
  plugins: [react()],
  test: {
    // The complete jsdom suite executes many full page flows in parallel. Keep
    // the default bounded, but allow one UI interaction to wait through a
    // briefly contended CI worker instead of treating scheduler delay as a
    // product failure.
    testTimeout: 30_000,
    include: ["src/**/*.test.{ts,tsx}"],
    exclude: ["src/**/*.pw.{ts,tsx}"],
  },
  server: {
    host: "0.0.0.0",
    allowedHosts: ["www.158722.xyz"],
    port: 5173,
    strictPort: true,
    ...(devProxyTarget
      ? {
          proxy: {
            "/api": {
              target: devProxyTarget,
              changeOrigin: true,
            },
          },
        }
      : {}),
  },
  build: {
    target: "es2023",
    sourcemap:
      process.env.VITE_PUBLISH_SOURCEMAPS === "true" ? "hidden" : false,
    rollupOptions: {
      output: {
        manualChunks(id) {
          const normalized = id.replaceAll("\\", "/");
          if (!normalized.includes("/node_modules/")) return undefined;
          if (
            normalized.includes("/node_modules/react/") ||
            normalized.includes("/node_modules/react-dom/") ||
            normalized.includes("/node_modules/react-router/") ||
            normalized.includes("/node_modules/scheduler/")
          )
            return "react-platform";
          if (normalized.includes("/node_modules/@tanstack/"))
            return "query-platform";
          if (
            normalized.includes("/node_modules/antd/") ||
            normalized.includes("/node_modules/@ant-design/") ||
            normalized.includes("/node_modules/@rc-component/") ||
            normalized.includes("/node_modules/rc-")
          )
            return "ui-vendor";
          if (normalized.includes("/node_modules/zod/")) return "contracts";
          // Avoid dozens of tiny icon requests on high-latency public routes.
          if (normalized.includes("/node_modules/lucide-react/")) return "icons";
          return undefined;
        },
      },
    },
  },
});
