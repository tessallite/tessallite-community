/**
 * Opens the answer — a chart or a table — in an Office dialog window.
 *
 * A task pane is a few hundred pixels wide and Office has no API to resize it,
 * so the shared chat UI's in-pane maximise can never exceed the pane.
 * `displayDialogAsync` opens a real window sized to the screen.
 *
 * A dialog cannot read add-in storage or call the API — Office allows it only
 * `messageParent`/`addHandlerAsync` — so the child says when it is listening and
 * the parent posts the payload back. Needs DialogApi 1.2 for `messageChild`.
 *
 * The traffic in the other direction is what makes Save work. The dialog is a
 * real browser window, so it can download files and write the clipboard, but it
 * cannot touch the workbook. For "Save as Excel" it therefore builds the .xlsx
 * bytes itself and posts them here as base64, and the parent — which does have
 * the Excel API — calls `Excel.createWorkbook`. See utils/xlsxWriter.ts.
 */
import {
  buildAutoChartSpec,
  parseVisualArtifact,
  type ResultMeta,
  type TurnResponse,
  type VisualArtifact,
} from "@tessallite/shared-ui";
import { getCanonicalTableRows } from "@tessallite/shared-ui/components/VisualArtifactBlock";
import type { ArtifactNumericMetadata } from "@tessallite/shared-ui/utils/artifactValues";
import { hasCompleteAutoChartRoles, type AutoChartMetadata } from "@tessallite/shared-ui/utils/chartSpec";
import { strings } from "../i18n/strings";
import { composeProvenanceFooter } from "./provenanceFooter";
import { normalizeAgentSemanticQuery } from "./semanticQueryNormalizer";
import { tableResultStatus } from "./reportBuilderActions";
import { resultNeedsRefetch } from "./resultCompleteness";

export interface VisualActionData {
  artifact: VisualArtifact | null;
  rows: Record<string, unknown>[];
}

/**
 * Resolve the dataset used by every rendered-turn action. Persisted visual
 * artifacts survive a reload even when the turn's result sample does not, so
 * parse the artifact before the empty-data gate and use its rows as fallback.
 */
export function resolveVisualActionData(
  renderedOutput: string | null | undefined,
  resultRows?: Record<string, unknown>[],
  metadata?: ArtifactNumericMetadata | null,
): VisualActionData {
  const artifact = parseVisualArtifact(renderedOutput, metadata);
  const rows =
    resultRows && resultRows.length > 0
      ? resultRows
      : artifact?.rows ?? [];
  return { artifact, rows };
}

/**
 * Whether this turn shows a chart that can be popped out.
 *
 * Automatic charts use the same specification as the inline result. Excel's
 * worksheet insertion uses its own chart recommendation.
 */
export function turnHasPopoutChart(
  artifact: { chart_type?: string | null } | null | undefined,
  rows: Record<string, unknown>[] | undefined,
  metadata?: AutoChartMetadata | null,
): boolean {
  if (artifact) return Boolean(artifact.chart_type && artifact.chart_type !== "kpi");
  if (!rows || rows.length === 0) return false;
  const spec = buildAutoChartSpec(rows, undefined, metadata);
  return spec !== null && spec.kind !== "metric";
}

/** What the popped-out window shows, and so which Save formats it offers. */
export type PopoutKind = "chart" | "table";

