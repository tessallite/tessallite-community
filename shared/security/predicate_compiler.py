"""Compile row-security rules into a SQL predicate for a given principal.

Two rule shapes, discriminated by ``rule_type``:

* ``role_predicate`` — a restricted DSL expression evaluated if any of the
  rule's ``applies_to_roles`` matches the principal's role set. The special
  role ``"*"`` is a wildcard that matches every principal. DSL:
  ``dimension_equals(path, value)``, ``in(path, v1, v2, ...)`` (also accepted
  as ``dimension_in(path, v1, v2, ...)``),
  boolean composition via ``and(...)``, ``or(...)``, ``not(...)``.

* ``user_mapping`` — compiled to
  ``<dim_col> IN (SELECT <value_col> FROM <mapping_table> WHERE <user_col> = :user)``.

Composition (F-007-03 + wildcard baseline):

* WILDCARD (``"*"``) ``role_predicate`` rules are UNIVERSAL restrictions every
  principal must satisfy; they AND as mandatory baseline conjuncts and are never
  OR-composed with named grants (OR'ing would let a named-role caller bypass the
  universal floor — a fail-open widening).
* NAMED-role ``role_predicate`` fragments that apply are ALTERNATIVE entitlements
  — a multi-role caller is entitled to the UNION of their roles' row access, so
  those fragments are OR-composed (AND within one grant's co-restrictions).
* ``user_mapping`` fragments are independent identity restrictions and AND.

The effective predicate is ``AND(each wildcard, OR(named grants), each mapping)``.

Coverage / fail-closed: when named grants exist in the selected scope, a
wildcard restriction does not grant access. If the principal matches no named
grant there, ``compile_row_security`` returns a deny-all predicate (``0 = 1``)
unless the principal has an unmatched-audience exemption. A ``user_mapping``
rule cannot satisfy named-grant coverage. Wildcard-only policies apply to
everyone. Callers without a fact-group scope use the entire model.

This module compiles the predicate in canonical PostgreSQL SQL. The router
(:func:`query-router.src.routing.router._inject_security_where`) is the
enforcement pass: it ANDs the compiled predicate into the WHERE of every
SELECT that scans a physical table (per-scan injection, fail-closed). The
old subquery-wrap pass was retired in the F-007-01 fix because it
re-broke ``LIMIT`` semantics (Bug-915) and could not correctly scope a
scalar-subquery leak.

References use the last path segment as the declared dimension name. When
compiling a bound fact-group model, its pinned backing namespace supplies the
physical column and owning relation; a semantic alias is never sent as a
physical identifier. An absent or unsupported scoped binding refuses before
execution. Callers without a fact-group scope bind the declared dimension to
its source column and owning table by ID in the same way; a physical column
name never selects an owner.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from sqlalchemy import select as sa_select
from shared.db.scoped_record import load_scoped_record
from sqlalchemy.ext.asyncio import AsyncSession

from sqlglot import exp as sqlglot_exp
from sqlglot.errors import ParseError

from shared.connector_qualify import (
    CONNECTOR_TO_SQLGLOT_DIALECT,
    quote_identifier,
    registered_relation_sql,
)
from shared.db.models import ModelTable, RowSecurityRule
from shared.aggregate_type_mapping import (
    bigquery_bigdecimal_value_fits,
    floating_cast_type, numeric_column_shape,
)
from shared.security.execute_contract import ROW_SECURITY_DENY_ALL_RULE_ID
from shared.security.row_security_audit import (
    DEFAULT_ATTRIBUTE_SOURCE, ROW_SECURITY_CLAIM_SOURCES, ROW_SECURITY_VALID_SOURCES,
)
from shared.sqlglot_compat import exact_decimal_literal
from shared.type_family import is_numeric


IDP_SUBJECT_ATTRIBUTE_SOURCES = tuple(sorted(ROW_SECURITY_VALID_SOURCES - {DEFAULT_ATTRIBUTE_SOURCE}))
POCKET_IDP_SUBJECT_ERROR_CODE = "POCKET_IDP_SUBJECT_UNAVAILABLE"
POCKET_IDP_SUBJECT_REASON = (
    "Pocket creator's row security depends on IdP groups or claims; "
    "scheduled refresh cannot obtain a current IdP subject."
)


async def pocket_creator_requires_idp_subject(
    db: AsyncSession, model_id: Any, persona: Any | None,
) -> bool:
    """Whether a pocket creator needs live IdP attributes to compile row security."""
    if persona is not None and getattr(persona, "bypass_row_security", False):
        return False
    return (await db.execute(
        sa_select(RowSecurityRule.id).where(
            RowSecurityRule.model_id == model_id,
            RowSecurityRule.is_enabled.is_(True),
            RowSecurityRule.rule_type == "role_predicate",
            RowSecurityRule.attribute_source.in_(IDP_SUBJECT_ATTRIBUTE_SOURCES),
        )
    )).first() is not None


SecurityColumnOwner = tuple[str, str] | tuple[str, str, str]


class RowSecurityCompileError(Exception):
    """Raised when a row-security rule cannot be compiled."""


class RowSecurityDimensionError(RowSecurityCompileError):
    """The predicate filters a dimension other than the rule's declared one."""


class RowSecurityDialectError(RowSecurityCompileError):
    """Raised when a compiled predicate cannot be PROVEN safe to execute in a
    dialect other than the one it was compiled in (Bug-8396)."""


# Bug-8396: accept both canonical connector tokens (``postgresql``,
# ``hadoop_spark``) and sqlglot dialect tokens (``postgres``, ``spark``) so
# every call site can pass whichever it already holds. An unrecognised token is
# NOT defaulted to postgres — see ``_resolve_sqlglot_dialect``.
_DIALECT_TOKEN_ALIASES: dict[str, str] = {
    **CONNECTOR_TO_SQLGLOT_DIALECT,
    "postgres": CONNECTOR_TO_SQLGLOT_DIALECT["postgresql"],
    "pg": CONNECTOR_TO_SQLGLOT_DIALECT["postgresql"],
    "spark": CONNECTOR_TO_SQLGLOT_DIALECT["hadoop_spark"],
    "spark_sql": CONNECTOR_TO_SQLGLOT_DIALECT["hadoop_spark"],
    "mssql": CONNECTOR_TO_SQLGLOT_DIALECT["sqlserver"],
    "tsql": CONNECTOR_TO_SQLGLOT_DIALECT["sqlserver"],
}


def _resolve_sqlglot_dialect(token: str | None) -> str | None:
    """Map a connector or dialect token to a sqlglot dialect, or ``None``.

    Returning ``None`` for an unrecognised token is deliberate: a security
    predicate must never be transpiled on a guess. Callers treat ``None`` as
    "only a byte-identical token is acceptable" (see
    the query-router render boundary).
    """
    return _DIALECT_TOKEN_ALIASES.get((token or "").strip().lower())


