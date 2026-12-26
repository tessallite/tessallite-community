---
title: "System Configuration"
audience: system-admin
area: system-admin
updated: 2026-12-17
---

# System Configuration

![Settings precedence chain](../assets/illustrations/settings-precedence-chain.svg)

![System Admin — Configuration tab with sectioned settings accordions.](../assets/screencaps/system-configuration-tab.png)

## What this covers

The Configuration tab in System Admin lets you tune platform-wide settings across six sections: authentication, daily maintenance schedule, query timeouts, result limits and rate limiting, general settings, and a read-only view of the environment variables from the `.env` file.

## Tabs

| Tab | Purpose |
|---|---|
| **Auth** | Session lifetime and security settings. |
| **Daily schedule** | What time each daily maintenance task runs (aggregate cleanup, source schema check, AI advisor, predictive aggregate check, pocket table cleanup). Each shows a time picker in UTC. |
| **Timeouts** | Source connection and query timeouts, KPI listing and evaluation, planner catalogue reads, and deployment notifications. |
| **Ceilings** | Result, cache and rate limits, pivot cells and dimensions, agent prompt and sampling limits, glossary batches and Anthropic thinking settings. |
| **General** | Every other system setting, for example pocket tables, aggregates, the AI optimizer and model provider options. |
| **Environment** | Read-only view of values from the host `.env` file (database DSN, JWT key, ports, CORS, mail server, directory sign-in, shared rate-limit store). |

The tab loads the saved values when it opens. A refresh keeps your edits and pauses saving. If the refresh fails, select **Retry** in the error message. If a refresh finds a saved value that conflicts with your unsaved edit, the field shows the saved value. Choose **Use saved value** or **Keep my edit** to resolve the conflict.

## Rate limiting and the per-replica ceiling

The **Enforce tenant query rate limits** switch applies the **Requests per tenant per minute** ceiling (`rate_limit.per_minute`). Each tenant has one allowance shared by JDBC and all XMLA addresses used by Excel and Power BI. A data query uses one slot. XMLA returns HTTP 429 with a `Retry-After` header when the allowance is exhausted. JDBC returns a query error with the retry delay.

