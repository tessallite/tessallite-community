---
title: "JDBC Connection Guide"
audience: analyst
area: Integrations
updated: 2026-07-02
---

![DBeaver New Database Connection dialog (PostgreSQL).](../assets/screencaps/connect-jdbc-dbeaver.png)

## What this covers

Tessallite exposes a PostgreSQL wire-protocol endpoint on port 5433. Any JDBC client that supports the standard PostgreSQL driver can connect — including DBeaver, Tableau, and any tool using psycopg2 or the JDBC PostgreSQL driver. No Tessallite-specific driver is required.

This article is a detailed connection reference. For a shorter walkthrough, see [Connect a BI Tool via JDBC](../getting-started/connect-a-bi-tool.md).

---

## Connection parameters

| Parameter | Value | Notes |
|-----------|-------|-------|
| Host | Hostname of the Tessallite gateway | Use the published JDBC hostname from your System Administrator. |
| Port | `5433` | Fixed. Not the standard PostgreSQL port (5432). |
| Database | Workspace slug, optionally followed by a model, a project and model, or a project, model and persona (e.g., `acme`, `acme/sales`, `acme/finance/sales`, `acme/finance/sales/analyst`) | The workspace slug is case-sensitive; the project, model and persona parts are not. This is not a real database name — it routes to the correct workspace and, optionally, scopes the connection to one model. See "Scoping to one model" below. |
| Username | Your Tessallite email address | |
| Password | Your Tessallite password or personal access token | |
| SSL | Strongly recommended for internet-facing clients; required for the optional Looker-hosted path | Add `?sslmode=require` whenever the server or client policy requires SSL. |
| Driver class | `org.postgresql.Driver` | Standard PostgreSQL JDBC driver. No Tessallite-specific driver needed. |

---

## JDBC URL format

```
jdbc:postgresql://HOST:5433/WORKSPACE_SLUG
```

Example:

```
jdbc:postgresql://analytics.example.com:5433/acme
```

With SSL:

```
jdbc:postgresql://analytics.example.com:5433/acme?sslmode=require
```

> Begin the Database field with the workspace slug. Use the forms below to scope the connection.

> Looker Studio/Data Studio direct uses this standard PostgreSQL wire path and
> does not require generated LookML or `LOOKER_GATEWAY_ENABLED`. The flag
> controls only the optional generated relation surface for Looker-hosted use.

---

## Scoping to one model

By default the Database field takes just the workspace slug, and the connection lists the published models you can access. To open the connection directly on one model, add it to the Database field:

| Form | Example | Scope |
|------|---------|-------|
| `WORKSPACE_SLUG` | `acme` | Accessible published models in the workspace |
| `WORKSPACE_SLUG/MODEL_SLUG` | `acme/sales` | One model |
| `WORKSPACE_SLUG/PROJECT_SLUG/MODEL_SLUG` | `acme/finance/sales` | One model, disambiguated by project — use this form when two projects have a model with the same name |
| `WORKSPACE_SLUG/PROJECT_SLUG/MODEL_SLUG/PERSONA_SLUG` | `acme/finance/sales/analyst` | One model, as one of your personas |

The scoped forms are useful when a workspace has many models and you only need one, or when you are connecting a tool (such as Superset or a hand-written script) to a single dataset. An unknown or inaccessible model or project is refused at connection time.

The workspace slug must match exactly, including case. The project, model and persona parts are matched without regard to case: `acme/Finance/Sales` opens the same model as `acme/finance/sales`. The model part may be the model's slug, its name or its id.


The query router scopes a base JDBC relation to the caller’s effective persona, including its field and row restrictions. Select an available persona variant to request that view explicitly.

### Connecting as a persona

If your access to a model is limited by personas, you always work as one of them:

- With one persona, it applies automatically.
- With several, name one in the Database field, for example `acme/finance/sales/analyst`. The model's own table name, its KPI scorecard and its Named Queries then all follow that persona. A persona that does not exist, or that is not assigned to you, is refused at connection time.

Only users without persona limits, and models without persona restrictions, need no persona.

---

## Connect with DBeaver

1. Open DBeaver.
2. Click **New Database Connection** (plug icon in toolbar).
3. Select **PostgreSQL** and click **Next**.
4. Fill in Host, Port (`5433`), Database (workspace slug, or workspace/model to scope to one model), Username, and Password.
5. Click **Test Connection**. A "Connected" dialog confirms success.
6. Click **Finish**.
7. Expand the connection in the left panel to see schemas and columns.

---

## Connect with Tableau

1. Open Tableau Desktop.
2. In the **Connect** pane, under **To a Server**, select **PostgreSQL**.
3. Enter the Gateway hostname in **Server**.
4. Enter `5433` in **Port**.
5. Enter the workspace slug in **Database**.
6. Enter your credentials and click **Sign In**.

---

## Connect with Apache Superset

1. Log in to Superset.
2. Go to **Data** > **Databases** > **+ Database**.
3. Select **PostgreSQL** as the database type.
4. In the **SQLAlchemy URI** field, enter:
   ```
   postgresql://USER:PASSWORD@HOST:5433/WORKSPACE_SLUG
   ```
   Replace `USER`, `PASSWORD`, `HOST`, and `WORKSPACE_SLUG` with your Tessallite credentials and gateway address.
