---
title: "Manage Connections"
audience: modeller
area: modelling
updated: 2026-08-11
---

## What this covers

The **Connections** panel manages reusable credentials and endpoints for a project. A connection answers "how does Tessallite reach this database or source system?" It is not the same thing as a model source. A source answers "which schema or dataset from that connection is added to this model?"

Use this page when the help icon is opened from the Connections panel or the standalone Connections page.

---

## What belongs in a connection

| Field | Purpose |
|---|---|
| Display name | Human-readable name shown when modellers bind sources and targets. |
| Connection type | PostgreSQL, BigQuery, Hadoop/Spark, or another configured connector. |
| Credentials | Secrets such as password, service-account JSON, or token material. |
| Config | Non-secret options such as schema defaults, dataset, write access, and connector flags. |

Credentials are stored by the backend and are never shown back in full after save. Edit screens may show previews or blank password fields; leaving a password blank preserves the saved secret.

### Why secrets must never go in Config

Think of the two boxes differently. **Credentials** is a locked box: Tessallite scrambles everything you put in it, and nobody -- not even another user on your team -- can read it back. **Config** is a labelled box with a glass lid: it holds the harmless "where to look" details, and anyone who can view the project can see straight through it.

Put a password in the glass box and everyone can read it. So Tessallite refuses. If you try to save a Config entry whose name looks like a secret -- anything containing `password`, `secret`, `token`, `key`, `credential`, or a whole connection string -- the save is rejected and the message tells you which entry to move. If an older connection was created before this check existed and still has something secret-looking in Config, Tessallite hides it when the connection is displayed, so it cannot leak to a viewer.

The same rule applies to an LLM provider's Config section. The provider API key has its own locked box; the Config section is for plain settings such as the Google project and location.

**Example.** You are wiring up a Snowflake connection.

- Right: Credentials holds `password`. Config holds `warehouse` and `schema`.
- Wrong: Config holds `db_password`. Tessallite rejects the save and asks you to move it to Credentials.

---

## PostgreSQL and Redshift TLS

Choose a **TLS mode** when adding or editing a PostgreSQL or Redshift connection.

| Mode | What it does |
|---|---|
| Driver default | Uses the driver's default behaviour. It can fall back to a plaintext session. |
| Disable TLS (`disable`) | Connects without TLS. |
| Require TLS (`require`) | Requires an encrypted session without verifying the server certificate. |
| Verify certificate (`verify-ca`) | Requires TLS and a server certificate signed by a trusted CA. |
| Verify certificate and hostname (`verify-full`) | Also checks that the connection hostname matches the certificate. |

Use **Verify certificate and hostname** to verify the source's identity.
For either verification mode, upload or paste a **TLS root certificate** in
PEM format if the source uses a private CA. A supplied certificate bundle is
the trust store for this connection. If you leave the certificate unset,
Tessallite uses the system trust store.

In the API, set `config.ssl_mode` and provide the optional PEM string in
`credentials.ssl_root_cert`. The saved certificate is kept when left blank
during an edit. Use **Remove stored value** to return to the system trust store.

## BigQuery query-cost caps

An administrator sets the cap in the BigQuery connection dialog, in
**Maximum bytes billed per user query**. The edit dialog shows the cap in force.
Enter a positive whole number of bytes using digits only, for example `1000000000000` for 1 TB; a
user query that would bill more is stopped. Clear the field and save to remove
the cap. A new connection left blank starts with the installation's default
cap, and changing that default does not alter existing connections. In the API
the value is `config.bq_max_bytes_billed`; an unset or null value means
uncapped. The API accepts the cap as a number or as decimal text. A cap above
9007199254740991 bytes is returned as decimal text, in connection reads and in
project export files, so that a browser keeps the exact byte count. User queries, including their DDL, use the connection's cap.
Tessallite's own work runs uncapped: aggregate builds and refreshes, calendar
tables, source profiling and validation probes.
A user query that would bill more than the cap is refused with a message naming
the connection's query-cost limit, so the user can narrow the query or ask an
administrator to raise the cap.
When BigQuery reports a table as not found, Tessallite looks the table up. A
table stored in a different location from the connection's location is reported
as a location mismatch, not as a missing table: set the connection's location to
the dataset's location.

