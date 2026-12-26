import { useEffect, useId, useMemo, useRef, useState } from "react";
import type { KeyboardEvent } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  AlertTitle,
  Box,
  Button,
  CircularProgress,
  FormControl,
  InputLabel,
  MenuItem,
  Paper,
  Select,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import AccountTreeOutlinedIcon from "@mui/icons-material/AccountTreeOutlined";
import CancelOutlinedIcon from "@mui/icons-material/CancelOutlined";
import ChevronRightIcon from "@mui/icons-material/ChevronRight";
import ExpandMoreIcon from "@mui/icons-material/ExpandMore";
import RefreshIcon from "@mui/icons-material/Refresh";
import { dimensionsApi, hierarchiesApi, modelSettingsApi, queryRouterApiClient } from "../../api/client";
import { useModel, useTargetAvailability } from "../../api/hooks";
import type {
  Dimension,
  HierarchyAttributeRef,
  HierarchyDetail,
  HierarchyLevel,
  HierarchyPreviewResponse,
} from "../../api/types";
import { useT } from "../../i18n";
import { extractApiError } from "../../utils/extractApiError";
import { rowSecurityDeniedAll } from "../../utils/rowSecurity";
import PersonaPicker from "../Persona/PersonaPicker";

const DEFAULT_SAMPLE_SIZE = 100;
const MIN_SAMPLE_SIZE = 1;
const MIN_MEMBER_SAMPLE_SIZE = 10;
const DEFAULT_LEAF = "__declared_leaf__";

export interface TreePreviewField {
  identity: string;
  dimension: Dimension;
  alias: string;
}

export interface TreePreviewDisplayField {
  identity: string;
  label: string;
  description: string | null;
  alias: string;
}

export interface TreePreviewLevelPlan {
  level: HierarchyLevel;
  keyIdentity: string;
  keyAlias: string;
  displayFields: TreePreviewDisplayField[];
}

export interface HierarchyTreeQueryPlan {
  sql: string;
  sampleSize: number;
  fields: TreePreviewField[];
  levels: TreePreviewLevelPlan[];
  leaf: Dimension;
  leafIdentity: string;
  leafAlias: string;
  leafIsTerminalKey: boolean;
}

export interface HierarchyTreeDisplayValue {
  identity: string;
  label: string;
  description: string | null;
  values: unknown[];
}

export interface HierarchyTreeNode {
  id: string;
  levelId: string;
  levelName: string;
  levelOrdinal: number;
  keyValue: unknown;
  description: string | null;
  displayValues: HierarchyTreeDisplayValue[];
  sampleRows: number | null;
  children: HierarchyTreeNode[];
}

export interface HierarchyTree {
  roots: HierarchyTreeNode[];
  captionConflictCount: number;
  sampleSize: number;
  returnedRows: number;
}

export class HierarchyTreePreviewError extends Error {
  readonly code: string;

  constructor(code: string) {
    super(code);
    this.name = "HierarchyTreePreviewError";
    this.code = code;
  }
}

export function quoteSqlIdentifier(identifier: string): string {
  return `"${identifier.replace(/"/g, '""')}"`;
}

function attributeIdentity(attribute: Pick<HierarchyAttributeRef, "id" | "source" | "table_id">): string {
  return `${attribute.source}\u001f${attribute.id}\u001f${attribute.table_id}`;
}

function dimensionIdentity(
  dimension: Dimension,
  source: HierarchyAttributeRef["source"],
): string | null {
  if (source === "physical_column" && dimension.source_column_id) {
    return `${source}\u001f${dimension.source_column_id}\u001f${dimension.source_table_id ?? ""}`;
  }
  if (source === "user_defined_attribute" && dimension.user_defined_attribute_id) {
    return `${source}\u001f${dimension.user_defined_attribute_id}\u001f${dimension.source_table_id ?? ""}`;
  }
  return null;
}

function dimensionForAttribute(
  attribute: HierarchyAttributeRef | null,
  dimensions: Dimension[],
): Dimension | null {
  if (!attribute) return null;
  const exact = dimensions.filter((dimension) =>
    dimensionIdentity(dimension, attribute.source) === attributeIdentity(attribute),
  );
  if (exact.length > 1) throw new HierarchyTreePreviewError("ambiguous_attribute");
  return exact[0] ?? null;
}

function leafConfig(hierarchy: HierarchyDetail): {
  id: string;
  source: HierarchyAttributeRef["source"];
} | null {
  const config = hierarchy.type === "date_embedded"
    ? hierarchy.date_config
    : hierarchy.type === "segment"
      ? hierarchy.segment_config
      : null;
  const id = config?.source_attribute_id;
  const source = config?.source_attribute_source;
  if (
    typeof id !== "string" ||
    (source !== "physical_column" && source !== "user_defined_attribute")
  ) {
    return null;
  }
  return { id, source };
}

function declaredLeafDimension(
  hierarchy: HierarchyDetail,
  levels: HierarchyLevel[],
  dimensions: Dimension[],
  levelDimensions: Dimension[],
): Dimension | null {
  const source = leafConfig(hierarchy);
  if (!source) return levelDimensions[levelDimensions.length - 1] ?? null;

  const candidates = dimensions.filter((dimension) => {
    if (source.source === "physical_column") {
      return dimension.source_column_id === source.id;
    }
    return dimension.user_defined_attribute_id === source.id;
  });
  if (candidates.length === 1) return candidates[0];

  const terminalTableId = levels[levels.length - 1]?.key_attribute?.table_id;
  const sameTable = candidates.filter((dimension) => dimension.source_table_id === terminalTableId);
  return sameTable.length === 1 ? sameTable[0] : null;
}

