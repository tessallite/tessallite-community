"""Revival plan Lane 9: project-level git settings, tenant default kept (plan §8a)."""
from __future__ import annotations

import types
import uuid
from unittest.mock import patch

import pytest
from fastapi import HTTPException

from shared.db.models import Project, ProjectSetting, TenantSetting
from shared.git.model_repo import GitError
from src.api import git_settings as gs

PROJECT = uuid.uuid4()


class _Db:
    def __init__(self, project_value=None, tenant_value=None):
        self.rows = {}
        if project_value is not None:
            self.rows[(ProjectSetting, (PROJECT, "git_remote"))] = types.SimpleNamespace(value_json=project_value)
        if tenant_value is not None:
            self.rows[(TenantSetting, "git_remote")] = types.SimpleNamespace(value_json=tenant_value)
        self.rows[(Project, PROJECT)] = types.SimpleNamespace(slug="acme-demo")

    async def get(self, cls, key):
        return self.rows.get((cls, key))


def _stored(url, token=None, branch=None):
    return gs._merged({}, gs.GitSettingsWrite(remote_url=url, token=token, branch=branch))


@pytest.mark.asyncio
async def test_project_remote_wins_over_the_tenant_default():
    db = _Db(_stored("https://git.example.com/p.git", "pat-p", "models"), _stored("https://git.example.com/t.git"))
    remote = await gs.resolve_git_remote(db, PROJECT)
    assert (remote.url, remote.branch, remote.token) == ("https://git.example.com/p.git", "models", "pat-p")


@pytest.mark.asyncio
@pytest.mark.parametrize("url", [
    "https://git.example.com/t.git", "http://127.0.0.1/t.git",
    "ssh://private.example/t.git", "git://169.254.169.254/t.git", "file:///local/t.git",
])
async def test_tenant_default_applies_when_the_project_has_none(url):
    db = _Db(None, _stored(url, "pat-t"))
    remote, slug = await gs.git_target(db, PROJECT)
    assert (remote.url, remote.branch, remote.token, slug) == (url, "main", "pat-t", "acme-demo")


@pytest.mark.asyncio
async def test_no_remote_means_no_git():
    assert await gs.git_target(_Db(), PROJECT) is None


def test_token_is_stored_encrypted_and_never_read_back():
    stored = _stored("https://git.example.com/p.git", "pat-SECRET")
    assert "pat-SECRET" not in str(stored)
    assert gs._read(stored, "project") == gs.GitSettingsRead(
        remote_url="https://git.example.com/p.git", has_token=True, branch="main", source="project",
    )
    kept = gs._merged(stored, gs.GitSettingsWrite(remote_url="https://git.example.com/p.git"))
    assert kept["encrypted_token"] == stored["encrypted_token"]  # None keeps the token
    cleared = gs._merged(stored, gs.GitSettingsWrite(remote_url="https://git.example.com/p.git", token=""))
    assert "encrypted_token" not in cleared


@pytest.mark.parametrize("url,branch", [
    ("https://user:pat@git.example.com/p.git", None),
    ("--upload-pack=touch marker;", None),
    ("ext::sh -c touch% marker", None),
    ("https://git.example.com/p.git", "a..b"),
])
def test_credentials_in_the_url_and_unsafe_branches_are_refused(url, branch):
    with pytest.raises(HTTPException) as exc:
        _stored(url, branch=branch)
    assert exc.value.status_code == 422


@pytest.mark.asyncio
async def test_connection_check_never_returns_git_diagnostics_with_credentials():
    stored = _stored("https://git.example.com/p.git", "pat-SECRET")
    with patch.object(gs, "check_remote", side_effect=GitError(["git", "ls-remote"], 128, "Authentication failed pat-SECRET")):
        result = await gs._test(stored)
    assert result.success is False
    assert "pat-SECRET" not in result.model_dump_json()
