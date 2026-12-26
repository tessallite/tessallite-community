import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { I18nContext } from "../../i18n";
import en from "../../i18n";
import { useModelEditorStore } from "../../store/useModelEditorStore";
import { useBuilderStore } from "../../store/builderStore";
import { connectionsApi, personasApi } from "../../api/client";
import ModelSetupChecklist, { REQUEST_DEPLOY_EVENT, setupSteps, type SetupInput } from "./ModelSetupChecklist";

vi.mock("../../api/client", async (orig) => ({
  ...(await orig<typeof import("../../api/client")>()),
  connectionsApi: { list: vi.fn().mockResolvedValue([{ id: "c1" }]) },
  personasApi: { list: vi.fn().mockResolvedValue([]) },
}));

const empty: SetupInput = {
  connections: 0, tables: 0, factTables: 0, joins: 0, dimensions: 0,
  measures: 0, factGroups: 0, personas: 0, deployed: false,
};
const doneIds = (m: SetupInput) => setupSteps(m).filter((s) => s.done).map((s) => s.id);

describe("setup step rules (redesign spec 8)", () => {
  it("marks nothing done for an empty model", () => {
    expect(doneIds(empty)).toEqual([]);
  });

  it("needs both a dimension and a measure for the fields step", () => {
    expect(doneIds({ ...empty, dimensions: 3 })).not.toContain("fields");
    expect(doneIds({ ...empty, dimensions: 3, measures: 1 })).toContain("fields");
  });

  it("treats a single-fact model as grouped, otherwise needs a fact group (item 9)", () => {
    expect(doneIds({ ...empty, factTables: 1 })).toContain("factGroups");
    expect(doneIds({ ...empty, factTables: 2 })).not.toContain("factGroups");
    expect(doneIds({ ...empty, factTables: 2, factGroups: 1 })).toContain("factGroups");
    expect(doneIds({ ...empty, factTables: 0 })).not.toContain("factGroups");
  });

  it("marks the model secured once one persona exists (D9) and deployed once deployed", () => {
    expect(doneIds({ ...empty, personas: 1, deployed: true })).toEqual(["secure", "deploy"]);
  });
});

function renderChecklist(readOnly = false, counts: Partial<SetupInput> = {}, onClose = () => {}) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(
    <QueryClientProvider client={qc}>
      <I18nContext.Provider value={en as Record<string, string>}>
        <ModelSetupChecklist
          projectId="p1"
          modelId={`m-${Math.random()}`}
          readOnly={readOnly}
          onClose={onClose}
          counts={{ tables: 4, factTables: 1, joins: 0, dimensions: 2, measures: 1, factGroups: 0, deployed: false, ...counts }}
        />
      </I18nContext.Provider>
    </QueryClientProvider>,
  );
  return { ...view, qc };
}

