import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  MenuItem,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  TextField,
  Typography,
} from "@mui/material";
import NavigateNextIcon from "@mui/icons-material/NavigateNext";
import NavigateBeforeIcon from "@mui/icons-material/NavigateBefore";
import { auditApi, securityAuditApi, type AuditEventFilters } from "../../api/client";
import type { AuditEvent } from "../../api/types";
import { useT } from "../../i18n";
import { formatDateTime } from "../../i18n/dates";

const PAGE_SIZE = 50;
const BYPASS_ACTION = "query.rls_bypass";
const AUDIT_VIEWS: Record<string, AuditEventFilters> = {
  "audit.filteredQueries": {},
  "audit.rowSecurityBypasses": { action: BYPASS_ACTION },
  "audit.rowPolicyChanges": { target_type: "row_security_rule" },
  "audit.personaChanges": { target_type: "persona" },
  "audit.dataTagChanges": { target_type: "data_tag" },
  "audit.modelAccessChanges": { action: "security.persona_access_policy_update" },
};

function SecurityEventRow({ event }: { event: AuditEvent }) {
  const t = useT();
  const detail = event.detail;
  const isBypass = event.action === BYPASS_ACTION;
  const changedFields = Array.isArray(detail?.changed_fields)
    ? detail.changed_fields.filter((field): field is string => typeof field === "string")
    : [];
  return (
    <TableRow>
      <TableCell sx={{ whiteSpace: "nowrap" }}>{formatDateTime(event.timestamp)}</TableCell>
      <TableCell>{event.actor_email ?? event.actor_id ?? t("common.na")}</TableCell>
      <TableCell>{event.target_name ?? event.target_id ?? t("common.na")}</TableCell>
      <TableCell>
        {isBypass ? t(detail?.inert === true ? "audit.bypassNoActiveRules" : "audit.bypassRecorded") : event.action}
        {isBypass && typeof detail?.persona_name === "string" && detail.persona_name && (
          <Typography variant="body2">{t("audit.bypassPersona", { name: detail.persona_name })}</Typography>
        )}
        {isBypass && typeof detail?.rule_count === "number" && detail.inert !== true && (
          <Typography variant="body2">{t("audit.rulesSkipped", { count: detail.rule_count })}</Typography>
        )}
        {isBypass && typeof detail?.query_fingerprint === "string" && detail.query_fingerprint && (
          <Typography variant="body2">{t("audit.queryFingerprint", { fingerprint: detail.query_fingerprint })}</Typography>
        )}
        {changedFields.length > 0 && (
          <Typography variant="body2">{t("audit.policyFieldsChanged", { fields: changedFields.join(", ") })}</Typography>
        )}
      </TableCell>
    </TableRow>
  );
}

