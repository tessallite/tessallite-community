"""Parameter resolution for model-level user-defined parameters.

Resolution order (highest precedence first):
  1. Persona default filter (persona ``default_filters`` keyed by ``@name``)
  2. JDBC session variable (``SET app.<param_name> = <value>``)
  3. Model default value (from ``model_parameters.default_value``)

Unresolved required parameter (no default, no session var) raises ValueError.

Multi-value wire encoding (Bug-8068). Every JDBC session variable arrives as a
single string over a ``dict[str, str]`` wire, so the string IS the multi-value
format. Two forms are accepted and resolve identically:

  * JSON array (lossless, preferred) -- ``SET app.city = '["New York, NY","Paris"]'``
  * legacy comma list -- ``SET app.region = 'EMEA,APAC'``

Only the JSON form can carry a member containing a comma; the comma form is kept
unchanged for every value that does not need it. Members must be strings or
numbers and are normalised to strings, matching the element type
``enforce_allowed_values`` validates against.

Substitution is **AST-level placeholder binding, not text replacement**. The
SQL is run through sqlglot's dialect tokenizer, which classifies each lexeme:
a genuine ``@name`` placeholder is emitted as a ``PARAMETER`` token followed
by its name ``VAR`` token, whereas a ``@name`` lexeme that sits *inside a
string literal* (e.g. ``'a@segment.com'``) or an identifier is wholly
contained in a single ``STRING`` / identifier token and is **never** emitted
as a ``PARAMETER`` placeholder. Binding therefore touches only the real
placeholder spans the lexer recognises, and can never corrupt a ``@name``
that appears inside an author's string literal (Bug-1105 / F-029-05).

Each bound placeholder is replaced by the generator output of a sqlglot
*typed literal* node (``exp.Literal`` / ``exp.Boolean``), so a value can never
break out of its literal or alter the query structure: a string containing
quotes or semicolons is doubled and contained by sqlglot, never spliced raw
into the SQL text (F-029-01). The tokenizer approach is used rather than a
full ``parse_one`` because the documented author forms ``IN (@p)`` and
``BETWEEN @p`` (which expand a single placeholder into several literals) do
not parse as a complete statement while the placeholder is still present —
the lexer recognises the placeholder span regardless of overall parseability.
"""
from __future__ import annotations

import re
from decimal import Decimal
from typing import Any

from sqlglot import exp
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import ModelParameter
from shared.semantic.parameter_placeholders import placeholder_spans as placeholder_spans
from shared.semantic.parameter_values import (
    ParameterError as ParameterError,
    coerce_parameter_value as _coerce,
    enforce_allowed_values,
)

# A declared parameter name must be ``@`` followed by a leading
# letter/underscore and then word characters (enforced at create time in
# model-service ``parameters.py`` via ``_PARAM_NAME_RE``). The sqlglot lexer
# only emits a ``PARAMETER`` token for an ``@`` immediately followed by such a
# name token, so binding here addresses exactly those spans and any
# out-of-shape ``@token`` is simply never bound.


def colliding_sigil_bare_names(canonical_names: list[str]) -> set[str]:
    """Bare names that appear both with and without a leading ``@``.

    Bug-9493: ``.lstrip("@")`` collapses ``@Region`` and ``Region`` into one
    catalogue identity. Callers use this set to keep session-variable keys
    unambiguous while preserving the modern ``@Name`` → ``app.name`` contract.
    """
    with_sigil: set[str] = set()
    without: set[str] = set()
    for name in canonical_names:
        bare = name.lstrip("@").lower()
        if not bare:
            continue
        if name.startswith("@"):
            with_sigil.add(bare)
        else:
            without.add(bare)
    return with_sigil & without


def parameter_session_var_key(
    canonical_name: str,
    *,
    colliding_bare: set[str] | None = None,
) -> str:
    """Exact JDBC session-variable key for a deployed parameter.

    Modern create-time names always carry ``@`` and publish ``app.<bare>``.
    When a legacy bare name collides with a sigil form of the same bare token,
    the catalogue still publishes a distinct key for the legacy row
    (``app.legacy.<bare>``) so identities remain auditable — but both colliding
    rows must be marked ``sql_usable=false`` (R2-PCR-002). Supported SQL can
    only address ``@Name`` placeholders; a usable legacy override would be a
    silent no-op.
    """
    bare = canonical_name.lstrip("@")
    if (
        colliding_bare
        and bare.lower() in colliding_bare
        and not canonical_name.startswith("@")
    ):
        return f"app.legacy.{bare}".lower()
    return f"app.{bare}".lower()


