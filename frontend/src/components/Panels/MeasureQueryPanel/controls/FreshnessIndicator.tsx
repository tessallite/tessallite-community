/**
 * Result-surface data-freshness indicator (Bug-8103 / F-104-03).
 *
 * An analyst must be able to tell how fresh a result is before trusting or
 * sharing it. This renders a consumer-facing freshness chip on the pivot
 * result header:
 *   - Live source route  -> "Current live data".
 *   - Accelerated route (aggregate / pocket) with a known materialisation time
 *     -> "As of <timestamp>", flagged when the serve-time overdue gate marked
 *     it stale.
 *
 * Freshness for accelerated routes comes from a backend-authoritative field on
 * the execute response (`freshness`), owned by the query-router/gateway serve
 * path. Until that field is populated this component degrades gracefully:
 * source executions show "Current live data"; cache re-serves are labelled as cached,
 * and accelerated routes without a timestamp show nothing rather than a false
 * claim. See the H1 scope_request for the backend field contract.
 *
 * ``variant="message"`` renders the same statement as a sentence, used under
 * the SQL panel's result after a run.
 */
import { Chip, Tooltip, Typography } from "@mui/material";
import ScheduleIcon from "@mui/icons-material/ScheduleOutlined";
import BoltIcon from "@mui/icons-material/BoltOutlined";
import WarningAmberIcon from "@mui/icons-material/WarningAmberOutlined";
import { useT } from "../../../../i18n";
import { formatDateTime } from "../../../../i18n/dates";
import type { ResultFreshness } from "../../../../api/types";

function formatTimestamp(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return formatDateTime(d);
}

function FreshnessMessage({ text }: { text: string }) {
  return (
    <Typography variant="caption" color="text.secondary" display="block" sx={{ mt: 0.5 }} data-testid="result-freshness">
      {text}
    </Typography>
  );
}

export default function FreshnessIndicator({
  routeType,
  freshness,
  cacheStatus,
  variant = "chip",
}: {
  routeType: string;
  freshness?: ResultFreshness | null;
  cacheStatus?: "cache_hit" | null;
  variant?: "chip" | "message";
}) {
  const t = useT();
  const failure = freshness?.latest_refresh_failed ? t("pivot.freshnessRefreshFailed") : "";
  const publishedAt = freshness?.oldest_working_table_published_at;
  const publication = publishedAt
    ? t("pivot.freshnessWorkingTablePublication", { time: formatTimestamp(publishedAt) })
    : "";

  if (freshness?.source_invalidated_at) {
    const label = t(freshness.is_live ? "pivot.freshnessSourceUpdate" : "pivot.freshnessMixedSourceUpdate");
    const pairs = freshness.source_invalidations?.length ? freshness.source_invalidations : [{
      invalidated_at: freshness.source_invalidated_at, last_refreshed_at: freshness.last_refreshed_at ?? null,
    }];
    const text = [label, ...pairs.map(({ invalidated_at, last_refreshed_at }) => {
      const update = formatTimestamp(invalidated_at);
      return last_refreshed_at
        ? t("pivot.freshnessSourceUpdateWithRefresh", { update, time: formatTimestamp(last_refreshed_at) })
        : t("pivot.freshnessSourceUpdateNoRefresh", { update });
    }), failure, publication].filter(Boolean).join(" ");
    if (variant === "message") return <FreshnessMessage text={text} />;
    return (
      <Tooltip title={text} placement="top" arrow>
        <Chip size="small" variant="outlined" color="warning" icon={<WarningAmberIcon sx={{ fontSize: 14 }} />} label={label} />
      </Tooltip>
    );
  }

  const cached = cacheStatus === "cache_hit";
  if (cached && !freshness?.last_refreshed_at && !publication) {
    const text = t("pivot.freshnessCachedTooltip");
    if (variant === "message") return <FreshnessMessage text={text} />;
    return (
      <Tooltip title={text} placement="top" arrow>
        <Chip size="small" variant="outlined" icon={<ScheduleIcon sx={{ fontSize: 14 }} />} label={t("pivot.freshnessCached")} />
      </Tooltip>
    );
  }

  const isLive = !cached && (freshness?.is_live ?? routeType === "source");
  if (isLive && variant === "message") {
    return <FreshnessMessage text={t("pivot.freshnessLiveTooltip")} />;
  }
  if (isLive) {
    return (
      <Tooltip title={t("pivot.freshnessLiveTooltip")} placement="top" arrow>
        <Chip
          size="small"
          variant="outlined"
          color="success"
          icon={<BoltIcon sx={{ fontSize: 14 }} />}
          label={t("pivot.freshnessLive")}
        />
      </Tooltip>
    );
  }

  const refreshedAt = freshness?.last_refreshed_at;
  if (!refreshedAt) {
    if (publication) {
      if (variant === "message") return <FreshnessMessage text={publication} />;
      return <Chip size="small" variant="outlined" icon={<ScheduleIcon sx={{ fontSize: 14 }} />} label={publication} />;
    }
    // Accelerated route but no known age (backend field not yet populated).
    // Show nothing rather than assert a freshness we cannot substantiate.
    return null;
  }

  const stale = freshness?.is_stale === true;
  const label = t("pivot.freshnessAsOf", { time: formatTimestamp(refreshedAt) });
  const tooltip = [t(stale ? "pivot.freshnessStaleTooltip" : "pivot.freshnessAsOfTooltip"), failure, publication]
    .filter(Boolean).join(" ");
  if (variant === "message") {
    const time = formatTimestamp(refreshedAt);
    return (
      <FreshnessMessage
        text={(cached ? `${t("pivot.freshnessCachedTooltip")} ` : "")
          + `${stale ? t("pivot.freshnessStale", { time }) : label}. ${tooltip}`}
      />
    );
  }
  return (
    <Tooltip
      title={tooltip}
      placement="top"
      arrow
    >
      <Chip
        size="small"
        variant="outlined"
        color={stale || failure ? "warning" : "default"}
        icon={
          stale || failure ? (
            <WarningAmberIcon sx={{ fontSize: 14 }} />
          ) : (
            <ScheduleIcon sx={{ fontSize: 14 }} />
          )
        }
        label={(cached ? `${t("pivot.freshnessCached")}: ` : "") + (stale ? t("pivot.freshnessStale", { time: formatTimestamp(refreshedAt) }) : label)}
      />
    </Tooltip>
  );
}
