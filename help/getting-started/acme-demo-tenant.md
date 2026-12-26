---
title: "Demo tenant: acme-demo"
audience: all
area: getting-started
updated: 2026-12-17
---

## What this covers

Tessallite ships with a ready-made demo workspace so a new operator can explore a working install without building anything from scratch. There are two closely related versions of it, and it is worth knowing which one you are looking at:

- The **Community demo** is the tenant your installed Community bundle can provision for you. It is named `demo`, uses the project `project-demo`, and contains three models. See "How it gets seeded in the Community bundle" below.
- The **acme-demo dev fixture** is the fuller workspace used by the Tessallite team for development and testing. It is named `acme-demo`, uses the project `project1`, and contains five models. It is not what the Community installer creates; it is described here because most feature walkthroughs and the test suite reference it.

The rest of this page describes the dev `acme-demo` fixture in detail (the reference for feature walkthroughs), then explains exactly what the Community installer does.

`acme-demo` supersedes the legacy `acme-test` fixture. `acme-test` scripts remain in `tessallite/scripts/` for backward compatibility, but new code should target `acme-demo`.

---

## What the dev acme-demo fixture contains

- One project (`project1`).
- Five models in that project. Two are the primary worked examples used throughout this help and the end-to-end test suite:
  - `ModelX` — small smoke model: one fact, a handful of measures, one persona, one row-security rule. The simplest model to read when you are learning the canvas.
  - `modely` — comprehensive model: two facts, snowflake dimensions, time + geo hierarchies, many measures (sum / avg / calculated / currency + percent formats / time variants), three personas, two row-security rules (mapping + role predicate), pocket tables, predictive aggregates (including a demand-driven one), lifecycle events, drill-through sets, and glossary entries. This is the model that exercises nearly every feature.
  - The remaining three — `Model L`, `onboarding`, and `inventory` — are additional sample models added so the demo tenant shows a realistic multi-model workspace (a fuller catalogue, more dimensions, and varied measure counts) rather than just two. They are good for exploring the Explorer and model-switching, but `modely` remains the reference for feature walkthroughs.
- Source schema `acme_demo_src` and target schema `acme_demo_target` in `tessallite_system`. Both are recreated on every reseed.

---

## How it gets seeded in the Community bundle

Two things are important to get right here, because they differ from the dev fixture above:

- The Community installer does **not** create the `acme-demo` tenant with five models. It provisions a smaller demo tenant named **`demo`**, in the project **`project-demo`**, with **three** models: `modely`, `onboarding`, and `inventory`.
- Seeding is **opt-in** and **off by default**. Installer seeding and in-app reseeding both enable **Sign in to demo** for viewer access. The button remains available after the Community containers are recreated with the same volumes.

### Turning the demo on

Before using the demo seed or reseed control, ask your database administrator to
provision a dedicated demo-only PostgreSQL role and configure
`TESSALLITE_DEMO_SOURCE_DSN` in `.env`, following the bundle README's "Demo tenant"
instructions. The seed refuses missing or unsafe source credentials. It also
preserves any existing tenant named `demo` that was not created and marked by the
built-in demo seed, including tenants from before that marker was introduced.

To include the demo dataset, set this in your `.env` **before** running `./install.sh`:

```
SEED_DEMO_TENANT=true
```

Then run the installer normally. When the flag is on, `./install.sh` runs the one demo-reseed path (`deploy/demo-tenant/reseed.py`): it loads the demo source data and seeds the `demo` tenant, project `project-demo`, and its three models — the same path the in-app demo-reseed button uses.

You can also leave the flag off at install time and provision the demo later from the in-app demo-reseed control on the **System Administration** page, without re-running the installer. Inside a tenant, the **Demo Tenant** section of the project settings appears only in the demo tenant itself, for its administrator. This section is informational. Only a system administrator can reset the demo from System Administration, and only a system administrator can read the output of the reset.

