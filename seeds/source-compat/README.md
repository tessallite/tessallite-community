# Source compatibility fixture

Implementation follows work/source-system-coverage-plan.md. The profile and
fixture files are synthetic, credential-free inputs. Their presence is not
evidence of a successful product import or live source run.

`project.json` is a credential-free product export. `MANIFEST.sha256` is checked
by `shared.demo_seed_bundle.load_seed_bundle`. Its exact hash passed a real
read-only import preview and import: seven models, 21 fact groups, pending
aggregates and stale unbuilt pockets. Every imported model refused queries
before Deploy. This is seed evidence, not seven-source compatibility evidence.

Native pocket definitions exist for PostgreSQL, BigQuery and Redshift. Their
targets use their source connection and a separate scratch namespace. The
product explicitly refuses native Databricks, Spark/Hive, Snowflake and SQL
Server pocket targets; the bundle records those required refusal probes under
`test_metadata.native_pocket_refusals`. Their aggregate definitions remain
pending acceptance. No native or cross-target build is assumed from DDL support.

The primary alpha/beta personas use live role-based row policies. Line personas
use the independent line organization field. The small whole-sales-group pocket
can serve both organizations while each request applies its own row policy.
Conservative source fallback for an unproven storage-column identity remains
valid behavior; it never counts as a pocket pass.

The seven profile keys must exactly match the product's
shared.schemas.connection_type.ALLOWED_CONNECTION_TYPES. Databricks and
Spark/Hive have separate profiles. PostgreSQL must use a dedicated external
source database, never tessallite_system or the runtime database.

## Generated source coverage

The runner and all seven source-specific entry points generate run-specific
data by default. Set `COMPAT_LEGACY=1` in the protected operator environment
only to reproduce a run against the frozen CSV values. Each entry
point also works directly with the same prepare, import/deploy and verify flags
as `seed_source_compatibility.py`. Set `COMPAT_RANDOM_SEED` to a non-negative
integer to reproduce a run, or leave it unset to generate one; the seed and
typed row digest are recorded in the protected run state. The frozen CSVs
provide the table shape and edge cases. The values and expected answers are
calculated per run, independently of product query results.
Unrounded `AVG(numeric)` answers retain their exact Decimal result. The
`SQL-ROUND-HALF` case uses a generated odd-cent order amount, so dividing it
by two reaches a positive half-cent. Its PostgreSQL numeric and Redshift decimal
expectations use `ROUND_HALF_UP`; PostgreSQL documents ties away from zero,
and Redshift documents a positive tie rounding up. Ordinary two-decimal sums are
formatted without rounding.
Generated orders also carry a double-precision measure and a scale-four exact
decimal measure with negative, zero, large and fractional values. The
PostgreSQL-to-Redshift pocket case reads both from the governed copied route;
the oracle compares exact decimals exactly and floating values to the 12
significant digits required by constitution 4.14. The copy case applies only
to generated mode because the frozen fixture has no copy columns.

Generated runs require exclusive use of each versioned fixture namespace.
Preparation refuses tables that were not created by that run. Teardown removes
only owned tables or owned disposable databases, then leaves the separate
`source-coverage-project` and its seven models, connections and versions in
Tessallite. A deleted physical database makes queries fail until its connection
is repointed; deleting the connection record while a model uses it is refused
by the product. Use one run at a time per physical fixture namespace.
For a PostgreSQL selection, the runner provisions Redshift first, then starts
PostgreSQL while Redshift stays live for the copy case. Final teardown removes
the run-owned Redshift resources and PostgreSQL container after their fixture
and scratch cleanup; the retained project, models, versions and connection
records remain.
The protected `compat.env` and mounted Docker password files remain in the
operator-owned run directory with mode 0600 if teardown fails. Retry with
`teardown --run-id <run-id>` so product and source cleanup uses the same
credentials and cloud account. Both files are removed after verified cleanup.
Temporary AWS request payloads are removed when each request finishes.

