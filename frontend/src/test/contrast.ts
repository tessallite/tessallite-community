import { decomposeColor } from "@mui/material";

/**
 * The opaque colour behind an element, as a reader sees it: the translucent
 * backgrounds of its ancestors composited over the first opaque one (white
 * when none is opaque).
 */
export function effectiveBackground(element: Element): string {
  const layers: number[][] = [];
  for (let node: Element | null = element; node; node = node.parentElement) {
    const value = getComputedStyle(node).backgroundColor;
    if (!value || value === "transparent") continue;
    const { values } = decomposeColor(value);
    const alpha = values.length > 3 ? Number(values[3]) : 1;
    if (alpha === 0) continue;
    layers.push([Number(values[0]), Number(values[1]), Number(values[2]), alpha]);
    if (alpha === 1) break;
  }
  const [r, g, b] = layers.reduceRight(
    (under, [lr, lg, lb, a]) => [lr * a + under[0] * (1 - a), lg * a + under[1] * (1 - a), lb * a + under[2] * (1 - a)],
    [255, 255, 255],
  );
  return `rgb(${Math.round(r)}, ${Math.round(g)}, ${Math.round(b)})`;
}
