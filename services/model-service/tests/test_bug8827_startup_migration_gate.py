"""Bug-8827 regression guards for the model-service startup migration gate."""
from __future__ import annotations

from pathlib import Path
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src import startup_migrations
from .result_fakes import FakeResult


REPO_ROOT = Path(__file__).resolve().parents[4]


class _SystemSession:
    def __init__(self, tenants):
        self._tenants = tenants

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def execute(self, statement):
        assert "ORDER BY tess_system.tenants.slug" in str(statement)
        assert "WHERE" not in str(statement)
        return FakeResult(sorted(self._tenants, key=lambda tenant: tenant.slug))


@pytest.fixture(autouse=True)
def _snapshot(monkeypatch):
    monkeypatch.delenv("DEPLOY_TENANTS", raising=False)
    monkeypatch.setattr(startup_migrations, "refresh_system_snapshot", AsyncMock())
    monkeypatch.setattr(startup_migrations, "_tenant_schema_at_head", AsyncMock(return_value=False))


def _tenant(slug: str, *, active: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        slug=slug,
        encrypted_db_url=f"url-{slug}".encode(),
        is_active=active,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("already_current", [False, True], ids=["upgrade-required", "verified-current"])
async def test_startup_gate_migrates_system_and_every_persisted_tenant(monkeypatch, already_current):
    """Bug-13289: cover every tenant; only exact-head verification avoids upgrade."""
    tenants = [_tenant("zeta"), _tenant("alpha", active=False)]
    calls: list[tuple[str, str | None, str | None]] = []

    def fake_run(mode, *, tenant_slug="", database_url=""):
        calls.append((mode, tenant_slug or None, database_url or None))

    monkeypatch.setattr(startup_migrations, "_run_alembic", fake_run)
    probe = AsyncMock(return_value=already_current)
    monkeypatch.setattr(startup_migrations, "_tenant_schema_at_head", probe)
    monkeypatch.setattr(
        startup_migrations,
        "SystemSessionLocal",
        lambda: _SystemSession(tenants),
    )
    monkeypatch.setattr(
        startup_migrations,
        "decrypt_str",
        lambda encrypted: encrypted.decode(),
    )
    monkeypatch.setattr(
        startup_migrations,
        "normalize_tenant_db_url",
        lambda url, slug: f"normalised-{slug}:{url}",
    )

    await startup_migrations.migrate_before_serve()

    assert calls == [("system", None, None)] + ([] if already_current else [
        ("tenant", "alpha", "normalised-alpha:url-alpha"),
        ("tenant", "zeta", "normalised-zeta:url-zeta"),
    ])
    assert [call.kwargs["tenant_slug"] for call in probe.await_args_list] == ["alpha", "zeta"]


@pytest.mark.asyncio
async def test_selected_tenants_upgrade_in_requested_order_before_serving(monkeypatch, caplog):
    """Bug-12404: startup must enforce the wrapper's selection, including verify mode."""
    monkeypatch.setenv("DEPLOY_TENANTS", " gamma, alpha, gamma ")
    monkeypatch.setenv("MODEL_SERVICE_STARTUP_MIGRATIONS", "verify")
    system_at_head = AsyncMock(return_value=True)
    monkeypatch.setattr(startup_migrations, "_system_schema_at_head", system_at_head)
    monkeypatch.setattr(startup_migrations, "_tenant_migration_targets", AsyncMock(return_value=[
        ("alpha", b"alpha"), ("beta", b"beta"), ("gamma", b"gamma"),
    ]))
    monkeypatch.setattr(startup_migrations, "get_settings", lambda: SimpleNamespace(
        RUNTIME_MIGRATION_DATABASE_URL="runtime-url",
    ))
    decrypted = []

    def decrypt(value):
        decrypted.append(value)
        return value.decode()

    monkeypatch.setattr(startup_migrations, "decrypt_str", decrypt)
    monkeypatch.setattr(startup_migrations, "normalize_tenant_db_url", lambda url, slug: url)
    runner = Mock()
    monkeypatch.setattr(startup_migrations, "_run_alembic", runner)

    await startup_migrations.startup_gate()

    assert [(call.args[0], call.kwargs["tenant_slug"]) for call in runner.call_args_list] == [
        ("system", ""), ("runtime", ""), ("tenant", "gamma"), ("tenant", "alpha"),
    ]
    assert decrypted == [b"gamma", b"alpha"]
    system_at_head.assert_not_awaited()
    assert "not upgraded in this deploy: beta" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("registry_unreadable", [False, True])
@pytest.mark.parametrize("requested", ["alpha,typo", ",", " , , ", " \t ", ",alpha", "alpha,", "alpha, ,beta"])
@pytest.mark.parametrize("mode", ["upgrade", "verify"])
async def test_invalid_selection_refuses_before_any_startup_migration(
    monkeypatch, registry_unreadable, requested, mode,
):
    """Bug-12404/Bug-12434: unknown names and blank entries refuse before any migration."""
    monkeypatch.setenv("DEPLOY_TENANTS", requested)
    monkeypatch.setenv("MODEL_SERVICE_STARTUP_MIGRATIONS", mode)
    system_at_head = AsyncMock(return_value=True)
    monkeypatch.setattr(startup_migrations, "_system_schema_at_head", system_at_head)
    targets = AsyncMock(return_value=[("alpha", b"alpha"), ("beta", b"beta")])
    if registry_unreadable:
        targets.side_effect = RuntimeError("registry unavailable")
    monkeypatch.setattr(startup_migrations, "_tenant_migration_targets", targets)
    runner, decrypt = Mock(), Mock()
    monkeypatch.setattr(startup_migrations, "_run_alembic", runner)
    monkeypatch.setattr(startup_migrations, "decrypt_str", decrypt)

    with pytest.raises(RuntimeError if registry_unreadable else ValueError):
        await startup_migrations.startup_gate()

    runner.assert_not_called()
    decrypt.assert_not_called()
    startup_migrations.refresh_system_snapshot.assert_not_awaited()
    system_at_head.assert_not_awaited()


@pytest.mark.asyncio
async def test_startup_gate_isolates_one_failure_and_continues(monkeypatch, caplog):
    """One tenant failure is logged while other tenants still migrate."""
    tenants = [_tenant("alpha"), _tenant("beta"), _tenant("gamma")]
    calls: list[str] = []

    def fake_run(mode, *, tenant_slug="", database_url=""):
        calls.append(tenant_slug or mode)
        if tenant_slug == "beta":
            raise RuntimeError("tenant migration failed")

    monkeypatch.setattr(startup_migrations, "_run_alembic", fake_run)
    monkeypatch.setattr(
        startup_migrations,
        "SystemSessionLocal",
        lambda: _SystemSession(tenants),
    )
    monkeypatch.setattr(
        startup_migrations,
        "decrypt_str",
        lambda encrypted: encrypted.decode(),
    )
    monkeypatch.setattr(
        startup_migrations,
        "normalize_tenant_db_url",
        lambda url, slug: url,
    )

    await startup_migrations.migrate_before_serve()

    assert calls == ["system", "alpha", "beta", "gamma"]
    assert "tenant=beta" in caplog.text
    assert "access_refused=true" in caplog.text
    assert "repair=system-admin-tenant-migration" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_stage", ["decrypt", "normalise"])
async def test_startup_gate_logs_decrypt_failure_and_migrates_remaining_tenants(
    monkeypatch,
    caplog,
    failure_stage,
):
    """A credential failure is explicit while healthy tenants continue."""
    tenants = [_tenant("alpha"), _tenant("beta"), _tenant("gamma")]
    calls: list[str] = []

    def fake_run(mode, *, tenant_slug="", database_url=""):
        calls.append(tenant_slug or mode)

    def fake_decrypt(encrypted):
        slug = encrypted.decode().removeprefix("url-")
        calls.append(f"decrypt:{slug}")
        if slug == "beta" and failure_stage == "decrypt":
            raise ValueError("cannot decrypt tenant credential")
        return encrypted.decode()

    def fake_normalise(url, slug):
        if slug == "beta" and failure_stage == "normalise":
            raise ValueError("invalid tenant URL")
        return url

    monkeypatch.setattr(startup_migrations, "_run_alembic", fake_run)
    monkeypatch.setattr(
        startup_migrations,
        "SystemSessionLocal",
        lambda: _SystemSession(tenants),
    )
    monkeypatch.setattr(startup_migrations, "decrypt_str", fake_decrypt)
    monkeypatch.setattr(
        startup_migrations,
        "normalize_tenant_db_url",
        fake_normalise,
    )

    await startup_migrations.migrate_before_serve()

    assert calls == [
        "system", "decrypt:alpha", "alpha", "decrypt:beta", "decrypt:gamma", "gamma",
    ]
    assert "tenant=beta" in caplog.text
    if failure_stage == "decrypt":
        assert "stored DB credentials cannot be decrypted with configured keys" in caplog.text
    else:
        assert "invalid tenant URL" in caplog.text
    assert all(f"url-{tenant.slug}" not in caplog.text for tenant in tenants)


def test_bug8827_refresh_paths_use_the_image_gate_without_an_entrypoint_override():
    """Bug-8827, Bug-13837: the direct and wrapped refresh paths must all retain the shared image gate."""
    entrypoint = (
        REPO_ROOT / "tessallite/services/model-service/entrypoint.sh"
    ).read_text(encoding="utf-8")
    assert entrypoint.index("python -m src.startup_migrations") < entrypoint.index(
        'exec "$@"'
    )

    dockerfile = (REPO_ROOT / "tessallite/services/model-service/Dockerfile").read_text(encoding="utf-8")
    assert "entrypoint.sh" in dockerfile
    assert 'ENTRYPOINT ["/app/entrypoint.sh"]' in dockerfile

    # Lane 11: in the local stack the six services run in Core, whose launcher
    # starts model-service through its own entrypoint (the gate) and starts the
    # other five only once it is ready.
    launcher = (REPO_ROOT / "tessallite/infra/core/launch.py").read_text(encoding="utf-8")
    assert '"cmd": ["./entrypoint.sh", "sh", "-c"' in launcher
    assert 'FIRST = "model-service"' in launcher
    core = (REPO_ROOT / "tessallite/infra/docker-compose.yml").read_text(encoding="utf-8")
    core_block = core.split("\n  core:\n", 1)[1].split("\n  frontend:", 1)[0]
    assert "entrypoint:" not in core_block
    assert "command:" not in core_block

    for compose_path, next_service in (
        (REPO_ROOT / "deploy/community/docker-compose.yml", "query-router"),
    ):
        compose = compose_path.read_text(encoding="utf-8")
        block = compose.split("\n  model-service:\n", 1)[1].split(
            f"\n  {next_service}:", 1
        )[0]
        assert "entrypoint:" not in block
        assert "command:" not in block
        for name in ("query-router", "optimizer", "scheduler", "agent-service"):
            service_block = re.split(
                r"\n  (?=\S)", compose.split(f"\n  {name}:\n", 1)[1], maxsplit=1
            )[0]
            assert "model-service:" in service_block

    fast_bash = (
        REPO_ROOT / "deploy/fast-rebuild-deploy/fast-deploy.sh"
    ).read_text(encoding="utf-8")
    fast_windows = (
        REPO_ROOT / "deploy/fast-rebuild-deploy/fast-deploy.bat"
    ).read_text(encoding="utf-8")
    community_install = (
        REPO_ROOT / "deploy/community/install.sh"
    ).read_text(encoding="utf-8")
    # The Windows script leaves tenant migrations to post_deploy.py.
    for refresh_path, tenant_migrations in (
        (fast_bash, "migrate/tenant"), (community_install, "migrate/tenant"),
        (fast_windows, "post_deploy.py\" --migrate-only"),
    ):
        assert "--entrypoint" not in refresh_path
        assert tenant_migrations in refresh_path
    assert "startup migration gate already ran" in fast_bash
    assert "skipping wrapper migrations after the mandatory startup gate" in fast_windows
    assert "docker compose --env-file \"$ENV_FILE\" up -d" in community_install
    assert '--wait --wait-timeout "$HEALTH_WAIT_SECS" core' in fast_bash  # Lane 11: model-service runs in Core
    assert "--wait --wait-timeout %HEALTH_WAIT_SECS% core" in fast_windows
    chart = (REPO_ROOT / "deploy/community/helm/tessallite-community/templates/services.yaml").read_text()
    assert 'if ne $name "model-service"' in chart
    assert "name: wait-for-model-migrations" in chart
    assert "startupProbe:" in chart


def test_bug8827_helm_upgrade_migrates_new_image_before_replacing_workloads():
    """Old healthy model pods cannot satisfy an upgrade's migration gate."""
    job = (
        REPO_ROOT / "deploy/community/helm/tessallite-community/templates/pre-upgrade-migrate-job.yaml"
    ).read_text()
    assert '"helm.sh/hook": pre-upgrade' in job
    assert 'include "tc.image" (dict "root" . "name" "model-service")' in job
    assert 'include "tc.commonEnv" .' in job
    assert job.count('include "tc.labels" .') == 2  # Job AND pod: intra-release NetworkPolicy.
    assert 'args: ["true"]' in job
    assert "command:" not in job  # Retain the image's migrate-then-serve entrypoint.
