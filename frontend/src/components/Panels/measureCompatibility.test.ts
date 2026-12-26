// @vitest-environment jsdom
import { describe, expect, it, vi } from "vitest";
import { createElement } from "react";
import { act, render, waitFor } from "@testing-library/react";
import { MemoryRouter, Routes, Route } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useBuilderStore } from "../../store/builderStore";
import { fieldCompatibilityApi } from "../../api/client";
import MeasuresPanel from "./MeasuresPanel";

vi.mock("../../api/client", async (original) => ({
  ...(await original<typeof import("../../api/client")>()),
  authApi: {me: vi.fn().mockResolvedValue({id: "reader"})},
  modelsApi: {get: vi.fn().mockResolvedValue({deployed_version_id: "v1"})},
  personasApi: {list: vi.fn().mockResolvedValue([{id: "analyst", name: "Analyst"}])},
  factGroupsApi: {list: vi.fn().mockResolvedValue([{id: "sales", name: "Sales"}, {id: "cost", name: "Cost"}])},
  fieldCompatibilityApi: {get: vi.fn().mockResolvedValue({measures: {}, status: "compatible"})},
}));
vi.mock("../../api/hooks", async (original) => ({
  ...(await original<typeof import("../../api/hooks")>()),
  useMeasures: () => ({data: [{id: "revenue", name: "revenue", measure_type: "standard", default_agg: "sum"}]}),
  useDimensions: () => ({data: []}),
  useSources: () => ({data: []}),
  useAllModelTables: () => ({data: []}),
  useHierarchies: () => ({data: []}),
  useTableAttributes: () => ({data: []}),
  useModels: () => ({data: []}),
  useModelSourceStatistics: () => ({columnStatsMap: new Map()}),
}));
vi.mock("../../auth/useCanAuthorModel", () => ({useCanAuthorModel: () => false}));
vi.mock("../Confirm", async (original) => ({
  ...(await original<typeof import("../Confirm")>()),
  useConfirm: () => vi.fn(),
}));
import type {
  Dimension,
  FieldCompatibilityIssue,
  FieldCompatibilityResponse,
} from "../../api/types";
import { summarizeMeasureCompatibility } from "./measureCompatibility";

function dimension(
  id: string,
  displayName: string,
  overrides: Partial<Dimension> = {},
): Dimension {
  return {
    id,
    name: id,
    display_name: displayName,
    source_column_id: null,
    source_column_name: id,
    source_table_id: null,
    source_table_alias: null,
    source_table_display_name: null,
    user_defined_attribute_id: null,
    user_defined_attribute_name: null,
    is_time_dim: false,
    time_grain: null,
    redundant_partner: null,
    hierarchy: null,
    ...overrides,
  };
}

function issue(
  measureId: string,
  dimensionId: string,
  code: FieldCompatibilityIssue["code"] = "NO_JOIN_PATH",
): FieldCompatibilityIssue {
  return {
    code,
    message: `${dimensionId} is incompatible`,
    measure_id: measureId,
    dimension_id: dimensionId,
    compatible_dimension_ids: [],
    compatible_dimension_names: [],
  };
}

function matrix(
  measureId: string,
  compatibleDimensionIds: string[],
  incompatibleDimensions: FieldCompatibilityResponse["measures"][string]["incompatible_dimensions"] = {},
): FieldCompatibilityResponse {
  return {
    model_id: "model",
    version_id: "version",
    generated_at: "2026-06-14T00:00:00Z",
    status: compatibleDimensionIds.length > 0 ? "compatible" : "incompatible",
    measures: {
      [measureId]: {
        name: measureId,
        compatible_dimension_ids: compatibleDimensionIds,
        incompatible_dimensions: incompatibleDimensions,
      },
    },
    multi_measure: null,
  };
}

const dimensions = [
  dimension("school", "School"),
  dimension("product", "Product"),
  dimension("secret", "Secret Dimension"),
  dimension("hidden", "Hidden Dimension", { is_hidden: true }),
];

