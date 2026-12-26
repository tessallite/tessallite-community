/**
 * Layout panel — the control surface for coordinated table layout and
 * relationship routing.
 *
 * It replaces the previous inline preset menu, which offered presets only. The
 * hierarchical direction and spacing controls the specification requires
 * (spec §3, R03 — "Arrange all with useful hierarchical direction/spacing
 * controls") therefore had no home in the interface and were unreachable, even
 * though the layout engine accepted and honoured both values all along.
 *
 * Built from the shared theme components (Paper, Button, Typography), so the
 * panel follows the light and dark themes like the rest of the product.
 *
 * Accessibility (R13): every control is a real `button`, so keyboard and
 * screen-reader reachability come from the platform rather than from bespoke key
 * handlers. Each option group is labelled with its own accessible name, the
 * current choice is exposed through `aria-pressed`, and the working state is
 * announced by the canvas' existing busy indicator, which stays visible when
 * this panel is closed; the panel deliberately does NOT repeat that live region,
 * because two polite status regions announcing the same work make a screen
 * reader say it twice. Read-only sessions never render this panel — the caller
 * gates it — because every control here mutates the saved layout.
 *
 * Arrange selected (spec §3, R04) arranges only the tables the user picked and
 * leaves everything else exactly where it is. Whether it can run is not a
 * property of the selection alone: a pinned table, or one docked by a locked
 * relationship, is not movable. The caller resolves that through the shared
 * movable-table rule and passes the resulting count, so the control is never
 * enabled for an arrangement the worker would refuse — and when it is disabled
 * the panel says which of the two reasons applies.
 *
 * Locking a table's position and locking a relationship's route sit in ONE
 * group under one verb, because to a user they are the same idea applied to two
 * subjects. They remain separate CONTROLS with separate state — locking a route
 * never locks a table's position, and releasing one never releases the other
 * (spec §4) — but the earlier vocabulary called one "pin" and the other "lock",
 * which sent users looking for the wrong word. The persisted fields are
 * unchanged; only the wording is.
 */
import { Box, Button, Paper, Typography, type ButtonProps } from "@mui/material";
import { useT } from "../../../i18n";
import type { LayoutDirection, LayoutPreset, LayoutSpacing, StraightAnchors } from "./types";

export interface CanvasLayoutPreference {
  preset: LayoutPreset;
  direction: LayoutDirection;
  spacing: LayoutSpacing;
  straightAnchors?: StraightAnchors;
}

export interface CanvasLayoutPanelProps {
  preferences: CanvasLayoutPreference;
  busy: boolean;
  /** Tables on the canvas. Zero means there is nothing any action could do. */
  tableCount: number;
  /** Tables the user has selected, whether or not they can be moved. */
  selectedTableCount: number;
  /**
   * Selected tables this operation could actually move — the caller resolves it
   * through the shared movable-table rule, so a pinned selection or the endpoint
   * of a locked relationship does not count towards it and the control does not
   * offer an arrangement the worker would refuse.
   *
   * The two counts are separate because the difference between them is the
   * interesting case: something IS selected and none of it may move. Telling
   * that user to "select some tables" would be wrong.
   */
  movableSelectedCount: number;
  onPreferenceChange: (next: Partial<CanvasLayoutPreference>) => void;
  onArrangeAll: (preset: LayoutPreset) => void;
  onArrangeSelected: () => void;
  onRerouteLinks: () => void;
  /**
   * State of the selected relationship's route lock.
   *
   * `none` — nothing is selected; `invalid` — the selected relationship's
   * displayed route is not geometry a lock could freeze, so offering the action
   * would strand it in a broken shape no later action is allowed to repair.
   */
  routeLock: "none" | "invalid" | "locked" | "unlocked";
  onToggleRouteLock: () => void;

  /**
   * Pin state of the table selection. `unpinned` covers a mixed selection too:
   * the action then pins the rest, which is what a user asking to "pin these"
   * expects.
   */
  tablePins: "none" | "pinned" | "unpinned";
  onTogglePin: () => void;
}

const PRESETS: LayoutPreset[] = ["hierarchical", "compact", "radial"];
const DIRECTIONS: LayoutDirection[] = ["DOWN", "RIGHT"];
const SPACINGS: LayoutSpacing[] = ["normal", "dense"];

const PRESET_LABEL: Record<LayoutPreset, string> = {
  hierarchical: "canvas.layoutHierarchical",
  compact: "canvas.layoutCompact",
  radial: "canvas.layoutRadial",
};
const DIRECTION_LABEL: Record<LayoutDirection, string> = {
  DOWN: "canvas.layoutDirectionDown",
  RIGHT: "canvas.layoutDirectionRight",
};
const SPACING_LABEL: Record<LayoutSpacing, string> = {
  normal: "canvas.layoutSpacingNormal",
  dense: "canvas.layoutSpacingDense",
};

