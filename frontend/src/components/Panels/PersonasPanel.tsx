import { parsePersonaJson, stringifyPersonaJson, ExactNumber, FilterValueError } from "../../api/personaJson";
import { useMemo, useRef, useState } from "react";
import { useT } from "../../i18n";
import { useParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Autocomplete,
  Box,
  Button,
  Chip,
  CircularProgress,
  FormControlLabel,
  IconButton,
  ListItemText,
  MenuItem,
  Paper,
  Select,
  Stack,
  Switch,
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
import AddIcon from "@mui/icons-material/Add";
import DeleteIcon from "@mui/icons-material/Delete";
import EditIcon from "@mui/icons-material/Edit";
import VisibilityOutlinedIcon from "@mui/icons-material/VisibilityOutlined";
import { ui } from "../../theme/tokens";
import { dataTagsApi, personasApi } from "../../api/client";
import {
  useDataTags,
  useDimensions,
  useHierarchies,
  useMeasures,
  useParameters,
  usePersonaParameterCollisionPreflight,
  useModelPolicyAccess,
  usePersonas,
} from "../../api/hooks";
import type {
  ModelParameter,
  Persona,
  PersonaCreate,
  PersonaUpdate,
} from "../../api/types";
import { useConfirm } from "../Confirm";
import { extractApiError } from "../../utils/extractApiError";
import { recordCreate, recordUpdate, recordDelete } from "../Builder/emitDrawerHistory";
import { captureHistoryVisit } from "../Builder/useHistoryVisit";

/** Map a persisted persona to a create-shaped body for undo/redo restore
 *  (Bug-8227). `priorRestrictedTagIds` is the restriction set loaded when the
 *  editor opened (the Persona list object does not carry it). */
function personaToBody(p: Persona, priorRestrictedTagIds: string[]): PersonaCreate {
  return {
    slug: p.slug,
    name: p.name,
    description: p.description ?? null,
    included_measure_ids: p.included_measure_ids,
    included_dimension_ids: p.included_dimension_ids,
    included_hierarchy_ids: p.included_hierarchy_ids,
    no_measure_access: p.no_measure_access,
    no_dimension_access: p.no_dimension_access,
    no_hierarchy_access: p.no_hierarchy_access,
    audience_roles: p.audience_roles,
    default_filters: p.default_filters,
    bypass_row_security: p.bypass_row_security,
    restricted_tag_ids: priorRestrictedTagIds,
  };
}

interface EditorState {
  open: boolean;
  personaId: string | null;
  slug: string;
  name: string;
  description: string;
  measureIds: string[];
  dimensionIds: string[];
  hierarchyIds: string[];
  noMeasureAccess: boolean;
  noDimensionAccess: boolean;
  noHierarchyAccess: boolean;
  audienceRoles: string[];
  defaultFiltersJson: string;
  originalFilters?: Record<string, unknown>;
  filterRows?: FilterRow[];
  bypassRowSecurity: boolean;
  bypassRowSecurityInitial: boolean;
  includesHiddenColumns: boolean;
  canEnableHiddenColumns: boolean;
  restrictedTagIds: string[];
  // Bug-8227: the restriction set loaded when the editor opened, so an undo of
  // a persona update restores the prior restrictions faithfully.
  restrictedTagIdsInitial: string[];
  // F-008-07: when loading the persona's current restrictions fails we
  // must not silently overwrite them with an empty set on save.
  restrictionsLoaded: boolean;
}

const FILTER_OPERATORS = [
  "eq", "neq", "gt", "gte", "lt", "lte",
  "in", "not_in", "between", "like", "not_like",
  "is_null", "is_not_null",
] as const;

type FilterRow = {
  dim: string;
  op: string;
  value: string;
  json?: boolean;
  original?: unknown;
};
type ParameterDescriptor = Pick<ModelParameter, "name" | "param_type">;

function filterUsesArray(operator: string): boolean {
  return operator === "in" || operator === "not_in" || operator === "between";
}

function parseFilterEntry(dim: string, raw: unknown): FilterRow {
  let op = Array.isArray(raw) ? "in" : "eq";
  let operand = raw;
  if (raw !== null && typeof raw === "object" && !(raw instanceof ExactNumber) && !Array.isArray(raw)) {
    const entries = Object.entries(raw);
    if (entries.length !== 1) {
      return { dim, op: "__raw", value: stringifyPersonaJson(raw), original: raw };
    }
    [op, operand] = entries[0];
  }
  const json = filterUsesArray(op) || typeof operand !== "string";
  return { dim, op, value: json ? stringifyPersonaJson(operand) : String(operand), json, original: raw };
}

function parameterText(raw: unknown, descriptor?: ParameterDescriptor): string {
  // A string parameter is already typed by the catalogue. Keeping its exact
  // text is what preserves values such as "001" and "true". Every structured
  // type uses JSON so commas, arrays, and date-range objects cannot be split.
  if (descriptor?.param_type === "string" && typeof raw === "string") return raw;
  return raw == null ? "null" : stringifyPersonaJson(raw);
}

function parameterDescriptor(
  dim: string,
  catalog: readonly ParameterDescriptor[],
): ParameterDescriptor | undefined {
  const descriptors = new Map(catalog.map((p) => [p.name, p]));
  const bare = dim.startsWith("@") ? dim.slice(1) : dim;
  return descriptors.get(dim) ?? descriptors.get(`@${bare}`) ?? descriptors.get(bare);
}

export function parseParameterFilterRows(
  json: string,
  catalog: readonly ParameterDescriptor[] = [],
  original?: Record<string, unknown>,
): FilterRow[] {
  if (!json.trim()) return [];
  try {
    const obj = readFilterObject(json, original);
    return Object.entries(obj)
      .filter(([dim]) => dim.startsWith("@"))
      .map(([dim, raw]) => {
        const descriptor = parameterDescriptor(dim, catalog);
        if (
          raw !== null &&
          typeof raw === "object" && !(raw instanceof ExactNumber) &&
          !Array.isArray(raw) &&
          !("from" in raw && "to" in raw && Object.keys(raw).every((key) => key === "from" || key === "to"))
        ) {
          // Parameter overrides are scalar/array/date-range values, not
          // dimension operator objects. Keep every non-canonical object
          // opaque so editing a different row cannot destroy it; save-time
          // validation then rejects it loudly instead of changing meaning.
          return { dim, op: "__raw", value: stringifyPersonaJson(raw), original: raw };
        }
        return { dim, op: "eq", value: parameterText(raw, descriptor), original: raw };
      });
  } catch {
    return [];
  }
}

function parseFilterJson(text: string, original?: Record<string, unknown>): unknown {
  const value = parsePersonaJson(text);
  function check(item: unknown, prior: unknown) {
    if (item instanceof ExactNumber) {
      if (!item.isExact && !(prior instanceof ExactNumber && String(item) === String(prior))) {
        throw new FilterValueError("personas.filterErrorNumberPrecision");
      }
    } else if (item && typeof item === "object") {
      for (const [key, child] of Object.entries(item)) {
        check(child, (prior as Record<string, unknown> | undefined)?.[key]);
      }
    }
  }
  check(value, original);
  return value;
}

function readFilterObject(json: string, original?: Record<string, unknown>): Record<string, unknown> {
  if (!json.trim()) return {};
  const value = parseFilterJson(json, original);
  if (!value || value instanceof ExactNumber || Array.isArray(value) || typeof value !== "object") {
    throw new Error();
  }
  return value as Record<string, unknown>;
}

function filterValueInMode(value: string, json: boolean): string {
  if (json) return stringifyPersonaJson(value);
  try {
    const parsed = parseFilterJson(value);
    return typeof parsed === "string" ? parsed : value;
  } catch {
    return value;
  }
}

function parseEditableFilterRows(
  json: string,
  catalog: readonly ParameterDescriptor[] = [],
  original?: Record<string, unknown>,
): FilterRow[] {
  if (!json.trim()) return [];
  try {
    const obj = readFilterObject(json, original);
    const parameters = new Map(
      parseParameterFilterRows(json, catalog, original).map((row) => [row.dim, row]),
    );
    return Object.entries(obj).map(([dim, raw]) =>
      dim.startsWith("@") ? parameters.get(dim)! : parseFilterEntry(dim, raw),
    );
  } catch {
    return [];
  }
}

/** The reason key for a structured parameter draft that cannot be saved. */
function parameterRowError(
  row: FilterRow,
  catalog: readonly ParameterDescriptor[],
): string | null {
  if ("original" in row || !row.dim.startsWith("@")) return null;
  try {
    encodeParameterValue(row.value, parameterDescriptor(row.dim, catalog));
    return null;
  } catch (error) {
    if (error instanceof FilterValueError) return error.message;
    throw error;
  }
}

function isParameterNumber(value: unknown): boolean {
  return value instanceof ExactNumber
    ? value.isExact && Number.isFinite(Number(String(value)))
    : typeof value === "number" && Number.isFinite(value);
}

function encodeParameterValue(
  text: string,
  descriptor?: ParameterDescriptor,
): unknown {
  if (descriptor?.param_type === "string") return text;
  let parsed: unknown;
  try {
    parsed = parseFilterJson(text);
  } catch (error) {
    if (error instanceof FilterValueError) throw error;
    throw new FilterValueError("personas.parameterErrorJson");
  }
  switch (descriptor?.param_type) {
    case "number":
      if (!isParameterNumber(parsed)) {
        throw new FilterValueError("personas.parameterErrorNumber");
      }
      break;
    case "boolean":
      if (typeof parsed !== "boolean") {
        throw new FilterValueError("personas.parameterErrorBoolean");
      }
      break;
    case "multi_value":
      if (
        !Array.isArray(parsed) ||
        parsed.length === 0 ||
        parsed.some((item) =>
          typeof item !== "string" && !isParameterNumber(item)
        )
      ) throw new FilterValueError("personas.parameterErrorList");
      break;
    case "date_range":
      if (
        !parsed ||
        typeof parsed !== "object" ||
        Array.isArray(parsed) ||
        Object.keys(parsed).some((key) => key !== "from" && key !== "to") ||
        !Object.prototype.hasOwnProperty.call(parsed, "from") ||
        !Object.prototype.hasOwnProperty.call(parsed, "to") ||
        typeof (parsed as { from?: unknown }).from !== "string" ||
        typeof (parsed as { to?: unknown }).to !== "string"
      ) throw new FilterValueError("personas.parameterErrorDateRange");
      {
        const from = new Date((parsed as { from: string }).from);
        const to = new Date((parsed as { to: string }).to);
        if (
          Number.isNaN(from.getTime()) ||
          Number.isNaN(to.getTime()) ||
          from.getTime() > to.getTime()
        ) throw new FilterValueError("personas.parameterErrorDateOrder");
      }
      break;
    default:
      break;
  }
  return parsed;
}

export function serializeFilterRows(
  rows: FilterRow[],
  parameterCatalog: readonly ParameterDescriptor[] = [],
): string {
  const entries = rows.map((row) => {
    const { dim, op, value } = row;
    if ("original" in row) return [dim, row.original] as const;
    if (dim.startsWith("@")) {
      return [dim, encodeParameterValue(value, parameterDescriptor(dim, parameterCatalog))] as const;
    }
    if (op === "is_null" || op === "is_not_null") return [dim, { [op]: true }] as const;
    const operand = row.json || filterUsesArray(op) ? parseFilterJson(value) : value;
    if (filterUsesArray(op) && (!Array.isArray(operand) || (op === "between" && operand.length !== 2))) {
      throw new Error(dim);
    }
    // A bare array means IN and a bare object supplies its own operator.
    const isScalar = operand instanceof ExactNumber || operand === null || typeof operand !== "object";
    return [dim, op === "in" || (op === "eq" && isScalar) ? operand : { [op]: operand }] as const;
  });
  return entries.length ? stringifyPersonaJson(Object.fromEntries(entries), 2) : "";
}

const EMPTY_EDITOR: EditorState = {
  open: false,
  personaId: null,
  slug: "",
  name: "",
  description: "",
  measureIds: [],
  dimensionIds: [],
  hierarchyIds: [],
  noMeasureAccess: false,
  noDimensionAccess: false,
  noHierarchyAccess: false,
  audienceRoles: [],
  defaultFiltersJson: "",
  bypassRowSecurity: false,
  bypassRowSecurityInitial: false,
  includesHiddenColumns: false,
  canEnableHiddenColumns: false,
  restrictedTagIds: [],
  restrictedTagIdsInitial: [],
  restrictionsLoaded: true,
};

export default function PersonasPanel({ readOnly }: { readOnly: boolean }) {
  const { projectId, modelId } = useParams<{
    projectId: string;
    modelId: string;
  }>();
  const qc = useQueryClient();
  const confirm = useConfirm();
  const t = useT();
  const canReadPolicy = useModelPolicyAccess(projectId!, modelId!);
  const canEdit = canReadPolicy === true && !readOnly;

  const personas = usePersonas(projectId!, canReadPolicy ? modelId! : "");
  const measures = useMeasures(projectId!, modelId!);
  const dimensions = useDimensions(projectId!, modelId!);
  const hierarchies = useHierarchies(projectId!, modelId!);
  const parameters = useParameters(projectId!, modelId!);
  const parameterCollisionPreflight = usePersonaParameterCollisionPreflight(
    projectId!,
    modelId!,
    canEdit,
  );
  const dataTags = useDataTags(projectId!, modelId!);

  const [editor, setEditor] = useState<EditorState>(EMPTY_EDITOR);
  const [error, setError] = useState<string | null>(null);

  const refresh = () =>
    qc.invalidateQueries({ queryKey: ["personas", projectId, modelId] });
  const accessPolicy = useQuery({
    queryKey: ["personas", projectId, modelId, "accessPolicy"],
    queryFn: () => personasApi.getAccessPolicy(projectId!, modelId!),
    enabled: canReadPolicy === true,
  });
  const accessPolicyMutation = useMutation({
    mutationFn: ({ project, model, required }: { project: string; model: string; required: boolean }) =>
      personasApi.setAccessPolicy(project, model, required),
    onSuccess: (_, { project, model }) => {
      setError(null);
      return qc.invalidateQueries({ queryKey: ["personas", project, model] });
    },
    onError: (e) => setError(extractApiError(e, "") || t("errors.requestFailed")),
  });

  const canChangeAccessPolicy = canEdit && accessPolicy.data?.can_edit === true;

  async function changeAccessPolicy(required: boolean) {
    if (!projectId || !modelId || !canChangeAccessPolicy) return;
    if (!required && !(await confirm({
      title: t("personas.clearAccessPolicyTitle"),
      message: t("personas.clearAccessPolicyMessage"),
      confirmLabel: t("personas.clearAccessPolicyButton"),
      destructive: true,
    }))) return;
    accessPolicyMutation.mutate({ project: projectId, model: modelId, required });
  }

  // Bug-7051: persona + restrictions are now a single atomic request.
  // The backend accepts restricted_tag_ids in the create/update payload,
  // so we no longer need the separate dataTagsApi.setPersonaRestrictions
  // two-step call that could leave a persona without its intended
  // restrictions on partial failure.
  const saveMutation = useMutation({
    mutationFn: async ({
      personaId,
      body,
      priorBody,
    }: {
      personaId: string | null;
      body: PersonaCreate;
      priorBody: PersonaCreate | null;
    }) => {
      if (personaId) {
        await personasApi.update(projectId!, modelId!, personaId, body as PersonaUpdate);
        return { kind: "update" as const, id: personaId, body, priorBody };
      }
      const created = await personasApi.create(projectId!, modelId!, body);
      return { kind: "create" as const, id: created.id, body, priorBody };
    },
    onMutate: () => captureHistoryVisit(),
    onSuccess: (result, _variables, visit) => {
      // Bug-8227: record the create/update so it can be undone/redone.
      if (result.kind === "create") {
        recordCreate(visit, "persona", result.id, result.body as unknown as Record<string, unknown>);
      } else if (result.priorBody) {
        recordUpdate(
          visit,
          "persona",
          result.id,
          result.priorBody as unknown as Record<string, unknown>,
          result.body as unknown as Record<string, unknown>,
        );
      }
      refresh();
      setEditor(EMPTY_EDITOR);
      setError(null);
    },
    onError: (e: any) => setError(extractApiError(e, "") || t("errors.requestFailed")),
  });

  const enableHiddenColumnsMutation = useMutation({
    mutationFn: ({ project, model, personaId }: { project: string; model: string; personaId: string }) =>
      personasApi.update(project, model, personaId, { includes_hidden_columns: true }),
    onSuccess: (persona, { project, model, personaId }) => {
      setEditor((current) => current.personaId === personaId
        ? {
            ...current,
            includesHiddenColumns: persona.includes_hidden_columns,
            canEnableHiddenColumns: persona.can_enable_hidden_columns === true,
          }
        : current);
      return qc.invalidateQueries({ queryKey: ["personas", project, model] });
    },
    onError: (e) => setError(extractApiError(e, "") || t("errors.requestFailed")),
  });

  function enableHiddenColumns() {
    if (!projectId || !modelId || !editor.personaId || !canEdit || !editor.canEnableHiddenColumns) return;
    setError(null);
    enableHiddenColumnsMutation.mutate({ project: projectId, model: modelId, personaId: editor.personaId });
  }

  const deleteMutation = useMutation({
    mutationFn: async (persona: Persona) => {
      // Load the persona's restrictions before deleting so undo can re-create
      // it with them (the list object does not carry restricted_tag_ids).
      let priorTagIds: string[] = [];
      try {
        const restrictions = await dataTagsApi.getPersonaRestrictions(
          projectId!, modelId!, persona.id,
        );
        priorTagIds = restrictions.map((r) => r.tag_id);
      } catch {
        priorTagIds = [];
      }
      await personasApi.delete(projectId!, modelId!, persona.id);
      return { persona, priorTagIds };
    },
    onMutate: () => captureHistoryVisit(),
    onSuccess: ({ persona, priorTagIds }, _persona, visit) => {
      recordDelete(
        visit,
        "persona",
        persona.id,
        personaToBody(persona, priorTagIds) as unknown as Record<string, unknown>,
      );
      refresh();
    },
    onError: (e: any) => setError(extractApiError(e, "") || t("errors.requestFailed")),
  });

  // Opening an existing persona awaits its restrictions before filling the
  // editor, so a slower response for an earlier click must not overwrite the
  // persona the user opened last. Only the latest open may fill the editor.
  const editorRequestRef = useRef(0);

  function openCreate() {
    editorRequestRef.current += 1;
    setError(null);
    setEditor({ ...EMPTY_EDITOR, open: true });
  }

  async function openPersona(p: Persona) {
    const request = ++editorRequestRef.current;
    setError(null);
    let tagIds: string[] = [];
    let restrictionsLoaded = true;
    try {
      const restrictions = await dataTagsApi.getPersonaRestrictions(
        projectId!, modelId!, p.id,
      );
      tagIds = restrictions.map((r) => r.tag_id);
    } catch {
      if (request !== editorRequestRef.current) return;
      // F-008-07: do NOT default to "no restrictions" — saving would
      // silently wipe the persona's column security. Disable the
      // restrictions section for this edit instead.
      restrictionsLoaded = false;
      setError(t("personas.restrictionsLoadFailed"));
    }
    if (request !== editorRequestRef.current) return;
    setEditor({
      open: true,
      personaId: p.id,
      slug: p.slug,
      name: p.name,
      description: p.description ?? "",
      measureIds: p.included_measure_ids,
      dimensionIds: p.included_dimension_ids,
      hierarchyIds: p.included_hierarchy_ids,
      noMeasureAccess: Boolean(p.no_measure_access),
      noDimensionAccess: Boolean(p.no_dimension_access),
      noHierarchyAccess: Boolean(p.no_hierarchy_access),
      audienceRoles: p.audience_roles,
      originalFilters: p.default_filters ?? {},
      defaultFiltersJson:
        Object.keys(p.default_filters || {}).length > 0
          ? stringifyPersonaJson(p.default_filters, 2)
          : "",
      bypassRowSecurity: Boolean(p.bypass_row_security),
      bypassRowSecurityInitial: Boolean(p.bypass_row_security),
      includesHiddenColumns: Boolean(p.includes_hidden_columns),
      canEnableHiddenColumns: p.can_enable_hidden_columns === true,
      restrictedTagIds: tagIds,
      restrictedTagIdsInitial: tagIds,
      restrictionsLoaded,
    });
  }

  function buildBody(): PersonaCreate {
    let defaultFilters: Record<string, unknown> = {};
    let raw: string;
    try {
      raw = (editor.filterRows ? serializeFilterRows(editor.filterRows, parameterOptions) : editor.defaultFiltersJson).trim();
    } catch (e) {
      throw new Error(t(
        e instanceof FilterValueError ? e.message : "personas.errorStructuredFilterInvalid",
      ));
    }
    if (raw) {
      try {
        defaultFilters = readFilterObject(raw, editor.originalFilters);
      } catch (e) {
        throw new Error(t(e instanceof FilterValueError ? e.message : "personas.errorJsonInvalid"));
      }
    }
    const body: PersonaCreate = {
      slug: editor.slug.trim(),
      name: editor.name.trim(),
      description: editor.description.trim() || null,
      included_measure_ids: editor.measureIds,
      included_dimension_ids: editor.dimensionIds,
      included_hierarchy_ids: editor.hierarchyIds,
      no_measure_access: editor.noMeasureAccess,
      no_dimension_access: editor.noDimensionAccess,
      no_hierarchy_access: editor.noHierarchyAccess,
      audience_roles: editor.audienceRoles,
      ...(editor.originalFilters && stringifyPersonaJson(editor.originalFilters) === stringifyPersonaJson(defaultFilters)
        ? {} : { default_filters: defaultFilters }),
      bypass_row_security: editor.bypassRowSecurity,
    };
    // Bug-7051: include restricted_tag_ids in the payload for atomic
    // persistence. Only include when restrictions were successfully loaded
    // (or on create) so we never silently wipe restrictions we could not
    // read. On create with no tags ticked, omit the field entirely so the
    // backend does not wastefully persist an empty set.
    if (editor.restrictionsLoaded) {
      if (editor.personaId !== null || editor.restrictedTagIds.length > 0) {
        body.restricted_tag_ids = editor.restrictedTagIds;
      }
    }
    return body;
  }

  async function handleSave() {
    if (!canEdit || hasParameterErrors) return;
    setError(null);
    let body: PersonaCreate;
    try {
      body = buildBody();
    } catch (e: any) {
      setError(e.message);
      return;
    }
    if (!body.name) {
      setError(t("personas.errorNameRequired"));
      return;
    }
    if (!body.slug) {
      setError(t("personas.errorSlugRequired"));
      return;
    }
    if (!/^[a-z0-9_]+$/.test(body.slug)) {
      setError(t("personas.errorSlugInvalid"));
      return;
    }
    // Phase 8.C.1 — bypass flag is a governance switch. Confirm on every
    // save that newly enables it (including create with bypass=true), so
    // the operational consequence is spelled out to the modeler.
    const bypassTurnedOn =
      editor.bypassRowSecurity && !editor.bypassRowSecurityInitial;
    if (bypassTurnedOn) {
      const ok = await confirm({
        title: t("personas.bypassConfirmTitle"),
        message: t("personas.bypassConfirmMessage"),
        confirmLabel: t("personas.bypassConfirmButton"),
        destructive: true,
      });
      if (!ok) return;
    }
    // Bug-8227: capture the prior persona definition for an update so undo can
    // restore it (core fields from the list object + the restriction set loaded
    // when the editor opened).
    const priorPersona = editor.personaId
      ? (personas.data ?? []).find((x) => x.id === editor.personaId)
      : undefined;
    // When restrictions failed to load, the forward body omits
    // restricted_tag_ids (F-008-07 safety). The prior body must mirror that
    // so an undo PATCH does not silently wipe restrictions to [] (review
    // finding 8 — security-relevant silent wipe in a degraded flow).
    const priorBody = priorPersona
      ? personaToBody(priorPersona, editor.restrictedTagIdsInitial)
      : null;
    if (priorBody && !body.default_filters) delete priorBody.default_filters;
    if (priorBody && !editor.restrictionsLoaded) {
      delete priorBody.restricted_tag_ids;
    }
    saveMutation.mutate({
      personaId: editor.personaId,
      body,
      priorBody: priorBody as PersonaCreate | null,
    });
  }

  async function handleDelete(p: Persona) {
    if (!canEdit) return;
    const ok = await confirm({
      title: t("personas.deleteConfirmTitle", { name: p.name }),
      message: t("personas.deleteConfirmMessage"),
      confirmLabel: t("personas.deleteConfirmButton"),
      destructive: true,
    });
    if (ok) deleteMutation.mutate(p);
  }

  const measureOptions = measures.data ?? [];
  const dimensionOptions = dimensions.data ?? [];
  const hierarchyOptions = hierarchies.data ?? [];
  const parameterOptions = parameters.data ?? [];
  let filterJsonError: string | null = null;
  try {
    readFilterObject(editor.defaultFiltersJson, editor.originalFilters);
  } catch (e) {
    filterJsonError = e instanceof FilterValueError ? e.message : "personas.errorJsonInvalid";
  }
  const filterRows = editor.filterRows ?? parseEditableFilterRows(editor.defaultFiltersJson, parameterOptions, editor.originalFilters);
  const dimensionRows = filterRows.filter((row) => !row.dim.startsWith("@"));
  const parameterRows = filterRows.filter((row) => row.dim.startsWith("@"));
  const usedKeys = new Set(filterRows.map((row) => row.dim));
  const unusedDimension = dimensionOptions.find((dimension) => !usedKeys.has(dimension.id));
  const unusedParameter = parameterOptions.find((parameter) => !usedKeys.has(parameter.name));
  const parameterErrors = new Map(parameterRows.flatMap((row) => {
    const reason = parameterRowError(row, parameterOptions);
    return reason ? [[row.dim, reason] as const] : [];
  }));
  const hasParameterErrors = parameterErrors.size > 0;

  function changeFilterRows(rows: FilterRow[]) {
    let defaultFiltersJson = editor.defaultFiltersJson;
    try {
      defaultFiltersJson = serializeFilterRows(rows, parameterOptions);
    } catch {
      // Keep the structured draft while a JSON value is still being typed.
      // Save validates the draft in full before making an API request.
    }
    setEditor({ ...editor, filterRows: rows, defaultFiltersJson });
  }

  function changeFilterRow(key: string, next: FilterRow) {
    changeFilterRows(filterRows.map((row) => row.dim === key ? next : row));
  }
  const hasOpaqueParameterFilter = parameterRows.some((row) => row.op === "__raw");

  const measureNameById = useMemo(() => {
    const m = new Map<string, string>();
    for (const x of measureOptions) m.set(x.id, x.name);
    return m;
  }, [measureOptions]);
  const dimensionNameById = useMemo(() => {
    const m = new Map<string, string>();
    for (const x of dimensionOptions) m.set(x.id, x.name);
    return m;
  }, [dimensionOptions]);
  const hierarchyNameById = useMemo(() => {
    const m = new Map<string, string>();
    for (const x of hierarchyOptions) m.set(x.id, x.name);
    return m;
  }, [hierarchyOptions]);

  return (
    <Box sx={{ p: 2 }}>
      <Box sx={{ display: "flex", alignItems: "center", mb: 2, gap: 1 }}>
        <Typography variant="h6" sx={{ flexGrow: 1 }}>
          {t("personas.title")}
        </Typography>
        {canEdit && (
        <Button
          variant="contained"
          size="small"
          startIcon={<AddIcon />}
          onClick={openCreate}
        >
          {t("personas.newPersona")}
        </Button>
        )}
      </Box>

      {error && (
        <Alert severity="error" sx={{ mb: 2 }}>
          {error}
        </Alert>
      )}

      {canReadPolicy && (
        accessPolicy.isError ? (
          <Alert severity="error" sx={{ mb: 2 }}>{t("personas.accessPolicyLoadFailed")}</Alert>
        ) : accessPolicy.data?.can_edit && (
          <FormControlLabel
            sx={{ mb: 2 }}
            label={t("personas.requirePersona")}
            control={
              <Switch
                checked={accessPolicy.data.require_persona}
                disabled={!canChangeAccessPolicy || accessPolicy.isFetching || accessPolicyMutation.isPending || saveMutation.isPending}
                onChange={(_, required) => void changeAccessPolicy(required)}
              />
            }
          />
        )
      )}

      {canReadPolicy === undefined || (canReadPolicy && personas.isLoading) ? (
        <CircularProgress size={20} />
      ) : !canReadPolicy ? (
        <Alert severity="info">{t("personas.policyRequiresModeller")}</Alert>
      ) : personas.isError ? (
        <Alert severity="error" action={<Button color="inherit" onClick={() => void personas.refetch()}>{t("common.retry")}</Button>}>
          {t(personas.error instanceof FilterValueError ? personas.error.message : "personas.loadFailed")}
        </Alert>
      ) : (
        <TableContainer component={Paper} variant="outlined">
          <Table size="small">
            <TableHead>
              <TableRow>
                <TableCell>{t("personas.tableHeaderName")}</TableCell>
                <TableCell align="right">{t("personas.tableHeaderMeasures")}</TableCell>
                <TableCell align="right">{t("personas.tableHeaderDimensions")}</TableCell>
                <TableCell align="right">{t("personas.tableHeaderHierarchies")}</TableCell>
                <TableCell>{t("personas.tableHeaderAudienceRoles")}</TableCell>
                <TableCell>{t("personas.tableHeaderRowSecurity")}</TableCell>
                <TableCell align="right">{t("personas.tableHeaderActions")}</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {(personas.data ?? []).map((p) => (
                <TableRow key={p.id} hover>
                  <TableCell>
                    <Typography variant="body2" fontWeight={500}>
                      {p.name}
                    </Typography>
                    {p.description && (
                      <Typography variant="caption" color="text.secondary">
                        <bdi>{p.description}</bdi>
                      </Typography>
                    )}
                  </TableCell>
                  <TableCell align="right">
                    {p.no_measure_access ? t("personas.noAccessCell") : p.included_measure_ids.length || t("personas.any")}
                  </TableCell>
                  <TableCell align="right">
                    {p.no_dimension_access ? t("personas.noAccessCell") : p.included_dimension_ids.length || t("personas.any")}
                  </TableCell>
                  <TableCell align="right">
                    {p.no_hierarchy_access ? t("personas.noAccessCell") : p.included_hierarchy_ids.length || t("personas.any")}
                  </TableCell>
                  <TableCell>
                    <Stack direction="row" spacing={0.5} flexWrap="wrap">
                      {p.audience_roles.length === 0 ? (
                        <Typography variant="caption" color="text.secondary">
                          {t("personas.anyRole")}
                        </Typography>
                      ) : (
                        p.audience_roles.map((r) => (
                          <Chip key={r} label={r} size="small" sx={{ bgcolor: ui.mutedBg, color: ui.muted, fontWeight: 500 }} />
                        ))
                      )}
                    </Stack>
                  </TableCell>
                  <TableCell>
                    {p.bypass_row_security ? (
                      <Typography variant="caption" sx={{ px: 0.5, py: 0.125, borderRadius: 0.5, bgcolor: ui.redBg, color: ui.red, fontWeight: 600, fontSize: 11 }}>{t("personas.bypassed")}</Typography>
                    ) : (
                      <Typography variant="caption" color="text.secondary">
                        {t("personas.enforced")}
                      </Typography>
                    )}
                  </TableCell>
                  <TableCell align="right">
                    <Tooltip title={t(canEdit ? "personas.editTooltip" : "personas.viewDetails")}>
                      <IconButton size="small" onClick={() => openPersona(p)}>
                        {canEdit ? <EditIcon fontSize="small" /> : <VisibilityOutlinedIcon fontSize="small" />}
                      </IconButton>
                    </Tooltip>
                    {canEdit && (
                      <Tooltip title={t("personas.deleteTooltip")}>
                        <IconButton size="small" onClick={() => handleDelete(p)}>
                          <DeleteIcon fontSize="small" />
                        </IconButton>
                      </Tooltip>
                    )}
                  </TableCell>
                </TableRow>
              ))}
              {(personas.data?.length ?? 0) === 0 && (
                <TableRow>
                  <TableCell colSpan={7} align="center">
                    <Typography variant="caption" color="text.secondary">
                      {t("personas.none")}
                    </Typography>
                  </TableCell>
                </TableRow>
              )}
            </TableBody>
          </Table>
        </TableContainer>
      )}

      {canReadPolicy && editor.open && (canEdit || editor.personaId) && (
        <Paper variant="outlined" sx={{ mt: 2, p: 2 }}>
          <Typography variant="subtitle2" sx={{ mb: 1 }}>
            {canEdit
              ? t(editor.personaId ? "personas.editTitle" : "personas.createTitle")
              : editor.name}
          </Typography>

          <TextField
            label={t("personas.fieldName")}
            disabled={!canEdit}
            value={editor.name}
            onChange={(e) => setEditor({ ...editor, name: e.target.value })}
            size="small"
            fullWidth
            sx={{ mb: 1 }}
            required
          />
          <TextField
            label={t("personas.fieldSlug")}
            disabled={!canEdit}
            helperText={t("personas.fieldSlugHelp")}
            value={editor.slug}
            onChange={(e) =>
              setEditor({ ...editor, slug: e.target.value.toLowerCase() })
            }
            size="small"
            fullWidth
            sx={{ mb: 1 }}
            required
          />
          <TextField
            label={t("personas.fieldDescription")}
            disabled={!canEdit}
            value={editor.description}
            onChange={(e) =>
              setEditor({ ...editor, description: e.target.value })
            }
            size="small"
            fullWidth
            multiline
            minRows={1}
            maxRows={3}
            sx={{ mb: 2 }}
          />

          <ObjectMultiSelect
            label={t("personas.fieldMeasures")}
            options={measureOptions.map((m) => ({ id: m.id, label: m.name }))}
            value={editor.measureIds}
            onChange={(ids) => setEditor({ ...editor, measureIds: ids })}
            nameById={measureNameById}
            noAccess={editor.noMeasureAccess}
            readOnly={!canEdit}
            noAccessLabel={t("personas.noMeasureAccess")}
            onNoAccessChange={(on) => setEditor({ ...editor, noMeasureAccess: on })}
          />
          <ObjectMultiSelect
            label={t("personas.fieldDimensions")}
            options={dimensionOptions.map((d) => ({ id: d.id, label: d.name }))}
            value={editor.dimensionIds}
            onChange={(ids) => setEditor({ ...editor, dimensionIds: ids })}
            nameById={dimensionNameById}
            noAccess={editor.noDimensionAccess}
            readOnly={!canEdit}
            noAccessLabel={t("personas.noDimensionAccess")}
            onNoAccessChange={(on) => setEditor({ ...editor, noDimensionAccess: on })}
          />
          <ObjectMultiSelect
            label={t("personas.fieldHierarchies")}
            options={hierarchyOptions.map((h) => ({
              id: h.id,
              label: h.name,
            }))}
            value={editor.hierarchyIds}
            onChange={(ids) => setEditor({ ...editor, hierarchyIds: ids })}
            nameById={hierarchyNameById}
            noAccess={editor.noHierarchyAccess}
            readOnly={!canEdit}
            noAccessLabel={t("personas.noHierarchyAccess")}
            onNoAccessChange={(on) => setEditor({ ...editor, noHierarchyAccess: on })}
          />

          <Autocomplete
            multiple
            freeSolo
            readOnly={!canEdit}
            size="small"
            options={[]}
            value={editor.audienceRoles}
            onChange={(_, value) =>
              setEditor({ ...editor, audienceRoles: value as string[] })
            }
            renderTags={(value, getTagProps) =>
              (value as string[]).map((option, index) => (
                <Chip
                  label={option}
                  size="small"
                  sx={{ bgcolor: ui.mutedBg, color: ui.muted }}
                  {...getTagProps({ index })}
                  key={option}
                />
              ))
            }
            renderInput={(params) => (
              <TextField
                {...params}
                label={t("personas.fieldAudienceRoles")}
                placeholder={t("personas.fieldAudienceRolesPlaceholder")}
                size="small"
                sx={{ mb: 2 }}
              />
            )}
          />

          {(editor.measureIds.length > 0
            || editor.dimensionIds.length > 0
            || editor.hierarchyIds.length > 0
            || editor.noMeasureAccess
            || editor.noDimensionAccess
            || editor.noHierarchyAccess
            || editor.defaultFiltersJson.trim().length > 0
            || editor.restrictedTagIds.length > 0)
            && editor.audienceRoles.length === 0 && (
            <Alert severity="warning" sx={{ mb: 2 }}>
              {t("personas.emptyAudienceNarrowingWarning")}
            </Alert>
          )}

          {canEdit && parameterCollisionPreflight.isError && (
            <Alert severity="error" sx={{ mb: 2 }}>
              {t("personas.parameterCollisionPreflightFailed")}
            </Alert>
          )}
          {canEdit && (parameterCollisionPreflight.data?.collisions.length ?? 0) > 0 && (
            <Alert severity="warning" sx={{ mb: 2 }}>
              <Typography variant="body2" sx={{ fontWeight: 600 }}>
                {t("personas.parameterCollisionPreflightTitle")}
              </Typography>
              <Typography variant="body2">
                {t("personas.parameterCollisionPreflightHelp")}
              </Typography>
              <ul style={{ margin: "0.5rem 0 0", paddingLeft: "1.25rem" }}>
                {parameterCollisionPreflight.data?.collisions.map((collision) => (
                  <li key={`${collision.persona_id}-${collision.default_filter_key}`}>
                    {collision.persona_name}: {collision.default_filter_key} → {collision.suggested_key}
                  </li>
                ))}
              </ul>
            </Alert>
          )}

          <Typography variant="caption" sx={{ display: "block", mb: 0.5, fontWeight: 600 }}>
            {t("personas.fieldDefaultFilters")}
          </Typography>
          <Typography variant="caption" color="text.secondary" sx={{ display: "block", mb: 1 }}>
            {t("personas.fieldDefaultFiltersHelp")}
          </Typography>
          {dimensionRows.map((row) => (
            <Stack direction="row" spacing={1} key={row.dim} sx={{ mb: 1 }} alignItems="center">
              <TextField
                select
                disabled={!canEdit}
                label={t("personas.fieldDefaultFiltersDimension")}
                size="small"
                value={row.dim}
                onChange={(e) => changeFilterRow(row.dim, { ...row, dim: e.target.value })}
                sx={{ minWidth: 160 }}
              >
                {dimensionOptions.map((dimension) => (
                  <MenuItem key={dimension.id} value={dimension.id} disabled={dimension.id !== row.dim && usedKeys.has(dimension.id)}>
                    {dimension.display_name || dimension.name}
                  </MenuItem>
                ))}
                {!dimensionOptions.some((dimension) => dimension.id === row.dim) && (
                  <MenuItem value={row.dim}>{row.dim}</MenuItem>
                )}
              </TextField>
              <TextField
                select
                disabled={!canEdit}
                label={t("personas.fieldDefaultFiltersOperator")}
                size="small"
                value={row.op}
                onChange={(e) => {
                  const op = e.target.value;
                  const needsArray = filterUsesArray(op);
                  const wasArray = filterUsesArray(row.op);
                  const value = needsArray === wasArray ? row.value : needsArray ? "[]" : "";
                  changeFilterRow(row.dim, { dim: row.dim, op, value, json: needsArray || (!wasArray && row.json) });
                }}
                sx={{ minWidth: 120 }}
              >
                {FILTER_OPERATORS.map((op) => <MenuItem key={op} value={op}>{op}</MenuItem>)}
                {!FILTER_OPERATORS.some((op) => op === row.op) && (
                  <MenuItem value={row.op}>{t("personas.filterOperatorUnsupported")}</MenuItem>
                )}
              </TextField>
              {row.op !== "is_null" && row.op !== "is_not_null" && (
                <TextField
                  label={t("personas.fieldDefaultFiltersValue")}
                  helperText={filterUsesArray(row.op) ? t(row.op === "between" ? "personas.filterRangeHelp" : "personas.filterListHelp") : undefined}
                  disabled={!canEdit || row.op === "__raw"}
                  size="small"
                  value={row.value}
                  onChange={(e) => changeFilterRow(row.dim, { dim: row.dim, op: row.op, json: row.json, value: e.target.value })}
                />
              )}
              {!filterUsesArray(row.op) && !["is_null", "is_not_null", "__raw"].includes(row.op) && (
                <FormControlLabel
                  label={t("personas.filterJsonValue")}
                  control={<Switch
                    size="small"
                    disabled={!canEdit}
                    checked={Boolean(row.json)}
                    onChange={(_, checked) => changeFilterRow(row.dim, {
                      dim: row.dim, op: row.op, json: checked,
                      value: filterValueInMode(row.value, checked),
                    })}
                  />}
                />
              )}
              <IconButton
                size="small"
                aria-label={t("personas.fieldDefaultFiltersRemove")}
                disabled={!canEdit}
                onClick={() => changeFilterRows(filterRows.filter((current) => current.dim !== row.dim))}
              >
                <DeleteIcon fontSize="small" />
              </IconButton>
            </Stack>
          ))}
          <Button
            size="small"
            sx={{ mb: 1 }}
            disabled={!canEdit || Boolean(filterJsonError) || !unusedDimension}
            onClick={() => unusedDimension && changeFilterRows([
              ...filterRows, { dim: unusedDimension.id, op: "eq", value: "" },
            ])}
          >
            {t("personas.fieldDefaultFiltersAdd")}
          </Button>

          <Typography variant="caption" sx={{ display: "block", mb: 0.5, fontWeight: 600 }}>
            {t("personas.fieldParameterOverrides")}
          </Typography>
          <Typography variant="caption" color="text.secondary" sx={{ display: "block", mb: 1 }}>
            {t("personas.fieldParameterOverridesHelp")}
          </Typography>
          {hasOpaqueParameterFilter && (
            <Alert severity="warning" sx={{ mb: 1 }}>
              {t("personas.parameterCodecUnsupported")}
            </Alert>
          )}
          {parameterRows.map((row) => (
            <Stack direction="row" spacing={1} key={row.dim} sx={{ mb: 1 }} alignItems="center">
              <TextField
                select
                disabled={!canEdit}
                label={t("personas.fieldParameterOverridesParameter")}
                size="small"
                value={row.dim}
                onChange={(e) => changeFilterRow(row.dim, { dim: e.target.value, op: "eq", value: row.value })}
                sx={{ minWidth: 180 }}
              >
                {parameterOptions.map((parameter) => (
                  <MenuItem key={parameter.id} value={parameter.name} disabled={parameter.name !== row.dim && usedKeys.has(parameter.name)}>
                    {parameter.display_name || parameter.name}
                  </MenuItem>
                ))}
                {!parameterOptions.some((parameter) => parameter.name === row.dim) && (
                  <MenuItem value={row.dim}>{row.dim}</MenuItem>
                )}
              </TextField>
              <TextField
                label={t("personas.fieldDefaultFiltersValue")}
                disabled={!canEdit || row.op === "__raw"}
                size="small"
                value={row.value}
                error={parameterErrors.has(row.dim)}
                helperText={parameterErrors.has(row.dim) ? t(parameterErrors.get(row.dim)!) : undefined}
                onChange={(e) => changeFilterRow(row.dim, { dim: row.dim, op: row.op, value: e.target.value })}
              />
              <IconButton
                size="small"
                aria-label={t("personas.fieldDefaultFiltersRemove")}
                disabled={!canEdit}
                onClick={() => changeFilterRows(filterRows.filter((current) => current.dim !== row.dim))}
              >
                <DeleteIcon fontSize="small" />
              </IconButton>
            </Stack>
          ))}
          <Button
            size="small"
            sx={{ mb: 1 }}
            disabled={!canEdit || Boolean(filterJsonError) || !unusedParameter}
            onClick={() => unusedParameter && changeFilterRows([
              ...filterRows, { dim: unusedParameter.name, op: "eq", value: "" },
            ])}
          >
            {t("personas.fieldParameterOverridesAdd")}
          </Button>

          <TextField
            label={t("personas.fieldDefaultFiltersAdvanced")}
            InputProps={{ readOnly: !canEdit }}
            value={editor.defaultFiltersJson}
            onChange={(e) =>
              setEditor({ ...editor, filterRows: undefined, defaultFiltersJson: e.target.value })
            }
            size="small"
            fullWidth
            multiline
            minRows={2}
            maxRows={8}
            placeholder={t("personas.fieldDefaultFiltersPlaceholder")}
            error={Boolean(filterJsonError)}
            helperText={filterJsonError ? t(filterJsonError) : undefined}
            sx={{ mb: 2, fontFamily: "monospace" }}
          />

          <Paper
            variant="outlined"
            sx={{
              mb: 2,
              p: 1.5,
              borderColor: editor.bypassRowSecurity ? "error.main" : "divider",
              backgroundColor: editor.bypassRowSecurity
                ? "error.lighter"
                : "transparent",
            }}
          >
            <Typography
              variant="caption"
              color="error.main"
              sx={{ display: "block", mb: 0.5, fontWeight: 600 }}
            >
              {t("personas.bypassRowSecurityTitle")}
            </Typography>
            <Stack direction="row" spacing={1} alignItems="center">
              <input
                id="persona-bypass-row-security"
                type="checkbox"
                disabled={!canEdit}
                checked={editor.bypassRowSecurity}
                onChange={(e) =>
                  setEditor({
                    ...editor,
                    bypassRowSecurity: e.target.checked,
                  })
                }
              />
              <label htmlFor="persona-bypass-row-security">
                <Typography variant="body2">
                  {t("personas.bypassRowSecurityLabel")}
                </Typography>
              </label>
            </Stack>
            {editor.bypassRowSecurity && (
              <Alert severity="error" sx={{ mt: 1 }} variant="outlined">
                {t("personas.bypassRowSecurityWarning")}
              </Alert>
            )}
          </Paper>

          {dataTags.data && dataTags.data.length > 0 && (
            <Paper variant="outlined" sx={{ mb: 2, p: 1.5 }}>
              <Typography
                variant="caption"
                sx={{ display: "block", mb: 0.5, fontWeight: 600 }}
              >
                {t("personas.columnRestrictionsTitle")}
              </Typography>
              <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
                {t("personas.columnRestrictionsDescription")}
              </Typography>
              {dataTags.data.map((tag) => {
                const restricted = editor.restrictedTagIds.includes(tag.id);
                return (
                  <Stack
                    key={tag.id}
                    direction="row"
                    alignItems="center"
                    spacing={1}
                    sx={{ mb: 0.5 }}
                  >
                    <input
                      id={`persona-restrict-tag-${tag.id}`}
                      type="checkbox"
                      checked={restricted}
                      disabled={!canEdit || !editor.restrictionsLoaded}
                      onChange={(e) => {
                        const next = e.target.checked
                          ? [...editor.restrictedTagIds, tag.id]
                          : editor.restrictedTagIds.filter((id) => id !== tag.id);
                        setEditor({ ...editor, restrictedTagIds: next });
                      }}
                    />
                    <label htmlFor={`persona-restrict-tag-${tag.id}`}>
                      <Typography variant="body2">
                        {tag.tag_name}
                        <Typography
                          component="span"
                          variant="body2"
                          color="text.secondary"
                        >
                          {" "}
                          {t("personas.columnCountLabel", { count: tag.columns.length })}
                        </Typography>
                      </Typography>
                    </label>
                  </Stack>
                );
              })}
            </Paper>
          )}

          {(editor.includesHiddenColumns || editor.canEnableHiddenColumns) && (
            <Paper variant="outlined" sx={{ mb: 2, p: 1.5 }}>
              <Typography variant="body2">
                {t(editor.includesHiddenColumns
                  ? "personas.technicalHiddenFields"
                  : "personas.technicalHiddenFieldsDisabled")}
              </Typography>
              {canEdit && editor.canEnableHiddenColumns && (
                <Button
                  onClick={enableHiddenColumns}
                  disabled={enableHiddenColumnsMutation.isPending || saveMutation.isPending}
                >
                  {t("personas.enableTechnicalHiddenFields")}
                </Button>
              )}
            </Paper>
          )}

          <Stack direction="row" spacing={1} justifyContent="flex-end">
            <Button onClick={() => setEditor(EMPTY_EDITOR)}>{t(canEdit ? "common.cancel" : "common.close")}</Button>
            {canEdit && <Button
              variant="contained"
              onClick={handleSave}
              disabled={saveMutation.isPending || enableHiddenColumnsMutation.isPending || hasParameterErrors}
            >
              {editor.personaId ? t("personas.saveButton") : t("personas.createButton")}
            </Button>}
          </Stack>
        </Paper>
      )}
    </Box>
  );
}

// ---------------------------------------------------------------------------
// ObjectMultiSelect — lightweight multi-select for the include-list fields.
// ---------------------------------------------------------------------------

interface MultiSelectOption {
  id: string;
  label: string;
}

function ObjectMultiSelect({
  label,
  options,
  value,
  onChange,
  nameById,
  noAccess,
  readOnly,
  noAccessLabel,
  onNoAccessChange,
}: {
  label: string;
  options: MultiSelectOption[];
  value: string[];
  onChange: (ids: string[]) => void;
  nameById: Map<string, string>;
  // "Nothing of this kind": the list is not read while it is on.
  noAccess: boolean;
  readOnly: boolean;
  noAccessLabel: string;
  onNoAccessChange: (on: boolean) => void;
}) {
  return (
    <Box sx={{ mb: 1.5 }}>
      <Typography variant="caption" color="text.secondary" sx={{ display: "block", mb: 0.5 }}>
        {label}
      </Typography>
      <Select inputProps={{ "aria-label": label }}
        multiple
        size="small"
        fullWidth
        disabled={readOnly || noAccess}
        value={value}
        onChange={(e) => {
          const v = e.target.value;
          onChange(typeof v === "string" ? v.split(",") : (v as string[]));
        }}
        renderValue={(selected) => (
          <Stack direction="row" spacing={0.5} flexWrap="wrap">
            {(selected as string[]).map((id) => (
              <Chip key={id} label={nameById.get(id) ?? id} size="small" sx={{ bgcolor: ui.greenBg, color: ui.green }} />
            ))}
          </Stack>
        )}
      >
        {options.map((o) => (
          <MenuItem key={o.id} value={o.id}>
            <ListItemText primary={o.label} />
          </MenuItem>
        ))}
      </Select>
      <Stack direction="row" spacing={1} alignItems="center" sx={{ mt: 0.5 }}>
        <input
          id={`persona-no-access-${label}`}
          type="checkbox"
          disabled={readOnly}
          checked={noAccess}
          onChange={(e) => onNoAccessChange(e.target.checked)}
        />
        <label htmlFor={`persona-no-access-${label}`}>
          <Typography variant="body2">{noAccessLabel}</Typography>
        </label>
      </Stack>
    </Box>
  );
}

