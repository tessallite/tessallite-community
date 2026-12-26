import { extractApiError } from "../utils/extractApiError";
import { useCallback, useEffect, useMemo, useState } from "react";
import {
  safeLocalGet,
  safeLocalGetJson,
  safeLocalSet,
} from "../utils/safeLocalStorage";
import { useNavigate } from "react-router-dom";
import { CancelledError, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useT } from "../i18n";
import { formatDate } from "../i18n/dates";
import {
  Alert,
  Box,
  Button,
  Card,
  CardActionArea,
  CardContent,
  Chip,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  Divider,
  FormControlLabel,
  IconButton,
  List,
  ListItem,
  ListItemButton,
  ListItemIcon,
  ListItemText,
  Paper,
  Switch,
  TextField,
  Tooltip,
  Typography,
  Drawer,
  Toolbar,
  useMediaQuery,
  useTheme,
} from "@mui/material";
import AddIcon from "@mui/icons-material/Add";
import BusinessIcon from "@mui/icons-material/Business";
import FolderIcon from "@mui/icons-material/Folder";
import FolderOpenIcon from "@mui/icons-material/FolderOpen";
import StorageIcon from "@mui/icons-material/Storage";
import DeleteIcon from "@mui/icons-material/Delete";
import SettingsIcon from "@mui/icons-material/Settings";
import EditIcon from "@mui/icons-material/Edit";
import MenuIcon from "@mui/icons-material/Menu";
import ChatIcon from "@mui/icons-material/Chat";
import AutoAwesomeIcon from "@mui/icons-material/AutoAwesome";
import ImportExportIcon from "@mui/icons-material/ImportExport";
import { hasNewerSavedVersion } from "../store/useModelEditorStore";
import StopCircleIcon from "@mui/icons-material/StopCircle";
import PublishOutlinedIcon from "@mui/icons-material/PublishOutlined";
import StarIcon from "@mui/icons-material/Star";
import StarBorderIcon from "@mui/icons-material/StarBorder";
import SearchIcon from "@mui/icons-material/Search";
import InputAdornment from "@mui/material/InputAdornment";
import { useConfirm } from "../components/Confirm";
import ProjectImportExportDialog from "../components/importExport/ProjectImportExportDialog";
import ModelImportExportDialog from "../components/importExport/ModelImportExportDialog";
import ProjectConfigDrawer from "../components/Settings/ProjectConfigDrawer";
import HelpIconButton from "../components/HelpIconButton";
import { canPerform } from "../auth/explorerPrivileges";
import { projectsApi, modelsApi, preferencesApi } from "../api/client";
import { agentApi } from "../api/agentApi";
import { useSessionGuard } from "../api/auth";
import {
  parseDeployRefusalError,
  versionsApi,
  type DeployRefusalDetail,
} from "../api/versionsApi";
import JoinPopulationBlockedNotice from "../components/Deploy/JoinPopulationBlockedNotice";
import { useFavouriteModels, useModels, useProjects, useTenantMe } from "../api/hooks";
import type { FavouriteModelsResponse, Model, Project } from "../api/types";

const DRAWER_WIDTH = 260;

