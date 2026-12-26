import { useEffect, useRef, useState } from "react";
import { useT } from "../../../../i18n";
import {
  Box,
  Button,
  Chip,
  CircularProgress,
  Paper,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import { queryRouterApiClient } from "../../../../api/client";
import { rowSecurityDeniedAll } from "../../../../utils/rowSecurity";
import type { Dimension, DrillThroughFilter, DrillThroughResponse, Measure, FieldSurfaceScope } from "../../../../api/types";
import { renderDimValue } from "../pivot";
import type { CellCoord } from "../types";
import { buildInitialGroupingLevels } from "../drillRequest";
import PivotErrorAlert from "../PivotErrorAlert";
import { toPivotError, type PivotPanelError } from "../pivotErrors";
import { routeLabel } from "@tessallite/shared-ui/utils/routePresentation";
import { measureKindLabelKeys } from "../../MeasureKindSummary";

import { checkDrillIdentity, drillAccessChanged, drillModelChanged, DRILL_DEFAULT_SIZE as PAGE_SIZE } from "@tessallite/shared-ui/utils/drillPages";
import { exportDrillCsv } from "./drillCsv";
import { useDrillPages } from "./useDrillPages";
import FreshnessIndicator from "../controls/FreshnessIndicator";

type Props = {
  measure: Measure;
  captions?: ReadonlyMap<string, string>;
  coord: CellCoord;
  rowDims: Dimension[];
  colDims: Dimension[];
  personaId?: string | null;
  scope?: FieldSurfaceScope;
  scopeReady?: boolean;
  disabledReason?: string;
  // F-019-03: active-slicer predicates so the decomposed drill reconciles
  // with the clicked calculated-measure cell.
  filters?: DrillThroughFilter[];
  // Bug-6278: when Force Live is on, decomposition drills must also pin to
  // source data so they are not silently served from an aggregate/pocket.
  forceLive?: boolean;
};


export default function DrillMiniPanel({ captions, measure, coord, rowDims, colDims, personaId, filters, forceLive, scope, scopeReady = true, disabledReason }: Props) {
  const t = useT();
  const [windowResult, setResult] = useState<DrillThroughResponse | null>(null);
  const [loading, setLoading] = useState(false);
  // Bug-8182 (review B4): a drill failure leads with a friendly message and keeps
  // raw backend/transport text behind the collapsed accordion. A calc-measure
  // drill is a QUERY, so the friendly message is the generic drill-failed one —
  // never a pivot-config-invalid message (toPivotError's membership gate ensures
  // a query-router code is not mislabeled).
  const [error, setError] = useState<PivotPanelError | null>(null);
  const pages = useDrillPages(windowResult, PAGE_SIZE, load);
  const result = pages.page;

  const scopeKey = JSON.stringify([scope, scopeReady, personaId, measure.id, coord.rowValues, coord.colValues, rowDims.map(d => d.id), colDims.map(d => d.id), filters, forceLive, disabledReason]);
  const currentScopeRef = useRef(scopeKey);
  currentScopeRef.current = scopeKey;
  const requestGenerationRef = useRef(0);
  function readDrillPage(cursor: string | null, limit: number, origin = windowResult) {
    return queryRouterApiClient.drillThrough(
      measure.id,
      {
        grouping_levels: buildInitialGroupingLevels(coord, rowDims, colDims),
        expected_deployed_version_id: scope?.deployedVersionId ?? undefined,
        ...(scope?.factGroupId ? { fact_group_id: scope.factGroupId } : {}),
        ...(scope?.modelPersonas ? { model_personas: scope.modelPersonas } : {}),
        ...(scope?.modelFactGroups ? { model_fact_groups: scope.modelFactGroups } : {}),
        ...(filters && filters.length > 0 ? { filters } : {}),
        detail_rows: true,
        limit,
        ...(cursor ? { cursor } : {}),
        ...(forceLive ? { force_route: "source" as const } : {}),
      },
      personaId ?? origin?.persona_id ?? personaId,
    );
  }

  async function exportAll() {
    if (!windowResult || !scopeReady || disabledReason || loading) return;
    const generation = ++requestGenerationRef.current;
    const current = () => scopeKey === currentScopeRef.current && generation === requestGenerationRef.current;
    setLoading(true);
    setError(null);
    try {
      const status = await exportDrillCsv(measure.display_name || measure.name, windowResult, readDrillPage, current);
      if (!current() || !status || status === "complete") return;
      if (status === "denied") setResult(null);
      setError({ message: t(status === "denied" ? "query.rowSecurityDeniedBody" : "drill.exportIncomplete") });
    } catch (err) {
      if (current()) {
        if (drillModelChanged(err) || (windowResult && drillAccessChanged(err))) {
          setResult(null);
          setError({ message: t(drillModelChanged(err) ? "drill.modelChanged" : "drill.accessChanged") });
        } else setError(toPivotError(err, t, t("drillMini.failed")));
      }
    } finally {
      if (current()) setLoading(false);
    }
  }

  async function load(cursor: string | null, limit = PAGE_SIZE, minimumRows = 0, origin = windowResult) {
    if (!scopeReady || disabledReason) return;
    const requestKey = scopeKey;
    const generation = ++requestGenerationRef.current;
    setLoading(true);
    setError(null);
    try {
      const r = await readDrillPage(cursor, limit, origin);
      if (requestKey !== currentScopeRef.current || generation !== requestGenerationRef.current) return;
      // Bug-8453 / R5 finding F2: an RLS deny-all returns zero detail rows.
      // Rendering that as an empty drill grid tells the analyst the cell has
      // no underlying detail, which is a claim about the data rather than
      // about their access.
      if (rowSecurityDeniedAll(r)) {
        setResult(null);
        setError({ message: t("query.rowSecurityDeniedBody") });
        return;
      }
      if (origin) checkDrillIdentity(origin, r);
      if (r.rows.length >= minimumRows) setResult(r);
      return r;
    } catch (err) {
      if (requestKey !== currentScopeRef.current || generation !== requestGenerationRef.current) return;
      if (drillModelChanged(err) || (windowResult && drillAccessChanged(err))) {
        setResult(null);
        setError({ message: t(drillModelChanged(err) ? "drill.modelChanged" : "drill.accessChanged") });
      } else setError(toPivotError(err, t, t("drillMini.failed")));
    } finally {
      if (requestKey === currentScopeRef.current && generation === requestGenerationRef.current) setLoading(false);
    }
  }

  useEffect(() => {
    ++requestGenerationRef.current;
    pages.reset(); setResult(null); setLoading(false); setError(null);
    if (scopeReady) void load(null, PAGE_SIZE, 0, null);
    return () => { ++requestGenerationRef.current; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [scopeKey, scopeReady, disabledReason]);

  return (
    <Paper variant="outlined" sx={{ p: 1.5, display: "flex", flexDirection: "column", gap: 1 }}>
      <Stack direction="row" alignItems="center" spacing={1} flexWrap="wrap">
        <Typography variant="subtitle2">{measure.display_name || measure.name}</Typography>
        <Chip size="small" label={t(measureKindLabelKeys(measure).derivation)} variant="outlined" />
        {result && (
          <Typography variant="caption" color="text.secondary">
            {/* Bug-7281: raw route_type is untranslated backend English; route the pivot's shared label helper (Bug-6282 precedent) so it never diverges. */}
            {result.route_type && `${routeLabel(result.route_type, t)} · `}{t("drillMini.rowsOnPage", { count: String(result.rows.length) })}
            {result.execution_ms > 0 && <> · <bdi>{result.execution_ms} ms</bdi></>}
          </Typography>
        )}
      </Stack>

      {disabledReason && <Typography color="text.secondary">{disabledReason}</Typography>}
      {error && <PivotErrorAlert error={error} />}
      {loading && <CircularProgress size={18} />}

      {result && !loading && (
        <>
          {result.reason && <Typography variant="caption">{result.reason}</Typography>}
          <FreshnessIndicator routeType={result.route_type} freshness={result.freshness} cacheStatus={result.cache_status} />
          {pages.incomplete && <Typography role="status">{t("drill.incomplete")}</Typography>}
          <TableContainer sx={{ maxHeight: 260, overflow: "auto" }}>
            <Table size="small" stickyHeader>
              <TableHead>
                <TableRow>
                  {result.columns.map((col) => (
                    <TableCell key={col} sx={{ fontWeight: 600 }}>
                      {captions?.get(col) || col}
                    </TableCell>
                  ))}
                </TableRow>
              </TableHead>
              <TableBody>
                {result.rows.map((row, i) => (
                  <TableRow key={i}>
                    {result.columns.map((col) => (
                      <TableCell key={col}><bdi>{renderDimValue(row[col], t("pivot.nullValue"))}</bdi></TableCell>
                    ))}
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </TableContainer>

          <Stack direction="row" gap={1} alignItems="center">
            <Button size="small" variant="outlined" disabled={loading || !pages.hasPrev} onClick={pages.prev}>
              {t("drillMini.prev")}
            </Button>
            <Button size="small" variant="outlined" disabled={loading || !result.page.has_more} onClick={pages.next}>
              {t("drillMini.next")}
            </Button>
            <Button size="small" disabled={!scopeReady || !!disabledReason} onClick={exportAll}>
              {t("drill.exportAll")}
            </Button>
            <Box sx={{ flexGrow: 1 }} />
            <Typography variant="caption" color="text.secondary">
              {t("drillMini.pageSize", { size: String(PAGE_SIZE) })}
            </Typography>
          </Stack>
        </>
      )}
    </Paper>
  );
}
