import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import { ZoomedOutName } from "./ERDTableNode";
import canvasView from "./canvasView.config.json";
import { palette } from "../../theme/tokens";

// Redesign D8: zoomed out, the card body shows the table name, readable on
// screen; the card's box is left alone (the name is an overlay, so the
// card's measured size and layout do not change).
function fontPx(el: HTMLElement) {
  return parseFloat(el.style.fontSize);
}

describe("zoomed-out table name", () => {
  it("reads the threshold from configuration", () => {
    expect(canvasView.zoomOutThreshold).toBe(0.5);
  });

  it("is at least the configured size on screen when the card is wide enough", () => {
    for (const zoom of [0.45, 0.3, 0.2]) {
      const { unmount } = render(
        <ZoomedOutName label="payments" isFact={false} color="#5C4300" zoom={zoom} cardWidth={600} />,
      );
      const el = screen.getByTestId("erd-zoomed-out-name");
      expect(fontPx(el) * zoom).toBeGreaterThanOrEqual(canvasView.zoomOutNameMinScreenPx - 0.01);
      unmount();
    }
  });

  it("clips long low-zoom labels to the card and exposes the full name on focus/tooltip", () => {
    render(<ZoomedOutName label="dim_customer_segment" isFact={false} color="#5C4300" zoom={0.1} cardWidth={200} bodyHeight={60} />);
    const el = screen.getByTestId("erd-zoomed-out-name");
    expect(fontPx(el) * 0.1).toBeGreaterThanOrEqual(14 - 0.01);
    expect(parseFloat(el.style.width)).toBeLessThanOrEqual(200);
    expect(parseFloat(el.style.height)).toBeLessThanOrEqual(60);
    expect(el.style.overflow).toBe("hidden");
    expect(el).toHaveAttribute("aria-label", "dim_customer_segment");
    expect(el).toHaveAttribute("title", "dim_customer_segment");
    expect(el).toHaveAttribute("tabindex", "0");
  });

  it.each([0.1, 0.2, 0.3, 0.45])("keeps long and short labels readable at %s zoom on narrow/resized cards", (zoom) => {
    for (const [label, width, height] of [["x", 140, 80], ["dim_customer_segment", 600, 400]] as const) {
      const { unmount } = render(<ZoomedOutName label={label} isFact={false} color="#5C4300" zoom={zoom} cardWidth={width} bodyHeight={height} />);
      const el = screen.getByTestId("erd-zoomed-out-name");
      expect(fontPx(el) * zoom).toBeGreaterThanOrEqual(14 - 0.01);
      expect(parseFloat(el.style.width)).toBeLessThanOrEqual(width);
      expect(parseFloat(el.style.height)).toBeLessThanOrEqual(height);
      expect(el.style.overflow).toBe("hidden");
      expect(el).toHaveAttribute("title", label);
      unmount();
    }
  });

  it("wraps at underscores and covers the card body", () => {
    render(<ZoomedOutName label="dim_payment_status" isFact={false} color="#5C4300" zoom={0.3} cardWidth={300} />);
    const el = screen.getByTestId("erd-zoomed-out-name");
    expect(el.querySelectorAll("wbr")).toHaveLength(2);
    expect(el).toHaveTextContent("dim_payment_status");
    expect(el.style.position).toBe("absolute");
  });

  it("draws the fact name in the dark brand green at weight 700", () => {
    render(<ZoomedOutName label="payments" isFact color="#FFFFFF" zoom={0.3} cardWidth={300} />);
    const el = screen.getByTestId("erd-zoomed-out-name");
    expect(el.style.fontWeight).toBe("700");
    expect(el.style.color).toBe(hexToRgb(palette.primaryGreenDark));
  });
});

function hexToRgb(hex: string) {
  const n = parseInt(hex.slice(1), 16);
  return `rgb(${(n >> 16) & 255}, ${(n >> 8) & 255}, ${n & 255})`;
}

describe("zoomed-out table name height fit", () => {
  it("keeps the low-zoom label viewport inside resized card geometry", () => {
    render(<ZoomedOutName label="dim_auth_method" isFact={false} color="#5C4300" zoom={0.15} cardWidth={180} bodyHeight={60} />);
    const el = screen.getByTestId("erd-zoomed-out-name");
    expect(fontPx(el) * 0.15).toBeGreaterThanOrEqual(14 - 0.01);
    expect(parseFloat(el.style.width)).toBeLessThanOrEqual(180);
    expect(parseFloat(el.style.height)).toBeLessThanOrEqual(60);
    expect(el.style.overflow).toBe("hidden");
    expect(el).toHaveAttribute("title", "dim_auth_method");
  });

  it("uses one line when the whole name fits, so short names stay large", () => {
    render(<ZoomedOutName label="dim_event_type" isFact={false} color="#5C4300" zoom={0.4} cardWidth={600} bodyHeight={60} />);
    const el = screen.getByTestId("erd-zoomed-out-name");
    expect(fontPx(el) * 0.4).toBeGreaterThanOrEqual(canvasView.zoomOutNameMinScreenPx - 0.01);
  });
});