An interactive seed shows the generated demo administrator password once. After an
unattended install or in-app reseed, a Docker operator can retrieve it once using
the command in the bundle README's "Demo tenant" section.

### The installer checks its own work

When you ask for the demo (`SEED_DEMO_TENANT=true`), the installer does not just start the containers and declare success. It verifies the demo is actually usable, and **fails the install loudly if it is not**:

1. A failed seed is a failed install — the installer stops with an error instead of reporting success on an empty tenant.
2. It signs in as the demo viewer and confirms the expected number of models exist.
3. It runs a **real first query** through the gateway (the same JDBC path a BI tool uses) and requires it to return rows. If that query fails or returns nothing, the install fails.

So a "Tessallite Community is running" banner with the demo enabled means a real query already worked, not merely that the containers came up. You can re-run the same style of check any time with `./healthcheck.sh`, which now fails with a non-zero result if any required service (including the scheduler, optimizer, and agent) is down.

The verification thresholds and the demo target (tenant, project, model, and the smoke query) are configurable in `.env` — see the `SEED_DEMO_*` and `DEMO_SMOKE_*` keys in `.env.example` — so you can point the check at a different demo model without editing the installer.

---

## Checking the demo seed

From the repository root, use the development database configuration to compare all of `project1` on `acme-demo` with `tessallite/seeds/acme-demo/project.json`. The read-only check leaves the tenant and seed files unchanged.

```bash
python tessallite/scripts/export_acme_demo_models.py --check
```

The normal development reseed deploys the imported models, then builds and deploys `modelz` separately from `fact_groups_model.json`. Expect `[check] modelz: <model only in export>` and exit code 1 even if everything else matches. Investigate any other added or missing models, changed project or model definitions, and missing or changed deployed snapshots. Each also causes exit code 1.

To check the bundle alone, import it into an isolated rehearsal tenant and deploy its models without generating `modelz`. Replace `rehearsal-slug` with that tenant’s slug. A match exits 0, including when the only reported changes are expected target rebindings.

```bash
python tessallite/scripts/export_acme_demo_models.py --check --slug rehearsal-slug
```

To update the seed, use only an explicitly authorised `acme-demo` maintenance tenant. Run the read-only check first and confirm that the project contains only the intended bundle content. Exporting a normal reseed would also include `modelz` in the bundle. The exporter refuses missing seed models by default.

```bash
TESSALLITE_TEST_TENANT_RESET=1 python tessallite/scripts/export_acme_demo_models.py --slug acme-demo
```

Without `--check`, this command rewrites `project.json` and `MANIFEST.sha256` in `tessallite/seeds/acme-demo/`. Review both changes together before committing.

---

## Test fixture

`tests/conftest.py` exposes the `acme_demo_seeded` session-scoped pytest fixture. It is opt-in: set `ACME_DEMO_FIXTURE_ENABLED=1` (and `SYSTEM_DATABASE_URL` + `CREDENTIAL_ENCRYPTION_KEY`) to enable. It is checksum-gated via `tessallite/seeds/acme-demo/.last_seeded_checksum` (gitignored), so unchanged seed inputs are a no-op (~0.01 s); a fresh reseed runs in roughly six seconds.

The comprehensive coverage suite is `tests/e2e/test_acme_demo_modely.py` — one or more tests per feature row in the modely matrix. Run it with:

```bash
ACME_DEMO_FIXTURE_ENABLED=1 \
SYSTEM_DATABASE_URL=postgresql+asyncpg://tessallite:<pw>@localhost:5432/tessallite_system \
CREDENTIAL_ENCRYPTION_KEY=<key> \
pytest tests/e2e/test_acme_demo_modely.py
```

---

## Related

- [Install Tessallite Locally](install-local.md)
- [First-time setup](first-time-setup.md)
- [Workspaces and tenants](../concepts/workspaces-and-tenants.md)

---

← [Workspace Explorer](workspace-explorer.md) | [Home](../index.md) | [Install Tessallite Locally →](install-local.md)
