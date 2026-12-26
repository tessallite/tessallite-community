"""Git credentials cross project bundles only with passphrase protection."""
from __future__ import annotations

import base64
from copy import deepcopy
from uuid import UUID, uuid4

import pytest
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select

from shared.db.models import Project, ProjectSetting
from shared.model_snapshot.credential_envelope import build_envelope, fernet_from_envelope
from shared.model_snapshot.project_rehydrator import (
    ProjectImportError,
    import_project,
    plan_project_import,
)
from shared.model_snapshot.project_serialiser import export_project
from src.api.git_settings import GitSettingsWrite, _merged, resolve_git_remote
from tests.integration.test_versioning_consistency_db import _DB_URL, _isolated_schema

pytestmark = [pytest.mark.integration, pytest.mark.skipif(not _DB_URL, reason="requires PostgreSQL")]


async def _seed_remote(factory, monkeypatch, source):
    monkeypatch.setattr("src.api.git_settings.get_credential_fernet", lambda: source)
    project_id = uuid4()
    value = _merged({}, GitSettingsWrite(
        remote_url="http://127.0.0.1/repository.git", branch="models", token="project-access-token",
    ))
    async with factory() as db:
        db.add(Project(id=project_id, slug="original", display_name="Original"))
        await db.flush()
        db.add(ProjectSetting(project_id=project_id, key="git_remote", value_json=value))
        await db.commit()
    return project_id, value


@pytest.mark.asyncio
@pytest.mark.parametrize("include_credentials", [False, True])
async def test_git_credentials_round_trip_only_with_passphrase(
    tenant_schema_pool, monkeypatch, include_credentials,
):
    """Bug-13461, Bug-16979: Export reconstructs public Git settings from the stored row."""
    source, destination = (Fernet(Fernet.generate_key()) for _ in range(2))
    portable, envelope = build_envelope("project-transfer-passphrase")
    legacy_token = uuid4().hex
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        project_id, original = await _seed_remote(factory, monkeypatch, source)
        stored = {**original, "token": legacy_token, "extra": {"token": legacy_token}}
        async with factory() as db:
            git_setting = await db.get(ProjectSetting, (project_id, "git_remote"))
            git_setting.value_json = stored
            db.add_all([
                ProjectSetting(project_id=project_id, key="locale.currency", value_json="GBP"),
                ProjectSetting(project_id=project_id, key="locale.timezone", value_json=None),
                ProjectSetting(project_id=project_id, key="agent.llm_config_id", value_json=str(uuid4())),
            ])
            await db.commit()
        async with factory() as db:
            bundle = await export_project(
                project_id, db, tenant_slug="source", sections={"project_settings"},
                include_credentials=include_credentials, system_fernet=source,
                passphrase_fernet=portable if include_credentials else None,
            )
        bundle["credentials_envelope"] = envelope if include_credentials else None
        settings = {row["key"]: row for row in bundle["project_settings"]}
        assert set(settings) == {"git_remote", "locale.currency", "locale.timezone"}
        exported = settings["git_remote"]
        assert exported["value"] == {"remote_url": original["remote_url"], "branch": "models"}
        assert legacy_token not in str(bundle)
        assert "project-access-token" not in str(bundle)
        assert original["encrypted_token"] not in str(bundle)
        if include_credentials:
            encrypted = base64.b64decode(exported["credentials"])
            assert portable.decrypt(encrypted) == b"project-access-token"
            with pytest.raises(InvalidToken):
                source.decrypt(encrypted)
        else:
            assert "credentials" not in exported

        async with factory() as db:
            imported = await import_project(
                bundle, db, project_slug_override="copy", system_fernet=destination,
                passphrase_fernet=fernet_from_envelope("project-transfer-passphrase", envelope)
                if include_credentials else None,
            )
            await db.commit()
        monkeypatch.setattr("src.api.git_settings.get_credential_fernet", lambda: destination)
        async with factory() as db:
            copy_id = UUID(str(imported["project_id"]))
            remote = await resolve_git_remote(db, copy_id)
            assert (remote.url, remote.branch, remote.token) == (
                original["remote_url"], "models", "project-access-token" if include_credentials else None,
            )
            assert (await db.get(ProjectSetting, (project_id, "git_remote"))).value_json == stored
            assert (await db.get(ProjectSetting, (copy_id, "locale.currency"))).value_json == "GBP"
            assert (await db.get(ProjectSetting, (copy_id, "locale.timezone"))).value_json is None
            if include_credentials:
                installed = (await db.get(ProjectSetting, (copy_id, "git_remote"))).value_json
                with pytest.raises(InvalidToken):
                    source.decrypt(installed["encrypted_token"].encode())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "untrusted", ["installation_token", "plaintext_token", "undeclared_credentials", "remote_command"],
)
async def test_unprotected_or_unsafe_git_settings_are_refused_before_replace(
    tenant_schema_pool, monkeypatch, untrusted,
):
    """Bug-16979: Preview and replacement reject credentials in Git metadata."""
    source = Fernet(Fernet.generate_key())
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        project_id, original = await _seed_remote(factory, monkeypatch, source)
        async with factory() as db:
            bundle = await export_project(
                project_id, db, tenant_slug="source", sections={"project_settings"},
            )
        setting = bundle["project_settings"][0]
        if untrusted == "installation_token":
            setting["value"]["encrypted_token"] = original["encrypted_token"]
        elif untrusted == "plaintext_token":
            setting["value"]["token"] = uuid4().hex
            setting["value"]["extra"] = {"token": uuid4().hex}
        elif untrusted == "undeclared_credentials":
            setting["credentials"] = base64.b64encode(original["encrypted_token"].encode()).decode()
        else:
            setting["value"]["remote_url"] = "--upload-pack=touch marker;"

        async with factory() as db:
            for operation in (plan_project_import, import_project):
                with pytest.raises(ProjectImportError, match="git_remote|Git credentials") as error:
                    await operation(bundle, db, mode="replace")
                if untrusted == "plaintext_token":
                    assert "git_remote.token" in str(error.value)
                    assert "git_remote.extra" in str(error.value)
                    assert setting["value"]["token"] not in str(error.value)
                assert (await db.get(ProjectSetting, (project_id, "git_remote"))).value_json == original
                await db.rollback()
        async with factory() as db:
            assert (await db.get(ProjectSetting, (project_id, "git_remote"))).value_json == original
            assert (await db.execute(select(Project.id))).scalars().all() == [project_id]


