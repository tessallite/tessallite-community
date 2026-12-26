import { describe, it, expect } from "vitest";
import { edgeStrokeWidths, zoomSelector } from "./CrowsFootEdge";

// Redesign D13: join lines, end marks and the click band keep one width on
// screen at every zoom. On-screen width = drawn width x zoom.
describe("join line width on screen", () => {
  for (const selected of [false, true]) {
    it(`is the same at 25%, 100% and 200% zoom (${selected ? "selected" : "not selected"})`, () => {
      const onScreen = [0.25, 1, 2].map((zoom) => {
        const w = edgeStrokeWidths(zoom, selected);
        return { line: w.line * zoom, mark: w.mark * zoom, hit: w.hitBand * zoom };
      });
      for (const s of onScreen) {
        expect(s.line).toBeCloseTo(selected ? 2.5 : 2);
        expect(s.mark).toBeCloseTo(1.5);
        expect(s.hit).toBeCloseTo(20);
      }
    });
  }

  it("keeps the click band 20 px wide on screen at the lowest zoom", () => {
    const zoom = 0.1;
    expect(edgeStrokeWidths(zoom, false).hitBand * zoom).toBeCloseTo(20);
  });

  it("uses actual fractional zoom around former quantisation boundaries", () => {
    const state = (z: number) => ({ transform: [0, 0, z] }) as never;
    for (const zoom of [0.124, 0.126]) {
      expect(zoomSelector(state(zoom))).toBe(zoom);
      const widths = edgeStrokeWidths(zoom, false);
      expect(widths.line * zoom).toBeCloseTo(2);
      expect(widths.hitBand * zoom).toBeCloseTo(20);
    }
    expect(edgeStrokeWidths(0.126, false).line).toBeLessThan(edgeStrokeWidths(0.124, false).line);
  });
});
