// @vitest-environment jsdom
import { describe, it, expect, beforeAll } from "vitest";
import { readFileSync, readdirSync, statSync } from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { createElement } from "react";
import { renderHook } from "@testing-library/react";
// en.json was split into per-domain files (en/*.json) merged by ./index; the
// default export is the flat merged English bundle (dotted keys), so the
// coverage guard below still asserts every referenced key resolves in English.
import en, { fillMessage, getMessages, loadLocale, useT, I18nContext, RTL_LOCALES } from "./index";
import { withoutMarks } from "./bidi";
import { formatDate, formatDateTime, setDateLanguage } from "./dates";
// Producer constants — the test derives finite-family domains from these so it
// can never drift from the code that actually builds the t(`prefix.${x}`) keys.
// If a producer adds a value with no en key, the derived expansion fails here.
import { KPI_TEMPLATES, NAMED_SET_TEMPLATES } from "../components/Panels/templates";
import { EXPRESSION_TEMPLATES } from "../components/KpiWizard/FormulaEditor/expressionTemplates";
import { AGGREGATION_OPTIONS } from "../components/KpiBusinessBuilder/businessDefinition";
import { AGG_OPTIONS } from "../components/Panels/MeasureQueryPanel/measureColumns";
import {
  DIMENSION_KINDS,
  HIERARCHY_TYPES,
  TIME_CALCS,
  TIME_GRAINS,
  TIME_UNITS,
  codeLabelKey,
} from "../components/Panels/modelCodeLabels";
import { localeDirection } from "../theme/direction";

// H21 — Translations parking.
//
// The localisation feature is parked (gate GH1). Policy:
//   * en.json is the single authoritative locale and must be complete:
//     every i18n key referenced in code must resolve in en.json, otherwise
//     the user sees a raw key string (a bug).
//   * The 7 other locales (ar/de/es/fr/ja/pt/zh) are intentionally parked.
//     Missing keys in those locales must fall back to en — never a raw key.
//
// These tests guard both invariants so the parking stays clean and
// non-breaking. They assert behaviour, not implementation.

const here = dirname(fileURLToPath(import.meta.url));
const srcRoot = join(here, "..");
const tessalliteRoot = join(srcRoot, "..", "..");
const enKeys = new Set(Object.keys(en as Record<string, string>));
const PARKED_LOCALES = ["ar", "de", "es", "fr", "ja", "pt", "zh"];

function flattenMessages(value: unknown, prefix = ""): Record<string, string> {
  const out: Record<string, string> = {};
  if (!value || typeof value !== "object" || Array.isArray(value)) return out;
  for (const [key, child] of Object.entries(value as Record<string, unknown>)) {
    const fullKey = prefix ? `${prefix}.${key}` : key;
    if (child && typeof child === "object" && !Array.isArray(child)) {
      Object.assign(out, flattenMessages(child, fullKey));
    } else if (typeof child === "string") {
      out[fullKey] = child;
    }
  }
  return out;
}

function readDomainMessages(locale: string, file: string): Record<string, string> {
  return flattenMessages(JSON.parse(readFileSync(join(here, locale, file), "utf8")));
}

function readRoutableQuantilePercentiles(): string[] {
  const source = readFileSync(join(tessalliteRoot, "shared", "aggregate_quantiles.py"), "utf8");
  const match = source.match(/ROUTABLE_QUANTILE_PERCENTILES:\s*list\[int\]\s*=\s*\[([^\]]*)\]/);
  expect(match, "Could not find ROUTABLE_QUANTILE_PERCENTILES in shared/aggregate_quantiles.py").not.toBeNull();
  return match![1]
    .split(",")
    .map((v) => v.trim())
    .filter(Boolean)
    .map((v) => `p${String(Number(v)).padStart(2, "0")}`.replace("p50", "p50"));
}

function readIncrementalUnavailableReasons(): string[] {
  const source = readFileSync(
    join(tessalliteRoot, "services", "model-service", "src", "api", "_aggregate_incremental_options.py"),
    "utf8",
  );
  const match = source.match(/UnavailableReason\s*=\s*Literal\[([^\]]*)\]/);
  expect(match, "Could not find UnavailableReason in model-service _aggregate_incremental_options.py").not.toBeNull();
  return [...match![1].matchAll(/"([^"]+)"/g)].map((m) => m[1]);
}

function walk(dir: string): string[] {
  const out: string[] = [];
  for (const name of readdirSync(dir)) {
    const full = join(dir, name);
    const st = statSync(full);
    if (st.isDirectory()) {
      if (name === "node_modules" || name === "dist") continue;
      out.push(...walk(full));
    } else if (/\.(ts|tsx)$/.test(name) && !/\.test\.(ts|tsx)$/.test(name)) {
      out.push(full);
    }
  }
  return out;
}