profiles.json names protected environment variables, without storing their
values. Required features are execution requirements, not compatibility claims.
Missing credentials, drivers or scratch permissions are non-green readiness
outcomes. Native targets and the two PostgreSQL cross-target probes require
actual build and route evidence.

## Fixture version 2

The source models have three independent fact groups: sales (orders), lines and
balances. Order lines carry `line_org_key`, copied from their fixed parent order,
so their row policy can be tested without joining independent facts. Native
measures belong only to fact tables. All existing row counts and frozen business
totals remain unchanged. Version 2 uses a new `compat_seed_v2_*` namespace; never
mutate an already verified version 1 source fixture.

## Fixed input format

The five UTF-8 CSVs use LF endings and the standard CSV quoting rules. The exact
field \N means SQL NULL. An empty field means the empty string; (blank) is
literal text. The customer and product named Back\\slash contain exactly two
backslash characters. No other field in this version has the literal value
\N. Decimals are base-10 strings at the declared scale. Timestamp values are
explicit UTC instants and must not be interpreted using the host's local zone.

orders.Order is a deliberately mixed-case reserved identifier.
orders.internal_cost is synthetic and is reserved for the hidden-field
scenario. Neither changes the specified sales measures.

fixture_manifest.json pins the CSV bytes, schema, primary keys, foreign keys,
NULL counts and canonical sorted-row digests. A row digest is SHA-256 of compact
UTF-8 JSON: an array of rows sorted by primary key, each row an array in declared
column order. Integer values are JSON integers, decimals are fixed-scale JSON
strings, dates are ISO strings, timestamps are UTC ISO strings with +00:00,
and SQL NULL is JSON null. Unicode is emitted directly (ensure_ascii=False).

expected_results.json contains frozen typed answers derived with Python
Decimal and date arithmetic over these CSVs, independently of Tessallite.
An oracle query uses {model} as its fully qualified semantic model context;
the harness must bind that placeholder to the imported profile's qualified
model/persona surface. Physical source SQL is never used as a user query.
Cases that require model authoring or a documented dialect capability remain
subject to their product contract. The source loader must independently verify
fixture invariants and digests before it reuses an existing namespace.

## Repeatable dedicated test run

### One command for the complete source matrix

From `tessallite/`, run:

```bash
python scripts/run_source_compatibility.py --run-id sc-001 --profiles all --plan
python scripts/run_source_compatibility.py --run-id sc-001 --profiles all
```

Prepare the host once, with the Python used for the run:

```bash
python scripts/setup_source_compat_host.py --check
python scripts/setup_source_compat_host.py --accept-microsoft-eula
```

The setup installs the drivers named in `tests/live/requirements-source-compat.txt`
at the exact versions in `services/query-router/uv.lock`, so the host matches the
product. `--accept-microsoft-eula` installs `msodbcsql18` and `unixodbc` through
`sudo apt-get` (Ubuntu and Debian), accepting Microsoft's licence for the driver;
without it the setup reports the missing driver. Missing container images are
reported, and pulled only with `--pull-images`. `--check` changes nothing; it
exits 0 when the host is ready and 6 otherwise; `--profiles` limits it to what
those profiles need. `run` makes that check first, for the selected profiles and
their targets, and creates nothing when a requirement is missing: install it or
leave the profile out. The runner itself never installs anything.

`--profiles` defaults to `all`; a comma-separated subset uses the canonical
`profiles.json` keys. `--plan` prints resource names and every stage without
reading secrets, contacting a provider or creating run state. A run records
ownership before each create call in the ignored
`work/test-runs/source-compat/<run-id>/state.json`. It writes
`compat.env` there with mode 0600, uses it for the seed and pytest commands,
and removes it after verified cleanup. `status --run-id sc-001` shows recorded
readiness, stages and resource state. `teardown --run-id sc-001` retries cleanup
after a crash; it is safe to repeat after cleanup succeeds. The selected profile
set is fixed for that run ID.

