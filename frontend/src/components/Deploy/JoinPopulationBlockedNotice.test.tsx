import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { I18nContext } from "../../i18n";
import en from "../../i18n";
import JoinPopulationBlockedNotice from "./JoinPopulationBlockedNotice";
import { parseDeployRefusalError, type JoinPopulationBlockedDetail } from "../../api/versionsApi";

const detail: JoinPopulationBlockedDetail = {
  code: "JOIN_POPULATION_BLOCKED",
  message: "deployment refused",
  threshold: 0.15,
  joins: [
    {
      join_id: "join-1",
      join_label: "Fact.customer_id ↔ Customer.id",
      population_participation: "undeclared",
      status: "BLOCKED",
      row_effect_ratio: 0.2,
      reason: "measured row effect exceeds threshold",
    },
    {
      join_id: "join-2",
      join_label: "Fact.region_id ↔ Region.id",
      population_participation: "enrichment_only",
      status: "BLOCKED",
      row_effect_ratio: 0.18,
      reason: "filtering enrichment effect exceeds threshold",
    },
  ],
};

describe("JoinPopulationBlockedNotice", () => {
  it("shows both selected-snapshot offenders and a keyboard-accessible action", async () => {
    const onOpenPanel = vi.fn();
    render(
      <I18nContext.Provider value={en}>
        <JoinPopulationBlockedNotice detail={detail} onOpenPanel={onOpenPanel} />
      </I18nContext.Provider>,
    );

    expect(screen.getByRole("alert")).toHaveTextContent(
      "Deployment blocked by join-population policy",
    );
    expect(screen.getByText("Fact.customer_id ↔ Customer.id")).toBeInTheDocument();
    expect(screen.getByText("Fact.region_id ↔ Region.id")).toBeInTheDocument();
    expect(screen.getByText(/20\.0%/)).toBeInTheDocument();
    expect(screen.getByText(/18\.0%/)).toBeInTheDocument();
    expect(screen.getByText(/system threshold \(15\.0%\)/)).toBeInTheDocument();
    expect(screen.getByText(/Declare the join's population role accurately/)).toBeInTheDocument();

    const action = screen.getByRole("button", { name: "Open Joins" });
    await userEvent.tab();
    expect(action).toHaveFocus();
    await userEvent.keyboard("{Enter}");
    expect(onOpenPanel).toHaveBeenCalledTimes(1);
    expect(onOpenPanel).toHaveBeenCalledWith("joins");
  });

  it("names each blocked fact group and its tables and opens the fact-group panel", async () => {
    const onOpenPanel = vi.fn();
    const refusal = {
      code: "FACT_GROUP_ASSISTANT_BLOCKED",
      message: "Deployment refused: open the fact-group assistant.",
      items: [
        {
          key: "k1", kind: "group_not_connected", group_id: "g1", group_name: "Sales",
          table_ids: ["t1", "t2"], table_names: ["Orders", "Returns"], situation: null,
        },
        {
          key: "k2", kind: "fact_in_two_groups", group_id: "g2", group_name: "Distribution",
          table_ids: ["t3"], table_names: ["Shipments"], situation: null,
        },
        {
          key: "k3", kind: "fact_in_two_groups", table_names: ["Invoices"],
        },
      ],
    };
    const parsed = parseDeployRefusalError({ response: { data: { detail: refusal } } });
    if (!parsed) throw new Error("Expected a recognised deployment refusal");
    render(
      <I18nContext.Provider value={en}>
        <JoinPopulationBlockedNotice detail={parsed} onOpenPanel={onOpenPanel} />
      </I18nContext.Provider>,
    );

    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent("Deployment blocked by the fact-group assistant");
    expect(alert).toHaveTextContent("Deployment refused: open the fact-group assistant.");
    expect(screen.getByText("Tables: Orders, Returns").closest("li")).toHaveTextContent(
      "Facts in Sales are not linked",
    );
    const shipment = screen.getByText(/Shipments/);
    expect(shipment).toHaveTextContent("Distribution");
    expect(shipment.closest("li")).toHaveTextContent("A fact is in more than one group");
    expect(screen.getByText("Tables: Invoices")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Open Fact Groups" }));
    expect(onOpenPanel).toHaveBeenCalledWith("fact-groups");
  });
});