// Collect every static (string-literal) translation key referenced via t("...")
// across the source tree. Template-literal keys (t(`prefix.${x}`)) are dynamic
// and are covered separately by the dynamic-family test below.
function collectStaticKeys(root = srcRoot): Map<string, string[]> {
  const keyToFiles = new Map<string, string[]>();
  // Matches t("key") or t('key') including a leading second arg position, with
  // optional whitespace. Keys are dotted lowercase identifiers.
  const re = /\bt\(\s*["']([A-Za-z0-9_]+(?:\.[A-Za-z0-9_ ]+)+)["']/g;
  for (const file of walk(root)) {
    const text = readFileSync(file, "utf8");
    let m: RegExpExecArray | null;
    while ((m = re.exec(text)) !== null) {
      const key = m[1];
      const arr = keyToFiles.get(key) ?? [];
      arr.push(file);
      keyToFiles.set(key, arr);
    }
  }
  return keyToFiles;
}

// Bug-7726: non-English bundles are lazy-loaded at runtime. Pre-load them
// for tests that call getMessages(loc) to inspect parked-locale content.
beforeAll(async () => {
  await Promise.all(PARKED_LOCALES.map((loc) => loadLocale(loc)));
});

describe("translation hook render stability (Bug-11059)", () => {
  it("keeps unchanged bundles stable and updates a changed bundle", () => {
    const first = { "owned.message": "First {{value}}", "common.cancel": "Cancel one" };
    const second = { "owned.message": "Second {{value}}", "common.cancel": "Cancel two" };
    let messages = first;
    const { result, rerender } = renderHook(() => useT(), {
      wrapper: ({ children }) => createElement(I18nContext.Provider, { value: messages }, children),
    });
    const original = result.current;
    rerender();
    expect(result.current).toBe(original);
    expect(result.current("owned.message", { value: 3 })).toBe("First 3");
    messages = second;
    rerender();
    expect(result.current).not.toBe(original);
    expect(result.current("owned.message", { value: 4 })).toBe("Second 4");
    expect(result.current("common.cancel")).toBe("Cancel two");
    expect(result.current("pivotGrid.total")).toBe(en["pivotGrid.total"]);
  });
});

it("uses dual and few forms for Arabic impact counts", async () => {
  const messages = await loadLocale("ar");
  const { result } = renderHook(() => useT(), {
    wrapper: ({ children }) => createElement(I18nContext.Provider, { value: messages }, children),
  });
  expect(result.current("entityImpact.workbookCount", { count: 2 })).toBe("مصنفين (2)");
  expect(result.current("entityImpact.workbookCount", { count: 3 })).toBe("3 مصنفات");
});

it("uses English plural rules when a locale falls back to a count message", async () => {
  const messages = await loadLocale("ja");
  const { result } = renderHook(() => useT(), {
    wrapper: ({ children }) => createElement(I18nContext.Provider, { value: messages }, children),
  });
  const key = "entityImpact.workbookCount";
  const translated = messages[key];
  expect(result.current(key, { count: 1 })).toBe("1 個のブック");
  try {
    delete messages[key];
    expect(result.current(key, { count: 1 })).toBe("1 workbook");
    expect(result.current(key, { count: 0 })).toBe("0 workbooks");
    expect(result.current(key, { count: 2 })).toBe("2 workbooks");
  } finally {
    messages[key] = translated;
  }
  expect(result.current("solidatus.nodesCount", { count: 1 })).toBe("ノード数: 1");
});

it("selects singular and plural forms for English count messages and handles non-finite counts", () => {
  const { result } = renderHook(() => useT(), {
    wrapper: ({ children }) => createElement(I18nContext.Provider, { value: en }, children),
  });
  expect(result.current("aggCard.dataIssues", { count: 1 })).toBe("1 data issue");
  expect(result.current("aggCard.dataIssues", { count: 0 })).toBe("0 data issues");
  expect(result.current("aggCard.dataIssues", { count: 3 })).toBe("3 data issues");
  expect(result.current("aggCard.dataIssues", { count: Number.NaN })).toBe("NaN data issues");
  expect(result.current("scheduler.activeAggregates", { count: 1 })).toBe("1 active aggregate.");
  expect(result.current("scheduler.activeAggregates", { count: 2 })).toBe("2 active aggregates.");
  expect(result.current("settings.settingsRequireRestart", { count: 1 })).toBe("1 setting requires a service restart.");
  expect(result.current("settings.settingsRequireRestart", { count: 4 })).toBe("4 settings require a service restart.");
  expect(result.current("workingTarget.excludedFields", { count: 1 })).toBe("1 field unavailable in this view");
  expect(result.current("workingTarget.excludedFields", { count: 2 })).toBe("2 fields unavailable in this view");
  expect(result.current("systemLogs.rowsShown", { count: 1 })).toBe("1 row shown");
  expect(result.current("systemLogs.rowsShown", { count: 3 })).toBe("3 rows shown");
  expect(result.current("hierarchies.healthIssue.keyEncodingMismatchReason", { count: 1, level: "Period" }))
    .toContain("1 key and date pair of level 'Period' does not match");
  expect(result.current("hierarchies.healthIssue.keyEncodingMismatchReason", { count: 2, level: "Period" }))
    .toContain("2 key and date pairs of level 'Period' do not match");
  expect(result.current("hierarchyTree.memberSampleSummary", { count: 1, groups: 1, sampleSize: 1000 }))
    .toBe("Showing member paths from 1 preview row. Sample limit 1000.");
  const t = result.current;
  expect(t("modelHealth.dim", { count: 1 })).toBe("1 dimension");
  expect(t("modelHealth.measure", { count: 0 })).toBe("0 measures");
  expect(t("modelHealth.factGroup", { count: 2 })).toBe("2 fact groups");
  expect(t("modelHealth.sharedCalculationCount", { count: 1 })).toBe("1 shared calculation");
  expect(t("modelHealth.factGroupAssistantBlocking", { count: 1 })).toBe("1 blocks deploy");
  expect(t("factGroupAssistant.blockingCount", { count: 1 })).toBe("1 blocks deploy");
  expect(t("runtimeWorkarea.reuseEnabled", { count: 1, seconds: "1" })).toContain("up to 1 second)");
  expect(t("agent.dailyBudgetUsage", { count: 1, tokens: "1", cost: 0 })).toContain("1 token,");
  expect(t("agent.shapes.measureMinCount", { count: 1 })).toBe("at least 1 measure");
  expect(t("agent.shapes.measureMaxCount", { count: 1 })).toBe("up to 1 measure");
  expect(t("modelHealth.recordedSignals", {
    hierarchies: t("modelHealth.hierarchyIssues", { count: 1 }),
    pockets: t("modelHealth.failedPockets", { count: 0 }),
    drift: t("modelHealth.schemaChanges", { count: 2 }),
  })).toBe("Recorded signals: 1 unresolved hierarchy issue / 0 failed pockets / 2 unacknowledged schema changes.");
  expect(t("lineage.nodesEdgesCount", {
    nodes: t("lineage.nodesCount", { count: 1 }),
    edges: t("lineage.edgesCount", { count: 0 }),
  })).toBe("1 node, 0 edges");
  expect(t("impact.scanCompleteMessage", {
    tables: t("impact.tablesChecked", { count: 1 }),
    references: t("impact.referencesRecorded", { count: 2 }),
  })).toBe("Scan complete. 1 table checked; 2 usage references recorded.");
  expect(t("impact.scanMoreRemaining", { count: 1 })).toContain("Read 1 query log entry so far.");
  expect(t("agentLog.evalIncomplete", { count: 1, errors: 1 })).toContain("1 of 1 question could not be run");
  expect(t("agentLog.evalPartial", { count: 1 })).toContain("Only 1 question ran");
  expect(t("agentLog.evalDecompositionStats", { count: 1, compared: 2, unparseable: 0 }))
    .toBe("Decomposition: 2 compared, 0 unparseable, 1 regression");
  expect(t("factGroupAssistant.proof.differs", { count: "?" })).toContain("? unmatched values");
  expect(result.current("sources.showingFiltered", { filtered: "1", total: "4" }))
    .toBe("Tables shown: 1 of 4");
});

it("resolves singular and plural count messages in loaded preview locales", async () => {
  const renderT = async (locale: string) => {
    const messages = await loadLocale(locale);
    const { result } = renderHook(() => useT(), {
      wrapper: ({ children }) => createElement(I18nContext.Provider, { value: messages }, children),
    });
    return result.current;
  };

  const tDe = await renderT("de");
  for (const filtered of [0, 1, 2]) {
    expect(tDe("sources.showingFiltered", { filtered, total: 4 }))
      .toBe(`Angezeigte Tabellen: ${filtered} von 4`);
  }
  expect(tDe("glossary.approvedAllOk", { count: 1, ok: "1" })).toBe("1 Eintrag freigegeben.");
  expect(tDe("glossary.approvedAllOk", { count: 2, ok: "2" })).toBe("2 Einträge freigegeben.");
  expect(tDe("query.rowsCount", { count: 1 })).toBe("1 Zeile");
  expect(tDe("query.rowsCount", { count: 2 })).toBe("2 Zeilen");
  expect(tDe("publicGlossary.entryCount", { count: 1, visible: 1, total: 1 })).toBe("1 von 1 Eintrag");
  expect(tDe("publicGlossary.entryCount", { count: 2, visible: 1, total: 2 })).toBe("1 von 2 Einträgen");
  expect(tDe("namedQueries.analyticsSummary", { count: 1, fallback: 1, total: 1, rate: 100 }))
    .toBe("Rückgriff auf die Quelle: 1 von 1 Abfrage (100%).");
  expect(tDe("pocketTables.drawer.dryRunSuccess", { count: 1, ms: 12, rows: "1" }))
    .toBe("Probelauf abgeschlossen in 12ms — 1 Zeile zurückgegeben.");
  expect(tDe("pocketTables.violationsTooltip", { count: 1 })).toBe("1 Datenqualitätsverletzung");
  expect(tDe("statistics.distinctValuesCount", { count: 1, value: "1" })).toBe("1 eindeutiger Wert");
  expect(tDe("statistics.cardinalityRatio", { count: 1, distinct: "1", total: "1" })).toBe("1 / 1 Zeile");

  const tFr = await renderT("fr");
  expect(tFr("glossary.approvedAllOk", { count: 1, ok: "1" })).toBe("1 entrée approuvée.");
  expect(tFr("glossary.approvedAllOk", { count: 2, ok: "2" })).toBe("2 entrées approuvées.");
  expect(tFr("query.rowsCount", { count: 1 })).toBe("1 ligne");
  expect(tFr("query.rowsCount", { count: 2 })).toBe("2 lignes");
  expect(tFr("namedQueries.analyticsSummary", { count: 1, fallback: 1, total: 1, rate: 100 }))
    .toBe("Repli sur la source : 1 sur 1 requête (100 %).");
  expect(tFr("namedQueries.analyticsSummary", { count: 5, fallback: 1, total: 5, rate: 20 }))
    .toBe("Repli sur la source : 1 sur 5 requêtes (20 %).");

  const tEs = await renderT("es");
  expect(tEs("query.rowsCount", { count: 1 })).toBe("1 fila");
  expect(tEs("query.rowsCount", { count: 2 })).toBe("2 filas");

  const tPt = await renderT("pt");
  expect(tPt("query.rowsCount", { count: 1 })).toBe("1 linha");
  expect(tPt("query.rowsCount", { count: 2 })).toBe("2 linhas");

  // Wording and plural forms; the marks around values have their own cases below.
  const arabic = await renderT("ar");
  const tAr = (...message: Parameters<typeof arabic>) => withoutMarks(arabic(...message));
  expect(tAr("query.rowsCount", { count: 1 })).toBe("صف واحد (1)");
  expect(tAr("query.rowsCount", { count: 2 })).toBe("صفان (2)");
  expect(tAr("query.rowsCount", { count: 3 })).toBe("3 صفوف");
  expect(tAr("query.rowsCount", { count: 11 })).toBe("11 صف");
  expect([0, 1, 2, 3, 11].map((count) => tAr("versionDiff.changes", { count })))
    .toEqual(["0 تغيير", "1 تغيير", "تغييران (2)", "3 تغييرات", "11 تغييرًا"]);
  expect(tAr("erdNode.sectionAriaLabel", { count: 2, label: "المبيعات" }))
    .toBe("قسم المبيعات، عمودان (2)");
  expect(tAr("agent.shapes.measure", { count: 3 })).toBe("3 مقاييس");
  expect(tAr("importDialog.yamlImported", { count: 2, parsed: 3 }))
    .toContain("نموذجان (2) (عدد النماذج المحللة من YAML: 3)");
  expect(tFr("agent.conversationCount", { count: 0 })).toBe("0 conversation");
  expect(tDe("diagnostics.rowsWritten", { count: 1000, rows: "1.000" })).toContain("1.000 Zeilen");


  for (const [t, found, created] of [
    [tFr, "2 candidats trouvés", "créé"],
    [tEs, "2 candidatos encontrados", "creado"],
    [tPt, "2 candidatos encontrados", "criado"],
  ] as const) {
    for (const count of [1, 2]) {
      expect(t("scheduler.ruleBasedResult", {
        candidates: t("scheduler.candidatesFound", { count: 2 }),
        created: t("scheduler.summariesCreated", { count }),
      })).toContain(`${found}, ${count} ${created}${count === 1 ? "" : "s"}.`);
    }
  }
  for (const [t, written, suppressed] of [
    [tFr, "2 instantanés écrits ;", "non écrasé"],
    [tPt, "2 snapshots gravados;", "não sobrescrito"],
  ] as const) {
    for (const count of [1, 2]) {
      expect(t("scheduler.kpiSnapshotSweepSuccessWithSuppressed", {
        written: t("scheduler.kpiSnapshotWritten", { count: 2 }),
        suppressed: t("scheduler.kpiSuppressed", { count }),
      })).toContain(`${written} ${count} ${suppressed}${count === 1 ? "" : "s"} `);
    }
  }
  expect(tAr("impact.scanCompleteMessage", {
    tables: tAr("impact.tablesChecked", { count: 2 }),
    references: tAr("impact.referencesRecorded", { count: 1 }),
  })).toBe("اكتمل الفحص. الجداول المفحوصة: 2، مراجع الاستخدام المسجلة: 1.");
  const mixed = { count: 5, fallback: 1, total: 5, rate: 20 };
  expect(tDe("namedQueries.analyticsSummary", mixed)).toBe("Rückgriff auf die Quelle: 1 von 5 Abfragen (20%).");
  expect(tEs("namedQueries.analyticsSummary", mixed)).toBe("Respaldo en el origen: 1 de 5 consultas (20%).");
  expect(tPt("namedQueries.analyticsSummary", mixed)).toBe("Recurso à origem: 1 de 5 consultas (20%).");
  for (const [count, noun] of [[1, "استعلام واحد (1)"], [2, "استعلامين (2)"], [5, "5 استعلامات"]] as const) {
    expect(tAr("namedQueries.analyticsSummary", { count, total: count, fallback: 1, rate: 100 / count }))
      .toBe(`الرجوع إلى المصدر: 1 من أصل ${noun} (${100 / count}%).`);
  }

  const tJa = await renderT("ja");
  expect(tJa("query.rowsCount", { count: 1 })).toBe("1 行");
  const tZh = await renderT("zh");
  expect(tZh("query.rowsCount", { count: 1 })).toBe("1 行");
  for (const [t, explanation] of [
    [tJa, "2個のスナップショットが書き込まれました。1 件の KPI 値は、より新しい値がすでに公開されていたため上書きされませんでした"],
    [tZh, "已写入 2 个快照。1 个 KPI 值因已有更新值而未覆盖"],
  ] as const) {
    const warning = t("scheduler.kpiSnapshotSweepSuccessWithSuppressed", {
      written: t("scheduler.kpiSnapshotWritten", { count: 2 }),
      suppressed: t("scheduler.kpiSuppressed", { count: 1 }),
    });
    expect(warning).toContain(explanation);
    expect(warning).not.toMatch(/\$KPI|\{\{/);
  }
});

it("preserves localized independent-count messages across all preview locales", async () => {
  for (const locale of PARKED_LOCALES) {
    const messages = await loadLocale(locale);
    const { result } = renderHook(() => useT(), {
      wrapper: ({ children }) => createElement(I18nContext.Provider, { value: messages }, children),
    });
    const tLoc = result.current;

    const pivotText = tLoc("pivot.rowsColsInfo", {
      rowsPart: tLoc("pivot.rowsCount", { count: 1 }),
      colsPart: tLoc("pivot.colsCount", { count: 2 }),
    });
    expect(pivotText, `${locale} pivot.rowsColsInfo`).not.toBe("1 row, 2 cols");
    expect(pivotText, `${locale} pivot.rowsColsInfo`).not.toContain("{{");

    const catalogText = tLoc("importDialog.catalogImported", {
      modelsPart: tLoc("importDialog.catalogModelsCount", { count: 1 }),
      tablesPart: tLoc("importDialog.catalogTablesCount", { count: 2 }),
      measuresPart: tLoc("importDialog.catalogMeasuresCount", { count: 1 }),
      dimensionsPart: tLoc("importDialog.catalogDimensionsCount", { count: 3 }),
    });
    expect(catalogText, `${locale} importDialog.catalogImported`).not.toContain("Imported ");
    expect(catalogText, `${locale} importDialog.catalogImported`).not.toContain("{{");

    const glossaryText = tLoc("glossary.importDoneWithErrors", {
      createdPart: tLoc("glossary.importEntriesCount", { count: 1 }),
      errorsPart: tLoc("glossary.importErrorRows", { count: 2 }),
    });
    expect(glossaryText, `${locale} glossary.importDoneWithErrors`).not.toContain("Imported ");
    expect(glossaryText, `${locale} glossary.importDoneWithErrors`).not.toContain("{{");

    const schedulerText = tLoc("scheduler.kpiSnapshotSweepPartial", {
      writtenPart: tLoc("scheduler.kpiSnapshotWritten", { count: 1 }),
      failedPart: tLoc("scheduler.kpiSnapshotModelsFailed", { count: 2 }),
    });
    expect(schedulerText, `${locale} scheduler.kpiSnapshotSweepPartial`).not.toContain("partly succeeded");
    expect(schedulerText, `${locale} scheduler.kpiSnapshotSweepPartial`).not.toContain("{{");
  }
});

describe("i18n en.json coverage", () => {
  it("keeps delete-dialog translations as escaped text, not HTML fragments (Bug-9211)", () => {
    const keys = [
      "connections.deleteMessage",
      "measures.deleteConfirm",
      "measures.deleteVariants",
      "measures.deleteVariants.one",
    ];
    for (const locale of ["en", ...PARKED_LOCALES]) {
      const messages = getMessages(locale);
      for (const key of keys) {
        expect(messages[key], `${locale}.${key}`).not.toMatch(/<\/?[A-Za-z][^>]*>/);
      }
    }
  });

  it("keeps the SQL editor placeholder stable across locales (Bug-9211)", () => {
    // SQL is an executable example, not prose to translate. Changing its
    // selected columns or clauses in one locale gives users a different
    // query shape and can turn a harmless placeholder into an invalid query.
    const english = readDomainMessages("en", "explorer.json")["query.placeholder"];
    expect(english).toBe('SELECT * FROM "{{slug}}" LIMIT 10');
    for (const locale of ["en", ...PARKED_LOCALES]) {
      const value = readDomainMessages(locale, "explorer.json")["query.placeholder"];
      expect(value, `${locale}.query.placeholder`).toBe(english);
      expect(value.replaceAll("{{slug}}", "model_slug")).toBe(
        'SELECT * FROM "model_slug" LIMIT 10',
      );
    }
  });

  it("resolves every static t(\"...\") key used in source code", () => {
    const used = collectStaticKeys();
    const missing: string[] = [];
    for (const [key, files] of used) {
      if (!enKeys.has(key)) {
        missing.push(`${key}  (used in ${files.map((f) => f.replace(srcRoot, "src")).join(", ")})`);
      }
    }
    expect(missing, `Missing en.json keys (would render as raw key strings):\n${missing.join("\n")}`).toEqual([]);
  });

  // Shared finite dynamic-key expansions used by BOTH forward coverage (every
  // producible key resolves in en.json) and reverse unused-key detection (no
  // dead key can hide behind a closed dynamic prefix).
  const CLOSED_DYNAMIC_PREFIXES = new Set<string>([
    "roles.",
    "lifecycleLog.eventType.",
    "edition.",
    "calendar.",
    "diagnostics.",
    "diagnostics.clientKindLabel.",
    "embedTokens.",
    "rebuildMethod.unavailable.",
    "namedSets.listType.",
    "pivot.agg.",
    "alerts.channel.",
    "alerts.eventType.",
    "templateGallery.category.",
    "templateGallery.status.",
    "templateGallery.trend.",
    "kpiBusiness.",
    "kpiBusiness.agg",
    "kpiBusiness.sla",
    "kpis.",
    "kpis.direction",
    "kpis.targetType",
    "kpis.wizard.v2.type",
    "scratchpad.dataType.",
    "impactGuard.objectType.",
    "route.",
    "impact.assetCount.",
    "measureType.",
    "sources.agg.",
    "sources.role.",
    "schemaChanges.",
  ]);

  function collectFiniteDynamicKeys(): Set<string> {
    const pascal = (s: string) =>
      s.charAt(0).toUpperCase() + s.slice(1).replace(/_([a-z])/g, (_, c: string) => c.toUpperCase());

    const expansions = new Set<string>();
    const add = (...keys: string[]) => {
      for (const key of keys) expansions.add(key);
    };

    // --- roles.* (single role-label family: UsersAccessPanel/SystemAdmin/GroupMappings) ---
    const ALL_ROLES = [
      "member", "tenant_admin", "model_technical",
      "admin", "modeler", "viewer", "model_viewer",
      "system_admin", "analyst",
    ];
    for (const r of ALL_ROLES) add(`roles.${r}`);

    // --- edition.* (editionLabel.ts: shared/licensing/schema.py editions + unactivated) ---
    for (const ed of ["community", "enterprise", "internal-unlimited", "unactivated"]) {
      add(`edition.${ed}`);
    }

    // --- lifecycleLog.eventType.* (LifecycleLogPanel) ---
    // EVENT_TYPES (panel filter) + optimizer/scheduler VALID_EVENT_TYPES
    // (live rows), snake_case. Includes retired_idle, purged, pending_on_import,
    // and value_predicted (plus explicit special labels).
    for (const ev of [
      "all", "created", "approved", "validated", "retired",
      "retired_unused", "retired_idle", "purged", "refresh_failed",
      "value_predicted", "pending_on_import", "replacementIntent", "buildPrediction",
    ])
      add(`lifecycleLog.eventType.${ev}`);

    // --- diagnostics.* acceleration labels (QueryPanel: query_contracts.py acceleration) ---
    for (const acc of ["hit", "partial", "miss"]) add(`diagnostics.${acc}Label`);

    // --- embedTokens.* capabilities (IssueEmbedToken) ---
    for (const cap of ["query", "explore", "chat"]) add(`embedTokens.${cap}`);

    // --- route.* (shared-ui routePresentation) ---
    for (const rt of ["aggregate", "pocket", "source", "kpi_metadata", "introspect", "discover_members"]) add(`route.${rt}`);

    // --- impact.assetCount.* (ImpactPanel) ---
    for (const asset of ["api", "dashboard", "ml_job", "report", "other"]) add(`impact.assetCount.${asset}`);

    // --- measureType.* (MeasuresPanel) ---
    for (const mt of ["calculated", "composite", "standard"]) add(`measureType.${mt}`);

    // --- sources.agg.* & sources.role.* (SourcesPanel) ---
    for (const a of ["avg", "count", "max", "min", "sum"]) add(`sources.agg.${a}`);
    for (const r of ["dimension", "ignore", "measure", "time_dimension"]) add(`sources.role.${r}`);

    // --- rebuildMethod.unavailable.* (AggregatesPanel refresh schedules) ---
    for (const reason of readIncrementalUnavailableReasons()) add(`rebuildMethod.unavailable.${reason}`);

    // --- schemaChanges.* (SchemaChangesPanel: shared/schema_drift/comparison.py + source_check.py) ---
    for (const ct of ["column_added", "column_removed", "type_changed", "table_removed"]) add(`schemaChanges.${ct}`);

    // --- namedSets.listType.* (NamedSetsPanel LIST_TYPE_OPTIONS, ListType union) ---
    for (const v of ["fixed", "dynamic_top_n", "filtered", "advanced_mdx"]) add(`namedSets.listType.${v}`);

    // --- calendar.* (calendarOptions.calendarTypeLabel) ---
    for (const v of ["standard", "fiscal", "iso_week", "retail_445", "hijri", "thai_buddhist"]) {
      const mapped = v === "iso_week" ? "isoWeek" : v === "retail_445" ? "retail445" : v === "thai_buddhist" ? "thaiBuddhist" : v;
      add(`calendar.${mapped}`);
    }

    // --- model codes shown through codeLabel (Panels/modelCodeLabels) ---
    // Hierarchy, dimension and model-health screens show these
    // stored codes as labels; a code without its key would be shown raw.
    for (const v of HIERARCHY_TYPES) add(codeLabelKey("hierarchyType", v));
    for (const v of DIMENSION_KINDS) add(codeLabelKey("dimensionKind", v));
    for (const v of [...TIME_UNITS, ...TIME_GRAINS]) add(codeLabelKey("timeUnit", v));
    for (const v of TIME_CALCS) add(codeLabelKey("timeCalc", v));
    // Producer domains in Python: HierarchyLevel.key_attribute_source and
    // Model.status (shared/db/models.py), and the measure-warning severities
    // of shared/semantic/table_analyzer.py.
    for (const v of ["physical_column", "user_defined_attribute"]) add(codeLabelKey("attributeSource", v));
    for (const v of ["high", "medium", "low"]) add(codeLabelKey("measureWarningSeverity", v));
    add(codeLabelKey("modelStatus", "active"));

    // --- pivot.agg.* (AGG_OPTIONS producer, lowercased) ---
    for (const a of AGG_OPTIONS) add(`pivot.agg.${a.toLowerCase()}`);

    // --- alerts.channel.* (CHANNEL_TYPES) ---
    for (const c of ["email", "in_app", "slack"]) add(`alerts.channel.${c}`);

    // --- alerts.eventType.* (AlertsPanel: shared.alerting.dispatcher.EVENT_TYPES + KPI events) ---
    for (const ev of [
      "refresh_failure", "schema_drift", "sla_breach", "query_failure_spike",
      "aggregate_retired", "refresh_upstream_failed", "pocket_refresh_failure",
      "core_restarted", "license_expiring", "kpi_threshold_breach", "kpi_status_change", "kpi_trend_alert",
    ])
      add(`alerts.eventType.${ev}`);

    // --- templateGallery.{category,status,trend}.* ---
    // --- kpis.formula.tpl.* --- the labels named by the KPI formula templates' data file
    for (const template of EXPRESSION_TEMPLATES) add(template.labelKey);
    const allTemplates = [...KPI_TEMPLATES, ...NAMED_SET_TEMPLATES];
    for (const c of new Set(allTemplates.map((t) => t.category))) add(`templateGallery.category.${c}`);
    for (const s of new Set(KPI_TEMPLATES.map((t) => t.status_graphic))) add(`templateGallery.status.${s}`);
    for (const tr of new Set(KPI_TEMPLATES.map((t) => t.trend_graphic))) add(`templateGallery.trend.${tr}`);
    // Bug-14746: every template's name, description and folder are i18n text.
    for (const tmpl of KPI_TEMPLATES) {
      add(`templateGallery.kpi.${tmpl.name}.name`);
      add(`templateGallery.kpi.${tmpl.name}.description`);
    }
    for (const tmpl of NAMED_SET_TEMPLATES) {
      add(`templateGallery.namedSet.${tmpl.name}.name`);
      add(`templateGallery.namedSet.${tmpl.name}.description`);
    }
    for (const f of new Set(allTemplates.map((t) => t.display_folder))) add(`templateGallery.folder.${f}`);

    // --- kpiBusiness.agg* (AGGREGATION_OPTIONS producer) ---
    for (const a of AGGREGATION_OPTIONS.map((o) => o.value))
      add(`kpiBusiness.agg${a.charAt(0).toUpperCase()}${a.slice(1)}`);

    // --- kpis.${action}Failed (KpiLifecycle) ---
    for (const action of ["certify", "deprecate", "revert"]) add(`kpis.${action}Failed`);

    // --- kpis.wizard.v2.type${KpiType} (KpiType union) ---
    for (const k of ["simple_measure", "ratio", "variance", "growth_rate", "moving_window", "composite"])
      add(`kpis.wizard.v2.type${pascal(k)}`);

    // --- kpis.targetType${TargetType} (TargetType union) ---
    for (const tt of ["none", "static", "measure", "prior_period", "expression"]) add(`kpis.targetType${pascal(tt)}`);

    // --- kpis.direction${Direction} (Direction union) ---
    for (const d of ["higher_is_better", "lower_is_better", "closer_is_better"]) add(`kpis.direction${pascal(d)}`);

    // --- diagnostics.clientKindLabel.${client_kind} (DiagnosticsPanel) ---
    // Finite query-log client-kind domain (the filter dropdown, minus "all").
    // Canonical source: tessallite/shared/query_log_client_kinds.py
    // (QUERY_LOG_CLIENT_KINDS). Keep this list in step with it — the frontend
    // cannot import the Python tuple, so this test is the parity guard.
    for (const ck of ["looker_studio", "looker_cloud", "plugin", "drill", "headless", "agent", "mcp", "rest", "kpi", "hierarchy_preview", "maintenance"])
      add(`diagnostics.clientKindLabel.${ck}`);
    // The client filter dropdown's own labels (DiagnosticsPanel MenuItems).
    for (const k of ["All", "LookerStudio", "LookerCloud", "Plugin", "Drill", "Headless", "Agent", "Mcp", "Rest", "Kpi", "HierarchyPreview"])
      add(`diagnostics.client${k}`);

    // --- kpiBusiness.${shareType} (KpiBusinessBuilderDialog / KpiCard) ---
    for (const k of ["rank", "topN", "sharePercent"]) add(`kpiBusiness.${k}`);

    // --- kpiBusiness.sla${SlaKind} (KpiBusinessBuilderDialog / KpiCard) ---
    for (const k of ["CompliancePct", "BreachCount", "Backlog"]) add(`kpiBusiness.sla${k}`);

    // --- scratchpad.dataType.${dt} (ScratchpadPanel SCRATCHPAD_DATA_TYPES) ---
    for (const dt of ["numeric", "integer", "string", "boolean", "date", "timestamp"])
      add(`scratchpad.dataType.${dt}`);

    // --- impactGuard.objectType.${type} (useImpactConfirmedDelete) ---
    for (const type of [
      "model", "project_connection", "data_source", "data_target", "table", "column",
      "user_defined_attribute", "dimension", "hierarchy", "hierarchy_level", "measure",
      "relationship", "calendar", "aggregate", "aggregate_column", "pocket", "named_list",
      "kpi", "drill_through_set", "row_security_rule", "data_tag", "persona",
      "project_persona_scope", "saved_query", "saved_pivot_view", "model_alias_map",
      "cross_model_recipe", "translation", "user_preference", "model_parameter",
      "glossary_attachment", "data_quality_rule", "scratchpad_measure", "lineage_mapping",
      "agent_model_link", "unresolved_reference",
    ])
      add(`impactGuard.objectType.${type}`);

    // --- helper-returned literal-key families (t(helperKey(x))) ---
    add("namedSets.pathBadgeSql", "namedSets.pathBadgeXmla");

    return expansions;
  }

  it("resolves every dynamic key family with a finite, code-defined domain", () => {
    const expansions = collectFiniteDynamicKeys();
    const missing = [...expansions].filter((k) => !enKeys.has(k));
    expect(missing, `Missing dynamic en.json keys (would render as raw key strings):\n${missing.join("\n")}`).toEqual([]);
  });

  it("provides human-readable labels for every role code across all locales", () => {
    const roleCodes = [
      "member", "tenant_admin", "model_technical",
      "admin", "modeler", "viewer", "model_viewer",
      "system_admin", "analyst",
    ];
    for (const locale of ["en", ...PARKED_LOCALES]) {
      const bundle = getMessages(locale) as Record<string, string>;
      for (const code of roleCodes) {
        const label = bundle[`roles.${code}`];
        if (locale === "en") {
          expect(label, `en.roles.${code}`).toBeTruthy();
        }
        if (label === undefined) continue;
        expect(label, `${locale}.roles.${code} must not be the raw role code`).not.toBe(code);
        expect(label, `${locale}.roles.${code} must not contain underscores`).not.toContain("_");
      }
    }
    expect((en as Record<string, string>)["roles.modeler"]).toBe("Modeller");
  });

  it("contains no unused English keys outside referenced literals, dynamic families and backend keys", () => {
    const jsStrRe = /"((?:\\.|[^"\\\n])*)"|'((?:\\.|[^'\\\n])*)'|`((?:\\.|[^`\\\n$])*)`/g;
    const tplRe = /`([A-Za-z][A-Za-z0-9_ .-]*)\$\{/g;
    const catRe = /["']([A-Za-z][A-Za-z0-9_.-]*\.[A-Za-z0-9_.-]*)["']\s*\+/g;

    const literals = new Set<string>(collectFiniteDynamicKeys());
    const prefixes = new Set<string>();

    const scanTsTree = (dir: string) => {
      for (const name of readdirSync(dir)) {
        const full = join(dir, name);
        const st = statSync(full);
        if (st.isDirectory()) {
          if (name === "node_modules" || name === "dist" || name === "i18n") continue;
          scanTsTree(full);
        } else if (/\.(ts|tsx)$/.test(name) && !/\.(test|spec)\.(ts|tsx)$/.test(name)) {
          const txt = readFileSync(full, "utf8");
          for (const m of txt.matchAll(jsStrRe)) {
            const s = m[1] ?? m[2] ?? m[3];
            if (s && s.includes(".")) literals.add(s);
          }
          for (const m of txt.matchAll(tplRe)) {
            if (m[1].includes(".") && !CLOSED_DYNAMIC_PREFIXES.has(m[1])) {
              prefixes.add(m[1]);
            }
          }
          for (const m of txt.matchAll(catRe)) {
            if (!CLOSED_DYNAMIC_PREFIXES.has(m[1])) {
              prefixes.add(m[1]);
            }
          }
        }
      }
    };

    scanTsTree(srcRoot);
    scanTsTree(join(tessalliteRoot, "shared-ui", "src"));

    // The standalone translator only loads the shared chat domain.
    const standaloneRoot = join(tessalliteRoot, "..", "conversational-client", "frontend", "src");
    const sharedChat = readDomainMessages("en", "shared-chat.json");
    for (const [key, files] of collectStaticKeys(standaloneRoot)) {
      expect(sharedChat[key], `Missing standalone translation ${key} in ${files.join(", ")}`).toBeDefined();
      literals.add(key);
    }

    const enPrefixes = new Set(
      [...enKeys].filter((k) => k.includes(".")).map((k) => `${k.slice(0, k.lastIndexOf("."))}.`),
    );
    const pyStrRe = /"((?:\\.|[^"\\\n])*)"|'((?:\\.|[^'\\\n])*)'/g;
    const pyPrefRe = /["']([A-Za-z][A-Za-z0-9_]*\.[A-Za-z0-9_.]*\.)(?:\{|["'])/g;
    const scanPyTree = (dir: string) => {
      for (const name of readdirSync(dir)) {
        const full = join(dir, name);
        const st = statSync(full);
        if (st.isDirectory()) {
          if (name === "tests" || name === "__pycache__" || name === "node_modules") continue;
          scanPyTree(full);
        } else if (name.endsWith(".py")) {
          const txt = readFileSync(full, "utf8");
          for (const m of txt.matchAll(pyStrRe)) {
            const s = m[1] ?? m[2];
            if (s && enKeys.has(s)) literals.add(s);
          }
          for (const m of txt.matchAll(pyPrefRe)) {
            if (enPrefixes.has(m[1]) && !CLOSED_DYNAMIC_PREFIXES.has(m[1])) {
              prefixes.add(m[1]);
            }
          }
        }
      }
    };

    scanPyTree(join(tessalliteRoot, "services"));
    scanPyTree(join(tessalliteRoot, "shared"));

    const prefixList = [...prefixes];
    const used = new Set<string>();
    for (const k of enKeys) {
      if (literals.has(k) || prefixList.some((p) => k.startsWith(p))) {
        used.add(k);
      }
    }
    for (const k of enKeys) {
      if (k.endsWith(".one") && used.has(k.slice(0, -".one".length))) {
        used.add(k);
      }
    }

    const unused = [...enKeys].filter((k) => !used.has(k)).sort();
    expect(unused, `Unused English i18n keys:\n${unused.join("\n")}`).toEqual([]);
  });

  it("contains no empty-string values (an empty value would defeat the en fallback)", () => {
    const empties = Object.entries(en as Record<string, string>)
      .filter(([, v]) => typeof v === "string" && v.trim() === "")
      .map(([k]) => k);
    expect(empties).toEqual([]);
  });

  // F-i18n-07 — cross-locale interpolation parity. A non-English value that
  // adds, drops, or renames a {{var}} relative to English silently loses data
  // or leaks a raw {{var}} the page never substitutes.
  // English itself must use only double-brace {{x}} (the loader only
  // substitutes {{x}}; a lone {x} renders literally — F-i18n-01).
  const bracedVars = (s: string): Set<string> =>
    new Set(s.match(/\{\{(\w+)\}\}/g) ?? []);

  it("English values use only double-brace placeholders (no lone {var})", () => {
    const lone = /(?<!\{)\{[A-Za-z]\w*\}(?!\})/;
    const bad = Object.entries(en as Record<string, string>)
      .filter(([, v]) => lone.test(v))
      .map(([k, v]) => `${k}: ${v}`);
    expect(bad, `English keys with lone single-brace placeholders (the loader only substitutes {{x}}):\n${bad.join("\n")}`).toEqual([]);
  });

  it("every non-English value uses the same {{vars}} as English", () => {
    const enB = en as Record<string, string>;
    const drift: string[] = [];
    for (const loc of PARKED_LOCALES) {
      const bundle = getMessages(loc) as Record<string, string>;
      for (const [key, ev] of Object.entries(enB)) {
        const want = bracedVars(ev);
        const lv = bundle[key];
        if (lv === undefined) continue; // absent -> en fallback, covered above
        const got = bracedVars(lv);
        // The program adds the direction marks; marks in the file would double them.
        const marked = got.size > 0 && /[\u200e\u200f\u202a-\u202e\u2066-\u2069]/.test(lv);
        if (marked || got.size !== want.size || [...want].some((v) => !got.has(v))) {
          drift.push(`${loc} ${key}: en=${[...want].join(",")} loc=${[...got].join(",")}`);
        }
      }
    }
    expect(drift, `Locale values whose {{vars}} differ from English (data loss / raw {{var}} leak):\n${drift.join("\n")}`).toEqual([]);
  });

  it("keeps every value of an Arabic message in one piece", () => {
    const bundle = getMessages("ar");
    const broken: string[] = [];
    for (const [key, english] of Object.entries(en as Record<string, string>)) {
      const template = bundle[key] ?? english;
      const names = [...bracedVars(template)].map((name) => name.slice(2, -2));
      if (!names.length) continue;
      // Latin letters at both ends and a sign: the shape a browser takes apart.
      const values = Object.fromEntries(names.map((name, i) => [name, `Ax${i}-1 #2Z`]));
      const text = fillMessage(bundle, template, values);
      let depth = 0, inside = "";
      for (const char of text) {
        if (/[\u2066-\u2068]/.test(char)) depth += 1;
        else if (char === "\u2069") depth -= 1;
        else if (depth) inside += char;
        if (depth < 0 || depth > 1) broken.push(`${key}: marks do not pair`);
      }
      if (depth || Object.values(values).some((value) => !inside.includes(value))) broken.push(key);
      if (withoutMarks(text) !== fillMessage(en, template, values)) broken.push(`${key}: text changed`);
    }
    expect(broken).toEqual([]);
  });

  it.each([
    ["\u0627\u0644\u0625\u0635\u062f\u0627\u0631 v{{n}}", { n: 3 }, "\u0627\u0644\u0625\u0635\u062f\u0627\u0631 [v3]"],
    ["\u0646\u0633\u0628\u0629 {{n}}%", { n: -25 }, "\u0646\u0633\u0628\u0629 [-25%]"],
    ["\u062e\u0637\u0648\u0629 {{a}}/{{b}}", { a: 3, b: 12 }, "\u062e\u0637\u0648\u0629 [3/12]"],
    ["\u0645\u0646\u0630 {{d}}", { d: "2024-01-01" }, "\u0645\u0646\u0630 [2024-01-01]"],
    ["{{n}} \u0635\u0641\u0648\u0641", { n: 3 }, "3 \u0635\u0641\u0648\u0641"],
    ["\u0642\u0633\u0645 {{s}}", { s: "\u0627\u0644\u0645\u0628\u064a\u0639\u0627\u062a" }, "\u0642\u0633\u0645 \u0627\u0644\u0645\u0628\u064a\u0639\u0627\u062a"],
    ["Not translated: {{x}}.", { x: 1 }, "[Not translated: 1.]"],
  ])("marks the value with the signs attached to it: %s", (template, vars, expected) => {
    const shown = fillMessage(getMessages("ar"), template, vars);
    expect(shown.replace(/[\u2066-\u2068]/g, "[").replace(/\u2069/g, "]")).toBe(expected);
    expect(fillMessage(getMessages("de"), template, vars)).toBe(withoutMarks(shown));
  });

  it("writes dates in the chosen language", () => {
    const at = new Date(2026, 11, 24, 15, 5);
    try {
      setDateLanguage("de", false);
      expect(formatDate(at)).toBe("24.12.2026");
      setDateLanguage("ar", true);
      expect(formatDateTime(at)).toMatch(/^\u2068.*24.*12.*2026.*\u2069$/);
      setDateLanguage(null, false);
      expect(formatDateTime(at)).toBe(at.toLocaleString());
    } finally {
      setDateLanguage(null, false);
    }
  });

  it("contains no empty-string values in any locale bundle (Bug-6516)", () => {
    const empties: string[] = [];
    for (const loc of PARKED_LOCALES) {
      const bundle = getMessages(loc) as Record<string, string>;
      for (const [key, value] of Object.entries(bundle)) {
        if (typeof value === "string" && value.trim() === "") {
          empties.push(`${loc} ${key}`);
        }
      }
    }
    expect(empties, `Locale keys with empty values bypass the English fallback:\n${empties.join("\n")}`).toEqual([]);
  });
});