When creating a connection, saving an edit or testing a pending edit, an invalid
cap is rejected with a validation response naming `config.bq_max_bytes_billed`.
Use a positive whole number of bytes; zero, negative numbers, Boolean values and
fractional numbers are invalid. A rejected edit leaves the saved connection unchanged.

## Typical workflow

1. Open the project.
2. Open **Connections** from the Model Builder toolbelt, or open the project Connections page.
3. Click **Add Connection**.
4. Enter a display name and select the connection type.
5. Fill the required fields for the connector.
6. Click **Test** before saving. A successful test confirms the gateway can authenticate and reach the endpoint.
7. Save the connection.
8. Go to **Sources & Targets** to bind schemas, datasets, model sources, or writable targets to this connection.

---

## Test results

The test button checks network reachability, authentication, and connector-specific credential shape. It does not prove that every table a modeller later wants is accessible. Table access is validated when a source is added and tables are discovered.

For BigQuery, a successful connection test confirms that the service-account JSON is valid. Dataset-level permissions are still checked when the dataset is used as a source or target.

When supplying BigQuery credentials, upload the service-account object with
`type` set to `service_account` and non-empty `private_key`, `client_email` and
`token_uri` strings. Save and editing Test refuse incomplete or malformed key
objects. A successful live Test also checks sign-in; the structural check alone
does not prove that Google accepts the key.

---

## Editing and deleting

Editing a connection updates future reads and writes that use that connection. Existing sources remain bound to the same connection record, so a corrected host, token, or service account takes effect without recreating all model tables.

A credential field you leave blank means "keep the saved value". That lets you change the host without retyping the password. Use the **Value action** control beside a credential field when you need a different result:

| Choice | What happens |
|---|---|
| **Keep stored value** | Leave the saved value alone. |
| **Store an empty value** | Keep the field, with no text in it. Use this only when the source accepts a present but empty value. |
| **Remove stored value** | Remove the field completely. |

**Store an empty value** and **Remove stored value** are offered only for optional fields. A required field, such as the host, port, database, password or BigQuery key file, can only be kept or replaced in the dialog. The connection API saves endpoint changes as configured. A PostgreSQL or Redshift connection with a missing or empty host, port or database reports a connection error when used; it never uses Tessallite's own database or driver defaults. Explicitly removing a BigQuery key through the connection API, whether stored as a key file or flattened service-account fields, saves the change and marks the connection **Credentials required**; attempts to use it report missing credentials until a replacement key is supplied. When a Spark connection is switched from LDAP to no authentication, its saved username and password are removed.

**Test** and **Save** use the same choices, and **Test** checks the connection type currently selected in the dialog. To enter a replacement after choosing empty or remove, choose **Enter a value**. Saved passwords are never filled back into the form.

### After a source password changes

New work uses the updated credentials. A query already running can still be using an older connection. Closing that connection locally does not prove that the source has stopped its query. Ask your administrator to check the source when a timeout says cancellation could not be confirmed. Do not assume that a stopped progress indicator means the remote work has stopped.

Deleting a connection can be blocked when sources or targets still depend on it. Remove or rebind those sources first. If deletion is allowed, any object still pointing at the old connection will stop working.

### Re-pointing a source to another connection

A modeller or administrator can change the connection of a source in **Sources & Targets** (edit the source and choose another connection). The source's connector type always follows its connection. Re-pointing takes effect at once: every deployed model that reads the source, and every report on it, answers from the new connection without a new deploy. When deployed models read the source, Tessallite first lists them with their recorded reports and saves only after you confirm. The change is recorded in the audit log, the new connection's behaviour is measured, and the model's aggregates and pockets are rebuilt before they serve again. To try a test connection without changing live reports, add a copy of the source on that connection instead. When the new connection is another kind of database, sync the columns of the source's tables next. The two databases can use one type name for different things: for example, `timestamp` is a date and time in PostgreSQL, but only a row counter in SQL Server. Syncing reads the real types again.

---

## Related

- [Add a Data Source](add-a-data-source.md)
- [Add Tables to a Model](add-tables-to-a-model.md)
- [Supported Data Sources](../integrations/supported-data-sources.md)

---

← [Create a Project](create-a-project.md) | [Home](../index.md) | [Add a Data Source →](add-a-data-source.md)
