import axios from "axios";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { expect, it, vi } from "vitest";
import en, { I18nContext } from "../i18n";
import PublicGlossary from "./PublicGlossary";

vi.mock("axios", () => ({ default: { get: vi.fn() } }));

function renderPublicGlossary() {
  return render(
    <I18nContext.Provider value={en}>
      <MemoryRouter initialEntries={["/g/test-link"]}>
        <Routes>
          <Route path="/g/:token" element={<PublicGlossary />} />
        </Routes>
      </MemoryRouter>
    </I18nContext.Provider>,
  );
}

it("identifies only the AI-assisted definition in the public glossary", async () => {
  const entry = { context_notes: null, synonyms: [], version: 1, updated_at: "2025-01-01" };
  vi.mocked(axios.get).mockResolvedValue({
    data: {
      model: { slug: "sales", display_name: "Sales", description: null },
      locales: [],
      entries: [
        { ...entry, term: "Region", definition: "Sales region", ai_assisted: true },
        { ...entry, term: "Orders", definition: "Completed orders", ai_assisted: false },
      ],
    },
  });

  renderPublicGlossary();

  const note = await screen.findByText("AI-assisted draft, approved by a person");
  expect(screen.getByRole("heading", { name: "Region" }).parentElement).toContainElement(note);
  expect(screen.getByRole("heading", { name: "Orders" }).parentElement).not.toContainElement(note);
  expect(screen.getByText("2 of 2 entries")).toBeInTheDocument();
});

it("keeps singular noun agreement when the public glossary has one total entry", async () => {
  const user = userEvent.setup();
  vi.mocked(axios.get).mockResolvedValue({
    data: {
      model: { slug: "sales", display_name: "Sales", description: null },
      locales: [],
      entries: [
        {
          term: "Region",
          definition: "Sales region",
          context_notes: null,
          synonyms: [],
          version: 1,
          updated_at: "2025-01-01",
          ai_assisted: false,
        },
      ],
    },
  });

  renderPublicGlossary();

  expect(await screen.findByText("1 of 1 entry")).toBeInTheDocument();
  await user.type(screen.getByRole("textbox"), "no-matching-term");
  expect(await screen.findByText("0 of 1 entry")).toBeInTheDocument();
});

it("reads and downloads the glossary in the language the reader chooses", async () => {
  const user = userEvent.setup();
  vi.mocked(axios.get).mockImplementation(async (_url, config) => ({
    data: {
      model: { slug: "sales", display_name: "Sales", description: null },
      locales: ["fr"],
      entries: [{ term: config?.params.locale === "fr" ? "Région" : "Region", definition: "Sales region",
        context_notes: null, synonyms: [], version: 1, updated_at: "2025-01-01", ai_assisted: false }],
    },
  }));

  renderPublicGlossary();
  expect(await screen.findByRole("heading", { name: "Region" })).toBeInTheDocument();
  await user.click(screen.getByRole("combobox", { name: "Language" }));
  await user.click(screen.getByRole("option", { name: "Français" }));
  expect(await screen.findByRole("heading", { name: "Région" })).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Download CSV" })).toHaveAttribute("href", expect.stringContaining("?locale=fr"));
});
