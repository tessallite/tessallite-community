"""Bug-7034: row security that cannot be applied inside a caller's subquery is
refused with a message about the statement, not a broken rule or a missing
source column. Tier: T2."""
from __future__ import annotations

import types

from src.api._sql_disclosure import ROW_SECURITY_SCOPE_ERROR_TYPE, row_security_scope_detail
from src.api.routes import _rls_scope_failure


class _PgError(Exception):
    def __init__(self, text, code):
        super().__init__(text)
        self.sqlstate = code


def _ctx(complex_sql=True):
    compiled = types.SimpleNamespace(
        sql_expression="region = 'EU'", rules_applied=["r1"],
        security_dimension_columns=("region",), is_deny_all=False,
    )
    bound = types.SimpleNamespace(logical_query=types.SimpleNamespace(has_complex_sql=complex_sql))
    return bound, types.SimpleNamespace(security_compiled=compiled)


def test_ambiguous_security_column_in_a_subquery_is_a_scope_refusal(monkeypatch):
    monkeypatch.setattr('src.security.has_active_rules', lambda c: True)
    bound, decision = _ctx()
    exc = _PgError('column reference "region" is ambiguous', "42702")
    assert _rls_scope_failure(exc, bound, decision)
    detail = row_security_scope_detail(exc, surface="/execute")
    assert detail["error_type"] == ROW_SECURITY_SCOPE_ERROR_TYPE
    assert "region" not in detail["message"]
    assert detail["message"].endswith("(Source error code 42702.)")


def test_missing_security_column_in_a_subquery_is_a_scope_refusal(monkeypatch):
    monkeypatch.setattr('src.security.has_active_rules', lambda c: True)
    bound, decision = _ctx()
    assert _rls_scope_failure(_PgError('column "region" does not exist', "42703"), bound, decision)


def test_an_ambiguous_caller_column_is_not_a_scope_refusal(monkeypatch):
    """Bug-11201: ambiguity among the caller's own columns is the caller's
    statement, not a row-security scope failure — it keeps the generic
    source-error mapping."""
    monkeypatch.setattr('src.security.has_active_rules', lambda c: True)
    bound, decision = _ctx()
    assert not _rls_scope_failure(
        _PgError('column reference "amount" is ambiguous', "42702"), bound, decision,
    )


def test_a_plain_statement_keeps_the_misconfigured_rule_contract(monkeypatch):
    monkeypatch.setattr('src.security.has_active_rules', lambda c: True)
    bound, decision = _ctx(complex_sql=False)
    assert not _rls_scope_failure(_PgError('column "region" does not exist', "42703"), bound, decision)
