import { useState } from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ConfirmProvider } from "../Confirm";
import ShapesTab, { SHAPES_PARSE_DEBOUNCE_MS, parseShapesText } from "./ShapesTab";
import {
  addClonedShape,
  isEditableEntry,
  listEditable,
  patchEntry,
  removeEditableShape,
  serializeDocument,
  setOptionalText,
  setResultRule,
  type ShapeDocument,
  type ShapeEntry,
} from "./shapesForm";
import { agentApi } from "../../api/agentApi";

vi.mock("../../api/agentApi", async () => {
  const actual = await vi.importActual<typeof import("../../api/agentApi")>(
    "../../api/agentApi",
  );
  return {
    ...actual,
    agentApi: {
      ...actual.agentApi,
      getDefaultShapes: vi.fn(),
      validateShapes: vi.fn(),
    },
  };
});

function entry(
  id: string,
  shape: string,
  match: ShapeEntry["match"],
  extra: Partial<ShapeEntry> = {},
): ShapeEntry {
  return {
    id,
    shape,
    match,
    renderer_binding: extra.renderer_binding ?? { chart: "kpi", value: "value" },
    required_constraints: extra.required_constraints ?? ["single_row_preferred"],
    data_quality_checks: extra.data_quality_checks ?? [],
    fallback: extra.fallback ?? "table",
    narration_fact_contract: extra.narration_fact_contract ?? "kpi",
    planner_instructions: extra.planner_instructions ?? "Plan this shape.",
    ...extra,
  };
}

export const SAMPLE_DOC: ShapeDocument = {
  version: 1,
  family_order: ["kpi", "category_breakdown", "review_table_coverage", "guards"],
  families: {
    kpi: [
      entry("kpi_single_measure", "kpi", { axes: 0, values: 1 }),
    ],
    category_breakdown: [
      entry("single_category_breakdown", "breakdown", { categories: 1, values: 1 }, {
        renderer_binding: { chart: "bar", x: "category", y: "value" },
        required_constraints: ["category_cardinality_within_limit"],
        data_quality_checks: ["category_limit"],
        narration_fact_contract: "breakdown",
      }),
    ],
    review_table_coverage: [
      entry("ambiguous_role_shape", "unsupported", {}, {
        renderer_binding: {},
        fallback: "clarify",
        narration_fact_contract: "ambiguous_shape",
      }),
    ],
    guards: [
      entry("unsupported_no_values", "unsupported", { max_values: 0 }, {
        renderer_binding: {},
        fallback: "clarify",
        narration_fact_contract: "unsupported",
      }),
    ],
  },
};

function renderTab(opts: {
  text?: string;
  savedDocument?: Record<string, unknown> | null;
  dirty?: boolean;
} = {}) {
  const onTextChange = vi.fn();
  const onError = vi.fn();
  const onDirty = vi.fn();
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });

  function Harness() {
    const [text, setText] = useState(opts.text ?? "");
    return (
      <QueryClientProvider client={qc}>
        <ConfirmProvider>
          <ShapesTab
            projectId="proj-1"
            savedDocument={opts.savedDocument ?? (opts.text ? SAMPLE_DOC : null)}
            text={text}
            error={null}
            dirty={opts.dirty ?? false}
            onTextChange={(next) => {
              onTextChange(next);
              setText(next);
            }}
            onError={onError}
            onDirty={onDirty}
          />
        </ConfirmProvider>
      </QueryClientProvider>
    );
  }

  render(<Harness />);
  return { onTextChange, onError, onDirty };
}

beforeEach(() => {
  vi.mocked(agentApi.getDefaultShapes).mockReset();
  vi.mocked(agentApi.validateShapes).mockReset();
  vi.mocked(agentApi.getDefaultShapes).mockResolvedValue(SAMPLE_DOC);
  vi.mocked(agentApi.validateShapes).mockResolvedValue({
    ok: true,
    structural_errors: [],
    findings: [],
    review_status: "completed",
  });
});