describe("ModelSetupChecklist", () => {
  beforeEach(() => {
    useBuilderStore.getState().reset();
    vi.mocked(personasApi.list).mockResolvedValue([]);
  });

  it("does not cover the canvas after every setup step is complete", async () => {
    vi.mocked(personasApi.list).mockResolvedValue([
      { id: "business-id", slug: "finance", name: "Finance" },
    ] as never);
    const { qc } = renderChecklist(false, { joins: 1, deployed: true });
    await waitFor(() => expect(qc.isFetching()).toBe(0));
    expect(screen.queryByTestId("model-setup-checklist")).not.toBeInTheDocument();
  });

  it("keeps the dismissible checklist for an incomplete model", async () => {
    const { qc } = renderChecklist();
    await waitFor(() => expect(qc.isFetching()).toBe(0));
    expect(screen.getByTestId("model-setup-checklist")).toBeVisible();
    expect(screen.getByRole("button", { name: "Close model setup" })).toBeVisible();
  });

  it("keeps a newly created model with only the built-in persona unsecured (Bug-12406)", async () => {
    vi.mocked(personasApi.list).mockResolvedValue([
      { id: "technical-id", slug: "technical", name: "Technical" },
    ] as never);
    const { qc } = renderChecklist();
    await waitFor(() => expect(qc.isFetching()).toBe(0));
    expect(screen.getByTestId("setup-step-secure")).toHaveAttribute("data-done", "false");
  });

  it("completes security setup for a configured persona using its identity rather than caption", async () => {
    vi.mocked(personasApi.list).mockResolvedValue([
      { id: "technical-id", slug: "technical", name: "Technical" },
      { id: "business-id", slug: "finance", name: "Technical" },
    ] as never);
    renderChecklist();
    await waitFor(() => expect(screen.getByTestId("setup-step-secure")).toHaveAttribute("data-done", "true"));
  });

  it("restores each model's collapse preference after A to B to A", async () => {
    localStorage.setItem("builder.checklist.collapsed.A", "true");
    localStorage.setItem("builder.checklist.collapsed.B", "false");
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const tree = (modelId: string) => (
      <QueryClientProvider client={qc}>
        <I18nContext.Provider value={en as Record<string, string>}>
          <ModelSetupChecklist projectId="p1" modelId={modelId} readOnly={false} onClose={() => {}} counts={{ tables: 4, factTables: 1, joins: 0, dimensions: 2, measures: 1, factGroups: 0, deployed: false }} />
        </I18nContext.Provider>
      </QueryClientProvider>
    );
    const view = render(tree("A"));
    expect(await screen.findByRole("button", { name: "Expand model setup" })).toHaveAttribute("aria-expanded", "false");
    view.rerender(tree("B"));
    await waitFor(() => expect(screen.getByRole("button", { name: "Collapse model setup" })).toHaveAttribute("aria-expanded", "true"));
    view.rerender(tree("A"));
    await waitFor(() => expect(screen.getByRole("button", { name: "Expand model setup" })).toHaveAttribute("aria-expanded", "false"));
  });

  it("follows the model's data and announces each step's state as text", async () => {
    renderChecklist();
    await waitFor(() => expect(screen.getByTestId("setup-step-connect")).toHaveAttribute("data-done", "true"));
    expect(screen.getByTestId("setup-checklist-count")).toHaveTextContent("4 of 7 done");
    expect(screen.getByTestId("setup-step-joins")).toHaveTextContent("Join tables not done");
    expect(screen.getByTestId("setup-step-tables")).toHaveTextContent("Add tables done");
  });

  it("checklist navigation exits join-drawing mode before changing panels", async () => {
    renderChecklist();
    act(() => useBuilderStore.getState().setConnectingMode(true));
    fireEvent.click(await screen.findByRole("button", { name: "Open: Join tables" }));
    expect(useBuilderStore.getState().activePanel).toBe("joins");
    expect(useBuilderStore.getState().isConnectingMode).toBe(false);
  });

  it("asks the header to run Deploy from the Deploy step", async () => {
    const heard = vi.fn();
    window.addEventListener(REQUEST_DEPLOY_EVENT, heard);
    renderChecklist();
    const deploy = await screen.findByRole("button", { name: "Open: Deploy" });
    act(() => useModelEditorStore.setState({ comparisonIssue: "invalid" }));
    expect(deploy).toBeDisabled();
    act(() => useModelEditorStore.getState().clearModel());
    fireEvent.click(deploy);
    expect(heard).toHaveBeenCalledOnce();
    window.removeEventListener(REQUEST_DEPLOY_EVENT, heard);
  });

  it("does not request connections or offer setup in a read-only visit", () => {
    vi.mocked(connectionsApi.list).mockClear();
    renderChecklist(true);
    expect(connectionsApi.list).not.toHaveBeenCalled();
    expect(screen.queryByTestId("model-setup-checklist")).toBeNull();
    expect(screen.queryByRole("button", { name: /^Open:/ })).toBeNull();
  });

  it("closes from its X without storing anything", async () => {
    const onClose = vi.fn();
    const before = { ...localStorage };
    renderChecklist(false, {}, onClose);
    fireEvent.click(screen.getByRole("button", { name: "Close model setup" }));
    expect(onClose).toHaveBeenCalledTimes(1);
    expect({ ...localStorage }).toEqual(before);
  });
});
