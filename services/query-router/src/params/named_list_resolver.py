"""Named list resolution for the SQL query path.

Tessallite Named Lists are modeler-authored, governed sets of dimension member
values (string or numeric) that expand at query time into literal IN-clause
values in the SQL. They are the SQL-path counterpart to MDX named sets (which
remain XMLA-only).

Resolution runs **pre-parse, alongside model parameters** in ``routes.py``,
using the same sqlglot lexer-span recognition and typed-literal rendering
machinery as ``resolver.py``. After expansion, the parser, binder, security
layer, and matchers see ordinary ``WHERE col IN ('a', 'b')`` — indistinguishable
from hand-typed literals.

Key invariants:
  - Only ``list_type == "sql_fixed"`` lists are resolved on this path.
  - Members render through sqlglot typed literal nodes (``exp.Literal.string``
    / ``.number``), never raw text splice (F-029-01 guarantee).
  - Usage-shape whitelist: a named list placeholder is valid only in
    ``IN (@Name)`` or ``NOT IN (@Name)`` position.
  - Named lists read from the deployed snapshot (not live ORM).
  - A consumer is served only an eligible publication; a modeller of the
    model may also use a deployed draft. One rule with the model-service
    catalogue (``shared.named_set_publication``).
  - Member count is capped at resolve time (defense in depth).
"""
from __future__ import annotations

from shared.named_list_members import normalize_number_member
from shared.saved_query import saved_query_over_model  # noqa: F401  (one owner, re-exported)
from shared.sqlglot_compat import SingleStatementError, parse_single_statement

import contextvars
import logging
import os
import time
import uuid
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.errors import ErrorLevel, SqlglotError
from sqlglot.tokens import TokenType

from shared.db.models import NamedSet
from shared.deploy_resolver_core import (
    SnapshotValueError,
    load_deployed_snapshot,
    snapshot_definition_value,
)
from src.ir.logical_query import DeployedSnapshotUnavailableError
from src.params.resolver import (
    ParameterError,
    placeholder_spans,
)
from src.params.named_object_namespace import namespace_key, validate_deployed_ids

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# Default member cap (configurable via env var). Hard ceiling is 5000 per spec.
# Bug-7938/Bug-7926: unified cap — the canonical env var is NAMED_LIST_MEMBER_CAP
# (shared with model-service settings.py). NAMED_LIST_MAX_MEMBERS is kept as a
# documented fallback alias for backward compatibility.
_DEFAULT_MAX_MEMBERS = 1000
_HARD_CEILING_MEMBERS = 5000


def _max_members() -> int:
    """Resolve the member cap from env, clamped to the hard ceiling.

    Reads NAMED_LIST_MEMBER_CAP first (canonical, shared with model-service);
    falls back to NAMED_LIST_MAX_MEMBERS (legacy alias) for backward compat.
    """
    raw = os.environ.get("NAMED_LIST_MEMBER_CAP") or os.environ.get(
        "NAMED_LIST_MAX_MEMBERS"
    )
    try:
        val = int(raw) if raw is not None else _DEFAULT_MAX_MEMBERS
    except (ValueError, TypeError):
        val = _DEFAULT_MAX_MEMBERS
    ceiling_raw = os.environ.get("NAMED_LIST_MEMBER_CAP_CEILING")
    try:
        ceiling = int(ceiling_raw) if ceiling_raw is not None else _HARD_CEILING_MEMBERS
    except (ValueError, TypeError):
        ceiling = _HARD_CEILING_MEMBERS
    return min(max(val, 1), max(ceiling, 1))


# ---------------------------------------------------------------------------
# Snapshot-backed named list cache
# ---------------------------------------------------------------------------
# A new deployment changes the version or epoch. A short TTL bounds staleness.

_CACHE_TTL_SECONDS = 300
_MAX_CACHE_ENTRIES = 256


