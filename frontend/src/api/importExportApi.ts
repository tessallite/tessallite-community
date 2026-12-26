import api from "./client";

export type ConnectionStub = {
  id: string;
  role: "source" | "target";
  display_name: string | null;
  connection_type: string | null;
};

export type ExportBundle = {
  schema_version: number;
  export_format: string;
  exported_at: string;
  exported_from: Record<string, string>;
  model_display_name: string;
  model_slug: string;
  snapshot: Record<string, unknown>;
};

export type ExportPreviewResponse = {
  bundle: ExportBundle;
  connections_required: ConnectionStub[];
};

export function downloadModelBundle({ bundle, connections_required }: ExportPreviewResponse) {
  const file = new Blob([JSON.stringify({ ...bundle, connections_required }, null, 2)], {
    type: "application/json",
  });
  const url = URL.createObjectURL(file);
  const link = document.createElement("a");
  link.href = url;
  link.download = `${bundle.model_slug || "model"}.tessallite.json`;
  try {
    link.click();
  } finally {
    URL.revokeObjectURL(url);
  }
}

export type ImportRequest = {
  bundle: ExportBundle;
  target_project_id: string;
  target_slug?: string | null;
  target_display_name?: string | null;
  connection_mapping: Record<string, string>;
  connections_required?: ConnectionStub[];
  deploy_immediately?: boolean;
};

export type ImportResponse = {
  model_id: string;
  slug: string;
  display_name: string;
  deployed_version_id: string | null;
  /** Aggregates of the bundle that were not created, each with the reason. */
  warnings?: ImportWarning[];
};

const modelBase = (projectId: string, modelId: string) =>
  `/api/v1/projects/${encodeURIComponent(projectId)}/models/${encodeURIComponent(modelId)}`;

const projectBase = (projectId: string) =>
  `/api/v1/projects/${encodeURIComponent(projectId)}/models`;

export const importExportApi = {
  exportModel: (projectId: string, modelId: string) =>
    api
      .get<ExportPreviewResponse>(`${modelBase(projectId, modelId)}/snapshot-export`)
      .then((r) => r.data),
  importModel: (projectId: string, body: ImportRequest) =>
    api
      .post<ImportResponse>(`${projectBase(projectId)}/snapshot-import`, body)
      .then((r) => r.data),
};

export type LookMLExportResult = {
  blob: Blob;
  // F-020-04: number of measures the emitter SKIPPED (calculated / variant
  // measures Looker cannot represent). The server reports it in the
  // X-Tessallite-LookML-Warnings response header; the panel surfaces it so the
  // download is not silently partial.
  warningCount: number;
};

export const lookmlExportApi = {
  exportModel: (
    projectId: string,
    modelId: string,
    connection: string,
  ): Promise<LookMLExportResult> =>
    api
      .post(
        `${modelBase(projectId, modelId)}/export/lookml`,
        { connection },
        { responseType: "blob" },
      )
      .then((r) => ({
        blob: r.data as Blob,
        warningCount: Number(r.headers?.["x-tessallite-lookml-warnings"] ?? 0) || 0,
      })),
};

// --- Project-level import/export ---

export type ProjectExportRequest = {
  include_credentials: boolean;
  passphrase?: string | null;
  sections: string[];
};

export type ProjectBundle = {
  schema_version: number;
  export_format: string;
  exported_at: string;
  exported_from: Record<string, string>;
  credentials_included: boolean;
  credentials_envelope: Record<string, unknown> | null;
  included_sections: string[];
  project: {
    slug: string;
    display_name: string;
    is_active: boolean;
  };
  connections?: Array<{
    id: string;
    display_name: string;
    connection_type: string;
    config: Record<string, unknown>;
    credentials?: string;
  }>;
  llm_configs?: Array<Record<string, unknown>>;
  agent_config?: Record<string, unknown> | null;
  cross_model_recipes?: Array<Record<string, unknown>>;
  project_settings?: Array<{ key: string; value: unknown }>;
  access_bindings?: Array<{
    user_identity: string;
    role: string;
    model_slug: string | null;
  }>;
  models: Array<Record<string, unknown>>;
  test_metadata?: Record<string, unknown> | null;
};

