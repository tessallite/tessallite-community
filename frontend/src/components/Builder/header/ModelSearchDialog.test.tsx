import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { I18nContext } from "../../../i18n";
import en from "../../../i18n";
import { useBuilderStore } from "../../../store/builderStore";
import { useModelBuilderChrome } from "../../../store/modelBuilderChrome";
import ModelSearchDialog from "./ModelSearchDialog";

// Search shows what the model service says the current scope can see; the
// test controls that verdict through the availability hook.
const allows = vi.fn((_kind: string, _id: string) => true);
vi.mock("../../../api/hooks", () => ({
  useTargetAvailability: () => ({ allows, targets: new Map() }),
}));

const onOpenSettings = vi.fn();

function renderDialog(canReadModelPolicy = true, canReadConnections = canReadModelPolicy, extraTables: { id: string; name: string }[] = []) {
  return render(
    <I18nContext.Provider value={en as Record<string, string>}>
      <ModelSearchDialog
        projectId="p1"
        modelId="m1"
        toolAccess={{ canReadModelPolicy, canReadConnections }}
        tables={[
          ...extraTables,
          { id: "t1", display_name: "payments", alias: "cashflow", name: "transactions", physical_name: "fact_receipts" },
          { id: "t2", display_name: "dim_payment_status" },
        ]}
        dimensions={[{ id: "d1", name: "Payment status" }]}
        measures={[{ id: "m1", name: "Payment amount" }]}
        hierarchies={[{ id: "h1", name: "Payment calendar" }]}
        onOpenSettings={onOpenSettings}
      />
    </I18nContext.Provider>,
  );
}

function openSearch() {
  act(() => useModelBuilderChrome.getState().setSearchOpen(true));
}

