---
title: "Canvas Undo/Redo"
audience: modeller
area: modelling
updated: 2026-10-09
---

## What this covers

The Model Canvas records your editing actions and lets you step backwards and forwards through them with **Ctrl+Z** (undo) and **Ctrl+Y** (redo). This page explains what gets tracked, what happens when you reload the page, the keyboard shortcuts, and the toolbar buttons.

---

## What is tracked

Each canvas gesture is one undo step. The canvas tracks these kinds of actions:

| Action | What undo does |
|---|---|
| **Moving a table** (one drag gesture, however far) | Puts the table back where the drag started, together with any relationship lines the move caused to be redrawn. |
| **Resizing a table** | Restores the previous size, and the lines that were redrawn to fit it. |
| **Arranging the model** (any preset, whole model or selection) | Restores every table to its position before the arrangement, and every relationship to the route it had — the whole arrangement is one step. |
| **Rerouting the links** | Restores the previous routes. No table moved, so nothing else changes. |
| **Editing a route by hand** (a bend, or an attachment point) | Restores the previous path. |
| **Locking or unlocking a relationship** | Reverses the lock, and with it the path the lock froze. |
| **Locking or unlocking a table's position** | Reverses the lock. The tables do not move — locking a position changes no coordinate. |
| **Renaming a table** | Restores the previous display name. |
| **Creating or deleting a join** | Deletes the created join, or recreates the deleted one. |

A move or resize is one step even though it changes two things — the table's
geometry and the relationship lines that had to be redrawn around it. Undo puts
both back together, because splitting them would let you undo a move and be left
with lines drawn for where the table used to be.

If you update a named set or named list and change its certification in the same
save, the first undo restores the previous draft and published certification. A
second undo restores the previous definition and keeps its original draft
certification. Replaying a certification change requires model administrator
access. Undo and redo that restore certification require the expected draft
definition. The publication step also checks the deployed version and
certification history.

If a definition edit automatically changes a Shared or Certified draft to
Draft, a model administrator can undo the edit to restore both the definition
and its prior draft status. Redo reapplies the change to Draft. The published
set keeps its certification.

A gesture the canvas refuses records nothing. Dragging a table across a locked
relationship's path puts the tables back, and there is no undo step for it: the
move did not happen.

The very first drag is immediately undoable — move a table, press Ctrl+Z, and it snaps back. Undo always reverses the **most recent** action first; pressing it again walks further back, one action at a time. Redo replays the undone actions in order. Making a new change after an undo clears the redo history, just like a text editor.

---

## How to undo and redo

### Keyboard shortcuts

| Shortcut | Action |
|---|---|
| **Ctrl+Z** (Windows) / **Cmd+Z** (Mac) | Undo the most recent action |
| **Ctrl+Y** (Windows) / **Cmd+Y** (Mac) | Redo the last undone action |

### Toolbar buttons

The canvas toolbar shows **Undo** and **Redo** buttons. When there is nothing to undo or redo, the corresponding button is greyed out (disabled). The disabled state updates immediately after each action. Switching tabs keeps your history. Return to the canvas to undo or redo changes made on the KPI tab. Undoing a composite KPI deletion restores the parent and its children’s assignments together. If a child has changed or moved to another parent, Undo leaves the model unchanged and keeps the step in history.

---

## Replay uses the current working selection

Content undo/redo is a real authoring action, not a way around the selected persona or fact group. The current server verdict must permit every declared target; a refused step stays on the stack with a reason so you can choose an applicable context and retry. A dialog or history step opened under an older selection cannot write using that stale verdict.

Glossary replay preserves all declared attachments, not just the first attachment. Each edit creates a new Glossary version; later undo/redo uses the current version returned by the server and retains the stored audit trail. A scope change while a replay is in flight does not present its completion as a current-context action; an already accepted server write is not undone automatically.

Layout navigation does not grant access to model content. Reloading or changing models still clears the session stack.

---

## What survives a reload

Two different things are at play here, and they behave differently:

- **The result of an undo or redo is saved.** When undo moves a table back, that restored position is written to the model's saved layout exactly as if you had dragged it there yourself. Reload the page and the table is still where the undo put it. The same goes for renames and join changes — they are real model edits.
- **The history stack itself is session-scoped.** Refreshing the page, switching models, or successfully discarding or reverting the draft clears the list of steps you could undo or redo. You cannot reload and then undo something from before the reload.

In practice: undo freely, reload safely — but do your undoing before you leave the page.

---

See [Known limitations: Canvas undo and redo](../concepts/known-limitations.md#canvas-undo-and-redo) for the current constraints.

---

## Related

- [Model Canvas Tour](model-canvas-tour.md)
- [Arrange the Canvas](arrange-the-canvas.md)
- [Define Joins](define-joins.md)
- [Define Dimensions](define-dimensions.md)

---

← [Arrange the Canvas](arrange-the-canvas.md) | [Home](../index.md) | [Define Joins →](define-joins.md)
