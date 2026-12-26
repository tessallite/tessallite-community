"""Named Query resolution for the SQL query path.

A Named Query is referenced as ``SELECT * FROM @Name`` (the whole statement is
the reference — invariant 5). This module:

1. loads Named Query DEFINITIONS from the deployed snapshot (invariant 7:
   governed model content; an edit needs a deploy), cached per
   deployment, and checks that their identities still exist;
2. recognises the exact reference shape on the raw SQL (token-level, never
   text regex — an ``@name`` inside a string literal is never touched, and the
   shape check does NOT rely on how sqlglot parses ``@x`` in FROM position);
3. decides materialised-first vs live (source-fallback) serving.

Security is CONSUMED, never authored (invariant 4): the projection-shape
materialised proof reuses the pocket RLS rules verbatim (row-preserving
definition, every security column materialised in the row manifest,
case-sensitive match, no user_mapping rule); an aggregated-shape Named Query
under active row security always falls back to LIVE execution under the
consumer's security context. CLS-active principals fall back to live for the
materialised fast path in v1 (no column-projection of a shared cache).
"""
from __future__ import annotations

import logging
import time
from functools import lru_cache
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Optional

import sqlglot
from sqlglot import exp
from sqlglot.tokens import TokenType

from shared.db.models import NamedQuery
from shared.deploy_resolver_core import (
    SnapshotValueError,
    load_deployed_snapshot,
    snapshot_definition_value,
)
from shared.schemas.domains.governance_advanced import NAMED_QUERY_SHAPES
from shared.security.predicate_compiler import CompiledPredicate
from src.ir.logical_query import DeployedSnapshotUnavailableError
from src.params.named_object_namespace import namespace_key, validate_deployed_ids

logger = logging.getLogger(__name__)

_CACHE_TTL_SECONDS = 300
_MAX_CACHE_ENTRIES = 256


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class NamedQueryError(ValueError):
    """Base for named-query resolution failures, surfaced as a 400."""

    def __init__(self, error_code: str, message: str):
        super().__init__(message)
        self.error_code = error_code
        self.message = message


class NamedQueryUnknownReference(NamedQueryError):
    def __init__(self, name: str):
        reference = f"@{name.removeprefix('@')}"
        super().__init__(
            "NQ_UNKNOWN_REFERENCE",
            f"Unknown Named Query reference: {reference}. No Named Query with "
            f"this name is deployed on the model.",
        )


class NamedQueryWrongType(NamedQueryError):
    def __init__(self, name: str, object_kind: str):
        reference = f"@{name.removeprefix('@')}"
        super().__init__(
            "NQ_WRONG_TYPE",
            f"'{reference}' is a {object_kind}, not a Named Query. Named "
            f"Queries are referenced as SELECT * FROM @Name; named lists "
            f"resolve inside IN (...) predicates.",
        )


class NamedQueryUnsupportedShape(NamedQueryError):
    def __init__(self, name: str):
        reference = f"@{name.removeprefix('@')}"
        super().__init__(
            "NQ_UNSUPPORTED_SHAPE",
            f"Unsupported Named Query reference shape for {reference}: v1 "
            f"accepts only 'SELECT * FROM {reference}' as the whole statement. "
            f"Projection subsets, joins, WHERE against the reference and "
            f"nested references are not supported.",
        )


# ---------------------------------------------------------------------------
# Snapshot-backed definition cache
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class NamedQueryDefinition:
    """A Named Query definition read from the deployed snapshot."""

    id: str
    name: str
    definition_sql: str
    output_columns: tuple = ()
    shape: str = "projection"
    row_cap: Optional[int] = None
    column_cap: Optional[int] = None
    description: str | None = None
    display_folder: str | None = None

    def __post_init__(self):
        if isinstance(self.output_columns, list):
            object.__setattr__(self, "output_columns", tuple(self.output_columns))