def _parse_predicate(sql_text: str, dialect: str) -> tuple[Any, frozenset[tuple[str, ...]]]:
    """Parse a bare predicate under *dialect*; return its WHERE node and the
    set of qualified column identities it references."""
    import sqlglot

    ast = sqlglot.parse_one(f"SELECT 1 WHERE {sql_text}", read=dialect)
    where = ast.find(sqlglot_exp.Where)
    if where is None or where.this is None:
        raise RowSecurityDialectError(
            "the compiled row-security predicate did not parse to a WHERE clause "
            f"under dialect {dialect!r}"
        )
    return where, frozenset(tuple(part.name for part in c.parts) for c in where.find_all(sqlglot_exp.Column))


@dataclass(frozen=True)
class Principal:
    """The authenticated caller identity used for row-security matching.

    ``roles`` is a frozenset so rules that list multiple matching roles
    collapse to set-membership checks. ``groups`` carries IdP group names
    embedded in the JWT (populated at SSO login). ``claims`` carries
    arbitrary custom JWT claims for SAML attribute / OIDC scope matching.
    """

    user_identity: str
    roles: frozenset[str] = frozenset()
    groups: frozenset[str] = frozenset()
    claims: dict[str, Any] = field(default_factory=dict)
    # Authenticated grants and the signed embed exemption apply only to
    # unmatched-audience denial. Explicit and wildcard rules still apply.
    unmatched_role_coverage_exempt: bool = False

    @classmethod
    def from_current_user(cls, current_user: Any) -> "Principal":
        """Adapt the shared ``CurrentUser`` to a Principal.

        Bug-7995 / F-024-01: an embed session with an admin-authored RLS subject
        surfaces its role/groups/claims under these same attribute names, so an
        embedded principal is built identically to an interactive one. A bare
        embed token (no RLS role) carries the ``"embed"`` sentinel role — that is
        NOT a real IdP role, so it is mapped to an empty role set. This keeps a
        role-governed model failing closed (the coverage gate denies all rows)
        for a subject-less embed token, and prevents a rule that literally targets
        the string ``embed`` from being matched by every embed session.

        Bug-8017 / F-007-03: the principal's named-role set is built from the
        multi-valued ``CurrentUser.roles`` subject when present (minted on the
        JWT ``roles`` claim), so a caller entitled to several named RLS roles is
        matched against — and ORs the grants of — ALL of them, not only the
        single RBAC-tier ``role``. It falls back to ``{role}`` for legacy tokens
        and hand-built CurrentUser instances, keeping their behaviour identical.
        """
        from shared.auth.middleware import (
            CurrentEmbedUser, CurrentServiceUser, has_privileged_platform_role,
        )
        from shared.auth.roles import PRIVILEGED_SIGNED_ROLES
        from shared.auth.service_principal import SCOPE_POCKET_REFRESH

        role = getattr(current_user, "role", None)
        email = getattr(current_user, "email", None) or getattr(
            current_user, "user_id", ""
        )
        if role == "embed" and getattr(current_user, "is_embed", False):
            role = None
        # Bug-8017 / F-007-03: a caller entitled to several named RLS roles is
        # entitled to the UNION of their roles' row access, so the principal
        # must carry the FULL named-role set — not just the single RBAC-tier
        # ``role``. Prefer the multi-valued ``roles`` subject minted on the JWT
        # (populated by every human mint site and derived from the single
        # rls_role/role for embed/service tokens). Fall back to ``{role}`` when
        # ``roles`` is absent or empty (legacy tokens, hand-built CurrentUser,
        # or the embed sentinel that just cleared ``role``) so pre-fix behaviour
        # is byte-identical and no principal is ever widened or crashes.
        raw_roles = getattr(current_user, "roles", None)
        multi_roles = (
            frozenset(r for r in raw_roles if r)
            if isinstance(raw_roles, (list, tuple, set, frozenset))
            else frozenset()
        )
        # The embed sentinel path cleared ``role`` above; honour it by dropping
        # the sentinel from any minted roles list too (a bare embed token must
        # carry no named RLS role so a role-governed model fails closed).
        if getattr(current_user, "is_embed", False):
            multi_roles = multi_roles - {"embed"}
        if multi_roles:
            roles = multi_roles
        else:
            roles = frozenset([role]) if role else frozenset()
        # The role of a build token (BUILD_SERVICE_ROLE) opens the model to the
        # build; it is not a reader's role, so a rule for the people who hold
        # that role does not narrow the rows every reader is served from. A
        # rule for everyone still applies, and the build refuses.
        if (
            isinstance(current_user, CurrentServiceUser)
            and SCOPE_POCKET_REFRESH in current_user.service_scopes
            and not current_user.pocket_creator_context
        ):
            roles = frozenset()
        raw_groups = getattr(current_user, "groups", None) or []
        groups = frozenset(raw_groups) if raw_groups else frozenset()
        # F-007-02: carry IdP claims (SAML attributes / OIDC claims+scopes)
        # so saml_claim / oidc_scope attribute sources resolve at runtime,
        # not only in the /simulate preview.
        raw_claims = getattr(current_user, "claims", None)
        claims = dict(raw_claims) if isinstance(raw_claims, dict) else {}
        return cls(
            user_identity=email, roles=roles, groups=groups, claims=claims,
            unmatched_role_coverage_exempt=(
                has_privileged_platform_role(current_user)
                or (
                    isinstance(current_user, CurrentEmbedUser)
                    and role in PRIVILEGED_SIGNED_ROLES
                )
            ),
        )


