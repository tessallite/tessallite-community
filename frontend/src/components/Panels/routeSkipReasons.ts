/**
 * Bug-6972: the router records why a query was not served from an aggregate
 * or a pocket (``aggregate_skipped_reasons`` / ``pocket_skipped_reason`` on the
 * router trace step). This turns those tokens into translated sentences for
 * the query panel. An unknown token is shown as sent, so a new router reason
 * is never hidden.
 */
import type { PipelineTrace } from "../../api/types";

type Translate = (key: string, vars?: Record<string, string | number>) => string;

export interface SkipReasons {
  aggregate: string[];
  pocket: string[];
}

function label(token: string, t: Translate): string {
  const key = `query.skip.${token}`;
  const text = t(key);
  return text === key ? token : text;
}

export function routeSkipReasons(trace: PipelineTrace | null | undefined, t: Translate): SkipReasons {
  const data = (trace?.steps ?? []).find((s) => s.stage === "router")?.data as
    | { aggregate_skipped_reasons?: unknown; pocket_skipped_reason?: unknown }
    | undefined;
  const aggregateTokens = Array.isArray(data?.aggregate_skipped_reasons)
    ? [...new Set(data.aggregate_skipped_reasons.filter((r): r is string => typeof r === "string" && r !== ""))]
    : [];
  const pocketToken = typeof data?.pocket_skipped_reason === "string" ? data.pocket_skipped_reason : "";
  return {
    aggregate: aggregateTokens.map((r) => label(r, t)),
    pocket: pocketToken ? [label(pocketToken, t)] : [],
  };
}
