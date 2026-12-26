import { describe, it, expect, beforeEach, afterEach } from "vitest";
import { render, screen, act, fireEvent, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { I18nContext } from "../../i18n";
import en from "../../i18n";
import { useBuilderStore } from "../../store/builderStore";
import Toolbelt, { TOOLBELT_SCROLL_SX } from "./Toolbelt";
import { PINNED_TOOLS, RAIL_ENTRIES, allTools } from "./toolbeltConfig";

// F-026-09: the Joins tool starts a canvas write (connection-drawing mode). In a
// read-only builder session (viewer role / ?readonly=1) the canvas handles are
// inert, so the tool must be disabled and must not enter connecting mode.
function renderToolbelt(
  direction: "ltr" | "rtl" = "ltr", canReadModelPolicy = true, canReadConnections = true,
) {
  return render(
    <ThemeProvider theme={createTheme({ direction })}>
      <I18nContext.Provider value={en as Record<string, string>}>
        <div dir={direction}>
          <Toolbelt canReadModelPolicy={canReadModelPolicy} canReadConnections={canReadConnections} />
        </div>
      </I18nContext.Provider>
    </ThemeProvider>,
  );
}

// The redesign groups tools into click-opened flyouts; Joins sits in Data Model.
function openGroup(id: string) {
  fireEvent.click(screen.getByTestId(`tool-group-${id}`));
  return screen.getByTestId(`toolbelt-flyout-${id}`);
}

describe("Toolbelt scrollbar visibility contract (Bug-9537)", () => {
  const sx = TOOLBELT_SCROLL_SX as unknown as Record<string, Record<string, unknown>>;

  it("hides the vertical scrollbar by default so it cannot cover the collapsed icons", () => {
    expect(sx.scrollbarWidth).toBe("none");
    expect(sx["&::-webkit-scrollbar"].width).toBe(0);
  });

  it("reveals the scrollbar while the mouse hovers over the toolbelt", () => {
    expect(sx["&:hover"].scrollbarWidth).toBe("thin");
    expect(sx["&:hover::-webkit-scrollbar"].width).toBe(5);
  });

  it("keeps the scroll path enabled unconditionally (Bug-7407)", () => {
    expect(sx.overflowY).toBe("auto");
  });
});

describe("Toolbelt read-only gating (F-026-09)", () => {
  beforeEach(() => act(() => useBuilderStore.getState().reset()));
  afterEach(() => act(() => useBuilderStore.getState().reset()));

  it("disables the Joins tool when the session is read-only", () => {
    act(() => useBuilderStore.getState().setReadOnly(true));
    renderToolbelt();
    openGroup("data-model");
    expect(screen.getByTestId("tool-joins")).toHaveAttribute("aria-disabled", "true");
  });

  it("enables the Joins tool when the session is editable", () => {
    act(() => useBuilderStore.getState().setReadOnly(false));
    renderToolbelt();
    openGroup("data-model");
    expect(screen.getByTestId("tool-joins")).not.toHaveAttribute("aria-disabled", "true");
  });

  it("clicking the disabled Joins tool never enters connecting mode", () => {
    act(() => useBuilderStore.getState().setReadOnly(true));
    renderToolbelt();
    openGroup("data-model");
    fireEvent.click(screen.getByTestId("tool-joins"));
    expect(useBuilderStore.getState().isConnectingMode).toBe(false);
  });

  it("keeps the other panels open for viewing in a read-only session", () => {
    act(() => useBuilderStore.getState().setReadOnly(true));
    renderToolbelt("ltr", false, false);
    openGroup("data-model");
    fireEvent.click(screen.getByTestId("tool-measures"));
    expect(useBuilderStore.getState().activePanel).toBe("measures");
    openGroup("governance");
    expect(screen.queryByRole("menuitem", { name: "Data Tags" })).toBeNull();
    fireEvent.click(screen.getByRole("menuitem", { name: "Glossary" }));
    expect(useBuilderStore.getState().activePanel).toBe("glossary");
    expect(screen.queryByTestId("tool-group-data-sources")).toBeNull();
    openGroup("performance");
    expect(screen.queryByTestId("tool-aggregates")).toBeNull();
    expect(screen.queryByTestId("tool-pockets")).toBeNull();
    expect(screen.getByTestId("tool-named-sets")).toBeVisible();
    expect(screen.queryByTestId("tool-group-security")).toBeNull();
  });

  it("opens Personas for a modeller inspecting policy in read-only mode", () => {
    act(() => useBuilderStore.getState().setReadOnly(true));
    renderToolbelt();
    fireEvent.click(within(openGroup("security")).getByRole("menuitem", { name: "Personas" }));
    expect(useBuilderStore.getState().activePanel).toBe("personas");
  });

  it("opens Data Tags for a modeller in read-only mode", () => {
    act(() => useBuilderStore.getState().setReadOnly(true));
    renderToolbelt();
    openGroup("governance");
    fireEvent.click(screen.getByRole("menuitem", { name: "Data Tags" }));
    expect(useBuilderStore.getState().activePanel).toBe("data-tags");
  });
});

describe("Grouped toolbelt (redesign spec 1)", () => {
  beforeEach(() => act(() => {
    useBuilderStore.getState().reset();
    useBuilderStore.getState().setReadOnly(false);
  }));
  afterEach(() => act(() => useBuilderStore.getState().reset()));

  // Seven groups, three single tools and two pinned tools. (The handoff's
  // "13 rail entries" miscounts; its own table lists these twelve.)
  it("holds all 29 tools in 12 rail entries without dropping or repeating one", () => {
    const panels = allTools().map((x) => x.tool.panel);
    expect(panels).toHaveLength(29);
    expect(new Set(panels).size).toBe(29);
    const railEntries = RAIL_ENTRIES.filter((e) => e.kind !== "divider").length + PINNED_TOOLS.length;
    expect(railEntries).toBe(12);
  });

  it("opens shared dimensions directly from Data Model", () => {
    renderToolbelt();
    openGroup("data-model");
    const tool = screen.getByTestId("tool-conformed-dimensions");
    expect(tool).toHaveAccessibleName("Conformed dimensions");
    fireEvent.click(tool);
    expect(useBuilderStore.getState().activePanel).toBe("conformed-dimensions");
  });

  for (const direction of ["ltr", "rtl"] as const) {
    it(`opens every tool's panel through its group (${direction})`, () => {
      renderToolbelt(direction);
      for (const entry of RAIL_ENTRIES) {
        if (entry.kind === "divider") continue;
        const tools = entry.kind === "group" ? entry.group.tools : [entry.tool];
        for (const tool of tools) {
          act(() => useBuilderStore.getState().closePanel());
          if (entry.kind === "group") openGroup(entry.group.id);
          fireEvent.click(screen.getByTestId(`tool-${tool.panel}`));
          if (tool.panel === "joins") {
            // Joins also enters connection drawing mode, as before.
            expect(useBuilderStore.getState().isConnectingMode).toBe(true);
          }
          expect(useBuilderStore.getState().activePanel).toBe(tool.panel);
        }
      }
      for (const tool of PINNED_TOOLS) {
        act(() => useBuilderStore.getState().closePanel());
        fireEvent.click(screen.getByTestId(`tool-${tool.panel}`));
        expect(useBuilderStore.getState().activePanel).toBe(tool.panel);
      }
    });
  }

  it("shows the active state on the group whose panel is open", () => {
    renderToolbelt();
    expect(screen.getByTestId("tool-group-performance")).toHaveAttribute("data-active", "false");
    act(() => useBuilderStore.getState().openPanel("pockets"));
    expect(screen.getByTestId("tool-group-performance")).toHaveAttribute("data-active", "true");
    expect(screen.getByTestId("tool-group-security")).toHaveAttribute("data-active", "false");
  });

  it("works by keyboard: Enter opens, arrows move, Esc closes and returns focus", async () => {
    const user = userEvent.setup();
    renderToolbelt();
    const group = screen.getByTestId("tool-group-security");
    group.focus();
    await user.keyboard("{Enter}");
    const flyout = screen.getByTestId("toolbelt-flyout-security");
    const items = within(flyout).getAllByRole("menuitem");
    expect(items).toHaveLength(2);
    expect(items[0]).toHaveFocus();
    await user.keyboard("{ArrowDown}");
    expect(items[1]).toHaveFocus();
    await user.keyboard("{Escape}");
    expect(screen.queryByTestId("toolbelt-flyout-security")).toBeNull();
    expect(group).toHaveFocus();
  });

  it("closes the flyout once a tool is chosen", () => {
    renderToolbelt();
    openGroup("governance");
    fireEvent.click(screen.getByTestId("tool-glossary"));
    expect(useBuilderStore.getState().activePanel).toBe("glossary");
    expect(screen.queryByTestId("toolbelt-flyout-governance")).toBeNull();
  });
});