Metadata browsing, connection setup and sign-in leave the query allowance available. The per-address sign-in ceiling (`rate_limit.login_per_minute`) defaults to 10 failed web and XMLA password sign-ins. Set it to 0 to turn off this per-address ceiling. Web sign-in uses the refreshed value. The gateway applies changes after it restarts (see [Gateway settings apply after a gateway restart](#gateway-settings-apply-after-a-gateway-restart)).

By default, each gateway replica holds its own tenant query counters in memory. With three replicas, a tenant can make up to three times the configured number of queries per minute. A replica starts with empty counters whenever it restarts.

This is fine for a single-instance deployment (the usual local or small setup), where there is exactly one replica and the configured number is the real ceiling. It matters once you scale horizontally and want a single, shared ceiling across every replica. To get that, point the `RATE_LIMIT_STORAGE_URI` environment variable (in the host `.env`, shown read-only on the **Environment** tab) at a shared store such as a Redis or Memcached server — for example `redis://my-redis-host:6379/0`. With a shared store configured, all replicas count against the same buckets and the configured number becomes the true platform-wide ceiling. Leaving `RATE_LIMIT_STORAGE_URI` empty keeps the default per-replica in-memory behaviour.

**Tip:** if you are seeing more requests get through than the number you set, count your replicas first — the most common cause is the per-replica tally, not a broken limit. Either set `RATE_LIMIT_STORAGE_URI` to a shared store, or pin the replica count, or simply divide your intended ceiling by the number of replicas.

The separate **Gateway query rate limit** (`gateway.query_rate_limit_per_minute`) limits execute and drill-through calls the gateway makes to the query router. A single client query can generate several of these calls. This downstream limit is per replica.

## Who can edit it

Only the **system_admin** role can read or write here. Tenant admins, modelers, and viewers do not see the tab. Backend endpoints (`GET /api/v1/system/settings`, `PUT /api/v1/system/settings/{key}`) reject any other role.

## How values resolve

Settings on this page apply across the installation. Tenant administrators cannot override these system keys. Project and model settings apply only where the product defines settings for those scopes. For workspace audit and query log retention, a system administrator uses **Workspaces → Audit and query log settings**.

## Editing a setting

1. Sign in as a system administrator and open System Admin → Configuration.
2. Use the search box at the top to filter by key, section, or description.
3. Find the setting you want to change. The default and the current value are displayed inline.
4. Edit the value, then click **Save**. **Reset** restores the registry default for that key. A text setting whose default is blank can be saved blank. If a value is refused, the reason appears under the control.

## Background retry sweeps

Three background sweeps pick up work that could not be finished at the moment it was requested. Each has its time set by two settings in the **Scheduler** group, an hour and a minute (UTC), and each setting holds one cron field such as `1`, `*/6` or `*`.

| Sweep | Settings | Default | What it picks up |
|---|---|---|---|
| Webhook retry | `scheduler.webhook_drain_hour`, `scheduler.webhook_drain_minute` | 01:10, once a day | Pending webhook deliveries and failed alert emails whose retry delay has elapsed. |
| Table removal retry | `scheduler.physical_cleanup_drain_hour`, `scheduler.physical_cleanup_drain_minute` | 01:25, once a day | Aggregate and pocket tables of deleted objects whose immediate removal from the target failed. |
| AI advisor dispatch | `scheduler.ai_run_dispatch_hour`, `scheduler.ai_run_dispatch_minute` | Minute 40 of every hour | AI advisor runs that were accepted as queued but did not start at once. |

Each sweep also runs once whenever the scheduler service starts.

Normal work does not wait for these sweeps: a webhook is sent, a table is removed and an advisor run is started at the moment of the request. The sweeps exist for the cases where that first attempt failed. The webhook and table removal sweeps run once a day to keep background load low, because every run visits every tenant; the cost is that a retry can wait about a day after it becomes eligible. The AI advisor sweep reads few rows and runs every hour, so a queued run waits at most an hour:

- A retryable webhook failure becomes eligible after 10, 60 and then 300 seconds respectively. Each retry waits for a sweep after its delay. Three failed retries exhaust the budget. See [Webhooks](../admin/webhooks.md).
- A table that could not be removed stays in the target, and keeps using storage there, until the next run.
- A queued AI advisor run that did not start is started on the next run of its sweep, however long it has waited. Waiting in the queue is never a failure. A run ends as failed only when it was handed over for execution and returned an error, when it ran longer than **AI advisor maximum run time** (`optimizer.ai_run_max_seconds`, 60 minutes by default) and was stopped, when it was started and nothing is executing it any more (after the wait set in **AI advisor wait before a started run with no executor is failed**, `optimizer.ai_run_claim_grace_seconds`), or when the optimizer did not accept it in the number of start attempts set in **AI advisor start attempts before a run is failed** (`scheduler.ai_run_dispatch_max_attempts`, 5 by default). A run whose model was disabled, or whose aggregations or AI optimizer were switched off, before it started ends as cancelled, with the reason shown in the run log.

To retry sooner, widen the schedule. Hour `*` with a fixed minute runs a sweep once an hour. Hour `*` with minute `*` runs it every minute. These settings take effect when the scheduler service restarts.

## Tenants excluded from scheduled work

`scheduler.excluded_tenants` (Scheduler group) holds tenant slugs separated by commas, for example `old-pilot,sandbox-2`. The scheduler does not visit a tenant named there: no scheduled refresh of its aggregates, pockets, Named Query results or KPI snapshots, no SLA or schema checks, no retention purges and no retry sweeps. The tenant itself stays active. Its users can still sign in and query, and work they start themselves still runs.

Use it for tenants that are kept but no longer need background work, such as finished pilots and test tenants. Each tenant the scheduler visits costs database connections and time on every sweep, so excluding the ones that do not need it keeps the others prompt.

Do not use it for a tenant whose data must stay fresh: its aggregates, pockets, Named Query results and KPI snapshots are no longer refreshed on schedule, and its old audit, query-log and delivery records are no longer purged.

The list is empty by default. A change takes effect when the scheduler service restarts. Each sweep's recorded outcome states how many tenants it left out.

## Restart-required settings

![Yellow restart-required banner with the How to restart link.](../assets/screencaps/system-restart-banner.png)

The query router, optimizer, scheduler, model service, and agent service check for saved live settings every five seconds while running. Reload the browser after changing pivot limits. A new pivot uses the configured cell limit for its row request, display and export. The row and column dimension limits control the pickers. The AI advisor maximum run time applies to new runs after the refresh. Settings marked as requiring restart, such as schedules, apply when the affected service restarts. Saving one shows a yellow banner. It lists each saved setting and, in brackets, the services that still run on the previous value. If a stored schedule value is invalid at startup, the service logs the setting name and uses its default.

The **How to restart** button explains the next steps. Save open work and close Excel before a redeploy, then follow the restart or redeploy procedure for your installation. The local development stack uses fast-deploy; installed deployments use their operations guide. A setting leaves the banner when every service listed for it has restarted with the saved value, or when you save the previous value again. For example, after you change `scheduler.retirement_hour` the banner shows `scheduler.retirement_hour (scheduler)` until the scheduler restarts. Each service records the values it read at its last start. If you run several replicas of a service, restart all of them: the banner follows the latest start.

## Gateway settings apply after a gateway restart

The gateway — the service that Excel, Power BI and JDBC/SQL tools connect to — reads system settings once, when it starts. A change you save here is stored straight away and the gateway starts using it after a restart. This applies to:

- the rate limits (`rate_limit.*`) as the gateway enforces them, and the gateway query rate limit (`gateway.query_rate_limit_per_minute`);
- the gateway query limits and timeouts (`gateway.*`, for example the query byte ceiling and the JDBC row buffer cap);
- the Excel (XMLA) session settings (`xmla.*`).

These settings are marked as requiring a restart. Saving one shows it in the yellow pending-restart banner. Follow the restart or redeploy procedure for your installation, then reload this page: the banner no longer lists the setting once the gateway runs on the saved value. On a Community installation, running `./install.sh` again does not restart the gateway: restart its container as the bundle README describes under "Day-2 operations", "Restart one service".

## Standard SQL functions only

`query.standard_sql_functions_only` (Security section, default **on**) decides which functions a query may call. With it on, a query may use the functions the SQL parser recognises (for example `UPPER`, `DATE_TRUNC`, `TO_CHAR`, `COALESCE`, `SUM`, `RANK`), the mathematical functions, the clock functions (`NOW`, `STATEMENT_TIMESTAMP`, `CLOCK_TIMESTAMP` and similar), and a short approved list (`AGE`, `MAKE_DATE` and similar). Functions that reveal the source database, schema, server version or connection identity are refused even when the parser recognises them. For example, this setting blocks `CURRENT_DATABASE()`, `CURRENT_USER` and `VERSION()`. A query that calls a refused function stops before it reaches the source, for every user, with a message that names the function.

**Why it matters.** A source-specific function is not part of the model, so the model, column security and row security cannot govern it:

- a function that runs SQL text (`query_to_xml` and `dblink` in PostgreSQL) can read any table the connection's database user can read, outside the model and outside row security;
- a function that changes the session (`set_config`, `nextval`) changes the database connection for the queries that use it after;
- a function that waits or reads files (`pg_sleep`, `pg_read_file`, `read_csv`) can hold connections or read the server's files.

**When to turn it off.** Only when every user of every model may run any function the source allows, and the connection's database user is limited to the model's tables. Turning it off keeps column security and row security on the columns and rows the model reads, but not on what a source-specific function reads.

**Example.** `SELECT region, SUM(amount) FROM sales GROUP BY region` runs. `SELECT query_to_xml('SELECT * FROM payroll', true, true, '') FROM sales` is refused: "This query calls a function that is not standard SQL (query_to_xml)".

### Session settings: time zone, date format, character set

Some tools send a session function or `SET` command to fix the time zone, the date format or the character set before their queries. With this setting on, such a statement is refused. Set these values on the connection, not in queries. That is how other semantic layers and BI tools handle it:

- **On the connection, set by an administrator.** Tableau's *Initial SQL* and Looker's *After connect statements* run once when a connection opens. dbt's semantic layer and Cube take session parameters from the connection profile or the driver options. A user's query never changes them.
- **As driver or connection properties.** The character set is a property of the driver connection: PostgreSQL `client_encoding`, the MySQL JDBC `characterEncoding` parameter, Oracle `NLS_LANG`. Session formats such as Snowflake `TIMEZONE` and `DATE_OUTPUT_FORMAT`, or Oracle `NLS_DATE_FORMAT`, are set as connection parameters or by the connection's initial statement.

In Tessallite:

- **Time zone:** set the connection's **Time zone** field (see [Add a data source](../modelling/add-a-data-source.md)). Every session Tessallite opens on that connection runs in that zone.
- **Date format:** not needed. Tessallite returns dates and timestamps as typed values; the client tool formats them, so a session date format would change nothing a user sees.
- **Character set:** set by the driver, not the query. The database drivers Tessallite uses decode text into Unicode, so a query never needs to set the session character set. If a source stores text in a legacy encoding, set the encoding on the source database or its database user.

## Environment tab

![System Configuration — read-only Environment panel.](../assets/screencaps/bootstrap-env-panel.png)

The Environment tab shows read-only values from the host's `.env` file: the system DB DSN, the Fernet credential-encryption key, the JWT signing key, the system administrator's email and password, the gateway's JDBC and XMLA ports, the internal service URLs, the CORS allow-list, the mail server for alert e-mail, the directory server for sign-in, the Kerberos keytab, and the shared rate-limit store. `(empty)` means the value is not set. Secrets are masked (`***** (32 chars)`) and the DSN's password is redacted, so an operator can verify what is in effect without exposing credentials.

To change any of these values, edit `.env` on the host and follow the restart or redeploy procedure for your installation. See [Credentials and the .env file](credentials-and-env.md) for the full procedure.

## Per-key reference

The complete catalog of every system-level key, its type, default, restart flag, and description is generated from the registry at `docs/guides/guides_configuration-reference.md`. Regenerate after any registry change with:

```
python tessallite/scripts/gen_config_reference.py
```

## Related

- [Configure Environment Variables](configure-environment-variables.md)
- [Credentials and the .env file](credentials-and-env.md)
- [Workspace settings (tenant level)](../admin/workspace-settings.md)
- [Project settings](../admin/project-settings.md)
- [Model configuration](../admin/model-configuration.md)

---

← [Configure Environment Variables](configure-environment-variables.md) | [Home](../index.md) | [Credentials and the .env File →](credentials-and-env.md)