export interface ChartPopoutPayload {
  /**
   * Chart or table. Decides the rendered block and the Save menu. Required:
   * this payload crosses a window boundary, so it says what it is rather than
   * leaving the dialog to infer it from which fields happen to be populated.
   */
  kind: PopoutKind;
  /** Parsed `tessallite.visual.v1` artifact, when the turn carried one. */
  artifact?: Record<string, unknown> | null;
  /** Result rows for the table, a chart fallback, or a derived chart. */
  rows?: Record<string, unknown>[];
  /** Governed display text paired with the supplied table or chart-fallback rows. */
  tableDisplayRows?: Record<string, string>[];
  tableMemberLabels?: ResultMeta["sample_member_labels"];
  /** Governed display text paired with the original sample for a derived chart. */
  chartDisplayRows?: Record<string, string>[];
  palette?: string;
  chartMembers?: ResultMeta["sample_members"];
  number_formats_unavailable?: boolean;
  /** Column order for a table export. Falls back to the first row's keys. */
  columns?: string[];
  numericMetadata?: AutoChartMetadata;
  missingChartRoles?: boolean;
  /** Result keys whose decimal strings can be exported as numbers. */
  measureColumns?: string[];
  /** Older task panes could populate measureColumns from citations. */
  hasDecimalColumnMetadata?: true;
  /** Completeness of the rows sent to this window, including any preview cap. */
  completeness?: ResultMeta["completeness"];
  /** Completeness of the table shown if the chart artifact cannot render. */
  fallbackTableCompleteness?: ResultMeta["completeness"];
  title?: string;
  provenance?: string;
  /**
   * Whether the parent can open a workbook for the dialog. Resolved here, in
   * the task pane, because the dialog runs outside the Excel document and
   * cannot answer the requirement-set question for itself.
   */
  canCreateWorkbook?: boolean;
}

/** Sent by the dialog once it is listening. */
export const POPOUT_READY = "tessallite:chart-popout:ready";

/**
 * Messages the dialog sends back to the task pane. The initial payload travels
 * the other way and carries no `type`, which is how the dialog tells an
 * instruction from its data.
 */
export type PopoutRequest =
  | { type: "close" }
  | { type: "createWorkbook"; base64: string };

/** The parent's answer to a `createWorkbook` request, so Save is never silent. */
export interface PopoutWorkbookResult {
  type: "workbookResult";
  ok: boolean;
  error?: string;
}

/** Office: a dialog is already open for this add-in (only one is allowed). */
const DIALOG_ALREADY_OPEN = 12007;

/** False in a plain browser, and on hosts too old to message the dialog. */
export function isChartPopoutSupported(): boolean {
  try {
    return (
      typeof Office?.context?.ui?.displayDialogAsync === "function" &&
      Office.context.requirements.isSetSupported("DialogApi", "1.2")
    );
  } catch {
    return false;
  }
}

/**
 * Whether "Save as Excel" can open a workbook instead of downloading a file.
 * `Excel.createWorkbook` arrived in ExcelApi 1.8; below that the dialog falls
 * back to an .xlsx download.
 */
export function isCreateWorkbookSupported(): boolean {
  try {
    return (
      typeof Excel !== "undefined" &&
      typeof Excel.createWorkbook === "function" &&
      Office.context.requirements.isSetSupported("ExcelApi", "1.8")
    );
  } catch {
    return false;
  }
}

/**
 * Assemble what the dialog needs, in one place, so both entry points — the
 * pop-out button and the Visual panel's maximise — send an identical payload.
 */