export default function Explorer({ userId, initialProjectId, tourPanel }: {
  userId?: string;
  initialProjectId?: string | null;
  /** The welcome tour's tool to open on the model the user picks. */
  tourPanel?: string;
}) {
  const navigate = useNavigate();
  const qc = useQueryClient();
  const isCurrentSession = useSessionGuard();
  const confirm = useConfirm();
  const t = useT();
  const tourSearch = tourPanel ? `?panel=${encodeURIComponent(tourPanel)}` : "";
  const tenantSlug = safeLocalGet("tenant_id", "");
  const theme = useTheme();
  const isMobile = useMediaQuery(theme.breakpoints.down("md"));

  const [mobileOpen, setMobileOpen] = useState(false);
  const [selectedProjectId, setSelectedProjectId] = useState<string | null>(initialProjectId ?? null);

  const [newProjectOpen, setNewProjectOpen] = useState(false);
  const [newModelOpen, setNewModelOpen] = useState(false);
  const [projectImportExportOpen, setProjectImportExportOpen] = useState(false);
  const [modelImportExportOpen, setModelImportExportOpen] = useState(false);
  const [formSlug, setFormSlug] = useState("");
  const [formName, setFormName] = useState("");
  const [deployRefusal, setDeployRefusal] = useState<{
    modelId: string;
    projectId: string;
    detail: DeployRefusalDetail;
  } | null>(null);

  const [configProject, setConfigProject] = useState<Project | null>(null);

  const [renameOpen, setRenameOpen] = useState(false);
  const [renameType, setRenameType] = useState<"project" | "model" | null>(null);
  const [renameTargetId, setRenameTargetId] = useState<string>("");
  const [renameValue, setRenameValue] = useState("");

  const [projectFilter, setProjectFilter] = useState("");
  const [modelFilter, setModelFilter] = useState("");
  const pinKey = userId ? `pinned_projects:${tenantSlug}:${userId}` : null;
  const [pinnedProjects, setPinnedProjects] = useState<string[]>(
    () => {
      const ids = pinKey && safeLocalGetJson<unknown>(pinKey, []);
      return Array.isArray(ids) ? ids.filter((id) => typeof id === "string") : [];
    },
  );

  const togglePinProject = useCallback((id: string) => {
    setPinnedProjects((prev) => {
      const next = prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id];
      if (pinKey) safeLocalSet(pinKey, JSON.stringify(next));
      return next;
    });
  }, [pinKey]);

  const tenant = useTenantMe();
  const projects = useProjects();
  const selectedProject = projects.data?.find((p) => p.id === selectedProjectId)
    ?? projects.data?.[0] ?? null;
  const models = useModels(selectedProject?.id ?? "");
  useEffect(() => setModelFilter(""), [selectedProject?.id]);
  const agentConfigQuery = useQuery({
    queryKey: ["agent-config", selectedProject?.id],
    queryFn: () => agentApi.getConfig(selectedProject!.id),
    enabled: Boolean(selectedProject?.id),
  });

  // ── model favourites (Bug-8183) ──────────────────────────────────
  // Server-held, per user, so a pin follows the person rather than the
  // browser. Project pins stay local: there is no server-side preference
  // scope for a project, and inventing one is not this change.
  const favouriteModelsQuery = useFavouriteModels(selectedProject?.id ?? "");
  const pinnedModels = useMemo(
    () => favouriteModelsQuery.data?.model_ids ?? [],
    [favouriteModelsQuery.data],
  );

  const toggleFavouriteModel = useMutation({
    // Bug-7450: the desired state travels with the request, so the write is
    // idempotent (a retry or a second tab cannot flip it back).
    mutationFn: ({
      projectId,
      modelId,
      favourited,
    }: { projectId: string; modelId: string; favourited: boolean }) =>
      preferencesApi.toggleFavourite(projectId, modelId, {
        entity_type: "model",
        entity_id: modelId,
        favourited,
      }),
    // Flip the star on click rather than after the round trip; a favourite is
    // a low-stakes preference and waiting reads as an unresponsive control.
    onMutate: async ({ projectId, modelId, favourited }) => {
      const key = ["favourite-models", projectId];
      await qc.cancelQueries({ queryKey: key });
      if (!isCurrentSession()) throw new CancelledError();
      const previous = qc.getQueryData<FavouriteModelsResponse>(key);
      qc.setQueryData<FavouriteModelsResponse>(key, (current) => {
        const ids = (current?.model_ids ?? []).filter((x) => x !== modelId);
        return { model_ids: favourited ? [modelId, ...ids] : ids };
      });
      return { key, previous };
    },
    onError: (_err, _vars, context) => {
      if (!isCurrentSession()) return;
      // The write did not land, so put the star back where the server has it.
      if (context?.previous !== undefined) {
        qc.setQueryData(context.key, context.previous);
      }
    },
    onSettled: (_data, _err, vars) => {
      if (!isCurrentSession()) return;
      qc.invalidateQueries({ queryKey: ["favourite-models", vars.projectId] });
    },
  });

  const favouriteModelMutate = toggleFavouriteModel.mutate;

  const togglePinModel = useCallback((modelId: string) => {
    if (!selectedProject) return;
    favouriteModelMutate({
      projectId: selectedProject.id,
      modelId,
      favourited: !pinnedModels.includes(modelId),
    });
  }, [selectedProject, favouriteModelMutate, pinnedModels]);

  const sortedProjects = useMemo(() => {
    if (!projects.data) return [];
    const filtered = projectFilter
      ? projects.data.filter((p) =>
          p.display_name.toLowerCase().includes(projectFilter.toLowerCase()),
        )
      : projects.data;
    return [...filtered].sort((a, b) => {
      const ap = pinnedProjects.includes(a.id) ? 0 : 1;
      const bp = pinnedProjects.includes(b.id) ? 0 : 1;
      return ap - bp;
    });
  }, [projects.data, projectFilter, pinnedProjects]);

  const sortedModels = useMemo(() => {
    if (!models.data) return [];
    const term = modelFilter.trim().toLowerCase();
    return models.data.filter((model) =>
      !term || [model.display_name, model.slug].some((value) => value?.toLowerCase().includes(term)),
    ).sort((a, b) => {
      const ap = pinnedModels.includes(a.id) ? 0 : 1;
      const bp = pinnedModels.includes(b.id) ? 0 : 1;
      return ap - bp;
    });
  }, [models.data, pinnedModels, modelFilter]);

  // ── mutations ────────────────────────────────────────────────────

  const createProject = useMutation({
    mutationFn: () =>
      projectsApi.create({ slug: formSlug, display_name: formName || undefined }),
    onSuccess: (newProject: Project) => {
      if (!isCurrentSession()) return;
      qc.setQueryData<Project[]>(["projects"], (previous) => [
        ...(previous ?? []).filter((p) => p.id !== newProject.id),
        newProject,
      ]);
      qc.invalidateQueries({ queryKey: ["projects"] });
      setNewProjectOpen(false);
      setSelectedProjectId(newProject.id);
    },
  });

  const createModel = useMutation({
    mutationFn: (projectId: string) =>
      modelsApi.create(projectId, {
        slug: formSlug,
        display_name: formName || undefined,
      }),
    onSuccess: (model: Model, projectId) => {
      if (!isCurrentSession()) return;
      qc.invalidateQueries({ queryKey: ["models", projectId] });
      if (selectedProject?.id !== projectId) return;
      setNewModelOpen(false);
      handleModelClick(model);
    },
  });

  const toggleProjectActive = useMutation({
    mutationFn: (params: { projectId: string; enabled: boolean }) =>
      projectsApi.update(params.projectId, { is_active: params.enabled }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["projects"] });
    },
  });

  const updateProject = useMutation({
    mutationFn: (params: { projectId: string; display_name: string }) =>
      projectsApi.update(params.projectId, { display_name: params.display_name }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["projects"] });
      setRenameOpen(false);
    },
  });

  const [cleanupNotes, setCleanupNotes] = useState<string[]>([]);
  function reportCleanup(data?: { manual_cleanup?: string[]; cleanup_unconfirmed?: string[] }) {
    const notes: string[] = [];
    if (data?.manual_cleanup?.length) {
      notes.push(t("explorer.manualCleanup", { tables: data.manual_cleanup.join(", ") }));
    }
    if (data?.cleanup_unconfirmed?.length) {
      notes.push(t("explorer.pendingCleanup", { tables: data.cleanup_unconfirmed.join(", ") }));
    }
    if (notes.length) setCleanupNotes((previous) => [...previous, ...notes]);
  }

  const deleteProject = useMutation({
    mutationFn: async (projectId: string) => {
      return (await projectsApi.delete(projectId)).data;
    },
    onSuccess: (receipt, deletedProjectId) => {
      if (!isCurrentSession()) return;
      reportCleanup(receipt);
      qc.setQueryData<Project[]>(["projects"], (previous) =>
        previous?.filter((p) => p.id !== deletedProjectId),
      );
      qc.invalidateQueries({ queryKey: ["projects"] });
      if (selectedProject?.id === deletedProjectId) {
        setSelectedProjectId(null);
      }
    },
  });

  // A versionId publishes exactly the saved version the modeller confirmed.
  const deployModel = useMutation({
    mutationFn: ({ projectId, modelId, versionId }: { projectId: string; modelId: string; versionId?: string }) =>
      versionsApi.deploy(projectId, modelId, versionId),
    onSuccess: (_, { projectId }) => {
      if (!isCurrentSession()) return;
      setDeployRefusal(null);
      qc.invalidateQueries({ queryKey: ["models", projectId] });
    },
    onError: (error: unknown, { projectId, modelId }) => {
      if (!isCurrentSession()) return;
      qc.invalidateQueries({ queryKey: ["models", projectId] });
      const detail = parseDeployRefusalError(error);
      if (detail) setDeployRefusal({ projectId, modelId, detail });
    },
  });

  const undeployModel = useMutation({
    mutationFn: ({ projectId, modelId }: { projectId: string; modelId: string }) =>
      versionsApi.undeploy(projectId, modelId),
    onSuccess: (_, { projectId }) => {
      if (!isCurrentSession()) return;
      qc.invalidateQueries({ queryKey: ["models", projectId] });
    },
  });

  const updateModel = useMutation({
    mutationFn: (params: { projectId: string; modelId: string; display_name: string }) =>
      modelsApi.update(params.projectId, params.modelId, {
        display_name: params.display_name,
      }),
    onSuccess: (_, { projectId }) => {
      if (!isCurrentSession()) return;
      qc.invalidateQueries({ queryKey: ["models", projectId] });
      if (selectedProject?.id === projectId) setRenameOpen(false);
    },
  });

  const deleteModel = useMutation({
    mutationFn: async (modelId: string) => {
      const projectId = selectedProject!.id;
      return { projectId, receipt: (await modelsApi.delete(projectId, modelId)).data };
    },
    onSuccess: ({ projectId, receipt }) => {
      if (!isCurrentSession()) return;
      reportCleanup(receipt);
      qc.invalidateQueries({ queryKey: ["models", projectId] });
    },
  });

  // ── handlers ─────────────────────────────────────────────────────

  function openDialog(which: "project" | "model") {
    createModel.reset();
    createProject.reset();
    setFormSlug("");
    setFormName("");
    if (which === "project") setNewProjectOpen(true);
    else setNewModelOpen(true);
  }

  function handleModelClick(model: Model) {
    navigate(
      `/tenants/${tenantSlug}/projects/${selectedProject!.id}/models/${model.id}${tourSearch}`,
    );
  }

  async function handleDeleteProject(projectId: string, projectSlug: string) {
    const ok = await confirm({
      mode: "typed-name",
      title: t("explorer.deleteProjectConfirm"),
      message: t("explorer.deleteProjectMessage"),
      confirmText: projectSlug,
      confirmLabel: t("explorer.deleteProject"),
    });
    if (ok && isCurrentSession()) deleteProject.mutate(projectId);
  }

  async function handleDeleteModel(modelId: string, modelSlug: string) {
    const ok = await confirm({
      mode: "typed-name",
      title: t("explorer.deleteModelConfirm"),
      message: t("explorer.deleteModelMessage"),
      confirmText: modelSlug,
      confirmLabel: t("explorer.deleteModel"),
    });
    if (ok && isCurrentSession()) deleteModel.mutate(modelId);
  }

  async function handleDeployModel(m: Model, undeploy: boolean) {
    if (!selectedProject) return;
    const projectId = selectedProject.id;
    if (undeploy) {
      const ok = await confirm({
        mode: "typed-name",
        title: t("explorer.undeployConfirm"),
        message: t("explorer.undeployMessage"),
        confirmText: t("explorer.undeploy"),
        confirmLabel: t("explorer.undeploy"),
      });
      if (ok && isCurrentSession()) undeployModel.mutate({ projectId, modelId: m.id });
      return;
    }
    try {
      // Resolve the latest save before asking, so the deploy
      // publishes that version even if a newer one is saved meanwhile. A model
      // with no saved version is left to the service's own refusal.
      const savedNumber = m.last_saved_version_number;
      const selected = savedNumber == null
        ? null
        : await versionsApi.savedVersion(projectId, m.id, savedNumber);
      if (!isCurrentSession()) return;
      if (savedNumber != null && !selected) {
        qc.invalidateQueries({ queryKey: ["models", projectId] });
        await confirm({
          mode: "simple",
          title: t("explorer.cantDeployModel"),
          message: t("versions.deployVersionUnavailable", { n: String(savedNumber) }),
          confirmLabel: t("common.ok"),
        });
        return;
      }
      // Replacing what reports read now names the version; a first
      // publication names the model.
      const replacing = m.deployed_version_id && selected ? String(selected.version_number) : null;
      const publish = await confirm({
        mode: "simple",
        title: replacing ? t("versions.deployTitle") : t("explorer.publishTitle"),
        message: replacing
          ? t("versions.deployMessage", { n: replacing })
          : t("explorer.publishMessage", { name: m.display_name || m.slug }),
        confirmLabel: replacing ? t("versions.deployConfirm", { n: replacing }) : t("explorer.deploy"),
        destructive: false,
      });
      if (!publish || !isCurrentSession()) return;
      await deployModel.mutateAsync({ projectId, modelId: m.id, versionId: selected?.id });
    } catch (err) {
      if (parseDeployRefusalError(err)) return;
      // Bug-10502: never hand an object `detail` to the dialog as text.
      const msg = extractApiError(err, t("explorer.deployFailed"));
      await confirm({
        mode: "simple",
        title: t("explorer.cantDeployModel"),
        message: msg,
        confirmLabel: t("common.ok"),
      });
    }
  }

  function openRename(type: "project" | "model", id: string, name: string) {
    updateProject.reset();
    updateModel.reset();
    setRenameType(type);
    setRenameTargetId(id);
    setRenameValue(name);
    setRenameOpen(true);
  }

  // ── sidebar ──────────────────────────────────────────────────────

  const renameMutation = renameType === "project" ? updateProject : updateModel;
  const drawerContent = (
    <Box sx={{ display: "flex", flexDirection: "column", height: "100%" }}>
      <Toolbar />

      {/* Tenant card */}
      <Box px={2} pt={2} pb={1}>
        <Card
          elevation={0}
          sx={{
            bgcolor: theme.palette.grey[100],
            borderRadius: 1,
            border: `1px solid ${theme.palette.grey[200]}`,
          }}
        >
          <CardContent
            sx={{
              p: 1.5,
              "&:last-child": { pb: 1.5 },
              display: "flex",
              alignItems: "center",
              gap: 1.5,
            }}
          >
            <BusinessIcon color="primary" fontSize="small" />
            <Box>
              <Typography variant="body2" fontWeight={600}>
                {tenant.data?.display_name ?? tenantSlug}
              </Typography>
              <Typography variant="caption" color="text.secondary">
                {t("explorer.tenant")}
              </Typography>
            </Box>
          </CardContent>
        </Card>
      </Box>

      {/* Import / Export — workspace-level action, tenant admin only */}
      {canPerform("project.importExport") && (
        <Box px={2} pb={1}>
          <Button
            fullWidth
            size="small"
            startIcon={<ImportExportIcon sx={{ fontSize: 18 }} />}
            onClick={() => setProjectImportExportOpen(true)}
            sx={{
              justifyContent: "flex-start",
              textTransform: "none",
              fontWeight: 500,
              color: "text.secondary",
              borderRadius: 1,
              px: 1.5,
              "&:hover": { bgcolor: theme.palette.action.hover },
            }}
            aria-label={t("explorer.projectImportExport")}
          >
            {t("explorer.projectImportExport")}
          </Button>
        </Box>
      )}

      <Divider sx={{ mx: 2, mb: 1 }} />

      {/* Projects header */}
      <Box sx={{ display: "flex", alignItems: "center", px: 2, pb: 1 }}>
        <Typography
          variant="subtitle2"
          fontWeight={700}
          color="text.secondary"
          flexGrow={1}
        >
          {t("explorer.projects")}
        </Typography>
        {canPerform("project.create") && (
          <Tooltip title={t("explorer.createProject")}>
            <IconButton
              size="small"
              aria-label={t("explorer.createProject")}
              onClick={() => openDialog("project")}
              sx={{ color: "primary.main" }}
            >
              <AddIcon fontSize="small" />
            </IconButton>
          </Tooltip>
        )}
      </Box>

      {/* Project search */}
      <Box sx={{ px: 2, pb: 1 }}>
        <TextField
          size="small"
          fullWidth
          placeholder={t("explorer.filterProjects")}
          value={projectFilter}
          onChange={(e) => setProjectFilter(e.target.value)}
          InputProps={{
            startAdornment: (
              <InputAdornment position="start">
                <SearchIcon sx={{ fontSize: 18, color: "text.disabled" }} />
              </InputAdornment>
            ),
          }}
          sx={{
            "& .MuiOutlinedInput-root": { height: 32, fontSize: "0.8rem" },
          }}
        />
      </Box>

      {/* Project list */}
      <Box sx={{ flex: 1, overflow: "auto" }}>
        {projects.isLoading && (
          <Box p={2} textAlign="center">
            <CircularProgress size={20} />
          </Box>
        )}
        <List dense disablePadding>
          {sortedProjects.map((p) => {
            const active = selectedProject?.id === p.id;
            const isPinned = pinnedProjects.includes(p.id);
            return (
              <ListItem key={p.id} disablePadding>
                <ListItemButton
                  aria-pressed={active}
                  selected={active}
                  onClick={() => setSelectedProjectId(p.id)}
                  aria-label={t("explorer.selectProject") + " " + p.display_name}
                  sx={{ py: 1, minWidth: 0 }}
                >
                  <ListItemIcon sx={{ minWidth: 36 }}>
                    {active ? (
                      <FolderOpenIcon fontSize="small" sx={{ color: "primary.main" }} />
                    ) : (
                      <FolderIcon fontSize="small" color="action" />
                    )}
                  </ListItemIcon>
                  <ListItemText
                    primary={p.display_name}
                    secondary={p.slug}
                    primaryTypographyProps={{
                      fontWeight: active ? 600 : 400,
                      variant: "body2",
                    }}
                    secondaryTypographyProps={{ variant: "caption" }}
                  />
                </ListItemButton>
                <Box sx={{ display: "flex", gap: 0.25 }}>
                  <Tooltip title={isPinned ? t("common.unpin") : t("common.pin")}>
                    <IconButton
                      size="small"
                      disabled={!pinKey}
                      aria-label={`${isPinned ? t("common.unpin") : t("common.pin")} ${p.display_name}`}
                      onClick={(e) => {
                        e.stopPropagation();
                        togglePinProject(p.id);
                      }}
                    >
                      {isPinned ? (
                        <StarIcon sx={{ fontSize: 16, color: "warning.main" }} />
                      ) : (
                        <StarBorderIcon sx={{ fontSize: 16 }} />
                      )}
                    </IconButton>
                  </Tooltip>
                  {canPerform("project.rename", p.caller_can_author) && (
                    <Tooltip title={t("common.rename")}>
                      <IconButton
                        size="small"
                        aria-label={`${t("common.rename")} ${p.display_name}`}
                        onClick={(e) => {
                          e.stopPropagation();
                          openRename("project", p.id, p.display_name);
                        }}
                      >
                        <EditIcon sx={{ fontSize: 16 }} />
                      </IconButton>
                    </Tooltip>
                  )}
                  {canPerform("project.delete") && (
                    <Tooltip title={t("common.delete")}>
                      <IconButton
                        size="small"
                        aria-label={`${t("common.delete")} ${p.display_name}`}
                        onClick={(e) => {
                          e.stopPropagation();
                          handleDeleteProject(p.id, p.slug);
                        }}
                      >
                        <DeleteIcon sx={{ fontSize: 16 }} />
                      </IconButton>
                    </Tooltip>
                  )}
                </Box>
              </ListItem>
            );
          })}
        </List>
      </Box>
    </Box>
  );

  // ── main content ─────────────────────────────────────────────────

  return (
    <Box sx={{ display: "flex", height: "100vh", overflow: "hidden" }}>
      {isMobile && (
        <IconButton
          color="inherit"
          aria-label={t("explorer.openDrawer")}
          edge="start"
          onClick={() => setMobileOpen(true)}
          sx={{
            position: "fixed",
            top: 12,
            left: 16,
            zIndex: theme.zIndex.appBar + 2,
            color: "white",
          }}
        >
          <MenuIcon />
        </IconButton>
      )}

      <Box
        component="nav"
        sx={{ width: { md: DRAWER_WIDTH }, flexShrink: { md: 0 } }}
      >
        <Drawer
          variant={isMobile ? "temporary" : "permanent"}
          open={isMobile ? mobileOpen : true}
          onClose={() => setMobileOpen(false)}
          ModalProps={{ keepMounted: true }}
          sx={{
            "& .MuiDrawer-paper": {
              boxSizing: "border-box",
              width: DRAWER_WIDTH,
            },
          }}
        >
          {drawerContent}
        </Drawer>
      </Box>

      {/* The shell's <main> landmark already holds this page. */}
      <Box
        sx={{
          flexGrow: 1,
          p: 3,
          pt: 11,
          height: "100vh",
          overflow: "auto",
          bgcolor: "background.default",
        }}
      >
        {cleanupNotes.length > 0 && (
          <Alert severity="warning" onClose={() => setCleanupNotes([])}>
            {cleanupNotes.map((note, index) => <div key={index}>{note}</div>)}
          </Alert>
        )}
        {[deleteProject, toggleProjectActive, undeployModel, toggleFavouriteModel].map((action, index) =>
          action.isError && (
            <Alert key={index} severity="error" onClose={() => action.reset()}>
              {extractApiError(action.error, t("explorer.actionFailed"))}
            </Alert>
          ),
        )}
        {projects.isError && (
          <Alert
            severity="error"
            sx={{ mb: 2 }}
            action={
              <Button
                color="inherit"
                size="small"
                disabled={projects.isFetching}
                onClick={() => void projects.refetch()}
              >
                {t("common.retry")}
              </Button>
            }
          >
            {t("explorer.projectsLoadFailed")}
          </Alert>
        )}
        {!selectedProject && projects.isSuccess && (
          <Box
            display="flex"
            flexDirection="column"
            alignItems="center"
            justifyContent="center"
            gap={2}
            height="100%"
          >
            <Typography color="text.secondary" fontWeight={500}>
              {t(canPerform("project.create") ? "explorer.selectOrCreateProject" : "explorer.noProjects")}
            </Typography>
            {canPerform("project.create") && (
              <Button
                variant="contained"
                startIcon={<AddIcon />}
                onClick={() => openDialog("project")}
                aria-label={t("explorer.createProject")}
              >
                {t("explorer.createProject")}
              </Button>
            )}
          </Box>
        )}
        {selectedProject && (
          <Box maxWidth="lg" mx="auto">
            {deployRefusal?.projectId === selectedProject.id && (
              <JoinPopulationBlockedNotice
                detail={deployRefusal.detail}
                onClose={() => setDeployRefusal(null)}
                onOpenPanel={(panel) => {
                  const modelId = deployRefusal.modelId;
                  setDeployRefusal(null);
                  navigate(
                    `/tenants/${tenantSlug}/projects/${selectedProject.id}/models/${modelId}?panel=${panel}`,
                  );
                }}
              />
            )}
            {/* ── Project header ───────────────────────────────── */}
            <Box
              sx={{
                position: "sticky",
                top: -24,
                bgcolor: "background.default",
                zIndex: 10,
                pb: 2,
                pt: 1,
                mb: 3,
                borderBottom: 1,
                borderColor: "divider",
                display: "flex",
                alignItems: "center",
                gap: 2,
              }}
            >
              <Box flexGrow={1}>
                <Typography variant="h5" fontWeight={600} color="text.primary">
                  {selectedProject.display_name}
                </Typography>
                <Typography variant="caption" color="text.secondary">
                  {selectedProject.slug}
                </Typography>
              </Box>
              <HelpIconButton href="/help/getting-started/workspace-explorer.html" />

              {/* Enabled toggle — enabling/disabling a project is structural;
                  backend PATCH requires admin, UI gated to tenant admin. */}
              {canPerform("project.toggleActive") && (
                <FormControlLabel
                  control={
                    <Switch
                      size="small"
                      checked={selectedProject.is_active}
                      onChange={(e) =>
                        toggleProjectActive.mutate({
                          projectId: selectedProject.id,
                          enabled: e.target.checked,
                        })
                      }
                      disabled={toggleProjectActive.isPending}
                      sx={{
                        "& .MuiSwitch-switchBase.Mui-checked": {
                          color: "primary.main",
                        },
                        "& .MuiSwitch-switchBase.Mui-checked + .MuiSwitch-track": {
                          backgroundColor: "primary.main",
                        },
                      }}
                      inputProps={{ "aria-label": t("common.enabled") }}
                    />
                  }
                  label={
                    <Typography variant="body2" color="text.secondary">
                      {t("common.enabled")}
                    </Typography>
                  }
                  sx={{ mr: 1 }}
                />
              )}

              <Divider
                orientation="vertical"
                flexItem
                sx={{ mx: 0.5, my: 1 }}
              />

              {/* Add Model — icon button matching Add Project style */}
              {canPerform("model.add", selectedProject.caller_can_author) && (
                <Tooltip title={t("explorer.addModel")}>
                  <IconButton
                    onClick={() => openDialog("model")}
                    aria-label={t("explorer.addModel")}
                    sx={{ color: "primary.main" }}
                  >
                    <AddIcon />
                  </IconButton>
                </Tooltip>
              )}

              {canPerform("model.importExport", selectedProject.caller_can_author) && (
                <Tooltip title={t("explorer.modelImportExport")}>
                  <IconButton
                    onClick={() => setModelImportExportOpen(true)}
                    aria-label={t("explorer.modelImportExport")}
                    sx={{ color: "text.secondary" }}
                  >
                    <ImportExportIcon />
                  </IconButton>
                </Tooltip>
              )}

              {/* Project setup — opens the config drawer. Modellers reach the
                  agent-config group; admin-only sections (connections, LLM,
                  branding, access control, audit, webhooks, SSO) are gated
                  inside the drawer. Modeller+ may open it. */}
              {canPerform("project.configDrawer", selectedProject.caller_can_author) && (
                <Tooltip title={t("explorer.projectSettings")}>
                  <IconButton
                    onClick={() => setConfigProject(selectedProject)}
                    aria-label={t("explorer.projectSettings")}
                    sx={{ color: "text.secondary" }}
                  >
                    <SettingsIcon />
                  </IconButton>
                </Tooltip>
              )}
            </Box>

            {/* ── Models ─────────────────────────────────────── */}

                {/* Conversational Agent — feature card */}
                <Paper
                  elevation={0}
                  sx={{
                    mb: 3,
                    p: 3,
                    border: `1px solid ${theme.palette.grey[300]}`,
                    borderRadius: 1,
                    display: "flex",
                    alignItems: "center",
                    gap: 3,
                  }}
                >
                  <AutoAwesomeIcon
                    sx={{
                      fontSize: 32,
                      flexShrink: 0,
                      color: agentConfigQuery.data?.enabled ? "primary.main" : theme.palette.text.disabled,
                    }}
                  />
                  <Box sx={{ flex: 1 }}>
                    <Box display="flex" alignItems="center" gap={1} mb={0.5}>
                      <Typography variant="subtitle1" fontWeight={700}>
                        {t("explorer.conversationalAgent")}
                      </Typography>
                      <Chip
                        size="small"
                        label={agentConfigQuery.data?.enabled ? t("common.enabled") : t("common.disabled")}
                        color={agentConfigQuery.data?.enabled ? "success" : "default"}
                        variant={agentConfigQuery.data?.enabled ? "filled" : "outlined"}
                        sx={{ height: 22, fontSize: "0.7rem" }}
                      />
                    </Box>
                    <Typography variant="body2" color="text.secondary" mb={1.5}>
                      {t("explorer.agentDescription")}
                      {agentConfigQuery.data?.display_name
                        ? ` ${t("explorer.poweredBy", { name: agentConfigQuery.data.display_name })}`
                        : ""}
                    </Typography>
                    <Box display="flex" gap={1.5}>
                      <Button
                        variant="contained"
                        size="small"
                        disableElevation
                        disabled={!agentConfigQuery.data?.enabled || agentConfigQuery.isError}
                        startIcon={<ChatIcon />}
                        onClick={() =>
                          navigate(`/tenants/${tenantSlug}/projects/${selectedProject.id}/agent`)
                        }
                        sx={{
                          bgcolor: "primary.main",
                          "&:hover": { bgcolor: "primary.dark" },
                          textTransform: "none",
                          fontWeight: 600,
                        }}
                      >
                        {t("explorer.startConversation")}
                      </Button>
                      {agentConfigQuery.data?.enable_agent_log_screen && (
                        <Button
                          variant="outlined"
                          size="small"
                          onClick={() =>
                            navigate(`/tenants/${tenantSlug}/projects/${selectedProject.id}/agent-log`)
                          }
                          sx={{
                            textTransform: "none",
                            borderColor: theme.palette.grey[400],
                            color: "text.secondary",
                          }}
                        >
                          {t("explorer.chatHistory")}
                        </Button>
                      )}
                    </Box>
                  </Box>
                </Paper>

                {/* Model grid */}
            {models.isLoading && <CircularProgress size={24} />}

            {models.isError && (
              <Alert
                severity="error"
                sx={{ mb: 2 }}
                action={
                  <Button
                    color="inherit"
                    size="small"
                    disabled={models.isFetching}
                    onClick={() => void models.refetch()}
                  >
                    {t("common.retry")}
                  </Button>
                }
              >
                {t("explorer.modelsLoadFailed")}
              </Alert>
            )}

            {deleteModel.isError && (
              <Alert severity="error" sx={{ mb: 2 }}>
                {extractApiError(deleteModel.error, t("impact.deleteFailed"))}
              </Alert>
            )}

            {models.isSuccess && models.data.length > 0 && (
              <TextField type="search" size="small" label={t("explorer.searchModels")}
                value={modelFilter} onChange={(event) => setModelFilter(event.target.value)}
                sx={{ mb: 2 }} />
            )}
            {models.isSuccess && sortedModels.length === 0 && (
              <Paper
                elevation={0}
                sx={{
                  p: 6,
                  textAlign: "center",
                  bgcolor: theme.palette.grey[100],
                  border: `1px dashed ${theme.palette.grey[400]}`,
                  borderRadius: 2,
                }}
              >
                <StorageIcon
                  sx={{
                    fontSize: 48,
                    color: theme.palette.grey[400],
                    mb: 2,
                  }}
                />
                <Typography color="text.secondary" fontWeight={500}>
                  {models.data.length ? t("explorer.noMatches") : t("explorer.noModels")}
                </Typography>
              </Paper>
            )}

            <Box
              sx={{
                display: "grid",
                gridTemplateColumns: {
                  xs: "1fr",
                  sm: "repeat(2, 1fr)",
                  md: "repeat(3, 1fr)",
                },
                gap: 3,
              }}
            >
              {sortedModels.map((m) => {
                const isDeployed = Boolean(m.deployed_version_id);
                const isModelPinned = pinnedModels.includes(m.id);
                return (
                  <Card
                    key={m.id}
                    elevation={0}
                    sx={{
                      border: `1px solid ${theme.palette.grey[300]}`,
                      borderRadius: 1,
                      display: "flex",
                      flexDirection: "column",
                      height: "100%",
                    }}
                  >
                    <CardActionArea
                      onClick={() => handleModelClick(m)}
                      sx={{
                        flexGrow: 1,
                        p: 2,
                        display: "flex",
                        flexDirection: "column",
                        alignItems: "flex-start",
                        justifyContent: "flex-start",
                      }}
                      aria-label={t("explorer.openModel") + " " + m.display_name}
                    >
                      <Box
                        display="flex"
                        alignItems="flex-start"
                        width="100%"
                      >
                        <Box
                          display="flex"
                          alignItems="center"
                          gap={1.5}
                          flexGrow={1}
                        >
                          <StorageIcon
                            fontSize="medium"
                            sx={{ color: "primary.main" }}
                          />
                          <Box flexGrow={1}>
                            <Box display="flex" alignItems="center" gap={1}>
                              <Typography fontWeight={600} variant="body1">
                                {m.display_name}
                              </Typography>
                              <Chip
                                size="small"
                                label={isDeployed ? t("common.deployed") : t("common.draft")}
                                color={isDeployed ? "success" : "default"}
                                variant={isDeployed ? "filled" : "outlined"}
                                sx={{ height: 20, fontSize: "0.65rem" }}
                              />
                            </Box>
                            <Typography
                              variant="caption"
                              color="text.secondary"
                            >
                              {m.slug}
                              {m.last_deployed_at && (
                                <>
                                  {" "}
                                  {t("explorer.deployedStatus", {
                                    when: formatDate(m.last_deployed_at),
                                  })}
                                </>
                              )}
                            </Typography>
                          </Box>
                        </Box>
                      </Box>
                    </CardActionArea>

                    <Divider />

                    {/* Model footer — deploy toggle + hover-reveal rename/delete */}
                    <Box
                      px={1.5}
                      py={0.75}
                      display="flex"
                      alignItems="center"
                      bgcolor={theme.palette.grey[50]}
                    >
                      {/* Deploy / Undeploy — backend POST requires modeler */}
                      {canPerform("model.deploy", m.caller_can_author) && (
                        <>
                          {isDeployed && (
                            <Tooltip title={t("explorer.undeploy")}>
                              <IconButton
                                size="small"
                                disabled={deployModel.isPending || undeployModel.isPending}
                                onClick={(e) => {
                                  e.stopPropagation();
                                  void handleDeployModel(m, true);
                                }}
                                aria-label={`${t("explorer.undeploy")} ${m.display_name}`}
                                color="warning"
                              >
                                <StopCircleIcon sx={{ fontSize: 20 }} />
                              </IconButton>
                            </Tooltip>
                          )}
                          {(!isDeployed || hasNewerSavedVersion(m.last_saved_version_number, m.deployed_version_number)) && (
                            <Tooltip title={t("explorer.deploy")}>
                              <IconButton
                                size="small"
                                disabled={deployModel.isPending || undeployModel.isPending}
                                onClick={(e) => {
                                  e.stopPropagation();
                                  void handleDeployModel(m, false);
                                }}
                                aria-label={`${t("explorer.deploy")} ${m.display_name}`}
                              >
                                <PublishOutlinedIcon sx={{ fontSize: 20 }} />
                              </IconButton>
                            </Tooltip>
                          )}
                        </>
                      )}

                      <Box flexGrow={1} />

                      <Box
                        sx={{
                          display: "flex",
                          gap: 0.25,
                        }}
                      >
                        <Tooltip title={isModelPinned ? t("common.unpin") : t("common.pin")}>
                          <IconButton
                            size="small"
                            onClick={(e) => {
                              e.stopPropagation();
                              togglePinModel(m.id);
                            }}
                            aria-label={`${isModelPinned ? t("common.unpin") : t("common.pin")} ${m.display_name}`}
                          >
                            {isModelPinned ? (
                              <StarIcon sx={{ fontSize: 16, color: "warning.main" }} />
                            ) : (
                              <StarBorderIcon sx={{ fontSize: 16 }} />
                            )}
                          </IconButton>
                        </Tooltip>
                        {canPerform("model.rename", m.caller_can_author) && (
                          <Tooltip title={t("common.rename")}>
                            <IconButton
                              size="small"
                              onClick={(e) => {
                                e.stopPropagation();
                                openRename("model", m.id, m.display_name);
                              }}
                              aria-label={`${t("common.rename")} ${m.display_name}`}
                            >
                              <EditIcon sx={{ fontSize: 16 }} />
                            </IconButton>
                          </Tooltip>
                        )}
                        {canPerform("model.delete", m.caller_can_author) && (
                          <Tooltip title={t("common.delete")}>
                            <IconButton
                              size="small"
                              onClick={(e) => {
                                e.stopPropagation();
                                handleDeleteModel(m.id, m.slug);
                              }}
                              aria-label={`${t("common.delete")} ${m.display_name}`}
                            >
                              <DeleteIcon sx={{ fontSize: 16 }} />
                            </IconButton>
                          </Tooltip>
                        )}
                      </Box>
                    </Box>
                  </Card>
                );
              })}
            </Box>

          </Box>
        )}
      </Box>

      {/* ── Dialogs ──────────────────────────────────────────── */}

      {/* Rename */}
      <Dialog
        open={renameOpen}
        onClose={() => setRenameOpen(false)}
        maxWidth="xs"
        fullWidth
      >
        <DialogTitle>
          {renameType === "project" ? t("explorer.renameProject") : t("explorer.renameModel")}
        </DialogTitle>
        <DialogContent>
          <TextField
            label={t("common.displayName")}
            fullWidth
            margin="normal"
            error={renameMutation.isError}
            helperText={renameMutation.isError && extractApiError(renameMutation.error, t("explorer.actionFailed"))}
            value={renameValue}
            onChange={(e) => setRenameValue(e.target.value)}
            autoFocus
            inputProps={{ "aria-label": t("common.displayName") }}
          />
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setRenameOpen(false)}>{t("common.cancel")}</Button>
          <Button
            variant="contained"
            onClick={() => {
              if (renameType === "project") {
                updateProject.mutate({
                  projectId: renameTargetId,
                  display_name: renameValue,
                });
              } else if (selectedProject) {
                updateModel.mutate({
                  projectId: selectedProject.id,
                  modelId: renameTargetId,
                  display_name: renameValue,
                });
              }
            }}
            disabled={
              !renameValue ||
              updateProject.isPending ||
              updateModel.isPending
            }
            sx={{ bgcolor: "primary.main", "&:hover": { bgcolor: "primary.dark" } }}
          >
            {updateProject.isPending || updateModel.isPending ? (
              <CircularProgress size={18} color="inherit" />
            ) : (
              t("common.save")
            )}
          </Button>
        </DialogActions>
      </Dialog>

      {/* Create Project */}
      <Dialog
        open={newProjectOpen}
        onClose={() => setNewProjectOpen(false)}
        maxWidth="xs"
        fullWidth
      >
        <DialogTitle>{t("explorer.newProject")}</DialogTitle>
        <DialogContent>
          <TextField
            label={t("common.slugHelp")}
            fullWidth
            margin="normal"
            value={formSlug}
            onChange={(e) => setFormSlug(e.target.value)}
            autoFocus
            inputProps={{ "aria-label": t("common.slug") }}
          />
          <TextField
            label={t("common.displayName")}
            fullWidth
            margin="normal"
            value={formName}
            onChange={(e) => setFormName(e.target.value)}
            helperText={t("common.optionalDefaultsToSlug")}
            inputProps={{ "aria-label": t("common.displayName") }}
          />
          {createProject.isError && (
            <Alert severity="error" sx={{ mt: 1 }}>
              {extractApiError(createProject.error, t("explorer.failedToCreateProject"))}
            </Alert>
          )}
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setNewProjectOpen(false)}>{t("common.cancel")}</Button>
          <Button
            variant="contained"
            onClick={() => createProject.mutate()}
            disabled={!formSlug || createProject.isPending}
            sx={{ bgcolor: "primary.main", "&:hover": { bgcolor: "primary.dark" } }}
          >
            {createProject.isPending ? (
              <CircularProgress size={18} color="inherit" />
            ) : (
              t("common.create")
            )}
          </Button>
        </DialogActions>
      </Dialog>

      {/* Create Model */}
      <Dialog
        open={newModelOpen}
        onClose={() => setNewModelOpen(false)}
        maxWidth="xs"
        fullWidth
      >
        <DialogTitle>{t("explorer.newModel")}</DialogTitle>
        <DialogContent>
          <Typography variant="body2" color="text.secondary" mb={1}>
            {t("explorer.creatingModelInProject")} {selectedProject?.display_name}
          </Typography>
          <TextField
            label={t("common.slugHelp")}
            fullWidth
            margin="normal"
            value={formSlug}
            onChange={(e) => setFormSlug(e.target.value)}
            autoFocus
            inputProps={{ "aria-label": t("common.slug") }}
          />
          <TextField
            label={t("common.displayName")}
            fullWidth
            margin="normal"
            value={formName}
            onChange={(e) => setFormName(e.target.value)}
            helperText={t("common.optionalDefaultsToSlug")}
            inputProps={{ "aria-label": t("common.displayName") }}
          />
          {createModel.isError && (
            <Alert severity="error" sx={{ mt: 1 }}>
              {extractApiError(createModel.error, t("explorer.failedToCreateModel"))}
            </Alert>
          )}
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setNewModelOpen(false)}>{t("common.cancel")}</Button>
          <Button
            variant="contained"
            onClick={() => selectedProject && createModel.mutate(selectedProject.id)}
            disabled={!formSlug || createModel.isPending}
            sx={{ bgcolor: "primary.main", "&:hover": { bgcolor: "primary.dark" } }}
          >
            {createModel.isPending ? (
              <CircularProgress size={18} color="inherit" />
            ) : (
              t("common.create")
            )}
          </Button>
        </DialogActions>
      </Dialog>

      {/* Project Config Drawer */}
      <ProjectConfigDrawer
        project={configProject}
        open={configProject !== null}
        onClose={() => {
          setConfigProject(null);
          if (selectedProject?.id) {
            qc.invalidateQueries({ queryKey: ["agent-config", selectedProject.id] });
          }
        }}
      />

      {/* Project Import/Export — tenant level */}
      <ProjectImportExportDialog
        open={projectImportExportOpen}
        onClose={() => setProjectImportExportOpen(false)}
        onProjectImported={() => qc.invalidateQueries({ queryKey: ["projects"] })}
      />

      {/* Model Import/Export — project level */}
      {selectedProject && (
        <ModelImportExportDialog
          open={modelImportExportOpen}
          onClose={() => setModelImportExportOpen(false)}
          projectId={selectedProject.id}
          projectSlug={selectedProject.slug}
          onModelImported={(modelId) =>
            navigate(
              `/tenants/${tenantSlug}/projects/${selectedProject.id}/models/${modelId}${tourSearch}`,
            )
          }
        />
      )}
    </Box>
  );
}
