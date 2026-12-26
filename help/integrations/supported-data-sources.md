---
title: "Supported Data Sources"
audience: modeller
area: Integrations
updated: 2026-05-18
---

## What this covers

Tessallite connects to backend data sources to read raw data and write pre-aggregated summaries. This article lists every supported source, its driver, connection parameters, and permission requirements.

---

## Summary

| Data source | Identifier quoting | Driver | Auth method |
|-------------|-------------------|--------|-------------|
| PostgreSQL | `"double-quote"` | asyncpg (bundled) | Username / password |
| Amazon Redshift | `"double-quote"` | asyncpg (bundled) | Username / password |
| BigQuery | `` `backtick` `` | google-cloud-bigquery (bundled) | Service account JSON key |
| Snowflake | `"double-quote"` | snowflake-connector-python (optional) | Username / password |
| Databricks SQL Warehouse | `` `backtick` `` | databricks-sql-connector (bundled) | Access token |
| Hadoop / Spark | `` `backtick` `` | pyhive (bundled) | None or LDAP |
| SQL Server | `[bracket]` | aioodbc / pyodbc (optional) | Username / password |

---

## PostgreSQL

Driver bundled. No additional installation required.

| Parameter | Value |
|-----------|-------|
| Host | Hostname or IP of the PostgreSQL server |
| Port | `5432` (default) |
| Database | PostgreSQL database name |
| User | PostgreSQL user with read access to source schemas |
| Password | PostgreSQL user password |

**Compatible managed services**: AWS RDS for PostgreSQL, Azure Database for PostgreSQL, Google Cloud SQL for PostgreSQL, Supabase, Neon.

**Permissions required**: `USAGE` on source schemas, `SELECT` on source tables. For aggregate writes: `CREATE TABLE`, `INSERT`, `DROP TABLE` on the target schema.

**Default schema**: `public`.

---

## Amazon Redshift

Uses the same asyncpg driver as PostgreSQL (Redshift is wire-compatible with PostgreSQL). No additional driver installation required.

| Parameter | Value |
|-----------|-------|
| Host | Redshift cluster endpoint |
| Port | `5439` (default) |
| Database | Redshift database name |
| User | Redshift user |
| Password | Redshift user password |

**Permissions required**: `SELECT` on source tables. For aggregate writes: `CREATE TABLE`, `INSERT`, `DROP TABLE` on the target schema.

**Default schema**: `public`.

**Filtered MODE and PERCENTILE_DISC**: with a `FILTER` clause, the ordered value and every grouping key must be a known number, date, timestamp or text without a custom collation (grouping also accepts booleans). Grouping expressions must give the same result each time they are evaluated. Tessallite refuses uncertain grouping, including random buckets. Text groups and values that differ only by trailing blanks stay separate, as in PostgreSQL. A text `PERCENTILE_DISC` must order by `value COLLATE pg_catalog.ucs_basic`, because the value it picks depends on the sort order; other text ordering is refused.

---

## BigQuery

Tessallite connects to BigQuery via the google-cloud-bigquery Python client library. No JDBC JAR is needed for the Tessallite backend; the Simba JDBC driver is only needed if BI tools connect to Tessallite's JDBC gateway.

| Parameter | Value |
|-----------|-------|
| GCP project ID | Your Google Cloud project ID |
| Dataset name | BigQuery dataset containing source tables |
| Service account key | JSON key content pasted into the credentials field |

**Permissions required**: Service account must have `bigquery.jobs.create` and `bigquery.tables.getData` IAM roles. For aggregate writes, add `bigquery.tables.create`, `bigquery.tables.updateData`, and `bigquery.tables.delete`.

**Query dialect**: Standard SQL.

**Default dataset**: The dataset specified in the connection.

**Aggregate and pocket targets**: A target always uses the project configured
on its BigQuery connection. Enter a bare dataset name such as `analytics`; do
not enter `project.dataset` or a different target project. To use data in a
different project, ask a BigQuery administrator to create a view in this
connection's project that reads the external table with its fully-qualified
name, then target that local view/project.

For a filtered STRING_AGG with DISTINCT and ORDER BY, sort by the value being collected. The value and filter must give the same result on repeated evaluation.

**SPLIT_PART**: the delimiter must be a literal. The text and the position must not use `random()`, a custom function or a subquery, because BigQuery reads them more than once and each reading could differ; such a call is refused.

---

## Snowflake

Requires `snowflake-connector-python`. Install the optional dependency: `pip install tessallite-shared[snowflake]`.

| Parameter | Value |
|-----------|-------|
| Account | Snowflake account identifier (e.g. `xy12345.us-east-1.aws`) |
| Username | Snowflake user |
| Password | Snowflake user password |
| Database | Snowflake database name |
| Schema | Default schema (default: `PUBLIC`) |
| Warehouse | Compute warehouse for query execution |
| Role | Session role (optional) |

**Permissions required**: `USAGE` on the warehouse and database, `SELECT` on source tables. For aggregate writes: `CREATE TABLE`, `INSERT`, `DROP TABLE` on the target schema.

**Default schema**: `PUBLIC`.

---

## Databricks SQL Warehouse

Uses the Databricks SQL connector (`databricks-sql-connector`), installed with the query router, model service, optimizer and scheduler. Tessallite sends Spark SQL to the warehouse.

| Parameter | Value |
|-----------|-------|
| Server Hostname | Workspace host from the warehouse's connection details (e.g. `adb-1234567890123456.7.azuredatabricks.net`) |
| HTTP Path | Warehouse HTTP path from the same page (e.g. `/sql/1.0/warehouses/abcdef1234567890`) |
| Access Token | Personal access token or service principal token |
| Catalog | Unity Catalog catalog (optional; default: the warehouse default) |
| Default Schema | Default schema (default: `default`) |
| Write access | Tick to build aggregates and calendars in Databricks |