export type ProjectImportRequest = {
  bundle: ProjectBundle;
  passphrase?: string | null;
  mode: "create" | "replace";
  dry_run?: boolean;
  project_slug?: string | null;
  project_display_name?: string | null;
  model_slugs?: Record<string, string> | null;
  persona_slugs?: Record<string, string> | null;
  connection_mapping?: Record<string, string> | null;
  override_connections?: boolean;
  acknowledge_git_credential_reset?: boolean;
};

export type ImportWarning = {
  code: string;
  severity: "info" | "warning" | "error";
  source: string;
  element: string | null;
  action: string;
  params: Record<string, unknown>;
  detail: string;
};

export type ProjectImportConnectionAction = {
  export_connection_id: string;
  is_source: boolean;
  display_name: string | null;
  connection_type: string | null;
  action: string;
  target_connection_id: string | null;
};

export type ProjectImportConnectionPlanRequest = {
  bundle: ProjectBundle;
  mode: "create" | "replace";
  project_slug?: string | null;
};

export type ProjectImportConnectionPlanResponse = {
  connection_actions: ProjectImportConnectionAction[];
};

export type ProjectImportModelCascadeCounts = {
  aggregates: number;
  pockets: number;
  query_logs: number;
  query_miss_logs: number;
  route_logs: number;
};

export type ProjectImportModelCascade = {
  model_id: string;
  slug: string;
  display_name: string;
  counts: ProjectImportModelCascadeCounts;
};

export type ProjectImportCascadeCounts = {
  per_model: ProjectImportModelCascade[];
  totals: Partial<ProjectImportModelCascadeCounts>;
};

export type ProjectImportPlan = {
  mode: string;
  target_project_id: string | null;
  target_project_slug: string;
  target_project_display_name: string;
  target_project_exists: boolean;
  will_create_project: boolean;
  will_replace_project: boolean;
  delete_counts: Record<string, number>;
  model_cascade_counts: ProjectImportCascadeCounts;
  incoming_counts: Record<string, number>;
  connection_actions: ProjectImportConnectionAction[];
  model_slugs: string[];
  post_import_actions: string[];
  warnings: ImportWarning[];
};

export type ProjectImportResponse = {
  project_id: string | null;
  project_slug: string;
  id_map: Record<string, Record<string, string>>;
  models_imported: number;
  models_requiring_deploy: string[];
  post_import_actions: string[];
  warnings: ImportWarning[];
  dry_run?: boolean;
  plan?: ProjectImportPlan | null;
};

export const projectImportExportApi = {
  exportProject: (projectId: string, body: ProjectExportRequest) =>
    api
      .post<ProjectBundle>(
        `/api/v1/projects/${encodeURIComponent(projectId)}/export`,
        body,
      )
      .then((r) => r.data),
  importProject: (body: ProjectImportRequest) =>
    api
      .post<ProjectImportResponse>("/api/v1/projects/import", body)
      .then((r) => r.data),
  planImportConnections: (body: ProjectImportConnectionPlanRequest) =>
    api
      .post<ProjectImportConnectionPlanResponse>(
        "/api/v1/projects/import/connection-plan",
        body,
      )
      .then((r) => r.data),
};

// --- YAML export/import ---

export type YamlImportResponse = {
  models_parsed: number;
  models_created: number;
  warnings: ImportWarning[];
  model_names: string[];
};

export type DbtImportResponse = {
  models_parsed: number;
  models_created: number;
  model_names: string[];
  warnings: ImportWarning[];
  bundle: Record<string, unknown>;
};

export type CubeImportResponse = {
  models_parsed: number;
  models_created: number;
  model_names: string[];
  warnings: ImportWarning[];
  bundle: Record<string, unknown>;
};