The protected `tessallite/.env` must define a dedicated
`LIVE_TENANT_SLUG=source-compat-*`, `COMPAT_DEDICATED=1`, and that tenant's
`LIVE_TENANT_EMAIL` and `LIVE_TENANT_PASSWORD` (or the local demo administrator
aliases). The command derives the Edge URLs and JDBC address from
`PLUGIN_PUBLIC_URL`, `GATEWAY_XMLA_PUBLIC_URL`,
`VITE_GATEWAY_JDBC_HOST` and `VITE_GATEWAY_JDBC_PORT`, and the JDBC transport
mode from `GATEWAY_SSL_ENABLED`; public addresses must use machine names. A
separate operator file must copy `GATEWAY_SSL_ENABLED` from the stack's
`.env`. The local Spark profile declares its session time zone in
`provisioning.json`, so its zone-less timestamps verify. An alternative protected 0600 file can be passed with
`--operator-env-file` for `run` only. No tenant, stack or service is deployed by this command.
Set `SYSTEM_DATABASE_URL` in the process environment, for `run` and for
`teardown`, to the system database of the stack under test, at an address this
host can reach. The product checks there that the tenant is active before each
source statement. `run` makes this check once before it creates any resource and
stops when the setting is missing or its database does not answer. The value is
not written to the run file.
The run file carries the source fixture encryption key from that protected file,
or reads it from Secret Manager when absent.

The command reads `BQ_SERVICE_ACCOUNT_JSON`, `SNOWFLAKE_TEST_HARNESS` and
`AWS_REDSHIFT_TEST_HARNESS` from GCP Secret Manager project `tessallite-io`.
Redshift provisioning uses the secret's region, VPC, RPU capacities and tags.
It creates a run-tagged security group allowing port 5439 only from the host's
current public IPv4 address, then a tagged Serverless namespace/database and
public workgroup. It does not set a usage limit. Its generated administrator
password is kept in `compat.env` and passed to the AWS CLI through a short-lived
mode-0600 request file in the run directory.
PostgreSQL uses a dedicated external source database in an owned
`postgres:15` container, never Tessallite's system or runtime database. SQL
Server and Spark/Hive use owned containers. Image names and the Spark startup
command are in `provisioning.json`; the command checks the local image cache and
uses `--pull=never`. A profile that fails does not stop the other profiles. When
the target of a cross-target copy is not prepared, only that copy case fails.
Each local container waits for a driver `SELECT 1` within its configured
deadline and is removed after its profile, with PostgreSQL held through BigQuery
and SQL Server cross-target checks; AWS service failures retain redacted codes
and messages.

The SQL Server profile leaves the product connection's driver unset so the
connection check exercises the driver bundled in the product image. The host
uses its own driver for seeding and native comparisons. Set
`COMPAT_SQLSERVER_PRODUCT_DRIVER` only when testing an explicit product override.

BigQuery, Snowflake and Databricks reuse existing accounts. Databricks reads
`DATABRICKS_TEST_HARNESS` from the configured vault,
requires catalog `workspace`, and creates or removes only run-marked scratch schemas
there. The existing SQL warehouse is never managed by the harness: it makes no
warehouse API call and never deletes, stops or resizes it. A query sent to a stopped
serverless warehouse starts it automatically; that is expected and free on this
account. The seed prepares
only allowlisted fixture tables and run scratch objects. When a versioned
BigQuery, Snowflake or Databricks fixture namespace is absent, the runner
creates it once with a fixture marker distinct from the run marker. It retains
that namespace after teardown; run-owned fixture tables and scratch namespaces
are removed. An existing fixture namespace with unrelated tables is refused.
The host seed uses disposable process-local values for the unrelated service
secrets required by product Settings validation; it does not copy those
service secrets into `compat.env`. Snowflake connects through the existing
schema named in its vault secret. The coordinator creates the scratch namespace
with a run ownership marker and refuses a name collision; cleanup checks that
marker before deletion. The project import carries the marker in its display
name, and new fixture tables carry it in source metadata. Recovery leaves a
same-name project or table in place when its marker cannot be verified and
reports cleanup as unverified. PostgreSQL and SQL Server container passwords are mounted
from protected 0600 files rather than placed in Docker container configuration.

