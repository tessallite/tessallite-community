"""Type coercion and allowed values for model parameter authoring and resolution."""
from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal, DecimalException
from typing import Any

from shared.semantic.pg_numeric import NumericError, numeric_checked, numeric_to_decimal


class ParameterError(ValueError):
    """Raised when a parameter cannot be resolved or its value is invalid.

    Callers translate this value error at their own API boundary.
    """


def enforce_allowed_values(
    param_type: str, value: Any, allowed_values: Any, name: str
) -> None:
    """Reject a resolved value that is not in the modeler's declared
    ``allowed_values`` list (F-029-02).

    Governance check, fail-closed: when a parameter declares an allowed list,
    the resolved value must be a member. For ``multi_value`` every element must
    be a member. Comparison is type-normalised — each allowed entry is coerced
    through the same scalar logic as the parameter's element type so that a
    declared ``[10, 20]`` matches a coerced numeric ``10`` and a declared
    ``["EMEA"]`` matches a coerced string, never failing on a ``"10"`` vs ``10``
    spelling mismatch. An empty or absent list imposes no restriction.
    """
    if not allowed_values:
        return
    if not isinstance(allowed_values, list):
        # Malformed governance config — treat as no restriction rather than
        # locking every value out, but this shape is rejected at create time.
        return
    if param_type == "date_range":
        # A date_range resolves to a {from,to} object, not a discrete value;
        # an allowed-values whitelist has no meaning for it. Skip enforcement.
        return

    # The element type for membership: multi_value members are scalars, so
    # normalise against the implied element type rather than the list type.
    element_type = "string" if param_type == "multi_value" else param_type

    def _norm(v: Any) -> Any:
        try:
            return coerce_parameter_value(element_type, v, name)
        except ParameterError:
            # An allowed entry that cannot be coerced to the element type can
            # never match a coerced value; drop it from the comparison set.
            return _SENTINEL

    allowed_set = {_norm(a) for a in allowed_values}
    allowed_set.discard(_SENTINEL)

    values = value if isinstance(value, list) else [value]
    for item in values:
        if item not in allowed_set:
            raise ParameterError(
                f"Parameter '{name}' value {item!r} is not one of the "
                f"allowed values {sorted(map(repr, allowed_values))}"
            )


_SENTINEL = object()


def coerce_parameter_value(param_type: str, value: Any, name: str) -> Any:
    """Coerce a value to the declared parameter type.

    Coercion is strict and keyed off the declared ``param_type`` only — the
    runtime value is never re-inferred. This keeps the declared type the
    single source of truth at both resolve and substitute time.
    """
    if param_type == "string":
        return str(value)
    elif param_type == "number":
        if not isinstance(value, bool) and isinstance(value, (int, float, str)):
            try:
                if isinstance(value, str):
                    try:
                        return int(value)
                    except ValueError:
                        pass
                elif isinstance(value, int):
                    return value
                exact = numeric_checked(numeric_to_decimal(value))
                if exact is not None:
                    return exact if exact else Decimal("0.0")
            except (DecimalException, NumericError, ValueError):
                pass
        raise ParameterError(f"Parameter '{name}' expects a number, got {value!r}")
    elif param_type == "boolean":
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            # Bug-5890: this used to be `value.lower() in ("true", "1",
            # "yes")`, so ANY other string -- including a typo like "maybe"
            # or a genuinely invalid value -- silently coerced to False. A
            # mistyped persona default, session variable, or model default
            # then produced a valid-looking but wrong filtered result
            # instead of a clear error. Use a closed token set in both
            # directions and reject anything else loudly.
            normalized = value.strip().lower()
            if normalized in ("true", "1", "yes"):
                return True
            if normalized in ("false", "0", "no"):
                return False
            raise ParameterError(
                f"Parameter '{name}' expects a boolean, got {value!r} "
                "(accepted: true/false, 1/0, yes/no)"
            )
        # Bug-7439: the remaining branch used to be ``return bool(value)``, so a
        # non-string, non-boolean value took Python truthiness: ``2`` became
        # True and ``[]`` became False. A persona default or model default of
        # the wrong shape then silently enabled or inverted a row filter and the
        # user saw a plausible but wrong result set. Same closed-token stance as
        # the string branch above — reject loudly instead.
        raise ParameterError(
            f"Parameter '{name}' expects a boolean, got {type(value).__name__} "
            f"{value!r} (accepted: a real boolean, or true/false, 1/0, yes/no)"
        )
    elif param_type == "multi_value":
        if isinstance(value, list):
            # A list arrives from a persona default or a JSON body. Its elements
            # were previously passed straight through to the renderer, so a dict
            # or nested list became ``str(obj)`` inside a SQL literal — a filter
            # member that matches nothing, silently. Validate here too.
            members = list(value)
        elif isinstance(value, str):
            members = _decode_multi_value_string(value, name)
        else:
            members = [value]
        if not members:
            # Bug-7665: an empty multi_value rendered as ``IN ()`` — a syntax
            # error surfaced to the user as an unrelated database message. There
            # is no correct SQL for "filter on no members", so reject it at the
            # parameter boundary where the message can name the parameter.
            raise ParameterError(
                f"Parameter '{name}' is a multi-value parameter and needs at "
                f"least one value; got an empty list"
            )
        return [_coerce_multi_value_member(m, name) for m in members]
    elif param_type == "date_range":
        if isinstance(value, dict):
            # F-029-02: validate the {from,to} object rather than trusting any
            # two keys — a non-ISO or inverted range is a wrong filter presented
            # as a successful query.
            return _validate_date_range_obj(value, name)
        # Bug-6413: JDBC session variables (``SET app.<name> = '...'``) are
        # always strings, so a date_range set over JDBC arrives as text rather
        # than a {from,to} object and could never be supplied at all. Accept the
        # documented string forms and normalise them to the {from,to} object the
        # rest of the pipeline expects.
        if isinstance(value, str):
            parsed = _parse_date_range_string(value)
            if parsed is not None:
                # F-029-02: even a well-shaped 'a,b' string must have ISO bounds
                # ('banana,pear' -> BETWEEN 'banana' AND 'pear' is a wrong query).
                return _validate_date_range_obj(parsed, name)
        raise ParameterError(
            f"Parameter '{name}' expects a date_range as a {{'from','to'}} object, "
            f"a JSON object with 'from'/'to' keys, or two dates separated by "
            f"',' or '..' (e.g. '2024-01-01,2024-12-31'), got {value!r}"
        )
    return value


