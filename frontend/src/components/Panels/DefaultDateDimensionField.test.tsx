import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { DefaultDateDimensionOptions } from "../../api/types";
import DefaultDateDimensionField, {
  InheritedDefaultDateField,
  defaultDateKey,
  parseDefaultDateKey,
} from "./DefaultDateDimensionField";

const listDefaultDateDimensions = vi.fn();

vi.mock("../../api/client", () => ({
  measuresApi: {
    listDefaultDateDimensions: (...args: unknown[]) => listDefaultDateDimensions(...args),
  },
}));

vi.mock("../../i18n", () => ({
  useT: () => (key: string, vars?: Record<string, string | number>) =>
    vars ? `${key} ${Object.values(vars).join(" ")}` : key,
}));

const options: DefaultDateDimensionOptions = {
  eligible: [
    {
      dimension_id: "d1", dimension_name: "business_date", display_name: "Business date",
      kind: "column", column_id: "c1", uda_id: null, table_id: "t1",
      table_name: "payment_transaction", data_type: "date", reason: null,
    },
    {
      dimension_id: "d2", dimension_name: "effective_day", display_name: "Effective day",
      kind: "uda", column_id: null, uda_id: "u1", table_id: "t1",
      table_name: "payment_transaction", data_type: "date", reason: null,
    },
  ],
  ineligible: [
    {
      dimension_id: "d3", dimension_name: "date_key", display_name: "Date key",
      kind: "column", column_id: "c3", uda_id: null, table_id: "t1",
      table_name: "payment_transaction", data_type: "integer", reason: "not_date_type",
    },
    {
      dimension_id: "d4", dimension_name: "orphan_date", display_name: "Orphan date",
      kind: "column", column_id: "c4", uda_id: null, table_id: "t9",
      table_name: "orphan", data_type: "date", reason: "not_joined",
    },
  ],
};

function renderField(props: Partial<Parameters<typeof DefaultDateDimensionField>[0]> = {}) {
  listDefaultDateDimensions.mockResolvedValue(options);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <DefaultDateDimensionField
        projectId="p1"
        modelId="m1"
        sourceTableId="t1"
        sourceUdaId=""
        value={{ columnId: "", udaId: "" }}
        onChange={vi.fn()}
        required={false}
        {...props}
      />
    </QueryClientProvider>,
  );
}

describe("DefaultDateDimensionField (Bug-10929)", () => {
  it("asks the model service for the pick list of the measure's table", async () => {
    renderField();
    await waitFor(() =>
      expect(listDefaultDateDimensions).toHaveBeenCalledWith("p1", "m1", {
        source_table_id: "t1",
      }),
    );
  });

  it("asks by attribute when the measure is built on a user-defined attribute", async () => {
    renderField({ sourceTableId: "t1", sourceUdaId: "u7" });
    await waitFor(() =>
      expect(listDefaultDateDimensions).toHaveBeenCalledWith("p1", "m1", {
        user_defined_attribute_id: "u7",
      }),
    );
  });

  it("explains why a date is not listed and names the unjoined ones", async () => {
    renderField();
    expect(
      await screen.findByText(/measures\.defaultDateNotJoined Orphan date/),
    ).toBeTruthy();
    expect(screen.getByText(/measures\.defaultDateNotListedHelp/)).toBeTruthy();
  });

  it("marks the field as required when a semi-additive behaviour is chosen", async () => {
    renderField({ required: true });
    expect(await screen.findByText("measures.defaultDateRequired")).toBeTruthy();
  });

  it("does not ask for a date when one is chosen", async () => {
    renderField({ required: true, value: { columnId: "c1", udaId: "" } });
    expect(await screen.findByText("measures.defaultDateHelp")).toBeTruthy();
    expect(screen.queryByText("measures.defaultDateRequired")).toBeNull();
    expect(screen.queryByText("measures.defaultDateStale")).toBeNull();
  });

  it("warns when the stored date no longer qualifies", async () => {
    renderField({ value: { columnId: "c3", udaId: "" } });
    expect(await screen.findByText("measures.defaultDateStale")).toBeTruthy();
  });

  it("keeps a column and an attribute apart in the selected value", () => {
    expect(defaultDateKey({ columnId: "c1", udaId: "" })).toBe("column:c1");
    expect(defaultDateKey({ columnId: "", udaId: "u1" })).toBe("uda:u1");
    expect(defaultDateKey({ columnId: "", udaId: "" })).toBe("");
    expect(parseDefaultDateKey("column:c1")).toEqual({ columnId: "c1", udaId: "" });
    expect(parseDefaultDateKey("uda:u1")).toEqual({ columnId: "", udaId: "u1" });
    expect(parseDefaultDateKey("")).toEqual({ columnId: "", udaId: "" });
  });
});
function renderInherited(value: { columnId: string; udaId: string }) {
  listDefaultDateDimensions.mockResolvedValue(options);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <InheritedDefaultDateField
        projectId="p1"
        modelId="m1"
        baseName="Base amount"
        baseSourceTableId="t1"
        baseSourceUdaId=""
        value={value}
      />
    </QueryClientProvider>,
  );
}

describe("InheritedDefaultDateField (time variants)", () => {
  it("shows the base measure's date read-only and names the base measure", async () => {
    renderInherited({ columnId: "c1", udaId: "" });
    const field = (await screen.findByTestId(
      "inherited-default-date-dimension",
    )) as HTMLInputElement;
    await waitFor(() =>
      expect(field.value).toBe("Business date (payment_transaction)"),
    );
    expect(field.readOnly).toBe(true);
    expect(screen.getByText("measures.inheritedDateHelp Base amount")).toBeTruthy();
  });

  it("shows a date that is a user-defined attribute the same way", async () => {
    renderInherited({ columnId: "", udaId: "u1" });
    const field = (await screen.findByTestId(
      "inherited-default-date-dimension",
    )) as HTMLInputElement;
    await waitFor(() =>
      expect(field.value).toBe("Effective day (payment_transaction)"),
    );
  });

  it("says what to do when the base measure has no default date", async () => {
    renderInherited({ columnId: "", udaId: "" });
    const field = (await screen.findByTestId(
      "inherited-default-date-dimension",
    )) as HTMLInputElement;
    expect(field.value).toBe("measures.inheritedDateNotSet");
    expect(screen.getByText("measures.inheritedDateMissing Base amount")).toBeTruthy();
  });
});