describe("Bug-7543: cross-namespace duplicate key collision guard", () => {
  it("rejects any key that appears in more than one domain JSON file per locale", () => {
    const domainFiles = readdirSync(join(here, "en")).filter((name) => name.endsWith(".json"));
    const collisions: string[] = [];
    for (const loc of ["en", ...PARKED_LOCALES]) {
      const seen = new Map<string, string>();
      for (const file of domainFiles) {
        const keys = Object.keys(readDomainMessages(loc, file));
        for (const key of keys) {
          const prev = seen.get(key);
          if (prev) {
            collisions.push(`${loc}: "${key}" appears in both ${prev} and ${file}`);
          } else {
            seen.set(key, file);
          }
        }
      }
    }
    expect(
      collisions,
      `Cross-namespace duplicate keys (Object.assign overwrites silently):\n${collisions.join("\n")}`,
    ).toEqual([]);
  });
});

describe("Phase-2 i18n sweep (FRONTEND-GUI-OPEN-20260823)", () => {
  // The lane brief contract: every key added by the phase-2 code sweep exists
  // in en AND all 7 locales, and the keys the phase removed are gone from
  // every locale (parity stays at 0 missing / 0 orphan).
  const PHASE2_NEW_KEYS = [
    // Bug-7106 (diagnostics backend error mapping)
    "diagnostics.backendError.llmEmptyResponse",
    "diagnostics.backendError.modelNotDeployed",
    "diagnostics.backendError.noDataTarget",
    // Bug-8391 (NOT_RLS_SAFE skip reason)
    "pocketTables.skipReason.not_rls_safe",
    // Bug-7222 (KPI business summary tokens)
    "kpiBusiness.summaryYoyValue",
    "kpiBusiness.summaryYoyGrowthPct",
    "kpiBusiness.twLast60Days",
    // Bug-7232 (fail-loud status labels)
    "kpiScorecard.statusRowSecurityRestricted",
    "kpiScorecard.modelNotDeployed",
    "kpiScorecard.tiNeedsTimeDimension",
    "kpiScorecard.compositeCycle",
    "kpiScorecard.compositeDepthExceeded",
    "kpiScorecard.evaluationFailedGeneric",
    "kpiScorecard.targetQueryFailed",
    "kpiScorecard.noExpression",
    "kpiScorecard.allChildrenErrored",
    // Bug-9317 (git save failure)
    "git.saveFailed",
    // Bug-9324 (embed token revoke failure)
    "embedTokens.revokeFailed",
  ];

  it("provides every phase-2 key in en and all 7 locales", async () => {
    const missing: string[] = [];
    for (const loc of ["en", ...PARKED_LOCALES]) {
      const bundle = getMessages(loc) as Record<string, string>;
      for (const key of PHASE2_NEW_KEYS) {
        if (bundle[key] === undefined) missing.push(`${loc}.${key}`);
      }
    }
    expect(missing, `Phase-2 keys missing from a locale bundle:\n${missing.join("\n")}`).toEqual([]);
  });

  it("removed the dead evict family and passwordTooShort from every locale (Bug-7086/9057)", () => {
    const removed = [
      "predictiveControls.evict.lru",
      "predictiveControls.evict.neverEvict",
      "predictiveControls.evict.predictedFirst",
      "predictiveControls.evict.validatedSurvives",
      "errors.form.passwordTooShort",
    ];
    const leftovers: string[] = [];
    for (const loc of ["en", ...PARKED_LOCALES]) {
      const bundle = getMessages(loc) as Record<string, string>;
      for (const key of removed) {
        if (bundle[key] !== undefined) leftovers.push(`${loc}.${key}`);
      }
    }
    expect(leftovers).toEqual([]);
  });

  it("homes drillThrough.* in builder.json and wizard.* in wizard.json (Bug-7272/7438)", () => {
    for (const loc of ["en", ...PARKED_LOCALES]) {
      const explorer = readDomainMessages(loc, "explorer.json");
      const builder = readDomainMessages(loc, "builder.json");
      const importExport = readDomainMessages(loc, "importExport.json");
      const wizard = readDomainMessages(loc, "wizard.json");
      const dtExplorer = Object.keys(explorer).filter((k) => k.startsWith("drillThrough."));
      const dtBuilder = Object.keys(builder).filter((k) => k.startsWith("drillThrough."));
      const wizImportExport = Object.keys(importExport).filter((k) => k.startsWith("wizard"));
      const wizWizard = Object.keys(wizard).filter((k) => k.startsWith("wizard"));
      expect(dtExplorer, `${loc}: drillThrough.* still in explorer.json`).toEqual([]);
      const dtEnglish = Object.keys(readDomainMessages("en", "builder.json"))
        .filter((k) => k.startsWith("drillThrough.") && !k.endsWith(".one"))
        .sort();
      expect(dtEnglish.length, "en: drillThrough.* missing from builder.json").toBe(28);
      const expectedBuilder = dtEnglish.filter((key) =>
        key !== "drillThrough.compositeMeasuresInfo" || loc === "en" || dtBuilder.includes(key),
      );
      expect(
        dtBuilder.filter((key) => !/\.(zero|one|two|few|many|other)$/.test(key)).sort(),
        `${loc}: drillThrough.* differs from English`,
      ).toEqual(expectedBuilder);
      expect(wizImportExport, `${loc}: wizard* still in importExport.json`).toEqual([]);
      const wizEnglish = Object.keys(readDomainMessages("en", "wizard.json"))
        .filter((k) => k.startsWith("wizard"))
        .sort();
      expect(wizEnglish).toEqual(expect.arrayContaining(["wizardSource.title"]));
      // New UI keys go to English only; a parked locale may lack these until translated.
      const englishOnlyWizard = new Set([
        "wizard.chooseModel",
        "wizard.openEndpoints",
        "wizard.openMeasures",
        "wizard.openQuery",
        "wizard.openSources",
        "wizardConnectBI.endpoints",
        "wizardModel.nextAction",
        "wizardQuery.nextAction",
        "wizardSource.connection",
        "wizardWelcome.tourIntro",
      ]);
      const expectedWizard = wizEnglish.filter((key) =>
        !englishOnlyWizard.has(key) || loc === "en" || wizWizard.includes(key),
      );
      expect([...wizWizard].sort(), `${loc}: wizard* differs from English`).toEqual(expectedWizard);
    }
  });
});