describe("shapesForm document helpers", () => {
  it("hides guards and catalogue family rows", () => {
    const ids = listEditable(SAMPLE_DOC).map(({ entry }) => entry.id);
    expect(ids).toEqual(["kpi_single_measure", "single_category_breakdown"]);
    expect(isEditableEntry("guards", SAMPLE_DOC.families.guards[0])).toBe(false);
    expect(isEditableEntry("review_table_coverage", SAMPLE_DOC.families.review_table_coverage[0])).toBe(false);
  });

  it("patches an entry and serializes the complete document including hidden families", () => {
    const next = patchEntry(SAMPLE_DOC, "kpi_single_measure", (e) =>
      setOptionalText(e, "planner_instructions", "Use revenue only."),
    );
    const parsed = JSON.parse(serializeDocument(next)) as ShapeDocument;
    expect(parsed.families.kpi[0].planner_instructions).toBe("Use revenue only.");
    expect(parsed.families.guards).toHaveLength(1);
    expect(parsed.families.review_table_coverage).toHaveLength(1);
    expect(parsed.families.kpi.some((e) => e.id === "kpi_single_measure")).toBe(true);
    expect(parsed.family_order).toEqual(SAMPLE_DOC.family_order);
  });

  it("keeps one result rule per condition and drops the key when empty", () => {
    const base = SAMPLE_DOC.families.kpi[0];
    const pie = setResultRule(base, "percent_of_whole", "pie");
    const both = setResultRule(pie, "single_row", "kpi");
    expect(both.result_rules).toEqual([
      { when: "single_row", chart: "kpi" },
      { when: "percent_of_whole", chart: "pie" },
    ]);
    const replaced = setResultRule(both, "single_row", "table");
    expect(replaced.result_rules?.[0]).toEqual({ when: "single_row", chart: "table" });
    const cleared = setResultRule(setResultRule(replaced, "single_row", ""), "percent_of_whole", "");
    expect("result_rules" in cleared).toBe(false);
  });

  it("clones into the same family and refuses removing the last editable shape", () => {
    const added = addClonedShape(SAMPLE_DOC, "kpi_single_measure", "my_custom_kpi");
    expect(added.ok).toBe(true);
    if (!added.ok) return;
    expect(added.doc.families.kpi.map((e) => e.id)).toContain("my_custom_kpi");
    const clone = added.doc.families.kpi.find((e) => e.id === "my_custom_kpi");
    const source = SAMPLE_DOC.families.kpi.find((e) => e.id === "kpi_single_measure");
    expect(clone?.description).toBe(source?.description);
    expect(added.doc.families.guards[0].id).toBe("unsupported_no_values");
    const afterBreakdown = removeEditableShape(added.doc, "single_category_breakdown");
    expect(afterBreakdown.ok).toBe(true);
    if (!afterBreakdown.ok) return;
    const afterKpi = removeEditableShape(afterBreakdown.doc, "kpi_single_measure");
    expect(afterKpi.ok).toBe(true);
    if (!afterKpi.ok) return;
    const last = removeEditableShape(afterKpi.doc, "my_custom_kpi");
    expect(last.ok).toBe(false);
    if (last.ok) return;
    expect(last.error).toBe("last");
  });
});