@dataclass(frozen=True)
class CompiledPredicate:
    """Result of compiling all matching rules for a principal."""

    sql_expression: str
    active_rule_ids: tuple[str, ...]
    security_dimension_columns: tuple[str, ...] = field(default_factory=tuple)
    applied_rules: tuple[dict, ...] = field(default_factory=tuple)
    # Bug-7039: source_ids of mapping tables used by user_mapping rules.
    # Empty when no user_mapping rules are active. The router validates
    # that these match the fact query's execution source_id to prevent
    # cross-database subqueries that cannot execute.
    mapping_source_ids: tuple[str, ...] = field(default_factory=tuple)
    # The SQL dialect of the predicate text, independent of the physical source.
    compile_connector: str = "postgresql"
    # F-007-05 / Bug-8896: (dimension identity, physical_table_name) pairs so
    # ``_inject_security_where`` can qualify the security column with the
    # owning relation instead of fanning the predicate onto every scan.
    # Join planning retains each field's owner independently, keyed by its
    # dimension; empty means owner unknown. An entry carries its ModelTable ID
    # as a third item. Resolved from Dimension → ModelColumn → ModelTable.
    security_column_owners: tuple[SecurityColumnOwner, ...] = field(default_factory=tuple)
    # Bound (semantic dimension, source column, source owner). Ownership travels
    # with each reference: distinct fields may share a physical column name.
    # An empty owner denotes a reference no owner metadata qualified.
    security_dimension_bindings: tuple[tuple[str, str, str], ...] = field(default_factory=tuple)
    # Pinned backing IDs retained at binding, including predicate-only fields.
    security_dimension_column_ids: tuple[tuple[str, str], ...] = field(default_factory=tuple)
    # Types validated against the physical column, carried through remapping.
    numeric_cast_targets: tuple[str | None, ...] = field(default_factory=tuple)
    floating_cast_widths: tuple[int | None, ...] = field(default_factory=tuple)
    # Native casts whose semantics the canonical type alone cannot recover.
    source_dialect: str | None = None
    native_cast_types: tuple[str | None, ...] = field(default_factory=tuple)

    @property
    def policy_hash(self) -> str:
        """Deterministic hash of the compiled RLS policy for cache keying.

        Bug-7038: the result-cache key must incorporate the effective
        row-security rule identity so that tightening (editing, creating, or
        deleting) a rule invalidates stale pre-tightening cached rows. The
        hash is derived from the sorted rule IDs and the compiled SQL
        expression, both of which are deterministic across replicas for the
        same database state (same rules produce the same compiled output).
        """
        import hashlib
        canonical = "|".join(sorted(self.active_rule_ids)) + "||" + self.sql_expression
        if self.native_cast_types:
            canonical += repr((self.source_dialect, self.native_cast_types))
        return hashlib.sha256(canonical.encode()).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Rule loading + principal matching
# ---------------------------------------------------------------------------


async def _load_rules_for_model(
    db: AsyncSession, model_id: Any
) -> list[RowSecurityRule]:
    # Bug-7038 (codex review R1): ORDER BY id so the compiled sql_expression
    # is deterministic across replicas. Without this, two replicas loading the
    # same rules could produce different fragment ordering in the AND-joined
    # expression, causing cache-key divergence for identical policy state.
    result = await db.execute(
        sa_select(RowSecurityRule).where(
            RowSecurityRule.model_id == model_id,
            RowSecurityRule.is_enabled.is_(True),
        ).order_by(RowSecurityRule.id)
    )
    return list(result.scalars().all())


def _resolve_principal_attribute(
    source: str, claim_name: str | None, principal: Principal,
) -> frozenset[str]:
    """Return the set of values from the principal to match against applies_to_roles."""
    if source == DEFAULT_ATTRIBUTE_SOURCE:
        return principal.roles
    if source == "idp_group":
        return principal.groups
    if source in ROW_SECURITY_CLAIM_SOURCES:
        if not claim_name:
            return frozenset()
        raw = principal.claims.get(claim_name)
        if raw is None:
            return frozenset()
        if isinstance(raw, list):
            return frozenset(str(v) for v in raw)
        if source == "oidc_scope" and isinstance(raw, str):
            # OAuth2 grants are conventionally a space-delimited string
            # ("openid profile reports:read") — match each scope value.
            return frozenset(raw.split())
        return frozenset([str(raw)])
    return principal.roles


def _matched_grant_key(
    rule: RowSecurityRule, principal: Principal,
) -> tuple[str, str | None, frozenset[str]] | None:
    """Identify matching values within a single role, group or claim source."""
    source = getattr(rule, "attribute_source", None)
    if source not in ROW_SECURITY_VALID_SOURCES:
        # Preserve the role fallback for legacy stored values.
        source = DEFAULT_ATTRIBUTE_SOURCE
    claim_name = getattr(rule, "attribute_claim_name", None) if source in ROW_SECURITY_CLAIM_SOURCES else None
    subject = _resolve_principal_attribute(source, claim_name, principal)
    matched = subject.intersection(rule.applies_to_roles or ())
    return (source, claim_name, matched) if matched else None


# Fail-closed sentinel (F-007-01): a predicate that admits no row. When the
# query scope has named grants but none matches the principal, the
# principal is inside the governed audience with no applicable grant, so RLS
# must deny every row rather than run unfiltered. ``0 = 1`` is dialect-portable
# (every supported connector renders it identically) and needs no column to be
# visible in the scanned scope, so ``_inject_security_where`` can always inject
# it (unlike a column-scoped predicate).
_DENY_ALL_PREDICATE = "0 = 1"


# ---------------------------------------------------------------------------
# DSL parsing for role_predicate
# ---------------------------------------------------------------------------

# Restricted DSL: the grammar is intentionally tiny. Anything beyond the
# four recognised calls + boolean composition raises. This keeps the wrap
# predicates auditable at review time and closes the door on arbitrary SQL
# injection via stored expressions.
_DSL_FN_CALL_RE = re.compile(
    r"(?P<fn>[a-z_]+)\s*\((?P<args>.*)\)\s*$", re.IGNORECASE | re.DOTALL
)
_STRING_LITERAL_RE = re.compile(r"^'((?:[^']|'')*)'$")
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")


def _path_to_column(path: str) -> str:
    """Translate a dimension path to the column name the wrap references.

    Uses the last dotted segment. The inner query must project that
    column for the wrap to apply — v1 limitation logged to
    ``docs/execution/execution_issue-registry.md``.
    """
    if not path or not _IDENT_RE.match(path):
        raise RowSecurityCompileError(
            f"invalid dimension path in row-security rule: {path!r}"
        )
    return path.rsplit(".", 1)[-1]


async def enabled_rule_columns(
    db: AsyncSession, model_id: Any,
) -> list[tuple[str, str, str | None]]:
    """``(rule id, dimension path, column name)`` of each enabled rule of the model.

    The column is None when the stored path is not a valid dimension path.
    """
    columns: list[tuple[str, str, str | None]] = []
    for rule in await _load_rules_for_model(db, model_id):
        try:
            column = _path_to_column(rule.dimension_path)
        except RowSecurityCompileError:
            column = None
        columns.append((str(rule.id), rule.dimension_path, column))
    return columns


def _split_top_level(args: str) -> list[str]:
    """Split an argument list by top-level commas, respecting quotes + parens."""
    out: list[str] = []
    depth = 0
    in_str = False
    cur: list[str] = []
    i = 0
    while i < len(args):
        ch = args[i]
        if in_str:
            cur.append(ch)
            if ch == "'":
                if i + 1 < len(args) and args[i + 1] == "'":
                    cur.append("'")
                    i += 2
                    continue
                in_str = False
            i += 1
            continue
        if ch == "'":
            in_str = True
            cur.append(ch)
        elif ch == "(":
            depth += 1
            cur.append(ch)
        elif ch == ")":
            depth -= 1
            cur.append(ch)
        elif ch == "," and depth == 0:
            out.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        i += 1
    if cur:
        out.append("".join(cur).strip())
    return out


