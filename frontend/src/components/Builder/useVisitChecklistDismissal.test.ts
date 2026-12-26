// @vitest-environment jsdom
import { describe, expect, it } from "vitest";
import { act, renderHook } from "@testing-library/react";
import { useVisitChecklistDismissal } from "./useVisitChecklistDismissal";

describe("visit-scoped setup checklist dismissal", () => {
  it("resets on A to B to A without unmounting the route owner", () => {
    const { result, rerender } = renderHook(({ modelId }) => useVisitChecklistDismissal(modelId), { initialProps: { modelId: "A" } });
    act(() => result.current.dismiss());
    expect(result.current.dismissed).toBe(true);
    rerender({ modelId: "B" });
    expect(result.current.dismissed).toBe(false);
    rerender({ modelId: "A" });
    expect(result.current.dismissed).toBe(false);
  });
});
