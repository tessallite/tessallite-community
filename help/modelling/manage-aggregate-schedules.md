---
title: "Manage Aggregate Schedules"
audience: modeller
area: Modelling
updated: 2026-12-15
---

## Set a schedule for one aggregate

1. Open **Aggregates** in Model Builder and select **Refresh**.
2. Find the summary and choose its **Rebuild frequency** and rebuild method.
3. Click **Save changes**. The scheduler uses UTC for scheduled rebuilds. It checks each enabled schedule during the hourly sweep. It does not watch source tables for changes. A refresh that fails twice in a row, or whose stored copy does not match the source, waits six hours before the next automatic attempt, or until the model is deployed again. **Rebuild now** does not wait. History shows the reason.

| Frequency | UTC schedule |
|---|---|
| Manual only | No recurring schedule |
| Every 6 hours | `0 */6 * * *` |
| Every 12 hours | `0 */12 * * *` |
| Every day at 2:00 AM | `0 2 * * *` |
| Every day at 5:00 AM | `0 5 * * *` |
| Every week on Monday at 5:00 AM | `0 5 * * 1` |

For example, if a sales load usually finishes before 05:00 UTC, select **Every day at 5:00 AM** and **Full rebuild** for the sales summary. If the load can finish at different times and dashboards need the newest completed load, use a [source update event](report-source-update.md) after it commits.

---

## Rebuild method: full rebuild, or only new rows

Next to the schedule you can pick how a scheduled run rebuilds the summary table.

- **Full rebuild** — the whole summary is recalculated from the source. Always correct.
- **Only new rows — for append-only data** — you name a date column and a number of days to re-check. The Scheduler then refreshes only the recent window and leaves older totals in place. This is faster, but it is only safe when the data behind the summary is append-only.

Tessallite shows **Only new rows** when the source and target use the same supported connection and the aggregate grain includes a plain timestamp column with a time zone. The column picker lists the qualifying grain columns. If the option is unavailable, the editor shows the reason. The first refresh still builds the full table to establish a baseline. A saved custom cron is shown with its exact expression.

### What "append-only" has to cover

A summary is often built from more than one table: a main fact table, plus the dimensions, lookups, and upstream models it joins to. **Only new rows** leaves an old total untouched on the assumption that *nothing* that fed it has changed. So the append-only promise has to cover the whole joined result, not just the fact table:

> Every record used by this summary — the fact rows and every joined dimension, lookup, and upstream record — is only ever added, never changed and never deleted, and any late-arriving record always has a recent date that falls inside the lookback window.

If any part of that breaks, an old total silently goes wrong. A few ways it happens:

- A row's date is corrected — an order dated 5 January is re-dated to 15 February. The old day's total still counts it and the new day's total counts it again, so the summary reports more than the source holds.
- A measure is restated in place — an amount is changed from 100 to 300 without moving its date. The old total keeps the 100.
- A **joined dimension changes** — a customer is re-pointed from one region to another, or a product's category is corrected. The fact row never moved, but the total it rolls up into is now wrong.
- A row is deleted or back-dated below the window.

The source keeps no record of where a changed row used to be, and a summary row is a total, not a copy of the underlying rows — so the Scheduler cannot detect these one by one at refresh time. That is why the contract is a promise you make, not something the system can verify on every run.

### Periodic full rebuild — the safety net

Configure **Full rebuild every N days** to periodically replace the whole materialisation from a fresh read of the source. Each of these runs also **reconciles**: it compares the older totals it had been carrying against the freshly rebuilt ones. If it finds a difference in the sealed (older-than-the-window) totals — the fingerprint of a broken append-only promise — it does three things:

1. Replaces the summary with the correct, freshly rebuilt numbers.
2. Raises an alert on the model's Health tab so you know the source stopped behaving as append-only.
3. **Suspends "Only new rows" for that summary.** Every refresh then runs a full rebuild. Once you have fixed the source, select **Resume Only new rows** on the Refresh tab and save to renew your append-only declaration.

