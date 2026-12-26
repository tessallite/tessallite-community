import { defineConfig } from "vitest/config";
import react from "@vitejs/plugin-react";
import path from "path";
import { availableParallelism, totalmem } from "node:os";
import { readFileSync } from "node:fs";
import { computeMaxTestThreads, effectiveMemoryBytes } from "./src/test/workerSizing";

// Bug-8863 — worker sizing. Rationale and measured figures live in
// `src/test/workerSizing.ts`; the arithmetic is
// pinned by `src/test/workerSizing.test.ts`, whose central property is that
// this cap may only ever REDUCE vitest's own default, never raise it.
//
// An explicit override is available for tuning a specific runner without
// editing this file:
//   TESSALLITE_VITEST_MAX_THREADS=6 npm test
const MAX_TEST_THREADS =
  computeMaxTestThreads(
    availableParallelism(), effectiveMemoryBytes(totalmem(), process.constrainedMemory() || Infinity, (file) => readFileSync(file, "utf8")),
    process.env.TESSALLITE_VITEST_MAX_THREADS,
  );

// Only application-owned save/scope contracts and the compact privilege and
// read-only checks (a viewer cannot save, deploy or open admin-only sections)
// need the component tree in CI. The remaining panel checks are available to
// UI development on demand.
const CI_UI_CONTRACTS = [
  "src/components/KpiWizard/KpiWizard.test.tsx",
  "src/components/KpiBusinessBuilder/KpiBusinessBuilder.test.tsx",
  "src/pages/SystemConfiguration.test.tsx",
  "src/pages/ModelBuilder.readonly.test.tsx",
  "src/pages/ModelBuilder.readonlyPage.test.tsx",
  "src/components/Panels/JoinsPanel.readonly.test.tsx",
  "src/components/Builder/Toolbelt.readonly.test.tsx",
  "src/components/Panels/SettingsPanel.integrationsGate.test.tsx",
  "src/auth/useCanAuthorModel.test.tsx",
  "src/components/Settings/ProjectConfigDrawer.demoTenant.test.tsx",
];

export default defineConfig({
  plugins: [react()],
  // The standalone chat exercises shared UI through its own application shell.
  server: {
    fs: { allow: [__dirname, path.resolve(__dirname, "../shared-ui"), path.resolve(__dirname, "../../conversational-client/frontend")] },
  },
  resolve: {
    alias: {
      "@tessallite/shared-ui": path.resolve(__dirname, "../shared-ui/src"),
    },
    dedupe: [
      "react-router",
      "@testing-library/react",
      "vitest",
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
  test: {
    globals: true,
    setupFiles: ["./src/test/setup.ts"],
    projects: [
      {
        extends: true,
        test: { name: "logic", environment: "node", include: ["src/**/*.test.ts"] },
      },
      {
        extends: true,
        test: { name: "contract", environment: "jsdom", include: CI_UI_CONTRACTS },
      },
      {
        extends: true,
        test: { name: "ui", environment: "jsdom", include: ["src/**/*.test.tsx"], exclude: CI_UI_CONTRACTS },
      },
      {
        extends: true,
        test: { name: "standalone", environment: "jsdom", include: ["../../conversational-client/frontend/src/**/*.test.tsx"] },
      },
    ],
    // Reuse the bundled MUI graph across files while retaining test isolation.
    deps: {
      optimizer: { client: { enabled: true, include: ["@mui/material", "@mui/icons-material", "react/jsx-runtime"] } },
    },
    css: false,
    // Vitest 4 starts workers for queued files and exposes only the ceiling;
    // poolOptions/minThreads/minWorkers are no longer supported options.
    pool: "threads",
    maxWorkers: MAX_TEST_THREADS,
    // Bug-8863 — calibrated, not guessed.
    //
    // The panel suites contain multi-step user-journey tests that do real React
    // work: opening a dialog, walking a wizard, driving MUI selects. In
    // isolation the slowest of them take 1-6s. Under full-suite parallel load
    // the SAME tests take 2.2x-4.4x longer (measured: 4.56s -> 10.22s,
    // 3.69s -> 16.26s). The previous 10000 ceiling sat inside that variance
    // band, so whether a run was green depended on machine load rather than on
    // the code — two runs of identical code produced different failure sets.
    //
    // Nothing hangs: every one of those tests completes. Three of them ran
    // 12.4s/15.7s/16.3s and PASSED in the same run, because they carried
    // hand-added per-test overrides; the tests that flaked were simply the ones
    // nobody had bumped yet. No unhandled rejection, no hanging-process report,
    // and a DOM probe confirmed React Testing Library cleanup returns the body
    // to zero nodes between tests.
    //
    // 30000 is ~3.2x the slowest test across the three consecutive full runs
    // that established determinism under this worker sizing (8.70s / 9.47s /
    // 8.89s), and still low enough that a genuinely hung test fails fast. It is
    // a single visible policy replacing eight scattered per-test overrides.
    //
    // The trade is deliberate and logged as Bug-8884: a test that later
    // regresses from 6s to 25s now passes silently. The 10000 ceiling was never
    // a performance gate either — eight per-test overrides had already hollowed
    // it out — so this loses no guard that was actually working, but the gap is
    // real and Bug-8884 proposes the tail-margin check that would close it.
    testTimeout: 30000,
    // The remaining two ceilings sit in the same contention band, so leaving
    // either at its 10000 default would just move the flake rather than clear
    // it. Neither has been observed timing out; both are raised for consistency
    // with the calibrated value above, not on separate measurements.
    hookTimeout: 30000,
    teardownTimeout: 30000,
  },
});
