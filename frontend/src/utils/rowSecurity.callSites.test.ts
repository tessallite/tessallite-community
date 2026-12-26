/**
 * Every INDIVIDUAL call site of a row-returning query-router client must
 * classify a row-security denial.
 *
 * R6 finding 1. The sibling guard (`rowSecurity.consumers.test.ts`) is
 * FILE-scoped: it asks "does this file mention the contract anywhere?". That
 * is structurally incapable of seeing a file with TWO call sites where only
 * one is wired — which is exactly what shipped. `MeasureQueryPanel/index.tsx`
 * classified its `/execute` call and its subtotals grain, so the file passed,
 * while `loadDrillPage` — the PRIMARY drill surface, reached by every
 * pivot-cell click — went unwired and rendered an RLS deny-all as "0 rows".
 *
 * Drill wrappers are checked structurally, including every reference.
 * Other client methods use the existing proximity scan.
 *
 * Its own limits, stated honestly (CLAUDE.md coverage-tool rule):
 * - It is proximity-based. A call site that classifies far away (in a
 *   dedicated handler, say) would be a false positive; add it to
 *   ACKNOWLEDGED_SITES with the reason, rather than widening the window until
 *   the guard stops discriminating.
 * - It proves a check is PRESENT, not that the branch is correct. The
 *   per-surface behaviour tests own that.
 * - Discovery is regex-based on the typed client. `test_discovery_is_not_
 *   vacuous` pins the known count so a rename cannot silently empty the scan.
 */
import ts from "typescript";
import fs from "node:fs";
import path from "node:path";

import { describe, expect, it } from "vitest";

const SRC = path.resolve(__dirname, "..");

/** A call to a row-returning query-router client method. */
const CALL_SITE =
  /queryRouterApiClient[\s\S]{0,120}?\.(execute|drillThrough|discoverMembers)\s*\(/g;

/** How far after a call site we look for the classification. */
const WINDOW = 1400;

const CLASSIFIER = /rowSecurityDeniedAll|rowSecurityNarrowed|securityRulesApplied/;

/**
 * "file:method" -> the local wrapper that makes this client call and returns
 * the raw response to its callers. The site is acceptable only while every
 * caller of that wrapper classifies (see "every caller of an acknowledged
 * wrapper classifies" below).
 */
const ACKNOWLEDGED_SITES: Record<string, { wrapper: string; reason: string }> = {
  "components/Panels/MeasureQueryPanel/index.tsx:drillThrough": {
    wrapper: "fireDrill",
    reason: "loadDrillPage pages the drawer and exportDrillDetails exports " +
      "every row; both classify before publishing anything.",
  },
  "components/Panels/MeasureQueryPanel/drawer/DrillMiniPanel.tsx:drillThrough": {
    wrapper: "readDrillPage",
    reason: "load pages the mini panel and exportAll exports every row; " +
      "both classify before publishing anything.",
  },
};

function walk(dir: string, out: string[] = []): string[] {
  for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
    const p = path.join(dir, e.name);
    if (e.isDirectory()) {
      if (e.name !== "node_modules") walk(p, out);
    } else if (/\.tsx?$/.test(e.name) && !/\.test\.tsx?$/.test(e.name)) {
      out.push(p);
    }
  }
  return out;
}

interface Site {
  file: string;
  index: number;
  method: string;
  key: string;
  classified: boolean;
}

function source(rel: string): string {
  return fs.readFileSync(path.join(SRC, rel), "utf8");
}

/** Only the two understood flows may consume a raw drill response. A new
 * reference (including an alias or an export) requires its own proof. */
