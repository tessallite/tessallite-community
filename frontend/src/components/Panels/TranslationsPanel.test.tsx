/** Bug-19537: a modeller drafts, reviews, edits and clears translations on one screen. */
import { beforeEach, expect, it, vi } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import en, { I18nContext } from "../../i18n";
import { useBuilderStore } from "../../store/builderStore";

type Stored = { id: string; entity_type: string; entity_id: string; field_name: string;
  locale: string; translated_text: string; source: string };

const server = vi.hoisted(() => ({ rows: [] as unknown[], errors: [] as string[][] }));
const stored = () => server.rows as Stored[];
const bootstrap = vi.hoisted(() => vi.fn());
const SOURCES = [
  { entity_type: "dimension", entity_id: "d1", field_name: "display_name", text: "Region" },
  { entity_type: "measure", entity_id: "m1", field_name: "display_name", text: "Revenue" },
  { entity_type: "glossary_entry", entity_id: "g1", field_name: "term", text: "Churn" },
];

vi.mock("../../api/client", () => ({
  translationsApi: {
    sources: async () => ({ items: SOURCES, draft_batch_size: 1 }),
    list: async (_p: string, _m: string, { locale }: { locale: string }) =>
      (server.rows as Stored[]).filter((row) => row.locale === locale).map((row) => ({ ...row })),
    bulkUpsert: async (_p: string, _m: string, rows: Stored[]) => {
      for (const row of rows) {
        const id = [row.entity_id, row.field_name, row.locale].join();
        server.rows = [...(server.rows as Stored[]).filter((old) => old.id !== id), { ...row, id }];
      }
      return { translations: [], skipped: 0, errors: [] };
    },
    delete: async (_p: string, _m: string, id: string) => {
      server.rows = (server.rows as Stored[]).filter((row) => row.id !== id);
    },
    bootstrap,
  },
}));

import TranslationsPanel from "./TranslationsPanel";

function renderPanel() {
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <I18nContext.Provider value={en}>
        <MemoryRouter initialEntries={["/projects/p/models/m"]}>
          <Routes><Route path="/projects/:projectId/models/:modelId" element={<TranslationsPanel />} /></Routes>
        </MemoryRouter>
      </I18nContext.Provider>
    </QueryClientProvider>,
  );
}

const field = (text: string) => screen.findByRole("textbox", { name: `Translation of ${text}` });
const row = async (text: string) => (await field(text)).closest("tr")!;

beforeEach(() => {
  server.rows = [];
  bootstrap.mockReset();
  bootstrap.mockImplementation(async (_p, _m, locale, fields) => {
    for (const item of fields) {
      server.rows = [...server.rows, { ...item, id: [item.entity_id, item.field_name, locale].join(), locale,
        translated_text: `AI ${item.entity_id}`, source: "llm" }];
    }
    return { proposed: fields.length, errors: [] };
  });
  useBuilderStore.getState().reset();
  useBuilderStore.setState({ displayLocale: "fr", readOnly: false });
});

it("saves typed text, keeps it per language and clears it again", async () => {
  const user = userEvent.setup();
  renderPanel();
  await user.type(await field("Region"), "Région");
  await user.click(screen.getByRole("button", { name: "Save changes (1)" }));

  expect(await screen.findByText("1 translation updated.")).toBeInTheDocument();
  expect(stored()).toEqual([expect.objectContaining({
    entity_id: "d1", locale: "fr", translated_text: "Région", source: "user" })]);
  expect(screen.getByText("1 of 3 texts translated")).toBeInTheDocument();

  await user.click(screen.getByRole("combobox", { name: "Language" }));
  await user.click(screen.getByRole("option", { name: "العربية" }));
  await waitFor(async () => expect(await field("Region")).toHaveValue(""));
  expect(await field("Region")).toHaveAttribute("dir", "rtl");

  await user.click(screen.getByRole("combobox", { name: "Language" }));
  await user.click(screen.getByRole("option", { name: "Français" }));
  await user.click(await screen.findByRole("button", { name: "Clear the translation of Region" }));
  await waitFor(() => expect(stored()).toEqual([]));
});

it("drafts only the missing texts and marks them done when a person accepts them", async () => {
  const user = userEvent.setup();
  server.rows = [{ ...SOURCES[0], id: "x", locale: "fr", translated_text: "Région", source: "user" }];
  renderPanel();
  await user.click(await screen.findByRole("button", { name: "Draft missing with AI (2)" }));

  expect(await screen.findByText("2 AI drafts are ready for review.")).toBeInTheDocument();
  expect(bootstrap.mock.calls.map((call) => call[3].map((item: Stored) => item.entity_id))).toEqual([["m1"], ["g1"]]);
  // The list now shows the drafts only; none of them counts as translated.
  expect(await field("Revenue")).toHaveValue("AI m1");
  expect(screen.queryByRole("textbox", { name: "Translation of Region" })).not.toBeInTheDocument();
  expect(screen.getByText("1 of 3 texts translated")).toBeInTheDocument();

  await user.clear(await field("Revenue"));
  await user.type(await field("Revenue"), "Chiffre d'affaires");
  await user.click(within(await row("Revenue")).getByRole("button", { name: "Accept the AI draft for Revenue" }));
  await waitFor(() => expect(stored().find(({ entity_id }) => entity_id === "m1"))
    .toMatchObject({ translated_text: "Chiffre d'affaires", source: "user" }));

  await user.click(await screen.findByRole("button", { name: "Accept shown AI drafts (1)" }));
  expect(await screen.findByText("3 of 3 texts translated")).toBeInTheDocument();
  expect(await screen.findByText("No texts match these filters.")).toBeInTheDocument();
});

it("shows why AI drafting failed and stops asking", async () => {
  const user = userEvent.setup();
  bootstrap.mockResolvedValue({ proposed: 0, errors: ["Add a provider in Project Settings."] });
  renderPanel();
  await user.click(await screen.findByRole("button", { name: "Draft missing with AI (3)" }));
  expect(await screen.findByText(/Add a provider in Project Settings\./)).toBeInTheDocument();
  expect(bootstrap).toHaveBeenCalledTimes(2);
});

it("lets a modeller in read-only mode look but not change", async () => {
  useBuilderStore.setState({ readOnly: true });
  renderPanel();
  expect(await field("Region")).toBeDisabled();
  expect(screen.queryByRole("button", { name: /Save changes|Draft missing|Import/ })).not.toBeInTheDocument();
});
