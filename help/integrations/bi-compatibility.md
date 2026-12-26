# BI Tool Compatibility Matrix

**Audience:** analyst | **Updated:** 2026-05-25

## Overview

Tessallite exposes two connection protocols: a **PostgreSQL wire protocol** gateway (JDBC, port 5433) and an **XMLA/DAX** endpoint (port 8080, using the published URL scheme). Most BI tools connect through one of these two protocols. This page lists supported tools, the protocol each uses, and the feature coverage for each.

## Protocol summary

| Protocol | Port | Query language | Best for |
|---|---|---|---|
| **JDBC (PostgreSQL wire)** | 5433 | SQL | DBeaver, Tableau, Superset, pgAdmin, Python (psycopg2), any JDBC/ODBC client |
| **XMLA/DAX** | 8080 | DAX, MDX | Excel PivotTable, Power BI live connection |

## Compatibility matrix

| Tool | Protocol | Connect | Browse schema | Query | Aggregates | Personas | Row security | Drill-through | Guide |
|---|---|---|---|---|---|---|---|---|---|
| **Microsoft Excel** | XMLA | Pass | Pass | Pass | Pass | Pass | Pass | Pass | [Guide](excel-xmla-connection-guide.md) |
| **Power BI Desktop** | JDBC (PostgreSQL) | Pass | Pass | Pass | Pass | Persona catalogue | Persona catalogue | N/A | [Guide](powerbi-connection-guide.md) |
| **Power BI Desktop (live)** | XMLA (Analysis Services connector) | Pass* | Pass* | Pass* | Pass | Persona catalogue | Pass | N/A | [Guide](powerbi-connection-guide.md#connect-with-the-analysis-services-connector-live-connection) |
| **DBeaver** | JDBC | Pass | Pass | Pass | Pass | Persona catalogue | Persona catalogue | N/A | [Guide](jdbc-connection-guide.md) |
| **Tableau Desktop** | JDBC | Pass | Pass | Pass | Pass | Persona catalogue | Persona catalogue | N/A | [Guide](jdbc-connection-guide.md) |
| **Apache Superset** | JDBC | Pass | Pass | Pass | Pass | Persona catalogue | Persona catalogue | N/A | [Guide](jdbc-connection-guide.md) |
| **pgAdmin / psql** | JDBC | Pass | Pass | Pass | Pass | Persona catalogue | Persona catalogue | N/A | [Guide](jdbc-connection-guide.md) |
| **Python (psycopg2)** | JDBC | Pass | Pass | Pass | Pass | Persona catalogue | Persona catalogue | N/A | [Guide](jdbc-connection-guide.md) |
| **Headless REST API** | HTTP | Pass | Pass | Pass | Pass | Pass | Pass | N/A | [Guide](headless-api.md) |
| **Looker Studio / Data Studio (direct)** | JDBC | Ready for live validation | Ready for live validation | Ready for live validation | Internal | Pending live | Pending live | N/A | [Guide](looker-studio-connection-guide.md) |
| **Optional Looker-hosted workflow** | JDBC + LookML | Deferred | Internal | Internal | Internal | Deferred | Deferred | Internal | [Guide](looker-studio-via-looker-guide.md) |

**How to read the cells.** *Pass* means the feature was checked with that tool. *Persona catalogue* means the feature works over the protocol the tool uses: connect the tool to the persona's own catalogue (see Personas below) and both the persona and row security apply to every query. It has not been checked separately with each tool. *N/A* means the tool has no such feature. *Pass\** on the live Power BI row means checked in Power BI Desktop: reports with tables, matrices with subtotals and hierarchies, the chart types, cards, slicers and filters, each answer compared with Power BI's own Analysis Services engine. Drill-down and cross-filtering between visuals have not been checked yet.

## Feature notes

### Aggregates

Aggregate routing is transparent. The JDBC gateway forwards the client's SELECT unchanged. The governed query router chooses a suitable pre-built aggregate or the source while preserving the model's meaning and security. The BI tool does not need to be aware of aggregates.

### Personas

JDBC persona variants use names such as `sales_analyst`. XMLA uses qualified catalogue names such as `acme__alpha__sales__analyst`. The Headless API accepts a governed persona context.

The query router scopes a base JDBC relation to the caller’s effective persona, including its field and row restrictions. Select an available persona variant to request that view explicitly.

### Row security

Row-level security is enforced server-side when a query is bound to its
applicable rule/persona context, including persona-catalogue JDBC queries.
Clients cannot bypass an applied rule by changing BI tools.

### Drill-through

Drill-through (clicking a PivotTable cell to see the underlying detail rows) is supported in Excel via the XMLA endpoint. JDBC clients, including Power BI over the PostgreSQL connector, can achieve the same result by querying with the appropriate WHERE clause.

## Choosing a protocol

- **Excel users** should connect via XMLA. This gives full PivotTable functionality, persona support, row security, and drill-through.
- **Power BI users** should connect via the PostgreSQL connector on port 5433 in DirectQuery mode. For a live connection with hierarchies and report measures, Power BI Desktop can instead use the Analysis Services connector on the XMLA endpoint with Windows sign-in; see the [Power BI Connection Guide](powerbi-connection-guide.md). Both routes keep every query inside the Tessallite semantic layer.
- **Tableau, Superset, DBeaver** and other SQL-based tools should connect via JDBC. They get SQL access to all published models with transparent aggregate routing.
- **Looker Studio / Data Studio** uses its direct PostgreSQL route for relational reports and does not consume LookML. This route does not require `LOOKER_GATEWAY_ENABLED`.
- **Optional Looker-hosted execution** uses generated LookML and the TLS JDBC gateway; enable `LOOKER_GATEWAY_ENABLED` only when a compatible Looker instance is available for controlled validation.
- **Programmatic access** (scripts, pipelines) should use the Headless REST API for the most control, or JDBC for standard SQL integration.

See [Known limitations: BI tool compatibility](../concepts/known-limitations.md#bi-tool-compatibility) for the current constraints.

---

[Previous: Power BI Connection Guide](powerbi-connection-guide.md) | [Home](../index.md) | [Next: Supported Data Sources](supported-data-sources.md)