def _quote_value(
    v: str, connector: str = "postgresql", data_type: str | None = None,
    *, require_type: bool = False,
) -> str:
    m = _STRING_LITERAL_RE.match(v)
    if not m:
        raise RowSecurityCompileError(
            f"row-security predicate values must be single-quoted strings, got {v!r}"
        )
    # Decode the DSL literal before serializing it in canonical SQL.
    decoded = m.group(1).replace("''", "'")
    source_dialect = _resolve_sqlglot_dialect(connector)
    literal = sqlglot_exp.Literal.string(decoded)
    if not data_type:
        if require_type:
            raise RowSecurityCompileError("row-security column type is unavailable; sync the table's columns")
        # Grammar-only callers have no bound column metadata.
        return literal.sql(dialect="postgres")
    if not is_numeric(data_type):
        return _quote_scalar_value(decoded, data_type, source_dialect or "postgres")
    try:
        numeric_value = Decimal(decoded)
    except InvalidOperation as exc:
        raise RowSecurityCompileError(f"invalid numeric row-security value {decoded!r}") from exc
    if not numeric_value.is_finite():
        raise RowSecurityCompileError(f"invalid numeric row-security value {decoded!r}")
    if source_dialect == "postgres" and data_type.strip().lower() == "money":
        # Owner decision: compare as PostgreSQL does for a query parameter. The
        # server's lc_monetary sets the scale; finer rule values are rounded by
        # PostgreSQL (documented as bad practice).
        money = sqlglot_exp.DataType(this=sqlglot_exp.DataType.Type.MONEY)
        return sqlglot_exp.Cast(this=literal, to=money).sql(dialect="postgres")
    shape = numeric_column_shape(data_type, connector)
    if shape is None:
        raise RowSecurityCompileError(f"unknown numeric row-security column type {data_type!r}")
    digits = list(numeric_value.as_tuple().digits)
    exponent = numeric_value.as_tuple().exponent
    if numeric_value.is_zero():
        digits, exponent = [], 0
    while digits and digits[-1] == 0 and exponent < 0:
        digits.pop()
        exponent += 1
    fractional = max(-exponent, 0) if digits else 0
    integral = max(len(digits) + exponent, 0) if digits else 0
    if shape.kind == "integer":
        if shape.int_range is None:
            raise RowSecurityCompileError(f"row-security integer range is unknown for column type {data_type!r}")
        lower, upper = shape.int_range
        if fractional or not lower <= numeric_value <= upper:
            raise RowSecurityCompileError(
                f"numeric row-security value must be a whole number from {lower} to {upper} "
                f"for column type {data_type!r}"
            )
        whole_value = str(int(numeric_value))
        if numeric_value > (1 << 63) - 1:
            return exact_decimal_literal(whole_value).sql(dialect="postgres")
        literal = sqlglot_exp.Literal.string(whole_value)
        target = sqlglot_exp.DataType.build("BIGINT")
    elif shape.kind == "exact":
        if shape.native_range:
            if fractional > shape.scale or not bigquery_bigdecimal_value_fits(numeric_value):
                raise RowSecurityCompileError("numeric row-security value exceeds the native BIGNUMERIC range or scale")
            return exact_decimal_literal(decoded).sql(dialect="postgres")
        elif shape.precision is None or shape.scale is None:
            if source_dialect == "postgres" and data_type.strip().lower() in {"numeric", "decimal"}:
                return exact_decimal_literal(decoded).sql(dialect="postgres")
            raise RowSecurityCompileError(
                "the security column's decimal precision and scale are unknown; "
                "sync the table's columns so they are recorded"
            )
        else:
            if fractional > shape.scale or integral > shape.precision - shape.scale:
                raise RowSecurityCompileError("numeric row-security value cannot fit the declared decimal column")
            target = sqlglot_exp.DataType.build(f"DECIMAL({shape.precision},{shape.scale})")
    else:
        if shape.width is None:
            raise RowSecurityCompileError("floating row-security column width is unknown")
        target = floating_cast_type(shape.width, "postgres")
    return sqlglot_exp.Cast(this=literal, to=target).sql(dialect="postgres")