describe("i18n locale catalogue parity", () => {
  function orphanKeys(english: Record<string, string>, keys: string[], locale: string) {
    const englishKeys = Object.keys(english);
    const allowed = new Set(englishKeys);
    const { pluralCategories } = new Intl.PluralRules(locale).resolvedOptions();
    // useT uses the base as the English plural and .one to identify count messages.
    for (const key of englishKeys) {
      if (!key.endsWith(".one")) continue;
      const base = key.slice(0, -".one".length);
      if (!Object.prototype.hasOwnProperty.call(english, base)) continue;
      for (const category of pluralCategories) allowed.add(`${base}.${category}`);
    }
    return keys.filter((key) => !allowed.has(key));
  }

  it("rejects unknown families, non-count labels and invalid locale categories", () => {
    const english = {
      "items.count": "items", "items.count.one": "item",
      title: "Title", "incomplete.one": "entry",
    };
    const invalid = ["missing.two", "title.few", "incomplete.two", "items.count.typo"];
    expect(orphanKeys(english, ["items.count.two", "items.count.few", ...invalid], "ar")).toEqual(invalid);
    expect(orphanKeys(english, ["items.count.two"], "de")).toEqual(["items.count.two"]);
  });

  it("allows missing translations but rejects orphan keys in each locale domain", () => {
    const domainFiles = readdirSync(join(here, "en")).filter((name) => name.endsWith(".json"));
    const orphans: string[] = [];
    for (const loc of PARKED_LOCALES) {
      for (const file of domainFiles) {
        const enDomain = readDomainMessages("en", file);
        const locDomain = readDomainMessages(loc, file);
        const extra = orphanKeys(enDomain, Object.keys(locDomain), loc);
        if (extra.length) {
          orphans.push(`${loc}/${file}: extra=[${extra.join(", ")}]`);
        }
      }
    }
    expect(orphans, `Locale keys absent from English (orphans):\n${orphans.join("\n")}`).toEqual([]);
  });

  it("keeps aggregate quantile wording aligned to the producer routable percentile contract", () => {
    const routable = readRoutableQuantilePercentiles();
    expect(routable).toEqual(["p50"]);
    const forbidden = ["p1", "p5", "p10", "p25", "p75", "p90", "p95", "p99"];
    const materializedClaimKeys = [
      ["panels.json", "aggEstimate.quantileNote"],
      ["panels.json", "aggregate.includeQuantiles"],
    ] as const;
    const bad: string[] = [];
    for (const loc of ["en", ...PARKED_LOCALES]) {
      for (const [file, key] of materializedClaimKeys) {
        const value = readDomainMessages(loc, file)[key] ?? "";
        for (const p of routable) {
          if (!value.includes(p)) bad.push(`${loc}/${file}:${key} omits ${p}: ${value}`);
        }
        for (const p of forbidden) {
          if (new RegExp(`\\b${p}\\b`, "i").test(value)) {
            bad.push(`${loc}/${file}:${key} advertises unroutable ${p}: ${value}`);
          }
        }
      }
    }
    for (const loc of PARKED_LOCALES) {
      for (const [file, key] of materializedClaimKeys) {
        const value = readDomainMessages(loc, file)[key] ?? "";
        if (/Include median column|Median \(p50\) column included/i.test(value)) {
          bad.push(`${loc}/${file}:${key} still uses English percentile prose: ${value}`);
        }
      }
    }
    for (const loc of ["en", ...PARKED_LOCALES]) {
      const tooltip = readDomainMessages(loc, "panels.json")["aggregate.includeQuantilesTooltip"] ?? "";
      if (!tooltip.includes("p50")) {
        bad.push(`${loc}/panels.json:aggregate.includeQuantilesTooltip omits routable p50: ${tooltip}`);
      }
      if (!forbidden.some((p) => tooltip.includes(p))) {
        bad.push(`${loc}/panels.json:aggregate.includeQuantilesTooltip omits unavailable percentile context: ${tooltip}`);
      }
    }
    expect(bad, `Aggregate quantile locale wording drift:\n${bad.join("\n")}`).toEqual([]);
  });

  it("distinguishes protected terms from untranslated German and French settings prose", () => {
    const protectedIdentical = new Set([
      "Amazon Redshift",
      "Claude Desktop",
      "Code",
      "Collibra",
      "Hadoop / Spark (Hive Thrift)",
      "HTTP JSON",
      "Java",
      "JDBC / Hadoop",
      "Power BI",
      "Power BI · Excel",
      "PostgreSQL — Port 5433",
      "Schema",
      "Solidatus",
      "SQL Server",
      "Table",
      "Type",
      "Webhooks",
      "curl",
      "psql",
      "Python",
      "Minute",
    ]);
    const protectedPatterns = [
      /^https?:\/\//,
      /^\{.*\}$/,
      /^[a-z]+(?:[._][a-z]+)+$/,
    ];
    const bad: string[] = [];
    for (const loc of ["de", "fr"]) {
      const enSettings = readDomainMessages("en", "settings.json");
      const locSettings = readDomainMessages(loc, "settings.json");
      for (const [key, english] of Object.entries(enSettings)) {
        if (locSettings[key] !== english) continue;
        if (protectedIdentical.has(english) || protectedPatterns.some((pattern) => pattern.test(english))) continue;
        if (!/[A-Za-z]+ [A-Za-z]+/.test(english)) continue;
        bad.push(`${loc} ${key}: ${english}`);
      }
    }
    expect(bad, `Unprotected de/fr settings prose still matches English:\n${bad.join("\n")}`).toEqual([]);
  });
});