**Permissions required**: `CAN USE` on the warehouse, `USE CATALOG` and `USE SCHEMA`, `SELECT` on source tables. For aggregate and pocket writes: `CREATE TABLE` and `MODIFY` on the target schema.

**Schema discovery** reads tables, views and columns through the connector's metadata calls, for Unity Catalog and the Hive metastore. Primary keys are not read; declare keys in the model.

**Refresh**: aggregates support incremental (delete and insert) refresh on Delta tables.

**Default schema**: `default`.

---

## Hadoop / Spark Thrift Server

Hive Thrift driver (pyhive) is bundled with Tessallite.

| Parameter | Value |
|-----------|-------|
| Host | Hostname or IP of the Spark Thrift Server |
| Port | `10000` (default) |
| Database | Hive/Spark database name |
| Authentication | `NOSASL` (default) or `LDAP` |

**Tested with**: Apache Spark 3.x Thrift Server, Apache Hive 3.x.

**LDAP authentication**: Provide username and password when auth method is set to LDAP.

**Databricks SQL Warehouse**: use the Databricks SQL Warehouse source type above.

**Default database**: `default`.

---

## SQL Server

Tessallite Core and its source-facing service images include Microsoft `ODBC Driver 18 for SQL Server` on amd64 and arm64. Leave **ODBC Driver** blank to use it. If the connection specifies Driver 17, edit the connection and clear the field or enter `ODBC Driver 18 for SQL Server`.

For a source checkout running outside those images, install `tessallite-shared[sqlserver]` for the Python connector and follow [Microsoft's instructions](https://learn.microsoft.com/en-us/sql/connect/odbc/linux/installing-the-microsoft-odbc-driver-for-sql-server-on-linux) to install Driver 18 for your distribution.

### Connection parameters

| Parameter | Value |
|-----------|-------|
| Host | Hostname or IP of the SQL Server instance |
| Port | `1433` (default) |
| Database | SQL Server database name |
| Username | SQL Server login |
| Password | SQL Server login password |
| Schema | Default schema (default: `dbo`) |
| ODBC Driver | Optional name of an installed driver. Leave blank to use the bundled driver. |
| Encrypt Connection | Use driver default leaves the TLS setting unset. The bundled driver requests TLS and validates the server certificate by default. Enabled requests TLS. Disabled makes no TLS request. The server can still require encryption. |
| Trust Server Certificate | Accept self-signed certificates (optional, non-production) |

**Compatible managed services**: Azure SQL Database, Azure SQL Managed Instance, AWS RDS for SQL Server, Google Cloud SQL for SQL Server.

**Permissions required**: `SELECT` on source tables in the connected database. For aggregate writes: `CREATE TABLE`, `INSERT`, `DROP TABLE`, and `ALTER` on the target schema.

**Identifier quoting**: SQL Server uses bracket quoting (`[schema].[table]`). Tessallite handles this automatically through the connector quoting layer.

**Default schema**: `dbo`.

**SQL Server versions**: grouping dates by week, month or quarter requires SQL Server 2022 or later, Azure SQL Database or Azure SQL Managed Instance. Earlier SQL Server versions lack the DATETRUNC function.

---

## Choosing a source type

- **PostgreSQL and Redshift** use the same asyncpg driver. Redshift is identified separately so Tessallite can apply Redshift-specific SQL dialect rules.
- **BigQuery** requires a GCP service account. Tessallite communicates via the BigQuery client library, not JDBC.
- **Snowflake** and **SQL Server** are optional dependencies. Install them only if you connect to those sources.
- **Databricks** uses its own source type, signed in with an access token.
- **Hadoop/Spark** is for environments running a Hive Thrift Server.

---

## When a Spark query is stopped

A query stops when it reaches its time limit or when you cancel it. Tessallite then tells Spark to cancel it, and Spark starts no new work for it.

Spark splits a query into many small tasks. A task that is already running can go on for a while, usually for a few seconds. A very long task, for example one that joins two large tables without a matching column, can go on for longer than a minute.

This is how Spark works. Its administrator can shorten the wait with two settings on the Spark Thrift Server:

| Setting | What it does |
|---|---|
| `spark.sql.thriftServer.interruptOnCancel` | Asks running tasks to stop when their query is cancelled. It is on by default in Spark 3.5 and off in Spark 3.2 to 3.4. |
| `spark.sql.thriftServer.queryTimeout` | Sets a time limit that Spark itself applies to every query. It is off by default. |

---

## How Databricks delivers times

Databricks delivers every date with time (`TIMESTAMP`) to other programs without its time zone, unless an optional download format is installed with its driver. This comes from the Databricks driver, not from Tessallite. It has two effects:

- A time shows the clock of the Databricks session, without a zone. A Databricks SQL warehouse uses UTC by default. For example, a sale at 14:30 in Paris in July shows as 12:30. When the clocks go back in autumn, two moments one hour apart can show the same time, unless the session uses UTC.
- A refresh cannot prove the moment its data reflects. An `AS_OF` question on Databricks data is therefore refused; see [Freshness](../querying/freshness.md).

Filters and totals are calculated inside Databricks with the full time, so they are not affected.

---

## Related

- [JDBC Connection Guide](jdbc-connection-guide.md)
- [BI Tool Compatibility Matrix](bi-compatibility.md)
- [API Authentication](api-authentication.md)
- [Aggregates Not Building](../troubleshooting/aggregates-not-building.md)
- [Common Errors](../troubleshooting/common-errors.md)

---

← [BI Tool Compatibility Matrix](bi-compatibility.md) | [Home](../index.md) | [API Authentication →](api-authentication.md)