def _quote_scalar_value(value: str, data_type: str, dialect: str) -> str:
    """Validate non-numeric policy values before rendering a typed literal.

    Unsupported types refuse rather than delegating security semantics to an
    implicit source conversion. Temporal values use ISO calendar spellings.
    """
    try:
        target = sqlglot_exp.DataType.build(data_type, dialect=dialect)
        kind = target.this
        if kind in {
            sqlglot_exp.DType.TEXT, sqlglot_exp.DType.VARCHAR, sqlglot_exp.DType.CHAR,
            sqlglot_exp.DType.NVARCHAR, sqlglot_exp.DType.NCHAR, sqlglot_exp.DType.BPCHAR,
        }:
            length = target.expressions[0].name if target.expressions else None
            national = kind in {sqlglot_exp.DType.NVARCHAR, sqlglot_exp.DType.NCHAR}
            if dialect == "redshift":
                size = len(value.encode("utf-8"))
                fixed = kind in {sqlglot_exp.DType.CHAR, sqlglot_exp.DType.NCHAR, sqlglot_exp.DType.BPCHAR}
                if fixed and not value.isascii():
                    raise ValueError("fixed-width text requires single-byte characters")
                if length and length.upper() == "MAX":
                    limit = 4096 if fixed else 65535
                elif length:
                    limit = int(length)
                else:
                    limit = 1 if kind in {sqlglot_exp.DType.CHAR, sqlglot_exp.DType.NCHAR} else 256
            else:
                size = len(value.encode("utf-16-le")) // 2 if national and dialect == "tsql" else len(value)
                unbounded = length and length.upper() == "MAX" and kind in {
                    sqlglot_exp.DType.VARCHAR, sqlglot_exp.DType.NVARCHAR,
                }
                limit = int(length) if length and not unbounded else None
            if limit is not None and size > limit:
                raise ValueError("text exceeds the declared length")
            # A string literal already has text type; do not pad fixed-width keys.
            literal = (sqlglot_exp.National(this=value) if national and dialect != "redshift"
                       else sqlglot_exp.Literal.string(value))
            return literal.sql(dialect="postgres")
        if kind == sqlglot_exp.DType.DATE:
            value = date.fromisoformat(value).isoformat()
        elif kind in {
            sqlglot_exp.DType.TIMESTAMP, sqlglot_exp.DType.TIMESTAMPNTZ,
            sqlglot_exp.DType.TIMESTAMPTZ, sqlglot_exp.DType.TIMESTAMPLTZ,
            sqlglot_exp.DType.DATETIME, sqlglot_exp.DType.DATETIME2,
            sqlglot_exp.DType.TIME, sqlglot_exp.DType.TIMETZ,
        }:
            is_time = kind in {sqlglot_exp.DType.TIME, sqlglot_exp.DType.TIMETZ}
            pattern = (r"\d{2}:\d{2}:\d{2}" if is_time else
                       r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}")
            token = re.fullmatch(
                f"(?P<base>{pattern})" + r"(?:\.(?P<fraction>\d+))?(?P<zone>Z|[+-]\d{2}:\d{2})?", value,
            )
            if token is None:
                raise ValueError("expected an ISO date/time value")
            max_precision = {"tsql": 7, "snowflake": 9}.get(dialect, 6)
            if kind == sqlglot_exp.DType.DATETIME and dialect == "tsql":
                max_precision = 3
            precision = int(target.expressions[0].name) if target.expressions else max_precision
            fraction = token.group("fraction") or ""
            if not 0 <= precision <= max_precision or any(c != "0" for c in fraction[precision:]):
                raise ValueError("time precision would be lost")
            # Validate calendar, clock and offset independently of fractional
            # seconds. Python datetime cannot carry source nanoseconds.
            base, zone = token.group("base"), token.group("zone") or ""
            parsed = time.fromisoformat(base + zone) if is_time else datetime.fromisoformat(base + zone)
            if kind == sqlglot_exp.DType.DATETIME and dialect == "tsql":
                if parsed.year < 1753 or int(fraction[:3].ljust(3, "0")) % 10 not in {0, 3, 7}:
                    raise ValueError("value is not representable as DATETIME")
            aware = kind in {
                sqlglot_exp.DType.TIMETZ, sqlglot_exp.DType.TIMESTAMPTZ,
                sqlglot_exp.DType.TIMESTAMPLTZ,
            }
            if parsed.tzinfo is not None and not aware:
                raise ValueError("time zone would be lost")
            value = base.replace(" ", "T") + ("." + fraction[:precision] if fraction[:precision] else "") + zone
        elif (
            kind == sqlglot_exp.DType.BOOLEAN
            or (kind == sqlglot_exp.DType.BIT and not target.expressions and dialect == "tsql")
        ):
            value = {"true": "true", "false": "false", "1": "true", "0": "false"}[value.casefold()]
            target = sqlglot_exp.DataType.build("BOOLEAN")
        elif kind == sqlglot_exp.DType.UUID:
            value = str(UUID(value))
        else:
            raise ValueError("unsupported column type")
        if kind == sqlglot_exp.DType.TIMESTAMPLTZ:
            target.set("this", sqlglot_exp.DType.TIMESTAMPTZ)
        return sqlglot_exp.Cast(this=sqlglot_exp.Literal.string(value), to=target).sql(dialect="postgres")
    except (ValueError, KeyError, ParseError) as exc:
        raise RowSecurityCompileError(
            f"row-security value does not fit column type {data_type!r}: {exc}"
        ) from exc


def _bound_column_sql(column: str, owner: str = "") -> str:
    """The security column qualified by its owner's registered relation.

    The owner is the registered table's stored physical name, read as governed
    FROM clauses read it, so the injector finds the relation the query scans.
    """
    column_sql = quote_identifier("postgresql", column)
    if not owner:
        return column_sql
    try:
        return f"{registered_relation_sql(owner)}.{column_sql}"
    except ValueError as exc:
        raise RowSecurityCompileError("row-security owner has no usable physical name") from exc


def _compile_dsl_expression(
    expr: str, connector: str = "postgresql", *, dimension_paths: list[str] | None = None,
    column_bindings: dict[str, tuple[str, str, str | None]] | None = None,
) -> str:
    """Recursively compile a restricted DSL expression to SQL."""
    expr = expr.strip()
    m = _DSL_FN_CALL_RE.match(expr)
    if not m:
        raise RowSecurityCompileError(
            f"row-security expression must be a function call, got {expr!r}"
        )
    fn = m.group("fn").lower()
    args = _split_top_level(m.group("args"))

    if fn == "dimension_equals":
        if len(args) != 2:
            raise RowSecurityCompileError(
                "dimension_equals expects exactly 2 arguments"
            )
        path_arg = args[0].strip()
        path_lit = _STRING_LITERAL_RE.match(path_arg)
        if not path_lit:
            raise RowSecurityCompileError(
                "dimension_equals first argument must be a quoted path"
            )
        col = _path_to_column(path_lit.group(1))
        physical, owner, data_type = column_bindings.get(path_lit.group(1), column_bindings.get(col, (col, "", None))) if column_bindings is not None else (col, "", None)
        if dimension_paths is not None:
            dimension_paths.append(path_lit.group(1))
        return f'{_bound_column_sql(physical, owner)} = {_quote_value(args[1].strip(), connector, data_type, require_type=column_bindings is not None)}'

    if fn == "dimension_in":
        if len(args) < 2:
            raise RowSecurityCompileError(
                "dimension_in() expects path and at least one value"
            )
        path_arg = args[0].strip()
        path_lit = _STRING_LITERAL_RE.match(path_arg)
        if not path_lit:
            raise RowSecurityCompileError(
                "dimension_in() first argument must be a quoted path"
            )
        col = _path_to_column(path_lit.group(1))
        physical, owner, data_type = column_bindings.get(path_lit.group(1), column_bindings.get(col, (col, "", None))) if column_bindings is not None else (col, "", None)
        if dimension_paths is not None:
            dimension_paths.append(path_lit.group(1))
        values = ", ".join(_quote_value(a.strip(), connector, data_type, require_type=column_bindings is not None) for a in args[1:])
        return f'{_bound_column_sql(physical, owner)} IN ({values})'

    if fn == "in":
        if len(args) < 2:
            raise RowSecurityCompileError("in() expects path and at least one value")
        path_arg = args[0].strip()
        path_lit = _STRING_LITERAL_RE.match(path_arg)
        if not path_lit:
            raise RowSecurityCompileError("in() first argument must be a quoted path")
        col = _path_to_column(path_lit.group(1))
        physical, owner, data_type = column_bindings.get(path_lit.group(1), column_bindings.get(col, (col, "", None))) if column_bindings is not None else (col, "", None)
        if dimension_paths is not None:
            dimension_paths.append(path_lit.group(1))
        values = ", ".join(_quote_value(a.strip(), connector, data_type, require_type=column_bindings is not None) for a in args[1:])
        return f'{_bound_column_sql(physical, owner)} IN ({values})'

    if fn == "and":
        if not args:
            raise RowSecurityCompileError("and() requires at least one argument")
        compiled = [_compile_dsl_expression(a, connector, dimension_paths=dimension_paths, column_bindings=column_bindings) for a in args]
        return "(" + " AND ".join(compiled) + ")"

    if fn == "or":
        if not args:
            raise RowSecurityCompileError("or() requires at least one argument")
        compiled = [_compile_dsl_expression(a, connector, dimension_paths=dimension_paths, column_bindings=column_bindings) for a in args]
        return "(" + " OR ".join(compiled) + ")"

    if fn == "not":
        if len(args) != 1:
            raise RowSecurityCompileError("not() requires exactly one argument")
        return "(NOT " + _compile_dsl_expression(args[0], connector, dimension_paths=dimension_paths, column_bindings=column_bindings) + ")"

    raise RowSecurityCompileError(f"unknown row-security function: {fn!r}")