export function buildHierarchyTreeQueryPlan(
  hierarchy: HierarchyDetail,
  dimensions: Dimension[],
  modelSlug: string,
  sampleSize: number,
  chosenLeafDimensionId?: string | null,
): HierarchyTreeQueryPlan {
  if (!modelSlug.trim()) throw new HierarchyTreePreviewError("model_unavailable");
  if (!Number.isSafeInteger(sampleSize) || sampleSize < MIN_SAMPLE_SIZE) {
    throw new HierarchyTreePreviewError("invalid_sample_size");
  }

  const levels = hierarchy.levels.slice().sort((a, b) => a.ordinal - b.ordinal);
  if (levels.length === 0) throw new HierarchyTreePreviewError("levels_unavailable");

  const boundLevels = levels.map((level) => {
    const key = level.key_attribute;
    const dimension = dimensionForAttribute(key, dimensions);
    if (!key || !dimension) throw new HierarchyTreePreviewError("level_not_published");
    return { key, dimension };
  });

  const defaultLeaf = declaredLeafDimension(hierarchy, levels, dimensions, boundLevels.map(({ dimension }) => dimension));
  const chosenLeaf = chosenLeafDimensionId
    ? dimensions.find((dimension) => dimension.id === chosenLeafDimensionId) ?? null
    : defaultLeaf;
  if (!chosenLeaf) throw new HierarchyTreePreviewError("leaf_required");

  const fieldsByIdentity = new Map<string, TreePreviewField>();
  const addField = (
    dimension: Dimension,
    source: HierarchyAttributeRef["source"],
    tableId: string | null | undefined,
    preferredAlias: string,
  ) => {
    const fieldIdentity = `${source}\u001f${source === "physical_column" ? dimension.source_column_id : dimension.user_defined_attribute_id}\u001f${tableId ?? ""}`;
    const existing = fieldsByIdentity.get(fieldIdentity);
    if (existing) return existing;
    const field = { identity: fieldIdentity, dimension, alias: preferredAlias };
    fieldsByIdentity.set(fieldIdentity, field);
    return field;
  };

  const levelMetadata = levels.map((level, index) => {
    const { key, dimension } = boundLevels[index];
    const keyField = addField(
      dimension,
      key.source,
      key.table_id,
      `level_${index}_key`,
    );
    const displayFields = level.attributes
      .filter((item) => item.role === "display")
      .flatMap((item, displayIndex) => {
        const displayDimension = dimensionForAttribute(item.attribute, dimensions);
        // Captions are optional. The metadata owner has already narrowed this
        // surface; an unavailable caption uses the admitted key, never a wider query.
        if (!displayDimension) return [];
        const displayField = addField(
          displayDimension,
          item.attribute.source,
          item.attribute.table_id,
          `level_${index}_display_${displayIndex}`,
        );
        return [{
          identity: displayField.identity,
          label: displayDimension.display_name || displayDimension.name,
          description: displayDimension.description ?? null,
          alias: displayField.alias,
        }];
      });
    return {
      level,
      keyIdentity: keyField.identity,
      keyAlias: keyField.alias,
      displayFields,
    };
  });

  const leafSource: HierarchyAttributeRef["source"] = chosenLeaf.user_defined_attribute_id
    ? "user_defined_attribute"
    : "physical_column";
  const leafTableId = chosenLeaf.source_table_id;
  const leafIdentity = `${leafSource}\u001f${leafSource === "physical_column" ? chosenLeaf.source_column_id : chosenLeaf.user_defined_attribute_id}\u001f${leafTableId ?? ""}`;
  let leafField = fieldsByIdentity.get(leafIdentity);
  if (!leafField) {
    leafField = addField(chosenLeaf, leafSource, leafTableId, "leaf_node");
  } else {
    leafField.alias = "leaf_node";
  }

  const fields = Array.from(fieldsByIdentity.values());
  const projection = fields
    .map((field) => `${quoteSqlIdentifier(field.dimension.name)} AS ${quoteSqlIdentifier(field.alias)}`)
    .join(", ");
  const outerProjection = fields.map((field) => quoteSqlIdentifier(field.alias)).join(", ");
  const sql = [
    `SELECT ${outerProjection}, COUNT(1) AS ${quoteSqlIdentifier("sample_count")}`,
    `FROM (SELECT ${projection} FROM ${quoteSqlIdentifier(modelSlug)} LIMIT ${sampleSize}) AS ${quoteSqlIdentifier("hierarchy_sample")}`,
    `GROUP BY ${outerProjection}`,
  ].join(" ");

  const aliasByIdentity = new Map(fields.map((field) => [field.identity, field.alias]));
  const finalLevels = levelMetadata.map((item) => ({
    ...item,
    keyAlias: aliasByIdentity.get(item.keyIdentity)!,
    displayFields: item.displayFields.map((display) => ({
      ...display,
      alias: aliasByIdentity.get(display.identity)!,
    })),
  }));

  const terminalKeyIdentity = finalLevels[finalLevels.length - 1].keyIdentity;
  return {
    sql,
    sampleSize,
    fields,
    levels: finalLevels,
    leaf: chosenLeaf,
    leafIdentity,
    leafAlias: aliasByIdentity.get(leafIdentity)!,
    leafIsTerminalKey: leafIdentity === terminalKeyIdentity,
  };
}

function stableValue(value: unknown): string {
  if (value === null) return "null";
  if (value === undefined) return "undefined";
  if (typeof value === "string") return `string:${JSON.stringify(value)}`;
  if (typeof value === "number") {
    return `number:${Object.is(value, -0) ? "-0" : Number.isNaN(value) ? "NaN" : String(value)}`;
  }
  if (typeof value === "boolean") return `boolean:${String(value)}`;
  if (typeof value === "bigint") return `bigint:${String(value)}`;
  if (Array.isArray(value)) return `array:[${value.map(stableValue).join(",")}]`;
  if (typeof value === "object") {
    const entries = Object.entries(value as Record<string, unknown>).sort(([a], [b]) => a.localeCompare(b));
    return `object:{${entries.map(([key, item]) => `${JSON.stringify(key)}:${stableValue(item)}`).join(",")}}`;
  }
  return `${typeof value}:${String(value)}`;
}

export function typedHierarchyValueIdentity(value: unknown): string {
  return stableValue(value);
}

function resultValue(row: Record<string, unknown>, alias: string): unknown {
  if (!Object.prototype.hasOwnProperty.call(row, alias)) {
    throw new HierarchyTreePreviewError("result_column_missing");
  }
  return row[alias];
}

interface MutableTreeNode {
  id: string;
  levelId: string;
  levelName: string;
  levelOrdinal: number;
  keyValue: unknown;
  description: string | null;
  displayValueMaps: Map<string, {
    label: string;
    description: string | null;
    values: Map<string, unknown>;
  }>;
  sampleRows: number | null;
  children: MutableTreeNode[];
  childByIdentity: Map<string, MutableTreeNode>;
}