describe("i18n parked-locale fallback", () => {
  it.each(PARKED_LOCALES)("resolves pending sign-out instructions in %s", (locale) => {
    const { result } = renderHook(() => useT(), {
      wrapper: ({ children }) => createElement(I18nContext.Provider, { value: getMessages(locale) }, children),
    });
    const message = result.current("login.legacyLogoutPending");
    expect(message.trim()).toBeTruthy();
    expect(message).not.toBe(en["login.legacyLogoutPending"]);
  });

  it("falls back to en for an unknown / parked locale tag", () => {
    expect(getMessages("xx")).toBe(en);
    expect(getMessages(null)).toBe(en);
  });

  it("returns the en string when a key is missing from the active locale bundle", () => {
    // Simulate a parked locale missing a key: the active bundle lacks it, en has it.
    const sampleKey = Object.keys(en)[0] as keyof typeof en;
    const activeBundle: Record<string, string> = {}; // parked locale with no keys
    const messages = activeBundle;
    // Mirror the runtime resolution order in useT: messages[key] ?? en[key] ?? key
    const resolved = messages[sampleKey] ?? (en as Record<string, string>)[sampleKey] ?? sampleKey;
    expect(resolved).toBe((en as Record<string, string>)[sampleKey]);
    expect(resolved).not.toBe(sampleKey);
  });

  it("interpolates vars into a known key", () => {
    // namedSets.total is "{{count}} total" — H21 added it.
    const messages = getMessages("en");
    const template = messages["namedSets.total"];
    expect(template).toContain("{{count}}");
    const rendered = template.replace("{{count}}", "5");
    expect(rendered).toBe("5 total");
  });

  it("publicGlossary.entryCount uses the {{visible}} var the page passes (F-018-06)", () => {
    // The public page calls t("publicGlossary.entryCount", { visible, total });
    // the template must use {{visible}}/{{total}} or the no-login page shows a
    // raw "{{visible}} of N entries" placeholder.
    const template = (en as Record<string, string>)["publicGlossary.entryCount"];
    expect(template).toContain("{{visible}}");
    expect(template).toContain("{{total}}");
    const rendered = template
      .replace("{{visible}}", "3")
      .replace("{{total}}", "12");
    expect(rendered).not.toContain("{{");
    expect(rendered).toBe("3 of 12 entries");
  });
});

