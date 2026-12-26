import { describe, it, expect, vi } from "vitest";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import sharedChatMessages from "../i18n/en/shared-chat.json";
import { ChatProvider } from "../../../shared-ui/src/providers/ChatProvider";
import { DataTableBlock } from "../../../shared-ui/src/components/DataTableBlock";
import type { AgentChatAdapter } from "../../../shared-ui/src/types/adapter";
import type { ArtifactNumericMetadata } from "../../../shared-ui/src/utils/artifactValues";

// Real en table resolution, so the test also proves the i18n keys exist
// (Bug-6518) rather than silently passing on raw-key fallback.
const t = (key: string, vars?: Record<string, string | number>) => {
  let text = (sharedChatMessages as Record<string, string>)[key] ?? key;
  if (vars) {
    for (const [name, value] of Object.entries(vars)) {
      text = text.split(`{{${name}}}`).join(String(value));
    }
  }
  return text;
};

function renderTable(
  rows: Record<string, unknown>[],
  maxRows?: number,
  displayRows?: Record<string, string>[],
  numericMetadata?: ArtifactNumericMetadata,
  memberLabels?: Record<string, string>[],
) {
  return render(
    <ChatProvider
      adapter={{} as AgentChatAdapter}
      t={t}
      projectId="proj-1"
      config={null}
    >
      <DataTableBlock rows={rows} maxRows={maxRows} displayRows={displayRows} numericMetadata={numericMetadata} memberLabels={memberLabels} />
    </ChatProvider>,
  );
}

describe("DataTableBlock result values", () => {
  it("copies governed decimal strings as numbers and keeps formula-like text literal", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    const descriptor = Object.getOwnPropertyDescriptor(navigator, "clipboard");
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
    try {
      renderTable([{
        amount: "-12.5",
        balance: "-0.125000000000000001",
        code: "-12.5",
        caption: "=1+2",
        invalid_amount: "=2+3",
        constructor: "Label",
        "SKU v2": "SKU-ABC123",
        "99-99-9999": "2023-02-29",
        "02/2026": "2024-02-29",
        "2026-12-03T25:00": "2026-12-03T12:30+05:60",
        "2026-12-03T12:30Z": "28:15",
      }, { code: "2" }, { code: "2.0" }], undefined, undefined, {
        decimal_columns: ["amount", "invalid_amount"],
        column_types: { balance: "NUMERIC(20,18)", code: "text" },
      });
      fireEvent.click(screen.getByRole("button", { name: t("dataTable.copy") }));
      await waitFor(() => expect(writeText).toHaveBeenCalledWith(
        [
          "amount\tbalance\tcode\tcaption\tinvalid_amount\tconstructor\tSKU v2\t99-99-9999\t'02/2026\t2026-12-03T25:00\t'2026-12-03T12:30Z",
          "-12.5\t-0.125000000000000001\t'-12.5\t'=1+2\t'=2+3\tLabel\tSKU-ABC123\t2023-02-29\t'2024-02-29\t2026-12-03T12:30+05:60\t'28:15",
          "\t\t'2\t\t\t\t\t\t\t\t",
          "\t\t'2.0\t\t\t\t\t\t\t\t",
        ].join("\n"),
      ));
    } finally {
      if (descriptor) Object.defineProperty(navigator, "clipboard", descriptor);
      else Reflect.deleteProperty(navigator, "clipboard");
    }
  });

  it("shows and copies distinct captions for equal-looking members after sorting", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    const descriptor = Object.getOwnPropertyDescriptor(navigator, "clipboard");
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
    try {
      renderTable([
        { member: "12.50", amount: 9 },
        { member: "12.50", amount: 4 },
        { member: null, amount: 1 },
        { member: "", amount: 2 },
        { member: "—", amount: 3 },
        { member: "=1+2", amount: 5 },
        { member: -1, amount: 6 },
        { member: "-1.0", amount: 7 },
        { member: false, amount: 8 },
        { member: "-2.0", amount: 10 },
        { member: -2, amount: 11 },
        { member: "2.0", amount: 12 },
        { member: 2, amount: 13 },
        { member: 1.0000000000000002, amount: 14 },
        { member: "'2.0", amount: 15 },
      ], undefined, undefined, { decimal_columns: ["member"] }, [
        {}, { member: '"12.50"' }, { member: "NULL" }, { member: '""' }, {}, {},
        { member: "-1.0" }, { member: '"-1.0"' }, { member: "false" },
        { member: "-2.0" }, {},
        { member: "2.0" }, {}, { member: "1.0000000000000002" }, {},
      ]);
      fireEvent.click(screen.getByText("Amount"));
      expect(screen.getAllByRole("cell").map(cell => cell.textContent)).toEqual([
        "NULL", "1", '""', "2", "—", "3", '"12.50"', "4", "=1+2", "5",
        "-1.0", "6", '"-1.0"', "7", "false", "8", "12.50", "9", "-2.0", "10", "-2", "11",
        "2.0", "12", "2", "13", "1.0000000000000002", "14", "'2.0", "15",
      ]);
      fireEvent.click(screen.getByRole("button", { name: t("dataTable.copy") }));
      await waitFor(() => expect(writeText).toHaveBeenCalledWith(
        [
          "member\tamount", "'NULL\t1", `"'"""""\t2`, "—\t3", `"'""12.50"""\t4`, "'=1+2\t5",
          "-1\t6", `"'""-1.0"""\t7`, "false\t8", "12.50\t9", "'-2.0\t10", "-2\t11",
          "'2.0\t12", "2\t13", "'1.0000000000000002\t14", "''2.0\t15",
        ].join("\n"),
      ));
    } finally {
      if (descriptor) Object.defineProperty(navigator, "clipboard", descriptor);
      else Reflect.deleteProperty(navigator, "clipboard");
    }
  });

  it("preserves text codes and exact decimals in ordinary columns", () => {
    const row = {
      merchant_code: "04521",
      account_number: "9007199254740993",
      share: "0.00420000000000000001",
    };
    renderTable([row]);
    expect(screen.getAllByRole("cell").map((cell) => cell.textContent)).toEqual(
      Object.values(row),
    );
  });

  it("shows the returned precision of numbers without inferring a format", () => {
    renderTable([{ fiscal_year_number: 2024, revenue: 1200000, change: -0.0042 }]);
    expect(screen.getAllByRole("cell").map((cell) => cell.textContent)).toEqual(
      ["2024", "1200000", "-0.0042"],
    );
  });
});

it("uses the governed cell text after sorting by the returned values", () => {
  renderTable(
    [{ rate: 0.12 }, { rate: 0.0042 }],
    undefined,
    [{ rate: "12%" }, { rate: "0.0042" }],
  );
  fireEvent.click(screen.getByText("Rate"));
  const cells = screen.getAllByRole("cell");
  expect(cells.map((cell) => cell.textContent)).toEqual(["0.0042", "12%"]);
});

describe("DataTableBlock i18n contract (Bug-6518)", () => {
  it("renders the localized over-limit message", () => {
    renderTable([{ a: 1 }, { a: 2 }, { a: 3 }], 2);
    expect(
      screen.getByText(/Results exceed the display limit/i),
    ).toBeInTheDocument();
  });

  it("localizes boolean cells via the i18n table", () => {
    renderTable([{ active: true }, { active: false }]);
    const rowgroup = screen.getAllByRole("rowgroup");
    // body rowgroup holds the data cells
    const body = rowgroup[rowgroup.length - 1];
    expect(within(body).getByText("Yes")).toBeInTheDocument();
    expect(within(body).getByText("No")).toBeInTheDocument();
  });
});