@pytest.mark.asyncio
async def test_wrong_git_passphrase_rolls_back_replacement(tenant_schema_pool, monkeypatch):
    source = Fernet(Fernet.generate_key())
    portable, envelope = build_envelope("correct-transfer-passphrase")
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        project_id, original = await _seed_remote(factory, monkeypatch, source)
        async with factory() as db:
            bundle = await export_project(
                project_id, db, tenant_slug="source", sections={"project_settings"},
                include_credentials=True, system_fernet=source, passphrase_fernet=portable,
            )
        bundle["credentials_envelope"] = envelope
        untouched = deepcopy(bundle)
        async with factory() as db:
            db.info["tenant_id"] = "git-import-fixture"
            with pytest.raises(InvalidToken):
                await import_project(
                    bundle, db, mode="replace", system_fernet=source,
                    passphrase_fernet=fernet_from_envelope("incorrect-transfer-passphrase", envelope),
                )
            await db.rollback()
        async with factory() as db:
            assert (await db.get(ProjectSetting, (project_id, "git_remote"))).value_json == original
        assert bundle == untouched


@pytest.mark.asyncio
@pytest.mark.parametrize("changed_remote", [False, True])
async def test_metadata_replacement_requires_git_reset_acknowledgement(
    tenant_schema_pool, monkeypatch, changed_remote,
):
    source = Fernet(Fernet.generate_key())
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        project_id, original = await _seed_remote(factory, monkeypatch, source)
        async with factory() as db:
            db.info["tenant_id"] = "git-import-fixture"
            bundle = await export_project(project_id, db, tenant_slug="source", sections={"project_settings"})
        if changed_remote:
            bundle["project_settings"][0]["value"]["remote_url"] = "https://example.org/other.git"
        async with factory() as db:
            db.info["tenant_id"] = "git-import-fixture"
            plan = await plan_project_import(bundle, db, mode="replace")
            assert [w.code for w in plan["warnings"]] == ["project_import.git_credentials_reset"]
            with pytest.raises(ProjectImportError, match="acknowledge_git_credential_reset"):
                await import_project(bundle, db, mode="replace")
            await db.rollback()
        async with factory() as db:
            db.info["tenant_id"] = "git-import-fixture"
            assert (await db.get(ProjectSetting, (project_id, "git_remote"))).value_json == original
            result = await import_project(bundle, db, mode="replace", acknowledge_git_credential_reset=True)
            await db.commit()
            assert [w.code for w in result["warnings"]] == ["project_import.git_credentials_reset"]
        async with factory() as db:
            db.info["tenant_id"] = "git-import-fixture"
            installed = (await db.get(ProjectSetting, (project_id, "git_remote"))).value_json
            assert "encrypted_token" not in installed
            assert installed["remote_url"] == bundle["project_settings"][0]["value"]["remote_url"]


@pytest.mark.asyncio
@pytest.mark.parametrize("credential", [None, "", "%%%", "eA==", "encrypted_empty", "encrypted_nontext"])
async def test_malformed_git_credential_preserves_destination(
    tenant_schema_pool, monkeypatch, credential,
):
    source = Fernet(Fernet.generate_key())
    portable, envelope = build_envelope("correct-transfer-passphrase")
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        project_id, original = await _seed_remote(factory, monkeypatch, source)
        async with factory() as db:
            bundle = await export_project(
                project_id, db, tenant_slug="source", sections={"project_settings"},
                include_credentials=True, system_fernet=source, passphrase_fernet=portable,
            )
        bundle["credentials_envelope"] = envelope
        if credential in {"encrypted_empty", "encrypted_nontext"}:
            credential = base64.b64encode(portable.encrypt(b"" if credential == "encrypted_empty" else b"\xff")).decode()
        bundle["project_settings"][0]["credentials"] = credential
        async with factory() as db:
            with pytest.raises((ProjectImportError, InvalidToken)):
                await import_project(bundle, db, mode="replace", system_fernet=source, passphrase_fernet=portable)
            # No rollback is needed to recover the original row: preflight made no writes.
            assert (await db.get(ProjectSetting, (project_id, "git_remote"))).value_json == original
            await db.rollback()
