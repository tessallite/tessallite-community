import { useEffect, useMemo, useRef, useState } from "react";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  CircularProgress,
  Collapse,
  FormControlLabel,
  MenuItem,
  Radio,
  RadioGroup,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  type ProjectBundle,
  type ImportWarning,
  type ProjectImportPlan,
  type ProjectImportRequest,
  projectImportExportApi,
} from "../../../api/importExportApi";
import { useConnections, useProjects } from "../../../api/hooks";
import { useConfirm } from "../../Confirm";
import { useT } from "../../../i18n";
import { extractApiError } from "../../../utils/extractApiError";
import { acceptsConnection, projectConnectionStubs, readFileAsText } from "../helpers";
import ImportWarningAlerts from "../ImportWarningAlerts";

type Props = {
  onImported?: () => void;
};

export default function ProjectImportPanel({ onImported }: Props) {
  const t = useT();
  const qc = useQueryClient();
  const confirm = useConfirm();
  const selection = useRef(0);
  const revision = useRef(0);
  const [bundle, setBundle] = useState<ProjectBundle | null>(null);
  const [parseError, setParseError] = useState<string | null>(null);
  const [mode, setMode] = useState<"create" | "replace">("create");
  const [passphrase, setPassphrase] = useState("");
  const [projectSlug, setProjectSlug] = useState("");
  const [projectName, setProjectName] = useState("");
  const [modelSlugs, setModelSlugs] = useState<Record<string, string>>({});
  // G-020-02 / F-020-05: persona slug overrides. The rehydrator + API already
  // apply persona_slugs; the SPA never exposed the fields, so JDBC/XMLA
  // catalogues kept the old persona slugs on a clone (collision/leak).
  const [personaSlugs, setPersonaSlugs] = useState<Record<string, string>>({});
  const [connMapping, setConnMapping] = useState<Record<string, string>>({});
  const [overrideConns, setOverrideConns] = useState(false);
  const [showModelSlugs, setShowModelSlugs] = useState(false);
  const [showPersonaSlugs, setShowPersonaSlugs] = useState(false);
  const [acknowledgeGitReset, setAcknowledgeGitReset] = useState(false);
  const [importResult, setImportResult] = useState<{
    warnings: ImportWarning[];
    models_requiring_deploy: string[];
    post_import_actions: string[];
  } | null>(null);

  const bundleConns = useMemo(() => Array.isArray(bundle?.connections)
    ? bundle.connections.filter((row) => row && typeof row.id === "string" &&
        typeof row.display_name === "string" && typeof row.connection_type === "string")
    : [], [bundle]);
  const { data: allProjects } = useProjects();
  const targetProject = useMemo(() => {
    if (mode !== "replace" || !allProjects || !bundle) return null;
    const slug = projectSlug || bundle.project.slug;
    return allProjects.find((p) => p.slug === slug) ?? null;
  }, [mode, allProjects, bundle, projectSlug]);
  const { data: targetConnections } = useConnections(targetProject?.id ?? "");

  // The server's connection planner names each exported connection's role and
  // how it resolves in the destination, so the mappings the complete preview
  // needs can be chosen first. It needs no passphrase and returns no plan, so
  // it never enables confirmation.
  const [actions, setActions] = useState<ProjectImportPlan["connection_actions"]>([]);
  const [mappingError, setMappingError] = useState<string | null>(null);
  const targetSlug = targetProject?.slug;
  useEffect(() => {
    // A new file or destination never keeps a plan made for the previous one.
    invalidatePlan();
    setActions([]);
    setMappingError(null);
    if (!bundle?.connections?.length || !targetSlug) return;
    let active = true;
    projectImportExportApi.planImportConnections({
      bundle, mode: "replace", project_slug: targetSlug,
    }).then((response) => {
      if (active) setActions(response.connection_actions);
    }).catch((error: Error) => {
      if (active) setMappingError(error.message);
    });
    return () => { active = false; };
  }, [bundle, targetSlug]);

  const bundleStubs = useMemo(() => {
    if (mode === "replace") return projectConnectionStubs(actions);
    // Create mode has no destination connections to select.
    return bundleConns.map((c) => ({ ...c, role: "target" as const }));
  }, [actions, bundleConns, mode]);

  useEffect(() => {
    if (!bundle || mode !== "replace") {
      setConnMapping((prev) => (Object.keys(prev).length > 0 ? {} : prev));
      return;
    }
    if (!targetConnections) return;
    setConnMapping((prev) => {
      let changed = false;
      const next = { ...prev };
      for (const [exportId, targetId] of Object.entries(prev)) {
        const stub = bundleStubs.find((s) => s.id === exportId);
        const target = targetConnections.find((c) => c.id === targetId);
        if (
          !stub ||
          !target ||
          !acceptsConnection(stub, target.connection_type)
        ) {
          delete next[exportId];
          changed = true;
        }
      }
      if (changed) invalidatePlan();
      return changed ? next : prev;
    });
  }, [bundle, bundleStubs, mode, targetConnections]);

  const invalidConnMapping = useMemo(() => {
    for (const [exportId, targetId] of Object.entries(connMapping)) {
      const stub = bundleStubs.find((s) => s.id === exportId);
      if (!stub || !targetConnections) return true;
      const target = targetConnections.find((c) => c.id === targetId);
      if (!target || !acceptsConnection(stub, target.connection_type)) {
        return true;
      }
    }
    return false;
  }, [bundleStubs, connMapping, targetConnections]);

  const hasCreds = bundle?.credentials_included ?? false;
  const needsPassphrase = hasCreds && !passphrase;
  const listedSections = bundle?.included_sections;
  const sectionNames = Array.isArray(listedSections)
    ? listedSections.filter((section) => typeof section === "string").join(", ")
    : "";

  async function handleFile(e: React.ChangeEvent<HTMLInputElement>) {
    const f = e.target.files?.[0];
    if (!f) return;
    const current = ++selection.current;
    setBundle(null);
    setParseError(null);
    setConnMapping({});
    setOverrideConns(false);
    setPassphrase("");
    invalidatePlan();
    try {
      const text = await readFileAsText(f);
      if (current !== selection.current) return;
      const parsed = JSON.parse(text) as ProjectBundle;
      if (parsed.export_format !== "tessallite-project/v1") {
        throw new Error(t("importDialog.unrecognizedFormat", { format: parsed.export_format }));
      }
      setBundle(parsed);
      setParseError(null);
      setProjectSlug(parsed.project.slug);
      setProjectName(parsed.project.display_name);
      const slugMap: Record<string, string> = {};
      const personaMap: Record<string, string> = {};
      for (const m of parsed.models || []) {
        const slug = (m as Record<string, Record<string, string>>).model?.slug;
        if (slug) slugMap[slug] = slug;
        // Enumerate persona slugs across all models (persona_slugs is a flat
        // old->new map applied per-model by slug on the backend).
        const personas =
          (m as Record<string, Array<{ slug?: string }>>).personas || [];
        for (const p of personas) {
          if (p?.slug) personaMap[p.slug] = p.slug;
        }
      }
      setModelSlugs(slugMap);
      setPersonaSlugs(personaMap);
    } catch (err) {
      if (current !== selection.current) return;
      setBundle(null);
      setParseError(err instanceof Error ? err.message : String(err));
    }
  }

  function buildPreviewRequest(): ProjectImportRequest {
    if (!bundle) throw new Error("No bundle loaded");
    return {
      bundle,
      // The preview runs the import and rolls it back, so it decrypts the
      // credentials too and needs the passphrase.
      passphrase: hasCreds ? passphrase : null,
      mode,
      dry_run: true,
      project_slug: projectSlug || null,
      project_display_name: projectName || null,
      model_slugs: Object.keys(modelSlugs).length > 0 ? modelSlugs : null,
      persona_slugs:
        Object.keys(personaSlugs).length > 0 ? personaSlugs : null,
      connection_mapping:
        Object.keys(connMapping).length > 0 ? connMapping : null,
      override_connections: overrideConns,
      acknowledge_git_credential_reset: false,
    };
  }

  // Drop a stale plan whenever an input that changes the plan is edited, so the
  // user must re-preview before importing and never confirms against an old plan.
  function invalidatePlan() {
    revision.current++;
    previewMut.reset();
    setAcknowledgeGitReset(false);
  }

  const previewMut = useMutation({
    mutationFn: projectImportExportApi.importProject,
  });
  const plan = previewMut.data?.plan ?? null;

  const importMut = useMutation({
    mutationFn: projectImportExportApi.importProject,
    onSuccess: (resp) => {
      qc.invalidateQueries({ queryKey: ["projects"] });
      setImportResult({
        warnings: resp.warnings,
        models_requiring_deploy: resp.models_requiring_deploy,
        post_import_actions: resp.post_import_actions,
      });
      onImported?.();
    },
  });

  const canPreview =
    Boolean(bundle) &&
    !needsPassphrase &&
    !previewMut.isPending &&
    !importMut.isPending;
  const needsGitResetAcknowledgement = plan?.warnings.some(
    (warning) => warning.code === "project_import.git_credentials_reset",
  ) ?? false;
  // The plan must be shown before the actual import can be confirmed.
  const canSubmit =
    Boolean(bundle) &&
    !needsPassphrase &&
    !invalidConnMapping &&
    plan !== null &&
    (!needsGitResetAcknowledgement || acknowledgeGitReset) &&
    !importMut.isPending &&
    !previewMut.isPending;

  async function handleImport() {
    const request = previewMut.variables;
    if (!canSubmit || !request || request.bundle !== bundle) return;
    const confirmedRevision = revision.current;
    if (request.mode === "replace") {
      const ok = await confirm({
        title: t("importDialog.replaceProjectTitle"),
        message: t("importDialog.replaceProjectMessage"),
        confirmLabel: t("importDialog.replaceLabel"),
        destructive: true,
      });
      if (!ok) return;
    }
    if (revision.current !== confirmedRevision) return;
    importMut.mutate({
      ...request,
      dry_run: false,
      acknowledge_git_credential_reset: acknowledgeGitReset,
    });
  }

  if (importResult) {
    return (
      <Box>
        <Alert severity="success" sx={{ mb: 2 }}>
          {t("importDialog.projectImported")}
        </Alert>
        {importResult.models_requiring_deploy.length > 0 && (
          <Alert severity="info" sx={{ mb: 1 }}>
            {t("importDialog.modelsRequiringDeploy", {
              models: importResult.models_requiring_deploy.join(", "),
            })}
          </Alert>
        )}
        {importResult.post_import_actions.includes("refresh_aggregates") && (
          <Alert severity="info" sx={{ mb: 1 }}>
            {t("importDialog.aggregatesNeedRefresh")}
          </Alert>
        )}
        {importResult.post_import_actions.includes("refresh_pockets") && (
          <Alert severity="info" sx={{ mb: 1 }}>
            {t("importDialog.pocketsNeedRefresh")}
          </Alert>
        )}
        <ImportWarningAlerts warnings={importResult.warnings} t={t} />
      </Box>
    );
  }

  return (
    <Stack spacing={2}>
      <Typography variant="body2" color="text.secondary">
        {t("importDialog.projectDescription")}
      </Typography>
      <Button variant="outlined" component="label">
        {t("importDialog.chooseProjectFile")}
        <input
          type="file"
          accept="application/json,.json"
          hidden
          onChange={handleFile}
        />
      </Button>
      {parseError && <Alert severity="error">{parseError}</Alert>}

      {bundle && (
        <>
          <Typography variant="subtitle2">{t("importDialog.bundleSummary")}</Typography>
          <Typography variant="body2" color="text.secondary">
            {t("importDialog.bundleDetails", {
              name: bundle.project.display_name,
              slug: bundle.project.slug,
              models: String(bundle.models?.length ?? 0),
              sections: sectionNames || t("importDialog.none"),
              creds: hasCreds ? t("common.yes") : t("common.no"),
            })}
          </Typography>

          {hasCreds && (
            <TextField
              label={t("importDialog.passphraseLabel")}
              type="password"
              fullWidth
              value={passphrase}
              onChange={(e) => {
                setPassphrase(e.target.value);
                invalidatePlan();
              }}
              helperText={t("importDialog.passphraseHelp")}
            />
          )}

          <Typography variant="subtitle2">{t("importDialog.importMode")}</Typography>
          <RadioGroup
            value={mode}
            onChange={(e) => {
              setMode(e.target.value as "create" | "replace");
              invalidatePlan();
            }}
          >
            <FormControlLabel
              value="create"
              control={<Radio />}
              label={t("importDialog.createNewProject")}
            />
            <FormControlLabel
              value="replace"
              control={<Radio />}
              label={t("importDialog.replaceProject")}
            />
          </RadioGroup>

          <TextField
            label={t("importDialog.projectSlugLabel")}
            fullWidth
            value={projectSlug}
            onChange={(e) => {
              setProjectSlug(e.target.value);
              invalidatePlan();
            }}
            helperText={
              mode === "create"
                ? t("importDialog.projectSlugHelp.create")
                : t("importDialog.projectSlugHelp.replace")
            }
          />
          <TextField
            label={t("importDialog.projectDisplayName")}
            fullWidth
            value={projectName}
            onChange={(e) => {
              setProjectName(e.target.value);
              invalidatePlan();
            }}
          />

          <Button
            size="small"
            onClick={() => setShowModelSlugs(!showModelSlugs)}
          >
            {showModelSlugs ? t("importDialog.hideModelSlugs") : t("importDialog.showModelSlugs")}
          </Button>
          <Collapse in={showModelSlugs}>
            <Stack spacing={1}>
              {Object.keys(modelSlugs).map((origSlug) => (
                <TextField
                  key={origSlug}
                  label={t("importDialog.modelLabel", { slug: origSlug })}
                  size="small"
                  value={modelSlugs[origSlug]}
                  onChange={(e) => {
                    setModelSlugs((prev) => ({
                      ...prev,
                      [origSlug]: e.target.value,
                    }));
                    invalidatePlan();
                  }}
                />
              ))}
            </Stack>
          </Collapse>

          {Object.keys(personaSlugs).length > 0 && (
            <>
              <Button
                size="small"
                onClick={() => setShowPersonaSlugs(!showPersonaSlugs)}
              >
                {showPersonaSlugs
                  ? t("importDialog.hidePersonaSlugs")
                  : t("importDialog.showPersonaSlugs")}
              </Button>
              <Collapse in={showPersonaSlugs}>
                <Stack spacing={1}>
                  {Object.keys(personaSlugs).map((origSlug) => (
                    <TextField
                      key={origSlug}
                      label={t("importDialog.personaLabel", { slug: origSlug })}
                      size="small"
                      value={personaSlugs[origSlug]}
                      onChange={(e) => {
                        setPersonaSlugs((prev) => ({
                          ...prev,
                          [origSlug]: e.target.value,
                        }));
                        invalidatePlan();
                      }}
                    />
                  ))}
                </Stack>
              </Collapse>
            </>
          )}

          {mappingError && <Alert severity="error">{mappingError}</Alert>}
          {bundleStubs.length > 0 && (
            <>
              <Typography variant="subtitle2">{t("importDialog.connectionMapping")}</Typography>
              <Typography variant="body2" color="text.secondary">
                {hasCreds
                  ? t("importDialog.connMappingWithCreds")
                  : t("importDialog.connMappingNoCreds")}
              </Typography>
              {bundleStubs.map((stub) => {
                const offered = (mode === "replace" ? targetConnections ?? [] : []).filter((tc) =>
                  acceptsConnection(stub, tc.connection_type),
                );
                return (
                <Box
                  key={stub.id}
                  sx={{
                    display: "grid",
                    gridTemplateColumns: "1fr 1fr",
                    gap: 1,
                  }}
                >
                  <Typography variant="body2" sx={{ alignSelf: "center" }}>
                    {stub.display_name} ({stub.connection_type})
                  </Typography>
                  <TextField
                    select
                    size="small"
                    value={
                      connMapping[stub.id] || (hasCreds ? "__create_new__" : "")
                    }
                    onChange={(e) => {
                      const val = e.target.value;
                      if (val === "__create_new__") {
                        setConnMapping((prev) => {
                          const next = { ...prev };
                          delete next[stub.id];
                          return next;
                        });
                      } else {
                        setConnMapping((prev) => ({ ...prev, [stub.id]: val }));
                      }
                      invalidatePlan();
                    }}
                  >
                    {hasCreds && (
                      <MenuItem value="__create_new__">{t("importDialog.createNew")}</MenuItem>
                    )}
                    {offered.length === 0 && (
                      <MenuItem value="" disabled>
                        {mode === "replace"
                          ? t("importDialog.noConnInTarget")
                          : t("importDialog.connAvailableAfter")}
                      </MenuItem>
                    )}
                    {offered.map((tc) => (
                      <MenuItem key={tc.id} value={tc.id}>
                        {tc.display_name} ({tc.connection_type})
                      </MenuItem>
                    ))}
                  </TextField>
                </Box>
                );
              })}

              {hasCreds && (
                <FormControlLabel
                  control={
                    <Checkbox
                      checked={overrideConns}
                      onChange={(_, v) => {
                        setOverrideConns(v);
                        invalidatePlan();
                      }}
                    />
                  }
                  label={t("importDialog.overrideConns")}
                />
              )}
            </>
          )}

          {bundle.test_metadata && (
            <Alert severity="info">
              {t("importDialog.testMetadata", {
                count:
                  (bundle.test_metadata as Record<string, unknown[]>)
                    ?.expected_query_results?.length ?? 0,
              })}
            </Alert>
          )}

          {previewMut.isError && (
            <Alert severity="error">
              {extractApiError(previewMut.error, t("importDialog.previewError"))}
            </Alert>
          )}

          {plan && <ImportPlanPreview plan={plan} t={t} />}
          {needsGitResetAcknowledgement && (
            <FormControlLabel
              control={<Checkbox checked={acknowledgeGitReset} onChange={(_, value) => {
                revision.current++;
                setAcknowledgeGitReset(value);
              }} />}
              label={t("importDialog.acknowledgeGitReset")}
            />
          )}

          {importMut.isError && (
            <Alert severity="error">
              {extractApiError(importMut.error, t("importDialog.importError"))}
            </Alert>
          )}

          <Box display="flex" justifyContent="flex-end" gap={1} pt={1}>
            <Button
              variant="outlined"
              disabled={!canPreview}
              onClick={() => {
                invalidatePlan();
                const requested = revision.current;
                previewMut.mutate(buildPreviewRequest(), {
                  onSuccess: (response) => {
                    if (mode === "replace" && revision.current === requested) {
                      setActions(response.plan?.connection_actions ?? []);
                      setMappingError(null);
                    }
                  },
                });
              }}
            >
              {previewMut.isPending ? (
                <CircularProgress size={18} color="inherit" />
              ) : (
                t("importDialog.previewButton")
              )}
            </Button>
            <Button
              variant="contained"
              disabled={!canSubmit}
              onClick={handleImport}
            >
              {importMut.isPending ? (
                <CircularProgress size={18} color="inherit" />
              ) : (
                t("importDialog.importButton")
              )}
            </Button>
          </Box>
          {bundle && !plan && (
            <Typography variant="caption" color="text.secondary">
              {t("importDialog.previewRequired")}
            </Typography>
          )}
        </>
      )}
    </Stack>
  );
}

