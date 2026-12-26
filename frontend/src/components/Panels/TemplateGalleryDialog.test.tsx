import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import en, { I18nContext, loadLocale } from "../../i18n";
import TemplateGalleryDialog from "./TemplateGalleryDialog";

describe("TemplateGalleryDialog", () => {
  it("shows, searches and applies a template in the user's language", async () => {
    const messages = {
      ...en,
      "templateGallery.category.Financial": "Finanzen",
      "templateGallery.folder.Financial": "Finanzen",
      "templateGallery.kpi.revenue_vs_target.name": "Umsatz gegen Ziel",
      "templateGallery.kpi.revenue_vs_target.description": "Umsatz geteilt durch das Umsatzziel.",
    };
    const onApplyKpi = vi.fn();
    render(
      <I18nContext.Provider value={messages}>
        <TemplateGalleryDialog open onClose={() => {}} entityType="kpi"
          fields={{ measures: new Set(["Revenue", "Revenue Target"]) }} onApplyKpi={onApplyKpi} />
      </I18nContext.Provider>,
    );

    await userEvent.type(screen.getByPlaceholderText(en["templateGallery.searchPlaceholder"]), "finanzen");
    await userEvent.click(screen.getByText("Umsatz gegen Ziel"));

    expect(onApplyKpi).toHaveBeenCalledWith(expect.objectContaining({
      name: "revenue_vs_target",
      display_name: "Umsatz gegen Ziel",
      description: "Umsatz geteilt durch das Umsatzziel.",
      display_folder: "Finanzen",
      expression: 'safe_div(measure("Revenue"), measure("Revenue Target"))',
    }));
  });

  it.each([
    ["kpi", /Revenue vs Target/, "Choose your model's measures for: Revenue, Revenue Target.",
      { expression: 'safe_div(measure("Revenue"), measure("Revenue Target"))' }],
    ["named_set", /Top 20 Customers/, "Replace these example fields in the expression: Customer Name, Revenue.",
      { set_expression: "TopCount([Customer Name].[Customer Name].[Customer Name].Members, 20, [Measures].[Revenue])" }],
  ] as const)("copies a %s template whose example fields the model names differently", async (entityType, card, inputs, applied) => {
    const apply = vi.fn();
    render(<TemplateGalleryDialog open onClose={vi.fn()} entityType={entityType}
      fields={{ measures: new Set(["Sales Amount", "Sales Budget"]), dimensions: new Set(["Customer"]) }}
      onApplyKpi={apply} onApplyNamedSet={apply} />);
    const template = screen.getByRole("button", { name: card });
    expect(template).toHaveTextContent(inputs);
    await userEvent.click(template);
    expect(apply).toHaveBeenCalledWith(expect.objectContaining(applied));
  });

  it("applies the selected named set with its translated folder and editable calculation", async () => {
    const messages = {
      ...en,
      "templateGallery.folder.Customer Segments": "Kundengruppen",
      "templateGallery.namedSet.top_20_customers.name": "Beste Kunden",
    };
    const onApplyNamedSet = vi.fn();
    render(
      <I18nContext.Provider value={messages}>
        <TemplateGalleryDialog open onClose={() => {}} entityType="named_set"
          fields={{ measures: new Set(["Revenue"]), dimensions: new Set(["Customer Name"]) }} onApplyNamedSet={onApplyNamedSet} />
      </I18nContext.Provider>,
    );
    await userEvent.type(screen.getByPlaceholderText(en["templateGallery.searchPlaceholder"]), "beste");
    const preview = screen.getByText(/^TopCount\(/).textContent;
    await userEvent.click(screen.getByText("Beste Kunden"));
    expect(onApplyNamedSet).toHaveBeenCalledWith(expect.objectContaining({
      display_name: "Beste Kunden",
      display_folder: "Kundengruppen",
      builder_type: "advanced_mdx",
      set_expression: preview,
    }));
  });
});

it.each([
  ["kpi", "Finance", "Revenue vs Target", "Sales Pipeline"],
  ["named_set", "Géographie", "Top 5 Regions by Revenue", "Top 20 Customers"],
] as const)("filters %s templates by a translated category", async (entityType, label, match, other) => {
  const messages = await loadLocale("fr");
  render(
    <I18nContext.Provider value={messages}>
      <TemplateGalleryDialog open fields={{ measures: new Set<string>() }} entityType={entityType} onClose={() => {}} />
    </I18nContext.Provider>,
  );

  const user = userEvent.setup();
  expect(screen.getByText(other)).toBeVisible();
  const category = screen.getByRole("button", { name: label });
  await user.click(category);
  expect(screen.getByText(match)).toBeVisible();
  expect(screen.queryByText(other)).toBeNull();

  await user.click(category);
  await user.type(screen.getByRole("textbox"), label);
  expect(screen.getByText(match)).toBeVisible();
  expect(screen.queryByText(other)).toBeNull();
});