export type AtScaleImportResponse = {
  models_parsed: number;
  models_created: number;
  model_names: string[];
  warnings: ImportWarning[];
  bundle: Record<string, unknown>;
};

export type CatalogType = "datahub" | "openmetadata" | "alation";

export type CatalogImportRequest = {
  catalog_type: CatalogType;
  api_url: string;
  api_token: string;
  dataset_filter?: string;
  model_name?: string;
};

export type CatalogImportResponse = {
  models_created: number;
  model_names: string[];
  tables_imported: number;
  dimensions_imported: number;
  measures_imported: number;
  warnings: ImportWarning[];
};

// F-020-03: dry_run is a query flag on these endpoints. When true the loss /
// warning report is returned WITHOUT persisting (models_created=0), so the
// migration engineer can review what will not transfer before committing.
/** Lane 9 import parameters: target model name (single-model files) and an
 *  existing project connection to bind instead of a new placeholder. */
export type ImportParameters = { model_name?: string; connection_id?: string };

function importPath(
  projectId: string,
  format: string,
  dryRun: boolean,
  params: ImportParameters = {},
): string {
  const base = `/api/v1/projects/${encodeURIComponent(projectId)}/import/${format}`;
  const query = new URLSearchParams();
  if (dryRun) query.set("dry_run", "true");
  if (params.model_name?.trim()) query.set("model_name", params.model_name.trim());
  if (params.connection_id) query.set("connection_id", params.connection_id);
  const qs = query.toString();
  return qs ? `${base}?${qs}` : base;
}

export const dbtImportApi = {
  importDbt: (projectId: string, file: File, dryRun = false, params: ImportParameters = {}) => {
    const form = new FormData();
    form.append("file", file);
    return api
      .post<DbtImportResponse>(importPath(projectId, "dbt", dryRun, params), form, {
        headers: { "Content-Type": "multipart/form-data" },
      })
      .then((r) => r.data);
  },
};

export const cubeImportApi = {
  importCube: (projectId: string, file: File, dryRun = false, params: ImportParameters = {}) => {
    const form = new FormData();
    form.append("file", file);
    return api
      .post<CubeImportResponse>(importPath(projectId, "cube", dryRun, params), form, {
        headers: { "Content-Type": "multipart/form-data" },
      })
      .then((r) => r.data);
  },
};

export const atscaleImportApi = {
  importAtScale: (projectId: string, file: File, dryRun = false, params: ImportParameters = {}) => {
    const form = new FormData();
    form.append("file", file);
    return api
      .post<AtScaleImportResponse>(importPath(projectId, "atscale", dryRun, params), form, {
        headers: { "Content-Type": "multipart/form-data" },
      })
      .then((r) => r.data);
  },
};

export const catalogImportApi = {
  importCatalog: (projectId: string, body: CatalogImportRequest) =>
    api
      .post<CatalogImportResponse>(
        `/api/v1/projects/${encodeURIComponent(projectId)}/import/catalog`,
        body,
      )
      .then((r) => r.data),
};

export const yamlExportApi = {
  exportProject: (projectId: string) =>
    api
      .post(
        `/api/v1/projects/${encodeURIComponent(projectId)}/export/yaml`,
        {},
        { responseType: "blob" },
      )
      .then((r) => ({
        blob: r.data as Blob,
        failedModels: Number(r.headers?.["x-tessallite-export-failed-models"] ?? 0) || 0,
      })),
  importProject: (projectId: string, file: File, connectionId?: string) => {
    const form = new FormData();
    form.append("file", file);
    if (connectionId) form.append("connection_id", connectionId);
    return api
      .post<YamlImportResponse>(
        `/api/v1/projects/${encodeURIComponent(projectId)}/import/yaml`,
        form,
        { headers: { "Content-Type": "multipart/form-data" } },
      )
      .then((r) => r.data);
  },
};
