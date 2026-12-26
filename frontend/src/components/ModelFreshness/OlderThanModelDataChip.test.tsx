// Bug-9023: the chip appears only when the object's refresh predates the
// model's data-freshness date (trust_meta.data_refreshed_at).
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";

const modelData: { trust_meta: { data_refreshed_at: string | null } } = {
  trust_meta: { data_refreshed_at: "2026-09-22T12:00:00+00:00" },
};
vi.mock("../../api/hooks", () => ({ useModel: () => ({ data: modelData }) }));

import OlderThanModelDataChip from "./OlderThanModelDataChip";

describe("OlderThanModelDataChip", () => {
  it("renders for an object refreshed before the model data", () => {
    render(<OlderThanModelDataChip refreshedAt="2026-09-20T00:00:00Z" projectId="p" modelId="m" />);
    expect(screen.getByTestId("older-than-model-data")).toHaveTextContent("Older than model data");
  });

  it("renders nothing for a current object or an unrefreshed model", () => {
    const { container, rerender } = render(
      <OlderThanModelDataChip refreshedAt="2026-09-22T13:00:00Z" projectId="p" modelId="m" />,
    );
    expect(container).toBeEmptyDOMElement();
    modelData.trust_meta.data_refreshed_at = null;
    rerender(<OlderThanModelDataChip refreshedAt="2026-09-20T00:00:00Z" projectId="p" modelId="m" />);
    expect(container).toBeEmptyDOMElement();
  });
});
