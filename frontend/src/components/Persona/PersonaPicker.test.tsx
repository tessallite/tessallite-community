import { fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { I18nContext, getMessages } from "../../i18n";
import PersonaPicker from "./PersonaPicker";

const TECHNICAL = { id: "technical", name: "Technical" };
const metadata = vi.hoisted(() => ({
  personas: { isLoading: false, data: [] as { id: string; name: string; applies_by_default?: boolean }[] },
  groups: { isLoading: false, isError: false, data: [] as { id: string; name: string }[] | undefined },
}));
vi.mock("../../api/hooks", () => ({
  useFactGroups: () => metadata.groups,
  usePersonas: () => metadata.personas,
}));

describe("PersonaPicker initial selection", () => {
  beforeEach(() => { metadata.personas = { isLoading: false, data: [TECHNICAL] }; });
  it("shows a readable automatic-access label instead of the internal sentinel", () => {
    render(<I18nContext.Provider value={getMessages("en")}>
      <PersonaPicker projectId="p1" modelId="m1" value={null} onChange={vi.fn()} />
    </I18nContext.Provider>);
    expect(screen.getByRole("combobox", { name: /Persona/i })).toHaveTextContent("Automatic (current access)");
    const native = document.querySelector("input.MuiSelect-nativeInput");
    expect(native).not.toBeNull();
    expect(native?.getAttribute("aria-labelledby") || (native && native.labels && native.labels.length)).toBeTruthy();
    expect(screen.queryByText("__none__")).not.toBeInTheDocument();
  });
});
describe("paired working-scope choices", () => {
  beforeEach(() => { metadata.groups = { isLoading: false, isError: false, data: [] }; });
  const mount = (group: string | null = null, change = vi.fn()) => render(
    <I18nContext.Provider value={getMessages("en")}>
      <PersonaPicker projectId="p" modelId="m" value={null} onChange={vi.fn()}
        factGroupValue={group} onFactGroupChange={change} />
    </I18nContext.Provider>);

  it("adds a labelled declared-ID group choice for multiple groups and keeps automatic explicit", () => {
    metadata.groups.data = [{ id: "g1", name: "Sales" }, { id: "g2", name: "Budget" }];
    const change = vi.fn();
    mount(null, change);
    const picker = screen.getByRole("combobox", { name: "Fact group" });
    expect(picker).toHaveTextContent("Automatic (model context)");
    fireEvent.mouseDown(picker);
    fireEvent.click(within(screen.getByRole("listbox")).getByRole("option", { name: "Budget" }));
    expect(change).toHaveBeenCalledWith("g2");
  });

  it("does not say it is loading when no model is chosen yet", () => {
    metadata.groups = { isLoading: false, isError: false, data: undefined };
    render(<I18nContext.Provider value={getMessages("en")}>
      <PersonaPicker projectId="p" modelId="" value={null} onChange={vi.fn()}
        factGroupValue={null} onFactGroupChange={vi.fn()} />
    </I18nContext.Provider>);
    expect(screen.queryByRole("status")).toBeNull();
    expect(screen.queryByText("Loading working-scope choices…")).toBeNull();
  });

  it.each([[], [{ id: "g1", name: "Sales" }]])("does not add an unnecessary dropdown for zero/one groups", (groups) => {
    metadata.groups.data = groups;
    mount();
    expect(screen.queryByRole("combobox", { name: "Fact group" })).toBeNull();
  });

  it("preserves a missing group as an unavailable choice instead of automatic", () => {
    const change = vi.fn();
    mount("removed", change);
    expect(screen.getByRole("combobox", { name: "Fact group" })).toHaveTextContent("Unavailable (removed)");
    expect(screen.getByRole("alert")).toHaveTextContent("Choose a valid selection explicitly");
    expect(change).not.toHaveBeenCalled();
  });

  it("failed metadata is an error, not an empty or unrestricted group choice", () => {
    metadata.groups = { isLoading: false, isError: true, data: undefined };
    mount("g1");
    expect(screen.getByRole("alert")).toHaveTextContent("could not be loaded");
    expect(screen.getByRole("combobox", { name: "Fact group" })).toHaveAttribute("aria-disabled", "true");
  });
});

describe("a single persona that applies by default", () => {
  beforeEach(() => { metadata.groups = { isLoading: false, isError: false, data: [] }; });
  const mount = (value: string | null) => render(<I18nContext.Provider value={getMessages("en")}>
    <PersonaPicker projectId="p" modelId="m" value={value} onChange={vi.fn()} />
  </I18nContext.Provider>);

  it("is shown as a fixed value, not a selector, because Automatic resolves to it", () => {
    metadata.personas = { isLoading: false, data: [{ ...TECHNICAL, applies_by_default: true }] };
    mount(null);
    expect(screen.queryByRole("combobox", { name: /Persona/i })).toBeNull();
    expect(screen.getByText("Persona: Technical")).toBeInTheDocument();
  });

  it("stays a selector when Automatic is a different choice (not the default persona)", () => {
    metadata.personas = { isLoading: false, data: [TECHNICAL] };
    mount(null);
    expect(screen.getByRole("combobox", { name: /Persona/i })).toBeInTheDocument();
  });

  it("keeps a stale explicit choice visible as a selector with its warning", () => {
    metadata.personas = { isLoading: false, data: [{ ...TECHNICAL, applies_by_default: true }] };
    mount("deleted-persona");
    expect(screen.getByRole("combobox", { name: /Persona/i })).toBeInTheDocument();
    expect(screen.queryByText("Persona: Technical")).toBeNull();
    expect(screen.getByText(/selected persona or fact group is unavailable/i)).toBeInTheDocument();
  });
});
