"""Bug-10802: the wire dialect name postgresql must not reach sqlglot raw.

The query panel sends dialect postgresql. sqlglot rejects that spelling.
These calls use the same alias as the SQL parser, so a pivot no longer
fails while the statement is being read back.
"""
from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace

from cryptography.fernet import Fernet

# Settings refuse placeholder secrets unless pytest and TESSALLITE_TESTING
# are both set. Generate a throwaway key so this file can also run as a
# script. Nothing here connects to a database.
os.environ.setdefault("CREDENTIAL_ENCRYPTION_KEY", Fernet.generate_key().decode())
os.environ.setdefault("SYSTEM_ADMIN_PASSWORD", "Test-password-1")
os.environ.setdefault("JWT_SECRET_KEY", "bug-10802-unit-test-jwt-secret-value")

from fastapi import HTTPException  # noqa: E402
import sqlglot  # noqa: E402

from src.api.routes import (  # noqa: E402
    _execute_independent_totals,
    _resolve_qualified_grouping,
    _sqlglot_dialect,
)
from src.api.query_contracts import ExecuteRequest  # noqa: E402
from src.api.query_parameters import _parse  # noqa: E402


def test_sqlglot_rejects_the_wire_spelling_postgresql():
    try:
        sqlglot.parse_one("SELECT 1", read="postgresql")
    except ValueError as exc:
        assert "postgresql" in str(exc)
    else:
        raise AssertionError("sqlglot accepted the raw wire spelling")


def test_bug_10802_alias_is_the_name_sqlglot_accepts():
    dialect = _sqlglot_dialect("postgresql")
    rendered = sqlglot.parse_one("SELECT 1", read=dialect).sql(dialect=dialect)
    assert "SELECT" in rendered.upper()


def test_bug_10802_qualified_grouping_accepts_postgresql():
    body = SimpleNamespace(
        dialect="postgresql",
        raw_query="SELECT 1 /* catalog__field */",
        model_id="unused",
    )
    logical = SimpleNamespace(raw_query="SELECT 1 /* catalog__field */")
    result = asyncio.run(
        _resolve_qualified_grouping(
            body, logical, None, tenant_id="acme-demo",
            current_user=None, persona=None, service_scope_verified=False,
        )
    )
    assert result is None


def test_independent_totals_refuses_a_grouped_statement_in_the_postgresql_wire_dialect():
    body = ExecuteRequest(
        dialect="postgresql",
        raw_query="SELECT SUM(budget_amount) FROM budget_vs_actual GROUP BY region",
        model_id="unused",
    )
    logical = _parse(body)
    try:
        asyncio.run(
            _execute_independent_totals(
                body,
                logical,
                None,
                user_identity="viewer@acme-demo.com",
                principal=None,
                current_user=None,
                service_scope_verified=False,
                persona_id=None,
                persona=None,
                tenant_id="acme-demo",
            )
        )
    except HTTPException as exc:
        assert exc.status_code == 422
        assert exc.detail["error_type"] == "composed_query_unsupported"
    else:
        raise AssertionError("expected the shape check, not a dialect crash")