describe("summarizeMeasureCompatibility", () => {
  it("returns compatible dimensions for an unrestricted measure", () => {
    const result = summarizeMeasureCompatibility({
      measureId: "revenue",
      matrix: matrix("revenue", ["school", "product"]),
      dimensions,
      loading: false,
      unavailable: false,
      personaScoped: false,
    });

    expect(result).toEqual({
      state: "ready",
      compatibleDimensionNames: ["School", "Product"],
      limitation: "none",
    });
  });

  it("shows only dimensions permitted by the scoped backend result", () => {
    const result = summarizeMeasureCompatibility({
      measureId: "revenue",
      matrix: matrix("revenue", ["school", "hidden"], {
        secret: issue("revenue", "secret", "UNKNOWN_FIELD"),
      }),
      dimensions,
      loading: false,
      unavailable: false,
      personaScoped: true,
    });

    expect(result.compatibleDimensionNames).toEqual(["School"]);
    expect(result.compatibleDimensionNames).not.toContain("Secret Dimension");
    expect(result.compatibleDimensionNames).not.toContain("Hidden Dimension");
  });

  it("uses the access-policy aggregate-only limitation when the chosen persona's model holds none of the dimensions", () => {
    const outsidePersonaModel = matrix("salary", [], {
      school: issue("salary", "school", "UNKNOWN_FIELD"),
    });
    const result = summarizeMeasureCompatibility({
      measureId: "salary",
      matrix: outsidePersonaModel,
      dimensions,
      loading: false,
      unavailable: false,
      personaScoped: true,
    });

    expect(result).toEqual({
      state: "ready",
      compatibleDimensionNames: [],
      limitation: "accessPolicyAggregateOnly",
    });

    // With no persona chosen the same answer is not an access limitation:
    // the dimension is simply not in the deployed model.
    expect(
      summarizeMeasureCompatibility({
        measureId: "salary",
        matrix: outsidePersonaModel,
        dimensions,
        loading: false,
        unavailable: false,
        personaScoped: false,
      }).limitation,
    ).toBe("none");
  });

  it("returns a no-compatible summary when no dimensions are compatible for structural reasons", () => {
    const result = summarizeMeasureCompatibility({
      measureId: "average_age",
      matrix: matrix("average_age", [], {
        product: issue("average_age", "product", "NO_JOIN_PATH"),
      }),
      dimensions,
      loading: false,
      unavailable: false,
      personaScoped: false,
    });

    expect(result).toEqual({
      state: "ready",
      compatibleDimensionNames: [],
      limitation: "none",
    });
  });

  it("surfaces loading and unavailable states without producing dimension names", () => {
    expect(
      summarizeMeasureCompatibility({
        measureId: "revenue",
        matrix: undefined,
        dimensions,
        loading: true,
        unavailable: false,
        personaScoped: false,
      }),
    ).toEqual({
      state: "loading",
      compatibleDimensionNames: [],
      limitation: "none",
    });

    expect(
      summarizeMeasureCompatibility({
        measureId: "revenue",
        matrix: undefined,
        dimensions,
        loading: false,
        unavailable: true,
        personaScoped: false,
      }),
    ).toEqual({
      state: "unavailable",
      compatibleDimensionNames: [],
      limitation: "none",
    });
  });

  it("recomputes from the current compatibility matrix after a persona switch", () => {
    const unrestricted = summarizeMeasureCompatibility({
      measureId: "revenue",
      matrix: matrix("revenue", ["school", "product"]),
      dimensions,
      loading: false,
      unavailable: false,
      personaScoped: false,
    });
    const personaScoped = summarizeMeasureCompatibility({
      measureId: "revenue",
      matrix: matrix("revenue", ["school"], {
        product: issue("revenue", "product", "UNKNOWN_FIELD"),
      }),
      dimensions,
      loading: false,
      unavailable: false,
      personaScoped: true,
    });

    expect(unrestricted.compatibleDimensionNames).toEqual(["School", "Product"]);
    expect(personaScoped.compatibleDimensionNames).toEqual(["School"]);
  });
});
describe("MeasuresPanel working selection", () => {
  it("requests compatibility for the real current shared persona and group, never a removed choice", async () => {
    useBuilderStore.getState().reset();
    vi.mocked(fieldCompatibilityApi.get).mockClear();
    const client = new QueryClient({defaultOptions: {queries: {retry: false}}});
    render(createElement(QueryClientProvider, {client}, createElement(MemoryRouter, {initialEntries: ["/projects/p/models/m"]},
      createElement(Routes, null, createElement(Route, {path: "/projects/:projectId/models/:modelId", element: createElement(MeasuresPanel)})))));
    await waitFor(() => expect(fieldCompatibilityApi.get).toHaveBeenCalled());
    act(() => useBuilderStore.getState().setWorkingSelection("p", "m", {personaId: "analyst", factGroupId: "sales"}));
    await waitFor(() => expect(fieldCompatibilityApi.get).toHaveBeenLastCalledWith("p", "m", expect.objectContaining({
      personaId: "analyst", factGroupId: "sales", deployedVersionId: "v1", principalKey: expect.any(String), measureIds: ["revenue"],
    })));
    vi.mocked(fieldCompatibilityApi.get).mockClear();
    act(() => useBuilderStore.getState().setWorkingSelection("p", "m", {factGroupId: "deleted"}));
    expect(fieldCompatibilityApi.get).not.toHaveBeenCalled();
  });
});