function classifiedDrillUses(text: string, wrapper: string): boolean {
  const file = ts.createSourceFile("panel.tsx", text, ts.ScriptTarget.Latest, true);
  const refs: ts.Identifier[] = [];
  const reads: ts.CallExpression[] = [];
  function visit(node: ts.Node) {
    if (ts.isIdentifier(node) && node.text === wrapper) refs.push(node);
    if (ts.isCallExpression(node) && node.expression.getText(file) === "queryRouterApiClient.drillThrough") {
      reads.push(node);
    }
    ts.forEachChild(node, visit);
  }
  visit(file);
  if (refs.length !== 3 || reads.length !== 1) return false;
  const declaration = refs.find(ref => ts.isFunctionDeclaration(ref.parent))?.parent;
  if (!declaration || !ts.isFunctionDeclaration(declaration) ||
      declaration.modifiers?.some(mod => mod.kind === ts.SyntaxKind.ExportKeyword) ||
      !ts.isReturnStatement(reads[0].parent) || reads[0].parent.parent !== declaration.body) return false;

  function exportedThroughCollector(ref: ts.Identifier) {
    let callback: ts.Node = ref;
    if (ts.isCallExpression(ref.parent) && ref.parent.expression === ref) {
      callback = ref.parent.parent;
      if (!ts.isArrowFunction(callback) || callback.body !== ref.parent) return false;
    }
    const owner = ts.findAncestor(callback.parent, ts.isFunctionLike);
    if (!owner || !ts.isFunctionDeclaration(owner) ||
        owner.name?.text !== (wrapper === "fireDrill" ? "exportDrillDetails" : "exportAll")) return false;
    const call = callback.parent;
    return ts.isCallExpression(call) && call.expression.getText(file) === "exportDrillCsv"
      && call.arguments[2] === callback;
  }

  function checkedBeforeUse(ref: ts.Identifier) {
    const call = ref.parent;
    if (!ts.isCallExpression(call) || call.expression !== ref || !ts.isAwaitExpression(call.parent)) return false;
    const binding = call.parent.parent;
    if (!ts.isVariableDeclaration(binding) || !ts.isIdentifier(binding.name)
        || !ts.isVariableDeclarationList(binding.parent) || binding.parent.declarations.length !== 1
        || !(binding.parent.flags & ts.NodeFlags.Const)) return false;
    const statement = binding.parent.parent;
    if (!ts.isVariableStatement(statement) || !ts.isBlock(statement.parent)) return false;
    const block = statement.parent;
    const owner = ts.findAncestor(block, ts.isFunctionLike);
    if (!owner || !ts.isFunctionDeclaration(owner) || owner.name?.text !== (wrapper === "fireDrill" ? "loadDrillPage" : "load")) return false;
    const index = block.statements.indexOf(statement);
    const stale = block.statements[index + 1];
    const denial = block.statements[index + 2];
    const name = binding.name.text;
    function referencesResponse(node: ts.Node): true | undefined {
      if (ts.isIdentifier(node) && node.text === name) return true;
      return ts.forEachChild(node, referencesResponse);
    }
    // The only permitted intervening statement discards a stale request.
    if (!stale || !ts.isIfStatement(stale) || stale.elseStatement ||
        !ts.isReturnStatement(stale.thenStatement) || stale.thenStatement.expression ||
        referencesResponse(stale.expression)) return false;
    if (!denial || !ts.isIfStatement(denial) || !ts.isBlock(denial.thenStatement)) return false;
    if (referencesResponse(denial.thenStatement)) return false;
    const expected = (wrapper === "fireDrill" ? name + " && " : "") + "rowSecurityDeniedAll(" + name + ")";
    const last = denial.thenStatement.statements[denial.thenStatement.statements.length - 1];
    return denial.expression.getText(file) === expected && !!last && ts.isReturnStatement(last) && !last.expression;
  }

  return refs.some(exportedThroughCollector) && refs.some(checkedBeforeUse);
}

function callSites(): Site[] {
  const sites: Site[] = [];
  for (const abs of walk(SRC)) {
    const rel = path.relative(SRC, abs).split(path.sep).join("/");
    // The transport module DEFINES these methods; it does not call them.
    if (rel === "api/client.ts") continue;
    const text = fs.readFileSync(abs, "utf8");
    CALL_SITE.lastIndex = 0;
    let m: RegExpExecArray | null;
    while ((m = CALL_SITE.exec(text)) !== null) {
      const after = text.slice(m.index, m.index + WINDOW);
      sites.push({
        file: rel,
        index: m.index,
        method: m[1],
        key: `${rel}:${m[1]}`,
        classified: m[1] !== "drillThrough" && CLASSIFIER.test(after),
      });
    }
  }
  return sites;
}

