// Revival plan Lane 9: a project can have its own git remote; otherwise it uses the tenant default.
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { I18nContext } from "../../i18n";
import en from "../../i18n";
import api from "../../api/client";
import GitSettingsPanel from "./GitSettingsPanel";

vi.mock("../../api/client", () => ({
  default: { get: vi.fn(), put: vi.fn(), post: vi.fn(), delete: vi.fn() },
}));

const BASE = "/api/v1/projects/p-1/git-settings";

function renderPanel() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <I18nContext.Provider value={en as Record<string, string>}>
        <GitSettingsPanel projectId="p-1" />
      </I18nContext.Provider>
    </QueryClientProvider>,
  );
}

describe("GitSettingsPanel for a project", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (api.put as ReturnType<typeof vi.fn>).mockResolvedValue({
      data: { remote_url: "https://git.example.com/p.git", has_token: true, branch: "models", source: "project" },
    });
    (api.delete as ReturnType<typeof vi.fn>).mockResolvedValue({ data: null });
  });

  it("shows the tenant default in use and saves the project's own remote", async () => {
    (api.get as ReturnType<typeof vi.fn>).mockResolvedValue({
      data: { remote_url: "https://git.example.com/t.git", has_token: true, branch: "main", source: "tenant" },
    });
    renderPanel();
    expect(await screen.findByText(/uses the tenant default repository \(https:\/\/git\.example\.com\/t\.git\)/)).toBeInTheDocument();
    expect(api.get).toHaveBeenCalledWith(BASE);
    const user = userEvent.setup();
    const url = screen.getByLabelText("Remote repository URL");
    expect(url).toHaveValue("");
    await user.type(url, "https://git.example.com/p.git");
    const branch = screen.getByLabelText("Branch");
    await user.clear(branch);
    await user.type(branch, "models");
    await user.type(screen.getByLabelText("Personal access token"), "pat-1");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(api.put).toHaveBeenCalledWith(BASE, {
        remote_url: "https://git.example.com/p.git", branch: "models", token: "pat-1",
      }),
    );
    expect(screen.queryByRole("button", { name: "Use tenant default" })).not.toBeInTheDocument();
  });

  it("a project with its own remote can go back to the tenant default", async () => {
    (api.get as ReturnType<typeof vi.fn>).mockResolvedValue({
      data: { remote_url: "https://git.example.com/p.git", has_token: true, branch: "models", source: "project" },
    });
    renderPanel();
    expect(await screen.findByDisplayValue("https://git.example.com/p.git")).toBeInTheDocument();
    expect(screen.getByLabelText("Branch")).toHaveValue("models");
    await userEvent.setup().click(screen.getByRole("button", { name: "Use tenant default" }));
    await waitFor(() => expect(api.delete).toHaveBeenCalledWith(BASE));
  });
});