def compile_role_predicate(
    expression: str, dimension_path: str, connector: str = "postgresql", *,
    column_bindings: dict[str, tuple[str, str, str | None]] | None = None,
) -> str:
    """Compile a predicate and require every reference to bind to its declared dimension."""
    paths: list[str] = []
    sql = _compile_dsl_expression(
        expression, connector, dimension_paths=paths, column_bindings=column_bindings,
    )
    expected_column = _path_to_column(dimension_path)
    for path in paths:
        column = _path_to_column(path)
        if column != expected_column:
            raise RowSecurityDimensionError(
                f"Predicate references column {column!r} (from path {path!r}) but the rule's "
                f"dimension_path resolves to {expected_column!r}. The predicate must filter "
                "on the declared protected dimension."
            )
    return sql


# ---------------------------------------------------------------------------
# user_mapping compilation
# ---------------------------------------------------------------------------


async def _load_mapping_table(
    db: AsyncSession, mapping_table_id: Any, model_id: Any
) -> ModelTable:
    table = await load_scoped_record(
        db, ModelTable, mapping_table_id, model_id=model_id
    )
    if table is None:
        raise RowSecurityCompileError(
            f"row-security mapping table {mapping_table_id!r} not found"
        )
    return table


async def _compile_user_mapping(
    rule: RowSecurityRule, principal: Principal, db: AsyncSession,
    *, model_id: Any,
    dimension_column: str | None = None,
    dimension_owner: str = "",
) -> tuple[str, str | None]:
    """Return (sql_fragment, source_id) for a user_mapping rule.

    Bug-7039: the source_id of the mapping table is returned so the
    router can validate it matches the fact query's execution source.
    """
    table = await _load_mapping_table(db, rule.mapping_table_id, model_id)
    dim_col = dimension_column or _path_to_column(rule.dimension_path)
    value_col = quote_identifier("postgresql", rule.mapping_value_column or "")
    user_col = quote_identifier("postgresql", rule.mapping_user_column or "")
    try:
        phys = registered_relation_sql(table.physical_name or "")
    except ValueError as exc:
        raise RowSecurityCompileError(
            f"row-security mapping table {rule.mapping_table_id!r} has no usable physical name"
        ) from exc
    user_literal = sqlglot_exp.Literal.string(principal.user_identity).sql(dialect="postgres")
    # Bug-10468: qualify the mapping columns with the subquery's own alias. An
    # unqualified column the mapping table lacks (a misconfigured rule) would
    # resolve to the OUTER row and correlate the subquery, weakening the rule;
    # qualified, it fails as an unknown column instead.
    alias = quote_identifier("postgresql", "tsl_rls_map")
    frag = (
        f'{_bound_column_sql(dim_col, dimension_owner)} IN (SELECT {alias}.{value_col} '
        f"FROM {phys} {alias} WHERE {alias}.{user_col} = {user_literal})"
    )
    # Bug-7039: capture the mapping table's source_id for cross-source validation.
    source_id = str(getattr(table, "source_id", "") or "") or None
    return frag, source_id


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