export default function SecurityAuditPanel() {
  const t = useT();
  const [view, setView] = useState("audit.filteredQueries");
  const [modelIdFilter, setModelIdFilter] = useState("");
  const [page, setPage] = useState(0);
  const filteredQueries = view === "audit.filteredQueries";
  const pagination = { limit: PAGE_SIZE, offset: page * PAGE_SIZE };

  const queries = useQuery({
    queryKey: ["security-audit", modelIdFilter, page],
    queryFn: () => securityAuditApi.list({ ...pagination, model_id: modelIdFilter.trim() || undefined }),
    enabled: filteredQueries,
    refetchInterval: 60_000,
  });
  const events = useQuery({
    queryKey: ["security-audit-events", view, page],
    queryFn: () => auditApi.list({ ...AUDIT_VIEWS[view], ...pagination }),
    enabled: !filteredQueries,
    refetchInterval: 60_000,
  });
  const active = filteredQueries ? queries : events;
  const total = active.data?.total ?? 0;
  const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE));

  return (
    <Box>
      <Stack direction="row" spacing={2} mb={2} alignItems="center" flexWrap="wrap">
        <TextField
          select
          label={t("audit.activityType")}
          size="small"
          value={view}
          onChange={(e) => {
            setView(e.target.value);
            setPage(0);
          }}
          sx={{ minWidth: 230 }}
        >
          {Object.keys(AUDIT_VIEWS).map((option) => (
            <MenuItem key={option} value={option}>{t(option)}</MenuItem>
          ))}
        </TextField>
        {filteredQueries && (
          <TextField
            label={t("audit.filterByModelId")}
            size="small"
            value={modelIdFilter}
            onChange={(e) => {
              setModelIdFilter(e.target.value);
              setPage(0);
            }}
            sx={{ width: 320 }}
            placeholder={t("audit.uuidPlaceholder")}
          />
        )}
        {!active.isLoading && !active.isError && (
          <Typography variant="body2" color="text.secondary">
            {total} {t(filteredQueries ? "audit.queriesWithSecurityRules" : "audit.events")}
          </Typography>
        )}
      </Stack>

      {active.isLoading ? (
        <CircularProgress size={20} />
      ) : active.isError ? (
        <Alert
          severity="error"
          action={
            <Button color="inherit" size="small" onClick={() => void active.refetch()}>
              {t("auditLog.retry")}
            </Button>
          }
        >
          {t("audit.apiFailure")}
        </Alert>
      ) : !active.data?.items.length ? (
        <Typography variant="body2" color="text.secondary">
          {t(filteredQueries ? "audit.noQueriesWithRowSecurity" : "audit.noSecurityEvents")}
        </Typography>
      ) : filteredQueries ? (
        <Table size="small">
          <TableHead>
            <TableRow>
              <TableCell>{t("audit.tableTime")}</TableCell>
              <TableCell>{t("audit.tableUser")}</TableCell>
              <TableCell>{t("audit.tableProtocol")}</TableCell>
              <TableCell>{t("audit.tableRoute")}</TableCell>
              <TableCell>{t("audit.tableRulesApplied")}</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {queries.data?.items.map((row) => (
              <TableRow key={row.query_log_id}>
                <TableCell sx={{ whiteSpace: "nowrap" }}>
                  {formatDateTime(row.created_at)}
                </TableCell>
                <TableCell>{row.user_identity ?? t("common.na")}</TableCell>
                <TableCell>{row.protocol}</TableCell>
                <TableCell>{row.route_type}</TableCell>
                <TableCell>
                  <Stack direction="row" spacing={0.5} flexWrap="wrap">
                    {row.security_rules_applied.map((rule) => (
                      <Chip
                        key={rule.rule_id}
                        label={rule.rule_name}
                        size="small"
                        variant="outlined"
                        title={rule.predicate_sql}
                      />
                    ))}
                  </Stack>
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      ) : (
        <Table size="small">
          <TableHead>
            <TableRow>
              <TableCell>{t("audit.tableTime")}</TableCell>
              <TableCell>{t("audit.tableUser")}</TableCell>
              <TableCell>{t("auditLog.colTarget")}</TableCell>
              <TableCell>{t("auditLog.colAction")}</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {events.data?.items.map((event) => <SecurityEventRow key={event.id} event={event} />)}
          </TableBody>
        </Table>
      )}
      {!active.isLoading && !active.isError && (totalPages > 1 || page > 0) && (
        <Stack direction="row" justifyContent="flex-end" spacing={1} mt={1}>
          <Button
            size="small"
            startIcon={<NavigateBeforeIcon />}
            disabled={page === 0}
            onClick={() => setPage((p) => p - 1)}
          >
            {t("audit.prevButton")}
          </Button>
          <Typography variant="body2" alignSelf="center">
            {t("audit.pageFormat", { page: String(page + 1), total: String(totalPages) })}
          </Typography>
          <Button
            size="small"
            endIcon={<NavigateNextIcon />}
            disabled={page + 1 >= totalPages}
            onClick={() => setPage((p) => p + 1)}
          >
            {t("audit.nextButton")}
          </Button>
        </Stack>
      )}
    </Box>
  );
}