function addPathNode(
  level: HierarchyLevel,
  keyValue: unknown,
  path: string[],
  siblings: MutableTreeNode[],
  siblingLookup: Map<string, MutableTreeNode>,
): MutableTreeNode {
  const identity = JSON.stringify([level.id, typedHierarchyValueIdentity(keyValue)]);
  path.push(identity);
  let node = siblingLookup.get(identity);
  if (!node) {
    node = {
      id: JSON.stringify(path),
      levelId: level.id,
      levelName: level.name,
      levelOrdinal: level.ordinal,
      keyValue,
      description: level.description ?? null,
      displayValueMaps: new Map(),
      sampleRows: null,
      children: [],
      childByIdentity: new Map(),
    };
    siblingLookup.set(identity, node);
    siblings.push(node);
  }
  return node;
}

function freezeTreeNode(node: MutableTreeNode): HierarchyTreeNode {
  return {
    id: node.id,
    levelId: node.levelId,
    levelName: node.levelName,
    levelOrdinal: node.levelOrdinal,
    keyValue: node.keyValue,
    description: node.description,
    displayValues: Array.from(node.displayValueMaps, ([identity, value]) => ({
      identity,
      label: value.label,
      description: value.description,
      values: Array.from(value.values.values()),
    })),
    sampleRows: node.sampleRows,
    children: node.children.slice().sort((a, b) => compareHierarchyValues(a.keyValue, b.keyValue)).map(freezeTreeNode),
  };
}

export function buildHierarchyTree(
  hierarchy: HierarchyDetail,
  plan: HierarchyTreeQueryPlan,
  rows: Array<Record<string, unknown>>,
): HierarchyTree {
  const roots: MutableTreeNode[] = [];
  const rootByIdentity = new Map<string, MutableTreeNode>();
  for (const row of rows) {
    let siblings = roots;
    let siblingLookup = rootByIdentity;
    const pathIdentity = [hierarchy.id];
    const pathNodes: MutableTreeNode[] = [];

    for (const levelPlan of plan.levels) {
      const keyValue = resultValue(row, levelPlan.keyAlias);
      const node = addPathNode(levelPlan.level, keyValue, pathIdentity, siblings, siblingLookup);

      for (const display of levelPlan.displayFields) {
        const displayValue = resultValue(row, display.alias);
        let displayValues = node.displayValueMaps.get(display.identity);
        if (!displayValues) {
          displayValues = {
            label: display.label,
            description: display.description,
            values: new Map(),
          };
          node.displayValueMaps.set(display.identity, displayValues);
        }
        displayValues.values.set(typedHierarchyValueIdentity(displayValue), displayValue);
      }

      pathNodes.push(node);
      siblings = node.children;
      siblingLookup = node.childByIdentity;
    }

    if (!plan.leafIsTerminalKey) {
      const leafValue = resultValue(row, plan.leafAlias);
      const identityPart = JSON.stringify([
        `leaf:${plan.leaf.id}`,
        typedHierarchyValueIdentity(leafValue),
      ]);
      pathIdentity.push(identityPart);
      let leafNode = siblingLookup.get(identityPart);
      if (!leafNode) {
        leafNode = {
          id: JSON.stringify(pathIdentity),
          levelId: `leaf:${plan.leaf.id}`,
          levelName: plan.leaf.display_name || plan.leaf.name,
          levelOrdinal: plan.levels.length,
          keyValue: leafValue,
          description: plan.leaf.description ?? null,
          displayValueMaps: new Map(),
          sampleRows: null,
          children: [],
          childByIdentity: new Map(),
        };
        siblingLookup.set(identityPart, leafNode);
        siblings.push(leafNode);
      }
      pathNodes.push(leafNode);
    }

    const countValue = Number(resultValue(row, "sample_count"));
    if (!Number.isSafeInteger(countValue) || countValue < 0) {
      throw new HierarchyTreePreviewError("invalid_sample_count");
    }
    const leafNode = pathNodes[pathNodes.length - 1];
    leafNode.sampleRows = (leafNode.sampleRows ?? 0) + countValue;
  }

  return finishHierarchyTree(roots, plan.sampleSize, rows.length);
}

function buildMemberTree(
  hierarchyId: string,
  levels: HierarchyLevel[],
  response: HierarchyPreviewResponse,
): HierarchyTree {
  const roots: MutableTreeNode[] = [];
  const rootByIdentity = new Map<string, MutableTreeNode>();
  for (const member of response.members) {
    const values = member.value_path;
    if (values?.length !== levels.length) {
      throw new HierarchyTreePreviewError("result_column_missing");
    }
    const path = [hierarchyId];
    let siblings = roots;
    let siblingLookup = rootByIdentity;
    for (const [index, level] of levels.entries()) {
      const node = addPathNode(level, values[index], path, siblings, siblingLookup);
      if (index === levels.length - 1 && member.caption) {
        const display = node.displayValueMaps.get(level.id) ?? {
          label: level.name, description: null, values: new Map<string, unknown>(),
        };
        display.values.set(member.caption, member.caption);
        node.displayValueMaps.set(level.id, display);
      }
      siblings = node.children;
      siblingLookup = node.childByIdentity;
    }
  }
  return finishHierarchyTree(roots, response.sample_size, response.members.length);
}

function finishHierarchyTree(roots: MutableTreeNode[], sampleSize: number, returnedRows: number): HierarchyTree {
  const frozenRoots = roots.sort((a, b) => compareHierarchyValues(a.keyValue, b.keyValue)).map(freezeTreeNode);
  let captionConflictCount = 0;
  const inspect = (node: HierarchyTreeNode) => {
    if (node.displayValues.some((display) => new Set(display.values.map((value) =>
      formatValue(blankCaption(value) ? node.keyValue : value, "", ""))).size > 1)) captionConflictCount += 1;
    node.children.forEach(inspect);
  };
  frozenRoots.forEach(inspect);
  return {
    roots: frozenRoots,
    captionConflictCount,
    sampleSize,
    returnedRows,
  };
}

function blankCaption(value: unknown): boolean {
  return value === null || value === undefined || (typeof value === "string" && !value.trim());
}

/** Natural display order only: identities and query sampling stay unchanged. */
export function compareHierarchyValues(a: unknown, b: unknown): number {
  if (typeof a === "number" && typeof b === "number") return a - b;
  if (typeof a === "boolean" && typeof b === "boolean") return Number(a) - Number(b);
  if (a === null || a === undefined) return b === null || b === undefined ? 0 : -1;
  if (b === null || b === undefined) return 1;
  return String(a).localeCompare(String(b), "en", { numeric: true })
    || typedHierarchyValueIdentity(a).localeCompare(typedHierarchyValueIdentity(b));
}

