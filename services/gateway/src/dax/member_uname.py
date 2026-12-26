"""Canonical SSAS-style member unique names and compatible inbound parsing.

B8 round-2 fix (deep-review Findings 2/4/6): member unames were emitted
in one grammar (path-qualified composite keys, ``[Dim].[Hier].[Level]
.&[2025]&[4]``) but parsed in another (single-key regexes that captured
only the first ``&[key]``), so a server-emitted uname echoed back by a
client (Excel keep-only, report filter, timeline, DrilldownMember)
resolved to the wrong member. Every site that produces or consumes a
member unique name must go through this module.

Outbound grammars
-----------------
Flat attribute hierarchy:
``<hier_bracket>.[<typed-key>]``

Flat source keys equal to the synthetic ``All`` token use the key grammar
``<hier_bracket>.&[<key>]`` so they cannot be confused with the hierarchy's
synthetic All member.

Multi-level hierarchy:
``<hier_bracket>.[<level_name>].&[k0]&[k1]...&[kn]``

- ``hier_bracket`` is ``[Dim].[Hier]``.
- A flat attribute carries its stable key in the final bracket token.
- A multi-level key path is ancestor-first: ``k0`` is the root level key
  and ``kn`` is the key of the named level itself.
- The legacy single-key form ``.&[k]`` is the degenerate one-segment path.
- A literal ``]`` inside a key is escaped as ``]]`` (SSAS convention,
  B8 round-3 Bug-1052) on emit and unescaped on parse.

Status: active. Last meaningful update: 2026-08-29.
"""

from __future__ import annotations

import base64
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
import json
import re
from datetime import datetime
from typing import Any, Hashable

from shared.typed_member_ref import (
    JSON_NULL_MEMBER, canonical_jsonb_identity_value, decode_member_key_token,
    encode_member_key_token, flat_member_name_tail, serialize_jsonb_value,
)
from shared.typed_member_ref import is_all_member_token as is_all_member_token

# Bracket body: any non-``]`` character, or an escaped ``]]`` pair.
_BRACKET_BODY = r'(?:[^\]]|\]\])'

# One-or-more ``&[key]`` segments. Embeddable, non-capturing.
KEY_PATH = rf'(?:\&\[{_BRACKET_BODY}+\])+'

# Key path optionally starting in caption form: ``&[k]&[k]...`` or ``[m]``.
# Embeddable as a single capturing group.
KEYS_OR_CAPTION = rf'(\&?\[{_BRACKET_BODY}+\](?:\&\[{_BRACKET_BODY}+\])*)'

_KEY_SEGMENT_RE = re.compile(rf'\&\[({_BRACKET_BODY}+)\]')
_CAPTION_RE = re.compile(rf'^\s*\[({_BRACKET_BODY}+)\]\s*$')


_FIRST_BRACKET_RE = re.compile(rf'^\[({_BRACKET_BODY}+)\]')


def first_bracket_body(uname: str | None) -> str | None:
    """Return the (unescaped) body of the FIRST bracketed token of a unique name.

    ``[Dim].[Hier].[West]`` / ``[Dim].[Hier]`` / ``[Dim]`` all yield ``Dim``.
    Bracket-aware, so a name carrying a literal ``.`` (``[Sales.Region]``) or an
    escaped ``]]`` is decoded correctly -- unlike ``split(".")[0].strip("[]")``,
    which mis-parses dotted names. Returns ``None`` when nothing parses.
    """
    if not uname:
        return None
    m = _FIRST_BRACKET_RE.match(uname.strip())
    if not m:
        return None
    return unescape_member_key(m.group(1))


_TYPED_KEY_PREFIX = "~TessalliteKey:v1:~"
_CALC_GROUP_TOKEN_PREFIX = f"{_TYPED_KEY_PREFIX}g:"


@dataclass(frozen=True)
class CalculatedGroupKey:
    """Reserved identity for an MDX Aggregate calculated group member.

    Stays distinct from every real source member key, including a source member
    whose key or display caption has the same text.
    """

    name: str

    @property
    def identity_key(self) -> str:
        return self.name.casefold()

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, CalculatedGroupKey):
            return False
        return self.identity_key == other.identity_key

    def __hash__(self) -> int:
        return hash((CalculatedGroupKey, self.identity_key))

    def __str__(self) -> str:
        return self.name


def encode_calc_group_token(key: CalculatedGroupKey | str) -> str:
    """Encode a calculated group identity into the reserved XMLA key grammar."""
    name = key.name if isinstance(key, CalculatedGroupKey) else str(key)
    raw = json.dumps(name, ensure_ascii=False).encode("utf-8")
    encoded = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return f"{_CALC_GROUP_TOKEN_PREFIX}{encoded}"


