import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { KpiThresholdEditor, createDefaultPresentationMeta } from "./KpiThresholdEditor";
import type { KpiPresentationMeta } from "../../api/types_domains/kpis";

describe("KpiThresholdEditor (render)", () => {
  it("preserves custom limits when correcting the saved percentage scale", async () => {
    const meta: KpiPresentationMeta = {
      evaluation_type: "percentage_of_target",
      bands: [
        { label: "Low", color: "#D32F2F", min: 0, max: 50 },
        { label: "Middle", color: "#F57C00", min: 50, max: "80.000000000000000001" },
        { label: "High", color: "#388E3C", min: "80.000000000000000001", max: 100 },
      ],
    };
    const onChange = vi.fn();
    const user = userEvent.setup();
    render(<KpiThresholdEditor meta={meta} savedBands={meta.bands} direction="higher_is_better" onChange={onChange} />);

    await user.click(screen.getByRole("button", { name: "Correct saved percentage scale" }));
    const dialog = screen.getByRole("dialog");
    expect(within(dialog).queryByRole("button", { name: "Repair old wizard preset" })).toBeNull();
    await user.click(within(dialog).getByRole("button", { name: "Correct scale only" }));

    expect(onChange).toHaveBeenCalledWith({
      ...meta,
      bands: [
        { ...meta.bands![0], min: 0, max: 0.5 },
        { ...meta.bands![1], min: 0.5, max: "0.80000000000000000001" },
        { ...meta.bands![2], min: "0.80000000000000000001", max: 1 },
      ],
    });
  });

  it.each(["Min", "Max"])("retains sequential fractional typing in %s (Bug-12661)", async (label) => {
    const onChange = vi.fn();
    function StatefulEditor() {
      const [meta, setMeta] = useState(createDefaultPresentationMeta(100, "higher_is_better"));
      return <KpiThresholdEditor meta={meta} direction="higher_is_better" onChange={(next) => {
        setMeta(next);
        onChange(next);
      }} />;
    }
    render(<StatefulEditor />);
    const user = userEvent.setup();
    const input = screen.getAllByLabelText(label)[1];
    await user.clear(input);
    await user.type(input, "80.");
    expect(input).toHaveValue("80.");
    await user.type(input, "5");
    expect(input).toHaveValue("80.5");
    const key = label === "Min" ? "min" : "max";
    expect(onChange.mock.calls.at(-1)![0].bands[1][key]).toBe(0.805);
    await user.tab();
    expect(input).toHaveValue("80.5");
    await user.clear(input);
    await user.type(input, "80.500000000000000001");
    await user.tab();
    expect(input).toHaveValue("80.500000000000000001");
    expect(onChange.mock.calls.at(-1)![0].bands[1][key]).toBe("0.80500000000000000001");
  });
  it("band edit triggers onBandsCustomized callback", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    const onBandsCustomized = vi.fn();
    const meta = createDefaultPresentationMeta(100, "higher_is_better");

    render(
      <KpiThresholdEditor
        meta={meta}
        direction="higher_is_better"
        target={100}
        onChange={onChange}
        onBandsCustomized={onBandsCustomized}
      />,
    );

    const labelInputs = screen.getAllByRole("textbox");
    const firstLabel = labelInputs[0];
    await user.clear(firstLabel);
    await user.type(firstLabel, "Bad");

    expect(onBandsCustomized).toHaveBeenCalled();
  });

  it("renders without target prop (fallback to 100 scale)", () => {
    const onChange = vi.fn();
    const meta = createDefaultPresentationMeta(null, "higher_is_better");

    render(
      <KpiThresholdEditor
        meta={meta}
        direction="higher_is_better"
        onChange={onChange}
      />,
    );

    expect(screen.getByText("Threshold bands")).toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: /Gauge basis/i })).toBeInTheDocument();
  });

  it("basis switch to Percent of target on higher_is_better emits ratio-scale bands (R3-H001)", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    // Start with absolute_value to test switching TO percentage (F-017-20 made
    // percentage_of_target the default, so absolute_value must be forced here).
    const meta = createDefaultPresentationMeta(200, "higher_is_better", "absolute_value");
    expect(meta.evaluation_type).toBe("absolute_value");

    render(
      <KpiThresholdEditor
        meta={meta}
        direction="higher_is_better"
        target={200}
        onChange={onChange}
      />,
    );

    const basisSelect = screen.getByRole("combobox", { name: /Gauge basis/i });
    await user.click(basisSelect);
    const pctOption = await screen.findByRole("option", { name: /Percent of target/i });
    await user.click(pctOption);

    expect(onChange).toHaveBeenCalled();
    const emitted: KpiPresentationMeta = onChange.mock.calls[0][0];
    expect(emitted.evaluation_type).toBe("percentage_of_target");
    // Must be ratio-scale (0-1), NOT 0-100 or target-scaled
    expect(emitted.bands![0].max).toBe(0.80);
    expect(emitted.bands![1].max).toBe(1.00);
    expect(emitted.bands![2].max).toBeNull();
  });

  it("basis switch to Percent of target on lower_is_better emits On Track at high end (R3-M001)", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    // Start on absolute_value so switching TO percentage_of_target actually
    // fires (percentage_of_target is now the default basis — F-017-20).
    const meta = createDefaultPresentationMeta(100, "lower_is_better", "absolute_value");

    render(
      <KpiThresholdEditor
        meta={meta}
        direction="lower_is_better"
        target={100}
        onChange={onChange}
      />,
    );

    const basisSelect = screen.getByRole("combobox", { name: /Gauge basis/i });
    await user.click(basisSelect);
    const pctOption = await screen.findByRole("option", { name: /Percent of target/i });
    await user.click(pctOption);

    expect(onChange).toHaveBeenCalled();
    const emitted: KpiPresentationMeta = onChange.mock.calls[0][0];
    expect(emitted.evaluation_type).toBe("percentage_of_target");
    // Backend inverts ratio for lower_is_better (target/value), so high = good.
    // Bands must have On Track at high end.
    expect(emitted.bands![0].label).toBe("Off Target");
    expect(emitted.bands![2].label).toBe("On Track");
    expect(emitted.bands![0].max).toBe(0.80);
    expect(emitted.bands![2].min).toBe(1.00);
  });

  it("percentage_of_target bands display as 0-100 percentages in UI regardless of target", () => {
    const onChange = vi.fn();
    // Stored in ratio scale (0-1); UI shows × 100
    const meta: KpiPresentationMeta = {
      evaluation_type: "percentage_of_target",
      bands: [
        { label: "Off Target", color: "#D32F2F", min: null, max: 0.80 },
        { label: "Near Target", color: "#F57C00", min: 0.80, max: 1.00 },
        { label: "On Track", color: "#388E3C", min: 1.00, max: null },
      ],
    };

    render(
      <KpiThresholdEditor
        meta={meta}
        direction="higher_is_better"
        target={500}
        onChange={onChange}
      />,
    );

    const basisSelect = screen.getByRole("combobox", { name: /Gauge basis/i });
    expect(basisSelect).toHaveTextContent("Percent of target");

    // UI displays values × 100 (so 0.80 -> 80, 1.00 -> 100)
    const numberInputs = [...screen.getAllByLabelText(/^Min$/), ...screen.getAllByLabelText(/^Max$/)];
    const bandValues = numberInputs.map((el) => Number((el as HTMLInputElement).value));
    expect(bandValues.every((v) => v <= 100)).toBe(true);
  });

  it("closer_is_better does not offer Value scale option (R4-M001)", () => {
    const onChange = vi.fn();
    const meta = createDefaultPresentationMeta(100, "closer_is_better");

    render(
      <KpiThresholdEditor
        meta={meta}
        direction="closer_is_better"
        target={100}
        onChange={onChange}
      />,
    );

    const basisSelect = screen.getByRole("combobox", { name: /Gauge basis/i });
    expect(basisSelect).toHaveTextContent("Percent of target");
    // The absolute_value option should not be present for closer_is_better
    expect(screen.queryByText("Value scale")).not.toBeInTheDocument();
  });
});

