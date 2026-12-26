/**
 * Bug-10076 — the pane tells the user the request is still alive when the
 * stream has been silent for a while.
 *
 * Live case: a narrator stall of 68 s showed a static "Thinking..." until the
 * user gave up and pressed Stop. The server heartbeats kept the connection
 * open but nothing in the pane changed. The hook under test flips to
 * "stalled" after the threshold with no stream activity, resets on every
 * event, and never reports a stall once the stream is over.
 */
import { describe, it, expect, vi, afterEach } from "vitest";
import { act, renderHook } from "@testing-library/react";
import { useStreamStall } from "@tessallite/shared-ui/hooks/useStreamStall";

afterEach(() => {
  vi.useRealTimers();
});

describe("useStreamStall (Bug-10076)", () => {
  it("reports a stall after the threshold with no stream activity", () => {
    vi.useFakeTimers();
    const { result } = renderHook(
      ({ activity, active }) => useStreamStall(activity, active, 20000),
      { initialProps: { activity: { id: "draft-1" }, active: true } },
    );
    expect(result.current).toBe(false);

    act(() => {
      vi.advanceTimersByTime(19000);
    });
    expect(result.current).toBe(false);

    act(() => {
      vi.advanceTimersByTime(2000);
    });
    expect(result.current).toBe(true);
  });

  it("resets the clock on every stream event", () => {
    vi.useFakeTimers();
    const { result, rerender } = renderHook(
      ({ activity, active }) => useStreamStall(activity, active, 20000),
      { initialProps: { activity: { id: "draft-1" } as object, active: true } },
    );

    act(() => {
      vi.advanceTimersByTime(15000);
    });
    rerender({ activity: { id: "draft-1", narration: "The" }, active: true });
    act(() => {
      vi.advanceTimersByTime(15000);
    });
    // 30 s since mount, but only 15 s since the last token.
    expect(result.current).toBe(false);

    act(() => {
      vi.advanceTimersByTime(6000);
    });
    expect(result.current).toBe(true);
  });

  it("never reports a stall once the stream is over", () => {
    vi.useFakeTimers();
    const { result, rerender } = renderHook(
      ({ activity, active }) => useStreamStall(activity, active, 20000),
      { initialProps: { activity: { id: "draft-1" } as object | null, active: true } },
    );
    act(() => {
      vi.advanceTimersByTime(25000);
    });
    expect(result.current).toBe(true);

    rerender({ activity: null, active: false });
    act(() => {
      vi.advanceTimersByTime(60000);
    });
    expect(result.current).toBe(false);
  });
});
