export interface CanvasNodeForCenter {
  position: { x: number; y: number };
  width?: number | null;
  height?: number | null;
  style?: { width?: number | string; height?: number | string };
}

/** Return the center from React Flow's measured bounds (or explicit node style). */
export function canvasNodeCenter(node: CanvasNodeForCenter): { x: number; y: number } | null {
  const width = usableSize(node.width) ?? numericSize(node.style?.width);
  const height = usableSize(node.height) ?? numericSize(node.style?.height);
  if (!width || !height) return null;
  return { x: node.position.x + width / 2, y: node.position.y + height / 2 };
}

function usableSize(value: number | null | undefined): number | undefined {
  return value != null && Number.isFinite(value) && value > 0 ? value : undefined;
}

function numericSize(value: number | string | undefined): number | undefined {
  if (typeof value === "number") return usableSize(value);
  if (typeof value !== "string") return undefined;
  const trimmed = value.trim();
  if (!/^\d+(?:\.\d+)?(?:px)?$/.test(trimmed)) return undefined;
  const parsed = Number.parseFloat(trimmed);
  return usableSize(parsed);
}
