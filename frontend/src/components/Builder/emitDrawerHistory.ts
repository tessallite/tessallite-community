/**
 * Emit a drawer-edit undo/redo entry (Bug-8227 / G-026-01).
 *
 * Drawer panels (measures, dimensions, hierarchies, personas, KPIs, named sets)
 * call this AFTER a mutation succeeds, passing the forward op (what the user
 * just did) and its inverse. useCanvasHistory listens for the same
 * `canvas-history-action` window event the join/rename producers already use
 * and replays either op through its entity->API registry.
 *
 * Record commands only after server success so a failed write never leaves a
 * bogus history entry (mirrors the addLink/deleteLink discipline).
 *
 * Every helper takes the visit captured with captureHistoryVisit() when the
 * edit started. A response that arrives after the modeller has opened another
 * model, or reopened this one, records nothing.
 *
 * Helpers below build the three edit shapes so call sites stay one-liners:
 *
 *   - recordCreate: undo deletes the created row; redo re-creates it.
 *   - recordUpdate: undo/redo PATCH the row back to prior/new field values.
 *   - recordDelete: undo re-creates the row from its prior definition; redo
 *     deletes it again.
 */
import type { CalendarAssociationEdit, CanvasActionEvent, CommandOp, DrawerEntity, HistoryAction } from "./useCanvasHistory";
import type { HistoryVisit } from "./useHistoryVisit";

/** Record any history action (join, rename or command) for its visit. */
export function recordHistoryAction(visit: HistoryVisit, action: HistoryAction): void {
  if (typeof window === "undefined") return;
  const detail: CanvasActionEvent = { action, visit };
  window.dispatchEvent(new CustomEvent("canvas-history-action", { detail }));
}

function emit(
  visit: HistoryVisit,
  entity: DrawerEntity,
  redo: CommandOp,
  undo: CommandOp,
  replacesId?: string,
  calendarAssociation?: CalendarAssociationEdit,
): void {
  const action: HistoryAction = {
    type: "command", entity, redo, undo,
    ...(replacesId ? { replacesId } : {}),
    ...(calendarAssociation ? { calendarAssociation } : {}),
  };
  recordHistoryAction(visit, action);
}

/** A newly created row: undo removes it, redo re-creates it from `createData`. */
export function recordCreate(
  visit: HistoryVisit,
  entity: DrawerEntity,
  createdId: string,
  createData: Record<string, unknown>,
  calendarAssociation?: CalendarAssociationEdit,
): void {
  emit(
    visit,
    entity,
    { kind: "create", data: createData },
    // Keep the parent-scope metadata on the delete op. The generic model-
    // scoped APIs ignore it; adapters for UDA/calendar/relationship entities
    // need it to route the inverse call to the correct parent resource.
    { kind: "delete", id: createdId, data: createData },
    undefined,
    calendarAssociation,
  );
}

/** An updated row: undo restores `priorData`, redo re-applies `newData`. */
export function recordUpdate(
  visit: HistoryVisit,
  entity: DrawerEntity,
  id: string,
  priorData: Record<string, unknown>,
  newData: Record<string, unknown>,
  replacesId?: string,
  calendarAssociation?: CalendarAssociationEdit,
): void {
  emit(
    visit,
    entity,
    { kind: "update", id, data: newData },
    { kind: "update", id, data: priorData },
    replacesId,
    calendarAssociation,
  );
}

/** A deleted row: undo re-creates it from `priorData`, redo deletes it again.
 *  `priorData` may carry `__`-prefixed replay metadata for entities with child
 *  rows (e.g. `__levels` for hierarchies — Bug-8314); the entity adapter in
 *  useCanvasHistory strips it before the wire call and replays the children. */
export function recordDelete(
  visit: HistoryVisit,
  entity: DrawerEntity,
  id: string,
  priorData: Record<string, unknown>,
): void {
  emit(
    visit,
    entity,
    // The redo delete also needs parent-scope metadata for non-uniform APIs.
    { kind: "delete", id, data: priorData },
    { kind: "create", data: priorData },
  );
}