class _ResolvedList:
    """A resolved named list ready for expansion."""

    __slots__ = (
        "name", "data_type", "members", "list_type", "builder_type",
        "refresh_context", "definition",
    )

    def __init__(
        self,
        name: str,
        data_type: str,
        members: list[Any],
        list_type: str,
        builder_type: str = "fixedMembers",
        refresh_context: dict[str, Any] | None = None,
        definition: dict[str, Any] | None = None,
    ):
        self.name = name
        self.data_type = data_type
        self.members = members
        self.list_type = list_type
        self.builder_type = builder_type
        # Bug-9893: the context the STORED members were computed under —
        # principal, persona, bypass flag, timestamp and the model query that
        # produced them. ``None`` for a list refreshed before this was
        # recorded, which is treated as "context unknown" (fail closed).
        self.refresh_context = refresh_context
        # Bug-9494: the deployed named-set row (expression, builder
        # definition, dimensions) the persona bind probe is built from.
        self.definition = definition


# key -> (expires_at, resolved_lists_dict)
# At most _MAX_CACHE_ENTRIES per replica. Restart clears the map. The
# deployment (model UUID, version, epoch) owns definitions, not visibility.
_NAMED_LIST_CACHE: dict[tuple[str, str, int], tuple[float, dict[str, _ResolvedList]]] = {}

# The caller of the current request, per MODEL: recorded once the caller and
# the model are known (``persona_gate.resolve_execution_persona``) and read only
# when a named list is loaded, to decide whether the caller is a modeller of
# the model and so may use its deployed draft lists. Default: no entry, a
# consumer.
_NAMED_LIST_CALLER: "contextvars.ContextVar[dict[str, Any]]" = contextvars.ContextVar(
    "tessallite_named_list_caller_by_model", default={},
)


def record_named_list_caller(model_id: Any, current_user: Any, *, keep_existing: bool = False) -> None:
    """Record the caller for *model_id*. ``keep_existing`` leaves a caller the
    request already recorded in place (a simulated persona user, for example).
    Copy-on-write: child tasks of one request share the context, never a
    mutated dict."""
    try:
        key = str(uuid.UUID(str(model_id)))
    except ValueError:
        key = str(model_id)
    current = _NAMED_LIST_CALLER.get()
    if keep_existing and key in current:
        return
    _NAMED_LIST_CALLER.set({**current, key: current_user})


async def _draft_lists_allowed(db: Any, model: Any) -> bool:
    """Whether this request's caller is a modeller of *model*: the model
    service's ``caller_has_role(modeler)`` rule, through the shared access
    check. An unrecorded caller is a consumer."""
    from fastapi import HTTPException

    from shared.auth.project_access import ensure_project_model_access

    caller = _NAMED_LIST_CALLER.get().get(str(model.id))
    if caller is None:
        return False
    try:
        await ensure_project_model_access(
            db, caller, project_id=model.project_id, model_id=model.id, min_role="modeler",
        )
    except HTTPException:
        return False
    return True


def invalidate_named_list_cache(model_id: str | None = None) -> None:
    """Drop cached named lists. No arg clears everything (test hook)."""
    if model_id is None:
        _NAMED_LIST_CACHE.clear()
        return
    mid = str(model_id)
    for key in [k for k in _NAMED_LIST_CACHE if k[0] == mid]:
        _NAMED_LIST_CACHE.pop(key, None)