5. Click **Test Connection** to verify.
6. Click **Connect**.
7. Navigate to **SQL Lab** to run queries against Tessallite models, or create datasets from the connection for use in charts and dashboards.

> Superset connects via the standard PostgreSQL driver (psycopg2). No additional driver installation is needed.

---

## Driver note

Tessallite uses the PostgreSQL wire protocol. Use the standard `org.postgresql.Driver` (JDBC) or `psycopg2` (Python). No special driver is required.

Prepared statements work the way BI tools and drivers use them: the driver
sends the query with placeholders and its parameter values over the protocol
(for example `PreparedStatement` in JDBC), and each execution is bound to your
model and persona. The SQL statements `PREPARE` and `EXECUTE` are not part
of Tessallite's SQL: typed into a query they are rejected as invalid SQL, like
any other statement Tessallite does not recognise. Use your driver's prepared
statements instead. `DEALLOCATE` is the one exception: some drivers send
`DEALLOCATE ALL` on their own when they reuse a pooled connection, so the
gateway accepts any `DEALLOCATE` statement and does nothing.

For PostgreSQL and Redshift sources, a valid query that returns no rows still
returns its declared result columns to the JDBC gateway. Empty and non-empty
results therefore have the same column shape. Use explicit SQL aliases when a
portable result name is important across source engines.

Each statement uses one model and persona scope. Run separate statements to
query different personas. The PostgreSQL notices in your client show how
Tessallite served the query.

The JDBC session is read-only. Use `SET application_name` to label a connection
and `RESET application_name` to restore its startup label. `SHOW` and
`current_setting()` report the effective session values. The gateway refuses
unsupported setting changes, such as setting a different time zone or statement
timeout. A failed table listing returns SQLSTATE `57P03`. Retry the metadata read
on the same connection.

When the router returns a capped result, the JDBC driver receives a warning with the rows that fit. If a result exceeds the hard row or memory budget, the query is refused and no partial rows are returned.

---

## Connection lifetime

A JDBC connection keeps its original sign-in token. When the token expires,
the next statement returns SQLSTATE `28000` with `Session has expired` and
the gateway closes the connection. Set your connection pool to discard that
connection and open a fresh one. If your tool supplies a session token
directly, obtain a current token before reconnecting. This holds even while
the sign-in service is unavailable, because the expiry is read from the token.

A connection also has a size allowance for what it keeps between statements:
its prepared statements, open cursors, `SET app.*` values and application name.
The name given at startup and a different name set later both count. A startup
name or a statement that would exceed the allowance is refused with SQLSTATE `54000`, and everything the connection
already holds keeps working. Close prepared statements or cursors your tool no
longer uses, or reconnect.

## Transactions

Tessallite accepts every PostgreSQL form of starting and ending a transaction, for example `BEGIN READ ONLY`, `START TRANSACTION`, `COMMIT` and `END`. Many tools send one when you open a read-only connection.

Two limits apply. Each statement reads the data as it is at that moment, so an isolation level such as `REPEATABLE READ` does not hold the data still between two statements. `ROLLBACK TO SAVEPOINT` is refused while a `SET LOCAL` value is set; use `ROLLBACK` instead.

## Troubleshooting

| Symptom | Likely cause | Resolution |
|---------|-------------|------------|
| Connection refused on port 5433 | Gateway not running or wrong host | Verify Gateway service is up with your System Admin |
| `FATAL: database "X" does not exist` | Wrong workspace slug | Verify slug with Tenant Admin (case-sensitive) |
| `Unknown model 'X' in ...` or `Invalid database name` at connect time | Model or project slug in a scoped Database field is wrong | Check the model/project slugs with your Modeller; the error message lists the accepted formats |
| Authentication failed | Wrong username or password | Use your Tessallite email and password or personal access token |
| SSL error | Server requires SSL | Append `?sslmode=require` to the JDBC URL |
| No tables visible | No published models | A Modeller must publish at least one model |
| New columns or tables missing after a model was just published | Your tool read the catalogue once when it connected, so a mid-session publish is not visible yet | Disconnect and reconnect the connection in your BI tool; the refreshed catalogue then shows the new model |
| SQLSTATE `54000` naming prepared statements, cursors and session settings | Prepared statements, cursors, `SET app.*` values or application names exceed the connection allowance | Shorten the startup name, use `RESET application_name` to release a replacement, or close unused statements and cursors. An administrator can raise `GATEWAY_JDBC_SESSION_STATE_MAX_BYTES` |
| A generated LookML relation reports support disabled | Optional Looker adapter is default-off | Enable `LOOKER_GATEWAY_ENABLED=true` only when validating a Looker-hosted project |

---

## Related

See [function support by channel](../modelling/function-reference.md#function-support-by-channel) for the supported function lists, SQL/source restrictions and differences from native XMLA/Excel and Agent expressions.

- [Connect a BI Tool via JDBC](../getting-started/connect-a-bi-tool.md)
- [Excel XMLA Connection Guide](excel-xmla-connection-guide.md)
- [Power BI Connection Guide](powerbi-connection-guide.md)
- [Looker Studio Direct Connection](looker-studio-connection-guide.md)
- [Optional Looker-hosted LookML Workflow](looker-studio-via-looker-guide.md)
- [Common Errors](../troubleshooting/common-errors.md)

---

← [Monitoring Stack](../system-admin/monitoring-stack.md) | [Home](../index.md) | [Looker Studio Direct Connection →](looker-studio-connection-guide.md)
