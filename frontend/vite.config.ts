import { defineConfig, loadEnv } from "vite";
import react from "@vitejs/plugin-react";
import path from "path";
import { execSync } from "child_process";
import { readFileSync } from "fs";

/**
 * Bundle splitting strategy (Phase G1 of the known-issues plan).
 *
 * Before splitting the production build was a single 1045 KB JS
 * chunk — every route, every panel, every vendor in one file.
 * Target for G1 is a much smaller initial chunk (under 300 KB of
 * application code + separate vendor chunks the browser can cache
 * across deploys). We achieve this with two complementary changes:
 *
 * 1. `manualChunks` below splits the vendor code into stable
 *    cache-friendly groups. Each group is large enough to be
 *    worth a separate HTTP request and small enough that a
 *    change in one vendor doesn't invalidate the others.
 *
 * 2. Route-level and panel-level `React.lazy()` in the page
 *    components themselves loads heavy panels on demand.
 *    `AggregatesPanel`, `DiagnosticsPanel`, `ModelHealthPanel`,
 *    `LineagePanel`, and friends are only pulled in when the
 *    user actually clicks them open. See `App.tsx` and
 *    `pages/ModelBuilder.tsx`.
 */
export default defineConfig(({ mode }) => {
  // Load .env.* variables (only those with a `VITE_` prefix are exposed
  // to client code; the dev-server config can read any var freely here).
  const env = loadEnv(mode, process.cwd(), "");
  const devPort = Number(env.VITE_DEV_SERVER_PORT) || 5173;
  const proxyTarget = env.VITE_DEV_PROXY_TARGET || "http://localhost:8001";

  const productVersion = env.VITE_TESSALLITE_VERSION
    || readFileSync(path.resolve(__dirname, '../../VERSION'), 'utf-8').trim();

  // The source checkout and release builders use the same product version.
  // Development alone supplies a local commit when no build hash is injected.
  let devCommitHash = "";
  if (mode === "development") {
    try {
      devCommitHash = execSync("git rev-parse HEAD", { cwd: __dirname }).toString().trim();
    } catch {
      devCommitHash = "";
    }
  }

  return {
  // Bug-9558: build-time injection for the login about line. The build/CI
  // environment (or a .env file) supplies VITE_TESSALLITE_VERSION,
  // VITE_DEPLOYMENT_TYPE and VITE_BUILD_COMMIT_HASH for a real release
  // (Community/Enterprise/Cloud Edition); `env` above merges process.env with
  // the .env files, process.env winning. A source checkout reads root VERSION.
  // The current git commit and "Dev Stack" label are development fallbacks.
  define: {
    "import.meta.env.VITE_TESSALLITE_VERSION": JSON.stringify(
      productVersion,
    ),
    "import.meta.env.VITE_DEPLOYMENT_TYPE": JSON.stringify(
      env.VITE_DEPLOYMENT_TYPE || (mode === "development" ? "Dev Stack" : ""),
    ),
    "import.meta.env.VITE_BUILD_COMMIT_HASH": JSON.stringify(
      env.VITE_BUILD_COMMIT_HASH || (mode === "development" ? devCommitHash : ""),
    ),
  },

  plugins: [
    react(),
  ],
  worker: {
    // The layout worker loads the existing ELK child worker as an ES module.
    format: "es",
  },
  resolve: {
    alias: {
      "@tessallite/shared-ui": path.resolve(__dirname, "../shared-ui/src"),
    },
    dedupe: [
      "react",
      "react-dom",
      "@mui/material",
      "@mui/icons-material",
      "@tanstack/react-query",
      "zustand",
      "echarts",
      "dompurify",
      "react-markdown",
      "remark-gfm",
    ],
  },
  server: {
    port: devPort,
    proxy: {
      "/api/v1/xmla": {
        target: env.VITE_GATEWAY_URL || "http://localhost:8080",
        changeOrigin: true,
      },
      "/api": {
        target: proxyTarget,
        changeOrigin: true,
      },
      "/scheduler": {
        target: env.VITE_SCHEDULER_URL || "http://localhost:8004",
        changeOrigin: true,
        rewrite: (path) => path.replace(/^\/scheduler/, ""),
      },
      "/optimizer": {
        target: env.VITE_OPTIMIZER_URL || "http://localhost:8003",
        changeOrigin: true,
        rewrite: (path) => path.replace(/^\/optimizer/, ""),
      },
      "/query-router": {
        target: env.VITE_QUERY_ROUTER_URL || "http://localhost:8002",
        changeOrigin: true,
        rewrite: (path) => path.replace(/^\/query-router/, ""),
      },
      "/agent": {
        target: env.VITE_AGENT_SERVICE_URL || "http://localhost:8005",
        changeOrigin: true,
        rewrite: (path) => path.replace(/^\/agent/, ""),
      },
    },
  },
  build: {
    outDir: "dist",
    sourcemap: false,
    // Owner decision 2026-11-13: Safari 16.4 is the minimum supported Safari.
    target: ["es2020", "edge88", "firefox78", "chrome87", "safari16.4"],
    // Warn when a minified chunk exceeds 700 kB. Vendor groups can exceed
    // this threshold; it is a warning, not an enforced bundle-size budget.
    chunkSizeWarningLimit: 700,
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (!id.includes("node_modules")) {
            return undefined;
          }
          // MUI icons dominate the bundle (hundreds of SVG
          // components). Isolate them so the core MUI chunk stays
          // small and only pages that actually render an icon
          // pull the icon chunk.
          if (id.includes("@mui/icons-material")) {
            return "mui-icons";
          }
          // MUI core + emotion styling engine travel together —
          // emotion is imported transitively from almost every
          // MUI component.
          if (
            id.includes("@mui/material") ||
            id.includes("@mui/system") ||
            id.includes("@mui/base") ||
            id.includes("@mui/utils") ||
            id.includes("@mui/private-theming") ||
            id.includes("@mui/styled-engine") ||
            id.includes("@emotion/")
          ) {
            return "mui-core";
          }
          // ReactFlow + dagre — only needed by the Canvas and the
          // Lineage graph. Splitting this out means pages that
          // don't render a graph (Login, SystemAdmin, Explorer
          // index) don't download it.
          if (id.includes("reactflow") || id.includes("@dagrejs/dagre")) {
            return "reactflow-vendor";
          }
          if (
            id.includes("react-router") ||
            id.includes("@remix-run/router")
          ) {
            return "react-router";
          }
          if (id.includes("@tanstack/react-query")) {
            return "react-query";
          }
          if (
            id.includes("/react/") ||
            id.includes("/react-dom/") ||
            id.includes("/scheduler/")
          ) {
            return "react-vendor";
          }
          // Everything else (axios, zustand, fontsource, etc.)
          // falls into a small "vendor" chunk. Keeps individual
          // libraries grouped rather than tangled into the app
          // chunk.
          return "vendor";
        },
      },
    },
  },
  };
});