# key -> (expires_at, {lower_@name: NamedQueryDefinition})
_NAMED_QUERY_CACHE: dict[
    tuple[str, str, int], tuple[float, dict[str, NamedQueryDefinition]]
] = {}


def invalidate_named_query_cache(model_id: Optional[str] = None) -> None:
    """Drop cached named queries. No arg clears everything (test hook)."""
    if model_id is None:
        _NAMED_QUERY_CACHE.clear()
        return
    mid = str(model_id)
    for key in [k for k in _NAMED_QUERY_CACHE if k[0] == mid]:
        _NAMED_QUERY_CACHE.pop(key, None)


def _snapshot_output_columns(raw: Any) -> tuple:
    """Accept current columns and legacy bare names, including unnamed placeholders."""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise SnapshotValueError("named_queries.output_columns: expected a list.")
    for column in raw:
        if isinstance(column, str):
            continue
        if not isinstance(column, dict) or any(
            column.get(field) is not None and not isinstance(column[field], str)
            for field in ("name", "type")
        ):
            raise SnapshotValueError("named_queries.output_columns: invalid column metadata.")
    return tuple(raw)


def _snapshot_named_query(row: dict[str, Any]) -> NamedQueryDefinition:
    columns = NamedQuery.__table__.columns
    shape = snapshot_definition_value(row, columns.shape)
    if shape not in NAMED_QUERY_SHAPES:
        raise SnapshotValueError("named_queries.shape: invalid query shape.")
    row_cap = snapshot_definition_value(row, columns.row_cap)
    column_cap = snapshot_definition_value(row, columns.column_cap)
    if any(cap is not None and cap < 1 for cap in (row_cap, column_cap)):
        raise SnapshotValueError("named_queries: caps must be positive.")
    return NamedQueryDefinition(
        id=str(snapshot_definition_value(row, columns.id)),
        name=snapshot_definition_value(row, columns.name),
        definition_sql=snapshot_definition_value(row, columns.definition_sql),
        output_columns=_snapshot_output_columns(row.get("output_columns")),
        shape=shape,
        row_cap=row_cap,
        column_cap=column_cap,
        description=snapshot_definition_value(row, columns.description),
        display_folder=snapshot_definition_value(row, columns.display_folder),
    )


def _extract_named_queries_from_snapshot(
    snapshot: dict[str, Any],
) -> dict[str, NamedQueryDefinition]:
    """Build a case-insensitive ``{lower_@name: definition}`` lookup."""
    result: dict[str, NamedQueryDefinition] = {}
    for nq in snapshot.get("named_queries", []) or []:
        if not isinstance(nq, dict):
            continue
        try:
            definition = _snapshot_named_query(nq)
        except SnapshotValueError as exc:
            raise DeployedSnapshotUnavailableError(str(exc)) from exc
        key = namespace_key(definition.name, "named_queries", result)
        result[key] = definition
    return result


async def load_deployed_named_query_snapshot(db: Any, model: Any) -> dict[str, Any] | None:
    """The deployed snapshot that supplies a model's Named Query definitions.

    ``None`` for an undeployed model. Raises ``DeployedSnapshotUnavailableError``
    when a deployed model's version row, snapshot or ``named_queries`` family is
    unusable: that is a deployment fault (constitution 7.12), never an empty set
    of definitions.
    """
    return await load_deployed_snapshot(
        db, model, family="named_queries", error_cls=DeployedSnapshotUnavailableError,
    )


async def load_named_queries(
    model_id: str,
    db: Any,
) -> dict[str, NamedQueryDefinition]:
    """Load deployed definitions whose Named Query rows still exist.

    Cache the snapshot definitions and read live identities on every lookup.
    """
    live, _ = await load_named_query_availability(model_id, db)
    return live