def _parse_iso_bound(value: Any, name: str, side: str) -> datetime:
    """F-029-02: parse one date_range bound as an ISO-8601 date or datetime.

    ``datetime.fromisoformat`` (Python 3.11+) accepts both ``YYYY-MM-DD`` and a
    full timestamp and enforces zero-padded ISO, which is exactly the contract we
    want. Returns a ``datetime`` so the two bounds are order-comparable.
    """
    if not isinstance(value, str):
        raise ParameterError(
            f"Parameter '{name}' date_range '{side}' must be an ISO-8601 date "
            f"string (e.g. '2024-01-01'), got {value!r}."
        )
    try:
        return datetime.fromisoformat(value.strip())
    except ValueError:
        raise ParameterError(
            f"Parameter '{name}' date_range '{side}' is not a valid ISO-8601 "
            f"date: {value!r}."
        )


def _validate_date_range_obj(obj: dict[str, Any], name: str) -> dict[str, Any]:
    """F-029-02: validate a ``{from,to}`` date_range object.

    Rejects a missing bound, unexpected extra keys, non-ISO bounds, and an
    inverted (from > to) range. The wire form of each bound is preserved so the
    dialect quoting in ``_render`` is unchanged.
    """
    if "from" not in obj or "to" not in obj:
        raise ParameterError(
            f"Parameter '{name}' date_range requires both 'from' and 'to' keys; "
            f"got keys {sorted(obj.keys())}."
        )
    extra = set(obj) - {"from", "to"}
    if extra:
        raise ParameterError(
            f"Parameter '{name}' date_range has unexpected key(s): "
            f"{', '.join(sorted(extra))}; only 'from' and 'to' are allowed."
        )
    lo = _parse_iso_bound(obj["from"], name, "from")
    hi = _parse_iso_bound(obj["to"], name, "to")
    if (lo.utcoffset() is None) != (hi.utcoffset() is None):
        raise ParameterError(
            f"Parameter '{name}' date_range bounds must both specify a time zone or both omit it"
        )
    if lo > hi:
        raise ParameterError(
            f"Parameter '{name}' date_range is inverted: 'from' ({obj['from']!r}) "
            f"is after 'to' ({obj['to']!r})."
        )
    return obj