async def compile_row_security(
    model_id: Any,
    principal: Principal,
    db: AsyncSession,
    connector: str = "postgresql",
    *, model_scope: dict[str, Any] | None = None,
) -> CompiledPredicate | None:
    """Return a compiled predicate for every active rule matching the principal.

    Return ``None`` only when neither a matching rule nor audience coverage
    requires a predicate.
    """
    rules = await _load_rules_for_model(db, model_id)
    matching: list[RowSecurityRule] = []
    grant_keys: dict[Any, tuple[str, str | None, frozenset[str]]] = {}
    for rule in rules:
        if rule.rule_type == "role_predicate":
            if "*" not in (rule.applies_to_roles or ()):
                key = _matched_grant_key(rule, principal)
                if key is None:
                    continue
                grant_keys[rule.id] = key
        elif rule.rule_type != "user_mapping" or not principal.user_identity:
            continue
        matching.append(rule)
    scoped_owners: list[SecurityColumnOwner] = []
    scoped_column_ids: list[tuple[str, str]] = []
    physical_columns: dict[str, tuple[str, str, str | None]] = {}
    role_rules = [rule for rule in rules if rule.rule_type == "role_predicate"]
    if model_scope is not None:
        scoped = []
        scoped_role_rules = []
        matching_ids = {rule.id for rule in matching}
        groups = model_scope["groups"]
        group = groups.get(model_scope["group_id"])
        if group is None:
            raise RowSecurityCompileError("row-security model has no declared fact-group scope")
        for rule in rules:
            is_role_predicate = rule.rule_type == "role_predicate"
            matches = rule.id in matching_ids
            if not matches and (not is_role_predicate or principal.unmatched_role_coverage_exempt):
                continue
            column = _path_to_column(rule.dimension_path)
            if is_role_predicate and matches:
                compile_role_predicate(rule.predicate_expression or "", rule.dimension_path, connector)
            binding = model_scope["dimensions"].get(column)
            if not binding or not binding["families"] or not binding["owners"]:
                raise RowSecurityCompileError("row-security dimension has no binding in the deployed model")
            families = binding["families"]
            if not any(families.issubset(tables) for tables in groups.values()):
                raise RowSecurityCompileError("row-security dimension cannot bind within a declared fact group")
            if families.issubset(group):
                physical = binding.get("column_name")
                if not isinstance(physical, str) or not physical:
                    raise RowSecurityCompileError("row-security dimension has no pinned physical column")
                owners = binding["owners"]
                if len(owners) != 1 or owners[0][0] != physical or not owners[0][1]:
                    raise RowSecurityCompileError("row-security dimension has no unique pinned owner")
                # An unmatched named grant still governs the selected group.
                if is_role_predicate:
                    scoped_role_rules.append(rule)
                if not matches:
                    continue
                owner = owners[0][1]
                physical_columns[str(rule.id)] = (physical, owner, binding.get("data_type"))
                scoped.append(rule)
                if binding.get("column_id") is not None:
                    scoped_column_ids.append((column, str(binding["column_id"])))
                # Join planning groups these hints by bound dimension identity,
                # never by physical spelling shared by different source owners.
                owner_table_id = binding.get("owner_table_id")
                scoped_owners.append(
                    (column, owner, str(owner_table_id))
                    if owner_table_id is not None else (column, owner)
                )
            elif families.intersection(group):
                raise RowSecurityCompileError("row-security dimension cannot bind within the restricted fact group")
        matching = scoped
        role_rules = scoped_role_rules

    # Wildcards and mappings cannot satisfy coverage when the selected scope
    # has named grants. Rules from outside that scope neither grant nor deny.
    has_named_grants = any("*" not in (rule.applies_to_roles or ()) for rule in role_rules)
    if (
        has_named_grants
        and not any(rule.id in grant_keys for rule in matching)
        and not principal.unmatched_role_coverage_exempt
    ):
        return _deny_all_predicate()
    if not matching:
        return None

    column_types: dict[str, str] = {}
    path_bindings: dict[str, tuple[str, str, str | None]] = {}
    dim_cols = list(dict.fromkeys(_path_to_column(rule.dimension_path) for rule in matching))
    owners = (
        tuple(dict.fromkeys(scoped_owners)) if model_scope is not None
        else await _load_security_column_owners(
            db, model_id, dim_cols, dim_paths=[rule.dimension_path for rule in matching],
            data_types=column_types,
            column_bindings=path_bindings,
        )
    )
    if model_scope is None:
        for rule in matching:
            if rule.dimension_path in path_bindings:
                physical_columns[str(rule.id)] = path_bindings[rule.dimension_path]

    # F-007-03 (OR-of-role entitlements) + Fable B2-1 (wildcard baseline).
    # role_predicate rules split into two kinds:
    #   * WILDCARD ("*") rules — a UNIVERSAL restriction every principal must
    #     satisfy (Bug-883 "everyone is limited to X"). These AND as mandatory
    #     baseline conjuncts; they are NOT alternatives and must NEVER be OR'd
    #     with named grants (OR'ing let a named-role caller bypass the universal
    #     floor — a fail-open widening).
    #   * NAMED grants — AND within the same source, claim name and matched
    #     values, OR across independent grants.
    # user_mapping fragments are independent identity restrictions and AND too.
    # Effective predicate:
    #   AND( each wildcard, OR(named grant groups), each mapping )
    wildcard_fragments: list[str] = []
    role_groups: dict[tuple[str, str | None, frozenset[str]], list[str]] = {}
    mapping_fragments: list[str] = []
    active_ids: list[str] = []
    dimension_bindings: list[tuple[str, str, str]] = []
    applied: list[dict] = []
    mapping_source_ids: list[str] = []

    table_ids = {item[0]: item[2] for item in owners if len(item) == 3}
    for rule in matching:
        semantic_column = _path_to_column(rule.dimension_path)
        physical_column, owner, data_type = physical_columns.get(
            str(rule.id), (semantic_column, "", column_types.get(semantic_column)),
        )
        if rule.rule_type == "role_predicate":
            frag = compile_role_predicate(
                rule.predicate_expression or "", rule.dimension_path, connector,
                column_bindings={semantic_column: (physical_column, owner, data_type)},
            )
            key = grant_keys.get(rule.id)
            if key is None:
                # Universal baseline — mandatory AND, never an OR alternative.
                wildcard_fragments.append(frag)
            else:
                role_groups.setdefault(key, []).append(frag)
        elif rule.rule_type == "user_mapping":
            frag, mapping_src = await _compile_user_mapping(
                rule, principal, db, model_id=model_id,
                dimension_column=physical_column, dimension_owner=owner,
            )
            if mapping_src:
                mapping_source_ids.append(mapping_src)
            mapping_fragments.append(frag)
        else:
            raise RowSecurityCompileError(
                f"unknown rule_type on rule {rule.id}: {rule.rule_type!r}"
            )
        active_ids.append(str(rule.id))
        dimension_bindings.append((semantic_column, physical_column, owner))
        # ``uses_mapping_source``: the rule reads a source mapping table, so no
        # aggregate can carry it (the router refuses aggregates for it); the
        # optimizer reads this recorded fact instead of restating that rule.
        applied.append({
            "rule_id": str(rule.id), "rule_name": rule.name, "predicate_sql": frag,
            "uses_mapping_source": rule.rule_type == "user_mapping",
            "dimension_path": rule.dimension_path,
            "security_table_id": table_ids.get(semantic_column),
            "security_column": physical_column,
        })

    # Build each NAMED role-grant group (AND within), then OR the grants.
    grant_clauses: list[str] = []
    for frags in role_groups.values():
        if len(frags) > 1:
            grant_clauses.append("(" + " AND ".join(frags) + ")")
        else:
            grant_clauses.append(frags[0])

    conjuncts: list[str] = []
    # Wildcard baselines are mandatory conjuncts (Fable B2-1).
    conjuncts.extend(wildcard_fragments)
    if grant_clauses:
        if len(grant_clauses) > 1:
            conjuncts.append("(" + " OR ".join(grant_clauses) + ")")
        else:
            conjuncts.append(grant_clauses[0])
    conjuncts.extend(mapping_fragments)

    if conjuncts:
        sql_expression = " AND ".join(conjuncts) if len(conjuncts) > 1 else conjuncts[0]
    else:  # pragma: no cover - matching is non-empty, so at least one conjunct
        sql_expression = _DENY_ALL_PREDICATE

    source_dialect = _resolve_sqlglot_dialect(connector)
    source_types: dict[tuple[str, str], str] = {}
    for rule in matching:
        physical, owner, data_type = physical_columns.get(
            str(rule.id), (_path_to_column(rule.dimension_path), "", column_types.get(_path_to_column(rule.dimension_path))),
        )
        if data_type:
            bound, _ = _parse_predicate(_bound_column_sql(physical, owner), "postgres")
            identity = _cast_column_identity(bound.this)
            if identity is None:
                raise RowSecurityCompileError("row-security column did not parse as a column reference")
            if identity in source_types and source_types[identity] != data_type:
                raise RowSecurityCompileError("conflicting row-security column types")
            source_types[identity] = data_type
    where, _cols = _parse_predicate(sql_expression, "postgres")
    targets: list[str | None] = []
    widths: list[int | None] = []
    native_types: list[str | None] = []
    numeric_casts = {id(cast) for cast in _numeric_casts(where.this)}
    for cast in where.find_all(sqlglot_exp.Cast):
        parent = cast.parent
        column = parent.this if isinstance(parent, sqlglot_exp.In) else (
            parent.left if isinstance(parent, sqlglot_exp.EQ) else None
        )
        data_type = source_types.get(_cast_column_identity(column))
        native_type = None
        if id(cast) in numeric_casts:
            shape = numeric_column_shape(data_type, connector)
            if shape is None:
                raise RowSecurityCompileError("row-security numeric cast has no bound column type")
            targets.append(
                f"DECIMAL({shape.precision},{shape.scale})"
                if shape.kind == "exact" and shape.precision is not None and shape.scale is not None
                else None
            )
            widths.append(shape.width if shape.kind == "float" else None)
            if shape.native_range:
                native_type = data_type
        elif cast.to.is_type(sqlglot_exp.DType.TIMESTAMP, sqlglot_exp.DType.TIMESTAMPTZ) and data_type:
            native_kind = sqlglot_exp.DataType.build(data_type, dialect=source_dialect).this
            if native_kind in {sqlglot_exp.DType.DATETIME, sqlglot_exp.DType.TIMESTAMPNTZ,
                               sqlglot_exp.DType.TIMESTAMPLTZ}:
                native_type = data_type
        native_types.append(native_type)

    dim_cols = list(dict.fromkeys(physical for _, physical, _ in dimension_bindings))
    return CompiledPredicate(
        sql_expression=sql_expression,
        active_rule_ids=tuple(active_ids),
        security_dimension_columns=tuple(dict.fromkeys(dim_cols)),
        applied_rules=tuple(applied),
        mapping_source_ids=tuple(dict.fromkeys(mapping_source_ids)),
        security_column_owners=owners,
        security_dimension_bindings=tuple(dict.fromkeys(dimension_bindings)),
        security_dimension_column_ids=tuple(dict.fromkeys(scoped_column_ids)),
        numeric_cast_targets=tuple(targets),
        floating_cast_widths=tuple(widths),
        source_dialect=source_dialect,
        native_cast_types=tuple(native_types) if any(native_types) else (),
    )


