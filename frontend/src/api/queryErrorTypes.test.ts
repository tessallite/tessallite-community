import { readdirSync, readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import { getMessages } from "../i18n";
import { QUERY_ERROR_TYPE_KEYS, queryErrorTypeKey } from "./queryErrorTypes";

// Bug-10506: every error_type the composed-answer runtime produces
// must have a translated message. Read both the runtime mapper and the
// refusal it shares with the governed binding paths.
const here = dirname(fileURLToPath(import.meta.url));
const ROUTER_SRC = join(here, "..", "..", "..", "services", "query-router", "src");
const FILTER_LIMIT_SRC = join(here, "..", "..", "..", "shared", "filter_member_limit.py");
const COMPOSITE_MAPPERS = ["def _map_composite_execution_error", "def _composed_query_unsupported_detail"];

function composedRuntimeErrorTypes(): string[] {
  const sources = routerSources();
  const codes = new Set<string>();
  for (const mapper of COMPOSITE_MAPPERS) {
    const owners = sources.filter(({ source }) => source.includes(mapper));
    expect(owners.map(({ file }) => file)).toHaveLength(1);
    const source = owners[0].source;
    const rest = source.slice(source.indexOf(mapper));
    const body = rest.slice(0, rest.indexOf("\ndef ", 1));
    for (const m of body.matchAll(/"(runtime_[a-z_]+|composed_[a-z_]+)"/g)) codes.add(m[1]);
  }
  return [...codes];
}

// Bug-10528: every error_type the router sends in a response body, read from
// every Python file under query-router/src (not only the composed runtime).
function routerSources(): Array<{ file: string; source: string }> {
  return (readdirSync(ROUTER_SRC, { recursive: true }) as string[])
    .filter((file) => file.endsWith(".py"))
    .map((file) => ({ file, source: readFileSync(join(ROUTER_SRC, file), "utf8") }))
    .concat({ file: "shared/filter_member_limit.py", source: readFileSync(FILTER_LIMIT_SRC, "utf8") });
}

// Keyword form `error_type="x"` is how QueryLog helpers classify a failure;
// these labels are written to the log only and never reach a client body.
const LOG_ONLY_ERROR_TYPES = new Set([
  "execution_error", "no_resolved_dimensions",
]);

// A body that sets error_type from a variable cannot be read statically. Each
// known site is counted so a new one fails here until its codes are mapped:
// `error_type` = two QueryLog extras (api/query_failure_log.py) +
// `_map_composite_execution_error` (api/composite_execution.py, read by
// composedRuntimeErrorTypes); the constant is read below.
// Bug-10982: routes.py `error.error_type` (in `_undefined_at_grain`, the one
// place that renders it) is the typed "measure has no value at this grain"
// outcome (Bug-10945). Its one code is the class attribute
// `MeasureUndefinedAtGrainError.error_type` in ir/logical_query.py, which the
// keyword scan below reads, so it must have a message like any body code.
// composition/refusals.py `error.error_type` renders the fixed refusal for
// measures asked by dimensions they do not go with; its one code is the class
// attribute `MeasureDimensionsUnavailableError.error_type`, read the same way.
// RLS_CROSS_SOURCE_MAPPING_ERROR_TYPE: the two cross-source row-security
// refusals in api/governed_query.py; its one code, "rls_cross_source_mapping",
// is the constant the constant scan below reads.
// exc: api/error_detail.py renders `FilterMemberLimitError.error_type`, the class
// attribute in shared/filter_member_limit.py, read with the router sources.
const KNOWN_VARIABLE_SITES: Record<string, number> = {
  error_type: 5,
  ROW_SECURITY_MISCONFIGURED_ERROR_TYPE: 1,
  ROW_SECURITY_SCOPE_ERROR_TYPE: 1,
  RLS_CROSS_SOURCE_MAPPING_ERROR_TYPE: 2,
  error: 2,
  exc: 1,
};

function emittedErrorTypes(): { body: Set<string>; keyword: Set<string>; variables: Record<string, number> } {
  const body = new Set<string>(composedRuntimeErrorTypes());
  const keyword = new Set<string>();
  const variables: Record<string, number> = {};
  for (const { source } of routerSources()) {
    for (const m of source.matchAll(/["']error_type["']\s*:\s*["']([a-z_]+)["']/g)) body.add(m[1]);
    for (const m of source.matchAll(/["']error_type["']\s*:\s*([A-Za-z_][A-Za-z0-9_]*)/g)) {
      variables[m[1]] = (variables[m[1]] ?? 0) + 1;
    }
    for (const m of source.matchAll(/\b[A-Z_]*ERROR_TYPE\s*=\s*["']([a-z_]+)["']/g)) body.add(m[1]);
    for (const m of source.matchAll(/\berror_type\s*:\s*Optional\[Literal\[([^\]]+)\]\]/g)) {
      for (const lit of m[1].matchAll(/["']([a-z_]+)["']/g)) body.add(lit[1]);
    }
    for (const m of source.matchAll(/\berror_type\s*=\s*["']([a-z_]+)["']/g)) keyword.add(m[1]);
  }
  return { body, keyword, variables };
}

describe("query error_type messages (Bug-10506)", () => {
  const en = getMessages("en") as Record<string, string>;

  it("maps every composed-runtime error_type to an English message", () => {
    const codes = composedRuntimeErrorTypes();
    expect(codes).toEqual(expect.arrayContaining([
      "runtime_database_unavailable", "runtime_workarea_capacity", "composed_query_unsupported",
    ]));
    for (const code of codes) {
      const key = QUERY_ERROR_TYPE_KEYS[code];
      expect(key, `${code} has no message key`).toBeDefined();
      expect(en[key], `${key} missing from en`).toBeTruthy();
    }
  });

  it("maps every error_type the query-router emits (Bug-10528)", () => {
    const { body, keyword, variables } = emittedErrorTypes();
    expect([...body]).toEqual(expect.arrayContaining([
      "freshness_unprovable", "grouping_sets_not_in_grain", "rls_cross_source_mapping",
      "timeout", "syntax_error", "row_security_misconfigured", "deployed_snapshot_unavailable",
      "source_pool_exhausted", "query_parameter_invalid", "query_planning_failed",
      "invalid_between_bounds", "cross_source_unsupported", "no_source_resolvable",
    ]));
    expect(variables).toEqual(KNOWN_VARIABLE_SITES);
    for (const code of body) {
      const key = QUERY_ERROR_TYPE_KEYS[code];
      expect(key, `${code} has no message key`).toBeDefined();
      expect(en[key], `${key} missing from en`).toBeTruthy();
    }
    expect([...keyword]).toContain("measure_undefined_at_grain");
    expect([...keyword]).toContain("measures_not_available_by_dimensions");
    expect([...keyword]).toContain("filter_member_limit");
    for (const code of keyword) {
      if (LOG_ONLY_ERROR_TYPES.has(code)) continue;
      const key = QUERY_ERROR_TYPE_KEYS[code];
      expect(key, `${code} has no message key`).toBeDefined();
      expect(en[key], `${key} missing from en`).toBeTruthy();
    }
  });

  it("tells the user a timeout is temporary and a security refusal is not", () => {
    expect(en[queryErrorTypeKey({ error_type: "timeout" })!]).toMatch(/Temporarily unavailable.*Try again/);
    expect(en[queryErrorTypeKey({ error_type: "rls_cross_source_mapping" })!]).not.toMatch(/Temporarily|Try again/);
  });

  it("tells the user a capacity refusal is temporary", () => {
    const key = queryErrorTypeKey({ error_type: "runtime_workarea_capacity", message: "x" });
    expect(en[key!]).toMatch(/Temporarily unavailable/);
    expect(en[key!]).toMatch(/Try again/);
    expect(queryErrorTypeKey({ error_type: "unknown_code" })).toBeUndefined();
    expect(queryErrorTypeKey("plain text")).toBeUndefined();
  });
});
