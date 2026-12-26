import { chatTranslationKey } from "@tessallite/shared-ui/utils/chatTranslation";
import { chatCatalogueLocale, translateChat } from "./runtime";

/**
 * Shared-UI i18n key map for the Excel plugin.
 *
 * The shared ChatCanvas and its sub-components call `t(key, params?)` via
 * ChatProvider context. This module provides a thin `t()` wrapper backed by
 * an English fallback map plus the runtime's localized shared-chat subset.
 * Keys mirror the platform's `en.json` grouping convention (domain.key).
 *
 * IMPORTANT: every key referenced in shared-ui/src/components must be present
 * here, and parameterized entries must use the SAME parameter names the
 * shared component passes. The canonical reference is
 * `frontend/src/i18n/en/shared-chat.json`. See Bug-6517.
 *
 * Parameterized entries are stored as plain interpolation templates
 * (`"{{displayCount}} rows"`), identical in shape to the canonical shared-chat.json
 * and to the localized overrides in `runtime.ts`. `translateChat` performs the
 * `{{param}}` substitution uniformly. Entries MUST NOT re-format the incoming
 * params (no `Number(p.count).toLocaleString()` etc.): the shared-ui producers
 * already pass DISPLAY-READY, pre-grouped strings (e.g. MetadataBadges passes
 * `displayCount: rows.toLocaleString()` -> "1,234"), so coercing them back through
 * `Number()` yielded `NaN` in the task pane while the web host — which does
 * plain interpolation — rendered correctly (deep-review finding: "NaN rows").
 * The plugin must mirror the canonical template verbatim so the two hosts agree.
 */

