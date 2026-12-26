# Model-service tests

From `tessallite/services/model-service`, use the configured development Python
environment:

```sh
python -m pytest tests -q --durations=20
```

For a focused edit, pass its owning test file(s). The full command retains all
existing cases; no fast-mode exclusions or weakened assertions were introduced.
The authoritative CI command, from the repository root, remains
`bash scripts/run-like-ci.sh model-service`.

Real PostgreSQL checks use `TESSALLITE_VERSIONING_DB_URL`; importer cases use
`TESSALLITE_IMPORTER_REHYDRATION_DB_URL`. Point these at a disposable test
database, with the existing test configuration. Deployment tests separately
require the explicit `TESSALLITE_RUN_LIVE_INTEGRATION` profile described in
`integration/live_profile.py`. Skipped tests are not proof of those boundaries.

## Keep setup cheap without losing isolation

- Fresh-schema PostgreSQL fixtures use `integration/schema_setup.py` only after
  creating an empty schema and setting its search path. SQLAlchemy generates
  the complete DDL and real PostgreSQL executes it in one batch. The catalog
  parity test compares it with normal `metadata.create_all`, including foreign
  keys, indexes and sequences. Do not use it for an existing database/schema.
- Bounded route, ownership and row-concurrency fixtures may declare `tables=`
  on `_isolated_schema`. The helper automatically includes every transitive
  foreign-key dependency, retaining the original table definitions. Each test
  still gets empty tables and real commits/independent connections. A missing
  relation fails fixture teardown even if application code caught the error.
  Whole-model snapshots, full migration histories and cascading deletion keep
  the default full schema. Narrow FK/column migration fixtures (0201, 0209,
  0220) retain their changed tables and complete FK dependencies. The catalog
  guard also compares selected tables against the full schema.
- Data-only tests explicitly request `tenant_schema_pool` and pass
  `pool=tenant_schema_pool` to `_isolated_schema`. Physical DDL is reused, not
  data, sessions or transactions: all rows are deleted in one real SQL
  statement, emptiness is checked, and sequences reset between borrowers.
  Foreign keys and triggers remain enabled; commits remain actual commits,
  never savepoints. Catalog drift fails cleanup. Nested borrowers get separate
  schemas. The session finalizer drops all pool-owned schemas.
- Migrations that alter DDL and intentional missing-sequence tests keep fresh
  schemas. Migration 0194 changes only data, so it can reuse verified DDL while
  retaining its real Alembic operations, atomicity and concurrency checks.
  The read-only ownership primitives share seeded data with fresh sessions and
  PostgreSQL READ ONLY transactions, preventing input mutations.
- Structural route checks use the separate `registered_app` fixture read-only.
  A test changing routes, dependencies or OpenAPI must build its own app.
- Share immutable expensive inputs, not mutable mocks or ORM state. PAT tests
  generate two real production-cost hashes once; verification still runs bcrypt
  for each case. Call-observing tests install their own fresh mocks/spies.
- Live business-builder read-only comparisons reuse real unscoped/12-month
  response baselines within their exclusive module. JSON decoding gives each
  consumer a fresh response tree. Cache/session/persona-isolation tests do not
  use these baselines: they retain their complete HTTP request sequences.
- Ten wizard cases share one publication of their independent KPI definitions
  and final cleanup. Every saved KPI still receives its original real evaluation
  and independent JDBC numeric checks; the external-mutation chain retains its
  separate lifecycle. Live log delivery samples 16 actual tail records per
  service in batches of four, retaining every-service delivery and exact
  persisted-count assertions without replaying a day's output.
- For timeout tests, keep the real timeout boundary and release test workers
  promptly after the outcome. Seed relative-date SQL cases using the database's
  date in the same transaction as evaluation, so timezone/midnight differences
  do not cause false failures.
- Lock-serialization checks use `lock_wait.py` to observe the specific backend
  waiting on its holder's real PostgreSQL advisory lock. Completion without
  contention fails; the five-second deadline is only a failure bound, not a
  sleep. Dedicated lock-timeout tests still exercise their real timeout.
  Startup's cached-factory recovery and two-process migration checks share
  one stale-schema repair cycle; neither subprocess nor readiness check is
  mocked or removed. Only fixture construction batches the two complete
  tenant migration histories in one interpreter.

Measurement commands, outcomes and limitations are recorded in
`../../../../work/model-service-test-speed-plan.md`.
