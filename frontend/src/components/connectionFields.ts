import type React from "react";
import type { ConnectionCreate } from "../api/types";

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

export interface ConnField {
  key: string;
  label: string;
  type?: "text" | "password" | "number" | "byteCap" | "select" | "file" | "checkbox";
  required?: boolean;
  options?: { value: string; label: string }[];
  defaultValue?: string;
  placeholder?: string;
  helperText?: string;
  fileFormat?: "pem";
  group: "credentials" | "config";
  /** Only show when another field equals a specific value */
  showWhen?: { field: string; value: string };
}

// ---------------------------------------------------------------------------
// Connection field definitions per type
// ---------------------------------------------------------------------------

// Constitution 4.18: optional session time zone, for the types that can set
// one. BigQuery and SQL Server cannot, so they do not offer it.
const TIME_ZONE_FIELD: ConnField = {
  key: "time_zone", label: "conn.field.timeZone", placeholder: "UTC", group: "config",
  helperText: "conn.field.timeZoneHelper",
};

const PG_TLS_FIELDS: ConnField[] = [
  {
    key: "ssl_mode", label: "conn.field.sslMode", type: "select", group: "config",
    options: [
      { value: "", label: "conn.field.sslModeDefault" },
      { value: "disable", label: "conn.field.sslModeDisable" },
      { value: "require", label: "conn.field.sslModeRequire" },
      { value: "verify-ca", label: "conn.field.sslModeVerifyCa" },
      { value: "verify-full", label: "conn.field.sslModeVerifyFull" },
    ],
  },
  {
    key: "ssl_root_cert", label: "conn.field.sslRootCert", type: "file", fileFormat: "pem",
    helperText: "conn.field.sslRootCertHelper", group: "credentials",
  },
];

const PG_FIELDS: ConnField[] = [
  { key: "host", label: "conn.field.host", required: true, placeholder: "db.example.com", group: "credentials" },
  { key: "port", label: "conn.field.port", type: "number", defaultValue: "5432", required: true, group: "credentials" },
  { key: "database", label: "conn.field.database", placeholder: "your_database", required: true, group: "credentials" },
  { key: "username", label: "conn.field.username", required: true, group: "credentials" },
  { key: "password", label: "conn.field.password", type: "password", required: true, group: "credentials" },
  ...PG_TLS_FIELDS,
  {
    key: "schema", label: "conn.field.defaultSchema", placeholder: "public", group: "config",
    helperText: "conn.postgresql.defaultSchemaHelper",
  },
  {
    key: "write_access", label: "conn.field.writeAccess", type: "checkbox",
    group: "config",
    helperText: "conn.postgresql.writeAccessHelper",
  },
  TIME_ZONE_FIELD,
];

const BQ_FIELDS: ConnField[] = [
  { key: "project_id", label: "conn.bigquery.projectId", required: true, placeholder: "my-gcp-project", group: "credentials" },
  {
    key: "service_account_json", label: "conn.bigquery.serviceAccountKey", type: "file", required: true,
    helperText: "conn.bigquery.serviceAccountHelper", group: "credentials",
  },
  {
    key: "write_access", label: "conn.field.writeAccess", type: "checkbox",
    group: "config",
    helperText: "conn.bigquery.writeAccessHelper",
  },
  // Constitution 2.17: the connection's own query-cost cap, set by an
  // administrator. Blank on an edit removes the cap; blank on a new
  // connection takes the installation default.
  {
    key: "bq_max_bytes_billed", label: "conn.bigquery.maxBytesBilled", type: "byteCap",
    placeholder: "1000000000000", group: "config",
    helperText: "conn.bigquery.maxBytesBilledHelper",
  },
];