function previewIssue(error: unknown): { key: string; detail: string } {
  const detail = extractApiError(error, "");
  if (error instanceof HierarchyTreePreviewError) return { key: `hierarchyTree.errors.${error.code}`, detail };
  const status = (error as { response?: { status?: number } } | null)?.response?.status;
  return { key: status === 403 ? "hierarchyTree.errors.access_denied"
    : status === 401 ? "hierarchyTree.errors.sign_in"
    : status === 404 ? "hierarchyTree.publishedMetadataUnavailable"
    : "hierarchyTree.errors.execution_failed", detail };
}

function branchIds(nodes: HierarchyTreeNode[]): string[] {
  return nodes.flatMap((node) => node.children.length ? [node.id, ...branchIds(node.children)] : []);
}

function formatValue(value: unknown, nullLabel: string, emptyLabel: string): string {
  if (value === null || value === undefined) return nullLabel;
  if (value === "") return emptyLabel;
  if (typeof value === "string") return value === nullLabel || value === emptyLabel ? JSON.stringify(value) : value;
  if (typeof value === "object") {
    try {
      return JSON.stringify(value);
    } catch {
      return String(value);
    }
  }
  return String(value);
}

function nodeCaption(node: HierarchyTreeNode, nullLabel: string, emptyLabel: string): string {
  const captions = node.displayValues
    .map((display) => display.values.filter((value) => !blankCaption(value))
      .map((value) => formatValue(value, nullLabel, emptyLabel)).join(" / "))
    .filter(Boolean);
  return captions.length > 0 ? captions.join(" · ") : formatValue(node.keyValue, nullLabel, emptyLabel);
}

interface OutputState {
  signature: string;
  tree: HierarchyTree | null;
  error: string | null;
  diagnostic?: string;
  cancelled: boolean;
  rowSecurityDenied: boolean;
  truncation?: { rowLimit: number | null };
}

interface Props {
  projectId: string;
  modelId: string;
  hierarchyId: string;
}