export function buildPopoutPayload(
  turn: Pick<TurnResponse, "rendered_output" | "result_meta" | "query_result_rows" | "query_result_sample" | "user_message">
    & Partial<Pick<TurnResponse, "semantic_query" | "id" | "citations">>,
  resultRows?: Record<string, unknown>[],
  scope?: {
    model?: string | null;
    persona?: string | null;
    modelPersonas?: Record<string, string>;
    /** Names by model or persona id, for the source line a reader sees. */
    names?: Record<string, string>;
  },
): ChartPopoutPayload | null {
  const meta = turn.result_meta;
  const sample = turn.query_result_sample?.length ? turn.query_result_sample : undefined;
  const sampleDisplayRows = sample && meta?.sample_display_rows?.length === sample.length
    ? meta.sample_display_rows
    : undefined;
  const { artifact, rows: actionRows } = resolveVisualActionData(
    turn.rendered_output,
    sample ?? resultRows,
    meta,
  );
  const kind = turnHasPopoutChart(artifact, actionRows, meta) ? "chart" : "table";
  const table = artifact ?? meta?.table;
  const canonicalTableRows = getCanonicalTableRows(table);
  const chartArtifact = kind === "chart" ? artifact : null;
  const rows = kind === "chart" ? actionRows : canonicalTableRows ?? actionRows;
  if (rows.length === 0 && !canonicalTableRows) return null;

  const tableColumns = canonicalTableRows ? table?.table_columns : undefined;
  const displayedRowCount = chartArtifact?.rows.length ?? rows.length;
  const returnedRowCount = Math.max(turn.query_result_rows ?? 0, meta?.rows_returned ?? 0);
  const completenessFor = (rowCount: number): ResultMeta["completeness"] =>
    resultNeedsRefetch(meta, returnedRowCount, rowCount)
      ? "partial"
      : meta?.completeness ?? "unknown";

  // The chart binding can omit columns. Use the governed sample when a
  // chart-only artifact has no canonical table, and verify it against the
  // query's output keys even when the chart has the expected number of rows.
  const fallbackRows = canonicalTableRows ?? sample;
  const fallbackColumns = canonicalTableRows ? tableColumns : meta?.result_columns;
  let fallbackTableCompleteness: ResultMeta["completeness"] | undefined;
  if (chartArtifact) {
    fallbackTableCompleteness = completenessFor(fallbackRows?.length ?? chartArtifact.rows.length);
    if (fallbackTableCompleteness === "complete") {
      if (!fallbackRows || fallbackRows.length !== returnedRowCount || !fallbackColumns?.length) {
        fallbackTableCompleteness = "unknown";
      } else if (
        (meta?.rows_returned != null && meta.rows_returned !== returnedRowCount)
        || fallbackRows.some(row =>
          fallbackColumns.some(column => !Object.prototype.hasOwnProperty.call(row, column)),
        )
      ) {
        fallbackTableCompleteness = "partial";
      }
    }
  }

  const measureColumns = table?.decimal_columns
    ? [...new Set([...meta?.decimal_columns ?? [], ...table.decimal_columns])]
    : meta?.decimal_columns;
  // Only complete results can leave the dialog. Send the visible summary,
  // never the query, SQL, or the rest of the conversation.
  const query = normalizeAgentSemanticQuery(turn.semantic_query);
  const trace = turn.citations?.find(citation => citation.filter_grain)?.filter_grain;
  // Unsupported predicates prevent replay, but do not change the answer's model.
  const raw = turn.semantic_query;
  const model = raw && typeof raw === "object" && "model_id" in raw && typeof raw.model_id === "string"
    ? raw.model_id : scope?.model;
  // The answer names the persona that ran it, also when the user chose none.
  const executed = meta?.drill_scope;
  const persona = executed && executed.model_id === model ? executed.persona_id : model && Object.prototype.hasOwnProperty.call(scope?.modelPersonas ?? {}, model)
    ? scope?.modelPersonas?.[model]
    : model === scope?.model ? scope?.persona : undefined;
  const named = (id?: string | null) => (id && scope?.names?.[id]) || id;
  const provenance = composeProvenanceFooter({
    model: named(model), persona: named(persona),
    semanticQuery: query ? JSON.stringify(query) : undefined,
    resultStatus: [
      (!query || !turn.semantic_query) && (trace || strings.chartPopout.queryUnavailable),
      tableResultStatus(meta, displayedRowCount, { showRequestedLimit: true }).resultStatus,
      meta?.result_id || turn.id,
      strings.chartPopout.openedAt,
    ].filter(Boolean).join(" | "),
    partial: meta?.completeness === "partial",
    isoTimestamp: new Date().toISOString(),
  });
  const tableDisplayRows = canonicalTableRows ? table?.table_display_rows : sampleDisplayRows;
  return {
    kind,
    artifact: chartArtifact as Record<string, unknown> | null,
    rows: chartArtifact ? (canonicalTableRows ? undefined : sample) : rows,
    tableDisplayRows: kind === "table" || (chartArtifact && !canonicalTableRows)
      ? tableDisplayRows : undefined,
    tableMemberLabels: canonicalTableRows ? table?.table_member_labels : meta?.sample_member_labels,
    chartDisplayRows: kind === "chart" && !chartArtifact ? sampleDisplayRows : undefined,
    palette: meta?.chart_color_palette,
    chartMembers: kind === "chart" && !chartArtifact && sample ? meta?.sample_members : undefined,
    number_formats_unavailable: meta?.number_formats_unavailable,
    columns: chartArtifact
      ? fallbackColumns ?? (fallbackRows ? Object.keys(fallbackRows[0]) : chartArtifact.columns)
      : tableColumns ?? Object.keys(rows[0] ?? {}),
    measureColumns,
    numericMetadata: meta || measureColumns ? {
      column_types: meta?.column_types,
      decimal_columns: measureColumns,
      column_roles: meta?.column_roles,
    } : undefined,
    missingChartRoles: !artifact && actionRows.length > 0
      && !hasCompleteAutoChartRoles(Object.keys(actionRows[0] ?? {}), meta?.column_roles),
    hasDecimalColumnMetadata: meta?.decimal_columns === undefined ? undefined : true,
    completeness: completenessFor(displayedRowCount),
    fallbackTableCompleteness,
    title: turn.user_message,
    provenance,
    canCreateWorkbook: isCreateWorkbookSupported(),
  };
}