async def load_named_query_availability(
    model_id: str,
    db: Any,
) -> tuple[dict[str, NamedQueryDefinition], dict[str, NamedQueryDefinition]]:
    """Partition deployed definitions by whether their live identity exists.

    Raises ``DeployedSnapshotUnavailableError`` for an unusable deployment (see
    ``load_deployed_named_query_snapshot``).
    """
    from sqlalchemy import select

    from shared.db.models import Model

    model = await db.get(Model, model_id)
    if model is None:
        return {}, {}
    deployed_version_id = getattr(model, "deployed_version_id", None)
    if deployed_version_id is None:
        return {}, {}
    deploy_epoch = getattr(model, "deploy_epoch", 0) or 0

    # Cache key carries the deploy EPOCH as well as the version id (Bug-9161
    # corrected Phase 1): the version gate elsewhere compares (version_id,
    # epoch) pairs, so a same-id/older-epoch pointer (a REVERT) must not keep
    # serving the definitions cached for the superseded deployment. Matches
    # the join-graph and snapshot caches, which key on the same triple.
    cache_key = (str(model_id), str(deployed_version_id), deploy_epoch)
    now = time.monotonic()
    cached = _NAMED_QUERY_CACHE.get(cache_key)
    if cached is not None and cached[0] > now:
        definitions = cached[1]
    else:
        snapshot = await load_deployed_named_query_snapshot(db, model)
        validate_deployed_ids(snapshot.get("named_queries") or [], "named_queries")
        definitions = _extract_named_queries_from_snapshot(snapshot)
        if len(_NAMED_QUERY_CACHE) >= _MAX_CACHE_ENTRIES:
            oldest = min(_NAMED_QUERY_CACHE, key=lambda k: _NAMED_QUERY_CACHE[k][0])
            _NAMED_QUERY_CACHE.pop(oldest, None)
        _NAMED_QUERY_CACHE[cache_key] = (now + _CACHE_TTL_SECONDS, definitions)
    if not definitions:
        return {}, {}

    result = await db.execute(select(NamedQuery.id).where(NamedQuery.model_id == model.id))
    live_ids = {str(query_id) for query_id in result.scalars()}
    live, withdrawn = {}, {}
    for key, definition in definitions.items():
        available = live if definition.id in live_ids else withdrawn
        available[key] = definition
    return live, withdrawn


# ---------------------------------------------------------------------------
# Reference-shape recognition (token-level, never text regex)
# ---------------------------------------------------------------------------

@lru_cache(maxsize=4096)
def canonical_query_text(sql: str, dialect: str = "postgres") -> Optional[str]:
    """Exact normalised form of a statement (literal VALUES KEPT), or ``None``.

    Lane 6 (owner decision D2): a persisted Named Query result may answer an
    ordinary query only when the two statements are the same query. The shape
    fingerprint used by pockets deliberately drops literals, so it must never be
    used here (``country = 'GB'`` and ``country = 'US'`` share a shape).
    """
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
    except Exception:  # noqa: BLE001 — an unparseable statement never matches
        return None
    if tree is None:
        return None
    return tree.sql(dialect=dialect, normalize=True, pretty=False)


async def _materialised_named_query_ids(db: Any, ids: list) -> set:
    """Which of these Named Queries have a result, read live (as ``@name`` reads it)."""
    from sqlalchemy import select

    from shared.db.models import NamedQueryArtifact

    rows = await db.execute(
        select(NamedQueryArtifact.named_query_id).where(
            NamedQueryArtifact.named_query_id.in_(ids)
        )
    )
    return set(rows.scalars().all())


def _parse_for_implicit_reuse(sql: str) -> Any | None:
    try:
        tree = sqlglot.parse_one(sql, read="postgres")
    except sqlglot.errors.SqlglotError:
        return None
    if tree is None or tree.args.get("order") is not None:
        return None
    return tree