const HADOOP_SPARK_FIELDS: ConnField[] = [
  { key: "host", label: "conn.field.host", required: true, placeholder: "spark-thrift.example.com", group: "credentials" },
  { key: "port", label: "conn.field.port", type: "number", defaultValue: "10000", required: true, group: "credentials" },
  { key: "database", label: "conn.field.database", defaultValue: "default", required: true, group: "credentials" },
  {
    key: "auth_method", label: "conn.field.authentication", type: "select", required: true, defaultValue: "NOSASL",
    options: [
      { value: "NOSASL", label: "conn.spark.authNone" },
      { value: "LDAP", label: "conn.spark.authLdap" },
    ],
    group: "credentials",
  },
  { key: "username", label: "conn.field.username", required: true, group: "credentials", showWhen: { field: "auth_method", value: "LDAP" } },
  { key: "password", label: "conn.field.password", type: "password", required: true, group: "credentials", showWhen: { field: "auth_method", value: "LDAP" } },
  {
    key: "schema", label: "conn.field.defaultSchema", group: "config",
    helperText: "conn.spark.schemaHelper",
  },
  {
    key: "write_access", label: "conn.field.writeAccess", type: "checkbox",
    group: "config",
    helperText: "conn.spark.writeAccessHelper",
  },
  TIME_ZONE_FIELD,
];

const REDSHIFT_FIELDS: ConnField[] = [
  { key: "host", label: "conn.redshift.clusterEndpoint", required: true, placeholder: "cluster.abc123.us-east-1.redshift.amazonaws.com", group: "credentials" },
  { key: "port", label: "conn.field.port", type: "number", defaultValue: "5439", required: true, group: "credentials" },
  { key: "database", label: "conn.field.database", required: true, group: "credentials" },
  { key: "username", label: "conn.field.username", required: true, group: "credentials" },
  { key: "password", label: "conn.field.password", type: "password", required: true, group: "credentials" },
  ...PG_TLS_FIELDS,
  {
    key: "schema", label: "conn.field.defaultSchema", placeholder: "public", group: "config",
    helperText: "conn.redshift.defaultSchemaHelper",
  },
  {
    key: "write_access", label: "conn.field.writeAccess", type: "checkbox",
    group: "config",
    helperText: "conn.redshift.writeAccessHelper",
  },
  TIME_ZONE_FIELD,
];

const SNOWFLAKE_FIELDS: ConnField[] = [
  { key: "account", label: "conn.snowflake.accountIdentifier", required: true, placeholder: "xy12345.us-east-1.aws", group: "credentials",
    helperText: "conn.snowflake.accountHelper",
  },
  { key: "username", label: "conn.field.username", required: true, group: "credentials" },
  { key: "password", label: "conn.field.password", type: "password", required: true, group: "credentials" },
  { key: "database", label: "conn.field.database", required: true, group: "credentials" },
  { key: "schema", label: "conn.field.defaultSchema", placeholder: "PUBLIC", group: "config",
    helperText: "conn.snowflake.defaultSchemaHelper",
  },
  { key: "warehouse", label: "conn.snowflake.computeWarehouse", placeholder: "COMPUTE_WH", group: "config",
    helperText: "conn.snowflake.warehouseHelper",
  },
  { key: "role", label: "conn.snowflake.role", placeholder: "PUBLIC", group: "config",
    helperText: "conn.snowflake.roleHelper",
  },
  {
    key: "write_access", label: "conn.field.writeAccess", type: "checkbox",
    group: "config",
    helperText: "conn.snowflake.writeAccessHelper",
  },
  TIME_ZONE_FIELD,
];