def _decode_multi_value_string(value: str, name: str) -> list[Any]:
    """Decode a multi-value parameter supplied as a single string (Bug-8068).

    Every JDBC session variable arrives as a string (``SET app.<name> = '...'``)
    and the gateway forwards it verbatim over a ``dict[str, str]`` wire, so the
    string IS the multi-value wire format. The only encoding was "split on every
    comma", which cannot represent a member that contains a comma: a filter on
    the real member ``New York, NY`` became the two members ``New York`` and
    ``NY`` and the user silently got the wrong rows.

    Two forms are accepted, mirroring how ``date_range`` already accepts both a
    JSON object and a delimited pair:

      * JSON array (lossless, preferred) --
        ``["New York, NY","Paris"]`` -> ``["New York, NY", "Paris"]``
      * legacy comma-separated list (unchanged) -- ``EMEA,APAC``

    A string that opens with ``[`` OR closes with ``]`` is treated as an
    attempted JSON form. If it does not parse as a JSON array it is rejected
    rather than silently comma-split: either delimiter demonstrates that the
    caller attempted the structured encoding, and falling back would
    reintroduce exactly the silent wrong-rows failure this decoder exists to
    remove.
    """
    text = value.strip()
    if text.startswith("[") or text.endswith("]"):
        try:
            decoded = json.loads(text)
        except ValueError as exc:
            raise ParameterError(
                f"Parameter '{name}' looks like a JSON array but is not valid "
                f"JSON ({exc}). Use a JSON array of scalars, e.g. "
                f'\'["New York, NY","Paris"]\', or a plain comma-separated list '
                f"for values that contain no commas."
            ) from exc
        if not isinstance(decoded, list):
            raise ParameterError(
                f"Parameter '{name}' expects a JSON ARRAY of values, got "
                f"{type(decoded).__name__}"
            )
        return decoded
    # Legacy form: split on commas. Unchanged for every value that does not use
    # the JSON encoding, so existing session variables keep working.
    return [v.strip() for v in text.split(",")]


def _coerce_multi_value_member(member: Any, name: str) -> str:
    """Normalise one multi-value member to a string, rejecting non-scalars.

    ``multi_value`` members are discrete filter values whose element type is
    string — ``enforce_allowed_values`` normalises the modeller's declared
    ``allowed_values`` against the same ``"string"`` element type, and the legacy
    comma split always produced strings. Keeping that contract means the two wire
    forms (JSON array and comma list) resolve identically.

    A boolean, null, object, or nested array is not a filter member. Passing one
    through would render ``'True'`` / ``'None'`` / ``"{'a': 1}"`` as a SQL
    literal — a member that matches nothing, with no error anywhere.
    """
    if isinstance(member, bool) or member is None or isinstance(member, (dict, list)):
        raise ParameterError(
            f"Parameter '{name}' multi-value members must be strings or numbers; "
            f"got {type(member).__name__} {member!r}"
        )
    if isinstance(member, str):
        return member
    if isinstance(member, (int, float)):
        # Rendered as a quoted literal exactly as the legacy comma split would
        # have produced for the same text, so ["10"] and [10] filter the same.
        return str(member)
    raise ParameterError(
        f"Parameter '{name}' multi-value members must be strings or numbers; "
        f"got {type(member).__name__} {member!r}"
    )


def _parse_date_range_string(value: str) -> dict[str, Any] | None:
    """Parse a date_range supplied as a session-variable string (Bug-6413).

    Two textual forms are accepted so a date_range parameter can be set over
    JDBC, where every value is a string:

      * JSON object -- ``{"from": "2024-01-01", "to": "2024-12-31"}``
      * a two-date pair separated by ``..`` or ``,`` --
        ``2024-01-01..2024-12-31`` / ``2024-01-01,2024-12-31``

    Returns a ``{"from": ..., "to": ...}`` dict, or ``None`` when the text is
    not a recognised date_range shape (the caller then raises ParameterError).
    """
    text = value.strip()
    if not text:
        return None
    if text.startswith("{"):
        try:
            obj = json.loads(text)
        except ValueError:
            return None
        if isinstance(obj, dict) and "from" in obj and "to" in obj:
            return obj
        return None
    # Delimited two-date form: check ``..`` before ``,`` so an ISO date that
    # contains neither is never mis-split.
    for sep in ("..", ","):
        if sep in text:
            parts = [part.strip() for part in text.split(sep)]
            if len(parts) == 2 and parts[0] and parts[1]:
                return {"from": parts[0], "to": parts[1]}
            return None
    return None