async def matching_named_query(
    model_id: str, db: Any, raw_sql: str, *,
    request: Any = None,
    parsed_query: Any = None,
    principal: Any = None,
    persona: Any = None,
    persona_id: str | None = None,
    current_user: Any = None,
    user_identity: str = "",
    tenant_id: str = "",
) -> Optional[str]:
    """Name (``@name``) of a materialised Named Query whose definition IS this query.

    An ordered question never matches: the stored result has no order.

    Only definitions with a materialised artifact are candidates: without one the
    Named Query path would run the same live query the ordinary path runs. The
    definition is the deployed one; whether it is materialised is read LIVE, as
    the ``@name`` path reads it — the snapshot's artifact pointer is captured at
    deploy time, so a Named Query refreshed after its deploy (the normal order)
    would otherwise never match.
    """
    import uuid as _uuid
    from src.api.query_cache import is_repeatable_for_implicit_named_query

    # Most models have no Named Query: answer that from the cached
    # definitions before parsing the question at all.
    definitions = await load_named_queries(model_id, db)
    if not definitions:
        return None
    if parsed_query is not None:
        # Definitions are canonical PostgreSQL. Match only a statement already
        # admitted in that dialect with the same text.
        if parsed_query.input_dialect != "postgres" or parsed_query.raw_query != raw_sql:
            return None
        from src.ir.logical_query import raw_query_statement

        raw_tree = raw_query_statement(parsed_query)
    else:
        raw_tree = _parse_for_implicit_reuse(raw_sql)
    if raw_tree is None or raw_tree.args.get("order") is not None:
        return None
    target = raw_tree.sql(dialect="postgres", normalize=True, pretty=False)
    matched_definitions: list[tuple[_uuid.UUID, str, NamedQueryDefinition, Any]] = []
    for reference, definition in definitions.items():
        definition_sql = definition.definition_sql
        if definition_sql == raw_sql:
            def_tree = raw_tree
        else:
            if canonical_query_text(definition_sql) != target:
                continue
            def_tree = _parse_for_implicit_reuse(definition_sql)
        if def_tree is None:
            continue
        try:
            # The key is the ``@name`` reference; the stored name may be bare.
            matched_definitions.append((_uuid.UUID(str(definition.id)), reference, definition, def_tree))
        except (TypeError, ValueError):
            continue
    if not matched_definitions:
        return None
    candidates = {}
    for named_query_id, reference, definition, def_tree in matched_definitions:
        statements = [(raw_tree, raw_sql)]
        if definition.definition_sql != raw_sql:
            statements.append((def_tree, definition.definition_sql))
        if not await is_repeatable_for_implicit_named_query(
            model_id, db, statements, request=request, parsed_query=parsed_query,
            principal=principal, persona=persona,
            persona_id=persona_id, current_user=current_user, user_identity=user_identity,
            tenant_id=tenant_id,
        ):
            continue
        candidates[named_query_id] = reference
    if not candidates:
        return None
    materialised = await _materialised_named_query_ids(db, list(candidates))
    for named_query_id, name in sorted(candidates.items(), key=lambda item: item[1]):
        if named_query_id in materialised:
            return name
    return None


def _meaningful_tokens(sql: str, dialect: str = "postgres"):
    """Lex ``sql`` and drop tokens the shape check must ignore (semicolons,
    comments). Whitespace is already skipped by the sqlglot tokenizer."""
    try:
        tokens = sqlglot.Dialect.get_or_raise(dialect).tokenize(sql)
    except Exception:  # pragma: no cover - lexer robustness
        return []
    return [
        t for t in tokens
        if t.token_type not in (TokenType.SEMICOLON, TokenType.COMMENT)
    ]


# A name token immediately after the ``@``. ``VAR`` is the bare spelling
# (``@nq``); ``IDENTIFIER`` is the quoted one (``@"nq"``), which BI IDEs emit
# because they quote every identifier by default (Bug-9398).
_NAME_TOKEN_TYPES = (TokenType.VAR, TokenType.IDENTIFIER)


