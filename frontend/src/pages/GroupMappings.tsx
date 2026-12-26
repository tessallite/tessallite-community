import { useState } from "react";
import {
  Alert,
  Box,
  Button,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControl,
  IconButton,
  InputLabel,
  MenuItem,
  Paper,
  Select,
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
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import AddIcon from "@mui/icons-material/Add";
import ArrowBackIcon from "@mui/icons-material/ArrowBack";
import DeleteIcon from "@mui/icons-material/DeleteOutline";
import { groupMappingsApi } from "../api/client";
import { useProjects } from "../api/hooks";
import type { GroupMapping } from "../api/types";
import { useConfirm } from "../components/Confirm";
import HelpIconButton from "../components/HelpIconButton";
import { useT } from "../i18n";
import { extractApiError } from "../utils/extractApiError";

const COMMON_ROLES = ["admin", "viewer", "model_viewer"];
const PROJECT_ROLES = [...COMMON_ROLES, "modeler"];
const WORKSPACE_ROLES = [...COMMON_ROLES, "model_technical"];
// A workspace mapping to these roles gives its members an audience label
// only: project access comes from project mappings and grants.
const AUDIENCE_ONLY_WORKSPACE_ROLES = ["viewer", "model_viewer"];

function rolesForScope(projectId: string | null | undefined) {
  return projectId ? PROJECT_ROLES : WORKSPACE_ROLES;
}

export default function GroupMappings({ project }: { project?: { id: string; name: string } } = {}) {
  const t = useT();
  const qc = useQueryClient();
  const confirm = useConfirm();
  const [dialogOpen, setDialogOpen] = useState(false);
  const [groupName, setGroupName] = useState("");
  const [role, setRole] = useState<string>("viewer");
  const [selectedScope, setSelectedScope] = useState("");
  const projectScope = project?.id ?? selectedScope;
  const [error, setError] = useState<string | null>(null);
  const [rowError, setRowError] = useState<string | null>(null);
  const { data: projects, error: projectError } = useProjects();

  const { data: allMappings = [], isLoading, error: listError } = useQuery({
    queryKey: ["group-mappings"],
    queryFn: () => groupMappingsApi.list(),
  });
  const mappings = project ? allMappings.filter((mapping) => mapping.project_id === project.id) : allMappings;

  function roleLabel(value: string, projectId: string | null) {
    if (value === "admin") {
      return t(projectId ? "groupMappings.projectAdmin" : "groupMappings.tenantAdmin");
    }
    return t(`roles.${value}`);
  }

  // A workspace-wide mapping needs a confirmation when it grants tenant
  // administration or, for an audience role, grants no project access.
  function workspaceWarning(value: string, projectId: string | null) {
    if (projectId) return null;
    if (value === "admin") {
      return {
        title: t("groupMappings.tenantAdminConfirmTitle"),
        message: t("groupMappings.tenantAdminConfirmMessage"),
        confirmLabel: t("groupMappings.tenantAdminConfirmButton"),
      };
    }
    if (AUDIENCE_ONLY_WORKSPACE_ROLES.includes(value)) {
      return {
        title: t("groupMappings.audienceOnlyConfirmTitle"),
        message: t("groupMappings.audienceOnlyConfirmMessage", { role: roleLabel(value, null) }),
        confirmLabel: t("groupMappings.audienceOnlyConfirmButton"),
      };
    }
    return null;
  }

  function confirmWorkspaceMapping(value: string, projectId: string | null) {
    const warning = workspaceWarning(value, projectId);
    return warning === null || confirm(warning);
  }

  const createMut = useMutation({
    mutationFn: () =>
      groupMappingsApi.create({
        idp_group_name: groupName,
        role,
        project_id: projectScope || null,
      }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["group-mappings"] });
      setDialogOpen(false);
      setGroupName("");
      setRole("viewer");
      setSelectedScope("");
      setError(null);
    },
    onError: (err: unknown) => {
      setError(extractApiError(err, t("groupMappings.createFailed")));
    },
  });

  const deleteMut = useMutation({
    mutationFn: (id: string) => groupMappingsApi.delete(id),
    onMutate: () => setRowError(null),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["group-mappings"] }),
    onError: (err: unknown) =>
      setRowError(extractApiError(err, t("groupMappings.deleteFailed"))),
  });

  const updateMut = useMutation({
    mutationFn: ({ id, role }: { id: string; role: string }) =>
      groupMappingsApi.update(id, { role }),
    onMutate: () => setRowError(null),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["group-mappings"] }),
    onError: (err: unknown) =>
      setRowError(extractApiError(err, t("groupMappings.updateFailed"))),
  });

  return (
    <Box sx={{ p: project ? 0 : 3, maxWidth: 900, mx: "auto" }}>
      {!project && (
      <>
      <Box display="flex" alignItems="center" gap={1} mb={3}>
        <IconButton href="/admin" size="small">
          <ArrowBackIcon />
        </IconButton>
        <Typography variant="h5" fontWeight={700}>
          {t("groupMappings.title")}
        </Typography>
        <HelpIconButton href="/help/admin/group-mappings.html" />
      </Box>

      <Typography variant="body2" color="text.secondary" mb={3}>
        {t("groupMappings.description")}
      </Typography>
      </>
      )}

      <Box display="flex" justifyContent="flex-end" mb={2}>
        <Button
          startIcon={<AddIcon />}
          variant="contained"
          size="small"
          onClick={() => setDialogOpen(true)}
        >
          {t("groupMappings.addMapping")}
        </Button>
      </Box>

      {listError && <Alert severity="error">{extractApiError(listError, t("groupMappings.loadFailed"))}</Alert>}
      {projectError && <Alert severity="error">{extractApiError(projectError, t("groupMappings.projectsFailed"))}</Alert>}
      {rowError && <Alert severity="error" sx={{ mb: 2 }}>{rowError}</Alert>}
      <TableContainer component={Paper} variant="outlined">
        <Table size="small">
          <TableHead>
            <TableRow>
              <TableCell sx={{ fontWeight: 700 }}>{t("groupMappings.colIdpGroup")}</TableCell>
              <TableCell sx={{ fontWeight: 700 }}>{t("groupMappings.colRole")}</TableCell>
              <TableCell sx={{ fontWeight: 700 }}>{t("groupMappings.colProjectScope")}</TableCell>
              <TableCell width={80} />
            </TableRow>
          </TableHead>
          <TableBody>
            {isLoading && (
              <TableRow>
                <TableCell colSpan={4} align="center">
                  {t("common.loading")}
                </TableCell>
              </TableRow>
            )}
            {!listError && !isLoading && mappings.length === 0 && (
              <TableRow>
                <TableCell colSpan={4} align="center">
                  {t("groupMappings.noMappings")}
                </TableCell>
              </TableRow>
            )}
            {mappings.map((m: GroupMapping) => (
              <TableRow key={m.id}>
                <TableCell>{m.idp_group_name}</TableCell>
                <TableCell>
                  <FormControl size="small" sx={{ minWidth: 120 }}>
                    <Select inputProps={{ "aria-label": t("groupMappings.roleFor", { group: m.idp_group_name }) }}
                      value={m.role}
                      disabled={updateMut.isPending}
                      onChange={async (e) => {
                        const value = e.target.value;
                        const warning = workspaceWarning(value, m.project_id);
                        const approved = warning
                          ? await confirm(warning)
                          : await confirm({
                              title: t("groupMappings.changeRole"),
                              message: t("groupMappings.changeMessage", { group: m.idp_group_name, role: roleLabel(value, m.project_id) }),
                              confirmLabel: t("common.confirm"),
                            });
                        if (approved) {
                          updateMut.mutate({ id: m.id, role: value });
                        }
                      }}
                    >
                      {!rolesForScope(m.project_id).includes(m.role) && (
                        <MenuItem value={m.role} disabled>{roleLabel(m.role, m.project_id)}</MenuItem>
                      )}
                      {rolesForScope(m.project_id).map((r) => (
                        <MenuItem key={r} value={r}>
                          {roleLabel(r, m.project_id)}
                        </MenuItem>
                      ))}
                    </Select>
                  </FormControl>
                </TableCell>
                <TableCell>
                  {project?.name || (m.project_id
                    ? projects?.find((p) => p.id === m.project_id)?.display_name || t("groupMappings.unknownProject")
                    : t("groupMappings.tenantWide"))}
                </TableCell>
                <TableCell>
                  <Tooltip title={t("groupMappings.deleteMapping")}>
                    <IconButton
                      size="small"
                      onClick={async () => {
                        if (await confirm({
                          title: t("groupMappings.deleteMapping"),
                          message: t("groupMappings.deleteMessage", { group: m.idp_group_name }),
                          confirmLabel: t("groupMappings.deleteMapping"),
                        })) deleteMut.mutate(m.id);
                      }}
                    >
                      <DeleteIcon fontSize="small" />
                    </IconButton>
                  </Tooltip>
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </TableContainer>

      <Dialog
        open={dialogOpen}
        onClose={() => setDialogOpen(false)}
        maxWidth="xs"
        fullWidth
      >
        <DialogTitle>{t("groupMappings.addDialogTitle")}</DialogTitle>
        <DialogContent>
          {error && (
            <Alert severity="error" sx={{ mb: 2 }}>
              {error}
            </Alert>
          )}
          <TextField
            label={t("groupMappings.idpGroupLabel")}
            fullWidth
            margin="normal"
            value={groupName}
            onChange={(e) => setGroupName(e.target.value)}
            autoFocus
          />
          <FormControl fullWidth margin="normal">
            <InputLabel>{t("groupMappings.roleLabel")}</InputLabel>
            <Select inputProps={{ "aria-label": t("groupMappings.roleLabel") }}
              value={role}
              label={t("groupMappings.roleLabel")}
              onChange={(e) => setRole(e.target.value)}
            >
              {rolesForScope(projectScope).map((r) => (
                <MenuItem key={r} value={r}>
                  {roleLabel(r, projectScope)}
                </MenuItem>
              ))}
            </Select>
          </FormControl>
          {project ? (
            <TextField
              label={t("groupMappings.projectLabel")}
              value={project.name}
              fullWidth
              margin="normal"
              InputProps={{ readOnly: true }}
            />
          ) : <FormControl fullWidth margin="normal">
            <InputLabel>{t("groupMappings.projectLabel")}</InputLabel>
            <Select inputProps={{ "aria-label": t("groupMappings.projectLabel") }}
              value={projectScope}
              label={t("groupMappings.projectLabel")}
              onChange={(e) => {
                const scope = e.target.value;
                setSelectedScope(scope);
                if (!rolesForScope(scope).includes(role)) setRole("viewer");
              }}
            >
              <MenuItem value="">{t("groupMappings.tenantWide")}</MenuItem>
              {(projects ?? []).map((p) => (
                <MenuItem key={p.id} value={p.id}>
                  {p.display_name || p.slug}
                </MenuItem>
              ))}
            </Select>
          </FormControl>}
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setDialogOpen(false)}>{t("groupMappings.cancelButton")}</Button>
          <Button
            variant="contained"
            disabled={!groupName.trim() || createMut.isPending}
            onClick={async () => {
              if (await confirmWorkspaceMapping(role, projectScope)) createMut.mutate();
            }}
          >
            {t("groupMappings.addButton")}
          </Button>
        </DialogActions>
      </Dialog>
    </Box>
  );
}
