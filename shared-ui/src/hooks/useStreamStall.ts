import { useEffect, useRef, useState } from "react";

/** Bug-10076 — default silence before the pane says it is still working. */
export const STREAM_STALL_THRESHOLD_MS = 20000;

/**
 * Bug-10076 — reports whether an active stream has been silent for longer
 * than `thresholdMs`.
 *
 * The server keeps the SSE connection alive with heartbeats while the
 * narrator is silent, so the pane showed a static "Thinking..." for as long
 * as a stalled provider took, with nothing telling the user the request is
 * still alive. `activity` is any value that changes when a stream event
 * arrives (the streaming draft object is replaced on every event); each
 * change resets the clock. The result is false whenever `active` is false.
 */
export function useStreamStall(
  activity: unknown,
  active: boolean,
  thresholdMs: number = STREAM_STALL_THRESHOLD_MS,
): boolean {
  const [stalled, setStalled] = useState(false);
  const lastActivityRef = useRef<number>(Date.now());

  useEffect(() => {
    lastActivityRef.current = Date.now();
    setStalled(false);
  }, [activity]);

  useEffect(() => {
    if (!active) {
      setStalled(false);
      return;
    }
    const tick = () => {
      setStalled(Date.now() - lastActivityRef.current >= thresholdMs);
    };
    const id = setInterval(tick, 1000);
    return () => clearInterval(id);
  }, [active, thresholdMs]);

  return active && stalled;
}