export default function HierarchyTreePreview({ projectId, modelId, hierarchyId }: Props) {
  const t = useT();
  const queryClient = useQueryClient();
  const modelQuery = useModel(projectId, modelId);
  const leafControlId = useId();
  const leafLabelId = useId();
  const availability = useTargetAvailability(projectId, modelId, {query: true});
  const working = availability.working;
  const { personaId, setPersonaId } = working;
  const [sampleSizeText, setSampleSizeText] = useState(String(DEFAULT_SAMPLE_SIZE));
  const [leafChoice, setLeafChoice] = useState(DEFAULT_LEAF);
  const [output, setOutput] = useState<OutputState | null>(null);
  const [runningSignature, setRunningSignature] = useState<string | null>(null);
  const [expandedNodeIds, setExpandedNodeIds] = useState<Set<string>>(new Set());
  const [focusedNodeId, setFocusedNodeId] = useState<string | null>(null);
  const [versionRetryGuidance, setVersionRetryGuidance] = useState(false);
  const [search, setSearch] = useState("");
  const [showDetails, setShowDetails] = useState(false);
  const treeDomId = useId();
  const runRef = useRef<{ controller: AbortController; signature: string } | null>(null);
  const treeRef = useRef<HTMLUListElement | null>(null);
  const sampleSize = Number(sampleSizeText);
  const positiveSampleSize = Number.isSafeInteger(sampleSize) && sampleSize >= MIN_SAMPLE_SIZE;
  const deployedVersionId = modelQuery.data?.deployed_version_id ?? null;
  const modelQueryKey = ["models", projectId, modelId] as const;
  const hierarchyQueryKey = [
    "hierarchy-tree-definition", projectId, modelId, hierarchyId, personaId, deployedVersionId, working.scope,
  ] as const;
  const dimensionsQueryKey = [
    "hierarchy-tree-dimensions", projectId, modelId, personaId, deployedVersionId, working.scope,
  ] as const;

  const hierarchyQuery = useQuery({
    queryKey: hierarchyQueryKey,
    queryFn: ({ signal }) => hierarchiesApi.get(projectId, modelId, hierarchyId, {
      ...working.scope,
      personaId,
      deployedOnly: true,
      signal,
    }),
    enabled: !!projectId && !!modelId && !!hierarchyId && !!deployedVersionId && working.ready,
    retry: false,
  });
  const hasRedactedKeys = hierarchyQuery.data?.levels.some((level) => !level.key_attribute) ?? false;
  const dimensionsQuery = useQuery({
    queryKey: dimensionsQueryKey,
    queryFn: ({ signal }) => dimensionsApi.list(projectId, modelId, signal, {
      ...working.scope,
      personaId,
      deployedOnly: true,
    }),
    enabled: !!projectId && !!modelId && !!deployedVersionId && working.ready,
    retry: false,
  });

  // A stable empty list while loading, so the plan below is not recomputed
  // on every render (Bug-10861).
  const dimensions = useMemo(() => dimensionsQuery.data ?? [], [dimensionsQuery.data]);
  const levels = useMemo(
    () => (hierarchyQuery.data?.levels ?? []).slice().sort((a, b) => a.ordinal - b.ordinal),
    [hierarchyQuery.data],
  );
  const modelSlug = modelQuery.data?.slug ?? "";
  const planState = useMemo(() => {
    const memberPlan = { plan: null, errorCode: null, defaultLeaf: null, memberPreview: true };
    if (hasRedactedKeys) return memberPlan;
    if (!hierarchyQuery.data || !dimensionsQuery.data || !modelSlug) {
      return {
        plan: null as HierarchyTreeQueryPlan | null,
        errorCode: null as string | null,
        defaultLeaf: null as Dimension | null,
        memberPreview: false,
      };
    }
    let defaultLeaf: Dimension | null = null;
    try {
      const levelDimensions = levels.map((level) => dimensionForAttribute(level.key_attribute, dimensions));
      if (levelDimensions.includes(null)) return memberPlan;
      if (levels.length > 0 && levelDimensions.every((item): item is Dimension => item !== null)) {
        defaultLeaf = declaredLeafDimension(
          hierarchyQuery.data,
          levels,
          dimensions,
          levelDimensions,
        );
      }
      if (!positiveSampleSize) return { plan: null, errorCode: null, defaultLeaf, memberPreview: false };
      const effectiveLeafId = leafChoice === DEFAULT_LEAF ? defaultLeaf?.id : leafChoice;
      return {
        plan: buildHierarchyTreeQueryPlan(
          hierarchyQuery.data,
          dimensionsQuery.data,
          modelSlug,
          sampleSize,
          effectiveLeafId,
        ),
        errorCode: null,
        defaultLeaf,
        memberPreview: false,
      };
    } catch (error) {
      return {
        plan: null,
        errorCode: error instanceof HierarchyTreePreviewError ? error.code : "preview_unavailable",
        defaultLeaf,
        memberPreview: false,
      };
    }
  }, [
    dimensions,
    dimensionsQuery.data,
    hasRedactedKeys,
    hierarchyQuery.data,
    leafChoice,
    levels,
    modelSlug,
    sampleSize,
    positiveSampleSize,
  ]);
  const { memberPreview } = planState;
  const resultSettings = useQuery({
    queryKey: ["model-settings", projectId, modelId],
    queryFn: () => modelSettingsApi.list(projectId, modelId),
    enabled: !!planState.plan && working.ready,
    retry: false,
  });
  const rowCap = resultSettings.data?.items.find(({ key }) => key === "result.max_rows")?.effective_value;
  // Grouping cannot return more rows than the inner sample. Reserve lookahead only for oversized samples.
  const rowLimit = typeof rowCap === "number" && Number.isSafeInteger(rowCap) && rowCap > 1 && sampleSize > rowCap
    ? rowCap - 1
    : undefined;
  const minSampleSize = memberPreview ? MIN_MEMBER_SAMPLE_SIZE : MIN_SAMPLE_SIZE;
  const validSampleSize = positiveSampleSize && sampleSize >= minSampleSize;
  const signature = JSON.stringify([
    projectId, modelId, hierarchyId, working.contextKey, working.ready, personaId,
    sampleSizeText, memberPreview, memberPreview ? null : leafChoice, deployedVersionId,
  ]);
  const defaultLeaf = planState.defaultLeaf;
  const effectiveLeafId = leafChoice === DEFAULT_LEAF ? defaultLeaf?.id : leafChoice;
  const errorCode = planState.errorCode;

  useEffect(() => {
    if (runRef.current && runRef.current.signature !== signature) {
      runRef.current.controller.abort();
      runRef.current = null;
    }
    setOutput((current) => current?.signature === signature ? current : null);
    setRunningSignature((current) => current === signature ? current : null);
    setExpandedNodeIds(new Set());
    setFocusedNodeId(null);
    setSearch("");
  }, [signature]);

  useEffect(() => () => {
    runRef.current?.controller.abort();
    runRef.current = null;
  }, []);

  const currentOutput = output?.signature === signature ? output : null;
  const isRunning = runningSignature === signature;
  const metadataLoading = modelQuery.isLoading ||
    modelQuery.isFetching ||
    resultSettings.isLoading ||
    (!!deployedVersionId && (hierarchyQuery.isFetching || (!hasRedactedKeys && dimensionsQuery.isFetching)));
  const hierarchyError = modelQuery.error || hierarchyQuery.error || (!hasRedactedKeys && dimensionsQuery.error);
  const leafRequired = Boolean(
    hierarchyQuery.data && levels.length > 0 && !defaultLeaf && errorCode === "leaf_required",
  );

  function invalidatePreviewMetadata() {
    void queryClient.invalidateQueries({ queryKey: modelQueryKey });
    void queryClient.invalidateQueries({ queryKey: hierarchyQueryKey });
    void queryClient.invalidateQueries({ queryKey: dimensionsQueryKey });
  }

  const allowed = availability.allows("hierarchy", hierarchyId) &&
    (memberPreview || availability.allows("dimension", effectiveLeafId));
  const canRun = working.ready && allowed && (memberPreview || !!planState.plan) &&
    validSampleSize && !metadataLoading && !hierarchyError && !isRunning;

  async function runPreview() {
    if (!canRun || !hierarchyQuery.data || !deployedVersionId) return;
    runRef.current?.controller.abort();
    const controller = new AbortController();
    const requestSignature = signature;
    runRef.current = { controller, signature: requestSignature };
    setRunningSignature(requestSignature);
    setOutput(null);
    setVersionRetryGuidance(false);

    try {
      availability.assertAvailable("hierarchy", hierarchyId);
      let tree: HierarchyTree | null = null;
      let rowSecurityDenied = false;
      let truncation: OutputState["truncation"];
      if (memberPreview) {
        const response = await hierarchiesApi.preview(projectId, modelId, hierarchyId, {
          sample_size: sampleSize, expand_level: levels.length - 1,
          include_key_path: true, include_level_counts: false,
        }, { ...working.scope, personaId, deployedVersionId }, controller.signal);
        if (runRef.current?.controller !== controller) return;
        availability.assertCurrent(working.contextKey);
        if (response.warnings.some(({ type }) => type === "preview_query_failed")) {
          throw new HierarchyTreePreviewError("execution_failed");
        }
        rowSecurityDenied = response.warnings.some(({ type }) => type === "row_security_denied_all");
        if (!rowSecurityDenied) tree = buildMemberTree(hierarchyId, levels, response);
      } else if (planState.plan) {
        const request = { model_id: modelId, raw_query: planState.plan.sql, protocol: "jdbc" as const, ...working.request };
        if (availability.scoped) {
          const verdict = await queryRouterApiClient.validate(request, personaId);
          if (runRef.current?.controller !== controller) return;
          availability.assertCurrent(working.contextKey);
          if (verdict?.ok !== true) throw new Error(verdict?.errors?.join("; ") || t("workingTarget.unavailable"));
        }
        const response = await queryRouterApiClient.execute(
          rowLimit === undefined ? request : { ...request, row_limit: rowLimit },
          personaId,
          controller.signal,
        );
        if (runRef.current?.controller !== controller) return;
        rowSecurityDenied = rowSecurityDeniedAll(response);
        if (!rowSecurityDenied) {
          if (response.executed_deployed_version_id !== deployedVersionId) {
            setVersionRetryGuidance(true);
            invalidatePreviewMetadata();
            return;
          }
          tree = buildHierarchyTree(hierarchyQuery.data, planState.plan, response.rows);
          if (response.truncated) truncation = { rowLimit: response.row_limit ?? null };
        }
      }
      setOutput({
        signature: requestSignature,
        tree,
        error: null,
        cancelled: false,
        rowSecurityDenied,
        truncation,
      });
      setExpandedNodeIds(new Set(tree?.roots.map((node) => node.id)));
      setFocusedNodeId(tree?.roots[0]?.id ?? null);
    } catch (error) {
      if (runRef.current?.controller !== controller) return;
      if (memberPreview && (error as { response?: { status?: number } } | null)?.response?.status === 409) {
        setVersionRetryGuidance(true);
        invalidatePreviewMetadata();
        return;
      }
      const issue = previewIssue(error);
      setOutput({
        signature: requestSignature,
        tree: null,
        error: t(issue.key),
        diagnostic: issue.detail,
        cancelled: false,
        rowSecurityDenied: false,
      });
    } finally {
      if (runRef.current?.controller === controller) {
        runRef.current = null;
        setRunningSignature(null);
      }
    }
  }

  function cancelPreview() {
    if (!runRef.current) return;
    const requestSignature = runRef.current.signature;
    runRef.current.controller.abort();
    runRef.current = null;
    setRunningSignature(null);
    setOutput({
      signature: requestSignature,
      tree: null,
      error: null,
      cancelled: true,
      rowSecurityDenied: false,
    });
  }

  function toggleNode(nodeId: string) {
    setExpandedNodeIds((current) => {
      const next = new Set(current);
      if (next.has(nodeId)) next.delete(nodeId);
      else next.add(nodeId);
      return next;
    });
  }

  function focusRelative(current: HTMLElement, offset: number) {
    const items = Array.from(treeRef.current?.querySelectorAll<HTMLElement>('[role="treeitem"]') ?? []);
    const index = items.indexOf(current);
    const target = items[index + offset];
    if (target) target.focus();
  }

  function handleTreeKeyDown(
    event: KeyboardEvent<HTMLElement>,
    node: HierarchyTreeNode,
  ) {
    const hasChildren = node.children.length > 0;
    const isExpanded = expandedNodeIds.has(node.id);
    if (event.key === "ArrowDown") {
      event.preventDefault();
      focusRelative(event.currentTarget, 1);
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      focusRelative(event.currentTarget, -1);
    } else if (event.key === "Home" || event.key === "End") {
      event.preventDefault();
      const items = treeRef.current?.querySelectorAll<HTMLElement>('[role="treeitem"]');
      const target = event.key === "Home" ? items?.[0] : items?.[items.length - 1];
      target?.focus();
    } else if (event.key === "ArrowRight" && hasChildren) {
      event.preventDefault();
      if (!isExpanded) {
        toggleNode(node.id);
      } else {
        const child = event.currentTarget.parentElement?.querySelector<HTMLElement>(
          ':scope > ul[role="group"] [role="treeitem"]',
        );
        child?.focus();
      }
    } else if (event.key === "ArrowLeft") {
      if (hasChildren && isExpanded) {
        event.preventDefault();
        toggleNode(node.id);
      } else {
        event.preventDefault();
        const currentList = event.currentTarget.parentElement?.parentElement;
        if (currentList?.getAttribute("role") === "group") {
          currentList.parentElement?.querySelector<HTMLElement>(":scope > [role=treeitem]")?.focus();
        }
      }
    } else if ((event.key === "Enter" || event.key === " ") && hasChildren) {
      event.preventDefault();
      toggleNode(node.id);
    }
  }

  function renderNode(
    node: HierarchyTreeNode,
    ancestors: HierarchyTreeNode[],
    position: number,
    setSize: number,
  ) {
    const hasChildren = node.children.length > 0;
    const expanded = expandedNodeIds.has(node.id);
    const caption = nodeCaption(node, t("hierarchyTree.nullValue"), t("hierarchyTree.emptyValue"));
    const path = [...ancestors, node]
      .map((item) => nodeCaption(item, t("hierarchyTree.nullValue"), t("hierarchyTree.emptyValue")))
      .join(" › ");
    return (
      <Box component="li" role="none" key={node.id} sx={{ listStyle: "none" }}>
        <Box
          component="div"
          role="treeitem"
          tabIndex={focusedNodeId === node.id || (!focusedNodeId && position === 0) ? 0 : -1}
          aria-level={ancestors.length + 1}
          aria-posinset={position + 1}
          aria-setsize={setSize}
          aria-expanded={hasChildren ? expanded : undefined}
          aria-owns={hasChildren && expanded ? `${treeDomId}-${nodeDomIds.get(node.id)}-children` : undefined}
          aria-label={`${node.levelName}: ${caption}`}
          title={path}
          onFocus={() => setFocusedNodeId(node.id)}
          onClick={() => hasChildren && toggleNode(node.id)}
          onKeyDown={(event) => handleTreeKeyDown(event, node)}
          sx={{
            display: "block",
            width: "100%",
            border: 0,
            borderRadius: 1,
            bgcolor: "transparent",
            color: "text.primary",
            cursor: hasChildren ? "pointer" : "default",
            textAlign: "left",
            px: 1,
            py: 0.375,
            "&:hover": { bgcolor: "action.hover" },
            "&:focus-visible": { outline: "2px solid", outlineColor: "primary.main", outlineOffset: 1 },
          }}
        >
          <Stack direction="row" alignItems="center" spacing={0.75} sx={{ minWidth: 0 }}>
            <Box component="span" sx={{ width: 20, display: "inline-flex", flexShrink: 0 }}>
              {hasChildren
                ? expanded ? <ExpandMoreIcon fontSize="small" /> : <ChevronRightIcon fontSize="small" />
                : null}
            </Box>
            <Tooltip title={node.description ?? ""} disableHoverListener={!node.description}>
              <Box
                component="span"
                sx={{
                  borderRadius: 1,
                  px: 0.75,
                  py: 0.25,
                  bgcolor: "action.selected",
                  color: "text.secondary",
                  fontSize: 11,
                  whiteSpace: "nowrap",
                }}
              >
                {node.levelOrdinal + 1}. {node.levelName}
              </Box>
            </Tooltip>
            <Typography component="span" variant="body2" fontWeight={600} noWrap sx={{ minWidth: 0 }}>
              {caption}
            </Typography>
            {showDetails && <Typography component="span" variant="caption" color="text.secondary" noWrap>
              {t("hierarchyTree.keyLabel")}: {formatValue(node.keyValue, t("hierarchyTree.nullValue"), t("hierarchyTree.emptyValue"))}
            </Typography>}
            {node.sampleRows !== null ? (
              <Box
                component="span"
                sx={{ ml: "auto", color: "text.secondary", fontSize: 11, whiteSpace: "nowrap" }}
              >
                {t("hierarchyTree.sampleRows", { count: node.sampleRows })}
              </Box>
            ) : null}
          </Stack>
          {showDetails && node.description ? (
            <Typography component="span" variant="caption" color="text.secondary" display="block" sx={{ pl: 3.5 }}>
              <bdi>{node.description}</bdi>
            </Typography>
          ) : null}
          {showDetails && node.displayValues.length > 0 ? (
            <Stack direction="row" gap={1} flexWrap="wrap" sx={{ pl: 3.5 }}>
              {node.displayValues.map((display) => (
                <Tooltip key={display.identity} title={display.description ?? ""} disableHoverListener={!display.description}>
                  <Typography component="span" variant="caption" color="text.secondary">
                    {display.label}: {display.values
                      .map((value) => formatValue(value, t("hierarchyTree.nullValue"), t("hierarchyTree.emptyValue")))
                      .join(" / ")}
                  </Typography>
                </Tooltip>
              ))}
            </Stack>
          ) : null}
          {showDetails && <Typography component="span" variant="caption" color="text.disabled" display="block" sx={{ pl: 3.5 }}>
            {t("hierarchyTree.pathLabel")}: {path}
          </Typography>}
        </Box>
        {hasChildren && expanded ? (
          <Box component="ul" role="group" id={`${treeDomId}-${nodeDomIds.get(node.id)}-children`} sx={{ listStyle: "none", pl: 2.5, ml: 1, borderLeft: "1px solid", borderColor: "divider", m: 0 }}>
            {node.children.map((child, index) => renderNode(child, [...ancestors, node], index, node.children.length))}
          </Box>
        ) : null}
      </Box>
    );
  }

  const currentTree = currentOutput?.tree ?? null;
  const visibleRoots = useMemo(() => {
    const term = search.trim().toLocaleLowerCase();
    const filter = (nodes: HierarchyTreeNode[]): HierarchyTreeNode[] => nodes.flatMap((node) => {
      const children = filter(node.children);
      const text = [node.levelName, formatValue(node.keyValue, t("hierarchyTree.nullValue"), t("hierarchyTree.emptyValue")),
        ...node.displayValues.flatMap((display) => display.values.map(String))].join(" ").toLocaleLowerCase();
      return text.includes(term) ? [node] : children.length ? [{ ...node, children }] : [];
    });
    return term ? filter(currentTree?.roots ?? []) : currentTree?.roots ?? [];
  }, [currentTree, search, t]);
  const nodeDomIds = useMemo(() => {
    const ids = new Map<string, number>();
    const visit = (nodes: HierarchyTreeNode[]) => nodes.forEach((node) => { ids.set(node.id, ids.size); visit(node.children); });
    visit(visibleRoots);
    return ids;
  }, [visibleRoots]);
  useEffect(() => {
    setExpandedNodeIds(new Set(search.trim() ? branchIds(visibleRoots) : visibleRoots.map((node) => node.id)));
    setFocusedNodeId(visibleRoots[0]?.id ?? null);
  }, [search, visibleRoots]);
  const metadataIssue = hierarchyError ? previewIssue(hierarchyError) : null;
  const notice: { severity: "info" | "warning" | "error"; message: string; detail?: string; retryMetadata?: boolean } | null =
    metadataLoading ? null
    : metadataIssue ? { severity: "error", message: t(metadataIssue.key), detail: metadataIssue.detail, retryMetadata: true }
    : !deployedVersionId ? { severity: "info", message: t("hierarchyTree.deployFirst") }
    : !working.ready ? { severity: "info", message: t("hierarchyTree.chooseContext") }
    : errorCode ? { severity: errorCode === "leaf_required" ? "info" : "error", message:
      errorCode === "leaf_required" ? t(effectiveLeafId ? "hierarchyTree.errors.leaf_unavailable" : "hierarchyTree.leafRequiredHelp")
        : t(`hierarchyTree.errors.${errorCode}`) }
    : !allowed
      ? { severity: "warning", message: t("hierarchyTree.errors.access_denied") }
    : currentOutput?.error ? { severity: "error", message: currentOutput.error, detail: currentOutput.diagnostic }
    : currentOutput?.rowSecurityDenied ? { severity: "warning", message: t("query.rowSecurityDeniedBody") }
    : versionRetryGuidance ? { severity: "warning", message: t("hierarchyTree.executionVersionRetry") }
    : currentOutput?.cancelled ? { severity: "info", message: t("hierarchyTree.cancelled") }
    : null;
  const leafSelectValue = leafChoice === DEFAULT_LEAF
    ? defaultLeaf ? DEFAULT_LEAF : ""
    : leafChoice;

  return (
    <Box sx={{ pt: 1.25 }}>
      <Stack direction="row" alignItems="center" spacing={1} sx={{ mb: 1 }}>
        <AccountTreeOutlinedIcon color="primary" fontSize="small" />
        <Typography variant="subtitle2" fontWeight={700}>
          {t("hierarchyTree.title")}
        </Typography>
        {hierarchyQuery.data?.type ? (
          <Box component="span" sx={{ ml: "auto", color: "text.secondary", fontSize: 11 }}>
            {hierarchyQuery.data.type.replace(/_/g, " ")}
          </Box>
        ) : null}
      </Stack>

      <Stack direction="row" alignItems="flex-start" gap={1} flexWrap="wrap" sx={{ mb: 1.25 }}>
        <TextField
          size="small"
          type="number"
          label={t(memberPreview ? "hierarchyTree.memberSampleSizeLabel" : "hierarchyTree.sampleSizeLabel")}
          value={sampleSizeText}
          onChange={(event) => setSampleSizeText(event.target.value)}
          inputProps={{ min: minSampleSize, step: 1 }}
          error={!validSampleSize}
          helperText={!validSampleSize ? t(memberPreview ? "hierarchyTree.memberSampleSizeHelp" : "hierarchyTree.sampleSizeHelp", { min: minSampleSize }) : " "}
          sx={{ width: 150 }}
        />
        <Button
          size="small"
          variant="contained"
          startIcon={isRunning ? <CircularProgress size={15} color="inherit" /> : <RefreshIcon />}
          onClick={() => void runPreview()}
          disabled={!canRun}
        >
          {isRunning ? t("hierarchyTree.running") : t("hierarchyTree.run")}
        </Button>
        {isRunning ? (
          <Button size="small" color="inherit" startIcon={<CancelOutlinedIcon />} onClick={cancelPreview}>
            {t("hierarchyTree.cancel")}
          </Button>
        ) : null}
      </Stack>

      <Box component="details" open={leafRequired} sx={{ mb: 1.25 }}>
        <Box component="summary" sx={{ cursor: "pointer", color: "text.secondary", typography: "body2", mb: 1 }}>
          {t(memberPreview ? "hierarchyTree.memberSettings" : "hierarchyTree.settings")}
        </Box>
        <Stack direction="row" gap={1} flexWrap="wrap" sx={{ pt: 0.5 }}>
        <PersonaPicker
          projectId={projectId}
          modelId={modelId}
          value={personaId}
          onChange={setPersonaId}
          factGroupValue={working.factGroupId}
          onFactGroupChange={working.setFactGroupId}
          principalKey={working.scope.principalKey}
          disabled={!working.scope.principalKey}
          forAudience={false}
          label={t("hierarchyTree.personaLabel")}
        />
        {hierarchyQuery.data && dimensionsQuery.data && !memberPreview ? (
          <FormControl size="small" sx={{ minWidth: 230 }} error={leafRequired && !effectiveLeafId}>
            <InputLabel id={leafLabelId} htmlFor={leafControlId}>
              {t("hierarchyTree.leafLabel")}
            </InputLabel>
            <Select
              id={leafControlId}
              labelId={leafLabelId}
              label={t("hierarchyTree.leafLabel")}
              value={leafSelectValue}
              onChange={(event) => setLeafChoice(String(event.target.value))}
              renderValue={(value) => {
                if (value === DEFAULT_LEAF && defaultLeaf) {
                  return t("hierarchyTree.declaredLeaf", { name: defaultLeaf.display_name || defaultLeaf.name });
                }
                const selected = dimensions.find((dimension) => dimension.id === value);
                return selected?.display_name || selected?.name || t("hierarchyTree.chooseLeaf");
              }}
            >
              {defaultLeaf ? (
                <MenuItem value={DEFAULT_LEAF}>
                  {t("hierarchyTree.declaredLeaf", { name: defaultLeaf.display_name || defaultLeaf.name })}
                </MenuItem>
              ) : null}
              {dimensions.map((dimension) => (
                <MenuItem key={dimension.id} value={dimension.id} disabled={!availability.allows("dimension", dimension.id)} title={availability.reason("dimension", dimension.id)}>
                  {dimension.display_name || dimension.name}
                </MenuItem>
              ))}
            </Select>
          </FormControl>
        ) : null}
        </Stack>
        <Typography variant="caption" color="text.secondary">{t(memberPreview ? "hierarchyTree.memberGovernedInfo" : "hierarchyTree.governedInfo")}</Typography>
      </Box>
      {metadataLoading ? (
        <Box sx={{ display: "flex", justifyContent: "center", py: 3 }}>
          <CircularProgress size={22} aria-label={t("hierarchyTree.loading")} />
        </Box>
      ) : null}
      {notice ? <Alert severity={notice.severity} sx={{ mb: 1 }}
        action={notice.retryMetadata ? <Button color="inherit" size="small" onClick={invalidatePreviewMetadata}>{t("common.retry")}</Button> : undefined}>
        {currentOutput?.rowSecurityDenied ? <AlertTitle>{t("query.rowSecurityDeniedTitle")}</AlertTitle> : null}
        {notice.message}
        {notice.detail ? <Box component="details" sx={{ mt: 0.75 }}>
          <Box component="summary" sx={{ cursor: "pointer" }}>{t("hierarchyTree.diagnostics")}</Box>
          <Box component="pre" sx={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere", fontSize: 11 }}>{notice.detail}</Box>
        </Box> : null}
      </Alert> : null}
      {currentOutput?.truncation && (
        <Alert severity="warning" sx={{ mb: 1 }}>
          {currentOutput.truncation.rowLimit === null
            ? t("hierarchyTree.truncated")
            : t("hierarchyTree.truncatedWithLimit", { limit: currentOutput.truncation.rowLimit })}
        </Alert>
      )}
      {currentTree?.captionConflictCount ? (
        <Alert severity="warning" sx={{ mb: 1 }}>
          {t("hierarchyTree.captionConflicts", { count: currentTree.captionConflictCount })}
        </Alert>
      ) : null}
      {currentTree && currentTree.roots.length === 0 ? (
        <Alert severity="info" sx={{ mb: 1 }}>
          {t("hierarchyTree.empty")}
        </Alert>
      ) : null}
      {currentTree && currentTree.roots.length > 0 ? (
        <>
          <Typography variant="caption" color="text.secondary" display="block" sx={{ mb: 0.5 }}>
            {t(memberPreview ? "hierarchyTree.memberSampleSummary" : "hierarchyTree.sampleSummary", {
              count: currentTree.returnedRows,
              sampleSize: currentTree.sampleSize,
              groups: currentTree.returnedRows,
            })}
          </Typography>
          <Stack direction="row" gap={0.5} alignItems="center" flexWrap="wrap" sx={{ mb: 0.75 }}>
            <TextField size="small" type="search" label={t("hierarchyTree.search")} value={search}
              onChange={(event) => setSearch(event.target.value)} sx={{ flex: 1, minWidth: 150 }} />
            <Button size="small" onClick={() => setExpandedNodeIds(new Set(branchIds(visibleRoots)))}>{t("hierarchyTree.expandAll")}</Button>
            <Button size="small" onClick={() => { setExpandedNodeIds(new Set()); setFocusedNodeId(visibleRoots[0]?.id ?? null); }}>{t("hierarchyTree.collapseAll")}</Button>
            <Button size="small" aria-pressed={showDetails} onClick={() => setShowDetails((current) => !current)}>{t("hierarchyTree.details")}</Button>
          </Stack>
          {search.trim() && !visibleRoots.length ? <Typography variant="body2" sx={{ p: 2 }}>{t("hierarchyTree.noMatches")}</Typography> : null}
          <Paper variant="outlined" sx={{ maxHeight: "60vh", minHeight: 220, overflow: "auto", p: 0.75 }}>
            <Box
              component="ul"
              role="tree"
              aria-label={t("hierarchyTree.treeLabel", { name: hierarchyQuery.data?.name ?? "" })}
              aria-busy={isRunning}
              ref={treeRef}
              sx={{ listStyle: "none", p: 0, m: 0 }}
            >
              {visibleRoots.map((node, index) => renderNode(node, [], index, visibleRoots.length))}
            </Box>
          </Paper>
        </>
      ) : null}
    </Box>
  );
}