/**
 * Act on a request from the dialog. Split out so the message handler below
 * stays readable, and so each branch reports its own failure — a Save that
 * quietly does nothing is worse than one that says why.
 */
function handleDialogRequest(
  raw: string,
  dialog: Office.Dialog,
  onError?: (reason: string) => void,
): void {
  let request: PopoutRequest;
  try {
    request = JSON.parse(raw) as PopoutRequest;
  } catch {
    return; // not one of ours
  }

  if (request?.type === "close") {
    dialog.close();
    return;
  }

  if (request?.type === "createWorkbook") {
    const answer = (result: PopoutWorkbookResult) => {
      try {
        dialog.messageChild(JSON.stringify(result));
      } catch {
        // The window was closed before the workbook opened; nothing to tell.
      }
    };
    try {
      Promise.resolve(Excel.createWorkbook(request.base64))
        .then(() => answer({ type: "workbookResult", ok: true }))
        .catch(() => {
          onError?.(strings.chartPopout.workbookFailed);
          answer({
            type: "workbookResult",
            ok: false,
            error: strings.chartPopout.workbookFailed,
          });
        });
    } catch {
      onError?.(strings.chartPopout.workbookFailed);
      answer({
        type: "workbookResult",
        ok: false,
        error: strings.chartPopout.workbookFailed,
      });
    }
  }
}

/**
 * @param onError told why the window did not open, so the click is never a
 *   silent no-op. Office allows one dialog per add-in, so the common case is a
 *   second pop-out while the first is still open (12007).
 */
export function openChartPopout(
  payload: ChartPopoutPayload,
  onError?: (reason: string) => void,
): void {
  const url = new URL("chart-dialog.html", document.baseURI).href;
  Office.context.ui.displayDialogAsync(
    url,
    { height: 70, width: 70, displayInIframe: false },
    (result) => {
      if (result.status !== Office.AsyncResultStatus.Succeeded) {
        onError?.(
          result.error?.code === DIALOG_ALREADY_OPEN
            ? strings.chartPopout.alreadyOpen
            : strings.chartPopout.openFailed,
        );
        return;
      }
      const dialog = result.value;
      dialog.addEventHandler(Office.EventType.DialogMessageReceived, (arg) => {
        const message = (arg as { message?: string }).message;
        // Only send once the child is listening; sending earlier races its load.
        if (message === POPOUT_READY) {
          dialog.messageChild(JSON.stringify(payload));
          return;
        }
        if (typeof message === "string") {
          handleDialogRequest(message, dialog, onError);
        }
      });
    },
  );
}