const HEADING_SX = { px: 0.25, lineHeight: 1.6, color: "text.secondary" } as const;
const HINT_SX = { display: "block", px: 0.25, lineHeight: 1.4, color: "text.secondary" } as const;
const SEPARATED_SX = { borderTopColor: "divider" } as const;

const SELECTION_HINT_ID = "canvas-layout-selection-hint";
const LOCK_HINT_ID = "canvas-layout-route-lock-hint";
const PIN_HINT_ID = "canvas-layout-table-pin-hint";

/**
 * One option or action. A shared theme button: the selected option is the
 * outlined variant, so the choice stays visible in light and dark themes.
 */
function Option({
  active = false,
  separated = false,
  ...props
}: { active?: boolean; separated?: boolean } & Omit<ButtonProps, "variant" | "size">) {
  return (
    <Button
      {...props}
      variant={active ? "outlined" : "text"}
      size="small"
      sx={{
        justifyContent: "flex-start",
        textTransform: "none",
        textAlign: "left",
        px: 1.25,
        // Same box for both variants, so selecting an option never shifts it.
        border: 1,
        borderColor: active ? "primary.main" : "transparent",
        ...(separated ? SEPARATED_SX : {}),
      }}
    />
  );
}

export default function CanvasLayoutPanel({
  preferences,
  busy,
  tableCount,
  selectedTableCount,
  movableSelectedCount,
  onPreferenceChange,
  onArrangeAll,
  onArrangeSelected,
  onRerouteLinks,
  routeLock,
  onToggleRouteLock,
  tablePins,
  onTogglePin,
}: CanvasLayoutPanelProps) {
  const t = useT();

  // An empty canvas disables every arrangement action: there is nothing to
  // place, and offering the action would report a failure the user cannot act
  // on. Arrange selected needs a movable selection on top of that.
  const emptyCanvas = tableCount === 0;
  const actionsDisabled = busy || emptyCanvas;
  const arrangeSelectedDisabled = actionsDisabled || movableSelectedCount === 0;

  // Why the selection action is unavailable, in the user's terms. It is plain
  // text rather than a live region: the canvas owns the only status region, and
  // a disabled button is not focusable, so the explanation has to be readable in
  // ordinary reading order instead of only on focus.
  const selectionHint = emptyCanvas
    ? t("canvas.layoutEmptyCanvasHint")
    : movableSelectedCount > 0
      ? t("canvas.layoutArrangeSelectedReady", { count: movableSelectedCount })
      : selectedTableCount > 0
        // Selected, but every one of them is held in place. Saying "select some
        // tables" here would tell the user to do what they have already done.
        ? t("canvas.layoutArrangeSelectedHeld", { count: selectedTableCount })
        : t("canvas.layoutArrangeSelectedHint");

  // The lock is a property of the selected relationship, not of a layout batch,
  // so it stays usable on an empty-of-selection canvas only in the sense that it
  // says why. It is still disabled while a batch runs: the batch may be about to
  // change the very route the lock would freeze.
  const lockDisabled = busy || routeLock === "none" || routeLock === "invalid";
  const lockLabel = routeLock === "locked" ? t("canvas.routeUnlock") : t("canvas.routeLock");
  const lockHint =
    routeLock === "none"
      ? t("canvas.routeLockNoSelection")
      : routeLock === "invalid"
        ? t("canvas.routeLockInvalid")
        : routeLock === "locked"
          ? t("canvas.routeLockedState")
          : t("canvas.routeUnlockedState");

  const pinDisabled = busy || tablePins === "none";
  const pinLabel = tablePins === "pinned" ? t("canvas.tableUnpin") : t("canvas.tablePin");
  const pinHint =
    tablePins === "none"
      ? t("canvas.tablePinNoSelection")
      : tablePins === "pinned"
        ? t("canvas.tablePinnedState")
        : t("canvas.tableUnpinnedState");

  return (
    <Paper
      role="group"
      aria-label={t("canvas.layoutPanelTitle")}
      variant="outlined"
      sx={{ p: 0.75, display: "flex", flexDirection: "column", gap: 0.75, maxWidth: 220 }}
    >
      <Box role="group" aria-label={t("canvas.layoutDirection")} sx={{ display: "flex", flexDirection: "column", gap: 0.25 }}>
        <Typography variant="overline" sx={HEADING_SX}>{t("canvas.layoutDirection")}</Typography>
        <Box sx={{ display: "flex", gap: 0.25 }}>
          {DIRECTIONS.map((direction) => (
            <Option
              key={direction}
              active={preferences.direction === direction}
              aria-pressed={preferences.direction === direction}
              disabled={busy}
              onClick={() => onPreferenceChange({ direction })}
            >
              {t(DIRECTION_LABEL[direction])}
            </Option>
          ))}
        </Box>
      </Box>

      <Box role="group" aria-label={t("canvas.layoutSpacing")} sx={{ display: "flex", flexDirection: "column", gap: 0.25 }}>
        <Typography variant="overline" sx={HEADING_SX}>{t("canvas.layoutSpacing")}</Typography>
        <Box sx={{ display: "flex", gap: 0.25 }}>
          {SPACINGS.map((spacing) => (
            <Option
              key={spacing}
              active={preferences.spacing === spacing}
              aria-pressed={preferences.spacing === spacing}
              disabled={busy}
              onClick={() => onPreferenceChange({ spacing })}
            >
              {t(SPACING_LABEL[spacing])}
            </Option>
          ))}
        </Box>
      </Box>

      <Box role="group" aria-label={t("canvas.straightAnchors")} sx={{ display: "flex", flexDirection: "column", gap: 0.25 }}>
        <Typography variant="overline" sx={HEADING_SX}>{t("canvas.straightAnchors")}</Typography>
        {(["shortest", "centroid"] as const).map((straightAnchors) => (
          <Option
            key={straightAnchors}
            disabled={busy}
            active={(preferences.straightAnchors ?? "shortest") === straightAnchors}
            aria-pressed={(preferences.straightAnchors ?? "shortest") === straightAnchors}
            onClick={() => onPreferenceChange({ straightAnchors })}
          >
            {t(straightAnchors === "shortest" ? "canvas.straightShortest" : "canvas.straightCentroids")}
          </Option>
        ))}
        <Typography variant="caption" sx={HINT_SX}>{t("canvas.straightAnchorsHint")}</Typography>
      </Box>

      <Box role="group" aria-label={t("canvas.layoutPresets")} sx={{ display: "flex", flexDirection: "column", gap: 0.25 }}>
        <Typography variant="overline" sx={HEADING_SX}>{t("canvas.layoutPresets")}</Typography>
        {PRESETS.map((preset) => (
          <Option
            key={preset}
            active={preferences.preset === preset}
            aria-pressed={preferences.preset === preset}
            disabled={actionsDisabled}
            onClick={() => onArrangeAll(preset)}
          >
            {t(PRESET_LABEL[preset])}
          </Option>
        ))}
        <Option
          separated
          disabled={arrangeSelectedDisabled}
          aria-describedby={SELECTION_HINT_ID}
          onClick={onArrangeSelected}
        >
          {t("canvas.layoutArrangeSelected")}
        </Option>
        <Typography variant="caption" id={SELECTION_HINT_ID} sx={HINT_SX}>{selectionHint}</Typography>
        <Option separated disabled={actionsDisabled} onClick={onRerouteLinks}>
          {t("canvas.layoutRerouteLinks")}
        </Option>
      </Box>

      {/* One group, because these are two things you can LOCK, not a "pin" and
          a "lock". A table's position and a relationship's route are different
          subjects of the same idea, and presenting them as separate concepts
          made users hunt for the wrong word. The persisted field is still
          `tables[id].pinned` — this is the vocabulary changing, not the
          contract. */}
      <Box role="group" aria-label={t("canvas.lockGroup")} sx={{ display: "flex", flexDirection: "column", gap: 0.25 }}>
        <Typography variant="overline" sx={HEADING_SX}>{t("canvas.lockGroup")}</Typography>
        <Option
          active={tablePins === "pinned"}
          aria-pressed={tablePins === "pinned"}
          disabled={pinDisabled}
          aria-describedby={PIN_HINT_ID}
          onClick={onTogglePin}
        >
          {pinLabel}
        </Option>
        <Typography variant="caption" id={PIN_HINT_ID} sx={HINT_SX}>{pinHint}</Typography>
        <Option
          separated
          active={routeLock === "locked"}
          aria-pressed={routeLock === "locked"}
          disabled={lockDisabled}
          aria-describedby={LOCK_HINT_ID}
          onClick={onToggleRouteLock}
        >
          {lockLabel}
        </Option>
        <Typography variant="caption" id={LOCK_HINT_ID} sx={HINT_SX}>{lockHint}</Typography>
      </Box>
    </Paper>
  );
}
