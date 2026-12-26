# Tessallite Community Edition License Terms

Version: 1.2
Effective date: 2026-12-22

These terms describe the free, self-hosted Tessallite Community Edition under
the source-available Community model.

## 1. Definitions

**Licensor** means Tessallite Ltd, a company registered in England and Wales
(company number 17243379). Where these terms use "Tessallite" as the licensor or
an acting party (for example "Tessallite grants" or "Tessallite may terminate"),
that means the Licensor.

**Tessallite** means the Tessallite software, documentation, release bundle,
container images, configuration templates, demo content, and related materials
made available by or on behalf of the Licensor.

**Community Edition** means the free self-hosted edition activated by a signed
Community license file.

**Community Source** means source code intentionally published under the
source-available root `LICENSE` in the Tessallite Community repository.

**Proprietary Components** means Tessallite components licensed as part of the
Community runtime but not published as Community Source, including the license
manager, gateway guard, license issuer, proprietary policy modules, release
signing automation, and the proprietary optimizer and acceleration modules
included in both editions.

**Built-in demo tenant** means the demonstration tenant identified by the signed
license in force. Naming or seeding a tenant does not give it demo status.
Without a license in force, no tenant qualifies.

**Own tenant** means the tenant created or used by you for your own evaluation,
small-team, or internal use.

**Signed license** means the JSON license document issued by Tessallite and
verified locally by the product.

## 2. Grant

Subject to these terms and your signed license, Tessallite grants you a
non-exclusive, non-transferable license to install and run Community Edition for
internal evaluation, proof-of-value, development, training, and small-team
internal business use.

Each signed license carries an expiry date inside its signed content. A
Community license lasts one year from its issue date. No license is issued
without an expiry date. To keep using Community Edition after that date, obtain
a new signed license from Tessallite and install it. The product checks the
expiry date against the installation's own clock.

Community Source remains available under the source-available root `LICENSE`.
Proprietary Components are licensed under these Community terms.

## 3. Community Limits

The signed Community license limits only own tenants per installation, and
users and user-created models per own tenant. Unless the signed license states
otherwise, each installation has:

- one own tenant, in addition to the built-in demo tenant;
- two active users per own tenant;
- two user-created models per own tenant, across all its projects.

The license places no limit on projects, query volume, data size, sessions or
acceleration. Community and Enterprise Edition include the same product
features.

## 4. Signed Local License

Community Edition requires a signed local license file to activate protected
control-plane writes. The license manager verifies the license locally and
offline using public verification keys.

The product checks the limits when you create an own tenant, a user or a model,
and when you reactivate a user. It refuses an action that would exceed a limit.
It does not check the limits when you run a query.

License verification works offline. The installation never contacts Tessallite
automatically (see section 8).

## 5. Demo Tenant And Demo Data

The built-in demo tenant and demo source are provided for demonstration and
evaluation. Demo source credentials, if shipped or configured, may be read-only.
The demo tenant is intended for evaluation use, not as a production dataset or
bulk data extraction source.

## 6. Commercial Boundaries

A separate written agreement with Tessallite is required to:

- sell, sublicense, rent, lease, or transfer Community Edition or Proprietary
  Components to a third party;
- provide Tessallite as a hosted, managed, bureau, resale, OEM, white-label, or
  service-provider offering to third parties;
- use Tessallite names, logos, or marks outside written brand guidance.

You agree to:

- keep copyright, trademark, proprietary, and license notices in place;
- use Community Edition within the signed license limits;
- use signed-license and entitlement controls as provided;
- not reverse engineer, decompile, disassemble, or attempt to extract source
  code from Proprietary Components except to the extent mandatory law permits
  it.

## 7. Community Source

Nothing in these Community terms expands the source-available rights granted for
Community Source. If you modify Community Source, your rights and obligations for
those files are governed by the root `LICENSE` and
`LICENSE-SOURCE-AVAILABLE.md`.

These Community terms govern Proprietary Components, signed bundles, runtime
activation, and edition limits.

## 8. No Contact with Tessallite

Community Edition does not contact Tessallite automatically. It sends no beacon
or usage data and does not check for advisories or updates. It verifies your
signed license locally, without network calls, so it works offline and
air-gapped. No remote switch can disable an installation.

Tessallite publishes security advisories on its website. Any contact with
Tessallite is a manual step by a person, such as opening the website or
downloading a release.

Tessallite offers an optional reporting interface that you may use by your own
choice to tell Tessallite your license ID, product version and edition. The
product never uses it, and the product operates the same whether or not you use
it.

## 9. Enterprise Upgrade

A signed Enterprise license can raise or remove the three Community limits: own
tenants, users and user-created models.

## 10. Ownership

Tessallite and its licensors retain all rights not expressly granted. Community
Edition is licensed, not sold.

## 11. Warranty Disclaimer

Community Edition is provided without a commercial warranty unless Tessallite
agrees otherwise in writing.

To the maximum extent permitted by law, Tessallite does not provide implied
warranties for Community Edition, Community Source, documentation, examples,
demo data, container images, installation scripts, connectors, integrations,
migration scripts, updates, or related materials.

## 12. Limitation Of Liability

To the maximum extent permitted by law, Tessallite's aggregate liability for
Community Edition is limited to the greater of the amount you paid for Community
Edition in the twelve months before the claim or GBP 100.

## 13. Termination

Tessallite may end your Community license if you materially breach these terms
and do not cure the breach after written notice. If that happens, you must stop
using Proprietary Components and destroy copies of them, except where retention
is required by law.

Community Source rights continue only as permitted by the root source-available
`LICENSE`, unless separately terminated under that license.

## 14. Governing Law

These terms are governed by the laws of England and Wales. The courts of England
and Wales have exclusive jurisdiction, unless a separate written agreement signed
by Tessallite states otherwise.

## 15. Contact

For licensing questions, contact info@tessallite.io.
