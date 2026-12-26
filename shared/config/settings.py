"""Bootstrap-only settings (per C-1 of the configuration revamp).

Everything that *can* live in the database lives there now and is read via
``shared.config.resolver.get_setting`` or
``shared.config.bootstrap.system_snapshot_get``. The fields below are the
strict bootstrap minimum that must exist before the system DB is reachable
or before service processes can listen for traffic:

  - the system DB DSN (chicken/egg)
  - secrets (Fernet key, JWT signing key, system admin credentials)
  - listening ports for the JDBC and XMLA gateway
  - peer service URLs used for inter-service calls
  - CORS allow-list (used by middleware before the snapshot is loaded)

Operational tuning knobs (rate limits, optimizer thresholds, result-row
caps, scheduler cadences, XMLA metadata timestamps, etc.) have moved to
``system_settings`` and are surfaced in the System Configuration UI. See
``docs/guides/guides_configuration-reference.md`` for the full per-key catalog.
"""
import base64
import logging
import os
import re
import sys

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_core import PydanticUseDefault
from pydantic_settings import BaseSettings
from functools import lru_cache

log = logging.getLogger(__name__)

_PLACEHOLDER_PREFIX = "CHANGE_ME"
# Only bypass secret validation when both the env var is set AND pytest is
# the running process.  This two-factor check makes accidental production
# activation virtually impossible.
_TESTING = (
    os.environ.get("TESSALLITE_TESTING", "").lower() in ("1", "true")
    and "pytest" in sys.modules
)


# Bug-10545: what a pytest process gets when it did not name a system database.
# ".invalid" never resolves (RFC 2606), so no connection can reach a real server.
_UNCONFIGURED_TEST_SYSTEM_DATABASE_URL = (
    "postgresql+asyncpg://system-database-url-not-set-for-tests.invalid:5432/"
    "tessallite_system"
)


def _working_directory_env_file() -> str | None:
    """The ``.env`` Settings reads from the working directory, or None in tests.

    Bug-10607: a test process (or a subprocess a test starts, which inherits
    ``PYTEST_CURRENT_TEST``) run from ``tessallite/`` would otherwise load the
    live stack's ``tessallite/.env`` (runtime DSNs, secrets). Tests get their
    settings from the environment they set up, never from the live file.
    """
    if "pytest" in sys.modules or "PYTEST_CURRENT_TEST" in os.environ:
        return None
    return ".env"