def _extract_lists_from_snapshot(
    snapshot: dict[str, Any],
) -> dict[str, _ResolvedList]:
    """Build a case-insensitive lookup of sql_fixed named lists from a snapshot.

    Returns ``{lowercase_@name: _ResolvedList}``.
    """
    result: dict[str, _ResolvedList] = {}
    columns = NamedSet.__table__.columns
    for ns in snapshot.get("named_sets", []) or []:
        if not isinstance(ns, dict):
            continue
        try:
            name = snapshot_definition_value(ns, columns.name)
            list_type = snapshot_definition_value(ns, columns.list_type) or ""
            builder = snapshot_definition_value(ns, columns.builder_definition)
            if builder is None:
                builder = {}
            if not isinstance(builder, dict):
                raise SnapshotValueError("named_sets.builder_definition: expected an object.")
            data_type = builder.get("data_type", "string")
            members = builder.get("members", [])
            builder_type = builder.get("type", "fixedMembers")
            refresh_context = builder.get("refresh_context")
            if (
                not isinstance(data_type, str)
                or not isinstance(builder_type, str)
                or not isinstance(members, list)
                or (refresh_context is not None and not isinstance(refresh_context, dict))
            ):
                raise SnapshotValueError("named_sets.builder_definition: invalid list metadata.")
        except SnapshotValueError as exc:
            raise DeployedSnapshotUnavailableError(str(exc)) from exc
        # Store ALL named sets (including MDX types) so we can give a
        # specific error when an MDX set is referenced in a SQL query.
        key = namespace_key(name, "named_sets", result, list_type=list_type)
        result[key] = _ResolvedList(
            name=name,
            data_type=data_type,
            members=members,
            list_type=list_type or "",
            builder_type=builder_type,
            refresh_context=refresh_context,
            definition=ns,
        )
    return result


async def load_named_lists(
    model_id: str,
    db: Any,
) -> dict[str, _ResolvedList]:
    """Load the served named lists: deployed definitions of live named sets.

    Definitions come from the deployed snapshot (cached per version), so an
    undeployed rename or member edit does not leak. Which sets are served is
    decided on every call, on a cache hit as on a miss, by
    ``resolve_served_named_sets``, the rule the model-service catalogue uses: a
    deployed set whose live row was deleted is no longer served (Bug-13115),
    and a consumer gets only eligible publications, never a draft (Bug-15917).

    An undeployed model has no lists. A broken deployment raises the same
    snapshot error used by the Named Query resolver.
    """
    from shared.db.models import Model

    model = await db.get(Model, model_id)
    if model is None:
        return {}

    deployed_version_id = getattr(model, "deployed_version_id", None)
    if deployed_version_id is None:
        return {}

    snapshot = await load_deployed_snapshot(
        db, model, family="named_sets", error_cls=DeployedSnapshotUnavailableError,
    )
    cache_key = (str(model_id), str(deployed_version_id), getattr(model, "deploy_epoch", 0))
    now = time.monotonic()
    cached = _NAMED_LIST_CACHE.get(cache_key)
    if cached is not None and cached[0] > now:
        lists = cached[1]
    else:
        validate_deployed_ids(snapshot.get("named_sets") or [], "named_sets")
        lists = _extract_lists_from_snapshot(snapshot)

        # Evict oldest if cache is full.
        if len(_NAMED_LIST_CACHE) >= _MAX_CACHE_ENTRIES:
            oldest_key = min(_NAMED_LIST_CACHE, key=lambda k: _NAMED_LIST_CACHE[k][0])
            _NAMED_LIST_CACHE.pop(oldest_key, None)
        _NAMED_LIST_CACHE[cache_key] = (now + _CACHE_TTL_SECONDS, lists)
    if not lists:
        return lists
    return await _served_named_lists(db, model, lists)


async def _served_named_lists(
    db: Any, model: Any, lists: dict[str, _ResolvedList],
) -> dict[str, _ResolvedList]:
    """Keep the deployed lists this caller is served."""
    from sqlalchemy import select

    from shared.named_set_publication import resolve_served_named_sets

    result = await db.execute(select(NamedSet).where(NamedSet.model_id == model.id))
    served, _withheld = await resolve_served_named_sets(
        db, model, list(result.scalars().all()),
        allow_draft=await _draft_lists_allowed(db, model),
    )
    served_ids = {str(row.named_set.id) for row in served}
    return {
        key: resolved for key, resolved in lists.items()
        if str((resolved.definition or {}).get("id")) in served_ids
    }


# ---------------------------------------------------------------------------
# Usage-shape validation
# ---------------------------------------------------------------------------

