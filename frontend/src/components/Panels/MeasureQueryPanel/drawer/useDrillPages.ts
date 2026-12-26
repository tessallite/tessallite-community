import { useState } from "react";
import { DRILL_PAGE_LIMIT } from "@tessallite/shared-ui/utils/drillPages";
import type { DrillThroughResponse } from "../../../../api/types";

interface Position {
  previous: { cursor: string | null; count: number }[];
  exhausted?: boolean;
  limit: number;
  start: number;
}

export function useDrillPages(
  result: DrillThroughResponse | null,
  size: number,
  load: (cursor: string | null, limit: number, minimumRows?: number) => Promise<DrillThroughResponse | undefined>,
) {
  const [position, setPosition] = useState<Position>();
  const { previous, limit, start } = position ?? { previous: [], limit: size, start: 0 };
  const end = start + size;
  const localNext = !!result && end < result.rows.length;
  const cursor = result?.page.next_cursor;
  const more = result?.page.has_more && !result.truncated;
  // Without a keyset, replace the first window in one governed read. Never
  // append rows from separate reads ordered by a non-unique key.
  const nextIndex = previous.reduce((offset, window) => offset + window.count, result?.rows.length ?? 0);
  const expand = more && !cursor && !position?.exhausted && limit < DRILL_PAGE_LIMIT && nextIndex < DRILL_PAGE_LIMIT;
  const hasNext = localNext || !!(more && (cursor || expand));
  const page = result && {
    ...result,
    rows: result.rows.slice(start, end),
    page: { ...result.page, has_more: hasNext },
  };

  async function next() {
    if (!result || !hasNext) return;
    if (localNext) {
      setPosition({ ...position, previous, limit, start: end });
    } else if (expand) {
      const wider = await load(null, DRILL_PAGE_LIMIT, nextIndex + 1);
      if (wider) setPosition(wider.rows.length > nextIndex
        ? { previous: [], limit: DRILL_PAGE_LIMIT, start: nextIndex }
        : { previous, limit, start, exhausted: true });
    } else if (cursor && await load(cursor, limit)) {
      setPosition({ previous: [...previous, { cursor: result.page.cursor || null, count: result.rows.length }], limit, start: 0 });
    }
  }

  async function prev() {
    if (start) {
      setPosition({ ...position, previous, limit, start: Math.max(0, start - size) });
    } else if (previous.length) {
      const earlier = await load(previous[previous.length - 1].cursor, limit);
      if (earlier) setPosition({
        previous: previous.slice(0, -1), limit,
        start: Math.max(0, Math.ceil(earlier.rows.length / size) - 1) * size,
      });
    }
  }

  return {
    page, next, prev, reset: () => setPosition(undefined),
    hasPrev: start > 0 || previous.length > 0,
    incomplete: !!result && (result.truncated || (result.page.has_more && !cursor && !expand)),
  };
}
