import { I18nContext, loadLocale } from "../../i18n";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import GitTimeline from "./GitTimeline";

const gitLogMock = vi.fn();
const gitDiffMock = vi.fn();

vi.mock("../../api/versionsApi", () => ({
  versionsApi: {
    gitLog: (...args: unknown[]) => gitLogMock(...args),
    gitDiff: (...args: unknown[]) => gitDiffMock(...args),
  },
}));

function wrapper({ children }: { children: React.ReactNode }) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return <QueryClientProvider client={qc}>{children}</QueryClientProvider>;
}

const MOCK_COMMITS = [
  {
    sha: "abc1234",
    type: "model",
    message: "[model] v2: Added revenue measure",
    version: 2,
    tags: ["v2", "deploy/v2"],
    author: "admin@acme-demo.com",
    timestamp: "2026-07-17T10:00:00+00:00",
  },
  {
    sha: "def5678",
    type: "layout",
    message: "[layout] layout update",
    version: null,
    tags: [],
    author: "admin@acme-demo.com",
    timestamp: "2026-07-17T09:30:00+00:00",
  },
  {
    sha: "ghi9012",
    type: "model",
    message: "[model] v1: Initial model",
    version: 1,
    tags: ["v1"],
    author: "admin@acme-demo.com",
    timestamp: "2026-07-17T09:00:00+00:00",
  },
];

describe("GitTimeline", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("renders commit nodes from mock data", async () => {
    gitLogMock.mockResolvedValue(MOCK_COMMITS);
    render(<GitTimeline projectId="p1" modelId="m1" />, { wrapper });

    await waitFor(() => {
      expect(screen.getByText("v2")).toBeTruthy();
    });
    expect(screen.getByText("Layout update")).toBeTruthy();
    expect(screen.getByText("v1")).toBeTruthy();
  });

  it("shows deploy tag badge on deployed commits", async () => {
    gitLogMock.mockResolvedValue(MOCK_COMMITS);
    render(<GitTimeline projectId="p1" modelId="m1" />, { wrapper });

    await waitFor(() => {
      expect(screen.getByText("Deployed")).toBeTruthy();
    });
  });

  it("shows empty state when no commits", async () => {
    gitLogMock.mockResolvedValue([]);
    render(<GitTimeline projectId="p1" modelId="m1" />, { wrapper });

    await waitFor(() => {
      expect(screen.getByText("Version history will appear after the first save.")).toBeTruthy();
    });
  });

  it("shows a failed history load and lets the modeller retry", async () => {
    gitLogMock.mockRejectedValueOnce(new Error("Git unavailable")).mockResolvedValueOnce(MOCK_COMMITS);
    render(<GitTimeline projectId="p1" modelId="m1" />, { wrapper });

    expect(await screen.findByText("Git version history could not be loaded.")).toBeTruthy();
    expect(screen.queryByText("Version history will appear after the first save.")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("v2")).toBeTruthy();
  });

  it.each([
    ["", "Aucune différence entre ces versions."],
    ["+ revenue", "+ revenue"],
  ])("shows a failed comparison and renders the retry result %j", async (diff, expected) => {
    gitLogMock.mockResolvedValue(MOCK_COMMITS);
    gitDiffMock.mockRejectedValueOnce(new Error("Git unavailable")).mockResolvedValueOnce(diff);

    render(
      <I18nContext.Provider value={await loadLocale("fr")}>
        <GitTimeline projectId="p1" modelId="m1" />
      </I18nContext.Provider>,
      { wrapper },
    );

    await waitFor(() => {
      expect(screen.getByText("v2")).toBeTruthy();
    });

    const viewButtons = screen.getAllByRole("button", { name: "Voir les modifications" });
    expect(viewButtons).toHaveLength(MOCK_COMMITS.length - 1);
    await userEvent.click(viewButtons[0]);

    await waitFor(() => {
      expect(gitDiffMock).toHaveBeenCalledWith("p1", "m1", "def5678", "abc1234");
    });
    expect(await screen.findByText("The Git comparison could not be loaded.")).toBeTruthy();
    expect(screen.queryByText("Aucune différence entre ces versions.")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Réessayer" }));
    expect(await screen.findByText(expected)).toBeTruthy();
  });

  it("keeps loaded commits visible and loads history beyond 200 entries", async () => {
    const history = Array.from({ length: 201 }, (_, index) => ({
      ...MOCK_COMMITS[0],
      sha: `commit-${index}`,
      message: `Change ${index}`,
      version: 201 - index,
      tags: [],
    }));
    const pages = [...history.slice(0, 100), history[99], ...history.slice(100)];
    gitLogMock
      .mockImplementation(async (_project, _model, limit, offset) =>
        pages.slice(offset, offset + Math.min(limit, 200)),
      )
      .mockResolvedValueOnce(pages.slice(0, 50))
      .mockRejectedValueOnce(new Error("Git unavailable"));

    render(<GitTimeline projectId="p1" modelId="m1" />, { wrapper });

    expect(await screen.findByText("v201")).toBeTruthy();
    await userEvent.click(screen.getByText("Load more"));
    expect(await screen.findByText("Git version history could not be loaded.")).toBeTruthy();
    expect(screen.getByText("v201")).toBeTruthy();
    await userEvent.click(screen.getByText("Retry"));
    expect(await screen.findByText("v151")).toBeTruthy();
    for (const version of ["v101", "v52", "v1"]) {
      await userEvent.click(screen.getByText("Load more"));
      expect(await screen.findByText(version)).toBeTruthy();
      expect(screen.getByText("v201")).toBeTruthy();
    }
    expect(screen.getAllByText("v102")).toHaveLength(1);
    expect(screen.queryByText("Load more")).toBeNull();
  });
});