def _check_in_context(sql: str, span_start: int, dialect: str) -> bool:
    """Verify that the placeholder at ``span_start`` appears inside ``IN (...)``
    or ``NOT IN (...)`` context.

    Scans the token stream to check that the tokens immediately before the
    ``@`` span include an ``IN`` keyword and an opening parenthesis.
    """
    tokens = sqlglot.Dialect.get_or_raise(dialect).tokenize(sql)
    # Find the token at or just before span_start that is the PARAMETER token.
    # Then look backwards for L_PAREN and IN keyword.
    param_idx = None
    for i, tok in enumerate(tokens):
        if tok.token_type is TokenType.PARAMETER and tok.start == span_start:
            param_idx = i
            break
    if param_idx is None:
        return False

    # Walk backwards from param_idx to find L_PAREN, then IN.
    found_lparen = False
    j = param_idx - 1
    while j >= 0:
        tt = tokens[j].token_type
        # Skip whitespace/newline tokens if any
        if tt in (TokenType.L_PAREN,):
            found_lparen = True
            j -= 1
            break
        # If we hit anything that isn't whitespace or L_PAREN, the shape is wrong
        break
    if not found_lparen:
        return False

    # Now look for IN keyword (possibly preceded by NOT)
    while j >= 0:
        tt = tokens[j].token_type
        if tt is TokenType.IN:
            return True
        # NOT IN — skip NOT
        if tt is TokenType.NOT:
            j -= 1
            continue
        break

    return False


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def _is_safe_number(value: Any) -> bool:
    try:
        normalize_number_member(value)
    except ValueError:
        return False
    return True


def _member_literal(value: Any, data_type: str, list_name: str) -> exp.Literal:
    if data_type != "number":
        return exp.Literal.string(str(value))
    if not _is_safe_number(value):
        raise ParameterError(
            f"Named list '{list_name}' declares data_type 'number' but "
            f"contains non-numeric member {value!r}. All members must be "
            "numeric for a number-typed list."
        )
    return exp.Literal.number(value)


def _render_members(members: list[Any], data_type: str, dialect: str, list_name: str = "") -> str:
    return ", ".join(_member_literal(value, data_type, list_name).sql(dialect=dialect) for value in members)


def _expand_null_members(
    sql: str, dialect: str, memberships: dict[str, list[exp.Literal]],
) -> str:
    """Add a NULL alternative to each IN predicate marked by a list placeholder."""
    try:
        statement = parse_single_statement(sql, read=dialect)
        for predicate in reversed(list(statement.find_all(exp.In))):
            marker = next((
                item for item in predicate.expressions
                if isinstance(item, exp.Column) and not item.table and item.name in memberships
            ), None)
            if marker is None:
                continue
            literals = memberships.pop(marker.name)
            expressions = [
                value for item in predicate.expressions
                for value in (literals if item is marker else [item])
            ]
            is_null = exp.Is(this=predicate.this.copy(), expression=exp.Null())
            negated = predicate.args.pop("negate", False)
            if expressions:
                predicate.set("expressions", expressions)
                replacement = exp.Paren(this=exp.Or(this=predicate.copy(), expression=is_null))
            else:
                replacement = is_null
            predicate.replace(exp.Not(this=replacement) if negated else replacement)
        if memberships:
            raise ParameterError("A NULL list member requires an IN or NOT IN predicate.")
        return statement.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
    except (SingleStatementError, SqlglotError) as exc:
        raise ParameterError("Could not read the SQL predicate for a NULL list member.") from exc


# ---------------------------------------------------------------------------
# Bug-9893 — serve-time gate on a STORED (materialised) membership
# ---------------------------------------------------------------------------

# Definition types whose members are COMPUTED from source data by a refresh.
# A ``fixedMembers`` list is authored by hand in the model builder, so its
# membership is model content, not a projection of source rows, and row
# security has nothing to say about it.
DYNAMIC_BUILDER_TYPES = ("topN", "filter", "sql_query")


def named_lists_referenced(
    sql: str,
    named_lists: dict[str, _ResolvedList],
    dialect: str = "postgres",
) -> list[_ResolvedList]:
    """The named lists this SQL actually references, in first-seen order."""
    if not named_lists or "@" not in sql:
        return []
    seen: set[str] = set()
    out: list[_ResolvedList] = []
    for _start, _end, name in placeholder_spans(sql, dialect):
        key = name.lower()
        nlist = named_lists.get(key)
        if nlist is not None and key not in seen:
            seen.add(key)
            out.append(nlist)
    return out


