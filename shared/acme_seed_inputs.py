"""Prepare the complete selected Acme import before acquiring write access."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
from pathlib import Path

from cryptography.fernet import Fernet

from shared.auth.identity import canonical_email
from shared.auth.password_limits import exceeds_bcrypt_limit
from shared.demo_seed_bundle import SeedBundleError, check_calendars, load_seed_bundle, manifest_digest
from shared.demo_source import compatibility_source_credentials


def check_demo_accounts(modeler, viewer, usernames):
    """Refuse account settings the import could not provision, before any reset."""
    if canonical_email(modeler["email"]) == canonical_email(viewer["email"]) or len(set(usernames)) != 2:
        raise ValueError("The demo administrator and viewer require separate accounts")
    for identity in (modeler, viewer):
        if "@" not in identity["email"] or exceeds_bcrypt_limit(identity["password"]):
            raise ValueError("Invalid demo email, or a password over the bcrypt byte limit")


def prepare_compatibility(bundle, profiles):
    check_calendars(bundle)
    for model in bundle["models"]:
        slug = model["model"]["slug"]
        matches = [p for p in profiles.values() if p["model_slug"] == slug]
        if len(matches) != 1:
            raise SeedBundleError("Missing or ambiguous compatibility model profile")
        scratch = matches[0]["scratch_namespace_template"].format(run_key="demo")
        if not re.fullmatch(r"compat_demo_[a-z0-9_]+", scratch):
            raise SeedBundleError("Invalid compatibility scratch schema")
        for target in model["data_targets"]:
            target["config"] = {**target.get("config", {}), "schema": scratch}
        for aggregate in model["aggregates"]:
            aggregate["target_schema"] = scratch


def prepare_connections(bundle, source, *, compatibility, service_account=None):
    transport = Fernet(Fernet.generate_key())
    bundle["credentials_included"] = True
    for connection in bundle["connections"]:
        payload = {}
        if connection["connection_type"] == "postgresql":
            payload = source
        elif connection["connection_type"] == "bigquery" and service_account is not None:
            payload = {"service_account_json": service_account}
        if payload:
            if compatibility:
                connection["config"] = {k: v for k, v in connection.get("config", {}).items()
                                        if k not in {"unconfigured", "import_placeholder"}}
                connection["config"]["time_zone"] = "UTC"
            encrypted = transport.encrypt(json.dumps(payload).encode())
            connection["credentials"] = base64.b64encode(encrypted).decode("ascii")
    return transport


def service_account_json():
    path = os.environ.get("BQ_SERVICE_ACCOUNT_JSON")
    if not path:
        return None
    try:
        text = Path(path).read_bytes()
    except (OSError, ValueError):
        # The value may be the key itself; never let it into an error text.
        raise SeedBundleError("BQ_SERVICE_ACCOUNT_JSON must name a readable key file") from None
    account = json.loads(text)
    if not isinstance(account, dict):
        raise SeedBundleError("Invalid BigQuery credential file")
    from shared.security.service_account_key import assert_service_account_endpoints_allowed
    assert_service_account_endpoints_allowed(account)
    return account


def prepare_projects(acme_path, compatibility_path, source, *, expected=None, acme_digest=None):
    """Hash the exact inputs used, before transport encryption introduces randomness."""
    compat = compatibility_source_credentials()
    revision = {}
    projects = {}
    for name, path in (("acme-demo", acme_path), ("source-compat", compatibility_path)):
        if path is None:
            continue
        digest = acme_digest if name == "acme-demo" and acme_digest else manifest_digest(path)
        bundle = load_seed_bundle(path, pinned_digest=digest, include_model_history=False)
        revision[name] = digest
        if name == "acme-demo":
            check_calendars(bundle)
            account = service_account_json()
            revision["account"] = account
            revision["source"] = source
            key = prepare_connections(bundle, source, compatibility=False, service_account=account)
        else:
            profiles = json.loads(path.with_name("profiles.json").read_bytes())
            revision["profiles"] = profiles
            revision["compat"] = compat
            prepare_compatibility(bundle, profiles)
            key = prepare_connections(bundle, compat, compatibility=True)
        from shared.model_snapshot.project_rehydrator import _validate_bundle
        _validate_bundle(bundle)
        projects[name] = bundle, key
    identity = hashlib.sha256(json.dumps(revision, sort_keys=True).encode()).hexdigest()
    if expected is not None and identity != expected:
        raise SeedBundleError("Demo inputs changed during reseed")
    return projects, identity
