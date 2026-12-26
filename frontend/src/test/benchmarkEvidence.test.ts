// @vitest-environment jsdom
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { expect, it } from "vitest";

const read = (path: string) =>
  readFileSync(resolve(__dirname, "../../../../tessallite-website", path), "utf8");
const manifestPath = "assets/benchmarks/evidence-manifest.json";

async function render(page: string, edit?: (manifest: any, run: any) => void, unavailable?: "manifest" | "run") {
  const doc = new DOMParser().parseFromString(read(page), "text/html");
  const manifest = JSON.parse(read(manifestPath));
  const runPath = manifest.raw_evidence.find((path: string) => path.endsWith("-ab-postfix.json"));
  const run = JSON.parse(read(runPath));
  edit?.(manifest, run);
  const files = new Map([[manifestPath, manifest], [runPath, run]]);
  if (unavailable) files.delete(unavailable === "manifest" ? manifestPath : runPath);
  const entry = doc.querySelector<HTMLScriptElement>('script[src$="benchmark-evidence.js"]');
  const script = new Function("document", "fetch", read(entry!.getAttribute("src")!));
  script(doc, async (path: string) => ({ ok: files.has(path), json: () => files.get(path) }));
  await new Promise((resolve) => setTimeout(resolve, 0));
  return doc;
}

it.each(["index.html", "benchmarks.html"])("distinguishes route agreement from independent verification on %s", async (page) => {
  const doc = await render(page);
  const comparison = doc.querySelector("[data-benchmark-correctness]");
  expect(comparison?.textContent).toMatch(/within tolerance.*not measured/i);
  const disclosure = doc.querySelector("[data-benchmark-bytes-note]")?.textContent;
  expect(disclosure).toMatch(/2 TiB/);
  expect(disclosure).toMatch(/zero bytes.*dry runs/i);
  expect(doc.querySelector("[data-graph-id] svg")).toBeNull();
});

it.each(["index.html", "benchmarks.html"])("keeps scan provenance independent of publication on %s", async (page) => {
  for (const scenario of ["manifest", "run", "withdrawn", "missing note", "empty note"] as const) {
    const unavailable = scenario === "manifest" || scenario === "run" ? scenario : undefined;
    const doc = await render(page, (manifest, run) => {
      if (scenario === "withdrawn") {
        manifest.status = "draft";
        manifest.correctness_verified = true;
        for (const row of run.queries) row.off_matches_bq_tieout = true;
      }
      if (scenario === "missing note") delete manifest.maximum_bytes_billed_note;
      if (scenario === "empty note") manifest.maximum_bytes_billed_note = "";
    }, unavailable);
    const disclosure = doc.querySelector("[data-benchmark-bytes-note]")?.textContent;
    expect(disclosure).toMatch(/live scan volume was not captured.*dry runs/i);
    if (scenario !== "manifest" && scenario !== "withdrawn") expect(disclosure).toContain("2 TiB");
    if (scenario.endsWith("note")) expect(disclosure).toMatch(/zero bytes/i);
    expect(doc.querySelector("[data-graph-id] svg")).toBeNull();
  }
});

it("withholds homepage estimates if one comparison is missing or the evidence is withdrawn", async () => {
  for (const scenario of ["partial", "empty", "withdrawn", "wrong scale"]) {
    const doc = await render("index.html", (manifest, run) => {
      if (scenario === "withdrawn") manifest.status = "draft";
      manifest.correctness_verified = true;
      for (const row of run.queries) row.off_matches_bq_tieout = true;
      if (scenario === "partial") delete run.queries.at(-1).off_matches_bq_tieout;
      if (scenario === "empty") run.queries = [];
      if (scenario === "wrong scale") run.scale = "sf1";
    });
    expect(doc.querySelector(".proof-strip")?.textContent).not.toMatch(/\$|\d+\s*(KB|GB)/);
    expect(doc.querySelector(".cost-chart svg")).toBeNull();
  }
});

it("uses the published question and its scan estimate after every comparison passes", async () => {
  const doc = await render("index.html", (manifest, run) => {
    manifest.correctness_verified = true;
    for (const row of run.queries) row.off_matches_bq_tieout = true;
    const { chart } = manifest.graphs.find((graph: { id: string }) => graph.id === "bytes");
    chart.labels[0] = "Quarterly sales";
    chart.series[1].values[0] = 0.003;
  });
  expect(doc.querySelector(".proof-strip")?.textContent).toMatch(/Quarterly sales.*3\.0 MB/);
  expect(doc.querySelector(".cost-chart svg")?.textContent).toContain("$330");
});