@dataclass(frozen=True)
class NamedQueryReference:
    """A recognised ``SELECT * FROM @name`` reference and its row window.

    ``name`` retains the ``@`` when it is part of the supplied relation name.

    ``limit`` / ``offset`` carry a trailing ``LIMIT n`` / ``OFFSET n`` when the
    reference had one. They are the CALLER's explicit intent and are applied to
    the served rows; they are deliberately NOT pushed into the Named Query's
    re-dispatched definition, because the canonical population is a function of
    the deployed definition alone (Bug-9173 / NQ2R1-F6).
    """

    name: str
    limit: Optional[int] = None
    offset: Optional[int] = None


def _from_position_name(tokens, i: int, relation_aliases=None) -> tuple[Optional[str], int]:
    """Read an ``@name`` sitting immediately after the FROM at ``tokens[i]``.

    Returns ``(name, index_of_last_consumed_token)``, or ``(None, i)``. Handles
    both the bare ``@nq`` (``PARAMETER`` + ``VAR``) and the quoted ``@"nq"``
    (``PARAMETER`` + ``IDENTIFIER``) spellings, plus the fully-quoted ``"@nq"``
    which the lexer collapses into ONE ``IDENTIFIER`` whose text carries the
    ``@`` (so there is no ``PARAMETER`` token to key on at all).
    """
    nxt = tokens[i + 1] if i + 1 < len(tokens) else None
    if nxt is None:
        return None, i
    if nxt.token_type is TokenType.PARAMETER:
        var = tokens[i + 2] if i + 2 < len(tokens) else None
        if var is not None and var.token_type in _NAME_TOKEN_TYPES:
            name = var.text
            return (f"@{name}", i + 2) if name else (None, i)
        return None, i
    if nxt.token_type is TokenType.IDENTIFIER:
        text = nxt.text
        if text.startswith("@") and len(text) > 1:
            return text, i + 1
        # A generated alias may lack the leading sigil. Recognise the
        # reference here, and leave identity resolution to the serving path.
        aliases = {name.lower(): target for name, target in (relation_aliases or {}).items()}
        target = aliases.get(text.lower())
        if target is not None and target.startswith("@"):
            return text, i + 1
    return None, i


def _trailing_row_window(tokens) -> tuple[Optional[int], Optional[int], bool]:
    """Parse a trailing ``LIMIT n`` / ``OFFSET n`` tail (either order).

    Returns ``(limit, offset, ok)``. ``ok`` is False for any tail this v1 does
    not accept — an expression limit, ``LIMIT ALL``, a negative or non-integer
    count, MySQL's ``LIMIT a, b``, a repeated clause, or any other token.
    Rejecting is the safe outcome: an accepted-but-unapplied window would
    silently return the wrong number of rows.
    """
    limit: Optional[int] = None
    offset: Optional[int] = None
    i = 0
    while i < len(tokens):
        tt = tokens[i].token_type
        if tt is TokenType.LIMIT and limit is None:
            target = "limit"
        elif tt is TokenType.OFFSET and offset is None:
            target = "offset"
        else:
            return None, None, False
        num = tokens[i + 1] if i + 1 < len(tokens) else None
        if num is None or num.token_type is not TokenType.NUMBER:
            return None, None, False
        try:
            value = int(num.text)
        except (TypeError, ValueError):
            # A float / scientific-notation count (``LIMIT 1e2``) is not an
            # integer row count in this v1; refuse rather than round.
            return None, None, False
        if value < 0:
            return None, None, False
        if target == "limit":
            limit = value
        else:
            offset = value
        i += 2
    return limit, offset, True


