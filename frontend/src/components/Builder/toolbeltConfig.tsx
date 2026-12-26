import CableOutlinedIcon from "@mui/icons-material/CableOutlined";
import TableChartOutlinedIcon from "@mui/icons-material/TableChartOutlined";
import JoinInnerOutlinedIcon from "@mui/icons-material/JoinInnerOutlined";
import LabelOutlinedIcon from "@mui/icons-material/LabelOutlined";
import AccountTreeOutlinedIcon from "@mui/icons-material/AccountTreeOutlined";
import FunctionsOutlinedIcon from "@mui/icons-material/FunctionsOutlined";
import WorkspacesOutlinedIcon from "@mui/icons-material/WorkspacesOutlined";
import LayersOutlinedIcon from "@mui/icons-material/LayersOutlined";
import DatasetOutlinedIcon from "@mui/icons-material/DatasetOutlined";
import DataObjectOutlinedIcon from "@mui/icons-material/DataObjectOutlined";
import GroupOutlinedIcon from "@mui/icons-material/GroupOutlined";
import LockOutlinedIcon from "@mui/icons-material/LockOutlined";
import MenuBookOutlinedIcon from "@mui/icons-material/MenuBookOutlined";
import TranslateOutlinedIcon from "@mui/icons-material/TranslateOutlined";
import StyleOutlinedIcon from "@mui/icons-material/StyleOutlined";
import VerifiedOutlinedIcon from "@mui/icons-material/VerifiedOutlined";
import SchemaOutlinedIcon from "@mui/icons-material/SchemaOutlined";
import QueryStatsOutlinedIcon from "@mui/icons-material/QueryStatsOutlined";
import DeviceHubOutlinedIcon from "@mui/icons-material/DeviceHubOutlined";
import DifferenceOutlinedIcon from "@mui/icons-material/DifferenceOutlined";
import ApiOutlinedIcon from "@mui/icons-material/ApiOutlined";
import BookmarkBorderOutlinedIcon from "@mui/icons-material/BookmarkBorderOutlined";
import TuneOutlinedIcon from "@mui/icons-material/TuneOutlined";
import ScheduleOutlinedIcon from "@mui/icons-material/ScheduleOutlined";
import EditNoteOutlinedIcon from "@mui/icons-material/EditNoteOutlined";
import DescriptionOutlinedIcon from "@mui/icons-material/DescriptionOutlined";
import NotificationsNoneOutlinedIcon from "@mui/icons-material/NotificationsNoneOutlined";
import MonitorHeartOutlinedIcon from "@mui/icons-material/MonitorHeartOutlined";
import StorageOutlinedIcon from "@mui/icons-material/StorageOutlined";
import DatasetLinkedOutlinedIcon from "@mui/icons-material/DatasetLinkedOutlined";
import SpeedOutlinedIcon from "@mui/icons-material/SpeedOutlined";
import ShieldOutlinedIcon from "@mui/icons-material/ShieldOutlined";
import PolicyOutlinedIcon from "@mui/icons-material/PolicyOutlined";
import HubOutlinedIcon from "@mui/icons-material/HubOutlined";
import OutputOutlinedIcon from "@mui/icons-material/OutputOutlined";
import type { SvgIconComponent } from "@mui/icons-material";
import type { PanelId } from "../../store/builderStore";

/**
 * The one definition of the Model Builder tools and how the toolbelt groups
 * them. The toolbelt and the Ctrl+K search both read it, so a tool added here
 * appears in both. Icons follow the redesign icon map (Outlined set only).
 */
export interface ToolDef {
  panel: PanelId;
  labelKey: string;
  Icon: SvgIconComponent;
  requiresModelPolicyAccess?: boolean;
  requiresProjectModeller?: boolean;
}

export interface ToolAccess {
  canReadModelPolicy: boolean;
  canReadConnections: boolean;
}

export function isToolVisible(tool: ToolDef, access: ToolAccess): boolean {
  return (!tool.requiresModelPolicyAccess || access.canReadModelPolicy)
    && (!tool.requiresProjectModeller || access.canReadConnections);
}

export interface ToolGroupDef {
  id: string;
  labelKey: string;
  Icon: SvgIconComponent;
  tools: ToolDef[];
}

export type RailEntry =
  | { kind: "group"; group: ToolGroupDef }
  | { kind: "tool"; tool: ToolDef }
  | { kind: "divider"; id: string };

const tool = (panel: PanelId, labelKey: string, Icon: SvgIconComponent): ToolDef =>
  ({ panel, labelKey, Icon });

const group = (id: string, labelKey: string, Icon: SvgIconComponent, tools: ToolDef[]): RailEntry =>
  ({ kind: "group", group: { id, labelKey, Icon, tools } });