def stored_membership_admissible(
    nlist: _ResolvedList,
    *,
    persona_id: str | None,
    principal_identity: str | None,
    row_security_active: bool,
) -> tuple[bool, str]:
    """Admit authored membership; recompute dynamic membership through execute.

    A dynamic refresh records identity and SQL, but no durable proof of the
    effective persona filters, CLS/RLS policy, or model generation. Even the
    same persona and principal can have changed restrictions since Refresh.
    The existing governed live re-entry is the only admissible value path until
    the refresh artifact can carry and verify that full proof.
    """
    if nlist.builder_type not in DYNAMIC_BUILDER_TYPES:
        return True, "static_membership"
    return False, "refresh_scope_unproven"


def refresh_probe_sql(nlist: _ResolvedList) -> str | None:
    """A calculated list's saved query: the model query its members are read
    from. The saved query stored with the definition comes first; a list saved
    before it existed falls back to the query its last refresh recorded."""
    from shared.saved_query import recorded_list_query

    definition = nlist.definition if isinstance(nlist.definition, dict) else {}
    return recorded_list_query(definition.get("builder_definition"), nlist.refresh_context)


# ---------------------------------------------------------------------------
# Public API — single-pass integration with parameter resolution
# ---------------------------------------------------------------------------

def expand_named_lists(
    sql: str,
    named_lists: dict[str, _ResolvedList],
    dialect: str = "postgres",
    *,
    declared_param_names: set[str] | None = None,
    member_overrides: dict[str, list[Any]] | None = None,
) -> tuple[str, list[str]]:
    """Expand ``@ListName`` placeholders that match named lists.

    Bug-9893: *member_overrides* maps a lowercase ``@name`` to the membership
    the CALLER evaluated live over its own persona model query, used instead of
    the stored membership when it has no current governed-scope proof. Every
    other rule below (cap, empty,
    usage shape, typed-literal rendering) applies to the override identically.

    Must be called AFTER ``substitute_parameters`` has consumed model parameters
    (or in a coordinated pass where parameter names are excluded). Any remaining
    ``@name`` placeholders are candidates for named list expansion.

    Returns ``(expanded_sql, audit_entries)`` where ``audit_entries`` is a list
    of strings like ``"TopChannels(3 members)"`` for query-log auditing.

    Raises ``ParameterError`` (mapped to 400 by the route layer) on:
      - A placeholder matching both a parameter and a named list (namespace collision).
      - A placeholder matching an MDX-type named set (not sql_fixed).
      - A placeholder in an unsupported position (not ``IN`` / ``NOT IN``).
      - A list exceeding the member cap.
      - An empty list (zero members).
    """
    if not named_lists:
        return sql, []

    spans = placeholder_spans(sql, dialect)
    if not spans:
        return sql, []

    # Build case-insensitive param name lookup for collision detection.
    param_lower: set[str] = set()
    if declared_param_names is not None:
        param_lower = {n.lower() for n in declared_param_names}

    max_members = _max_members()
    audit: list[str] = []

    # Collect spans to expand (validate first, expand right-to-left).
    expansions: list[tuple[int, int, str, _ResolvedList, list[Any]]] = []
    for start, end, name in spans:
        lower_name = name.lower()
        nlist = named_lists.get(lower_name)
        if nlist is None:
            continue

        # Namespace collision check: if this name also matches a declared
        # parameter, it is ambiguous — fail loud.
        if lower_name in param_lower:
            raise ParameterError(
                f"'{name}' matches both a model parameter and a named list. "
                f"Rename one to avoid ambiguity."
            )

        # MDX-type set referenced on the SQL path — specific 400.
        #
        # Bug-9219: every non-``sql_fixed`` list type (``advanced_mdx``,
        # ``dynamic_top_n``, ``filtered``) stores an MDX EXPRESSION
        # (``TopCount(...)`` / ``Filter(...)``) and no member list, so there is
        # literally nothing for the SQL path to expand — evaluating one needs an
        # MDX engine the SQL path does not have. The refusal is correct; what
        # was wrong is that it named only the XMLA escape hatch and never the
        # in-product fix, so an analyst hitting it in the SPA Query Panel had no
        # next step. Both routes forward are now stated. The machine-readable
        # form of this same verdict is ``sql_usable=false`` /
        # ``unusable_reason="mdx_only"`` on the deployed named-object catalogue,
        # which lets a client avoid the error entirely.
        if nlist.list_type != "sql_fixed":
            raise ParameterError(
                f"'{nlist.name}' is an MDX named set ({nlist.list_type}), so a "
                f"SQL query cannot expand it: it stores an MDX expression, not "
                f"a list of members. Either query it from a BI tool over XMLA, "
                f"or open the model builder and republish it as a SQL list "
                f"(fixed members or top-N), then redeploy the model."
            )

        # Bug-9893: a membership this caller evaluated live over its own
        # persona model query replaces the stored one from here on, so every
        # rule below (empty, cap, rendering) judges what is actually expanded.
        effective_members = nlist.members
        if member_overrides is not None and lower_name in member_overrides:
            effective_members = member_overrides[lower_name]

        # Empty list — dynamic types may be empty if never refreshed.
        if not effective_members:
            if member_overrides is not None and lower_name in member_overrides:
                # Not a modelling problem: the list was evaluated live for this
                # caller and their own governed scope left no members.
                raise ParameterError(
                    f"Named list '{nlist.name}' has no members for you. It was "
                    f"evaluated against the rows your governed scope "
                    f"permits, and none of them qualify. Ask an administrator "
                    f"if you believe you should have access to more rows."
                )
            if nlist.builder_type in DYNAMIC_BUILDER_TYPES:
                # Bug-7941: direct users to Refresh AND redeploy — refreshed
                # members only reach queries after a model redeploy.
                raise ParameterError(
                    f"Named list '{nlist.name}' has no members. "
                    f"Open the model builder, click Refresh to compute "
                    f"members from the source data, then redeploy the model."
                )
            raise ParameterError(
                f"Named list '{nlist.name}' has no members. "
                f"Add at least one member before using it in a query."
            )

        # Size cap — defense in depth (also enforced at create time).
        if len(effective_members) > max_members:
            raise ParameterError(
                f"Named list '{nlist.name}' has {len(effective_members)} members, "
                f"exceeding the maximum of {max_members}."
            )

        # Usage-shape whitelist: must appear inside IN (...) or NOT IN (...).
        if not _check_in_context(sql, start, dialect):
            raise ParameterError(
                f"Named list '{nlist.name}' can only be used inside "
                f"IN (@{nlist.name}) or NOT IN (@{nlist.name}). "
                f"Other positions (=, bare reference) are not supported."
            )

        expansions.append((start, end, name, nlist, effective_members))

    # Expand right-to-left so earlier byte offsets stay valid.
    # Audit entries are appended in reverse order, then reversed at the end
    # so the log reads in query order (left to right).
    out = sql
    null_memberships: dict[str, list[exp.Literal]] = {}
    marker_prefix = "__tessallite_list_member_"
    while marker_prefix in sql.lower():
        marker_prefix += "_"
    for start, end, _, nlist, effective_members in sorted(
        expansions, key=lambda span: span[0], reverse=True,
    ):
        if None in effective_members:
            rendered = f"{marker_prefix}{start}"
            null_memberships[rendered] = [
                _member_literal(value, nlist.data_type, nlist.name)
                for value in effective_members if value is not None
            ]
        else:
            rendered = _render_members(effective_members, nlist.data_type, dialect, nlist.name)
        out = out[:start] + rendered + out[end:]
        audit.append(f"{nlist.name}({len(effective_members)} members)")

    if null_memberships:
        out = _expand_null_members(out, dialect, null_memberships)
    audit.reverse()
    return out, audit