describe("ModelSearchDialog (redesign spec 3)", () => {
  beforeEach(() => {
    act(() => {
      useBuilderStore.getState().reset();
      useModelBuilderChrome.getState().setSearchOpen(false);
    });
    allows.mockImplementation(() => true);
    onOpenSettings.mockReset();
  });

  it.each([true, false])("reports extra matches only when the ninth table is available (%s)", async (visible) => {
    allows.mockImplementation((_kind, id) => visible || id !== "row8");
    renderDialog(true, true, Array.from({ length: 9 }, (_, n) => ({ id: `row${n}`, name: `Ledger ${n}` })));
    openSearch();
    await userEvent.keyboard("Ledger");
    expect(screen.getAllByRole("option")).toHaveLength(8);
    expect(Boolean(screen.queryByText(/refine your search for more/i))).toBe(visible);
  });

  it.each([false, true])("offers Personas in read-only search according to policy access (%s)", async (allowed) => {
    act(() => useBuilderStore.getState().setReadOnly(true));
    renderDialog(allowed);
    openSearch();
    await userEvent.keyboard("Personas{Enter}");
    expect(useBuilderStore.getState().activePanel).toBe(allowed ? "personas" : null);
  });

  it("opens a tool's panel with Enter on the first result", async () => {
    renderDialog();
    openSearch();
    await userEvent.keyboard("Glossary");
    await userEvent.keyboard("{Enter}");
    expect(useBuilderStore.getState().activePanel).toBe("glossary");
    expect(useModelBuilderChrome.getState().searchOpen).toBe(false);
  });

  it.each(["canvas", "kpi-scorecard"] as const)("centres a table from %s after leaving open tools", async (tab) => {
    act(() => {
      const store = useBuilderStore.getState();
      store.setMiniTab(tab);
      store.openPanel("joins");
      store.setConnectingMode(true);
      store.setDrawerExpanded(true);
      store.openTableDrawer("old-table");
    });
    renderDialog();
    openSearch();
    await userEvent.keyboard("dim_payment{Enter}");
    const state = useBuilderStore.getState();
    expect(state.miniTab).toBe("canvas");
    expect(state.pendingCenterTableId).toBe("t2");
    expect(state.activePanel).toBeNull();
    expect(state.tableDrawerTableId).toBeNull();
    expect(state.drawerExpanded).toBe(false);
    expect(state.isConnectingMode).toBe(false);
  });

  it.each([false, true])("applies Joins activation for read-only=%s", async (readOnly) => {
    act(() => useBuilderStore.getState().setReadOnly(readOnly));
    renderDialog();
    openSearch();
    await userEvent.keyboard("Joins");
    const result = screen.queryByTestId("model-search-result-tool:joins");
    if (readOnly) {
      expect(result).toBeNull();
    } else {
      await userEvent.click(result!);
      expect(useBuilderStore.getState().activePanel).toBe("joins");
      expect(useBuilderStore.getState().isConnectingMode).toBe(true);
    }
  });

  it("opens a measure's panel and asks the panel to highlight it", async () => {
    renderDialog();
    openSearch();
    await userEvent.keyboard("amount");
    await userEvent.keyboard("{ArrowDown}{ArrowUp}{Enter}");
    expect(useBuilderStore.getState().activePanel).toBe("measures");
    expect(useBuilderStore.getState().searchFocus).toEqual({ kind: "measure", id: "m1" });
  });

  it.each([true, false])("uses model permission %s to find Data Tags in read-only mode", async (allowed) => {
    act(() => useBuilderStore.getState().setReadOnly(true));
    renderDialog(allowed);
    openSearch();
    await userEvent.keyboard("Data Tags{Enter}");
    expect(useBuilderStore.getState().activePanel).toBe(allowed ? "data-tags" : null);
  });

  it("lets a model-only modeller open Row Security without exposing project Connections", async () => {
    renderDialog(true, false);
    openSearch();
    await userEvent.keyboard("Connections");
    expect(screen.queryByTestId("model-search-result-tool:connections")).toBeNull();
    await userEvent.clear(screen.getByRole("combobox"));
    await userEvent.keyboard("Row Security{Enter}");
    expect(useBuilderStore.getState().activePanel).toBe("row-security");
  });

  it.each(["payments", "CASHFLOW", "transactions", "fact_receipts"])(
    "finds the same visible table by %s with its preferred display label",
    async (identifier) => {
      renderDialog();
      openSearch();
      await userEvent.keyboard(identifier);
      const result = screen.getByTestId("model-search-result-table:t1");
      expect(result).toHaveTextContent("payments");
      await userEvent.click(result);
      expect(useBuilderStore.getState().selectedObjectId).toBe("t1");
      expect(useModelBuilderChrome.getState().searchOpen).toBe(false);
    },
  );

  it("keeps a table hidden when an alternative identifier matches", async () => {
    allows.mockImplementation((kind: string, id: string) => !(kind === "table" && id === "t1"));
    renderDialog();
    openSearch();
    await userEvent.keyboard("cashflow");
    expect(screen.queryByTestId("model-search-result-table:t1")).toBeNull();
  });

  it("groups results in the specified order and moves with the arrow keys", async () => {
    renderDialog();
    openSearch();
    await userEvent.keyboard("pay");
    const options = screen.getAllByRole("option");
    expect(options.map((o) => o.getAttribute("data-testid"))).toEqual([
      "model-search-result-table:t1",
      "model-search-result-table:t2",
      "model-search-result-dimension:d1",
      "model-search-result-measure:m1",
      "model-search-result-hierarchy:h1",
    ]);
    expect(options[0]).toHaveAttribute("aria-selected", "true");
    await userEvent.keyboard("{ArrowDown}");
    expect(screen.getAllByRole("option")[1]).toHaveAttribute("aria-selected", "true");
  });

  it("leaves out objects the current View as scope cannot see", async () => {
    allows.mockImplementation((kind: string, id: string) => !(kind === "table" && id === "t2"));
    renderDialog();
    openSearch();
    await userEvent.keyboard("dim_payment");
    expect(screen.queryByTestId("model-search-result-table:t2")).toBeNull();
    expect(screen.getByText('No matches for "dim_payment".')).toBeInTheDocument();
  });

  it("opens the model settings", async () => {
    renderDialog();
    openSearch();
    await userEvent.keyboard("model settings{Enter}");
    expect(onOpenSettings).toHaveBeenCalledOnce();
  });
});