async def resolve_parameters(
    model_id: str,
    session_vars: dict[str, str],
    persona_filters: dict[str, Any],
    db: AsyncSession,
    referenced_names: set[str] | None = None,
    deployed_params: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Resolve parameters for a model query.

    Returns a dict mapping parameter name (with @) to its resolved value,
    coerced to the declared type.

    ``referenced_names`` (Bug-6410): when provided, only parameters whose
    ``@name`` actually appears as a placeholder in the query are resolved and
    required-checked.

    ``deployed_params`` (F-029-01 / Bug-6422): when provided, these snapshot-
    backed parameter definitions supersede the live ``ModelParameter`` ORM
    query. This pins parameter defaults to the deployed model version so a
    draft default change cannot silently alter production query results before
    redeployment. Each element is a dict with at least ``name``, ``param_type``,
    ``default_value``, and ``allowed_values`` keys (matching the snapshot's
    ``model_parameters`` serialisation). Callers pass this when the model has a
    deployed version; for undeployed models, leave None to read live ORM.
    """
    if deployed_params is not None:
        # F-029-01: use the deployed snapshot's parameter definitions.
        import types as _types
        params = [
            _types.SimpleNamespace(
                name=p.get("name", ""),
                param_type=p.get("param_type", "string"),
                default_value=p.get("default_value"),
                allowed_values=p.get("allowed_values"),
            )
            for p in deployed_params
        ]
    else:
        result = await db.execute(
            select(ModelParameter).where(ModelParameter.model_id == model_id)
        )
        params = result.scalars().all()

    # Session-variable names are case-insensitive: the JDBC gateway folds
    # ``SET app.<name>`` to lower-case (Postgres GUC semantics), while model
    # parameter names may carry mixed case (``@RegionCode`` — ``_PARAM_NAME_RE``
    # in model-service allows ``[A-Za-z_]``). Matching the ``app.<bare_name>``
    # lookup with the parameter's exact case therefore never hit a folded
    # session variable, so any mixed-case parameter silently fell back to its
    # default and could never be set over JDBC (Bug-6411). Match
    # case-insensitively against a lower-cased view of the session variables.
    session_lower = {k.lower(): v for k, v in session_vars.items()}

    # Bug-7663: referenced_names from the query's placeholder spans preserve
    # the author's exact case (e.g. ``@regioncode``), while declared parameter
    # names may use different casing (e.g. ``@RegionCode``). Match
    # case-insensitively, consistent with the session-variable channel
    # (Bug-6411). Build a lower-cased lookup so both sides compare uniformly.
    referenced_lower: set[str] | None = None
    if referenced_names is not None:
        referenced_lower = {n.lower() for n in referenced_names}

    # Bug-7663: persona_filters may also carry case-variant keys from the
    # persona definition. Build a case-insensitive lookup.
    persona_lower = {k.lower(): v for k, v in persona_filters.items()}

    colliding_bare = colliding_sigil_bare_names([str(p.name or "") for p in params])

    resolved: dict[str, Any] = {}
    for p in params:
        name = p.name
        # Bug-6410: skip parameters the query never references so an unused
        # required parameter cannot fail an otherwise-valid query.
        # Bug-7663: comparison is now case-insensitive.
        if referenced_lower is not None and name.lower() not in referenced_lower:
            continue
        session_key = parameter_session_var_key(
            str(name or ""), colliding_bare=colliding_bare,
        )

        if name.lower() in persona_lower:
            value = _coerce(p.param_type, persona_lower[name.lower()], name)
        elif session_key in session_lower:
            value = _coerce(p.param_type, session_lower[session_key], name)
        elif p.default_value is not None:
            value = _coerce(p.param_type, p.default_value, name)
        else:
            raise ParameterError(
                f"Required parameter '{name}' has no default value, "
                f"session variable, or persona filter"
            )

        enforce_allowed_values(p.param_type, value, p.allowed_values, name)
        resolved[name] = value

    return resolved


# ---------------------------------------------------------------------------
# AST-level placeholder binding (sqlglot generator-escaped typed literals)
# ---------------------------------------------------------------------------
#
# Binding renders each resolved value through a sqlglot literal node's
# generator (``.sql(dialect=...)``). Whatever the value contains, the only
# text spliced into the SQL is the generator's output for a *typed literal*:
# a string literal is single-quote-escaped and self-contained, a number is
# a bare numeric literal, a boolean is TRUE/FALSE. The raw value is never
# concatenated into the SQL text — it is always wrapped in a typed literal
# node first, so it cannot break out of its literal or alter query
# structure (F-029-01). Splicing happens only at placeholder spans the
# sqlglot lexer recognises, so a ``@name`` inside a string literal is never
# touched (Bug-1105 / F-029-05). The downstream parser then re-parses the
# fully-literal SQL and transpilation handles the final dialect form.

# ``@`` still gates the fast-path search in ``apply_parameters``: a query with
# no ``@`` anywhere references no placeholder, so there is nothing to bind.
_AT_RE = re.compile(r"@")


def _render_scalar(value: Any, dialect: str) -> str:
    """Render a single scalar value as a typed, generator-escaped literal."""
    if isinstance(value, bool):
        return exp.true().sql(dialect=dialect) if value else exp.false().sql(dialect=dialect)
    if isinstance(value, Decimal):
        # Plain positional digits: sqlglot's own negative-number path would
        # respell a small decimal in scientific notation. ``copy_abs`` keeps
        # every digit; ``abs()`` rounds to the decimal context's precision.
        literal = exp.Literal(this=format(value.copy_abs(), "f"), is_string=False)
        node = exp.Neg(this=literal) if value.is_signed() else literal
        return node.sql(dialect=dialect)
    if isinstance(value, (int, float)):
        return exp.Literal.number(value).sql(dialect=dialect)
    return exp.Literal.string(str(value)).sql(dialect=dialect)


def _render(value: Any, dialect: str) -> str:
    """Render a resolved value to safe literal SQL text for its type.

    - scalar (string/number/boolean): a single typed literal.
    - multi_value (list): comma-joined typed literals, for use inside an
      author-supplied ``IN (@p)`` — no extra parentheses are emitted.
    - date_range (dict): ``<from> AND <to>``, for use inside an author-
      supplied ``BETWEEN @p``.
    """
    if isinstance(value, list):
        if not value:
            # Bug-7665: joining an empty list emits ``IN ()``. _coerce already
            # rejects an empty multi_value, so this is the second boundary — it
            # catches a list that reached the renderer without passing through
            # coercion (a caller building ``resolved`` directly).
            raise ParameterError(
                "A multi-value parameter resolved to an empty list; there is no "
                "valid SQL for a filter on no values. Supply at least one value."
            )
        return ", ".join(_render_scalar(v, dialect) for v in value)
    if isinstance(value, dict) and "from" in value and "to" in value:
        lo = exp.Literal.string(str(value["from"])).sql(dialect=dialect)
        hi = exp.Literal.string(str(value["to"])).sql(dialect=dialect)
        return f"{lo} AND {hi}"
    return _render_scalar(value, dialect)


def substitute_parameters(
    sql: str,
    resolved: dict[str, Any],
    dialect: str = "postgres",
    *,
    declared_names: set[str] | None = None,
) -> str:
    """Bind ``@param`` placeholders in ``sql`` to typed, generator-escaped
    literals and return the rewritten SQL.

    AST-level binding: the SQL is lexed with sqlglot's dialect tokenizer and
    only spans the lexer classifies as genuine ``@name`` placeholders are
    replaced. A ``@name`` inside a string literal or identifier is never a
    placeholder span, so it is left intact (Bug-1105 / F-029-05). Every bound
    value is rendered through a sqlglot literal node, so a value containing
    quotes or semicolons binds as one literal and cannot change the query's
    structure.

    Bug-7663: placeholder-to-resolved-parameter matching is now
    case-insensitive, consistent with the session-variable channel
    (Bug-6411). When ``declared_names`` is provided, any placeholder that
    does not match a declared parameter (case-insensitively) raises a clear
    ``ParameterError`` instead of silently surviving into the parser.
    """
    if not resolved:
        return sql

    spans = placeholder_spans(sql, dialect)
    if not spans:
        return sql

    # Bug-7663: build a case-insensitive lookup from resolved parameters.
    resolved_lower = {k.lower(): v for k, v in resolved.items()}

    # Bug-7663: when declared_names is supplied, build a case-insensitive set
    # to detect unknown placeholders that match no declared parameter.
    declared_lower: set[str] | None = None
    if declared_names is not None:
        declared_lower = {n.lower() for n in declared_names}

    # Bug-7663: detect unknown placeholders — those that match no declared
    # parameter. These would silently survive into the parser and produce
    # cryptic syntax errors rather than a clear parameter error.
    if declared_lower is not None:
        unknown = [
            name for _, _, name in spans
            if name.lower() not in declared_lower
        ]
        if unknown:
            raise ParameterError(
                f"Unknown parameter placeholder(s) {sorted(set(unknown))} in query; "
                f"declared parameters are {sorted(declared_names or set())}"
            )

    # Rewrite right-to-left so earlier byte offsets stay valid as we splice.
    out = sql
    for start, end, name in sorted(spans, key=lambda s: s[0], reverse=True):
        lower_name = name.lower()
        if lower_name not in resolved_lower:
            continue
        out = out[:start] + _render(resolved_lower[lower_name], dialect) + out[end:]
    return out


async def apply_parameters(
    *,
    model_id: str,
    sql: str,
    session_vars: dict[str, str] | None,
    persona_filters: dict[str, Any] | None,
    db: AsyncSession,
    dialect: str = "postgres",
    extra_declared_names: set[str] | None = None,
    deployed_params: list[dict[str, Any]] | None = None,
    resolved_out: dict[str, Any] | None = None,
) -> str:
    """Resolve and bind all model parameters into ``sql``.

    Single entry point for the query pipeline. Short-circuits when the
    model declares no parameters (the common case) so non-parameterised
    queries pay no cost. Resolution follows the documented precedence
    (persona default > JDBC session var > model default); binding is
    AST-level (lexer-recognised placeholder spans only).

    ``extra_declared_names``: names that are valid ``@``-prefixed
    placeholders consumed by another resolver (e.g. named lists). These
    names are added to the ``declared_names`` set so
    ``substitute_parameters`` does not reject them as unknown, but they
    are not resolved as parameters.

    ``deployed_params`` (F-029-01 / Bug-6422): when provided, these
    snapshot-backed parameter definitions supersede the live ORM query.
    Pins parameter defaults to the deployed version so draft edits cannot
    alter production results before redeployment.

    Returns the parameter-bound SQL. Raises ``ParameterError`` (a
    ``ValueError``) on an unresolved required parameter, a type-coercion
    failure, or an unparseable query — the route layer maps it to 400.
    """
    # Fast path: a query with no ``@`` anywhere references no placeholder,
    # so there is nothing to resolve or bind. Skip the DB probe entirely —
    # the overwhelmingly common case for non-parameterised queries pays zero
    # cost and touches the database not at all.
    if not _AT_RE.search(sql):
        return sql

    # Bug-7663 / F-029-01: load all declared parameter names. When deployed
    # params are provided (pinned to the deployed snapshot), use those instead
    # of querying the live ORM — so draft parameter additions/renames/deletions
    # do not affect production queries before redeployment.
    if deployed_params is not None:
        import types as _types
        all_params = [
            _types.SimpleNamespace(
                name=p.get("name", ""),
                param_type=p.get("param_type", "string"),
                default_value=p.get("default_value"),
                allowed_values=p.get("allowed_values"),
            )
            for p in deployed_params
        ]
    else:
        all_params_result = await db.execute(
            select(ModelParameter).where(ModelParameter.model_id == model_id)
        )
        all_params = all_params_result.scalars().all()
    if not all_params:
        return sql

    # Bug-5313: check for REAL placeholder spans before resolving.
    spans = placeholder_spans(sql, dialect)
    if not spans:
        return sql

    # Bug-6410: enforce/resolve only the parameters this query actually
    # references (the recognised placeholder spans).
    referenced_names = {name for _, _, name in spans}
    resolved = await resolve_parameters(
        model_id=model_id,
        session_vars=session_vars or {},
        persona_filters=persona_filters or {},
        db=db,
        referenced_names=referenced_names,
        deployed_params=deployed_params,
    )
    if resolved_out is not None:
        resolved_out.clear()
        resolved_out.update(resolved)
    # Bug-7663: pass all declared parameter names so substitute_parameters
    # can detect unknown placeholders and raise a clear ParameterError.
    # Named list names (extra_declared_names) are included so they are not
    # rejected as unknown — they will be consumed by the named list resolver.
    declared_names = {p.name for p in all_params}
    if extra_declared_names:
        declared_names |= extra_declared_names
    return substitute_parameters(
        sql, resolved, dialect=dialect, declared_names=declared_names,
    )
