import { useEffect, useRef, useState } from "react";
import { safeLocalGet } from "../../utils/safeLocalStorage";
import { copyToClipboard } from "../../utils/copyToClipboard";
import {
  publicAddinUrl,
  publicEdgeOrigin,
  publicGatewayHttpUrl,
  publicGatewayJdbcHost,
  publicGatewayJdbcPort,
  publicQueryRouterBaseUrl,
} from "../../api/apiBase";
import { useParams } from "react-router-dom";
import {
  Accordion,
  AccordionDetails,
  AccordionSummary,
  Alert,
  Box,
  Button,
  Chip,
  IconButton,
  Link,
  Tab,
  Tabs,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import ContentCopyIcon from "@mui/icons-material/ContentCopy";
import DownloadIcon from "@mui/icons-material/Download";
import ExpandMoreIcon from "@mui/icons-material/ExpandMore";
import HelpOutlineIcon from "@mui/icons-material/HelpOutline";
import CheckIcon from "@mui/icons-material/Check";
import { useModel, useProject } from "../../api/hooks";
import { ui } from "../../theme/tokens";
import { useT } from "../../i18n";
import { officeManifestVersion } from "@tessallite/shared-ui/utils/addinManifestVersion.mjs";

// ---------------------------------------------------------------------------
// Public addresses: configured values only (apiBase.ts), never the browser's
// ---------------------------------------------------------------------------

// Shown in place of an address that is not configured, next to a warning.
const EDGE_PLACEHOLDER = "<tessallite_url>";
const GATEWAY_URL_PLACEHOLDER = "<gateway_url>";
const GATEWAY_HOST_PLACEHOLDER = "<gateway_host>";

function storedOverride(storageKey: string): string | null {
  const value = typeof window !== "undefined" ? safeLocalGet(storageKey, "").trim() : "";
  return value ? value : null;
}

interface ResolvedEndpoints {
  queryRouterUrl: string;
  queryRouterConfigured: boolean;
  gatewayHttpUrl: string;
  gatewayJdbcHost: string;
  gatewayEndpointsConfigured: boolean;
  gatewayJdbcPort: string;
  mcpOrigin: string;
  mcpOriginConfigured: boolean;
}

// The user's Settings override wins over the deployment's configured value.
function resolveEndpoints(): ResolvedEndpoints {
  const queryRouterUrl = publicQueryRouterBaseUrl(storedOverride("builder.settings.queryRouterUrl"));
  const gatewayHttpUrl =
    storedOverride("builder.settings.gatewayHttpUrl")?.replace(/\/+$/, "") ?? publicGatewayHttpUrl();
  const gatewayJdbcHost = storedOverride("builder.settings.gatewayJdbcHost") ?? publicGatewayJdbcHost();
  const gatewayJdbcPort = storedOverride("builder.settings.gatewayJdbcPort") ?? publicGatewayJdbcPort();
  const edgeOrigin = publicEdgeOrigin();
  return {
    queryRouterUrl: queryRouterUrl ?? publicQueryRouterBaseUrl(null, EDGE_PLACEHOLDER)!,
    queryRouterConfigured: queryRouterUrl !== null,
    gatewayHttpUrl: gatewayHttpUrl ?? GATEWAY_URL_PLACEHOLDER,
    gatewayJdbcHost: gatewayJdbcHost ?? GATEWAY_HOST_PLACEHOLDER,
    gatewayEndpointsConfigured: gatewayHttpUrl !== null && gatewayJdbcHost !== null && !!gatewayJdbcPort,
    gatewayJdbcPort: gatewayJdbcPort || "<gateway_port>",
    // The MCP server derives every service address from TESSALLITE_URL.
    mcpOrigin: edgeOrigin ?? EDGE_PLACEHOLDER,
    mcpOriginConfigured: edgeOrigin !== null,
  };
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

type CopyStatus = "idle" | "copied" | "manual";

function selectElementText(element: HTMLElement | null): void {
  if (!element || typeof window === "undefined" || typeof document === "undefined") {
    return;
  }
  const selection = window.getSelection?.();
  if (!selection || typeof document.createRange !== "function") {
    return;
  }
  try {
    const range = document.createRange();
    range.selectNodeContents(element);
    selection.removeAllRanges();
    selection.addRange(range);
  } catch {
    // Best-effort selection; text in <pre> stays manually selectable.
  }
}

function CodeBlock({ code }: { code: string }) {
  const t = useT();
  const [copyStatus, setCopyStatus] = useState<CopyStatus>("idle");
  const preRef = useRef<HTMLPreElement | null>(null);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const requestIdRef = useRef(0);

  useEffect(() => {
    requestIdRef.current += 1;
    if (timerRef.current !== null) {
      clearTimeout(timerRef.current);
      timerRef.current = null;
    }
    setCopyStatus("idle");
  }, [code]);

  useEffect(() => {
    return () => {
      requestIdRef.current += 1;
      if (timerRef.current !== null) {
        clearTimeout(timerRef.current);
        timerRef.current = null;
      }
    };
  }, []);

  async function handleCopy() {
    const requestId = ++requestIdRef.current;
    if (timerRef.current !== null) {
      clearTimeout(timerRef.current);
      timerRef.current = null;
    }
    const copied = await copyToClipboard(code);
    if (requestIdRef.current !== requestId) {
      return;
    }
    if (copied) {
      setCopyStatus("copied");
      timerRef.current = setTimeout(() => {
        timerRef.current = null;
        setCopyStatus("idle");
      }, 1800);
    } else {
      selectElementText(preRef.current);
      setCopyStatus("manual");
    }
  }

  const tooltipTitle =
    copyStatus === "copied"
      ? t("endpoints.copiedToClipboard")
      : copyStatus === "manual"
        ? t("endpoints.copyManualFallback")
        : t("common.copy");

  return (
    <Box>
      <Box sx={{ position: "relative" }}>
        <Box
          component="pre"
          ref={preRef}
          sx={{
            m: 0,
            p: 1.5,
            pr: 5,
            bgcolor: "grey.900",
            color: "grey.100",
            borderRadius: 1,
            fontSize: "0.72rem",
            fontFamily: "monospace",
            whiteSpace: "pre-wrap",
            wordBreak: "break-all",
            overflowX: "auto",
          }}
        >
          {code}
        </Box>
        <Tooltip title={tooltipTitle}>
          <IconButton
            size="small"
            onClick={() => void handleCopy()}
            sx={{
              position: "absolute",
              top: 4,
              right: 4,
              color: copyStatus === "copied" ? "success.light" : "grey.400",
              "&:hover": { color: "grey.100" },
            }}
          >
            {copyStatus === "copied" ? (
              <CheckIcon fontSize="small" />
            ) : (
              <ContentCopyIcon fontSize="small" />
            )}
          </IconButton>
        </Tooltip>
      </Box>
      {copyStatus === "manual" && (
        <Typography
          variant="caption"
          color="warning.main"
          role="status"
          sx={{ display: "block", mt: 0.5 }}
        >
          {t("endpoints.copyManualFallback")}
        </Typography>
      )}
    </Box>
  );
}

// Shown above a panel whose public address is not configured, so its examples
// carry a placeholder. Users must not share an address the deployment never stated.
function AddressNotConfiguredWarning({ configured, messageKey }: { configured: boolean; messageKey: string }) {
  const t = useT();
  if (configured) {
    return null;
  }
  return (
    <Alert severity="warning" sx={{ mb: 1.5, py: 0.5 }}>
      {t(messageKey)}
    </Alert>
  );
}

// ---------------------------------------------------------------------------
// Per-endpoint panels
// ---------------------------------------------------------------------------

interface EndpointPanelProps {
  modelId: string;
  modelSlug: string;
  tenantSlug: string;
  projectSlug: string;
  endpoints: ResolvedEndpoints;
}

// The `database` startup param supported by the JDBC gateway (Bug-5878):
// <tenant>, <tenant>/<model>, or <tenant>/<project>/<model>. This panel is
// opened for one specific model, so it defaults to the fully-scoped form
// when the project slug has loaded; falls back to tenant/model otherwise.
function scopedJdbcDatabase(tenantSlug: string, projectSlug: string, modelSlug: string) {
  if (projectSlug) {
    return `${tenantSlug}/${projectSlug}/${modelSlug}`;
  }
  return `${tenantSlug}/${modelSlug}`;
}

function RestApiEndpoint({ modelId, modelSlug, endpoints }: EndpointPanelProps) {
  const t = useT();
  const [tab, setTab] = useState(0);

  const baseUrl = endpoints.queryRouterUrl.endsWith("/api/v1")
    ? endpoints.queryRouterUrl
    : `${endpoints.queryRouterUrl}/api/v1`;

  const curlExample = `curl -X POST "${baseUrl}/execute" \\
  -H "Content-Type: application/json" \\
  -H "Authorization: Bearer <your_token>" \\
  -d '{
    "model_id": "${modelId}",
    "raw_query": "SELECT region, SUM(revenue) FROM ${modelSlug} GROUP BY region",
    "client_kind": "rest"
  }'`;

  const pythonExample = `import requests

response = requests.post(
    "${baseUrl}/execute",
    headers={
        "Authorization": "Bearer <your_token>",
        "Content-Type": "application/json",
    },
    json={
        "model_id": "${modelId}",
        "raw_query": "SELECT region, SUM(revenue) FROM ${modelSlug} GROUP BY region",
        "client_kind": "rest",
    },
)
data = response.json()
print(data["rows"])`;

  const explainExample = `curl -X POST "${baseUrl}/explain" \\
  -H "Content-Type: application/json" \\
  -H "Authorization: Bearer <your_token>" \\
  -d '{
    "model_id": "${modelId}",
    "raw_query": "SELECT region, SUM(revenue) FROM ${modelSlug} GROUP BY region",
    "client_kind": "rest"
  }'`;

  return (
    <Box>
      <AddressNotConfiguredWarning configured={endpoints.queryRouterConfigured} messageKey="endpoints.edgeAddressNotConfigured" />
      <Typography variant="body2" color="text.secondary" sx={{ mb: 1.5 }}>
        {t("endpoints.restApiDescription")}
      </Typography>
      <Box sx={{ display: "flex", gap: 1, mb: 1.5, flexWrap: "wrap" }}>
        <Chip label={t("endpoints.runQuery")} size="small" variant="outlined" sx={{ borderColor: ui.green, color: ui.green }} />
        <Chip label={t("endpoints.explainRoute")} size="small" color="default" variant="outlined" />
      </Box>
      <Tabs
        value={tab}
        onChange={(_, v) => setTab(v)}
        sx={{ mb: 1, minHeight: 32 }}
        TabIndicatorProps={{ style: { height: 2 } }}
      >
        <Tab label={t("endpoints.curlTab")} aria-label={t("endpoints.curlTab")} sx={{ minHeight: 32, py: 0, textTransform: "none" }} />
        <Tab label={t("endpoints.pythonTab")} aria-label={t("endpoints.pythonTab")} sx={{ minHeight: 32, py: 0, textTransform: "none" }} />
        <Tab label={t("endpoints.explain")} aria-label={t("endpoints.explain")} sx={{ minHeight: 32, py: 0, textTransform: "none" }} />
      </Tabs>
      {tab === 0 && <CodeBlock code={curlExample} />}
      {tab === 1 && <CodeBlock code={pythonExample} />}
      {tab === 2 && <CodeBlock code={explainExample} />}
    </Box>
  );
}

function JdbcEndpoint({ modelSlug, tenantSlug, projectSlug, endpoints }: EndpointPanelProps) {
  const t = useT();
  const [tab, setTab] = useState(0);

  const scopedDbName = scopedJdbcDatabase(tenantSlug, projectSlug, modelSlug);
  const jdbcUrl = `jdbc:postgresql://${endpoints.gatewayJdbcHost}:${endpoints.gatewayJdbcPort}/${tenantSlug}`;
  const psqlCmd = `psql "host=${endpoints.gatewayJdbcHost} port=${endpoints.gatewayJdbcPort} dbname=${tenantSlug} user=<your_email> password=<your_password> sslmode=prefer"

# Query using the model slug as the table name.
SELECT region, SUM(revenue) FROM ${modelSlug} GROUP BY region`;

  const pythonExample = `import psycopg2

conn = psycopg2.connect(
    host="${endpoints.gatewayJdbcHost}",
    port=${endpoints.gatewayJdbcPort},
    dbname="${tenantSlug}",
    user="<your_email>",
    password="<your_password>",
)
cur = conn.cursor()
cur.execute("SELECT region, SUM(revenue) FROM ${modelSlug} GROUP BY region")
print(cur.fetchall())`;

  const javaExample = `// Maven: org.postgresql:postgresql:42.7.3
String url = "${jdbcUrl}";
Properties props = new Properties();
props.setProperty("user", "<your_email>");
props.setProperty("password", "<your_password>");

try (Connection conn = DriverManager.getConnection(url, props);
     Statement stmt = conn.createStatement()) {
    ResultSet rs = stmt.executeQuery(
        "SELECT region, SUM(revenue) FROM ${modelSlug} GROUP BY region"
    );
    while (rs.next()) System.out.println(rs.getString(1) + " " + rs.getLong(2));
}`;

  return (
    <Box>
      <AddressNotConfiguredWarning configured={endpoints.gatewayEndpointsConfigured} messageKey="endpoints.gatewayAddressNotConfigured" />
      <Typography variant="body2" color="text.secondary" sx={{ mb: 1.5 }}>
        {t("endpoints.jdbcDescription", { port: endpoints.gatewayJdbcPort })}
      </Typography>
      <Box sx={{ display: "flex", gap: 1, mb: 1.5, flexWrap: "wrap" }}>
        <Chip
          label={`${t("endpoints.host")}: ${endpoints.gatewayJdbcHost}`}
          size="small"
          variant="outlined"
        />
        <Chip
          label={`${t("endpoints.port")}: ${endpoints.gatewayJdbcPort}`}
          size="small"
          variant="outlined"
        />
        <Chip
          label={`${t("endpoints.database")}: ${tenantSlug}`}
          size="small"
          variant="outlined"
          sx={{ borderColor: ui.green, color: ui.green }}
        />
      </Box>
      <Alert severity="info" sx={{ mb: 1.5, py: 0.5 }}>
        {t("endpoints.jdbcDatabaseScopingInfo", { scopedName: scopedDbName })}
      </Alert>
      <Alert severity="info" sx={{ mb: 1.5, py: 0.5 }}>
        {t("endpoints.ssoPatNote")}
      </Alert>
      <Tabs
        value={tab}
        onChange={(_, v) => setTab(v)}
        sx={{ mb: 1, minHeight: 32 }}
        TabIndicatorProps={{ style: { height: 2 } }}
      >
        <Tab label={t("endpoints.psqlTab")} aria-label={t("endpoints.psqlTab")} sx={{ minHeight: 32, py: 0, textTransform: "none" }} />
        <Tab label={t("endpoints.pythonTab")} aria-label={t("endpoints.pythonTab")} sx={{ minHeight: 32, py: 0, textTransform: "none" }} />
        <Tab label={t("endpoints.javaTab")} aria-label={t("endpoints.javaTab")} sx={{ minHeight: 32, py: 0, textTransform: "none" }} />
      </Tabs>
      {tab === 0 && <CodeBlock code={psqlCmd} />}
      {tab === 1 && <CodeBlock code={pythonExample} />}
      {tab === 2 && <CodeBlock code={javaExample} />}
      <Link
        href="/help/integrations/jdbc-connection-guide.html"
        target="_blank"
        rel="noopener"
        sx={{ fontSize: "0.8rem", display: "inline-flex", alignItems: "center", gap: 0.5, mt: 1.5 }}
      >
        <HelpOutlineIcon sx={{ fontSize: 16 }} />
        {t("endpoints.jdbcSetupGuide")}
      </Link>
    </Box>
  );
}

function XmlaEndpoint({ modelSlug, tenantSlug, projectSlug, endpoints }: EndpointPanelProps) {
  const t = useT();
  // Excel handles the SSAS-style tenantless endpoint and selects the catalog
  // through XMLA properties.
  const xmlaBaseUrl = `${endpoints.gatewayHttpUrl}/api/v1/xmla`;
  const xmlaServerUrl = `${xmlaBaseUrl}/`;
  const xmlaTenantUrl = `${endpoints.gatewayHttpUrl}/api/v1/xmla/${tenantSlug}`;

  // Power BI Desktop connects through the PostgreSQL connector (DirectQuery or
  // Import), or live through its Analysis Services connector, which signs in
  // with Windows only: Kerberos in the domain, or NTLM with an e-mail and a
  // personal access token outside it (Bug-10554).

  const curlExample = `curl -X POST "${xmlaTenantUrl}" \\
  -H "Content-Type: text/xml" \\
  -H "Authorization: Basic $(echo -n '<your_email>:<your_password>' | base64)" \\
  -d '<Envelope xmlns="http://schemas.xmlsoap.org/soap/envelope/">
  <Body>
    <Discover xmlns="urn:schemas-microsoft-com:xml-analysis">
      <RequestType>DBSCHEMA_CATALOGS</RequestType>
      <Properties>
        <PropertyList>
          <Catalog>${tenantSlug}</Catalog>
        </PropertyList>
      </Properties>
    </Discover>
  </Body>
</Envelope>'`;

  const powerBiInstructions = t("endpoints.powerBiInstructions", { server: `${endpoints.gatewayJdbcHost}:${endpoints.gatewayJdbcPort}`, tenant: tenantSlug });

  // The gateway publishes each model as the catalog tenant__project__model and
  // names its cube the same (gateway dax/catalog_naming.py, Bug-9825); the bare
  // tenant slug is not a catalog Excel can select.
  const xmlaCatalog = [tenantSlug, projectSlug, modelSlug].filter(Boolean).join("__");
  const powerBiLiveInstructions = t("endpoints.powerBiLiveInstructions", { server: xmlaTenantUrl, catalog: xmlaCatalog });
  const excelInstructions = t("endpoints.excelInstructions", { server: xmlaServerUrl, catalog: xmlaCatalog });

  const [tab, setTab] = useState(0);

  return (
    <Box>
      <AddressNotConfiguredWarning configured={endpoints.gatewayEndpointsConfigured} messageKey="endpoints.gatewayAddressNotConfigured" />
      <Typography variant="body2" color="text.secondary" sx={{ mb: 1.5 }}>
        {t("endpoints.xmlaDescription")}
      </Typography>
      <Box sx={{ display: "flex", gap: 1, mb: 1.5, flexWrap: "wrap" }}>
        <Chip
          label={`${t("endpoints.tenantCatalog")}: ${tenantSlug || "<tenant_slug>"}`}
          size="small"
          variant="outlined"
          sx={{ borderColor: ui.green, color: ui.green }}
        />
        <Chip
          label={`${t("endpoints.model")}: ${modelSlug}`}
          size="small"
          variant="outlined"
        />
        <Chip label={t("endpoints.soapXmlaLabel")} size="small" variant="outlined" />
      </Box>
      <Tabs
        value={tab}
        onChange={(_, v) => setTab(v)}
        sx={{ mb: 1, minHeight: 32 }}
        TabIndicatorProps={{ style: { height: 2 } }}
      >
        <Tab label={t("endpoints.powerBiTab")} aria-label={t("endpoints.powerBiTab")} sx={{ minHeight: 32, py: 0, textTransform: "none" }} />
        <Tab label={t("endpoints.powerBiLiveTab")} aria-label={t("endpoints.powerBiLiveTab")} sx={{ minHeight: 32, py: 0, textTransform: "none" }} />
        <Tab label={t("endpoints.excelTab")} aria-label={t("endpoints.excelTab")} sx={{ minHeight: 32, py: 0, textTransform: "none" }} />
        <Tab label={t("endpoints.soapCurlTab")} aria-label={t("endpoints.soapCurlTab")} sx={{ minHeight: 32, py: 0, textTransform: "none" }} />
      </Tabs>
      {tab === 0 && (
        <Box>
          <Alert severity="info" sx={{ mb: 1.5, py: 0.5 }}>
            {t("endpoints.powerBiAuthNote")}
          </Alert>
          <Alert severity="info" sx={{ mb: 1.5, py: 0.5 }}>
            {t("endpoints.ssoPatNote")}
          </Alert>
          <Box sx={{ display: "flex", gap: 1, mb: 1.5, flexWrap: "wrap" }}>
            <Chip
              label={`${t("endpoints.host")}: ${endpoints.gatewayJdbcHost}`}
              size="small"
              variant="outlined"
            />
            <Chip
              label={`${t("endpoints.port")}: ${endpoints.gatewayJdbcPort}`}
              size="small"
              variant="outlined"
            />
            <Chip
              label={`${t("endpoints.database")}: ${tenantSlug}`}
              size="small"
              variant="outlined"
              sx={{ borderColor: ui.green, color: ui.green }}
            />
          </Box>
          <Alert severity="info" sx={{ mb: 1.5, py: 0.5 }}>
            {t("endpoints.xmlaDatabaseScopingInfo")}
          </Alert>
          <CodeBlock code={powerBiInstructions} />
          <Link
            href="/help/integrations/powerbi-connection-guide.html"
            target="_blank"
            rel="noopener"
            sx={{ fontSize: "0.8rem", display: "inline-flex", alignItems: "center", gap: 0.5, mt: 1.5 }}
          >
            <HelpOutlineIcon sx={{ fontSize: 16 }} />
            {t("endpoints.powerBiGuideLink")}
          </Link>
        </Box>
      )}
      {tab === 1 && (
        <Box>
          <Alert severity="info" sx={{ mb: 1.5, py: 0.5 }}>
            {t("endpoints.powerBiLiveNote")}
          </Alert>
          <CodeBlock code={powerBiLiveInstructions} />
          <Link
            href="/help/integrations/powerbi-connection-guide.html#connect-with-the-analysis-services-connector-live-connection"
            target="_blank"
            rel="noopener"
            sx={{ fontSize: "0.8rem", display: "inline-flex", alignItems: "center", gap: 0.5, mt: 1.5 }}
          >
            <HelpOutlineIcon sx={{ fontSize: 16 }} />
            {t("endpoints.powerBiGuideLink")}
          </Link>
        </Box>
      )}
      {tab === 2 && (
        <Box>
          <Alert severity="info" sx={{ mb: 1.5, py: 0.5 }}>
            {t("endpoints.ssoPatNote")}
          </Alert>
          <CodeBlock code={excelInstructions} />
        </Box>
      )}
      {tab === 3 && <CodeBlock code={curlExample} />}
    </Box>
  );
}

// The add-in manifest has one source: excel-plugin/manifest.xml.template. The
// image publishes the deployed manifest rendered from it at build time
// (excel-plugin/scripts/generate-manifest.sh) and the template itself beside
// it, so a custom manifest is rendered from the same template, with the same
// placeholders, for the address the user enters.
export const DEPLOYED_MANIFEST_PATH = "/excel-plugin/manifest.xml";
export const MANIFEST_TEMPLATE_PATH = "/excel-plugin/manifest.xml.template";

export function renderManifestTemplate(template: string, baseUrl: string): string {
  const version = officeManifestVersion(import.meta.env.VITE_TESSALLITE_VERSION || "");
  return template
    .split("${PLUGIN_BASE_URL}")
    .join(baseUrl.trim().replace(/\/+$/, ""))
    .split("${PLUGIN_MANIFEST_VERSION}")
    .join(version);
}

// nginx answers a missing /excel-plugin/ file with the add-in's index page, so
// a successful response is accepted only when it is a manifest.
async function fetchManifestText(path: string): Promise<string> {
  const response = await fetch(path, { cache: "no-store" });
  const text = response.ok ? await response.text() : "";
  if (!text.includes("<OfficeApp")) {
    throw new Error(`${path} is not an add-in manifest (HTTP ${response.status})`);
  }
  return text;
}

function saveXml(xml: string) {
  const blob = new Blob([xml], { type: "application/xml" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = "manifest.xml";
  a.click();
  URL.revokeObjectURL(url);
}

function McpEndpoint({ tenantSlug, endpoints }: EndpointPanelProps) {
  const t = useT();

  const claudeConfig = JSON.stringify({
    mcpServers: {
      tessallite: {
        command: "tessallite-mcp",
        env: {
          TESSALLITE_URL: endpoints.mcpOrigin,
          TESSALLITE_TENANT_ID: tenantSlug,
          TESSALLITE_EMAIL: "<your_email>",
          TESSALLITE_PASSWORD: "<your_password>",
        },
      },
    },
  }, null, 2);

  const pipInstall = `pip install tessallite-mcp
# or from the monorepo:
cd tessallite/mcp-server && pip install -e .`;

  const [tab, setTab] = useState(0);

  return (
    <Box>
      <AddressNotConfiguredWarning configured={endpoints.mcpOriginConfigured} messageKey="endpoints.edgeAddressNotConfigured" />
      <Typography variant="body2" color="text.secondary" sx={{ mb: 1.5 }}>
        {t("endpoints.mcpDescription")}
      </Typography>
      <Box sx={{ display: "flex", gap: 1, mb: 1.5, flexWrap: "wrap" }}>
        <Chip label={`${t("endpoints.tenant")}: ${tenantSlug}`} size="small" variant="outlined" sx={{ borderColor: ui.green, color: ui.green }} />
        <Chip label={t("endpoints.stdioTransport")} size="small" variant="outlined" />
      </Box>
      <Tabs
        value={tab}
        onChange={(_, v) => setTab(v)}
        sx={{ mb: 1, minHeight: 32 }}
        TabIndicatorProps={{ style: { height: 2 } }}
      >
        <Tab label={t("endpoints.claudeDesktopTab")} aria-label={t("endpoints.claudeDesktopTab")} sx={{ minHeight: 32, py: 0, textTransform: "none" }} />
        <Tab label={t("endpoints.install")} aria-label={t("endpoints.install")} sx={{ minHeight: 32, py: 0, textTransform: "none" }} />
      </Tabs>
      {tab === 0 && <CodeBlock code={claudeConfig} />}
      {tab === 1 && <CodeBlock code={pipInstall} />}
      <Alert severity="info" sx={{ mt: 1.5, py: 0.5 }}>
        <Typography variant="body2">
          {t("endpoints.mcpSupportedTools")}
        </Typography>
      </Alert>
    </Box>
  );
}

// Bug-10601 / Bug-10152: the public address Office loads the add-in from comes
// from configuration (PLUGIN_PUBLIC_URL in tessallite/.env, baked into the build
// as VITE_PLUGIN_PUBLIC_URL) or from the Community runtime configuration. The fallback is
// the same local TLS listener the Dockerfile and excel-plugin/manifest.xml use.
export const DEFAULT_PLUGIN_PUBLIC_URL = "https://localhost:3443";

export function resolvePluginPublicUrl(envValue: string | undefined): string {
  const configured = envValue?.trim();
  return configured ? configured : DEFAULT_PLUGIN_PUBLIC_URL;
}

function ExcelPluginEndpoint({ tenantSlug }: EndpointPanelProps) {
  const t = useT();
  const [serverUrl, setServerUrl] = useState(() =>
    resolvePluginPublicUrl(publicAddinUrl() ?? undefined),
  );

  const [downloadError, setDownloadError] = useState(false);

  // Deployed: the manifest this deployment publishes, exactly as built.
  // Custom: the same template rendered for the Server URL entered below.
  async function download(kind: "deployed" | "custom") {
    setDownloadError(false);
    try {
      const xml =
        kind === "deployed"
          ? await fetchManifestText(DEPLOYED_MANIFEST_PATH)
          : renderManifestTemplate(await fetchManifestText(MANIFEST_TEMPLATE_PATH), serverUrl);
      saveXml(xml);
    } catch {
      setDownloadError(true);
    }
  }

  return (
    <Box>
      <Alert severity="success" sx={{ mb: 1.5 }}>
        {t("endpoints.excelPluginAlert")}
      </Alert>

      {/* Primary: the manifest this deployment publishes */}
      <Box sx={{ mb: 1.5 }}>
        <Typography variant="body2" color="text.secondary" sx={{ mb: 0.75 }}>
          {t("endpoints.deployedManifestInfo")}
        </Typography>
        <Button
          variant="contained"
          size="small"
          startIcon={<DownloadIcon />}
          onClick={() => void download("deployed")}
          aria-label={t("endpoints.downloadDeployedManifest")}
          sx={{ textTransform: "none", mr: 1.5 }}
        >
          {t("endpoints.downloadDeployedManifest")}
        </Button>
        <Link
          href="/help/integrations/excel-add-in.html"
          target="_blank"
          rel="noopener"
          sx={{ fontSize: "0.8rem", display: "inline-flex", alignItems: "center", gap: 0.5 }}
        >
          <HelpOutlineIcon sx={{ fontSize: 16 }} />
          {t("endpoints.setupGuide")}
        </Link>
      </Box>

      {/* Secondary: generate a manifest for a custom server URL */}
      <Typography variant="body2" color="text.secondary" sx={{ mb: 0.75 }}>
        {t("endpoints.customManifestInfo")}
      </Typography>
      <TextField
        label={t("endpoints.serverUrlLabel")}
        size="small"
        fullWidth
        value={serverUrl}
        onChange={(e) => setServerUrl(e.target.value)}
        helperText={t("endpoints.serverUrlHelperText")}
        InputLabelProps={{ shrink: true }}
        sx={{ mb: 1 }}
      />
      <Box sx={{ display: "flex", gap: 1, mb: 1.5, flexWrap: "wrap" }}>
        <Chip
          label={`${t("endpoints.tenant")}: ${tenantSlug}`}
          size="small"
          variant="outlined"
          sx={{ borderColor: ui.green, color: ui.green }}
        />
      </Box>
      <Button
        variant="outlined"
        size="small"
        startIcon={<DownloadIcon />}
        onClick={() => void download("custom")}
        aria-label={t("endpoints.downloadManifest")}
        sx={{ textTransform: "none", mr: 1.5 }}
      >
        {t("endpoints.downloadManifest")}
      </Button>
      {downloadError && (
        <Alert severity="error" sx={{ mt: 1.5, py: 0.5 }}>
          {t("endpoints.manifestDownloadFailed")}
        </Alert>
      )}

      <Alert severity="info" sx={{ mt: 2, py: 0.5 }}>
        <Typography variant="body2" fontWeight={600} sx={{ mb: 0.25 }}>
          {t("endpoints.deploymentOptions")}
        </Typography>
        <Typography variant="body2" component="div">
          {t("endpoints.deploymentOptionsText")}
        </Typography>
      </Alert>
    </Box>
  );
}

// ---------------------------------------------------------------------------
// Main panel
// ---------------------------------------------------------------------------

export default function EndpointsPanel() {
  const t = useT();
  const { projectId, modelId } = useParams<{
    projectId: string;
    modelId: string;
  }>();
  const model = useModel(projectId!, modelId!);
  const project = useProject(projectId!);
  const tenantSlug = safeLocalGet("tenant_id", "");
  const modelSlug = model.data?.slug ?? modelId ?? "";
  const projectSlug = project.data?.slug ?? "";

  const [, setSettingsRev] = useState(0);
  useEffect(() => {
    if (typeof window === "undefined") {
      return;
    }
    const onSettingsChanged = () => setSettingsRev((rev) => rev + 1);
    window.addEventListener("builder-settings-changed", onSettingsChanged);
    return () => window.removeEventListener("builder-settings-changed", onSettingsChanged);
  }, []);

  const endpoints = resolveEndpoints();
  const props: EndpointPanelProps = {
    modelId: modelId!,
    modelSlug,
    tenantSlug,
    projectSlug,
    endpoints,
  };

  const [expanded, setExpanded] = useState<string | false>("rest");

  function toggle(panel: string) {
    setExpanded((prev) => (prev === panel ? false : panel));
  }

  return (
    <Box sx={{ p: 2 }}>
      <Typography variant="subtitle2" fontWeight={700} sx={{ mb: 0.5 }}>
        {t("panels.endpoints")}
      </Typography>
      <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
        {t("endpoints.description")}
      </Typography>

      <Alert severity="info" sx={{ mb: 2, py: 0.5 }}>
        {t("endpoints.authenticationInfo")}
      </Alert>

      <Alert severity="success" sx={{ mb: 2, py: 0.5 }}>
        <Typography variant="body2" fontWeight={600} sx={{ mb: 0.25 }}>
          {t("endpoints.modelExposedAsTwo")}
        </Typography>
        <Typography variant="body2" component="div">
          {t("endpoints.modelViewsInfo", { modelSlug })}
        </Typography>
        <Typography variant="caption" color="text.secondary">
          {t("endpoints.sameConnectionString")}
        </Typography>
      </Alert>

      {/* REST / Query Router */}
      <Accordion
        expanded={expanded === "rest"}
        onChange={() => toggle("rest")}
        disableGutters
        elevation={0}
        sx={{ border: 1, borderColor: "divider", mb: 1, "&:before": { display: "none" } }}
      >
        <AccordionSummary expandIcon={<ExpandMoreIcon />} sx={{ minHeight: 40 }}>
          <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
            <Typography variant="body2" fontWeight={600}>
              {t("endpoints.restApiTitle")}
            </Typography>
            <Chip label={t("endpoints.httpJsonLabel")} size="small" sx={{ bgcolor: ui.greenBg, color: ui.green, fontWeight: 500 }} />
          </Box>
        </AccordionSummary>
        <AccordionDetails sx={{ pt: 0 }}>
          <RestApiEndpoint {...props} />
        </AccordionDetails>
      </Accordion>

      {/* JDBC */}
      <Accordion
        expanded={expanded === "jdbc"}
        onChange={() => toggle("jdbc")}
        disableGutters
        elevation={0}
        sx={{ border: 1, borderColor: "divider", mb: 1, "&:before": { display: "none" } }}
      >
        <AccordionSummary expandIcon={<ExpandMoreIcon />} sx={{ minHeight: 40 }}>
          <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
            <Typography variant="body2" fontWeight={600}>
              {t("endpoints.jdbcTitle")}
            </Typography>
            <Chip label={`${t("endpoints.port")} ${endpoints.gatewayJdbcPort}`} size="small" sx={{ bgcolor: ui.purpleBg, color: ui.purple, fontWeight: 500 }} />
          </Box>
        </AccordionSummary>
        <AccordionDetails sx={{ pt: 0 }}>
          <JdbcEndpoint {...props} />
        </AccordionDetails>
      </Accordion>

      {/* XMLA / DAX */}
      <Accordion
        expanded={expanded === "xmla"}
        onChange={() => toggle("xmla")}
        disableGutters
        elevation={0}
        sx={{ border: 1, borderColor: "divider", mb: 1, "&:before": { display: "none" } }}
      >
        <AccordionSummary expandIcon={<ExpandMoreIcon />} sx={{ minHeight: 40 }}>
          <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
            <Typography variant="body2" fontWeight={600}>
              {t("endpoints.xmlaTitle")}
            </Typography>
            <Chip label={t("endpoints.powerBiExcelLabel")} size="small" color="success" />
          </Box>
        </AccordionSummary>
        <AccordionDetails sx={{ pt: 0 }}>
          <XmlaEndpoint {...props} />
        </AccordionDetails>
      </Accordion>

      {/* Excel Plugin */}
      <Accordion
        expanded={expanded === "excel"}
        onChange={() => toggle("excel")}
        disableGutters
        elevation={0}
        sx={{ border: 1, borderColor: "divider", "&:before": { display: "none" } }}
      >
        <AccordionSummary expandIcon={<ExpandMoreIcon />} sx={{ minHeight: 40 }}>
          <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
            <Typography variant="body2" fontWeight={600}>
              {t("endpoints.excelPluginTitle")}
            </Typography>
            <Chip label={t("endpoints.taskPaneAddinLabel")} size="small" sx={{ bgcolor: ui.greenBg, color: ui.green, fontWeight: 500 }} />
          </Box>
        </AccordionSummary>
        <AccordionDetails sx={{ pt: 0 }}>
          <ExcelPluginEndpoint {...props} />
        </AccordionDetails>
      </Accordion>

      {/* MCP Server */}
      <Accordion
        expanded={expanded === "mcp"}
        onChange={() => toggle("mcp")}
        disableGutters
        elevation={0}
        sx={{ border: 1, borderColor: "divider", mb: 1, "&:before": { display: "none" } }}
      >
        <AccordionSummary expandIcon={<ExpandMoreIcon />} sx={{ minHeight: 40 }}>
          <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
            <Typography variant="body2" fontWeight={600}>
              {t("endpoints.mcpServerTitle")}
            </Typography>
            <Chip label={t("endpoints.aiAssistantsLabel")} size="small" sx={{ bgcolor: ui.purpleBg, color: ui.purple, fontWeight: 500 }} />
          </Box>
        </AccordionSummary>
        <AccordionDetails sx={{ pt: 0 }}>
          <McpEndpoint {...props} />
        </AccordionDetails>
      </Accordion>

      {/* API Documentation */}
      <Box sx={{ mt: 2, display: "flex", gap: 2, flexWrap: "wrap" }}>
        {/* Edge publishes no service /docs pages; link the published help instead. */}
        <Link
          href="/help/integrations/api-reference.html"
          target="_blank"
          rel="noopener"
          sx={{ fontSize: "0.8rem", display: "inline-flex", alignItems: "center", gap: 0.5 }}
        >
          <HelpOutlineIcon sx={{ fontSize: 16 }} />
          {t("endpoints.apiReferenceHelp")}
        </Link>
        <Link
          href="/help/integrations/headless-api.html"
          target="_blank"
          rel="noopener"
          sx={{ fontSize: "0.8rem", display: "inline-flex", alignItems: "center", gap: 0.5 }}
        >
          <HelpOutlineIcon sx={{ fontSize: 16 }} />
          {t("endpoints.queryApiHelp")}
        </Link>
      </Box>
    </Box>
  );
}
