"""Bug-10545: a test that did not name a system database must never reach the
developer's live stack through the built-in ``localhost:5432`` default."""
from __future__ import annotations

from urllib.parse import urlsplit

from shared.config.settings import Settings


def test_unset_system_database_url_under_pytest_is_unreachable(monkeypatch) -> None:
    monkeypatch.delenv("SYSTEM_DATABASE_URL", raising=False)
    url = Settings(_env_file=None).SYSTEM_DATABASE_URL
    host = urlsplit(url.replace("+asyncpg", "")).hostname or ""
    assert host.endswith(".invalid"), url
    assert "localhost" not in url and "127.0.0.1" not in url


def test_explicit_system_database_url_is_respected(monkeypatch) -> None:
    dsn = "postgresql+asyncpg://postgres:pw@127.0.0.1:55440/tessallite_system"
    monkeypatch.setenv("SYSTEM_DATABASE_URL", dsn)
    assert Settings(_env_file=None).SYSTEM_DATABASE_URL == dsn


def test_explicit_constructor_value_is_respected(monkeypatch) -> None:
    monkeypatch.delenv("SYSTEM_DATABASE_URL", raising=False)
    dsn = "postgresql+asyncpg://u:p@db:5432/tessallite_system"
    assert Settings(_env_file=None, SYSTEM_DATABASE_URL=dsn).SYSTEM_DATABASE_URL == dsn