const DATABRICKS_FIELDS: ConnField[] = [
  { key: "server_hostname", label: "conn.databricks.serverHostname", required: true, placeholder: "adb-1234567890123456.7.azuredatabricks.net", group: "credentials",
    helperText: "conn.databricks.serverHostnameHelper",
  },
  { key: "http_path", label: "conn.databricks.httpPath", required: true, placeholder: "/sql/1.0/warehouses/abcdef1234567890", group: "credentials",
    helperText: "conn.databricks.httpPathHelper",
  },
  { key: "access_token", label: "conn.databricks.accessToken", type: "password", required: true, group: "credentials",
    helperText: "conn.databricks.accessTokenHelper",
  },
  { key: "catalog", label: "conn.databricks.catalog", placeholder: "main", group: "config",
    helperText: "conn.databricks.catalogHelper",
  },
  { key: "schema", label: "conn.field.defaultSchema", placeholder: "default", group: "config",
    helperText: "conn.databricks.defaultSchemaHelper",
  },
  {
    key: "write_access", label: "conn.field.writeAccess", type: "checkbox",
    group: "config",
    helperText: "conn.databricks.writeAccessHelper",
  },
];

const SQLSERVER_FIELDS: ConnField[] = [
  { key: "host", label: "conn.field.host", required: true, placeholder: "sql-server.example.com", group: "credentials" },
  { key: "port", label: "conn.field.port", type: "number", defaultValue: "1433", required: true, group: "credentials" },
  { key: "database", label: "conn.field.database", required: true, group: "credentials" },
  { key: "username", label: "conn.field.username", required: true, group: "credentials" },
  { key: "password", label: "conn.field.password", type: "password", required: true, group: "credentials" },
  { key: "schema", label: "conn.field.defaultSchema", placeholder: "dbo", group: "config",
    helperText: "conn.sqlserver.defaultSchemaHelper",
  },
  { key: "driver", label: "conn.sqlserver.odbcDriver", group: "config",
    helperText: "conn.sqlserver.odbcDriverHelper",
  },
  {
    key: "encrypt", label: "conn.sqlserver.encryptConnection", type: "select",
    defaultValue: "default",
    options: [
      { value: "default", label: "conn.sqlserver.encryptDefault" },
      { value: "true", label: "conn.sqlserver.encryptEnabled" },
      { value: "false", label: "conn.sqlserver.encryptDisabled" },
    ],
    group: "config",
    helperText: "conn.sqlserver.encryptHelper",
  },
  {
    key: "trust_server_certificate", label: "conn.sqlserver.trustCertificate", type: "checkbox",
    group: "config",
    helperText: "conn.sqlserver.trustCertificateHelper",
  },
  {
    key: "write_access", label: "conn.field.writeAccess", type: "checkbox",
    group: "config",
    helperText: "conn.sqlserver.writeAccessHelper",
  },
];

export const CONN_FIELDS: Record<string, ConnField[]> = {
  postgresql: PG_FIELDS,
  bigquery: BQ_FIELDS,
  hadoop_spark: HADOOP_SPARK_FIELDS,
  redshift: REDSHIFT_FIELDS,
  snowflake: SNOWFLAKE_FIELDS,
  databricks: DATABRICKS_FIELDS,
  sqlserver: SQLSERVER_FIELDS,
  // Legacy alias so any old ``connection_type="jdbc"`` row still resolves
  // to the Spark/Hive field set (Phase C legacy fallback).
  jdbc: HADOOP_SPARK_FIELDS,
};

// ---------------------------------------------------------------------------
// Source / Target config field definitions
// ---------------------------------------------------------------------------

const HADOOP_SPARK_SOURCE_FIELDS: ConnField[] = [
  { key: "database", label: "conn.field.database", defaultValue: "default", group: "config" },
  { key: "table", label: "conn.field.table", required: true, group: "config" },
];

const SNOWFLAKE_SOURCE_FIELDS: ConnField[] = [
  { key: "schema", label: "conn.field.schema", defaultValue: "PUBLIC", required: true, group: "config" },
  { key: "table", label: "conn.field.table", required: true, group: "config" },
];

const REDSHIFT_SOURCE_FIELDS: ConnField[] = [
  { key: "schema", label: "conn.field.schema", defaultValue: "public", required: true, group: "config" },
  { key: "table", label: "conn.field.table", required: true, group: "config" },
];