Every ready profile runs the existing seed's source preparation, import/deploy
and verification, then its connector module, shared fixture and calendar probes,
and governed live suite in one pytest process. The command writes
`<profile>.xml` and runs `source_compat_report.py` once after teardown, so its
decision includes the verified cleanup result. Unselected profiles remain
`NOT_RUN` in the report and do not affect the selected set's decision. It continues after a
profile fails and exits nonzero when any selected profile is unready, failed,
unexecuted or not certified by the report. A retry reads only JUnit and case
evidence written during its current attempt; a nonzero required stage remains
non-passing even if earlier evidence passed. The final cleanup runs after failure
or interruption: it removes recorded clone and main projects through the product
API, run-owned fixture tables and scratch objects in existing cloud accounts,
and recorded source systems. AWS deletion checks the run and purpose tags;
container deletion checks run and profile labels. Pre-existing source accounts,
unowned objects and the Tessallite stack are preserved. A dirty checkout or
missing deployment evidence remains a non-green report, even if tests execute.

### Manual per-profile path

Run from `tessallite/` with an explicit protected profile (mode 0600):

```bash
python scripts/seed_source_compatibility.py --env-file /protected/compat.env --run-id sc-001 --profiles postgresql --prepare-sources
python scripts/seed_source_compatibility.py --env-file /protected/compat.env --run-id sc-001 --profiles postgresql --dry-run
python scripts/seed_source_compatibility.py --env-file /protected/compat.env --run-id sc-001 --profiles postgresql --import-and-deploy
python scripts/seed_source_compatibility.py --env-file /protected/compat.env --run-id sc-001 --profiles postgresql --verify
```

The profile must explicitly set `COMPAT_DEDICATED=1`, `LIVE_TENANT_SLUG` to a
`source-compat-*` test tenant, `LIVE_TENANT_EMAIL`, `LIVE_TENANT_PASSWORD`, and
both `LIVE_MODEL_SERVICE_URL` and `LIVE_FRONTEND_URL` to the configured Edge.
Source preparation additionally requires `COMPAT_ALLOW_DDL=1`, the profile's
acceptance flag/credentials, and an explicit namespace allowlist. Reserve the
scratch namespace exclusively for this run: e.g. run `sc-001` uses
`compat_sc_001_pg`. The immutable source namespace is `compat_seed_v2_pg`.
The allowlist must contain both. PostgreSQL must already be a separate external
test database; this adapter never creates database accounts or databases.
Product-side host/port overrides are optional when the host and product reach
the source through different network addresses.
For Snowflake, set `COMPAT_SNOWFLAKE_CONNECT_SCHEMA` to an existing schema in the
selected database. `ACCEPTANCE_SNOWFLAKE_SCHEMA` remains the versioned fixture
schema created by source preparation.

The CLI verifies five typed row digests before use, refuses fixture overwrite,
imports all seven models undeployed, and binds/deploys only ready selected
profiles. It reuses matching run ownership and refuses changed seed hashes,
connection inputs, deployed pointers or source/target bindings. Both the model
target and aggregate schema overrides are bound to the run namespace before
import. `--dry-run` and `--verify` do not write product/source state. `--profiles
all` exits 2 when any selected profile is unready; that is not a compatibility
pass. Local non-secret state is ignored under
`work/test-runs/source-compat/<run-id>/state.json`.

Run the selected source's connector module (named in `profiles.json`), the
shared fixed connector probes, and the governed corpus in one pytest process:

```bash
COMPAT_PROFILE=postgresql COMPAT_RUN_ID=sc-001 COMPAT_ENV_FILE=/protected/compat.env python -m pytest -q tests/connector_acceptance/test_pg_acceptance.py tests/connector_acceptance/test_source_compat_fixture.py tests/connector_acceptance/test_calendar_known_answers.py tests/live/test_source_system_compatibility_live.py -o junit_family=xunit1 --junitxml=../work/test-runs/source-compat/sc-001/postgresql.xml
```

The acceptance fixtures load the protected env-file before selecting flags.
Missing readiness for an explicitly selected profile fails, rather than skipping
its tests. Spark/Hive and SQL Server use their corresponding modules in the same
folder, with real PyHive/ODBC execution and verified table-only cleanup.
For a disposable SQL Server using a self-signed TLS certificate, set
`ACCEPTANCE_SQLSERVER_ENCRYPT=1` and
`ACCEPTANCE_SQLSERVER_TRUST_SERVER_CERTIFICATE=1` in the protected profile.
Both settings accept only `0` or `1`; use `0` for certificate trust only when
the test server has a certificate trusted by the client.
All native modules use unique tracked test tables inside the allowlisted run
scratch. Cleanup verifies their absence and preserves the model's other tables.

Calendar producer acceptance covers all seven sources. Add the exact run
scratch name plus `_calendar` to that profile's explicit namespace allowlist
(for example `compat_sc_001_pg_calendar`), then run
`tests/connector_acceptance/test_calendar_known_answers.py` with the same three
`COMPAT_*` variables. This namespace must be empty. The test creates only the
production fiscal/ISO calendar tables there, verifies their values and removes
them plus the empty namespace. Existing occupied storage is refused. This
producer test is separate from the governed calendar API lifecycle.

Governed query division is numeric on every source (`3/2 = 1.5`). The native
connector probe retains each engine's literal arithmetic expectation. Customer
107 with no orders and order 6 with no lines are direct-connector fixture
invariants. The independent sales and lines groups have separate governed
population/isolation assertions.

## Retained demo project

The owner's requested reusable models/projects are retained. The normal
`seed_acme_demo_project.py` flow also adds this bundle as the separate
`source-compat` project in `acme-demo`. An existing project is left intact.
To add only this project, use the existing protected demo bootstrap environment:

```bash
TESSALLITE_TEST_TENANT_RESET=1 python scripts/seed_acme_demo_project.py --slug acme-demo --bundle source-compat
```

Connections start deferred unless explicitly configured. The optional protected
`TESSALLITE_COMPAT_DEMO_SOURCE_DSN` binds PostgreSQL to the prepared external
fixture database, never the system/runtime database. Prepare `compat_demo_pg`
as its writable target namespace. Import does not deploy models; Save/Deploy
uses the normal product operations. Other source profiles remain unready until
their real credentials and fixtures are available.

This workflow does not delete reusable projects or models. Live scenario
teardown uses the existing `CleanupRegistry` only for disposable artifacts it
created. Retained assets remain visible with their run/project identities.


The live feature cases create disposable lists, Named Queries, glossary entries
and a temporary native sales measure through public APIs, then verify removal
and publish that removal. Aggregate/pocket builds and the fiscal/ISO calendars
are retained with their test models for future use; their identities are recorded
in local run state. A selected profile never accepts a source fallback as an
accelerator pass.

Calendar/model preparation also declares `compat_row_*` dimensions from the
original key dimensions' explicit source-column IDs. Physical `order_id`,
`customer_id` and `org_key` names repeat across the independent facts. The
existing pocket storage-identity guard may safely refuse their ambiguous bare
names. Full fixture-row parity uses those declared dimensions, explicit numeric
aggregates at the unique order grain, and original fixture output aliases. It
checks every visible physical fixture value and type plus source/pocket row and
column order. The original fields and all seven primary models remain intact;
no storage proof is relaxed. Model preparation precedes accelerator creation,
and older aggregate plans are retained when calendar authoring changes the join
graph. A normal definition API creates the current reusable aggregate.