def decode_calc_group_token(token: str) -> CalculatedGroupKey | None:
    """Decode a reserved calculated-group wire token, or ``None`` for other text."""
    if not isinstance(token, str) or not token.startswith(_CALC_GROUP_TOKEN_PREFIX):
        return None
    encoded = token[len(_CALC_GROUP_TOKEN_PREFIX):]
    if not encoded:
        return None
    try:
        raw = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        value = json.loads(raw)
    except (ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(value, str) or not value:
        return None
    return CalculatedGroupKey(value)


def is_reserved_calc_group_reference(segments) -> bool:
    """Whether parsed reference segments end in a reserved calculated-group token."""
    if not segments:
        return False
    last = segments[-1]
    return last.kind in ("name", "key") and decode_calc_group_token(last.text) is not None


def is_plain_member_reference(segments) -> bool:
    """Whether parsed reference segments form an untyped plain name reference.

    Excludes measures, explicit key segments (``.&[...]``), typed scalar tokens,
    reserved calculated-group tokens, and the synthetic ``All`` member.
    """
    if len(segments) < 3:
        return False
    if segments[0].text.casefold() == "measures":
        return False
    if any(seg.kind != "name" for seg in segments):
        return False
    tail = segments[-1].text
    if tail.startswith(_TYPED_KEY_PREFIX) or is_all_member_token(tail):
        return False
    return True


def calc_group_reference_path(segments) -> tuple[tuple[str, str, bool], ...]:
    """Normalize a parsed member reference's segments for declaration lookup.

    A reserved calculated-group wire reference resolves to the declared
    ``WITH MEMBER`` path (ignoring wire/internal case) while discarding
    multi-level ancestor keys; callers that need the selected occurrence's
    full coordinate must also inspect the parsed key path. Source key
    references such as ``.&[A]`` or typed text tokens remain distinct.
    """
    if not segments:
        return ()
    last = segments[-1]
    group = decode_calc_group_token(last.text) if last.kind in ("name", "key") else None
    if group is not None:
        if last.kind == "name":
            prefix = segments[:-1]
        else:
            prefix = []
            for seg in segments:
                if seg.kind != "name":
                    break
                prefix.append(seg)
        if prefix:
            return tuple(
                (seg.kind, seg.text.casefold(), seg.dotted) for seg in prefix
            ) + (("name", group.identity_key, True),)
    return tuple((seg.kind, seg.text.casefold(), seg.dotted) for seg in segments)


def calc_group_declared_path(path: tuple) -> tuple:
    """A calculated group's declared path as its reserved unique name spells it.

    Excel declares a group below the All member (``[D].[H].[All].[Group]``); the
    reserved unique name addresses the same group as ``[D].[H].[<token>]``.
    """
    if len(path) == 4 and path[2][:2] == ("name", "all"):
        return path[:2] + path[3:]
    return path


def _decode_typed_scalar(token: str) -> Any:
    """Decode a current or saved v1 member key; legacy strings pass through."""
    return decode_member_key_token(token)


def escape_mdx_bracket(name: str) -> str:
    """Escape a literal closing bracket in an MDX identifier."""
    return name.replace("]", "]]")


def escape_member_key(key: Any, *, for_unique_name: bool = False) -> str:
    """Escape a raw key (and type-tag ambiguous scalars) in a bracket segment."""
    if isinstance(key, CalculatedGroupKey):
        return escape_mdx_bracket(encode_calc_group_token(key))
    return escape_mdx_bracket(encode_member_key_token(key, for_unique_name=for_unique_name))


def unescape_member_key(key: str) -> Any:
    """Reverse bracket escaping and any typed scalar encoding."""
    unescaped = key.replace("]]", "]")
    group = decode_calc_group_token(unescaped)
    if group is not None:
        return group
    return _decode_typed_scalar(unescaped)


def qualify_member_uname(
    hier_bracket: str,
    level_name: str,
    key_path: list[Any],
) -> str:
    """Build a path-qualified member unique name.

    ``[Cal].[Cal].[Month].&[4]`` is ambiguous — month 4 of 2025 and
    month 4 of 2026 collide, which both confuses MSOLAP member identity
    and causes false tuple deduplication. The SSAS convention carries
    the full ancestor key path: ``[Cal].[Cal].[Month].&[2025]&[4]``.

    Keys containing ``]`` are escaped as ``]]`` so the emitted uname
    round-trips through :func:`parse_member_keys` (Bug-1052). Bug-6746: the
    ``level_name`` body is escaped the same way (``hier_bracket`` is already an
    emitted, escaped bracket expression).
    """
    return f"{hier_bracket}.[{escape_mdx_bracket(level_name)}].{_key_path_text(key_path)}"


def member_key_reference(hier_bracket: str, key_path: list[Any]) -> str:
    """Address one member of a hierarchy by its typed key path, no level named.

    ``[Dim].[Hier].&[k1]&[k2]``: the key segments are the ones
    :func:`qualify_member_uname` writes, so a date, number or text key keeps
    its type when the reference is read back.
    """
    if not key_path:
        raise ValueError("A member key reference requires a non-empty key path")
    return f"{hier_bracket}.{_key_path_text(key_path)}"


def _key_path_text(key_path: list[Any]) -> str:
    return "".join(f"&[{escape_member_key(k, for_unique_name=True)}]" for k in key_path)


def canonical_member_uname(
    hier_bracket: str,
    level_name: str,
    key_path: list[Any],
    *,
    is_multi_level: bool,
) -> str:
    """Build the one wire identity used by DISCOVER and every Execute path.

    A flat attribute has one data level and uses ``[Dim].[Hier].[key]``.
    Ordinary text retains its spelling. Reserved text spellings and non-text
    keys carry a type tag. All-like source keys use ``[Dim].[Hier].&[key]`` to stay
    distinct from the synthetic ``[Dim].[Hier].[All]`` member. Adding the
    redundant level plus ``&[key]`` only on a subtotal axis gives ordinary
    members two identities and corrupts Excel's saved PivotCache (Bug-9789).

    A multi-level hierarchy needs the level and full ancestor key path to keep
    equal leaf keys under different parents distinct.  ``key_path`` must not be
    empty: emitting a regular member with no stable key would make its identity
    ambiguous, so fail before a malformed response reaches a client.
    """
    if not key_path:
        raise ValueError("A regular XMLA member requires a non-empty key path")
    if not is_multi_level:
        leaf = key_path[-1]
        if isinstance(leaf, CalculatedGroupKey):
            return f"{hier_bracket}.[{encode_calc_group_token(leaf)}]"
        return f"{hier_bracket}.{flat_member_name_tail(leaf)}"
    # Unique names encode identity, not presentation/source formatting. JSONB
    # numeric equality treats 1 and 1.0 (including nested values) as one key.
    key_path = [
        canonical_jsonb_identity_value(value)
        if isinstance(value, (Decimal, list, dict)) else value
        for value in key_path
    ]
    return qualify_member_uname(hier_bracket, level_name, key_path)


def synthetic_all_member_uname(hier_bracket: str) -> str:
    """Return the sole canonical unique name for a hierarchy's All member."""
    return f"{hier_bracket}.[All]"


def data_member_name(key: Any, caption: str, *, is_multi_level: bool) -> str:
    """The Discover and Execute presentation name of a regular member."""
    if not is_multi_level:
        return str(caption)
    if key is None:
        return ""
    if key is JSON_NULL_MEMBER or isinstance(key, (dict, list)):
        return serialize_jsonb_value(key)
    return str(key)


# Bug-10154: the ONE unique name of the Measures dimension's single level. SSAS
# publishes it as ``[Measures].[MeasuresLevel]`` in MDSCHEMA_LEVELS, in every
# cellset ``LName`` and as ``<measure>.Level.UniqueName``; Excel's CUBE functions
# read the last one back from their member probe. Every producer uses this value.
MEASURES_LEVEL_UNIQUE_NAME = "[Measures].[MeasuresLevel]"


def synthetic_all_member_metadata(
    hier_bracket: str,
    dimension_name: str,
    *,
    children_cardinality: int = 0,
    member_ordinal: int = 0,
    caption: str | None = None,
) -> dict[str, Any]:
    """Build complete metadata for the synthetic hierarchy All member.

    MDSCHEMA_MEMBERS and Execute both consume this producer.  Keeping the
    caption, level, type, parent, and child count together prevents one
    response path from emitting a plausible but incompatible All dictionary.

    ``caption`` is presentation only. Unique name, member name, and key stay
    ``All``. The default ``All {dimension_name}`` is the non-Excel contract.
    Excel standalone flats pass ``All`` so nested blank subtotal rows do not
    show the technical field name (Bug-9772 member-caption leftover).
    """
    try:
        child_count = max(int(children_cardinality), 0)
    except (TypeError, ValueError):
        child_count = 0
    return {
        "hierarchy": hier_bracket,
        "uname": synthetic_all_member_uname(hier_bracket),
        "name": "All",
        "key": "All",
        "value": "All",
        "caption": caption if caption is not None else f"All {dimension_name}",
        "lname": f"{hier_bracket}.[(All)]",
        "lnum": "0",
        # XMLA defines the parent of a root member as NULL, not an empty
        # unique name.  DISCOVER omits this optional rowset value and Execute
        # serialises it as xsi:nil so MSOLAP cannot cache an empty member ID.
        "parent": None,
        "has_children": child_count > 0,
        "member_type": 2,
        "member_ordinal": member_ordinal,
        "children_cardinality": child_count,
    }


def member_uname_has_typed_key(uname: str | None) -> bool:
    """Whether a parsed member reference carries an explicit typed key.

    Canonical flat identities encode the key in a bare bracket token while
    hierarchy paths use ``&[...]`` segments. Parse both accepted grammars
    instead of recognizing only the latter's surface spelling.
    """
    return any(member_uname_typed_key_mask(uname))


def member_uname_typed_key_mask(uname: str | None) -> tuple[bool, ...]:
    """Identify which key segments carry explicit type tags."""
    if not uname:
        return ()
    hierarchy, level, grammar, key_path = parse_member_uname(uname)
    if grammar != "key" or not key_path:
        return ()
    tail = uname.strip()[len(hierarchy) + 1:]
    if level is not None:
        tail = _CANONICAL_TAIL_RE.match(tail).group(2)
    if tail.startswith("&"):
        return tuple(token.startswith(_TYPED_KEY_PREFIX) for token in _KEY_SEGMENT_RE.findall(tail))
    return (tail.startswith(f"[{_TYPED_KEY_PREFIX}"),)


def parse_member_keys(keys_text: str) -> list[Any]:
    """Parse the key-path portion of a member reference.

    Returns the ancestor-first key list for ``&[k0]&[k1]...`` input,
    a one-element list for the caption form ``[member]``, and an empty
    list when nothing parses. Whitespace surrounding the complete wire
    fragment is syntax; whitespace inside a bracket is key content and is
    preserved. This distinction is required for member identities whose raw
    keys intentionally begin or end with spaces.
    """
    if not keys_text:
        return []
    wire_text = keys_text.strip()
    keys = [unescape_member_key(k) for k in _KEY_SEGMENT_RE.findall(wire_text)]
    if keys:
        return keys
    m = _CAPTION_RE.match(wire_text)
    if m:
        return [unescape_member_key(m.group(1))]
    return []


def deepest_member_key(keys_text: str) -> Any | None:
    """The key of the named level itself — the last segment of the path."""
    keys = parse_member_keys(keys_text)
    return keys[-1] if keys else None


# ---------------------------------------------------------------------------
# Full member-unique-name parser + canonical matcher (Bug-3617 Phase 1)
# ---------------------------------------------------------------------------
#
# One parser for every MEMBER_UNIQUE_NAME grammar, returning a structured
# decomposition the matcher uses. The matcher (``member_filter_matches``)
# replaces the scattered ``mem_uname == member_filter`` caption-equality checks
# with a grammar-aware comparison that accepts BOTH the canonical key form and
# the legacy caption form on input — so a client echoing back either grammar
# resolves correctly (the round-trip the naive Option A broke).

# A parsed member reference. ``grammar`` is one of:
#   "key"     — path-qualified ``[Dim].[Hier].[Level].&[k0]...&[kn]``
#   "caption" — legacy untagged flat key or caption (single token, no ancestors)
#   "all"     — the ``(All)`` member ``[Dim].[Hier].[All]`` / ``[(All)]``
#   "measure" — ``[Measures].[name]``
#   "invalid" — unparseable
ParsedMemberName = tuple  # (hier_bracket, level_name|None, grammar, key_path)
FlatMemberLevels = Mapping[str, frozenset[str]]

_HIER_BRACKET_RE = re.compile(
    rf'^(\[{_BRACKET_BODY}+\]\.\[{_BRACKET_BODY}+\])\.(.+)$'
)
# Canonical tail: ``[Level].&[k0]&[k1]...``
_CANONICAL_TAIL_RE = re.compile(
    rf'^\[({_BRACKET_BODY}+)\]\.({KEY_PATH})$'
)
# Legacy key-only tail: ``&[k0]&[k1]...``. Excel still emits this form for
# flat hierarchy members in DrilldownMember and slicer requests. It is a key
# grammar, not a caption grammar, so key whitespace and parentheses are data.
_KEY_ONLY_TAIL_RE = re.compile(rf'^({KEY_PATH})$')
# Bare-bracket tail: ``[Member]`` (caption / All).
_BARE_TAIL_RE = re.compile(rf'^\[({_BRACKET_BODY}+)\]$')


def parse_member_uname(uname: str | None) -> ParsedMemberName:
    """Decompose any MEMBER_UNIQUE_NAME into ``(hier_bracket, level_name, grammar,
    key_path)``.

    - ``[Measures].[x]``                       -> ("[Measures]", None, "measure", ["x"])
    - ``[D].[H].[Level].&[2025]&[4]``          -> ("[D].[H]", "Level", "key", ["2025","4"])
    - ``[D].[H].[4]``                          -> ("[D].[H]", None, "caption", ["4"])
    - ``[D].[H].[All]`` / ``[D].[H].[(All)]``  -> ("[D].[H]", None, "all", [])
    - anything else                            -> ("", None, "invalid", [])

    Keys are unescaped (``]]`` -> ``]``). This is the single entry point for
    consuming a member reference — never re-derive the grammar ad hoc.
    """
    if not uname:
        return ("", None, "invalid", [])
    text = uname.strip()

    # Measures: [Measures].[name]
    m_meas = re.match(rf'^\[Measures\]\.\[({_BRACKET_BODY}+)\]$', text, re.IGNORECASE)
    if m_meas:
        return ("[Measures]", None, "measure", [m_meas.group(1).replace("]]", "]")])

    m = _HIER_BRACKET_RE.match(text)
    if not m:
        return ("", None, "invalid", [])
    hier_bracket = m.group(1)
    tail = m.group(2)

    m_canon = _CANONICAL_TAIL_RE.match(tail)
    if m_canon:
        level_name = m_canon.group(1).replace("]]", "]")
        key_path = parse_member_keys(m_canon.group(2))
        return (hier_bracket, level_name, "key", key_path)

    m_key_only = _KEY_ONLY_TAIL_RE.match(tail)
    if m_key_only:
        return (hier_bracket, None, "key", parse_member_keys(m_key_only.group(1)))

    m_bare = _BARE_TAIL_RE.match(tail)
    if m_bare:
        wire_token = m_bare.group(1)
        token = unescape_member_key(wire_token)
        if is_all_member_token(token):
            return (hier_bracket, None, "all", [])
        grammar = "key" if wire_token.startswith(_TYPED_KEY_PREFIX) else "caption"
        return (hier_bracket, None, grammar, [token])

    return ("", None, "invalid", [])


def level_name_from_uname(level_uname: str, hierarchy: str) -> str | None:
    """Read a level's metadata name without applying the member-key codec."""
    prefix = hierarchy + "."
    if level_uname.casefold().startswith(prefix.casefold()):
        return first_bracket_body(level_uname[len(prefix):])
    return None


def member_filter_matches(
    member_filter: str | None,
    *,
    candidate_hier_bracket: str,
    candidate_level_name: str | None,
    candidate_key_path: list[Any],
    candidate_caption: str | None = None,
    resolved_filter_key_path: list[Any] | tuple[Any, ...] | None = None,
) -> bool:
    """Does an inbound ``MEMBER_UNIQUE_NAME`` restriction match a candidate member?

    Dual-grammar (Bug-3617 Phase 1):

    - **Canonical input** (``grammar == "key"``): EXACT member match — the
      hierarchy, the level (when the candidate level is known), and the FULL
      ancestor key path must all be equal. This disambiguates month-4-of-2025
      from month-4-of-2026.
    - **Flat/name input** (the historical ``grammar == "caption"`` parser tag):
      match when the single inbound token equals the candidate's deepest key.
      When a caller supplies a resolved path, compare that exact identity.
      Otherwise this predicate only tests one candidate. The caller must
      resolve ambiguity across the visible domain.

    ``None``/empty filter does not match here (callers treat "no filter" as
    "emit all" before reaching this).
    """
    if not member_filter:
        return False
    hier_bracket, level_name, grammar, key_path = parse_member_uname(member_filter)
    if grammar in ("invalid", "all", "measure"):
        return False
    # Hierarchy and level are metadata identifiers; source keys and their
    # ancestor path remain exact and case-sensitive below.
    if hier_bracket.casefold() != candidate_hier_bracket.casefold():
        return False

    if grammar == "key" or resolved_filter_key_path is not None:
        if (
            candidate_level_name is not None
            and level_name is not None
            and level_name.casefold() != candidate_level_name.casefold()
        ):
            return False
        return member_key_paths_equal(
            key_path if resolved_filter_key_path is None else resolved_filter_key_path,
            candidate_key_path,
        )

    # caption fallback: single token vs candidate caption or deepest key
    token = key_path[0] if key_path else None
    if token is None:
        return False
    deepest = candidate_key_path[-1] if candidate_key_path else None
    return token == candidate_caption or token == deepest


def member_key_identity(value: Any) -> tuple[type, Any]:
    from shared.typed_member_ref import canonical_jsonb_identity_value

    if isinstance(value, CalculatedGroupKey):
        return CalculatedGroupKey, value.identity_key
    if isinstance(value, bool):
        return bool, value
    if isinstance(value, (int, Decimal)):
        canonical = canonical_jsonb_identity_value(value)
        return type(canonical), canonical
    if isinstance(value, (list, dict)):
        # JSONB object equality ignores insertion order and numeric formatting.
        normalized = serialize_jsonb_value(canonical_jsonb_identity_value(value))
        return type(value), normalized
    try:
        hash(value)
        normalized = value
    except TypeError:
        normalized = repr(value)
    return type(value), normalized


def member_key_path_identity(keys: list[Any] | tuple[Any, ...]) -> tuple[tuple[type, Any], ...]:
    return tuple(member_key_identity(key) for key in keys)


def member_reference_identity(
    member: str, flat_levels: FlatMemberLevels | None = None,
) -> tuple | None:
    """Identity of an MDX member, using the caller's known single-level hierarchies."""
    hierarchy, level, grammar, keys = parse_member_uname(member)
    hierarchy = hierarchy.casefold()
    if grammar == "measure":
        return (hierarchy, None, (keys[0].casefold(),))
    if grammar == "invalid":
        return None
    level = (level or "").casefold()
    if flat_levels and len(keys) == 1 and level in flat_levels.get(hierarchy, ()):
        level = ""
    return (hierarchy, level, member_key_path_identity(keys))


def member_key_paths_equal(left: list[Any] | tuple[Any, ...], right: list[Any] | tuple[Any, ...]) -> bool:
    return len(left) == len(right) and all(
        member_key_identity(a) == member_key_identity(b) for a, b in zip(left, right)
    )


def member_key_prefix_matches(path: list[Any] | tuple[Any, ...], prefix: list[Any] | tuple[Any, ...]) -> bool:
    return len(path) >= len(prefix) and member_key_paths_equal(path[:len(prefix)], prefix)


class UnresolvedMemberKeyPath(ValueError):
    """A required member coordinate was absent from the visible domain."""


class AmbiguousMemberKeyPath(ValueError):
    """A legacy key matches multiple visible coordinates."""


def _legacy_key_spelling(key: Any) -> str | None:
    # SQL NULL and calculated groups have typed identities, not legacy text keys.
    return None if key is None or isinstance(key, CalculatedGroupKey) else str(key)


def _same_legacy_spelling(value: Any, key: str) -> bool:
    return _legacy_key_spelling(value) == key


def _same_legacy_number(value: Any, key: str) -> bool:
    """Compare a number member by value. Text members stay distinct by spelling."""
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return _same_legacy_spelling(value, key)
    try:
        return Decimal(str(value)) == Decimal(key)
    except ArithmeticError:
        return False


def is_unshared_flat_name(spelling: Any) -> bool:
    """Whether the shared flat-name producer publishes this text without a tag."""
    return isinstance(spelling, str) and flat_member_name_tail(spelling) == f"[{spelling.replace(']', ']]')}]"


class LegacyMemberIndex[Member: Hashable]:
    """Index key spellings and captions from one governed member domain."""

    def __init__(self) -> None:
        self._keys: dict[str, list[Member]] = {}
        self._published_names: dict[str, list[Member]] = {}
        self._captions: dict[str, list[Member]] = {}
        self._local_timestamps: dict[datetime, list[Member]] = {}
        self._numbers: dict[Decimal, list[Member]] = {}

    def add(self, member: Member, key: Any, caption: str | None, *, flat: bool = False) -> None:
        if isinstance(key, CalculatedGroupKey):
            return
        spelling = _legacy_key_spelling(key)
        if spelling is not None:
            self._keys.setdefault(spelling, []).append(member)
        if flat and is_unshared_flat_name(key):
            self._published_names.setdefault(key, []).append(member)
        if caption is not None:
            self._captions.setdefault(caption, []).append(member)
        if isinstance(key, datetime) and key.utcoffset() is not None:
            self._local_timestamps.setdefault(key.replace(tzinfo=None), []).append(member)
        if isinstance(key, (int, float, Decimal)) and not isinstance(key, bool):
            number = Decimal(str(key))
            if number.is_finite():
                self._numbers.setdefault(number, []).append(member)

    def matches(self, spelling: str, *, include_captions: bool = False) -> list[Member]:
        keys = self._keys.get(spelling, [])
        if not include_captions:
            return keys
        return list(dict.fromkeys([*keys, *self._captions.get(spelling, [])]))

    def name_matches(self, spelling: str) -> list[Member]:
        """Members a name-form spelling ``[Hier].[spelling]`` can denote.

        An ordinary published flat name resolves to its text key ahead of
        another member's equal caption. Reserved spellings remain legacy
        input and must match exactly one visible key or caption.
        """
        published = self._published_names.get(spelling, [])
        if len(published) == 1 and self._keys.get(spelling) == published:
            return published
        return self.matches(spelling, include_captions=True)

    def resolve_caption(self, caption: str, *, prefer_text_key: bool = False) -> Member:
        """Resolve one visible identity across display captions and key spellings."""
        matches = (
            self.name_matches(caption)
            if prefer_text_key
            else self.matches(caption, include_captions=True)
        )
        if len(matches) > 1:
            raise AmbiguousMemberKeyPath("A legacy member caption is ambiguous. Use the typed unique name.")
        if not matches:
            raise UnresolvedMemberKeyPath(
                f"The member '{caption}' could not be resolved. Check that a member with this name exists, "
                "or remove it from the statement."
            )
        return matches[0]

    def _local_timestamp_matches(self, spelling: str) -> list[Member]:
        """Members whose source-local timestamp a saved key spells."""
        if not self._local_timestamps or len(spelling) <= 10:
            return []
        try:
            local = datetime.fromisoformat(spelling)
        except ValueError:
            return []
        return self._local_timestamps.get(local, []) if local.utcoffset() is None else []

    def _number_matches(self, spelling: str) -> list[Member]:
        # As in ``resolve_legacy_member_key_path``: 2.50 names the number 2.5
        # when no member has exactly this spelling.
        if not self._numbers:
            return []
        try:
            number = Decimal(spelling)
        except ArithmeticError:
            return []
        return self._numbers.get(number, []) if number.is_finite() else []

    def candidates(self, spelling: str) -> list[Member]:
        """Every member any resolver of this index could consider for *spelling*."""
        return list(dict.fromkeys([
            *self.matches(spelling, include_captions=True),
            *self._local_timestamp_matches(spelling),
            *self._number_matches(spelling),
        ]))

    def resolve_key(self, spelling: str) -> Member:
        """Resolve a saved key, including an original source-local timestamp."""
        matches = list(dict.fromkeys([
            *self.matches(spelling), *self._local_timestamp_matches(spelling),
        ])) or self._number_matches(spelling)
        if len(matches) > 1:
            raise AmbiguousMemberKeyPath("A legacy member key is ambiguous. Use the typed unique name.")
        if not matches:
            raise UnresolvedMemberKeyPath(_unresolved_key_message([spelling]))
        return matches[0]


def _unresolved_key_message(path: list[Any] | tuple[Any, ...]) -> str:
    return (
        f"The member key '{', '.join(map(str, path))}' could not be resolved. Check that a member with this key "
        "exists, or remove it from the statement."
    )


def resolve_legacy_member_key_path(
    path: list[Any] | tuple[Any, ...],
    domains: list[list[Any]] | None = None,
    *,
    level_name: str | None = None,
    level_names: list[str] | None = None,
    expected_prefix: list[Any] | tuple[Any, ...] | None = None,
    row_paths: list[tuple[Any, ...]] | None = None,
    require_match: bool = False,
    typed_key_mask: tuple[bool, ...] = (),
) -> tuple[Any, ...]:
    """Resolve an untyped saved member path only at an unambiguous source coordinate.

    Row paths retain parent relationships when a key spelling has several types.
    The optional mask keeps explicitly typed segments exact within a legacy path.
    Level domains serve callers that only have independent source values.
    """
    domain_count = len(row_paths[0]) if row_paths else len(domains or [])
    offsets: list[int] | range = []
    if level_name and level_names:
        matched = next((i for i, name in enumerate(level_names)
                        if str(name).casefold() == str(level_name).casefold()), None)
        if matched is not None:
            offsets = [max(0, matched - len(path) + 1)]
    if not offsets:
        offsets = range(max(0, domain_count - len(path) + 1))
    resolved_at_coordinates: list[tuple[Any, ...]] = []
    # The source compares numbers by value, so 2.5 selects a stored 2.50. The
    # exact spelling wins; the value decides only when no spelling matches.
    for same_key in (_same_legacy_spelling, _same_legacy_number):
        if resolved_at_coordinates:
            break
        for offset in offsets:
            if row_paths is not None:
                candidates = {
                    tuple(member_key_identity(value) for value in candidate[:offset + len(path)]):
                    tuple(candidate[:offset + len(path)])
                    for candidate in row_paths
                    if len(candidate) >= offset + len(path)
                    and all(
                        member_key_identity(value) == member_key_identity(key)
                        if typed_key_mask and typed_key_mask[index]
                        else isinstance(key, str) and same_key(value, key)
                        for index, (value, key) in enumerate(zip(candidate[offset:offset + len(path)], path))
                    )
                }
                resolved_at_coordinates.extend(
                    candidate for candidate in candidates.values()
                    if expected_prefix is None or member_key_prefix_matches(expected_prefix, candidate)
                )
                continue
            resolved = []
            for position, key in enumerate(path):
                domain_index = offset + position
                if not isinstance(key, str) or domains is None or domain_index >= len(domains):
                    break
                candidates = {member_key_identity(value): value
                              for value in domains[domain_index] if same_key(value, key)}
                if len(candidates) > 1:
                    raise AmbiguousMemberKeyPath(
                        "A legacy member key is ambiguous across source key types. Use the typed unique name."
                    )
                if not candidates:
                    break
                resolved.append(next(iter(candidates.values())))
            else:
                candidate_path = tuple(resolved)
                if expected_prefix is None or member_key_prefix_matches(expected_prefix, candidate_path):
                    resolved_at_coordinates.append(candidate_path)
    if len(resolved_at_coordinates) > 1:
        raise AmbiguousMemberKeyPath(
            "A legacy member key is ambiguous across hierarchy coordinates. Use the typed unique name."
        )
    if require_match and not resolved_at_coordinates:
        raise UnresolvedMemberKeyPath(_unresolved_key_message(path))
    return resolved_at_coordinates[0] if resolved_at_coordinates else tuple(path)


# ---------------------------------------------------------------------------
# DISCOVER <-> Execute canonical identity and compatibility mapping
# ---------------------------------------------------------------------------
#
# Two member-unique-name grammars are supported, selected by hierarchy shape:
#
#   A FLAT, one-data-level hierarchy uses the NAME form
#   ``[Dim].[Hier].[<member key>]``. The bracket token is the stable key, never
#   the display caption: a text key is written as it is, and only a non-text
#   or blank key carries its type tag. DISCOVER, plain Execute and subtotal
#   Execute all emit this same identity.
#
#   A MULTI-LEVEL hierarchy uses the PATH-QUALIFIED key form
#   ``[Dim].[Hier].[<level>].&[k0]&[k1]...`` so two members with equal captions
#   at the same level but different ancestors stay distinct (month 4 of 2025 vs
#   2026). DISCOVER and every Execute path emit this same identity.
#
# ``canonical_member_uname`` owns that producer decision. The conversion
# functions below remain only for legacy inbound/client compatibility; server
# producers must never use them to publish two identities for one member.


def build_parent_index(
    members_by_level: dict[int, list[dict]],
) -> dict[int, dict[str, str]]:
    """Per-level ``member name -> parent name`` lookup (Bug-9865).

    ``ancestor_key_path_from_parent_chain`` used to find each ancestor by
    scanning the whole level, which makes a whole-hierarchy DISCOVER quadratic
    in the member count. Callers that resolve MANY members over the SAME
    ``members_by_level`` build this index once and pass it in.

    First occurrence wins, exactly as the linear scan's ``break`` did, so a
    duplicated member name resolves to the same parent as before.
    """
    return {
        level_idx: _level_parent_lookup(members)
        for level_idx, members in members_by_level.items()
    }


def _level_parent_lookup(members: list[dict]) -> dict[str, str]:
    """``member name -> parent name`` for one level; first occurrence wins."""
    lookup: dict[str, str] = {}
    for mem in members:
        key = str(mem.get("name", ""))
        if key not in lookup:
            lookup[key] = str(mem.get("parent") or "")
    return lookup


def ancestor_key_path_from_parent_chain(
    member_name: str,
    level_idx: int,
    parent_name: str,
    members_by_level: dict[int, list[dict]],
    *,
    parent_index: dict[int, dict[str, str]] | None = None,
) -> list[str]:
    """Ancestor-first key path for a member, walked from a DISCOVER parent chain.

    DISCOVER (MDSCHEMA_MEMBERS) carries only each member's immediate ``parent``
    name. To map a discovered member to its path-qualified Execute identity the
    full ancestor key path is needed, so this walks up the ``members_by_level``
    parent links and returns ``[root_key, ..., member_name]`` (ending with the
    member itself). Stops early if the chain breaks.

    ``parent_index`` is the ``build_parent_index`` result for the SAME
    ``members_by_level``; supply it when resolving many members so each hop is a
    dict lookup instead of a level scan (Bug-9865). Omitting it keeps the
    previous behaviour, building only the levels this one walk touches.
    """
    index: dict[int, dict[str, str]] = {} if parent_index is None else parent_index
    path = [member_name]
    cur_parent = parent_name
    for lvl in range(level_idx - 1, -1, -1):
        if not cur_parent:
            break
        path.append(cur_parent)
        lookup = index.get(lvl)
        if lookup is None:
            # No index supplied (or this level was absent from it): build the
            # one level this hop needs, memoised for the rest of the walk.
            lookup = _level_parent_lookup(members_by_level.get(lvl, []))
            index[lvl] = lookup
        cur_parent = lookup.get(cur_parent, "")
    path.reverse()
    return path


def execute_uname_to_caption(execute_uname: str) -> str | None:
    """DEPRECATED (Bug-3617 Phase 4). Client reconciliation is no longer needed.

    The gateway now emits ONE canonical member unique name in BOTH DISCOVER and
    Execute (Phase 2), so DISCOVER and Execute strings are already identical for
    multi-level hierarchies — there is nothing to reconcile. Retained as a thin,
    documented compatibility wrapper for any external client still calling it;
    will be removed once external retirement is agreed. New code must not use it.

    Map a path-qualified Execute uname to its DISCOVER caption-form uname.
    ``[Cal].[Cal].[Month].&[2025]&[4]`` -> ``[Cal].[Cal].[4]`` (the caption is
    the deepest key). Returns ``None`` when *execute_uname* is not in the
    path-qualified key grammar (already caption form, or unparseable).
    """
    m = re.match(
        rf'^(\[{_BRACKET_BODY}+\]\.\[{_BRACKET_BODY}+\])\.'
        rf'\[{_BRACKET_BODY}+\]\.({KEY_PATH})$',
        execute_uname,
    )
    if not m:
        return None
    hier_bracket = m.group(1)
    deepest = deepest_member_key(m.group(2))
    if deepest is None:
        return None
    return f"{hier_bracket}.[{escape_member_key(deepest)}]"


def caption_uname_to_execute(
    caption_uname: str,
    level_name: str,
    key_path: list[str],
) -> str | None:
    """DEPRECATED (Bug-3617 Phase 4). Client reconciliation is no longer needed —
    DISCOVER and Execute now emit one canonical uname (Phase 2). Retained as a
    thin compatibility wrapper until external retirement is agreed; new code must
    not use it. (Note: ``ancestor_key_path_from_parent_chain`` is NOT deprecated —
    it is now core to the gateway's own canonical-path resolution.)

    Map a DISCOVER caption-form uname to its path-qualified Execute uname.
    The caption form carries no ancestor context, so the caller supplies the
    member's *level_name* and ancestor-first *key_path* (resolved from the
    DISCOVER parent chain). ``[Cal].[Cal].[4]`` + ``Month`` + ``["2025","4"]``
    -> ``[Cal].[Cal].[Month].&[2025]&[4]``. Returns ``None`` when *caption_uname*
    is not a ``[Dim].[Hier].[member]`` reference.
    """
    m = re.match(
        rf'^(\[{_BRACKET_BODY}+\]\.\[{_BRACKET_BODY}+\])\.\[{_BRACKET_BODY}+\]$',
        caption_uname,
    )
    if not m or not key_path:
        return None
    return qualify_member_uname(m.group(1), level_name, key_path)
