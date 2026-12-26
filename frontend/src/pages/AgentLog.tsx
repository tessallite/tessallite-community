import { Fragment, useCallback, useMemo, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { useMutation, useQuery } from "@tanstack/react-query";
import { isAxiosError } from "axios";
import {
  Alert,
  Box,
  Button,
  Card,
  CardContent,
  CircularProgress,
  Collapse,
  IconButton,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import ArrowBackIcon from "@mui/icons-material/ArrowBack";
import SearchIcon from "@mui/icons-material/SearchOutlined";
import ExpandMoreIcon from "@mui/icons-material/ExpandMore";
import ChevronLeftIcon from "@mui/icons-material/ChevronLeft";
import ChevronRightIcon from "@mui/icons-material/ChevronRight";
import ThumbUpIcon from "@mui/icons-material/ThumbUp";
import ThumbDownIcon from "@mui/icons-material/ThumbDown";
import { useProject } from "../api/hooks";
import { agentApi, type AgentKpis, type EvalReport, type LogFilters, type LogTurnRow } from "../api/agentApi";
import { statusColor } from "../theme/tokens";
import HelpIconButton from "../components/HelpIconButton";
import { useT } from "../i18n";
import { formatDateTime } from "../i18n/dates";

function formatTokens(n: number): string {
  if (n >= 1000) return `${(n / 1000).toFixed(1)}k`;
  return String(n);
}

function formatLatency(ms: number): string {
  if (ms >= 1000) return `${(ms / 1000).toFixed(1)}s`;
  return `${ms}ms`;
}

function verdictSeverity(v: string | null): string {
  if (!v) return "default";
  if (v === "pass") return "success";
  if (v === "fail") return "error";
  return "warning";
}

function statusSeverity(s: string): string {
  if (s === "ok") return "success";
  if (s === "refused") return "warning";
  if (s === "error") return "error";
  return "default";
}

function StatusBadge({ label, severity }: { label: string; severity: string }) {
  const sc = statusColor(severity);
  return (
    <Typography
      component="span"
      variant="caption"
      sx={{
        px: 0.5,
        py: 0.125,
        borderRadius: 0.5,
        fontWeight: 500,
        fontSize: 11,
        bgcolor: sc.bg,
        color: sc.fg,
        whiteSpace: "nowrap",
      }}
    >
      {label}
    </Typography>
  );
}

function DetailBlock({
  label,
  children,
}: {
  label: string;
  children: React.ReactNode;
}) {
  if (!children) return null;
  return (
    <Box sx={{ mb: 1.5 }}>
      <Typography
        variant="caption"
        color="text.secondary"
        sx={{ fontWeight: 600, display: "block", mb: 0.25 }}
      >
        {label}
      </Typography>
      {children}
    </Box>
  );
}

function CodeBlock({ value }: { value: string }) {
  return (
    <Box
      component="pre"
      sx={{
        m: 0,
        p: 1,
        bgcolor: "grey.50",
        border: 1,
        borderColor: "divider",
        borderRadius: 0.5,
        fontSize: 12,
        fontFamily: "'JetBrains Mono', 'Fira Code', monospace",
        overflow: "auto",
        maxHeight: 200,
        whiteSpace: "pre-wrap",
        wordBreak: "break-word",
      }}
    >
      {value}
    </Box>
  );
}

function JsonBlock({ value }: { value: unknown }) {
  return <CodeBlock value={JSON.stringify(value, null, 2)} />;
}

function PromptBlock({
  messages,
}: {
  messages: Record<string, string>;
}) {
  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
      {Object.entries(messages).map(([role, text]) => (
        <Box key={role}>
          <Typography
            variant="caption"
            sx={{ fontWeight: 700, textTransform: "uppercase", mb: 0.25, display: "block" }}
          >
            {role}
          </Typography>
          <Box
            component="pre"
            sx={{
              m: 0,
              p: 1,
              bgcolor: "background.paper",
              border: 1,
              borderColor: "divider",
              borderRadius: 0.5,
              fontSize: 12,
              fontFamily: "'JetBrains Mono', 'Fira Code', monospace",
              overflow: "auto",
              maxHeight: 400,
              whiteSpace: "pre-wrap",
              wordBreak: "break-word",
            }}
          >
            {String(text)}
          </Box>
        </Box>
      ))}
    </Box>
  );
}

function ExpandedRow({ row }: { row: LogTurnRow }) {
  const t = useT();
  return (
    <Box sx={{ px: 2, py: 1.5, bgcolor: "grey.50" }}>
      <Stack direction="row" spacing={3} sx={{ flexWrap: "wrap" }}>
        <Box sx={{ flex: 1, minWidth: 320 }}>
          <DetailBlock label={t("agentLog.detailPromptSentToLlm")}>
            {row.prompt_messages ? (
              <PromptBlock messages={row.prompt_messages} />
            ) : (
              <Typography variant="caption" color="text.disabled">
                {t("agentLog.detailNotCaptured")}
              </Typography>
            )}
          </DetailBlock>
          <DetailBlock label={t("agentLog.detailRawLlmResponse")}>
            {row.llm_raw_response ? (
              <CodeBlock value={row.llm_raw_response} />
            ) : (
              <Typography variant="caption" color="text.disabled">
                {t("agentLog.detailNotCaptured")}
              </Typography>
            )}
          </DetailBlock>
          {row.thought_summary && (
            <DetailBlock label={t("agentLog.detailThoughtProcess")}>
              <CodeBlock value={row.thought_summary} />
            </DetailBlock>
          )}
          {row.llm_plan && (
            <DetailBlock label={t("agentLog.detailLlmPlan")}>
              <JsonBlock value={row.llm_plan} />
            </DetailBlock>
          )}
          {row.shape_id && (
            <DetailBlock label={t("agentLog.detailShape")}>
              <Typography variant="body2">{row.shape_id}</Typography>
            </DetailBlock>
          )}
          {row.semantic_query && (
            <DetailBlock label={t("agentLog.detailSemanticQuery")}>
              <JsonBlock value={row.semantic_query} />
            </DetailBlock>
          )}
          {row.routed_sql && (
            <DetailBlock label={t("agentLog.detailPhysicalSql")}>
              <CodeBlock value={row.routed_sql} />
            </DetailBlock>
          )}
          {row.answer_text && (
            <DetailBlock label={t("agentLog.detailAnswer")}>
              <Typography variant="body2"><bdi>{row.answer_text}</bdi></Typography>
            </DetailBlock>
          )}
        </Box>
        <Box sx={{ flex: 1, minWidth: 320 }}>
          {row.citations && row.citations.length > 0 && (
            <DetailBlock label={t("agentLog.detailCitations")}>
              <JsonBlock value={row.citations} />
            </DetailBlock>
          )}
          {row.judge_reasoning && (
            <DetailBlock label={t("agentLog.detailJudgeReasoning")}>
              <CodeBlock value={row.judge_reasoning} />
            </DetailBlock>
          )}
          {row.judge_metrics && (
            <DetailBlock label={t("agentLog.detailJudgeMetrics")}>
              <JsonBlock value={row.judge_metrics} />
            </DetailBlock>
          )}
          {row.guardrail_actions && row.guardrail_actions.length > 0 && (
            <DetailBlock label={t("agentLog.detailGuardrailActions")}>
              <JsonBlock value={row.guardrail_actions} />
            </DetailBlock>
          )}
          {row.user_feedback && (
            <DetailBlock label={t("agentLog.detailUserFeedback")}>
              <JsonBlock value={row.user_feedback} />
            </DetailBlock>
          )}
        </Box>
      </Stack>
    </Box>
  );
}

function KpiCard({ label, value, sub }: { label: string; value: React.ReactNode; sub?: string }) {
  return (
    <Box
      sx={{
        flex: 1,
        minWidth: 100,
        px: 1.5,
        py: 1,
        borderRadius: 1,
        bgcolor: "background.paper",
        border: 1,
        borderColor: "divider",
      }}
    >
      <Typography variant="caption" color="text.secondary" sx={{ fontWeight: 600 }}>
        {label}
      </Typography>
      <Typography variant="h6" fontWeight={700} sx={{ lineHeight: 1.2, mt: 0.25 }}>
        {value}
      </Typography>
      {sub && (
        <Typography variant="caption" color="text.disabled">
          {sub}
        </Typography>
      )}
    </Box>
  );
}

function KpiStrip({ projectId }: { projectId: string }) {
  const t = useT();
  const kpiQuery = useQuery<AgentKpis>({
    queryKey: ["agent-kpis", projectId],
    queryFn: () => agentApi.getKpis(projectId, 30),
    enabled: Boolean(projectId),
  });

  if (kpiQuery.isLoading) {
    return (
      <Card variant="outlined">
        <CardContent sx={{ py: 1.5, px: 2, "&:last-child": { pb: 1.5 } }}>
          <CircularProgress size={16} />
        </CardContent>
      </Card>
    );
  }

  if (!kpiQuery.data) return null;

  const k = kpiQuery.data;
  const feedbackTotal = k.feedback_up + k.feedback_down;
  const satisfaction = feedbackTotal > 0 ? Math.round((k.feedback_up / feedbackTotal) * 100) : null;

  return (
    <Card variant="outlined">
      <CardContent sx={{ py: 1, px: 1.5, "&:last-child": { pb: 1 } }}>
        <Stack direction="row" spacing={1} sx={{ flexWrap: "wrap" }} useFlexGap>
          <KpiCard label={t("agentLog.kpiTotalTurns")} value={k.total_turns} sub={t("agentLog.kpiWindowDays", { days: String(k.window_days) })} />
          <KpiCard label={t("agentLog.kpiOkRefused")} value={<bdi>{k.ok_turns} / {k.refused_turns}</bdi>} />
          <KpiCard
            label={t("agentLog.kpiFeedback")}
            value={
              <Stack direction="row" spacing={1} alignItems="center">
                <Stack direction="row" spacing={0.25} alignItems="center">
                  <ThumbUpIcon sx={{ fontSize: 14, color: "success.main" }} />
                  <span>{k.feedback_up}</span>
                </Stack>
                <Stack direction="row" spacing={0.25} alignItems="center">
                  <ThumbDownIcon sx={{ fontSize: 14, color: "error.main" }} />
                  <span>{k.feedback_down}</span>
                </Stack>
              </Stack>
            }
            sub={satisfaction !== null ? t("agentLog.kpiSatisfaction", { pct: String(satisfaction) }) : t("agentLog.kpiNoVotes")}
          />
          <KpiCard label={t("agentLog.kpiCitations")} value={`${(k.citations_rate * 100).toFixed(0)}%`} sub={t("agentLog.kpiOfOkTurns")} />
          <KpiCard label={t("agentLog.kpiAggRouted")} value={`${(k.aggregate_route_rate * 100).toFixed(0)}%`} sub={t("agentLog.kpiOfOkTurns")} />
          <KpiCard label={t("agentLog.kpiJudgeBlocked")} value={`${(k.judge_block_rate * 100).toFixed(0)}%`} />
          {k.dlq_depth > 0 && <KpiCard label={t("agentLog.kpiDlqDepth")} value={k.dlq_depth} />}
        </Stack>
      </CardContent>
    </Card>
  );
}

/**
 * The agent eval harness, given a way in.
 *
 * ``agentApi.runEval`` and the whole ``POST .../agent/eval/run`` endpoint have
 * existed with no caller: the only way to replay a project's example questions
 * and see whether the agent regressed was to call the API by hand. The run
 * spends real LLM budget and is gated server-side on the project modeller role,
 * so the control is shown to the same tier rather than to every viewer.
 */
function EvalStrip({ projectId }: { projectId: string }) {
  const t = useT();
  const evalMutation = useMutation({
    mutationFn: () => agentApi.runEval(projectId),
  });
  const report: EvalReport | undefined = evalMutation.data;

  return (
    <Card variant="outlined">
      <CardContent sx={{ py: 1, px: 1.5, "&:last-child": { pb: 1 } }}>
        <Stack direction="row" spacing={1} alignItems="center" sx={{ flexWrap: "wrap" }} useFlexGap>
          <Typography variant="subtitle2" fontWeight={600}>
            {t("agentLog.evalTitle")}
          </Typography>
          <Button
            variant="outlined"
            size="small"
            disabled={evalMutation.isPending}
            onClick={() => evalMutation.mutate()}
          >
            {evalMutation.isPending ? t("agentLog.evalRunning") : t("agentLog.evalRunButton")}
          </Button>
          {evalMutation.isPending && <CircularProgress size={14} />}
          <Typography variant="caption" color="text.secondary">
            {t("agentLog.evalDiagnosticDescription")}
          </Typography>
        </Stack>

        {evalMutation.isError && (
          <Alert severity="error" sx={{ mt: 1 }}>
            {t("agentLog.evalError", {
              error: (evalMutation.error as Error)?.message ?? "",
            })}
          </Alert>
        )}

        {report && (
          <>
            {/* A regression is the outcome that matters: the server documents
                it as a FAILED run whatever the ok/refused/error counts say, so
                it is stated as its own verdict rather than left to be inferred
                from the numbers beside it. A run that answered nothing, in
                which a question failed to run, or that stopped on its budget
                before every question ran is not a clean result either. */}
            <Alert
              severity={
                report.regressed
                  ? "error"
                  : report.total === 0 || report.error > 0 || report.budget_stopped
                    ? "warning"
                    : "success"
              }
              sx={{ mt: 1 }}
            >
              {report.regressed
                ? t("agentLog.evalRegressed")
                : report.total === 0
                  ? t("agentLog.evalNoQuestions")
                  : report.error > 0
                    ? t("agentLog.evalIncomplete", {
                        errors: String(report.error),
                        count: report.total,
                      })
                    : report.budget_stopped
                      ? t("agentLog.evalPartial", { count: report.total })
                      : t("agentLog.evalNotRegressed")}
            </Alert>
            {report.budget_stopped && (
              <Alert severity="warning" sx={{ mt: 1 }}>
                {t("agentLog.evalBudgetStopped", { reason: report.budget_stopped })}
              </Alert>
            )}
            <Stack
              direction="row"
              spacing={1}
              sx={{ flexWrap: "wrap", mt: 1 }}
              useFlexGap
            >
              <KpiCard label={t("agentLog.evalTotal")} value={report.total} />
              <KpiCard label={t("agentLog.evalCompleted")} value={report.ok} />
              <KpiCard label={t("agentLog.evalRefused")} value={report.refused} />
              <KpiCard label={t("agentLog.evalClarify")} value={report.clarify} />
              <KpiCard label={t("agentLog.evalErrors")} value={report.error} />
              {report.accuracy_score != null && (
                <KpiCard
                  label={t("agentLog.evalPlanMatchRate")}
                  value={`${(report.accuracy_score * 100).toFixed(0)}%`}
                />
              )}
            </Stack>
            <Typography
              variant="caption"
              color="text.secondary"
              sx={{ mt: 0.5, display: "block" }}
            >
              {t("agentLog.evalDecompositionStats", {
                compared: String(report.decomposition_compared),
                unparseable: String(report.decomposition_unparseable),
                count: report.decomposition_regressions,
              })}
            </Typography>
            {report.rows.map((row, index) => (
              <Box component="details" key={index} sx={{ mt: 1, overflowWrap: "anywhere" }}>
                <summary>
                  {row.question} ({row.status}) — {row.decomposition_match === false
                    ? t("agentLog.evalMismatch")
                    : row.decomposition_match === true
                      ? t("agentLog.evalMatched")
                      : t("agentLog.evalNotCompared")}
                </summary>
                <Typography variant="caption">{t("agentLog.model")} {row.model_id}</Typography>
                {row.error && <Alert severity="error">{row.error}</Alert>}
                {row.decomposition_comparison?.skip_reason && (
                  <Typography>{row.decomposition_comparison.skip_reason}</Typography>
                )}
                {row.decomposition_comparison?.fields?.map((field) => (
                  <Typography key={field.field_name} variant="body2">
                    {field.field_name} — {field.skipped
                      ? t("agentLog.evalNotCompared")
                      : field.matched ? t("agentLog.evalMatched") : t("agentLog.evalMismatch")}
                    {" "}{t("agentLog.evalValues", {
                      expected: JSON.stringify(field.expected),
                      actual: JSON.stringify(field.actual),
                    })} {field.detail}
                  </Typography>
                ))}
                {row.expected_decomposition != null && (
                  <Box component="pre" sx={{ whiteSpace: "pre-wrap" }}>
                    {t("agentLog.evalExpectedPlan")} {JSON.stringify(row.expected_decomposition, null, 2)}
                  </Box>
                )}
                {row.plan && (
                  <Box component="pre" sx={{ whiteSpace: "pre-wrap" }}>
                    {t("agentLog.detailLlmPlan")} {JSON.stringify(row.plan, null, 2)}
                  </Box>
                )}
              </Box>
            ))}
          </>
        )}
      </CardContent>
    </Card>
  );
}

export default function AgentLog() {
  const t = useT();
  const { tenantId, projectId } = useParams<{
    tenantId: string;
    projectId: string;
  }>();
  const navigate = useNavigate();
  const project = useProject(projectId!);

  const [filters, setFilters] = useState<LogFilters>({
    page: 1,
    page_size: 25,
  });
  const [draftDateFrom, setDraftDateFrom] = useState("");
  const [draftDateTo, setDraftDateTo] = useState("");
  const [draftUser, setDraftUser] = useState("");
  const [draftQ, setDraftQ] = useState("");
  const [expandedId, setExpandedId] = useState<string | null>(null);

  const logQuery = useQuery({
    queryKey: ["agent-log", projectId, filters],
    queryFn: () => agentApi.getLog(projectId!, filters),
    enabled: Boolean(projectId),
    placeholderData: (prev) => prev,
  });

  const handleSearch = useCallback(() => {
    setExpandedId(null);
    setFilters({
      date_from: draftDateFrom || undefined,
      date_to: draftDateTo || undefined,
      caller_ref: draftUser || undefined,
      q: draftQ || undefined,
      page: 1,
      page_size: 25,
    });
  }, [draftDateFrom, draftDateTo, draftUser, draftQ]);

  const handleKeyDown = useCallback(
    (e: React.KeyboardEvent) => {
      if (e.key === "Enter") handleSearch();
    },
    [handleSearch],
  );

  const totalPages = useMemo(() => {
    if (!logQuery.data) return 0;
    return Math.ceil(logQuery.data.total / logQuery.data.page_size);
  }, [logQuery.data]);

  const projectName =
    project.data?.display_name ?? project.data?.slug ?? "";

  const logDisabled = isAxiosError(logQuery.error)
    && logQuery.error.response?.status === 404
    && logQuery.error.response?.data?.detail?.error_code === "AGENT_LOG_DISABLED";

  if (logDisabled) {
    return (
      <Stack spacing={2} sx={{ p: 2 }}>
        <Button
          startIcon={<ArrowBackIcon />}
          onClick={() => navigate(`/tenants/${tenantId}/projects/${projectId}`)}
          sx={{ alignSelf: "flex-start" }}
        >
          {t("agentLog.backToProject")}
        </Button>
        <Alert severity="info">{t("agentLog.disabled")}</Alert>
      </Stack>
    );
  }

  return (
    <Box sx={{ display: "flex", flexDirection: "column", height: "calc(100vh - 64px)" }}>
      {/* Header strip */}
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          px: 1.5,
          py: 0.5,
          borderBottom: 1,
          borderColor: "divider",
          gap: 1,
        }}
      >
        <Tooltip title={t("agentLog.backToProject")}>
          <IconButton
            size="small"
            onClick={() =>
              navigate(`/tenants/${tenantId}/projects/${projectId}`)
            }
          >
            <ArrowBackIcon fontSize="small" />
          </IconButton>
        </Tooltip>
        <Typography variant="h6" fontWeight={700} noWrap>
          {projectName}
          <Typography
            component="span"
            variant="h6"
            fontWeight={400}
            color="text.secondary"
            sx={{ mx: 0.75 }}
          >
            {t("common.pipeSeparator")}
          </Typography>
          {t("agentLog.title")}
        </Typography>
        <HelpIconButton href="/help/agent/agent-log-screen.html" />
      </Box>

      <Box
        sx={{
          p: 2,
          flex: 1,
          display: "block",
          "& > * + *": { mt: 2 },
          overflow: "auto",
        }}
      >

      {/* Filter bar */}
      <Card variant="outlined">
        <CardContent sx={{ py: 1.5, px: 2, "&:last-child": { pb: 1.5 } }}>
          <Stack
            direction="row"
            spacing={1.5}
            alignItems="center"
            flexWrap="wrap"
            useFlexGap
          >
            <TextField
              label={t("agentLog.filterFromLabel")}
              type="date"
              size="small"
              InputLabelProps={{ shrink: true }}
              inputProps={{ "aria-label": t("agentLog.filterFromLabel") }}
              value={draftDateFrom}
              onChange={(e) => setDraftDateFrom(e.target.value)}
              onKeyDown={handleKeyDown}
              sx={{ width: 150 }}
            />
            <TextField
              label={t("agentLog.filterToLabel")}
              type="date"
              size="small"
              InputLabelProps={{ shrink: true }}
              inputProps={{ "aria-label": t("agentLog.filterToLabel") }}
              value={draftDateTo}
              onChange={(e) => setDraftDateTo(e.target.value)}
              onKeyDown={handleKeyDown}
              sx={{ width: 150 }}
            />
            <TextField
              label={t("agentLog.filterUserLabel")}
              size="small"
              value={draftUser}
              onChange={(e) => setDraftUser(e.target.value)}
              onKeyDown={handleKeyDown}
              sx={{ width: 180 }}
            />
            <TextField
              label={t("agentLog.filterQuestionLabel")}
              size="small"
              value={draftQ}
              onChange={(e) => setDraftQ(e.target.value)}
              onKeyDown={handleKeyDown}
              sx={{ flex: 1, minWidth: 180 }}
            />
            <Button
              variant="contained"
              size="small"
              startIcon={<SearchIcon sx={{ fontSize: 16 }} />}
              onClick={handleSearch}
              sx={{ textTransform: "none" }}
            >
              {t("agentLog.searchButton")}
            </Button>
            {logQuery.data != null && (
              <Typography variant="caption" color="text.secondary">
                {t("agentLog.matchingRecords", { count: logQuery.data.total })}
              </Typography>
            )}
          </Stack>
        </CardContent>
      </Card>

      {/* KPI strip */}
      {logQuery.isSuccess && <KpiStrip projectId={projectId!} />}

      {/* Eval harness — project modeller capability, mirroring the endpoint gate */}
      {logQuery.isSuccess && project.data?.caller_can_author === true && <EvalStrip key={projectId} projectId={projectId!} />}

      {/* Loading */}
      {logQuery.isLoading && (
        <Box sx={{ p: 4, display: "flex", justifyContent: "center" }}>
          <CircularProgress size={22} />
        </Box>
      )}

      {/* Error */}
      {logQuery.isError && (
        <Alert severity="error">
          {t("agentLog.loadError", { error: String((logQuery.error as Error)?.message ?? "unknown error") })}
        </Alert>
      )}

      {/* Empty state */}
      {!logQuery.isLoading &&
        !logQuery.isError &&
        logQuery.data &&
        logQuery.data.items.length === 0 && (
          <Alert severity="info">{t("agentLog.noMatchingRecords")}</Alert>
        )}

      {/* Results table */}
      {logQuery.data && logQuery.data.items.length > 0 && (
        <Card variant="outlined">
          <CardContent sx={{ p: 0, "&:last-child": { pb: 0 } }}>
            <TableContainer>
              <Table size="small" stickyHeader>
                <TableHead>
                  <TableRow>
                    <TableCell sx={{ width: 28, px: 0.5 }} />
                    <TableCell sx={{ fontWeight: 600 }}>{t("agentLog.colTimestamp")}</TableCell>
                    <TableCell sx={{ fontWeight: 600 }}>{t("agentLog.colUser")}</TableCell>
                    <TableCell sx={{ fontWeight: 600 }}>{t("agentLog.colQuestion")}</TableCell>
                    <TableCell sx={{ fontWeight: 600 }}>{t("agentLog.colStatus")}</TableCell>
                    <TableCell sx={{ fontWeight: 600 }}>{t("agentLog.colVerdict")}</TableCell>
                    <TableCell sx={{ fontWeight: 600 }}>{t("agentLog.colRoute")}</TableCell>
                    <TableCell sx={{ fontWeight: 600 }} align="center">
                      {t("agentLog.colFeedback")}
                    </TableCell>
                    <TableCell sx={{ fontWeight: 600 }} align="right">
                      {t("agentLog.colRows")}
                    </TableCell>
                    <TableCell sx={{ fontWeight: 600 }} align="right">
                      {t("agentLog.colTokens")}
                    </TableCell>
                    <TableCell sx={{ fontWeight: 600 }} align="right">
                      {t("agentLog.colLatency")}
                    </TableCell>
                  </TableRow>
                </TableHead>
                <TableBody>
                  {logQuery.data.items.map((row) => {
                    const isExpanded = expandedId === row.turn_id;
                    return (
                      <Fragment key={row.turn_id}>
                        <TableRow
                          hover
                          sx={{
                            cursor: "pointer",
                            "& > *": {
                              borderBottom: isExpanded ? "none" : undefined,
                            },
                          }}
                          onClick={() =>
                            setExpandedId(isExpanded ? null : row.turn_id)
                          }
                        >
                          <TableCell sx={{ px: 0.5, py: 0.5 }}>
                            <IconButton size="small">
                              <ExpandMoreIcon
                                sx={{
                                  fontSize: 18,
                                  transition: "transform 0.2s",
                                  transform: isExpanded
                                    ? "rotate(180deg)"
                                    : "rotate(0deg)",
                                }}
                              />
                            </IconButton>
                          </TableCell>
                          <TableCell
                            sx={{ fontSize: 13, py: 0.5, whiteSpace: "nowrap" }}
                          >
                            {formatDateTime(row.created_at)}
                          </TableCell>
                          <TableCell sx={{ fontSize: 13, py: 0.5 }}>
                            {row.caller_ref}
                          </TableCell>
                          <TableCell
                            sx={{
                              fontSize: 13,
                              py: 0.5,
                              maxWidth: 280,
                              overflow: "hidden",
                              textOverflow: "ellipsis",
                              whiteSpace: "nowrap",
                            }}
                          >
                            <bdi>{row.user_message}</bdi>
                          </TableCell>
                          <TableCell sx={{ py: 0.5 }}>
                            <StatusBadge
                              label={row.status}
                              severity={statusSeverity(row.status)}
                            />
                          </TableCell>
                          <TableCell sx={{ py: 0.5 }}>
                            {row.judge_verdict ? (
                              <StatusBadge
                                label={row.judge_verdict}
                                severity={verdictSeverity(row.judge_verdict)}
                              />
                            ) : (
                              <Typography
                                variant="caption"
                                color="text.disabled"
                              >
                                {t("common.na")}
                              </Typography>
                            )}
                          </TableCell>
                          <TableCell sx={{ fontSize: 13, py: 0.5 }}>
                            {row.route ?? t("common.na")}
                          </TableCell>
                          <TableCell align="center" sx={{ py: 0.5 }}>
                            {row.user_feedback?.vote === "up" ? (
                              <ThumbUpIcon sx={{ fontSize: 14, color: "success.main" }} />
                            ) : row.user_feedback?.vote === "down" ? (
                              <ThumbDownIcon sx={{ fontSize: 14, color: "error.main" }} />
                            ) : (
                              <Typography variant="caption" color="text.disabled">{t("common.na")}</Typography>
                            )}
                          </TableCell>
                          <TableCell
                            align="right"
                            sx={{ fontSize: 13, py: 0.5 }}
                          >
                            {row.query_result_rows ?? t("common.na")}
                          </TableCell>
                          <TableCell
                            align="right"
                            sx={{
                              fontSize: 13,
                              py: 0.5,
                              fontFamily: "monospace",
                              whiteSpace: "nowrap",
                            }}
                          >
                            <bdi>
                              {formatTokens(row.usage_input_tokens)}{t("common.tokenSeparator")}
                              {formatTokens(row.usage_output_tokens)}
                            </bdi>
                          </TableCell>
                          <TableCell
                            align="right"
                            sx={{ fontSize: 13, py: 0.5 }}
                          >
                            {formatLatency(row.latency_ms)}
                          </TableCell>
                        </TableRow>
                        <TableRow>
                          <TableCell
                            colSpan={11}
                            sx={{
                              p: 0,
                              border: isExpanded ? undefined : "none",
                            }}
                          >
                            <Collapse in={isExpanded} unmountOnExit>
                              <ExpandedRow row={row} />
                            </Collapse>
                          </TableCell>
                        </TableRow>
                      </Fragment>
                    );
                  })}
                </TableBody>
              </Table>
            </TableContainer>
          </CardContent>
        </Card>
      )}

      {/* Pagination */}
      {totalPages > 1 && (
        <Stack
          direction="row"
          justifyContent="center"
          alignItems="center"
          spacing={1}
        >
          <IconButton
            size="small"
            disabled={(filters.page ?? 1) <= 1}
            onClick={() =>
              setFilters((f) => ({ ...f, page: (f.page ?? 1) - 1 }))
            }
          >
            <ChevronLeftIcon sx={{ fontSize: 20 }} />
          </IconButton>
          <Typography variant="caption" color="text.secondary">
            {t("agentLog.pageOf", { page: String(logQuery.data?.page ?? 1), total: String(totalPages) })}
          </Typography>
          <IconButton
            size="small"
            disabled={(filters.page ?? 1) >= totalPages}
            onClick={() =>
              setFilters((f) => ({ ...f, page: (f.page ?? 1) + 1 }))
            }
          >
            <ChevronRightIcon sx={{ fontSize: 20 }} />
          </IconButton>
        </Stack>
      )}
      </Box>
    </Box>
  );
}