type PlanPreviewProps = {
  plan: ProjectImportPlan;
  t: ReturnType<typeof useT>;
};

/**
 * Bug-5269 / Bug-4263: render the dry-run plan so the user sees what an import
 * will create or replace — and, for a replace, the true cascade row volume
 * (aggregates, pockets, query/route logs) that the replace deletes — before
 * they confirm the actual import.
 */
function ImportPlanPreview({ plan, t }: PlanPreviewProps) {
  const isReplace = plan.will_replace_project;
  const cascade = plan.model_cascade_counts;
  const totals = cascade?.totals ?? {};
  const cascadeTotal = Object.values(totals).reduce(
    (sum, n) => sum + (n ?? 0),
    0,
  );

  const incomingEntries = Object.entries(plan.incoming_counts || {}).filter(
    ([, n]) => n > 0,
  );
  const deleteEntries = Object.entries(plan.delete_counts || {}).filter(
    ([, n]) => n > 0,
  );

  return (
    <Box
      sx={{
        border: 1,
        borderColor: "divider",
        borderRadius: 1,
        p: 2,
      }}
    >
      <Typography variant="subtitle2" gutterBottom>
        {t("importDialog.planTitle")}
      </Typography>

      <Alert severity={isReplace ? "warning" : "info"} sx={{ mb: 2 }}>
        {isReplace
          ? t("importDialog.planReplaceSummary", {
              slug: plan.target_project_slug,
            })
          : t("importDialog.planCreateSummary", {
              slug: plan.target_project_slug,
            })}
      </Alert>

      <Typography variant="body2" sx={{ fontWeight: 600 }}>
        {t("importDialog.planCreatesHeading")}
      </Typography>
      {incomingEntries.length === 0 ? (
        <Typography variant="body2" color="text.secondary">
          {t("importDialog.planNothing")}
        </Typography>
      ) : (
        <Stack component="ul" sx={{ pl: 3, my: 0.5 }} spacing={0}>
          {incomingEntries.map(([key, n]) => (
            <Typography component="li" variant="body2" key={key}>
              {t("importDialog.planCountLine", {
                entity: t(`importDialog.planEntity.${key}`, undefined, "common.other"),
                count: n,
              })}
            </Typography>
          ))}
        </Stack>
      )}

      {isReplace && (
        <>
          <Typography variant="body2" sx={{ fontWeight: 600, mt: 1.5 }}>
            {t("importDialog.planDeletesHeading")}
          </Typography>
          {deleteEntries.length === 0 ? (
            <Typography variant="body2" color="text.secondary">
              {t("importDialog.planNothing")}
            </Typography>
          ) : (
            <Stack component="ul" sx={{ pl: 3, my: 0.5 }} spacing={0}>
              {deleteEntries.map(([key, n]) => (
                <Typography component="li" variant="body2" key={key}>
                  {t("importDialog.planCountLine", {
                    entity: t(`importDialog.planEntity.${key}`, undefined, "common.other"),
                    count: n,
                  })}
                </Typography>
              ))}
            </Stack>
          )}

          <Typography variant="body2" sx={{ fontWeight: 600, mt: 1.5 }}>
            {t("importDialog.planCascadeHeading")}
          </Typography>
          {cascadeTotal === 0 ? (
            <Typography variant="body2" color="text.secondary">
              {t("importDialog.planNoCascade")}
            </Typography>
          ) : (
            <>
              <Typography variant="body2" color="text.secondary">
                {t("importDialog.planCascadeTotals", {
                  aggregates: t("importDialog.cascadeAggregates", { count: totals.aggregates ?? 0 }),
                  pockets: t("importDialog.cascadePockets", { count: totals.pockets ?? 0 }),
                  query_logs: t("importDialog.cascadeQueryLogs", { count: totals.query_logs ?? 0 }),
                  query_miss_logs: t("importDialog.cascadeMissLogs", { count: totals.query_miss_logs ?? 0 }),
                  route_logs: t("importDialog.cascadeRouteLogs", { count: totals.route_logs ?? 0 }),
                })}
              </Typography>
              <Stack component="ul" sx={{ pl: 3, my: 0.5 }} spacing={0}>
                {(cascade?.per_model ?? [])
                  .filter(
                    (m) =>
                      m.counts.aggregates +
                        m.counts.pockets +
                        m.counts.query_logs +
                        m.counts.query_miss_logs +
                        m.counts.route_logs >
                      0,
                  )
                  .map((m) => (
                    <Typography component="li" variant="body2" key={m.model_id}>
                      {t("importDialog.planCascadeModelLine", {
                        model: m.display_name || m.slug,
                        aggregates: t("importDialog.cascadeAggregates", { count: m.counts.aggregates }),
                        pockets: t("importDialog.cascadePockets", { count: m.counts.pockets }),
                        logs: t("importDialog.cascadeLogRows", {
                          count: m.counts.query_logs + m.counts.query_miss_logs + m.counts.route_logs,
                        }),
                      })}
                    </Typography>
                  ))}
              </Stack>
            </>
          )}
        </>
      )}

      {plan.connection_actions.length > 0 && (
        <>
          <Typography variant="body2" sx={{ fontWeight: 600, mt: 1.5 }}>
            {t("importDialog.planConnectionsHeading")}
          </Typography>
          <Stack component="ul" sx={{ pl: 3, my: 0.5 }} spacing={0}>
            {plan.connection_actions.map((ca) => (
              <Typography
                component="li"
                variant="body2"
                key={ca.export_connection_id}
              >
                {t("importDialog.planConnectionLine", {
                  name: ca.display_name || ca.export_connection_id,
                  action: t(`importDialog.planConnectionAction.${ca.action}`, undefined, "importDialog.planConnectionAction.unknown"),
                })}
              </Typography>
            ))}
          </Stack>
        </>
      )}

      <ImportWarningAlerts warnings={plan.warnings} t={t} />
    </Box>
  );
}
