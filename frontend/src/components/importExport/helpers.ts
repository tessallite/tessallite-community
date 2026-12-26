import type { ConnectionStub, ExportBundle, ProjectImportConnectionAction } from "../../api/importExportApi";
import { CONN_FIELDS } from "../connectionFields";

// Bug-6292: the on-disk model export file is the bundle plus the authoritative
// connection stub list. Older exports omit `connections_required`; those fall
// back to deriving stubs from the snapshot.
export type ModelExportFile = ExportBundle & {
  connections_required?: ConnectionStub[];
};

export function readFileAsText(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onerror = () => reject(r.error);
    r.onload = () => resolve(String(r.result || ""));
    r.readAsText(file);
  });
}

/** An export file whose connection-bearing collection cannot be read. */
export class MalformedExportFileError extends Error {
  readonly collection: string;

  constructor(collection: string) {
    super(`${collection} contains invalid connection data`);
    this.collection = collection;
  }
}

/**
 * The rows of an optional collection of an uploaded file. A missing collection
 * is empty, as older exports omit some. Anything else must be a list of
 * objects with nonempty text connection IDs: a malformed row is refused,
 * never skipped, so no source constraint is lost.
 */
function exportRows<K extends string>(
  collection: unknown,
  name: string,
  idField: K,
): Array<Record<string, unknown> & Record<K, string>> {
  if (collection === undefined || collection === null) return [];
  if (
    !Array.isArray(collection) ||
    collection.some((row) =>
      row === null || typeof row !== "object" || Array.isArray(row) ||
      typeof row[idField] !== "string" || !row[idField].trim())
  ) {
    throw new MalformedExportFileError(name);
  }
  return collection as Array<Record<string, unknown> & Record<K, string>>;
}

function snapshotRows(bundle: ExportBundle, section: "data_sources" | "data_targets") {
  return exportRows(bundle.snapshot?.[section], `snapshot.${section}`, "project_connection_id");
}

export function stubsFromExportFile(file: ModelExportFile): ConnectionStub[] {
  const sources = snapshotRows(file, "data_sources");
  const targets = snapshotRows(file, "data_targets");
  const embedded = exportRows(file.connections_required, "connections_required", "id");
  const stubs = new Map<string, ConnectionStub>();
  const authoritative = new Set<string>();
  for (const { id, role, display_name, connection_type } of embedded) {
    if (
      stubs.has(id) ||
      (role !== "source" && role !== "target") ||
      (display_name != null && typeof display_name !== "string") ||
      (connection_type != null && typeof connection_type !== "string")
    ) {
      throw new MalformedExportFileError("connections_required");
    }
    if (connection_type) authoritative.add(id);
    stubs.set(id, {
      id, role, display_name: display_name ?? null,
      connection_type: canonicalConnectionType(connection_type ?? null),
    });
  }

  // A shared connection is source-constrained even in older target-only lists.
  // Only a populated embedded connector overrides the snapshot. A legacy
  // source label such as jdbc is not an authoritative Spark connection.
  for (const source of sources) {
    const id = source.project_connection_id;
    const stub = stubs.get(id) ?? {
      id, role: "source",
      display_name: typeof source.display_name === "string" ? source.display_name : null,
      connection_type: null,
    };
    stub.role = "source";
    if (!authoritative.has(id)) {
      const recorded = typeof source.source_type === "string" ? source.source_type : null;
      const bound = boundConnector(stub);
      if (bound && recognizedConnector(recorded) && bound !== recorded) {
        throw new MalformedExportFileError("snapshot.data_sources");
      }
      if (!bound && recorded) stub.connection_type = recorded;
    }
    stubs.set(id, stub);
  }
  for (const target of targets) {
    const id = target.project_connection_id;
    if (stubs.has(id)) continue;
    stubs.set(id, {
      id, role: "target",
      display_name: typeof target.display_name === "string" ? target.display_name : null,
      connection_type: typeof target.target_type === "string" ? target.target_type : null,
    });
  }
  return [...stubs.values()];
}

function recognizedConnector(type: string | null): boolean {
  return type !== null && type !== "jdbc" && Object.prototype.hasOwnProperty.call(CONN_FIELDS, type);
}

// The legacy ``jdbc`` connection label is the Spark/Hive connector.
function canonicalConnectionType(type: string | null): string | null {
  return type === "jdbc" ? "hadoop_spark" : type;
}

/** True when two connection types name the same connector. */
function sameConnectorType(a: string | null, b: string | null): boolean {
  return canonicalConnectionType(a) === canonicalConnectionType(b);
}

/**
 * The connector a stub is bound to, or null when nothing binds it. Only a
 * source with a recognised connector type is bound: its tables and SQL are
 * written for that connector, and the server refuses any other. A target, and
 * a stub with no recognised type (an older file whose snapshot vocabulary is
 * ``jdbc`` or ``tessallite_passthrough``), is not bound to a connector.
 */
function boundConnector(stub: ConnectionStub): string | null {
  const recorded = stub.connection_type;
  return stub.role === "source" && recognizedConnector(recorded)
    ? recorded
    : null;
}

/**
 * True when a stub may be rebound to a local connection of this type. Used
 * for the offered options, for dropping a stale selection and for allowing
 * submission, so the three always agree with the server's own check.
 */
export function acceptsConnection(stub: ConnectionStub, connectionType: string): boolean {
  const connector = boundConnector(stub);
  return connector === null || sameConnectorType(connectionType, connector);
}

/** Keep all destinations available for storage and unbound legacy sources. */
export function compatibleConnections<C extends { connection_type: string }>(
  stub: ConnectionStub,
  connections: C[],
): C[] {
  return connections.filter((c) => acceptsConnection(stub, c.connection_type));
}

/** Only the import planner knows which historical versions can be restored. */
export function projectConnectionStubs(actions: ProjectImportConnectionAction[]): ConnectionStub[] {
  return actions.map((action) => ({
    id: action.export_connection_id,
    role: action.is_source ? "source" : "target",
    display_name: action.display_name,
    connection_type: canonicalConnectionType(action.connection_type),
  }));
}

export const SECTION_KEYS = [
  { key: "connections", i18nKey: "exportDialog.sectionConnections", defaultOn: true },
  { key: "llm_configs", i18nKey: "exportDialog.sectionLlmConfigs", defaultOn: true },
  { key: "agent_config", i18nKey: "exportDialog.sectionAgentConfig", defaultOn: true },
  { key: "cross_model_recipes", i18nKey: "exportDialog.sectionCrossModelRecipes", defaultOn: true },
  { key: "project_settings", i18nKey: "exportDialog.sectionProjectSettings", defaultOn: true },
  { key: "access_bindings", i18nKey: "exportDialog.sectionAccessBindings", defaultOn: false },
] as const;