The Refresh tab shows **Only new rows** as inactive whenever no append-only declaration is in force. The model's Health tab explains any detected drift. While the declaration is inactive, you can change the frequency, lookback or full-rebuild interval and continue using full rebuilds. If the policy changes while you are editing it, the Refresh tab reloads the current settings and asks you to reapply your changes.

The interval is measured from the last *successful* full rebuild, so a failed run never resets the clock and never discards the previous good summary.

Event logs, sensor readings, and audit trails often qualify as append-only. An orders table that people correct after the fact usually does not. Existing policies and imported older policies remain fail-closed: without an explicit append-only declaration, the Scheduler performs a full rebuild. Importing or cloning a model into a new place resets the declaration too — the summary's data source may behave differently there — so re-confirm and re-enable **Only new rows** after an import.

> **Tip — fixed an old record? Run a full rebuild.**
> Sometimes a change happens to data that's already "in the past" — someone corrects the amount on an old invoice, voids a transaction from last month, or enters a record late with an old date on it. If that record falls outside the summary's usual refresh window, the summary won't know it changed, and the numbers it shows will be a little off until something re-reads the whole table.
>
> The fix is simple: run a **full rebuild** once. Open **Aggregates → My Aggregates**, find the aggregate, and click **Rebuild now** on its card. A full rebuild always reads every row from scratch, so it doesn't matter how old the change was or which day it belongs to — the numbers come back correct. It takes a bit longer than a quick refresh, but it's the one action that's always safe.
>
> As a rule of thumb: any time you fix, delete, or backdate something in your source data, run a full rebuild afterwards on any aggregate built from that data — just to be sure.

---

## Pause a schedule, rebuild now or view history

Choose **Manual only** in **Aggregates → Refresh** and click **Save changes** to turn off recurring rebuilds. A valid ready aggregate can still serve. SLA retries stop as well. If a storage or source schema change invalidates the summary, or a rebuild was interrupted, the Scheduler rebuilds it once while the schedule stays off. Source update events can also lead to a rebuild.

For an immediate full rebuild, a modeller with edit access can open **Aggregates → My Aggregates** and use **Rebuild now** on the card. This leaves its regular schedule in place.

Click **History** on that card to see up to five recent runs, their rebuild methods and outcomes. A failed attempt may include its error. **Scheduler Job History** in the Scheduler panel shows the platform jobs, including the aggregate refresh sweep.

---

## Viewing scheduler job history

Open the **Scheduler** panel in Model Builder and scroll to **Scheduler Job History**. This read-only table lists every registered scheduler job with its durable last status, completion time, last error, next run, and whether the last run was scheduled or manual. Use the table's page controls to see more jobs. The system retains the latest record per job and prunes older completed history after the configured retention period. It refreshes every 30 seconds. **Not run yet** means that job has no execution-ledger record yet; it does not mean the job failed.

Modellers and project administrators with edit access to the open model, tenant administrators, and system administrators can view this history. Viewers and Model viewers cannot. The list covers the whole platform, so modellers, project administrators, and tenant administrators receive status, timing, next run, and trigger source only; raw outcome and error details are returned only to system administrators. Selecting a model does not limit the list to that model.

---

## Overdue refreshes and invalidation

The freshness indicator can report an overdue refresh while a valid previous build still answers. If Tessallite invalidates a build, for example after the load pipeline reports a source update, it uses another eligible route until the aggregate rebuild succeeds. Check the result's freshness information and the aggregate's **History** to see what happened.

---

## Related

- [Use the AI Optimiser](use-the-ai-optimiser.md)
- [Configure Aggregates](configure-aggregates.md)
- [Run a Refresh](run-a-refresh.md)
- [Workspace Settings](../admin/workspace-settings.md)

---

← [Report a Source Table Update](report-source-update.md) | [Home](../index.md) | [Scheduler Dependencies →](scheduler-dependencies.md)
