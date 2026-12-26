import { afterEach, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { brandingApi } from "../../api/client";
import BrandingPanel from "./BrandingPanel";

vi.mock("../../api/client", () => ({ brandingApi: { get: vi.fn(), update: vi.fn() } }));

function open(client: QueryClient) {
  localStorage.setItem("tenant_id", "workspace");
  return render(<QueryClientProvider client={client}><BrandingPanel /></QueryClientProvider>);
}

afterEach(() => localStorage.removeItem("tenant_id"));

it("preserves untouched settings and refuses to edit a cached copy after a failed reopen", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  vi.mocked(brandingApi.get).mockResolvedValueOnce({
    app_title: "Reports", logo_url: null, primary_color: "#abcdef", secondary_color: null, font_family: null,
  }).mockRejectedValueOnce({ response: { data: { detail: "Read failed" } } });
  vi.mocked(brandingApi.update).mockRejectedValueOnce({
    response: { data: { detail: [{ msg: "Title rejected" }] } },
  });
  const user = userEvent.setup();
  const first = open(client);
  await user.type(await screen.findByDisplayValue("Reports"), " team");
  await user.click(screen.getByRole("button", { name: "Save Branding" }));
  expect(await screen.findByText("Title rejected")).toBeInTheDocument();
  expect(brandingApi.update).toHaveBeenCalledWith("workspace", { app_title: "Reports team" });
  const colour = screen.getByDisplayValue("#abcdef");
  await user.clear(colour);
  await user.type(colour, "#abcd");
  expect(screen.getByRole("button", { name: "Save Branding" })).toBeDisabled();
  await user.keyboard("{Backspace}");
  expect(screen.getByRole("button", { name: "Save Branding" })).toBeEnabled();
  first.unmount();
  open(client);
  expect(await screen.findByText("Read failed")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Save Branding" })).toBeNull();
});
