import { fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { I18nContext, getMessages } from "../../i18n";
import ModelPersonaPickers, {
  foreignOperandModelIds,
  measuresNamedInSql,
  modelPersonasFor,
} from "./ModelPersonaPickers";

// Bug-10508: only the personas the caller has on each model (the same
// for-audience personas API the home picker uses).
vi.mock("../../api/hooks", () => ({
  useFactGroups: (_projectId: string, modelId: string) => ({ data: modelId === "m-2" ? [{ id: "g-budget", name: "Budget facts" }, { id: "g-actual", name: "Actual facts" }] : [], isLoading: false }),
  usePersonas: (_projectId: string, modelId: string) => ({
    isLoading: false,
    data: modelId === "m-2" ? [{ id: "p-2", name: "Budget analyst" }] : [],
  }),
  useModels: () => ({ data: [{ id: "m-2", display_name: "Budget model", slug: "budget" }] }),
}));

const composite = (id: string, name: string, models: string[]) => ({
  id, name,
  composite_program: {
    operands: models.map((model_id, i) => ({ id: `o${i}`, model_id, measure_id: `x${i}` })),
    combine: { const: 0 },
  },
});

describe("foreignOperandModelIds", () => {
  it("is empty for a single-model query", () => {
    expect(foreignOperandModelIds([{ composite_program: null }, composite("c", "C", ["m-1"])], "m-1")).toEqual([]);
  });
  it("lists every other model a composite operand reads, once", () => {
    expect(foreignOperandModelIds(
      [composite("a", "A", ["m-1", "m-3"]), composite("b", "B", ["M-1", "m-2", "m-3"])], "m-1",
    )).toEqual(["m-2", "m-3"]);
  });
});

describe("measuresNamedInSql", () => {
  const measures = [{ name: "Margin" }, { name: "Net Plan" }, { name: "Revenue" }];
  it("finds measure names used as identifiers, ignoring literals and comments", () => {
    const sql = `SELECT margin, "Net Plan" FROM m WHERE region = 'Revenue' -- Revenue\n/* Revenue */`;
    expect(measuresNamedInSql(sql, measures).map((m) => m.name)).toEqual(["Margin", "Net Plan"]);
  });
});

describe("bracket-quoted composite names", () => {
  it("keeps spaces and escaped brackets, ignoring the same names in strings and comments", () => {
    const measures = [
      composite("gross", "Gross Margin", ["home", "m-2"]),
      composite("escaped", "Plan] Margin", ["home", "m-3"]),
      composite("literal", "Hidden Plan", ["home", "m-4"]),
    ];
    const selected = measuresNamedInSql(
      `SELECT [Gross Margin], [Plan]] Margin] FROM m WHERE note = '[Hidden Plan]' -- [Hidden Plan]\n/* [Hidden Plan] */`,
      measures,
    );
    expect(selected.map((m) => m.name)).toEqual(["Gross Margin", "Plan] Margin"]);
    expect(foreignOperandModelIds(selected, "home")).toEqual(["m-2", "m-3"]);
    expect(modelPersonasFor({ "m-2": "chosen", "m-4": "unused" }, ["m-2", "m-3"]))
      .toEqual({ "m-2": "chosen" });
  });
});

describe("modelPersonasFor", () => {
  it("keeps only choices for the query's current other models", () => {
    expect(modelPersonasFor({ "m-2": "p-2", "m-9": "p-9" }, ["m-2"])).toEqual({ "m-2": "p-2" });
    expect(modelPersonasFor({ "m-9": "p-9" }, ["m-2"])).toBeUndefined();
  });
});

describe("ModelPersonaPickers", () => {
  function mount(modelIds: string[], onChange = vi.fn()) {
    return render(
      <I18nContext.Provider value={getMessages("en")}>
        <ModelPersonaPickers projectId="p" modelIds={modelIds} value={{}} onChange={onChange} />
      </I18nContext.Provider>,
    );
  }

  it("renders nothing for a single-model query", () => {
    const { container } = mount([]);
    expect(container).toBeEmptyDOMElement();
  });

  it("offers a persona per other model, named after the model", async () => {
    const onChange = vi.fn();
    mount(["m-2"], onChange);
    expect(screen.getByTestId("model-persona-pickers")).toBeInTheDocument();
    expect(screen.getAllByText("Persona for Budget model").length).toBeGreaterThan(0);
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Persona for Budget model" }));
    await userEvent.click(within(screen.getByRole("listbox")).getByRole("option", { name: "Budget analyst" }));
    expect(onChange).toHaveBeenCalledWith({ "m-2": "p-2" });
  });
});
describe("foreign group choices", () => {
  it("updates only the foreign model choice, including Automatic, without rewriting persona choices", async () => {
    const onChange = vi.fn();
    const onFactGroupChange = vi.fn();
    render(<I18nContext.Provider value={getMessages("en")}>
      <ModelPersonaPickers projectId="p" modelIds={["m-2"]} value={{"m-2": "p-2"}}
        onChange={onChange} factGroupValue={{"m-2": "g-budget"}} onFactGroupChange={onFactGroupChange} />
    </I18nContext.Provider>);
    fireEvent.mouseDown(screen.getByRole("combobox", {name: "Fact group for Budget model"}));
    await userEvent.click(within(screen.getByRole("listbox")).getByRole("option", {name: "Actual facts"}));
    expect(onFactGroupChange).toHaveBeenCalledWith({"m-2": "g-actual"});
    expect(onChange).not.toHaveBeenCalled();
    fireEvent.mouseDown(screen.getByRole("combobox", {name: "Fact group for Budget model"}));
    await userEvent.click(within(screen.getByRole("listbox")).getByRole("option", {name: "Automatic (model context)"}));
    expect(onFactGroupChange).toHaveBeenLastCalledWith({});
  });
});