describe("row-security classification, per CALL SITE", () => {
  it("discovers the known call sites, so the verdict is never vacuous", () => {
    const sites = callSites();
    expect(sites.length).toBeGreaterThanOrEqual(6);
    const files = new Set(sites.map((s) => s.file));
    for (const expected of [
      "components/Panels/QueryPanel.tsx",
      "components/Panels/MeasureQueryPanel/index.tsx",
      "components/Panels/MeasureQueryPanel/controls/SlicerBar.tsx",
      "components/Panels/MeasureQueryPanel/drawer/DrillMiniPanel.tsx",
      "components/Panels/NamedSetsPanel.tsx",
      "components/KpiBusinessBuilder/KpiFilterBar.tsx",
    ]) {
      expect(files).toContain(expected);
    }
  });

  it("finds the drill call site inside MeasureQueryPanel specifically", () => {
    // The exact site R6 finding 1 was about: a file-scoped guard could not see
    // it because its neighbours in the same file were already wired.
    const drill = callSites().filter(
      (s) =>
        s.file === "components/Panels/MeasureQueryPanel/index.tsx" &&
        s.method === "drillThrough",
    );
    expect(drill.length).toBeGreaterThan(0);
  });

  it("every call site classifies a row-security denial", () => {
    const unclassified = callSites()
      .filter((s) => !s.classified && !(s.key in ACKNOWLEDGED_SITES))
      .map((s) => s.key);
    expect(unclassified).toEqual([]);
  });

  it("an acknowledged key silences exactly one unclassified site", () => {
    // ACKNOWLEDGED_SITES is keyed file:method, but a file may hold several
    // sites of the same method: index.tsx has two `.execute(` calls -- the
    // acknowledged main run, and the subtotals grain whose inline check stops
    // a fabricated zero being published as a grand total. Removing the grain
    // check left this guard green, because one acknowledgement covered both.
    const sites = callSites();
    for (const key of Object.keys(ACKNOWLEDGED_SITES)) {
      const unclassified = sites.filter((s) => s.key === key && !s.classified);
      expect(
        unclassified.length,
        `${key}: acknowledgement is silencing ${unclassified.length} sites`,
      ).toBe(1);
    }
  });

  it("every caller of an acknowledged wrapper classifies", () => {
    // The scan above sees direct client calls, not callers of a wrapper, so a
    // wrapper caller that skipped the check would publish a denial as "0 rows"
    // unseen. Paging and export both read through the same wrapper.
    const sites = callSites();
    for (const [key, { wrapper }] of Object.entries(ACKNOWLEDGED_SITES)) {
      const site = sites.find((s) => s.key === key);
      expect(site, `${key}: no client call found`).toBeDefined();
      const text = source(site!.file);
      expect(classifiedDrillUses(text, wrapper), key).toBe(true);
    }
  });

  it("rejects an unchecked publication next to a classified call", () => {
    const text = source("components/Panels/MeasureQueryPanel/index.tsx");
    const call = "await fireDrill(cell.filters, cell.measure, groupingLevels, cursor, limit, hierarchyId, origin)";
    const unchecked = text.replace("const result = " + call,
      `const unchecked = ${call}; if (unchecked) setDrillResult(unchecked); const result = ${call}`);
    expect(classifiedDrillUses(unchecked, "fireDrill")).toBe(false);
    const early = text.replace("const result = " + call + ";", "$& if (result) setDrillResult(result);");
    expect(classifiedDrillUses(early, "fireDrill")).toBe(false);
  });

  it("acknowledged sites do not go stale", () => {
    const live = new Set(callSites().map((s) => s.key));
    expect(
      Object.keys(ACKNOWLEDGED_SITES).filter((k) => !live.has(k)),
    ).toEqual([]);
  });
});