it("leaves the colour and status of a band to its author (Bug-13727)", async () => {
  const onChange = vi.fn();
  function StatefulEditor() {
    const [meta, setMeta] = useState<KpiPresentationMeta>(createDefaultPresentationMeta(100, "higher_is_better"));
    return <KpiThresholdEditor meta={meta} direction="higher_is_better" onChange={(next) => {
      setMeta(next);
      onChange(next);
    }} />;
  }
  render(<StatefulEditor />);
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Add band" }));
  const added = onChange.mock.lastCall![0].bands[3];
  expect(added).toMatchObject({ label: "", color: "" });
  expect(added).not.toHaveProperty("status");

  async function choose(index: number, option: string) {
    await user.click(screen.getAllByRole("combobox", { name: "Status" })[index]);
    await user.click(screen.getByRole("option", { name: option }));
    return onChange.mock.lastCall![0].bands[index];
  }
  expect((await choose(3, "Good")).status).toBe(1);
  expect(await choose(0, "No status")).toEqual({ label: "Off Target", color: "#D32F2F", min: null, max: 0.8 });
});

it("preserves an exact value boundary when editing saved bands", () => {
  const onChange = vi.fn();
  const meta = {
    evaluation_type: "absolute_value",
    bands: [
      { label: "Off Target", color: "#D32F2F", min: null, max: "9007199254740993.125" },
      { label: "On Track", color: "#388E3C", min: "9007199254740993.125", max: null },
    ],
  };
  render(<KpiThresholdEditor meta={meta} direction="higher_is_better" onChange={onChange} />);
  const [boundary] = screen.getAllByLabelText(/^Max$/);
  expect(boundary).toHaveValue("9007199254740993.125");
  fireEvent.change(boundary, { target: { value: "9007199254740993.126" } });
  expect(onChange.mock.lastCall?.[0].bands[0].max).toBe("9007199254740993.126");
});