def named_query_reference(
    sql: str, dialect: str = "postgres",
    *, relation_aliases: dict[str, str] | None = None,
) -> Optional[NamedQueryReference]:
    """Recognise a Named Query reference and its row window, else None.

    The v1 shape (invariant 5) is the whole statement
    ``SELECT * FROM @name`` — no projection subset, no join, no WHERE, no
    ORDER BY, no nesting. A trailing semicolon and surrounding whitespace are
    tolerated.

    Bug-9398 widens the shape in exactly two ways, both driven by what BI
    clients actually send rather than by what a user would type:

    * an OPTIONAL trailing ``LIMIT n`` and/or ``OFFSET n``, in either order —
      JDBC IDEs (DBeaver, Excel "view data") append one to every browse, so a
      perfectly good Named Query looked broken on first click; and
    * a quoted name — ``@"nq"`` or ``"@nq"`` — because those same clients quote
      identifiers by default.

    Everything else stays rejected. ORDER BY in particular is NOT accepted: the
    materialised and live legs would have to sort identically for it to mean
    anything, and silently ignoring it would reorder the user's result.

    Recognition is token-level on the sqlglot lexer, so an ``@name`` inside a
    string literal or comment never matches.
    """
    meaningful = _meaningful_tokens(sql, dialect)
    # Head: SELECT, STAR, FROM, then the @name (2 tokens bare, 2 quoted, or 1
    # when the whole reference is a single quoted identifier).
    if len(meaningful) < 4:
        return None
    if meaningful[0].token_type is not TokenType.SELECT:
        return None
    if meaningful[1].token_type is not TokenType.STAR:
        return None
    if meaningful[2].token_type is not TokenType.FROM:
        return None
    name, last = _from_position_name(meaningful, 2, relation_aliases)
    if name is None:
        return None
    limit, offset, ok = _trailing_row_window(meaningful[last + 1:])
    if not ok:
        return None
    return NamedQueryReference(name=name, limit=limit, offset=offset)


def sql_references_named_query_position(
    sql: str, dialect: str = "postgres",
    *, relation_aliases: dict[str, str] | None = None,
) -> Optional[str]:
    """Return the ``@name`` in FROM position even for DECORATED shapes.

    Used to give the specific ``NQ_UNSUPPORTED_SHAPE`` error instead of the
    generic unknown-placeholder error: a query that places ``@name`` as the
    FROM target but is NOT an accepted reference shape. Returns None when no
    ``@name`` sits in FROM position.

    Recognises the same three spellings as ``named_query_reference`` (Bug-9398)
    so a decorated query using a QUOTED name still reaches the Named Query
    error surface instead of failing later with a generic bind error naming a
    table nobody created. ``dialect`` is the dialect the caller wrote ``sql``
    in, so its own quoted-identifier spelling is read.
    """
    tokens = _meaningful_tokens(sql, dialect)
    for i, tok in enumerate(tokens):
        if tok.token_type is not TokenType.FROM:
            continue
        # The table reference is the token right after FROM: only an immediate
        # @-reference counts (a parenthesised derived table or a real table
        # name ends the check).
        name, _ = _from_position_name(tokens, i, relation_aliases)
        if name is not None:
            return name
    return None


def projection_security_proof_holds(
    *,
    definition_sql: str,
    manifest: Optional[dict],
    active_refresh_run_id: Any = None,
    compiled: CompiledPredicate,
    definition_statement: exp.Expression | None = None,
) -> bool:
    """Apply the same bound-column proof used for a single stored pocket scan."""
    from src.routing.router import _pocket_security_output_map

    artifact = SimpleNamespace(
        defining_sql=definition_sql, row_manifest=manifest,
        active_refresh_run_id=active_refresh_run_id,
    )
    if _pocket_security_output_map(artifact, compiled, definition_statement=definition_statement) is None:
        return False
    # Named Query definitions also exclude functions whose behaviour is unknown.
    tree = definition_statement
    if tree is None:
        try:
            tree = sqlglot.parse_one(definition_sql, read="postgres")
        except sqlglot.errors.SqlglotError:
            return False
    return tree is not None and not any(tree.find_all(exp.Anonymous))