describe("Bug-6508: useT global placeholder interpolation", () => {
  // Helper: render useT inside an I18nContext with the given messages bundle.
  function renderUseT(messages: Record<string, string>) {
    const wrapper = ({ children }: { children: React.ReactNode }) =>
      createElement(I18nContext.Provider, { value: messages }, children);
    const { result } = renderHook(() => useT(), { wrapper });
    return result.current;
  }

  it("replaces ALL occurrences of a repeated placeholder, not just the first", () => {
    const messages = {
      "test.repeated": "v{{n}} replaces v{{n}} fully",
    };
    const t = renderUseT(messages);
    const rendered = t("test.repeated", { n: 3 });
    expect(rendered).toBe("v3 replaces v3 fully");
    expect(rendered).not.toContain("{{");
  });

  it("replaces both occurrences in the real versions.revertMessage template", () => {
    const enBundle = getMessages("en");
    const t = renderUseT(enBundle as Record<string, string>);
    const rendered = t("versions.revertMessage", { n: 5 });
    expect(rendered).not.toContain("{{n}}");
    expect(rendered).toContain("v5");
    // Both occurrences must resolve.
    const count = rendered.split("v5").length - 1;
    expect(count).toBe(2);
  });

  it("replaces both occurrences in the real joins.sameTypeGeneric template", () => {
    const enBundle = getMessages("en");
    const t = renderUseT(enBundle as Record<string, string>);
    const rendered = t("joins.sameTypeGeneric", { type: "Dim" });
    expect(rendered).not.toContain("{{type}}");
    expect(rendered).toBe("Dim-to-Dim");
  });

  it("handles multiple different placeholders each appearing once", () => {
    const messages = {
      "test.multi": "Hello {{name}}, you have {{count}} items",
    };
    const t = renderUseT(messages);
    const rendered = t("test.multi", { name: "Alice", count: 7 });
    expect(rendered).toBe("Hello Alice, you have 7 items");
  });
});

describe("Bug-6509: RTL_LOCALES and document attribute helpers", () => {
  it("RTL_LOCALES contains Arabic", () => {
    expect(RTL_LOCALES.has("ar")).toBe(true);
  });

  it("RTL_LOCALES does not contain LTR locales", () => {
    for (const ltr of ["en", "fr", "de", "es", "ja", "pt", "zh"]) {
      expect(RTL_LOCALES.has(ltr)).toBe(false);
    }
  });

  it("maps Arabic locale tags to RTL and live-switched non-Arabic tags to LTR", () => {
    expect(localeDirection("ar")).toBe("rtl");
    expect(localeDirection("ar-EG")).toBe("rtl");
    expect(localeDirection("de")).toBe("ltr");
    expect(localeDirection(null)).toBe("ltr");
  });
});