def _numeric_casts(node: Any) -> list[Any]:
    """Numeric literal casts in predicate order; Boolean BIT carries no numeric shape."""
    return [
        cast for cast in node.find_all(sqlglot_exp.Cast)
        if cast.to.this in sqlglot_exp.DataType.NUMERIC_TYPES - {sqlglot_exp.DType.BIT}
    ]


def _cast_column_identity(column: Any) -> tuple[str, str] | None:
    """Owner and column name of a parsed predicate column, quoting removed."""
    if not isinstance(column, sqlglot_exp.Column):
        return None
    owner = ".".join(part.name for part in column.parts[:-1]) if column.db or column.catalog else column.table
    return (owner, column.name)


def _physical_table_token(phys: str) -> str:
    """Keep the metadata's complete physical qualification for owner binding."""
    return str(phys).strip()


async def _load_security_column_owners(
    db: AsyncSession, model_id: Any, dim_cols: list[str],
    dim_paths: list[str] | None = None,
    data_types: dict[str, str] | None = None,
    column_bindings: dict[str, tuple[str, str, str | None]] | None = None,
) -> tuple[SecurityColumnOwner, ...]:
    """Bind each rule's declared dimension to its source column and table by ID.

    Callers without a fact-group scope bind as scoped compilation does: the
    dimension the rule's path names, then its source column and owning table
    through their foreign keys. A physical column name never selects an
    owner; a same-named column of another table is a different column
    (constitution 1.6a). Each owner is keyed by its dimension so join
    planning never treats two dimensions as candidates for one another, and
    every bound reference is qualified with its owner. A dimension with no
    source column, or a lookup that fails, refuses the policy.
    """
    if not dim_cols:
        return ()
    from shared.db.models import Dimension, ModelColumn, ModelTable

    try:
        rows = (await db.execute(
            sa_select(
                ModelColumn.column_name,
                ModelTable.physical_name,
                Dimension.name,
                ModelTable.id,
                ModelColumn.data_type,
            )
            .select_from(Dimension)
            .join(ModelColumn, ModelColumn.id == Dimension.source_column_id)
            .join(ModelTable, ModelTable.id == ModelColumn.model_table_id)
            .where(
                Dimension.model_id == model_id,
                ModelTable.model_id == model_id,
                Dimension.name.in_(dim_cols),
            )
        )).all()
    except Exception as exc:
        raise RowSecurityCompileError("row-security dimensions could not be resolved") from exc
    by_dimension: dict[str, list[tuple[str, str, str, str | None]]] = {}
    for column_name, physical_name, dimension_name, table_id, data_type in rows:
        token = _physical_table_token(physical_name or "")
        if column_name and token:
            by_dimension.setdefault(str(dimension_name), []).append(
                (str(column_name), token, str(table_id), data_type),
            )
    owners: list[SecurityColumnOwner] = []
    for dimension in dict.fromkeys(dim_cols):
        bound = by_dimension.get(dimension, [])
        if len(bound) != 1:
            raise RowSecurityCompileError("row-security dimension has no source column in this model")
        physical, owner, table_id, data_type = bound[0]
        owners.append((dimension, owner, table_id))
        if data_types is not None and data_type:
            data_types[dimension] = data_type
        if column_bindings is not None:
            for path in dim_paths or []:
                if _path_to_column(path) == dimension:
                    column_bindings[path] = (physical, owner, data_type)
    return tuple(owners)


def _deny_all_predicate() -> CompiledPredicate:
    """A CompiledPredicate that admits no row (F-007-01 fail-closed coverage).

    ``active_rule_ids`` carries the sentinel ``"__deny_all__"`` so
    :func:`has_active_rules` reports the policy active (the router must take the
    RLS path and inject the predicate), while ``security_dimension_columns`` is
    empty because ``0 = 1`` references no column and can be injected into any
    scanned SELECT. An aggregate/pocket is never RLS-safe for this predicate
    (``_aggregate_is_rls_safe`` fails closed on empty security columns), so a
    denied principal always routes to source with the deny-all filter.
    """
    return CompiledPredicate(
        sql_expression=_DENY_ALL_PREDICATE,
        active_rule_ids=(ROW_SECURITY_DENY_ALL_RULE_ID,),
        security_dimension_columns=(),
        applied_rules=(
            {
                "rule_id": ROW_SECURITY_DENY_ALL_RULE_ID,
                "rule_name": "row-security coverage deny-all",
                "predicate_sql": _DENY_ALL_PREDICATE,
                "uses_mapping_source": False,
            },
        ),
        mapping_source_ids=(),
    )


def has_active_rules(
    compiled: CompiledPredicate | None,
) -> bool:
    """True iff the principal has at least one matching rule.

    The router uses this to choose the ROUTE-SELECTION path
    (``_route_with_row_security``), NOT to bypass acceleration. Bug-7033 /
    Bug-8018: an active rule does not disable the aggregate and pocket
    matchers — each candidate must instead prove it can carry the same
    compiled predicate (``router._aggregate_is_rls_safe`` needs every security
    column in the aggregate's grain; ``router._pocket_is_rls_safe`` needs a
    row-preserving ``SELECT *`` whose ``row_manifest`` records every security
    column, matched case-sensitively), and anything unproven routes to source
    with the predicate injected there. Enforcement itself is per-scan WHERE
    injection (F-007-01), never an outer subquery wrap.
    """
    return compiled is not None and bool(compiled.active_rule_ids)