Stored Named Query serving is currently refused for a multi-fact-group model.
The suite checks scoped live execution, refresh status and the actual unscoped
refusal separately. A fresh stored table is not reported as a serving pass when
that guard refuses the reference.

The source corpus also explains every query with the same persona, group and
role context before executing it. The `SQL-SIMILAR` probe retains the Snowflake
`SIMILAR TO` risk as an actual execution requirement. Its independent CSV oracle
is 10.11 for the `Caf%` customer pattern; vendor syntax errors are failures.

The viewer tests create real member logins, project-viewer grants and a temporary
member persona/policy, in separate alpha and beta lifecycles. They verify source,
available accelerator, JDBC and XMLA results plus hidden-field and authoring
denials, then verify removal of those temporary security objects. They do not
claim local custom-claim assignment. Mutation tests import retained run-local
model clones and mutate only their five uniquely named physical copies.

BigQuery and SQL Server additionally import retained clones targeting the same
run's prepared external PostgreSQL scratch. Prepare PostgreSQL in that run first
with the seed CLI. The tests require real aggregate builds and alpha/beta route
parity. BigQuery-to-PostgreSQL pockets must actually build and serve typed quote,
Unicode, NULL/blank, decimal and timestamp probes. SQL Server-to-PostgreSQL pocket
creation must return its documented unsupported-transfer refusal. The other five
source profiles explicitly report those two representative tests as
`NOT_APPLICABLE`, excluded from supported-pass counts.

## Evidence report

Commit the implementation before the final test invocation. Each profile writes
its complete invocation to exactly `<profile>.xml` beside `state.json` and the
case JSON. Targeted retry XML files stay diagnostic; the collector reads only
the canonical file. The full command above includes all four owning homes.
The exact executed case counts come from JUnit. `executed_assertions` in feature
evidence is a conservative minimum of checked outcomes, not Python assertion
instrumentation or a count of additional test cases.

The connection case records Python, SQLGlot and driver versions, configured source
time zone and query-cost cap. Pin a known source engine version in the protected
profile as `COMPAT_<SHORT>_ENGINE_VERSION` (short names: PG, BQ, DBX, SPARK,
REDSHIFT, SNOWFLAKE, SQLSERVER). This pin is labelled operator-provided; the
connection API does not expose the server version. An absent version is reported
as `UNREPORTED`, never inferred from a connector name.

```bash
python scripts/source_compat_report.py --run-id sc-001 --record-local-deployment --compose-project source-compat
```

`--run-id` uses the same bounded identity and repository run directory as the
seed tool. An explicit `--run-dir` remains available instead. Use `--git-sha`
to collect an already executed historical build; its case and deployment
identities must still match that exact SHA.

The collector writes `results.json` and `summary.md`. It enumerates all seven
canonical profiles, every frozen oracle/feature case and the existing native and
calendar test owners. A pass requires matching clean commit/run/fixture/bundle
identity, passing JUnit, actual case assertions, measured bindings and verified
cleanup. The optional local recording flag reads only `docker ps` and
`docker inspect` for the explicit dedicated project and writes the Core/Edge
image IDs and commit labels to `deployment.json`. It never records container
environment values. An older Core or Edge label is accepted only when the clean
tested commit descends from it, the deploy change detector excludes that image,
and, for Edge, the recorded frontend build-args digest matches. For a remote
stack, provide equivalent deployment evidence in that file;
a test-checkout SHA alone cannot certify the deployed product. Later report-only
runs can omit the recording flag and reuse that evidence.
Native JUnit carries its build identity. Skips, missing cases, dirty or
stale evidence and source fallback cannot certify an accelerator. Refusals and
the two representative-topology exclusions have separate counts. Missing
endpoints remain unready with zero executed compatibility cases.

Exit0 means all seven profiles satisfy the tested scope. Exit2 preserves a
partial/unready, unexecuted or failed matrix; exit1 means the evidence itself
cannot be read or validated. Generated output stays under the ignored run tree.
