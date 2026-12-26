import api, { type SavedLibraryScope } from "./client";

const SOAP = "http://schemas.xmlsoap.org/soap/envelope/";
const XMLA = "urn:schemas-microsoft-com:xml-analysis";
const ROWSET = "urn:schemas-microsoft-com:xml-analysis:rowset";
const XSD = "http://www.w3.org/2001/XMLSchema";
const XML_SQL = "urn:schemas-microsoft-com:xml-sql";

export interface DaxRowset {
  columns: string[];
  rows: (string | null)[][];
}

export async function executeDax(
  modelId: string,
  dax: string,
  scope: SavedLibraryScope,
  signal: AbortSignal,
): Promise<DaxRowset[]> {
  const params = new URLSearchParams({ model_id: modelId });
  if (scope.personaId) params.set("persona_id", scope.personaId);
  if (scope.factGroupId) params.set("fact_group_id", scope.factGroupId);
  for (const [id, persona] of Object.entries(scope.modelPersonas ?? {})) {
    params.append("model_persona", `${id}:${persona}`);
  }
  for (const [id, group] of Object.entries(scope.modelFactGroups ?? {})) {
    params.append("model_fact_group", `${id}:${group}`);
  }

  const xml = document.implementation.createDocument(SOAP, "Envelope");
  const append = (parent: Element, namespace: string, name: string, value?: string) => {
    const element = xml.createElementNS(namespace, name);
    if (value !== undefined) element.textContent = value;
    parent.appendChild(element);
    return element;
  };
  const body = append(xml.documentElement, SOAP, "Body");
  const execute = append(body, XMLA, "Execute");
  append(append(execute, XMLA, "Command"), XMLA, "Statement", dax);
  const properties = append(append(execute, XMLA, "Properties"), XMLA, "PropertyList");
  append(properties, XMLA, "Catalog", modelId);
  append(properties, XMLA, "Format", "Tabular");

  const { data } = await api.post<string>("/api/v1/xmla", new XMLSerializer().serializeToString(xml), {
    baseURL: "", // Always use the browser's Edge route and its session cookies.
    headers: { "Content-Type": "text/xml; charset=utf-8" },
    params,
    responseType: "text",
    signal,
  });
  const response = new DOMParser().parseFromString(data, "application/xml");
  const fault = response.getElementsByTagNameNS(SOAP, "Fault")[0];
  if (fault) throw new Error(fault.getElementsByTagNameNS("*", "faultstring")[0]?.textContent || undefined);
  const answer = response.getElementsByTagNameNS(XMLA, "ExecuteResponse")[0];
  const rowsets = Array.from(answer?.getElementsByTagNameNS(ROWSET, "root") ?? []);
  if (!rowsets.length) throw new Error();

  return rowsets.map((root) => {
    const rowType = Array.from(root.getElementsByTagNameNS(XSD, "complexType"))
      .find((element) => element.getAttribute("name") === "row");
    const fields = Array.from(rowType?.getElementsByTagNameNS(XSD, "element") ?? []).map((element) => ({
      name: element.getAttribute("name") ?? "",
      label: element.getAttributeNS(XML_SQL, "field"),
    }));
    if (!fields.length) throw new Error();
    return {
      columns: fields.map(({ name, label }) => label ?? name),
      rows: Array.from(root.children).filter((element) => element.namespaceURI === ROWSET && element.localName === "row")
        .map((row) => {
          const values = new Map(Array.from(row.children).map((cell) => [cell.localName, cell.textContent]));
          return fields.map(({ name }) => values.get(name) ?? null);
        }),
    };
  });
}