class Settings(BaseSettings):
    TRANSLATION_IMPORT_MAX_ROWS: int = Field(default=1000, ge=1)
    SYSTEM_LOGS_ENABLED: bool = True
    SYSTEM_LOG_RETENTION_DAYS: int = Field(default=30, ge=0, le=36500)
    RECEIPT_RETENTION_DAYS: int = Field(default=30, ge=0, le=36500)
    # Bug-10597: how many times one version's Git save or deploy tag may be
    # retried by hand.
    GIT_SYNC_RETRY_LIMIT: int = Field(default=3, ge=1, le=100)
    # Bug-10598: physical-cleanup retry back-off. The delay doubles after each
    # failed attempt from the base, up to the cap.
    PHYSICAL_CLEANUP_RETRY_BASE_SECONDS: int = Field(default=60, ge=1, le=86_400)
    PHYSICAL_CLEANUP_RETRY_MAX_SECONDS: int = Field(default=21_600, ge=1, le=7 * 86_400)
    # Bug-10576: shared-dimension mapping suggestions sample this many distinct
    # key values per side, for at most this many type-matched candidates.
    CONFORMED_CANDIDATE_SAMPLE_LIMIT: int = Field(default=1000, ge=1, le=100_000)
    CONFORMED_CANDIDATE_MEASURED_LIMIT: int = Field(default=25, ge=1, le=1000)
    # System DB — global PostgreSQL that stores the tenant registry + per-tenant DB URLs
    SYSTEM_DATABASE_URL: str = "postgresql+asyncpg://localhost:5432/tessallite_system"
    EMBED_REVOCATION_CACHE_MAX_ENTRIES: int = Field(default=4096, ge=1)
    # Per task set and service process, including in-progress admissions.
    BACKGROUND_TASK_MAX_ENTRIES: int = Field(default=256, ge=1)
    SETTINGS_CACHE_MAX_ENTRIES: int = Field(default=4096, ge=1)
    # Runtime DB — query-router-owned durable answer receipts.  This is a
    # separate logical database from the system/tenant model database.  The
    # application DSN is intentionally empty by default so local processes do
    # not silently write receipts into the catalog; a serving deployment must
    # provide it before acknowledging analytical answers.
    RUNTIME_DATABASE_URL: str = ""
    # Migration-owner DSN for the runtime database.  It is consumed only by
    # the existing model-service admin migration operation and is never used by
    # query-router request code.
    RUNTIME_MIGRATION_DATABASE_URL: str = ""
    # Runtime app/migration role names are configuration metadata used by the
    # runtime migration to grant receipt INSERT/SELECT plus bounded workarea
    # schema/object permissions to the query-router role.
    # Role creation and credentials remain deployment-owned secrets.
    RUNTIME_APP_ROLE: str = "tessallite_runtime_app"
    RUNTIME_MIGRATION_ROLE: str = "tessallite_runtime_migrator"
    RUNTIME_CLEANUP_ROLE: str = "tessallite_runtime_cleanup"
    # Bug-10490: one pool serves receipts, readiness and up to
    # RUNTIME_WORKAREA_MAX_CONCURRENT_BUILDS working-table builds; the engine
    # never opens fewer than that build count + 2 (shared.db.runtime).
    RUNTIME_DB_POOL_SIZE: int = Field(default=6, ge=2, le=16)
    # Query-cost cap (bytes) a NEW BigQuery connection is given when the admin
    # creating it states none; 0 = no cap. Only seeds the connection's own
    # bq_max_bytes_billed at creation, never applied at run time
    # (architecture_query-cost-caps.md).
    DEFAULT_CONNECTION_BQ_MAX_BYTES_BILLED: int = Field(default=10 * 1024 ** 3, ge=0)
    # Request-bound runtime workarea capacity. These are finite safety and
    # admission limits for disposable operand relations, not freshness or
    # retention policy. Runtime builds reserve the configured byte budget before
    # source work, then replace it with the measured PostgreSQL usage of each table.
    RUNTIME_WORKAREA_OPERAND_MAX_ROWS: int = Field(
        default=100_000, ge=1, le=10_000_000
    )
    RUNTIME_WORKAREA_OPERAND_MAX_BYTES: int = Field(
        default=64 * 1024 * 1024, ge=1, le=16 * 1024 * 1024 * 1024
    )
    RUNTIME_WORKAREA_INSERT_BATCH_ROWS: int = Field(
        default=10_000, ge=1, le=1_000_000
    )
    RUNTIME_WORKAREA_MAX_BYTES: int = Field(
        default=256 * 1024 * 1024, ge=1, le=64 * 1024 * 1024 * 1024
    )
    # Per-request cumulative caps across multi-operand composition (EXT-R1 §5.2).
    # Must satisfy operand_max_* <= request_max_* <= global max_bytes (bytes).
    RUNTIME_WORKAREA_REQUEST_MAX_ROWS: int = Field(
        default=200_000, ge=1, le=10_000_000
    )
    RUNTIME_WORKAREA_REQUEST_MAX_BYTES: int = Field(
        default=128 * 1024 * 1024, ge=1, le=64 * 1024 * 1024 * 1024
    )
    RUNTIME_WORKAREA_MAX_LIVE_ENTRIES: int = Field(
        default=128, ge=1, le=100_000
    )
    RUNTIME_WORKAREA_MAX_CONCURRENT_BUILDS: int = Field(
        default=4, ge=1, le=256
    )
    # How long a combined report waits for space or a build place that other
    # reports hold, before it is refused. 0 refuses at once.
    RUNTIME_WORKAREA_BUSY_WAIT_SECONDS: int = Field(default=10, ge=0, le=300)
    RUNTIME_WORKAREA_ORPHAN_SAFETY_SECONDS: int = Field(
        default=3600, ge=1, le=7 * 24 * 60 * 60
    )
    # Working-table reuse window (TTL). Lane 5 owner decision: 7 days by default,
    # configurable; working tables are expensive to build.
    RUNTIME_WORKAREA_ADMIT_SECONDS: int = Field(
        default=7 * 24 * 60 * 60, ge=1, le=365 * 24 * 60 * 60
    )
    RUNTIME_WORKAREA_ADMITTED_REQUEST_COMPLETION_MARGIN_SECONDS: int = Field(
        default=900, ge=1, le=7 * 24 * 60 * 60
    )
    RUNTIME_WORKAREA_CLEANUP_INTERVAL_SECONDS: int = Field(
        default=300, ge=1, le=7 * 24 * 60 * 60
    )
    RUNTIME_WORKAREA_CLEANUP_BATCH_SIZE: int = Field(
        default=64, ge=1, le=10_000
    )
    # Bug-10575: eviction pressure marks, as shares of the byte and entry
    # limits (0-1, low below high).
    RUNTIME_WORKAREA_PRESSURE_HIGH_WATER: float = Field(default=0.8, gt=0, le=1)
    RUNTIME_WORKAREA_PRESSURE_LOW_WATER: float = Field(default=0.6, gt=0, lt=1)
    # Operand reuse is opt-in until the unified materialisation lifecycle is qualified.
    RUNTIME_WORKAREA_PUBLISHED_REUSE_ENABLED: bool = False
    # System pool: 0 is unlimited; positive values cap connections.
    # Deployment maps service-specific defaults here.
    SYSTEM_DB_POOL_SIZE: int = Field(default=2, ge=0)

    # Bug-9613 / D20 and Bug-9646: request-engine pool size. Bug-10098 /
    # owner decision 2026-09-17: the upper bound of four is gone and 0 means
    # unlimited, exactly as for SYSTEM_DB_POOL_SIZE, because a two-connection
    # tenant pool let one long transaction (the hourly aggregate sweep, a KPI
    # evaluation) starve every other caller of the query-router for minutes.
    # Request services map 0 here through docker-compose (REQUEST_DB_POOL_SIZE);
    # scheduler and optimizer keep their explicit caps and admission gates.
    TENANT_DB_POOL_SIZE: int = Field(default=2, ge=0)

    # Owner decision 2026-09-30 (shared/db/pooling.py): an unlimited (0) pool
    # keeps this many connections ready and closes the extras it opens on
    # demand when they are returned; every internal connection is closed by
    # the server after DB_POOL_IDLE_TTL_SECONDS idle (0 = no TTL; needs
    # PostgreSQL 14+ for idle_session_timeout).
    DB_POOL_RETAINED: int = Field(default=2, ge=1)
    DB_POOL_IDLE_TTL_SECONDS: int = Field(default=300, ge=0)

    # Bug-13236: the server ends an internal connection left idle INSIDE a
    # transaction for this long (idle_session_timeout does not apply there),
    # so no hung wait can hold tenant locks indefinitely. -1 (default) derives
    # it from the source DDL timeout plus 300 s (the longest legitimate single
    # wait) and turns it off when unbounded DDL is enabled; 0 turns it off.
    DB_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS: int = Field(default=-1, ge=-1)

    # How often a service process probes the dedicated connection holding its
    # restart-recovery presence (shared/process_presence.py), and how long one
    # probe may take. A lost connection stops the process.
    PROCESS_PRESENCE_CHECK_SECONDS: int = Field(default=5, gt=0)
    # How often the scheduler closes work whose processes ended after a
    # service start (scheduler/src/jobs/abandoned_work.py).
    PROCESS_RECOVERY_INTERVAL_SECONDS: int = Field(default=300, gt=0)

    # Bug-9192 / RFGPT-002: max retained per-tenant request engines in THIS
    # process. The retained connection ceiling is the product of this value
    # and TENANT_DB_POOL_SIZE; an unbounded cache can still exhaust PostgreSQL
    # under a large active-tenant sweep. LRU eviction disposes oldest engines.
    TENANT_ENGINE_CACHE_MAX: int = Field(default=16, ge=1)

    # Most connections the tenant pools of THIS process keep in total; 0 = off
    # (bounded only by the two settings above). Enforced through the tenant
    # engine cache (shared/db/pooling.py): the per-tenant kept size is clamped
    # to the total and the cache holds at most total // kept size engines.
    TENANT_DB_POOL_TOTAL: int = Field(default=0, ge=0)

    # Credential encryption — Fernet symmetric key (base64-encoded, 32 bytes)
    # Generate with: from cryptography.fernet import Fernet; Fernet.generate_key().decode()
    CREDENTIAL_ENCRYPTION_KEY: str = "CHANGE_ME_generate_with_fernet"
    # Previous key for zero-downtime rotation: set the old key here, update
    # CREDENTIAL_ENCRYPTION_KEY to the new key, then call the rotation endpoint.
    CREDENTIAL_ENCRYPTION_KEY_PREVIOUS: str = ""

    # System admin — infrastructure-level credentials (no DB model)
    SYSTEM_ADMIN_EMAIL: str = "admin@tessallite.local"
    SYSTEM_ADMIN_PASSWORD: str = ""

    # Bug-9316-followup: whether a weak SYSTEM_ADMIN_PASSWORD is a HARD FAILURE at
    # Settings() construction (True) or a logged WARNING that proceeds (False).
    # The authoritative production guard is the installer's prompt-/secret-time
    # validation (deploy/local, deploy/gcp, deploy/community all enforce the same
    # floor). The runtime re-check is defence-in-depth. Defaulting it OFF stops
    # the dev/test/CI/demo `.env` (which carries a short bootstrap password) from
    # crash-looping services and failing test collection. Production installers
    # write ENFORCE_SECRET_STRENGTH=true into the deployed `.env`, so real
    # deployments keep the fatal runtime re-check. Never weaken the installer
    # validation — this flag only governs the runtime re-check, not the installer.
    ENFORCE_SECRET_STRENGTH: bool = False

    # Auth — JWT signing material (rotation requires service restart)
    JWT_SECRET_KEY: str = "CHANGE_ME_use_strong_secret_in_production"
    EXCEL_SESSION_HOURS: int = Field(default=8, ge=1, le=8)
    JWT_ALGORITHM: str = "HS256"
    # The model service persists the per-account failure quota in PostgreSQL.
    # Zero opts out. The per-client ceiling is a separate system setting.
    TESSALLITE_LOGIN_LOCKOUT_MAX_FAILURES: int = Field(default=10, ge=0)
    TESSALLITE_LOGIN_LOCKOUT_SECONDS: int = Field(default=900, gt=0)

    # Open-core Community Edition licensing. Default ON: unactivated instances
    # deny capped creates until a signed licence is installed.
    # TESSALLITE_DEV_UNLIMITED=true and LICENSE_ENFORCEMENT_ENABLED=false work only
    # in an image built for development; a released build ignores both
    # (model-service licensing_guard). Status never reports "enterprise"
    # without a verified Enterprise licence (F-031-01 / F-031-02).
    LICENSE_ENFORCEMENT_ENABLED: bool = True
    TESSALLITE_DEV_UNLIMITED: bool = False
    LICENSE_FILE: str = ""  # path to the signed license JSON (Community installs)
    # Administrators are warned this many days before the licence expires.
    LICENSE_EXPIRY_WARNING_DAYS: int = Field(default=30, ge=0)
    # Bug-9223: there is no LICENSE_PUBLIC_KEYS setting. Licences verify only
    # against the built-in Tessallite key (model-service licensing_guard).

    # Anti-exploitation: gate LLM configs that authenticate via cloud
    # service-account / OAuth (Application Default Credentials) instead of a
    # bring-your-own API key — e.g. Google Vertex AI mode (google_mode=vertex_ai).
    # That path bills the DEPLOYMENT's cloud project, not the customer's key, so
    # it is OFF by default: the LLM-config CRUD only accepts BYO API keys unless
    # an operator deliberately enables this. (Cost-leak hardening, 2026-06-23.)
    LLM_ALLOW_SERVICE_ACCOUNT_AUTH: bool = False

    # Bug-5937: catalog metadata import (DataHub/OpenMetadata/Alation) sends
    # the operator-supplied API token as an Authorization header to the
    # operator-supplied catalog URL. `http://` transport would send that
    # token in plaintext, observable/tamperable by any network
    # intermediary. OFF by default: only `https://` catalog URLs are
    # accepted. Self-hosted/on-prem deployments that genuinely run an
    # unencrypted internal catalog service can opt in explicitly; SSRF
    # host/IP blocking (private/loopback/reserved address checks) still
    # applies regardless of this flag.
    CATALOG_IMPORT_ALLOW_HTTP: bool = False
    CATALOG_IMPORT_PRIVATE_URLS: str = ""  # comma-separated exact API base URLs

    # Bug-7339: Webhook transport security. When False (default), webhook
    # endpoint URLs must use HTTPS — the HMAC signature and payload are
    # never sent over plaintext. Labs or on-prem environments behind a
    # trusted network may opt in to HTTP explicitly; SSRF host/IP blocking
    # still applies regardless. The existing ``allow_http`` parameter on
    # ``validate_webhook_url`` is now driven by this setting.
    WEBHOOK_ALLOW_HTTP: bool = False

    # Bug-8355: outbound agent-webhook multi-tenancy isolation. The dispatcher
    # shares ONE httpx connection pool across every tenant in the process. A
    # receiver that trickles bytes slowly (staying under the per-read timeout
    # and under the response-byte cap) holds its connection for as long as it
    # keeps trickling, so without a per-tenant budget one tenant's misbehaving
    # receiver can occupy the whole pool and starve every other tenant's
    # deliveries. Three knobs, all with safe defaults:
    #   * pool size (unchanged from the value the pool has always used);
    #   * how much of that pool ANY single tenant may hold at once — this is
    #     the isolation guarantee, and it must stay well below the pool size
    #     or it guarantees nothing;
    #   * an absolute wall-clock ceiling on one delivery attempt, because the
    #     httpx timeout is per-read and every arriving chunk resets it, so
    #     bytes-based and per-read guards alone cannot bound hold time.
    AGENT_WEBHOOK_MAX_CONNECTIONS: int = 20
    AGENT_WEBHOOK_MAX_CONNECTIONS_PER_TENANT: int = 5
    AGENT_WEBHOOK_ATTEMPT_DEADLINE_SEC: int = 30
    AGENT_WEBHOOK_POOL_ACQUIRE_TIMEOUT_SEC: int = 5

    # Bug-11529: how long the agent waits for the query router to answer one
    # query. Keep it above the router's source query timeout
    # (query.statement_timeout_seconds, default 120) so the router reports a
    # cancelled query itself (504) instead of the agent abandoning the call.
    AGENT_QUERY_ROUTER_TIMEOUT_SECONDS: float = Field(default=150.0, gt=0, le=3600)

    # Auth backends — ordered list tried during login.
    # Supported values: "local", "ldap", "gcp_iam", "saml", "oidc"
    AUTH_BACKENDS: str = "local"

    # LDAP configuration (used when "ldap" is in AUTH_BACKENDS)
    LDAP_ENABLED: bool = False
    LDAP_URL: str = ""
    LDAP_BIND_DN: str = ""
    LDAP_BIND_PASSWORD: str = ""
    LDAP_USER_SEARCH_BASE: str = ""
    LDAP_USER_SEARCH_FILTER: str = "(mail={email})"
    LDAP_GROUP_SEARCH_BASE: str = ""
    LDAP_GROUP_ATTRIBUTE: str = "memberOf"
    LDAP_EMAIL_ATTRIBUTE: str = "mail"
    LDAP_DISPLAY_NAME_ATTRIBUTE: str = "displayName"
    LDAP_USE_SSL: bool = True
    # LDAPS always verifies the directory server's certificate and host name.
    # A PEM file of the certificate authority that signed it, when the
    # system trust store does not hold that authority (an internal CA).
    LDAP_CA_CERT_FILE: str = ""
    # XMLA Windows sign-in: how a Kerberos principal ({upn} = user@REALM,
    # {sam} = the part before @) is found in the directory.
    LDAP_PRINCIPAL_SEARCH_FILTER: str = "(|(userPrincipalName={upn})(sAMAccountName={sam}))"
    # Keytab of the gateway's HTTP service principal. Kerberos sign-in on the
    # XMLA endpoint is accepted only when set (the Kerberos library reads the
    # same variable).
    KRB5_KTNAME: str = ""

    # GCP IAM configuration (used when "gcp_iam" is in AUTH_BACKENDS)
    GCP_IAM_ALLOWED_DOMAINS: str = ""
    GCP_IAM_AUDIENCE: str = ""

    # SAML 2.0 SP configuration (used when "saml" is in AUTH_BACKENDS)
    SAML_IDP_METADATA_URL: str = ""
    SAML_IDP_METADATA_XML: str = ""
    SAML_SP_ENTITY_ID: str = ""
    # Bug-7316: comma-separated list of trusted IdP entityIDs.  When set,
    # the SAML backend rejects metadata whose entityID is not in the list,
    # preventing metadata-swap attacks.
    SAML_ALLOWED_ENTITY_IDS: str = ""
    SAML_ATTR_EMAIL: str = "email"
    SAML_ATTR_DISPLAY_NAME: str = "displayName"
    SAML_ATTR_GROUPS: str = "groups"
    # Optional SP signing material. When both are set, AuthnRequests are signed
    # (F-021-03 / G-021-02 deployable SAML).
    SAML_SP_X509CERT: str = ""
    SAML_SP_PRIVATE_KEY: str = ""

    # JWT claims bounding (Bug-1072): SSO callbacks embed only the IdP
    # attributes referenced by row-security rules plus this allow-list,
    # and refuse to issue a token whose serialized claims exceed the cap.
    AUTH_JWT_CLAIMS_ALLOWLIST: str = ""
    AUTH_JWT_CLAIMS_MAX_BYTES: int = 4096

    # OIDC authorization-code flow configuration (used when "oidc" is in AUTH_BACKENDS)
    OIDC_ISSUER: str = ""
    OIDC_CLIENT_ID: str = ""
    OIDC_CLIENT_SECRET: str = ""
    OIDC_SCOPES: str = "openid email profile"
    OIDC_GROUPS_CLAIM: str = "groups"
    # Operator-provisioned directory credentials, keyed by Tessallite tenant slug.
    AUTH_ENTRA_PAT_DIRECTORIES: SecretStr = SecretStr("")
    AUTH_OKTA_PAT_DIRECTORIES: SecretStr = SecretStr("")

    # Gateway listen ports (read at process start)
    JDBC_PORT: int = 5433   # PostgreSQL wire protocol (V1)
    XMLA_PORT: int = 8080   # DAX/XMLA HTTP hybrid

    # Bug-8974: the gateway's /health proves its own JDBC accept loop is alive
    # with a credential-free loopback PostgreSQL SSLRequest exchange (see
    # shared/gateway_liveness.py). Without it, /health reported 200 while the
    # JDBC listener was bound-but-not-accepting and every BI client hung.
    # Switch it off ONLY on a deployment that does not serve JDBC at all;
    # leaving it on where the listener never binds turns /health into a
    # permanent 503.
    GATEWAY_HEALTH_JDBC_PROBE_ENABLED: bool = True
    # Bounds the loopback exchange. Kept well under the 5s healthcheck timeout
    # in docker-compose so a wedged listener fails the probe rather than the
    # whole HTTP request.
    GATEWAY_HEALTH_JDBC_PROBE_TIMEOUT_SECONDS: float = 2.0

    # Bug-9054: every dependency-aware /readiness probe has one bounded budget.
    # This is intentionally independent from /health and /liveness semantics;
    # a stalled metadata database must produce a readiness failure, not pin an
    # HTTP worker indefinitely or trigger a liveness restart cascade.
    READINESS_PROBE_TIMEOUT_SECONDS: float = Field(default=5.0, gt=0, le=30)

    # Bug-10076: a provider stream that opened but never produced a token was
    # unbounded — the request timeout covers only the connection, and the SSE
    # heartbeats kept the client waiting on an empty answer. This is the
    # longest gap allowed between two streamed tokens (or before the first);
    # on expiry the stream fails with a TimeoutError, which the retrying
    # adapter retries before the first token and surfaces afterwards.
    LLM_STREAM_IDLE_TIMEOUT_SECONDS: float = Field(default=30.0, gt=0, le=600)

    # Bug-8533 auto-recovery half: /health telling the truth does not RESTART
    # anything on Docker Compose or `docker run` — `restart: unless-stopped`
    # acts on process EXIT, not on health. So the gateway watches its own accept
    # loop with the same probe and exits non-zero once it is proven dead, which
    # the restart policy then recycles. Three CONSECUTIVE failures, not one: a
    # single transient miss (a scheduling stall, an accept-path retry, a
    # governor refusal under load) must never restart a working gateway — that
    # false negative is worse than the silent wedge being fixed.
    GATEWAY_JDBC_WATCHDOG_ENABLED: bool = True
    # Dormancy between probes. 60s x 3 strikes bounds the worst-case detection
    # delay at ~3 minutes, against the ~17 minutes a backlog-exhaustion probe
    # would have taken.
    GATEWAY_JDBC_WATCHDOG_INTERVAL_SECONDS: float = 60.0
    # Consecutive failures required before the process exits. A successful probe
    # resets the count to zero.
    GATEWAY_JDBC_WATCHDOG_FAILURE_LIMIT: int = 3

    # DR2-07/DR3I-06 (investor Demo RC): a live fault-injection proof for the
    # watchdog above needs the JDBC accept loop specifically dead while the
    # rest of the event loop -- including the watchdog's own probe task --
    # keeps running (Bug-8533's actual failure shape; a full process kill
    # exercises Docker's ordinary crash-recovery instead and would "pass" even
    # if the watchdog code were removed entirely). False by default: the
    # chaos-test endpoint this gates does not even get REGISTERED on the
    # FastAPI app unless explicitly turned on, so there is zero attack surface
    # in any deployment that has not opted in.
    GATEWAY_ALLOW_CHAOS_TESTING: bool = False

    # CG-C01 / DR3I-08 (investor Demo RC): the scheduler and optimizer freeze
    # controls pause process-wide background mutation. They are not a tenant
    # operation and must not be part of an ordinary shared deployment's API
    # surface. Both services register the controls only when this explicit
    # deployment-level opt-in is true.
    SCHEDULER_FREEZE_CONTROLS_ENABLED: bool = False
    SCHEDULER_BATCH_POLL_SECONDS: int = Field(default=2, ge=1)
    SCHEDULER_BATCH_REQUEST_SECONDS: int = Field(default=3, ge=1)
    SCHEDULER_BATCH_LEASE_SECONDS: int = Field(default=120, ge=3)

    # Gateway SSL/TLS (JDBC listener)
    GATEWAY_SSL_ENABLED: bool = False
    GATEWAY_SSL_CERT_FILE: str = ""
    GATEWAY_SSL_KEY_FILE: str = ""
    GATEWAY_SSL_CA_FILE: str = ""
    # F-001-08: require TLS for JDBC. When True, the gateway refuses any
    # plaintext startup (a client that did not first negotiate SSLRequest, or
    # one downgraded by an active attacker) with SQLSTATE 28000 so the tenant
    # password is never transmitted in the clear. Requires GATEWAY_SSL_ENABLED.
    #
    # Wave C #2: TLS is required BY DEFAULT (True). The startup validation
    # (gateway ``validate_transport_security``) refuses to start a gateway that
    # serves password/JWT auth with TLS disabled UNLESS the operator sets the
    # explicit local-dev opt-out ``GATEWAY_ALLOW_INSECURE_TRANSPORT=True``. This
    # closes the "production silently runs plaintext" gap while keeping a single,
    # explicit escape hatch for local dev.
    GATEWAY_SSL_REQUIRED: bool = True
    # Wave C #2: the EXPLICIT local-dev opt-out. When True the gateway may serve
    # plaintext (no TLS) — for local Docker Compose / developer stacks only. When
    # False (the default, i.e. the production posture) the gateway will not START
    # unless TLS is enabled and required; there is no silent plaintext production.
    GATEWAY_ALLOW_INSECURE_TRANSPORT: bool = False
    # Listener safety limits are available before any upstream service. A
    # separate pool classifies startup and cancel requests under the same deadline.
    GATEWAY_JDBC_HANDSHAKE_TIMEOUT_SECONDS: float = Field(30.0, gt=0, allow_inf_nan=False)
    GATEWAY_JDBC_MAX_PENDING_STARTUPS: int = Field(32, gt=0)
    GATEWAY_JDBC_MAX_CONNECTIONS: int = Field(500, gt=0)
    # A zero per-address cap or failure threshold disables that local control.
    # Model service still owns the shared password quotas.
    GATEWAY_JDBC_MAX_CONN_PER_IP: int = 50
    GATEWAY_JDBC_MAX_AUTH_FAILURES: int = 10
    GATEWAY_JDBC_AUTH_FAILURE_WINDOW_SECONDS: int = 60
    # Capacity for local JDBC and XMLA address/account failure windows.
    GATEWAY_JDBC_MAX_TRACKED_FAILURE_KEYS: int = Field(20000, ge=0)
    GATEWAY_QUERY_RATE_MAX_TENANTS: int = Field(2048, gt=0)
    # The gateway reads gateway.jdbc_portal_row_buffer_cap at startup.
    # The cap covers buffered portals together per connection and each
    # catalogue result. Restart the gateway after changes. 0 disables it.
    GATEWAY_JDBC_PORTAL_ROW_BUFFER_CAP: int = 50_000
    # Allowance for what one JDBC connection retains besides result rows:
    # prepared statements with their parameter types, cursors with their bound
    # SQL and result descriptions, and SET app.* values. Text counts by
    # character, plus a fixed charge per entry. New state past it is refused
    # with SQLSTATE 54000; Close, transaction end, DISCARD/RESET and
    # disconnect release it.
    GATEWAY_JDBC_SESSION_STATE_MAX_BYTES: int = Field(8 * 1024 * 1024, gt=0)
    # JDBC metadata reuse while its current model and named-query revisions match.
    # The gateway reads gateway.catalogue_cls_ttl at startup, ahead of this value.
    # Restart it after changes. Zero checks persona choices on every read.
    GATEWAY_CATALOGUE_CLS_TTL: int = 60
    # Gateway XMLA/HTTP listener TLS (uvicorn). Reuses the cert/key files above.
    # Off by default (plain HTTP, e.g. local compose where TLS is terminated by
    # nginx or not needed). Enable on edge deployments that expose 8080 directly
    # to BI clients (Excel/Power BI XMLA) over the public internet.
    GATEWAY_XMLA_TLS_ENABLED: bool = False
    # Bug-9887: lifetime of the XMLA Basic-auth credential -> JWT cache
    # (``gateway/src/dax/credential_cache.py``). The cache is keyed on the
    # IDENTITY (username + salted password hash), so one login serves every
    # catalogue that identity opens for this long. It is also the RESIDUAL
    # REVOCATION WINDOW: a deactivated, deleted, role-changed or
    # password-changed account can keep authenticating over XMLA for at most
    # this many seconds before the next request forces a fresh model-service
    # login (the policy-propagation contract's "maximum existing-token
    # lifetime"). Clamped to 3600 s in the module; 0 disables the cache and
    # restores a login per request.
    GATEWAY_XMLA_CREDENTIAL_CACHE_TTL_SECONDS: int = 600
    LOOKER_GATEWAY_ENABLED: bool = False

    # Public-facing XMLA gateway URL used to generate .odc connection files
    # for BI clients (Excel, Power BI). Empty selects the local listener's
    # scheme and port. An explicit public URL (e.g. a TLS-terminating proxy)
    # is preserved.
    GATEWAY_XMLA_PUBLIC_URL: str = ""

    @model_validator(mode="after")
    def _default_xmla_public_url(self) -> "Settings":
        if not self.GATEWAY_XMLA_PUBLIC_URL:
            scheme = "https" if self.GATEWAY_XMLA_TLS_ENABLED else "http"
            self.GATEWAY_XMLA_PUBLIC_URL = f"{scheme}://localhost:{self.XMLA_PORT}"
        return self

    # Bug-6307: the externally-reachable origin of this deployment
    # (e.g. https://cloud.example.com), WITHOUT a trailing slash. Redirect-based
    # flows that must publish an absolute callback URL to a third party — the
    # SAML AssertionConsumerService URL, the SP metadata document, the SAML
    # Destination check, the OIDC redirect_uri — read it from here. Those URLs
    # used to be reconstructed from the request's own Host / X-Forwarded-Host
    # headers, which the client controls, so an attacker could aim a signed
    # SAML assertion at a host of their choosing. When left empty the request
    # origin is accepted only if it matches a configured CORS origin.
    PUBLIC_BASE_URL: str = ""

    # Internal service URLs (used by inter-service HTTP clients)
    QUERY_ROUTER_URL: str = "http://query-router:8000"
    SAVED_DAX_GATEWAY_URL: str = ""
    SAVED_DAX_GATEWAY_CA_FILE: str = ""
    WORKLOAD_BIND_TIMEOUT_SECONDS: float = Field(default=30.0, gt=0)
    WORKLOAD_BIND_BATCH_SIZE: int = Field(default=100, gt=0, le=1000)
    # model-service listens on 8001 (services/model-service/Dockerfile EXPOSE 8001);
    # every compose/Cloud-Run consumer overrides this to :8001. The default was
    # left at the wrong :8000, which silently broke the scheduler's KPI snapshot
    # sweep — added later as a model-service client without an explicit override
    # (F-012-03). Default corrected to the real port so a missing override no
    # longer points at a dead port.
    MODEL_SERVICE_URL: str = "http://model-service:8001"
    OPTIMIZER_URL: str = "http://optimizer:8000"
    OPTIMIZER_AGENT_SUGGESTION_WEIGHT: int = Field(default=3, ge=1)
    SCHEDULER_URL: str = "http://scheduler:8000"
    AGENT_SERVICE_URL: str = "http://agent-service:8000"

    # Cookie security — set False for local dev over plain HTTP
    COOKIE_SECURE: bool = True

    # CORS origins (comma-separated). Read by middleware before the system
    # snapshot is loaded, so it stays in env.
    CORS_ORIGINS: str = "http://localhost:3000,http://localhost:5173"

    # Additional CORS origins for embed token consumers (comma-separated).
    # Merged with CORS_ORIGINS at startup.
    ALLOWED_EMBED_ORIGINS: str = ""

    # Query result cache TTL in seconds. 0 = disabled.
    QUERY_CACHE_TTL_SECONDS: int = 60
    # Per-replica hard bound on resident query results.
    QUERY_CACHE_MAX_ENTRIES: int = Field(default=10_000, ge=1)
    # Governed materialization and query-router operational limits.
    GOVERNED_MAINTENANCE_TIMEOUT_SECONDS: float = Field(default=60.0, gt=0, allow_inf_nan=False)
    QUERY_ROUTER_SNAPSHOT_CACHE_TTL_SECONDS: int = Field(default=300, ge=1)
    QUERY_ROUTER_SNAPSHOT_CACHE_MAX_ENTRIES: int = Field(default=256, ge=1)
    QUERY_ROUTER_SNAPSHOT_MAX_REQUEST_PINS: int = Field(default=32, ge=1)
    QUERY_ROUTER_MAX_GATEWAY_ELAPSED_MS: int = Field(default=3_600_000, ge=0)
    # Bug-13188: per-replica bound on cached per-user field lists
    # (query-router api/field_surface.py). Entries have no lifetime: the key
    # carries every input of the governed build, so the least recently used
    # entry is dropped only to bound memory.
    FIELD_SURFACE_CACHE_MAX_ENTRIES: int = Field(default=2048, ge=1)
    # Bug-11651: SQLite VM instructions one ``$KPIs`` statement may run over the
    # governed scorecard rows before it refuses (a self-join grows without bound).
    KPI_STATEMENT_MAX_STEPS: int = Field(default=5_000_000, ge=10_000)
    # Bug-11721: largest string or blob (bytes) a ``$KPIs`` statement may build;
    # one SQLite function call can allocate far more than its VM-step cost.
    # The floor keeps room for the widest PostgreSQL NUMERIC as text.
    KPI_STATEMENT_MAX_VALUE_BYTES: int = Field(default=1_000_000, ge=200_000)

    # Bug-5436a: max members returned by XMLA member discovery (hierarchy preview
    # + dimension members). The old hard-coded 1000 silently truncated large
    # hierarchies/dimensions in Excel/Power BI filter dropdowns. Raised to a high
    # bound; discovery logs a warning when a result hits the cap so truncation is
    # never silent. Tune down only if a source has pathologically large dims.
    MEMBER_DISCOVERY_LIMIT: int = 100000

    # Bug-9865: max per-dimension member fetches the XMLA member Discover runs
    # at once. An UNRESTRICTED MDSCHEMA_MEMBERS browses every dimension in the
    # cube, and the old unbounded ``asyncio.gather`` opened one model-service
    # preview per dimension simultaneously (111 on the demo technical catalog).
    # The tenant connection pool is TENANT_DB_POOL_SIZE (default 2, max 4), so
    # the surplus requests queued on the pool until SQLAlchemy's pool timeout
    # and returned 500 — the dimension then vanished from the rowset silently
    # and the whole Discover took as long as that pool timeout. Bounding the
    # fan-out just above the pool keeps every dimension served and removes the
    # timeout wall. Raise only alongside TENANT_DB_POOL_SIZE.
    XMLA_MEMBER_FETCH_CONCURRENCY: int = Field(default=6, ge=1, le=64)

    # Query-router HTTP request limit per user within each tenant.
    HEADLESS_RATE_LIMIT: int = 100

    # Bug-7787 (Impact Analysis, spec §7.5): non-secret display/safety caps for
    # the model-dependency what-if engine. Truncation NEVER changes a guard
    # decision — the engine always computes the complete reachable set for
    # enforcement, then caps only display paths and marks summary.truncated.
    #   IMPACT_MAX_PATHS_PER_OBJECT  additional witness paths shown per impact.
    #   IMPACT_MAX_DISPLAY_IMPACTS   impacts returned in the response body.
    #   IMPACT_CATALOGUE_PAGE_LIMIT  default GET /objects page size.
    #   IMPACT_CATALOGUE_MAX_LIMIT   hard ceiling on a client-requested limit.
    IMPACT_MAX_PATHS_PER_OBJECT: int = 3
    IMPACT_MAX_DISPLAY_IMPACTS: int = 2000
    IMPACT_CATALOGUE_PAGE_LIMIT: int = 200
    IMPACT_CATALOGUE_MAX_LIMIT: int = 1000

    # Bug-7745: cumulative byte ceiling per query response on the public
    # gateway path. The gateway rejects (fail-closed) any query whose
    # response payload exceeds this many bytes. 0 disables the ceiling.
    # Default 50 MiB — generous for BI analytics, prevents unbounded
    # exfiltration / memory exhaustion via SELECT * on large tables.
    GATEWAY_QUERY_BYTE_CEILING: int = 50 * 1024 * 1024

    # Maximum non-streamed XMLA body accepted by the smallest supported
    # downstream transport (Cloud Run frontend). The wire-body check uses
    # the smaller of this limit and the query byte ceiling.
    XMLA_TRANSPORT_RESPONSE_BYTE_LIMIT: int = Field(default=32 * 1024 * 1024, gt=0)

    # Bug-7745: per-tenant query rate limit on the public gateway path
    # (JDBC + XMLA). Maximum queries per tenant per minute. The gateway
    # rejects excess queries with a typed error. 0 disables.
    # Per-replica: effective limit is N x configured on multi-replica
    # deployments (same as HEADLESS_RATE_LIMIT).
    GATEWAY_QUERY_RATE_LIMIT_PER_MINUTE: int = 120

    # Rate-limiter storage backend URI (F-H27R1-02). Empty -> per-replica
    # in-memory store (``memory://``); buckets are NOT shared across uvicorn
    # workers or service replicas, so the effective ceiling is N× the
    # configured limit under scale-out. Point this at a shared store that the
    # underlying ``limits`` library already supports (e.g.
    # ``redis://host:6379/0`` or ``memcached://host:11211``) to enforce a
    # single ceiling across all replicas. No new dependency — URI passthrough.
    RATE_LIMIT_STORAGE_URI: str = ""

    # Disable address quotas at an HTTP sign-in placement that cannot verify
    # the client address. Account quotas continue to apply.
    LOGIN_CLIENT_ADDRESS_VERIFIED: bool = True

    # Bug-9164 / F-R4-01: how many reverse-proxy hops sit in front of THIS
    # placement, i.e. how far from the right of ``X-Forwarded-For`` the real
    # client's address is. The rate limiter keys token-less requests (every
    # login) on the client address; behind a proxy the immediate peer is the
    # proxy, so without this every user shared one bucket and a single login
    # burst throttled everyone.
    #
    # 0 (the default) never believes the header: the peer is the client. The
    # compose files set 1 for the model-service, which only ever receives
    # requests through the shipped nginx; the gateway keeps 0 because its JDBC
    # and XMLA ports are published straight onto the host network, where a
    # peer IS the client and must not be able to choose its own bucket by
    # sending the header. A Helm deployment with an ingress in front of nginx
    # sets 2. Trust is a hop count, never an address range: private ranges
    # are where the client population lives, not a proxy identifier.
    TRUSTED_PROXY_HOPS: int = Field(default=0, ge=0)

    # Optional allow-list of the proxy hops' own addresses (comma-separated IP
    # addresses or CIDR networks). Blank (the default) applies the hop count to
    # every peer; set it to restrict header trust to the named proxies, e.g.
    # when a service port is reachable from more than the proxy. The literal
    # ``none`` trusts no peer at all. Ignored while TRUSTED_PROXY_HOPS is 0.
    TRUSTED_PROXY_IPS: str = ""
    # Gateway-only: DNS name whose resolved peers may forward the XMLA client
    # address. The Compose deployments point this at their frontend service.
    GATEWAY_XMLA_PROXY_HOST: str = ""
    GATEWAY_XMLA_PROXY_HOPS: int = Field(default=1, ge=1)
    # Dedicated Cloud Run frontend credential for address attribution only.
    GATEWAY_XMLA_PROXY_TOKEN: SecretStr = SecretStr("")

    # Named Lists — SQL-path fixed member lists (section 5.5 of the spec).
    # Default member-count cap per list and hard ceiling an operator may raise it to.
    NAMED_LIST_MEMBER_CAP: int = Field(default=1000, ge=1)
    NAMED_LIST_MEMBER_CAP_CEILING: int = Field(default=5000, ge=1)
    # Most distinct members a filter may select on one field. Raise it with
    # NAMED_LIST_MEMBER_CAP, or a filter by a longer list is refused. It cannot
    # be lower than 1,000, because the Excel functions ask for up to 1,000
    # cells' members in one request.
    FILTER_MEMBER_LIMIT: int = Field(default=1000, ge=1000)

    # Bug-7982 completion round: bounds how long a writer will BLOCK waiting to
    # acquire the per-model definition/governance advisory lock
    # (model-service ``src/api/_model_lock.py``). Most holders release in
    # milliseconds, but a holder that runs a slow/hung external call while the
    # lock is held (e.g. calendar auto-create's source DDL) could otherwise
    # starve every other writer on the model indefinitely. This is a
    # PostgreSQL ``lock_timeout`` (SET LOCAL, applied to the WAITER's own
    # transaction before it attempts to acquire the lock) — it never affects
    # how long a holder may hold the lock, only how long another writer will
    # wait before failing loud with a clear, retryable error.
    MODEL_DEFINITION_LOCK_TIMEOUT_SECONDS: int = Field(default=30, ge=1)
    # Bug-10223 / Bug-10233: overall deadline for removing a tenant's data
    # (waiting for in-flight work, then DROP SCHEMA). On expiry the drop is
    # rolled back, the tenant stays disabled and the deletion can be retried.
    TENANT_DELETE_DRAIN_TIMEOUT_SECONDS: int = Field(default=30, ge=1)
    # Model Health "Re-check model": the live source check probes at most this
    # many tables at a time and stops waiting after this many seconds in total.
    # Tables whose probe has not answered by then are reported as not checked.
    SOURCE_CHECK_CONCURRENCY: int = Field(default=4, ge=1, le=32)
    SOURCE_CHECK_TOTAL_TIMEOUT_SECONDS: float = Field(default=60.0, gt=0, le=600)

    # Bug-7982 R7 (findings 3+4): enforcement level of the RUNTIME guard that
    # asserts no snapshot-owned table is written without the per-model
    # definition lock held on the writing connection
    # (``shared/db/model_write_lock_guard.py``).
    #   ``warn``   — log an ERROR naming the table and statement (default: turns
    #                a silent race into an operator-visible signal, never breaks
    #                a running product).
    #   ``strict`` — raise ``ModelWriteWithoutLockError``. Used by the guard test
    #                suites so a regression fails the build.
    #   ``off``    — disable, for tooling that legitimately rebuilds this state
    #                wholesale (migrations, seeding, restore).
    MODEL_WRITE_LOCK_GUARD_MODE: str = Field(
        default="warn", pattern="^(off|warn|strict)$"
    )

    # Agent glossary grounding — ATTENTION budget (not a cost budget) governing
    # the glossary inclusion policy in the planner prompt (spec 3.4). When the
    # full glossary fits this budget it is rendered in the stable cacheable
    # prefix every turn (retrieval disabled — no per-turn miss risk); above it,
    # a compact term index stays always-on and full cards are retrieved by
    # relevance (score>0) into the per-turn suffix. Estimated as chars/4.
    AGENT_GLOSSARY_ATTENTION_BUDGET_TOKENS: int = Field(default=8000, ge=0)

    # SMTP — outbound email for alert notifications
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_TLS: bool = True
    SMTP_USER: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_FROM: str = "noreply@tessallite.local"

    @model_validator(mode="after")
    def _reject_placeholder_secrets(self) -> "Settings":
        # Bug-9613 / D20 kept the retained cross-tenant budget at
        # TENANT_DB_POOL_SIZE * TENANT_ENGINE_CACHE_MAX <= 32. Bug-10098 (owner
        # decision 2026-09-17) removed that ceiling together with the pool's
        # upper bound: the retained budget is now PostgreSQL's max_connections,
        # and the scheduler / optimizer deployment scripts keep their own
        # per-service caps. Nothing to validate here any more.

        # Bug-10545: under pytest the built-in DSN would point a test at the
        # developer's live stack (localhost:5432). A test that needs the system
        # database must name one explicitly; otherwise it gets an address that
        # cannot resolve, so it fails fast and never reads or writes live data.
        if "pytest" in sys.modules and "SYSTEM_DATABASE_URL" not in self.model_fields_set:
            self.SYSTEM_DATABASE_URL = _UNCONFIGURED_TEST_SYSTEM_DATABASE_URL

        if _TESTING:
            return self
        required = ["CREDENTIAL_ENCRYPTION_KEY", "JWT_SECRET_KEY"]
        if "SYSTEM_ADMIN_PASSWORD" in self.model_fields_set:
            required.append("SYSTEM_ADMIN_PASSWORD")
        for field_name in required:
            value = getattr(self, field_name)
            if not value or not value.strip():
                raise ValueError(
                    f"{field_name} must not be empty. "
                    f"Set a real value in .env or environment variables before starting."
                )
            if value.startswith(_PLACEHOLDER_PREFIX):
                raise ValueError(
                    f"{field_name} is still set to a placeholder value. "
                    f"Set a real value in .env or environment variables before starting."
                )

        if len(self.JWT_SECRET_KEY) < 32:
            raise ValueError(
                "JWT_SECRET_KEY must be at least 32 characters. "
                "Generate with: python -c \"import secrets; print(secrets.token_urlsafe(48))\""
            )

        try:
            raw = base64.urlsafe_b64decode(self.CREDENTIAL_ENCRYPTION_KEY)
            if len(raw) != 32:
                raise ValueError("decoded key is not 32 bytes")
        except Exception:
            raise ValueError(
                "CREDENTIAL_ENCRYPTION_KEY must be a valid Fernet key (base64-encoded 32 bytes). "
                "Generate with: python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\""
            )

        if not self.SYSTEM_ADMIN_PASSWORD:
            return self

        # Bug-9304: SYSTEM_ADMIN_PASSWORD must meet the same floor as tenant
        # user passwords (min 12, upper + lower + digit). _TESTING still bypasses
        # this (returned early above) so pytest can load placeholder .env values.
        #
        # Bug-9316-followup: this is the runtime RE-check. In a PRODUCTION
        # deployment (ENFORCE_SECRET_STRENGTH=true, written by the installers) a
        # weak value is fatal, exactly as before. In dev/test/CI/demo the flag is
        # off, so a short bootstrap password logs a clear WARNING and proceeds
        # instead of crash-looping services or failing test collection. The
        # authoritative production guard remains the installer's prompt-/secret-
        # time validation, which is unchanged and independent of this flag.
        pw = self.SYSTEM_ADMIN_PASSWORD
        problems = []
        if len(pw) < 12:
            problems.append("must be at least 12 characters")
        if not re.search(r"[A-Z]", pw):
            problems.append("must contain at least one uppercase letter")
        if not re.search(r"[a-z]", pw):
            problems.append("must contain at least one lowercase letter")
        if not re.search(r"[0-9]", pw):
            problems.append("must contain at least one digit")
        # Bug-9230: reject well-known default passwords that an operator forgot
        # to change. These would pass the character-diversity checks above.
        _WELL_KNOWN_DEFAULTS = {"tessallite", "password", "admin", "changeme"}
        if pw.lower() in _WELL_KNOWN_DEFAULTS:
            problems.append("must not be a well-known default (e.g. 'tessallite', 'password')")
        if problems:
            detail = "SYSTEM_ADMIN_PASSWORD " + "; ".join(problems) + "."
            if self.ENFORCE_SECRET_STRENGTH:
                raise ValueError(detail)
            log.warning(
                "%s Proceeding because ENFORCE_SECRET_STRENGTH is off "
                "(dev/test/CI/demo). Production installers set it to true so this "
                "check is fatal in real deployments.",
                detail,
            )

        return self

    @field_validator(
        "GOVERNED_MAINTENANCE_TIMEOUT_SECONDS",
        "QUERY_ROUTER_SNAPSHOT_CACHE_TTL_SECONDS",
        "QUERY_ROUTER_SNAPSHOT_CACHE_MAX_ENTRIES",
        "QUERY_ROUTER_SNAPSHOT_MAX_REQUEST_PINS",
        "QUERY_ROUTER_MAX_GATEWAY_ELAPSED_MS",
        mode="before",
    )
    @classmethod
    def _unset_operational_limit(cls, value: object) -> object:
        # Core's prefixed environment and Cloud Run's envsubst render unset values as "".
        if value == "":
            raise PydanticUseDefault
        return value

    def require_system_admin_password(self) -> None:
        from shared.auth.password_limits import require_distinct_viewer_password

        if not _TESTING and not self.SYSTEM_ADMIN_PASSWORD:
            raise ValueError("SYSTEM_ADMIN_PASSWORD is required by model-service")
        require_distinct_viewer_password(os.environ.get("DEMO_VIEWER_PASSWORD", ""), self.SYSTEM_ADMIN_PASSWORD)

    model_config = {
        "env_file": _working_directory_env_file(),
        "env_file_encoding": "utf-8",
        # Legacy .env keys (rate_limit_*, agg_*, miss_threshold_*, etc.) were
        # migrated to `system_settings` during the config revamp. Tolerate them
        # in the host .env until operators trim their local copies to match
        # `.env.example` (bootstrap-only).
        "extra": "ignore",
        # A refused start is logged; the message must not carry setting values.
        "hide_input_in_errors": True,
    }


@lru_cache
def get_settings() -> Settings:
    return Settings()
