# Acme demo seed bundle

The modely April fiscal hierarchy contains Fiscal Year and Date levels. Its
existing ending-year formula and business-date dimension provide the keys;
both the editable model and exported deployment carry the two levels required
by hierarchy preview. The project seed preserves those current definitions. Before import, the Acme
and Community seed entrypoints discard the bundle's saved model-version history.
The product importer saves a fresh version of each previously deployed model's
current definition, ready for the ordinary explicit deployment step. Old history
is not reintroduced by reseeding; the checked-in bundle and manifest remain
unchanged.

The full host reseed command uses `PGHOST` and `PGPORT` for the metadata
database when a sourced container environment names `postgres` or `core`.
Explicit external database and scheduler URLs remain authoritative. The
stored source connection keeps its container address. Prepare the local
services with the canonical fast-deploy command before reseeding.

## Import a separate project

The project seed uses the product project importer. With the usual protected
seed configuration loaded, select a new destination with:

```bash
TESSALLITE_TEST_TENANT_RESET=1 python tessallite/scripts/seed_acme_demo_project.py --project-slug project_copy
```

An existing project is left intact. The report includes fresh destination ids,
missing credentials and other structured warnings; the imported models remain
undeployed until the ordinary deploy workflow is run.

The former two-step `seed_acme_demo_models.py` command is a compatibility
adapter to that same owner. It can populate an empty topology project while
preserving its connections, skip when all declared models already exist, or
create a new project with `--project-slug project_copy`. A partially populated
project is refused before mutation. It does not append missing models or
silently replace a working project. `--bundle PATH` accepts a project bundle or
a native model-export envelope; no bundle model count is hard-coded. It
requires the protected `ACME_DEMO_EMAIL` (or `ACME_DEMO_EMAIL_FILE`) modeller
identity, which the importer makes administrator of the imported project; it
refuses to start without it.

## Fixed-width target proof fixture

The `bpchar_target_proof` model is a small seeded fixture for PostgreSQL
`CHAR(8)` values materialised to the existing `BQ-conn-large` BigQuery
connection. Its source table is loaded from `deploy/Sample-db/create-tables.sql`
and `deploy/Sample-db/large-data-sample.sql`; the three codes deliberately have
different lengths so trailing-space preservation can be checked. The bundle
contains the model and target definition, not credentials or a materialised
aggregate. Create the `g6_bpchar_proof` dataset in the configured BigQuery
project, then configure credentials through the protected
`BQ_SERVICE_ACCOUNT_JSON` setting before refreshing or creating an aggregate
for this model.