const DATABRICKS_SOURCE_FIELDS: ConnField[] = [
  { key: "schema", label: "conn.field.schema", defaultValue: "default", required: true, group: "config" },
  { key: "table", label: "conn.field.table", required: true, group: "config" },
];

const SQLSERVER_SOURCE_FIELDS: ConnField[] = [
  { key: "schema", label: "conn.field.schema", defaultValue: "dbo", required: true, group: "config" },
  { key: "table", label: "conn.field.table", required: true, group: "config" },
];

export const SOURCE_TARGET_FIELDS: Record<string, ConnField[]> = {
  bigquery: [
    { key: "dataset", label: "conn.field.dataset", required: true, group: "config" },
    { key: "table", label: "conn.field.table", required: true, group: "config" },
  ],
  postgresql: [
    { key: "schema", label: "conn.field.schema", defaultValue: "public", required: true, group: "config" },
    { key: "table", label: "conn.field.table", required: true, group: "config" },
  ],
  hadoop_spark: HADOOP_SPARK_SOURCE_FIELDS,
  redshift: REDSHIFT_SOURCE_FIELDS,
  snowflake: SNOWFLAKE_SOURCE_FIELDS,
  databricks: DATABRICKS_SOURCE_FIELDS,
  sqlserver: SQLSERVER_SOURCE_FIELDS,
  jdbc: HADOOP_SPARK_SOURCE_FIELDS, // legacy alias, Phase C
};

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

export function invalidByteCap(field: ConnField, value = ""): boolean {
  return field.type === "byteCap" && value !== "" && !/^0*[1-9][0-9]*$/.test(value);
}

export function buildJsonFromFields(
  fields: ConnField[],
  values: Record<string, string>,
  group: "credentials" | "config",
): Record<string, unknown> {
  const result: Record<string, unknown> = {};
  for (const f of fields) {
    if (f.group !== group) continue;
    if (f.type === "checkbox") {
      // Always emit the boolean — even false — so toggling off the
      // checkbox actually clears the flag on the stored config rather
      // than silently keeping the old value.
      result[f.key] = (values[f.key] ?? f.defaultValue ?? "") === "true";
      continue;
    }
    const val = values[f.key] ?? f.defaultValue ?? "";
    if (!val) continue;
    if (f.key === "encrypt") {
      if (val === "true" || val === "false") result[f.key] = val === "true";
      continue;
    }
    if (f.key === "service_account_json") {
      try { result[f.key] = JSON.parse(val); } catch { result[f.key] = val; }
      continue;
    }
    if (invalidByteCap(f, val)) throw new Error("conn.bigquery.invalidByteCap");
    result[f.key] = f.type === "number" || f.type === "byteCap" ? exactNumber(val) : val;
  }
  return result;
}

// A whole number beyond the range a JavaScript number holds exactly, such as a
// large BigQuery byte cap, is sent as its decimal text: Number() would round it
// and the server parses the text exactly.
function exactNumber(val: string): number | string {
  const parsed = Number(val);
  return /^\s*\d+\s*$/.test(val) && !Number.isSafeInteger(parsed) ? val.trim() : parsed;
}

export function buildConnectionDraft(
  displayName: string,
  connectionType: ConnectionCreate["connection_type"],
  values: Record<string, string>,
): ConnectionCreate {
  const fields = CONN_FIELDS[connectionType] ?? [];
  return {
    display_name: displayName,
    connection_type: connectionType,
    credentials: buildJsonFromFields(fields, values, "credentials"),
    config: buildJsonFromFields(fields, values, "config"),
  };
}

export function isFieldVisible(
  field: ConnField,
  values: Record<string, string>,
): boolean {
  if (!field.showWhen) return true;
  return (values[field.showWhen.field] ?? "") === field.showWhen.value;
}

export function getDefaultValues(fields: ConnField[]): Record<string, string> {
  const defaults: Record<string, string> = {};
  for (const f of fields) {
    if (f.defaultValue) defaults[f.key] = f.defaultValue;
  }
  return defaults;
}