const STRINGS: Record<string, string> = {
  // Chat canvas
  "chat.chatAria": "Chat panel",
  "chat.collapseThought": "Collapse thought stream",
  "chat.conversationAria": "Conversation messages",
  "chat.createConversationFailed": "Could not create conversation. Please try again.",
  "chat.connectionError": "Connection error. Please try again.",
  "chat.emptyHint": "Ask a question to get started.",
  "chat.emptyTitle": "No messages yet",
  "chat.compactEmptyTitle": "Ask about your data",
  "chat.compactEmptyHint": "Questions are answered from the published model under your persona.",
  "chat.blockError": "Something went wrong rendering this block.",
  "chat.contentError": "Something went wrong rendering this content.",
  "badges.streaming": "Answering",
  "badges.cancelled": "Cancelled",
  "badges.clarify": "Clarification needed",
  "badges.error": "Error",
  "badges.unknown": "Status unavailable",
  "chat.expandThought": "Expand thought stream",
  "chat.requestError": "Something went wrong. Please try again.",
  "chat.retry": "Retry",
  "chat.retryAria": "Retry sending message",
  "chat.scopeMismatch": "That conversation was created under a different model or persona. Starting a new conversation with your current settings.",
  "chat.scrollToBottomAria": "Scroll to bottom",
  "chat.stillWorking": "Still working on the answer. This is taking longer than usual.",
  "chat.thinking": "Thinking...",
  "chat.thinkingAria": "Agent is thinking",
  "chat.thoughtStreaming": "Thought stream is available",
  "chat.titleSaveFailed": "Could not save conversation title.",

  // Stream errors (Bug-8370) — typed StreamErrorCode -> friendly message
  "stream.error.denied": "You do not have access to send this question. Check your project and persona.",
  "stream.error.disabled": "The agent is switched off for this project. Ask your administrator to enable it.",
  "stream.error.missing": "Conversation not found. Select another conversation.",
  "stream.error.context": "The conversation context has changed. Check the selected model and persona.",
  "stream.error.busy": "Another question is being answered in this conversation.",
  "stream.error.rejected": "This question was not accepted. Check the question and your selections.",
  "turn.withheld": "Answer withheld",
  "turn.withheldDetail": "The reviewer could not release this answer.",
  "turn.stopping": "Stopping this answer…",
  "turn.stopped": "This answer was stopped before it finished.",
  "turn.stopFailed": "The service could not confirm the stop. Check the conversation for the result.",
  "turn.stopUnconfirmed": "The service has not confirmed the stop yet. Tessallite keeps trying while you are connected.",
  "chat.sendUnconfirmed": "Tessallite has not yet confirmed that it received your question. It keeps checking; press Stop to cancel the question.",
  "judge.requestCorrection": "Request a correction",
  "stream.error.httpError": "The server rejected the request. Please try again.",
  "stream.error.timeout": "The response took too long and timed out. Please try again.",
  "stream.error.unexpectedEnd": "The response ended unexpectedly. Please check the conversation or try again.",
  "stream.error.connectionLost": "Connection was lost after the response started. Please check the conversation before resending.",
  "stream.error.networkError": "A connection problem prevented the response from completing. Please try again.",

  // Composer
  "composer.placeholder": "Ask a question about your data...",

  // DataTableBlock (Bug-7546: these keys were missing, causing raw key display)
  "dataTable.copied": "Copied",
  "dataTable.copy": "Copy table as TSV",
  "dataTable.exceedsLimit": "Results exceed the display limit ({{count}} rows). Try refining your query.",
  "dataTable.no": "No",
  "dataTable.yes": "Yes",

  "composer.messageInputAria": "Message input",
  "composer.sendAria": "Send message",
  "composer.stopAria": "Stop generating",

  // Turn
  "turn.calcStepDescription": "Step",
  "turn.calcStepValue": "Value",
  "turn.diagnostics": "Diagnostics",
  "turn.presentationLabels": "Presentation labels",
  "turn.errorFallback": "An error occurred while generating this response.",
  "turn.maximizeVisual": "Maximize chart",
  "turn.physicalQuery": "Physical query",
  "turn.refused": "This request was refused",
  "turn.refusedSafeDetail": "The request was refused by the configured guardrails.",
  "turn.numberFormatsUnavailable": "Model number formats were unavailable for this result.",
  "turn.rephrase": "Rephrase",
  "turn.rephraseHint": "Try rephrasing your question.",
  "turn.semanticQuery": "Semantic query",
  "turn.supportingDetails": "Supporting details",
  "turn.thinking": "Thinking",
  "turn.viewTrace": "View trace",
  "turn.visual": "Visual",

  // Badges
  "badges.completed": "Completed",
  "feedback.saveFailed": "Your vote could not be saved. Please try again.",
  "feedback.helpful": "Helpful",
  "feedback.notHelpful": "Not helpful",
  "badges.blocked": "Blocked",
  "badges.rowSecurityNarrowed": "Narrowed by row security",

  "route.aggregate": "Aggregate",
  "route.composite": "Combined queries",
  "route.cached": "Result cache (original route: {{route}})",
  "route.cachedReason": "Served from the result cache. Original routing reason: {{reason}}",
  "route.cachedParts": "{{route}} (some parts from the result cache)",
  "route.cachedPartsReason": "{{reason}} Some parts were served from the result cache.",
  "route.named_query": "Named query",
  "route.pocket": "Pocket",
  "route.source": "Source",
  "route.kpi_metadata": "KPI definitions",
  "route.introspect": "Model definitions",
  "route.discover_members": "Dimension values",
  "route.reason.kpi_metadata": "Answered from KPI definitions without a data query.",
  "route.reason.introspect": "Answered from model definitions without a data query.",
  "route.reason.discover_members": "Answered with the available dimension values.",
  "route.reason.aggregate": "Answered from a pre-built aggregate table for faster results.",
  "route.reason.composite": "Combined results from independently governed queries.",
  "route.reason.named_query": "Answered from a materialised Named Query table.",
  "route.reason.pocket": "Answered from a cached pocket table for faster results.",
  "route.reason.source": "The results came from the source database.",
  "route.unknownReason": "Route type: {{route}}",
  // Citations
  "citations.label": "Citations",
  "citations.source": "Source",
  "citations.measure": "Measure",
  "citations.dimension": "Dimension",
  "citations.provenance.title": "How this number was calculated",
  "citations.provenance.definitionLabel": "Definition",
  "citations.provenance.noDefinition": "No definition recorded for this field.",
  "citations.provenance.valueLabel": "Value",
  "citations.provenance.filterGrainLabel": "Filters and grouping applied",
  "citations.provenance.noQuestionFilters": "No additional filters or grouping recorded for this question. Access rules still apply.",
  "citations.provenance.personaDefaults": "Persona default filters applied.",
  "citations.provenance.cached": "Served from the result cache.",
  "citations.provenance.cachedParts": "Some parts of this answer were served from the result cache.",
  "citations.provenance.live": "Live data",
  "citations.provenance.stale": "Stored data may be out of date.",
  "citations.provenance.updated": "Source updated at {{time}}",
  "citations.provenance.published": "Oldest working table published at {{time}}",
  "citations.provenance.refreshed": "Last refreshed at {{time}}",
  "citations.provenance.failed": "The latest refresh failed.",

  // Chart
  "chart.ariaDescription": "Chart of the query result.",
  "chart.missingRoles": "Automatic chart unavailable because some result columns have no confirmed dimension or measure role.",
  "chart.ambiguousProjection": "Chart unavailable because multiple returned rows share the same axis and series values. Showing the governed result table instead.",
  "chart.distribution": "Distribution",
  "chart.exportTitle": "Save",
  "chart.measuresDimension": "Measures",
  "chart.result": "Result",
  "chart.rowsDimension": "Rows",
  "chart.trend": "Trend",
  "chart.valueSeriesName": "Value",

  // Judge
  "judge.evaluating": "Reviewing answer...",
  "judge.approves": "Review passed",
  "judge.concerned": "Review warning",
  "judge.didNotApprove": "Review blocked this answer",
  "judge.unavailable": "Review unavailable",
  "judge.correctPreviousNoReason": "Please correct the previous answer and answer again without using the blocked wording.",

  // Model picker
  "modelPicker.tooltip": "Select model",
  "modelPicker.ariaLabel": "Select model",
  "modelPicker.projectDefault": "Project default",
  "modelPicker.projectDefaultHint": "Chooses among the models available to you",
  "modelPicker.sectionLabel": "Available models",
  "modelPicker.none": "No models available",
  "modelPicker.updateFailed": "Could not update model selection.",

  // Rendered output
  "renderedOutput.closeAria": "Close",
  "renderedOutput.dialogTitle": "Output",
  "renderedOutput.iframeTitle": "Rendered answer output",
  "renderedOutput.openLargerAria": "Open larger view",
  "renderedOutput.unsafeFallback": "The visual output could not be displayed safely.",
  "resultCompleteness.partial": "Partial result: rows shown: {{shown}}. Total rows: at least {{minimum}}. Totals and extremes may be incomplete.",
  "resultCompleteness.partialLabel": "Partial result",
  "resultCompleteness.partialPreview": "Partial result: showing {{preview}} of {{returned}} returned rows. Additional matching rows were excluded by the query limit.",
  "resultCompleteness.preview": "Preview: showing {{preview}} of {{returned}} result rows. The bounded result is complete.",
  "resultCompleteness.unknown": "Result completeness is unknown because this saved answer predates completeness tracking.",
  "resultCompleteness.unknownLabel": "Result completeness is unknown",

  // Trace
  "trace.answerTrace": "Answer trace",
  "trace.howIThought": "How I thought about this",
  "trace.semanticQuery": "Semantic query",
  "trace.physicalQuery": "Physical query",
  "trace.shapeWithValue": "Shape: {{shape}}",
  "trace.close": "Close trace",
  "trace.expand": "Expand panel",
  "trace.info": "The trace shows how this answer was produced. The summary says where the data came from, which measures and dimensions were used and how long it took. Technical sections, where enabled, show the agent's reasoning, the semantic query it sent to the model and the SQL run against the data source.",
  "trace.infoLabel": "About the answer trace",
  "trace.retract": "Retract panel",
  "trace.summary": "How this answer was produced",

  // Parameterized entries — plain `{{param}}` interpolation templates, mirroring
  // the canonical shared-chat.json verbatim. `translateChat` substitutes the
  // params (as-is, no re-formatting — see the file header). The param NAMES here
  // are the ones the shared-ui producers pass to `t()` (e.g. InlineStepCard
  // passes `{ n }`, MetadataBadges passes `{ count, displayCount }`).
  "trace.dimensionsUsed": "Dimensions used: {{names}}",
  "trace.measuresUsed": "Measures used: {{names}}",
  "trace.servedFrom": "Data from: {{source}}",
  "trace.timeTaken": "Time taken: {{ms}} ms",
  "badges.judge": "Judge: {{verdict}}",
  "badges.rows.one": "{{displayCount}} row",
  "badges.rows": "{{displayCount}} rows",
  "badges.seconds": "{{seconds}}s",
  "chart.ariaLabel": "{{title}} chart. Expand the data table below for the underlying values.",
  "chart.rowLabel": "Row {{n}}",
  "chart.truncated": "Showing first {{count}} of {{total}} rows",
  "chart.omittedMeasures": "Some measures omitted",
  "composer.tooLong": "Message exceeds {{max}} character limit",
  "steps.header": "Steps ({{n}})",
  "steps.step": "Step {{n}}",
  "trace.latencyMs": "{{ms}}ms",
  "trace.routeWithValue": "Route: {{route}}",
  "trace.toolWithValue": "Tool: {{tool}}",
  "turn.calculationSteps": "Calculation steps ({{count}})",
  "turn.closeVisual": "Close",
  "turn.calcStepFormula": "Formula: {{formula}}",
  "turn.showData.one": "Show data ({{count}} row)",
  "turn.showData": "Show data ({{count}} rows)",
  "turn.answeredBy": "Answered by {{provider}}",
};

/**
 * All shared-chat keys this plugin resolves. Exported so the parity test can
 * assert (structurally, against the canonical shared-chat.json) that every
 * canonical key is covered and correctly classified — replacing the former
 * hand-maintained key list that silently drifted (deep-review finding).
 */
export const CHAT_STRING_KEYS: ReadonlySet<string> = new Set(Object.keys(STRINGS));

export function chatT(key: string, params?: Record<string, string | number>): string {
  const selected = chatTranslationKey(STRINGS, key, params?.count, chatCatalogueLocale());
  return translateChat(selected, STRINGS[selected] ?? key, params);
}
