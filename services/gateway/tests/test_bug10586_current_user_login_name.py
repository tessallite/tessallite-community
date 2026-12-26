"""Bug-10586: ``current_user`` / ``session_user`` returned the fixed word
"tessallite" instead of the person who connected.

PostgreSQL reports the connected role's name, and clients that read it then
look that role up (pg_roles, pg_user, pg_get_userbyid). The gateway imitates a
single role (OID 10); it now carries the authenticated login name (the
verified JWT subject), consistently in every place that names it.
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.auth.base import TokenPayload
from src.jdbc.catalogue import CatalogueDB
from src.jdbc.server import PGWireServer

USER = "ana.lopez@acme-demo.com"


def _rows(cat, sql):
    result = cat.execute(sql)
    assert result is not None, sql
    return [tuple(row) for row in result[1]]


def test_current_user_and_role_rows_report_the_login_name():
    cat = CatalogueDB(
        model_names=["sales"], table_columns={"sales": []},
        tenant_slug="acme", session_user=USER,
    )
    try:
        assert _rows(cat, "SELECT current_user, session_user") == [(USER, USER)]
        assert _rows(cat, "SELECT rolname FROM pg_catalog.pg_roles WHERE oid = 10") == [(USER,)]
        assert _rows(cat, "SELECT usename FROM pg_catalog.pg_user") == [(USER,)]
        assert _rows(cat, "SELECT pg_catalog.pg_get_userbyid(10)") == [(USER,)]
        assert _rows(
            cat, "SELECT rolname FROM pg_catalog.pg_roles WHERE rolname = current_user",
        ) == [(USER,)]
        owners = {row[0] for row in _rows(cat, "SELECT tableowner FROM pg_catalog.pg_tables")}
        assert owners == {USER}
    finally:
        cat.close()


def test_template_role_is_not_changed_for_other_connections():
    first = CatalogueDB(model_names=[], table_columns={}, session_user=USER)
    second = CatalogueDB(model_names=[], table_columns={}, session_user="bo@acme-demo.com")
    try:
        assert _rows(first, "SELECT current_user") == [(USER,)]
        assert _rows(second, "SELECT rolname FROM pg_catalog.pg_roles") == [("bo@acme-demo.com",)]
    finally:
        first.close()
        second.close()


class _Writer:
    def __init__(self) -> None:
        self.buf = bytearray()

    def write(self, data: bytes) -> None:
        self.buf.extend(data)

    async def drain(self) -> None:
        return None


def _reader() -> asyncio.StreamReader:
    reader = asyncio.StreamReader()
    reader.feed_eof()
    return reader


@pytest.mark.asyncio
async def test_password_login_records_the_verified_subject():
    server = PGWireServer()
    gov = MagicMock()
    gov.is_throttled.return_value = False

    async def _ok(token):
        return None

    with patch("src.jdbc.server.get_governor", return_value=gov), \
            patch("src.jdbc.server.proto.read_password_message",
                  new=AsyncMock(return_value="s3cret")), \
            patch("src.jdbc.server.login_for_token",
                  new=AsyncMock(return_value="issued.jwt.token")), \
            patch("src.jdbc.server.verify_jwt_token",
                  return_value=TokenPayload(sub=USER, tenant_id="acme", exp=0, extra={})), \
            patch("src.jdbc.server.validate_session_upstream", new=_ok):
        ok = await server._authenticate(
            {"database": "acme", "user": "Ana.Lopez@acme-demo.com"}, _reader(), _Writer(),
        )

    assert ok is True
    assert server._session_user == USER
    cat = server._new_catalogue(False)
    try:
        assert _rows(cat, "SELECT current_user") == [(USER,)]
    finally:
        cat.close()
