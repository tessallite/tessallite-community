import { artifactDisplayValue } from "./artifactValues";

const tooltipDimension = { name: "display", type: "ordinal" };

function returnedValueTooltip(values: readonly unknown[]) {
  return { valueFormatter: (_value: unknown, dataIndex: number) => artifactDisplayValue(values[dataIndex]) };
}

export function cartesianSeriesData(
  values: (number | null)[],
  returnedValues: readonly unknown[],
  displayValues?: (string | undefined)[],
  horizontal = false,
) {
  if (!displayValues) return { data: values, tooltip: returnedValueTooltip(returnedValues) };
  // The display text travels with its point when ECharts zooms or filters it.
  return {
    dimensions: ["category", "value", tooltipDimension],
    encode: {
      x: horizontal ? "value" : "category",
      y: horizontal ? "category" : "value",
      tooltip: "display",
    },
    data: values.map((value, index) => [
      index, value, artifactDisplayValue(returnedValues[index], displayValues[index]),
    ]),
  };
}

export function pieSeriesData(
  labels: string[],
  values: readonly number[],
  returnedValues: readonly unknown[],
  displayValues?: (string | undefined)[],
) {
  if (!displayValues) {
    return {
      tooltip: returnedValueTooltip(returnedValues),
      data: labels.map((name, index) => ({ name, value: values[index] })),
    };
  }
  return {
    dimensions: ["value", tooltipDimension],
    encode: { value: "value", tooltip: "display" },
    data: labels.map((name, index) => ({
      name,
      value: [values[index], artifactDisplayValue(returnedValues[index], displayValues[index])],
    })),
  };
}
