import { describe, expect, it, vi } from "vitest";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useState } from "react";

vi.mock("../../api/client", () => ({
  measuresApi: { list: vi.fn().mockResolvedValue([{ id: "revenue", name: "Revenue" }]) },
  factGroupsApi: { list: vi.fn().mockResolvedValue([]) },
}));

vi.mock("../../api/hooks", () => ({
  useModels: () => ({
    data: [
      { id: "model-1", display_name: "Sales", slug: "sales" },
      { id: "model-2", display_name: "Budget", slug: "budget" },
    ],
  }),
}));

import CompositeMeasureFields, { compositeProgramIsComplete } from "./CompositeMeasureFields";
import type { CompositeProgram } from "../../api/types";

// Bug-10531: with no saved program yet, the starting operand must keep one id
// across renders; a new id per render remounted its selectors.
describe("CompositeMeasureFields starting operand", () => {
  it("keeps the same operand id across renders", async () => {
    const onChange = vi.fn<(next: CompositeProgram) => void>();
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const tree = (
      <QueryClientProvider client={qc}>
        <CompositeMeasureFields projectId="p1" homeModelId="model-1" value={null} onChange={onChange} />
      </QueryClientProvider>
    );
    const { rerender } = render(tree);
    const pickModel = async (name: string) => {
      await userEvent.click(within(screen.getByTestId("composite-measure-fields")).getAllByRole("combobox")[0]);
      await userEvent.click(await screen.findByRole("option", { name }));
    };

    await pickModel("Budget");
    rerender(tree);
    await pickModel("Budget");

    expect(onChange).toHaveBeenCalledTimes(2);
    const firstId = onChange.mock.calls[0][0].operands[0].id;
    expect(firstId).toBeTruthy();
    expect(onChange.mock.calls[1][0].operands[0].id).toBe(firstId);
  });

  it("requires an explicit expression after the operand is selected", async () => {
    function Editor() {
      const [value, setValue] = useState<CompositeProgram | null>(null);
      return <>
        <CompositeMeasureFields projectId="p1" homeModelId="model-1" value={value} onChange={setValue} />
        <button disabled={!compositeProgramIsComplete(value)}>Save</button>
      </>;
    }
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<QueryClientProvider client={qc}><Editor /></QueryClientProvider>);
    const edit = within(screen.getByTestId("composite-measure-fields"));
    const user = userEvent.setup();
    await user.click(edit.getAllByRole("combobox", { name: "Measure" })[0]);
    await user.click(await screen.findByRole("option", { name: "Revenue" }));
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();

    await user.click(edit.getByRole("combobox", { name: "Step", exact: true }));
    await user.click(await screen.findByRole("option", { name: /Sales: Revenue/ }));
    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
  });

  it("keeps every digit of an entered constant in the save payload", async () => {
    const save = vi.fn<(payload: string) => void>();
    function Editor() {
      const [value, setValue] = useState<CompositeProgram>({
        operands: [{ id: "operand", model_id: "model-1", measure_id: "revenue" }],
        combine: { const: 0 },
      });
      return <>
        <CompositeMeasureFields projectId="p1" homeModelId="model-1" value={value} onChange={setValue} />
        <button disabled={!compositeProgramIsComplete(value)} onClick={() => save(JSON.stringify(value))}>
          Save
        </button>
      </>;
    }
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    qc.setQueryData(["measures", "p1", "model-1"], [{ id: "revenue", name: "Revenue" }]);
    render(<QueryClientProvider client={qc}><Editor /></QueryClientProvider>);
    const user = userEvent.setup();
    const constant = screen.getByRole("textbox", { name: "Value" });
    const saveButton = screen.getByRole("button", { name: "Save" });

    await user.clear(constant);
    await user.type(constant, "12 apples");
    expect(saveButton).toBeDisabled();
    await user.clear(constant);
    await user.type(constant, "9007199254740993");
    await user.click(saveButton);

    expect(save).toHaveBeenCalledTimes(1);
    expect(JSON.parse(save.mock.calls[0][0]).combine).toEqual({ const: "9007199254740993" });
  });
});