export const RAIL_ENTRIES: RailEntry[] = [
  group("data-sources", "toolbelt.groups.dataSources", StorageOutlinedIcon, [
    { ...tool("connections", "panels.connections", CableOutlinedIcon), requiresProjectModeller: true },
    { ...tool("sources", "panels.sourcesTargets", TableChartOutlinedIcon), requiresModelPolicyAccess: true },
  ]),
  group("data-model", "toolbelt.groups.dataModel", DatasetLinkedOutlinedIcon, [
    { ...tool("joins", "panels.joins", JoinInnerOutlinedIcon), requiresModelPolicyAccess: true },
    tool("dimensions", "panels.dimensions", LabelOutlinedIcon),
    tool("conformed-dimensions", "conformed.title", DatasetLinkedOutlinedIcon),
    tool("hierarchies", "panels.hierarchies", AccountTreeOutlinedIcon),
    tool("measures", "panels.measures", FunctionsOutlinedIcon),
    tool("fact-groups", "panels.factGroups", WorkspacesOutlinedIcon),
  ]),
  { kind: "divider", id: "d1" },
  group("performance", "toolbelt.groups.performance", SpeedOutlinedIcon, [
    { ...tool("aggregates", "panels.aggregates", LayersOutlinedIcon), requiresModelPolicyAccess: true },
    { ...tool("pockets", "panels.pockets", DatasetOutlinedIcon), requiresModelPolicyAccess: true },
    tool("named-sets", "panels.namedSets", DataObjectOutlinedIcon),
  ]),
  group("security", "toolbelt.groups.security", ShieldOutlinedIcon, [
    { ...tool("personas", "panels.personas", GroupOutlinedIcon), requiresModelPolicyAccess: true },
    { ...tool("row-security", "panels.rowSecurity", LockOutlinedIcon), requiresModelPolicyAccess: true },
  ]),
  group("governance", "toolbelt.groups.governance", PolicyOutlinedIcon, [
    tool("glossary", "panels.glossary", MenuBookOutlinedIcon),
    { ...tool("translations", "panels.translations", TranslateOutlinedIcon), requiresModelPolicyAccess: true },
    { ...tool("data-tags", "panels.dataTags", StyleOutlinedIcon), requiresModelPolicyAccess: true },
    tool("data-quality", "panels.dataQuality", VerifiedOutlinedIcon),
  ]),
  group("lineage-impact", "toolbelt.groups.lineageImpact", HubOutlinedIcon, [
    { ...tool("lineage", "panels.lineage", SchemaOutlinedIcon), requiresModelPolicyAccess: true },
    tool("impact", "panels.impact", QueryStatsOutlinedIcon),
    { ...tool("impact-analysis", "panels.impactAnalysis", DeviceHubOutlinedIcon), requiresModelPolicyAccess: true },
    tool("schema-changes", "panels.schemaChanges", DifferenceOutlinedIcon),
  ]),
  { kind: "divider", id: "d2" },
  group("delivery", "toolbelt.groups.delivery", OutputOutlinedIcon, [
    tool("endpoints", "panels.endpoints", ApiOutlinedIcon),
    tool("saved-queries", "panels.savedQueries", BookmarkBorderOutlinedIcon),
    tool("parameters", "panels.parameters", TuneOutlinedIcon),
  ]),
  { kind: "tool", tool: tool("scheduler", "panels.scheduler", ScheduleOutlinedIcon) },
  { kind: "tool", tool: tool("scratchpad", "panels.scratchpad", EditNoteOutlinedIcon) },
  { kind: "tool", tool: tool("model-docs", "panels.modelDocs", DescriptionOutlinedIcon) },
];

export const PINNED_TOOLS: ToolDef[] = [
  tool("alerts", "panels.alerts", NotificationsNoneOutlinedIcon),
  tool("diagnostics", "panels.diagnostics", MonitorHeartOutlinedIcon),
];

/** Every tool with the label key of the group it sits in (null when single). */
export function allTools(): Array<{ tool: ToolDef; groupLabelKey: string | null }> {
  const out: Array<{ tool: ToolDef; groupLabelKey: string | null }> = [];
  for (const entry of RAIL_ENTRIES) {
    if (entry.kind === "group") {
      for (const tl of entry.group.tools) out.push({ tool: tl, groupLabelKey: entry.group.labelKey });
    } else if (entry.kind === "tool") {
      out.push({ tool: entry.tool, groupLabelKey: null });
    }
  }
  for (const tl of PINNED_TOOLS) out.push({ tool: tl, groupLabelKey: null });
  return out;
}
