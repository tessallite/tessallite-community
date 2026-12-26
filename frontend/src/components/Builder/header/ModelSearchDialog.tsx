import { useEffect, useId, useMemo, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import { Box, Dialog, InputBase, Link, Typography } from "@mui/material";
import SearchOutlinedIcon from "@mui/icons-material/SearchOutlined";
import TableChartOutlinedIcon from "@mui/icons-material/TableChartOutlined";
import LabelOutlinedIcon from "@mui/icons-material/LabelOutlined";
import FunctionsOutlinedIcon from "@mui/icons-material/FunctionsOutlined";
import AccountTreeOutlinedIcon from "@mui/icons-material/AccountTreeOutlined";
import SettingsOutlinedIcon from "@mui/icons-material/SettingsOutlined";
import { useT } from "../../../i18n";
import { useTargetAvailability } from "../../../api/hooks";
import { useBuilderStore, type PanelId } from "../../../store/builderStore";
import { useModelBuilderChrome } from "../../../store/modelBuilderChrome";
import { palette } from "../../../theme/tokens";
import { allTools, isToolVisible, type ToolAccess } from "../toolbeltConfig";

interface Named {
  id: string;
  name?: string | null;
  display_name?: string | null;
  alias?: string | null;
  physical_name?: string | null;
}

interface Props {
  projectId: string;
  modelId: string;
  toolAccess: ToolAccess;
  tables: Named[];
  dimensions: Named[];
  measures: Named[];
  hierarchies: Named[];
  onOpenSettings: () => void;
}

type GroupKey = "tools" | "tables" | "dimensions" | "measures" | "hierarchies" | "settings";

interface Result {
  key: string;
  group: GroupKey;
  label: string;
  parent: string;
  icon: ReactNode;
  run: () => void;
}

const GROUP_ORDER: GroupKey[] = ["tools", "tables", "dimensions", "measures", "hierarchies", "settings"];
export const SEARCH_HELP_HREF = "/help/modelling/model-canvas-tour.html";
const MAX_PER_GROUP = 8;

const nameOf = (o: Named) => o.display_name || o.alias || o.name || o.physical_name || "";

/**
 * Ctrl+K search over the open model: tools, tables, dimensions, measures,
 * hierarchies and the model settings. Objects are limited to what the
 * current View as scope can see, using the model service's availability
 * verdicts (the same ones the canvas uses), never a client-side name check.
 */
export default function ModelSearchDialog({
  projectId,
  modelId,
  toolAccess,
  tables,
  dimensions,
  measures,
  hierarchies,
  onOpenSettings,
}: Props) {
  const t = useT();
  const open = useModelBuilderChrome((s) => s.searchOpen);
  const setOpen = useModelBuilderChrome((s) => s.setSearchOpen);
  const openPanel = useBuilderStore((s) => s.navigateToPanel);
  const closePanel = useBuilderStore((s) => s.closePanel);
  const activateTool = useBuilderStore((s) => s.activateTool);
  const readOnly = useBuilderStore((s) => s.readOnly);
  const closeTableDrawer = useBuilderStore((s) => s.closeTableDrawer);
  const setMiniTab = useBuilderStore((s) => s.setMiniTab);
  const selectObject = useBuilderStore((s) => s.selectObject);
  const setSearchFocus = useBuilderStore((s) => s.setSearchFocus);
  const setPendingCenterTableId = useBuilderStore((s) => s.setPendingCenterTableId);
  const availability = useTargetAvailability(projectId, modelId);
  const [query, setQuery] = useState("");
  const [active, setActive] = useState(0);
  const listId = useId();
  const listRef = useRef<HTMLDivElement | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    if (open) {
      setQuery("");
      setActive(0);
    }
  }, [open]);

  function close() {
    setOpen(false);
  }

  function openTool(panel: PanelId) {
    // closePanel also leaves join drawing mode, so the chosen panel opens.
    closePanel();
    activateTool(panel);
  }

  function openObject(kind: "dimension" | "measure" | "hierarchy", id: string, panel: PanelId) {
    if (kind !== "hierarchy") selectObject(id, kind);
    setSearchFocus({ kind, id });
    closePanel();
    openPanel(panel);
  }

  function openTable(id: string) {
    closePanel();
    closeTableDrawer();
    selectObject(id, "source");
    setPendingCenterTableId(id);
    setMiniTab("canvas");
  }

  const { results, truncated } = useMemo(() => {
    const truncated = new Set<GroupKey>();
    const q = query.trim().toLowerCase();
    const matches = (s: string) => !q || s.toLowerCase().includes(q);
    const out: Result[] = [];
    for (const { tool, groupLabelKey } of allTools()) {
      if (!isToolVisible(tool, toolAccess)) continue;
      if (readOnly && tool.panel === "joins") continue;
      const label = t(tool.labelKey);
      if (!matches(label)) continue;
      out.push({
        key: `tool:${tool.panel}`,
        group: "tools",
        label,
        parent: groupLabelKey ? t(groupLabelKey) : "",
        icon: <tool.Icon fontSize="small" />,
        run: () => openTool(tool.panel),
      });
    }
    const tableName = new Map(tables.map((tb) => [tb.id, nameOf(tb)]));
    if (q) {
      const add = (
        group: GroupKey,
        list: Named[],
        kind: "table" | "dimension" | "measure" | "hierarchy",
        icon: ReactNode,
        run: (o: Named) => void,
        parentOf: (o: Named) => string,
      ) => {
        let n = 0;
        for (const o of list) {
          const label = nameOf(o);
          if (!label || ![o.display_name, o.alias, o.name, o.physical_name].some(
            (name) => name && matches(name),
          )) continue;
          if (!availability.allows(kind, o.id, true)) continue;
          if (n >= MAX_PER_GROUP) {
            truncated.add(group);
            break;
          }
          out.push({ key: `${kind}:${o.id}`, group, label, parent: parentOf(o), icon, run: () => run(o) });
          n += 1;
        }
      };
      const tableOf = (o: Named) => tableName.get((o as { table_id?: string }).table_id ?? "") ?? "";
      add("tables", tables, "table", <TableChartOutlinedIcon fontSize="small" />, (o) => openTable(o.id), () => t("panels.sourcesTargets"));
      add("dimensions", dimensions, "dimension", <LabelOutlinedIcon fontSize="small" />, (o) => openObject("dimension", o.id, "dimensions"), tableOf);
      add("measures", measures, "measure", <FunctionsOutlinedIcon fontSize="small" />, (o) => openObject("measure", o.id, "measures"), tableOf);
      add("hierarchies", hierarchies, "hierarchy", <AccountTreeOutlinedIcon fontSize="small" />, (o) => openObject("hierarchy", o.id, "hierarchies"), () => t("panels.hierarchies"));
    }
    const settingsLabel = t("modelSearch.modelSettings");
    if (matches(settingsLabel)) {
      out.push({
        key: "settings",
        group: "settings",
        label: settingsLabel,
        parent: "",
        icon: <SettingsOutlinedIcon fontSize="small" />,
        run: onOpenSettings,
      });
    }
    return { results: GROUP_ORDER.flatMap((g) => out.filter((r) => r.group === g)), truncated };
    // The run callbacks only call stable store setters and props.
  }, [query, tables, dimensions, measures, hierarchies, availability.allows, availability.targets, t, readOnly, toolAccess]);

  useEffect(() => {
    setActive(0);
  }, [query]);

  useEffect(() => {
    listRef.current
      ?.querySelector<HTMLElement>(`[data-index="${active}"]`)
      ?.scrollIntoView?.({ block: "nearest" });
  }, [active]);

  function choose(r: Result | undefined) {
    if (!r) return;
    close();
    r.run();
  }

  function onKeyDown(e: KeyboardEvent) {
    if (e.key === "ArrowDown") {
      e.preventDefault();
      setActive((i) => Math.min(results.length - 1, i + 1));
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      setActive((i) => Math.max(0, i - 1));
    } else if (e.key === "Home") {
      e.preventDefault();
      setActive(0);
    } else if (e.key === "End") {
      e.preventDefault();
      setActive(Math.max(0, results.length - 1));
    } else if (e.key === "Enter") {
      e.preventDefault();
      choose(results[active]);
    }
  }

  const groupLabel: Record<GroupKey, string> = {
    tools: t("modelSearch.groups.tools"),
    tables: t("modelSearch.groups.tables"),
    dimensions: t("modelSearch.groups.dimensions"),
    measures: t("modelSearch.groups.measures"),
    hierarchies: t("modelSearch.groups.hierarchies"),
    settings: t("modelSearch.groups.settings"),
  };

  const optionId = (i: number) => `${listId}-opt-${i}`;

  return (
    <Dialog
      open={open}
      onClose={close}
      aria-label={t("modelSearch.title")}
      data-testid="model-search-dialog"
      // The dialog's focus trap can take focus from the input while it opens;
      // put it back once the dialog is in place so typing starts at once.
      TransitionProps={{ onEntered: () => inputRef.current?.focus() }}
      PaperProps={{
        sx: { width: 640, maxWidth: "calc(100vw - 32px)", position: "absolute", top: 112, m: 0, borderRadius: 2.5 },
      }}
    >
      <Box sx={{ display: "flex", alignItems: "center", gap: 1, px: 2, height: 52, borderBottom: 1, borderColor: palette.slateBorder }}>
        <SearchOutlinedIcon sx={{ color: "text.secondary" }} />
        <InputBase
          autoFocus
          inputRef={inputRef}
          fullWidth
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          onKeyDown={onKeyDown}
          placeholder={t("modelSearch.fieldPlaceholder")}
          inputProps={{
            "aria-label": t("modelSearch.title"),
            role: "combobox",
            "aria-expanded": true,
            "aria-controls": listId,
            "aria-activedescendant": results.length ? optionId(active) : undefined,
            "data-testid": "model-search-input",
          }}
          sx={{ fontSize: 16 }}
        />
        <Box component="span" sx={keyHintSx}>{t("modelSearch.escHint")}</Box>
      </Box>
      <Box
        id={listId}
        ref={listRef}
        role="listbox"
        aria-label={t("modelSearch.results")}
        sx={{ maxHeight: 420, overflowY: "auto", py: 0.5 }}
      >
        {results.length === 0 && (
          <Typography variant="body2" color="text.secondary" sx={{ px: 2, py: 2 }} role="status">
            {t("modelSearch.noMatches", { query: query.trim() })}
          </Typography>
        )}
        {results.map((r, i) => {
          const first = i === 0 || results[i - 1].group !== r.group;
          return (
            <Box key={r.key}>
              {first && (
                <Typography
                  role="presentation"
                  sx={{ px: 2, pt: 1, pb: 0.5, fontSize: 11, fontWeight: 600, textTransform: "uppercase", color: "text.secondary" }}
                >
                  {groupLabel[r.group]}
                  {truncated.has(r.group) && t("modelSearch.moreMatches", { limit: MAX_PER_GROUP })}
                </Typography>
              )}
              <Box
                id={optionId(i)}
                role="option"
                aria-selected={i === active}
                data-index={i}
                data-testid={`model-search-result-${r.key}`}
                onMouseMove={() => setActive(i)}
                onClick={() => choose(r)}
                sx={{
                  display: "flex",
                  alignItems: "center",
                  gap: 1.25,
                  px: 2,
                  height: 36,
                  cursor: "pointer",
                  color: "text.secondary",
                  bgcolor: i === active ? "action.selected" : "transparent",
                }}
              >
                {r.icon}
                <Typography variant="body2" noWrap sx={{ flexGrow: 1, color: "text.primary" }}>
                  {r.label}
                </Typography>
                {r.parent && (
                  <Typography variant="caption" noWrap color="text.secondary" sx={{ maxWidth: 220 }}>
                    {r.parent}
                  </Typography>
                )}
              </Box>
            </Box>
          );
        })}
      </Box>
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 2,
          px: 2,
          height: 36,
          borderTop: 1,
          borderColor: palette.slateBorder,
          color: "text.secondary",
          fontSize: 12,
        }}
      >
        <span>{t("modelSearch.footerMove")}</span>
        <span>{t("modelSearch.footerOpen")}</span>
        <span>{t("modelSearch.footerClose")}</span>
        <Box sx={{ flexGrow: 1 }} />
        <Link href={SEARCH_HELP_HREF} target="_blank" rel="noopener" underline="hover" sx={{ fontSize: 12 }}>
          {t("modelSearch.help")}
        </Link>
      </Box>
    </Dialog>
  );
}

const keyHintSx = {
  fontSize: 11,
  px: 0.75,
  py: 0.125,
  borderRadius: 0.5,
  border: 1,
  borderColor: palette.slateBorder,
  color: "text.secondary",
  whiteSpace: "nowrap",
} as const;