describe("ShapesTab form", () => {
  it("starts on built-in defaults with fields disabled and JSON hidden", async () => {
    renderTab({ text: "", savedDocument: null });
    await screen.findByLabelText("Query shape");
    expect(screen.getByLabelText("Use built-in defaults")).toBeChecked();
    expect(screen.getByLabelText("Planning instructions")).toBeDisabled();
    expect(screen.queryByLabelText("Shape registry (JSON)")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Review with AI" })).toBeDisabled();
  });

  it("enables the form when customising for this project", async () => {
    const user = userEvent.setup();
    const { onTextChange } = renderTab({ text: "", savedDocument: null });
    await screen.findByLabelText("Query shape");
    await user.click(screen.getByLabelText("Customise for this project"));
    await waitFor(() => expect(onTextChange).toHaveBeenCalled());
    expect(screen.getByLabelText("Planning instructions")).toBeEnabled();
    const doc = JSON.parse(onTextChange.mock.calls.at(-1)?.[0] as string) as ShapeDocument;
    expect(doc.families.guards).toHaveLength(1);
    expect(doc.families.review_table_coverage).toHaveLength(1);
  });

  it("hides catalogue and guard rows from the shape dropdown", async () => {
    const user = userEvent.setup();
    renderTab({ text: serializeDocument(SAMPLE_DOC) });
    await screen.findByLabelText("Query shape");
    await user.click(screen.getByLabelText("Query shape"));
    const options = screen.getAllByRole("option").map((el) => el.textContent);
    expect(options).toContain("One total");
    expect(options).toContain("One measure by category");
    expect(options.join(" ")).not.toMatch(/ambiguous/i);
    expect(options.join(" ")).not.toMatch(/unsupported_no_values/i);
    expect(options.join(" ")).not.toMatch(/hidden_in_kpi/i);
  });

  it("adds a cloned shape and keeps hidden families in the parent document", async () => {
    const user = userEvent.setup();
    const { onTextChange } = renderTab({ text: serializeDocument(SAMPLE_DOC) });
    await screen.findByLabelText("Query shape");
    await user.click(screen.getByRole("button", { name: "+ Add" }));
    await user.type(screen.getByLabelText("New shape ID"), "my_custom_kpi");
    await user.click(screen.getByRole("button", { name: "Add shape" }));
    await waitFor(() => expect(onTextChange).toHaveBeenCalled());
    const doc = JSON.parse(onTextChange.mock.calls.at(-1)?.[0] as string) as ShapeDocument;
    expect(doc.families.category_breakdown.some((e) => e.id === "my_custom_kpi")).toBe(true);
    expect(doc.families.guards[0].id).toBe("unsupported_no_values");
    expect(doc.families.review_table_coverage[0].id).toBe("ambiguous_role_shape");
  });

  it("removes an editable shape after confirm and never drops guards", async () => {
    const user = userEvent.setup();
    const { onTextChange } = renderTab({ text: serializeDocument(SAMPLE_DOC) });
    await screen.findByLabelText("Query shape");
    await user.click(screen.getByRole("button", { name: "More settings" }));
    await user.click(screen.getByRole("button", { name: "Remove" }));
    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByTestId("confirm-action-button"));
    await waitFor(() => expect(onTextChange).toHaveBeenCalled());
    const doc = JSON.parse(onTextChange.mock.calls.at(-1)?.[0] as string) as ShapeDocument;
    expect(doc.families.category_breakdown).toBeUndefined();
    expect(doc.families.guards[0].id).toBe("unsupported_no_values");
    expect(listEditable(doc).map((x) => x.entry.id)).toEqual(["kpi_single_measure"]);
  });

  it("writes a single-row result rule and removes it again", async () => {
    const user = userEvent.setup();
    const { onTextChange } = renderTab({ text: serializeDocument(SAMPLE_DOC) });
    const rulesOf = () => {
      const doc = JSON.parse(onTextChange.mock.calls.at(-1)?.[0] as string) as ShapeDocument;
      return listEditable(doc).flatMap(({ entry: e }) => e.result_rules ?? []);
    };
    await user.click(await screen.findByLabelText("If the result is a single row"));
    await user.click(screen.getByRole("option", { name: "KPI cards" }));
    await waitFor(() => expect(rulesOf()).toEqual([{ when: "single_row", chart: "kpi" }]));

    await user.click(screen.getByLabelText("If the result is a single row"));
    await user.click(screen.getByRole("option", { name: "Keep the choice above" }));
    await waitFor(() => expect(rulesOf()).toEqual([]));
  });

  it("reviews with AI using the complete draft", async () => {
    const user = userEvent.setup();
    renderTab({ text: serializeDocument(SAMPLE_DOC) });
    await screen.findByLabelText("Query shape");
    await user.click(screen.getByRole("button", { name: "Review with AI" }));
    await waitFor(() => expect(agentApi.validateShapes).toHaveBeenCalled());
    expect(agentApi.validateShapes).toHaveBeenCalledWith("proj-1", expect.objectContaining({
      families: expect.objectContaining({
        guards: expect.any(Array),
        review_table_coverage: expect.any(Array),
        kpi: expect.any(Array),
      }),
    }));
    const draft = vi.mocked(agentApi.validateShapes).mock.calls[0][1] as ShapeDocument;
    expect(draft.families.guards[0].id).toBe("unsupported_no_values");
  });

  it("does not review with AI when the JSON is not a shape document", async () => {
    renderTab({ text: '{"note":"x"}' });
    await screen.findByLabelText("Query shape");
    expect(screen.getByRole("button", { name: "Review with AI" })).toBeDisabled();
    expect(agentApi.validateShapes).not.toHaveBeenCalled();
  });

  it("does not show JSON until requested", async () => {
    const user = userEvent.setup();
    renderTab({ text: serializeDocument(SAMPLE_DOC) });
    await screen.findByLabelText("Query shape");
    expect(screen.queryByLabelText("Shape registry (JSON)")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Show JSON" }));
    expect(screen.getByLabelText("Shape registry (JSON)")).toBeInTheDocument();
    expect(screen.getByLabelText("Shape registry (JSON)")).toHaveValue(
      serializeDocument(SAMPLE_DOC),
    );
  });
});

// QSE-14 / Bug-10091: the real document is ~44 KB. Typing must not JSON.parse
// it per keystroke; form edits must not parse the text they just serialised.
describe("ShapesTab document parsing", () => {
  function parsesOf(texts: string[]) {
    const spy = vi.spyOn(JSON, "parse");
    const wanted = new Set(texts);
    return {
      count: () => spy.mock.calls.filter(([arg]) => wanted.has(arg as string)).length,
      restore: () => spy.mockRestore(),
    };
  }

  it("parses JSON-editor text once, after typing pauses", async () => {
    const user = userEvent.setup();
    const base = serializeDocument(SAMPLE_DOC);
    renderTab({ text: base });
    await screen.findByLabelText("Query shape");
    await user.click(screen.getByRole("button", { name: "Show JSON" }));
    const editor = screen.getByLabelText("Shape registry (JSON)");
    const typed = ["x", "xy", "xyz", "xyzw", "xyzwv"].map((tail) =>
      base.replace('"Plan this shape."', `"Plan this shape. ${tail}"`),
    );
    const parses = parsesOf(typed);
    try {
      for (const next of typed) fireEvent.change(editor, { target: { value: next } });
      expect(parses.count()).toBe(0);
      await waitFor(() => expect(parses.count()).toBe(1), {
        timeout: SHAPES_PARSE_DEBOUNCE_MS * 8,
      });
      await new Promise((resolve) => setTimeout(resolve, SHAPES_PARSE_DEBOUNCE_MS * 2));
      expect(parses.count()).toBe(1);
    } finally {
      parses.restore();
    }
  });

  it("does not re-parse the document a form edit serialised", async () => {
    const user = userEvent.setup();
    const { onTextChange } = renderTab({ text: serializeDocument(SAMPLE_DOC) });
    const field = await screen.findByLabelText("Planning instructions");
    const spy = vi.spyOn(JSON, "parse");
    try {
      await user.type(field, " Use revenue.");
      const emitted = new Set(onTextChange.mock.calls.map(([text]) => text as string));
      expect(emitted.size).toBeGreaterThan(5);
      await new Promise((resolve) => setTimeout(resolve, SHAPES_PARSE_DEBOUNCE_MS * 2));
      expect(spy.mock.calls.filter(([arg]) => emitted.has(arg as string))).toHaveLength(0);
    } finally {
      spy.mockRestore();
    }
    const doc = JSON.parse(onTextChange.mock.calls.at(-1)?.[0] as string) as ShapeDocument;
    expect(doc.families.category_breakdown[0].planner_instructions).toBe(
      "Plan this shape. Use revenue.",
    );
  });
});

describe("parseShapesText", () => {
  it("accepts an empty document as built-in", () => {
    expect(parseShapesText("")).toEqual({ value: null, error: null });
  });
});
