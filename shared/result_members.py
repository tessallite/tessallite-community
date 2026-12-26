"""Typed member identities and captions shared by answer presentation paths."""
import json
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, time
from typing import Any, TypedDict

from shared.typed_member_ref import (
    UnsupportedMemberKeyType,
    canonical_jsonb_identity_value,
    decode_jsonb_source_value,
    encode_member_key_token,
)


class ResultMember(TypedDict):
    key: str
    label: str


ResultMembers = dict[str, list[ResultMember]]


def member_caption(value: Any) -> str:
    if value is None:
        return "NULL"
    if value == "":
        return '""'
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    return str(value)


def _scalar_key(value: Any) -> str:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return json.dumps(["bytes", bytes(value).hex()])
    try:
        return encode_member_key_token(value, force_typed=True)
    except UnsupportedMemberKeyType:
        # Some result columns, such as arrays of native dates, can be
        # displayed even though the selection codec cannot bind them.
        if isinstance(value, (list, tuple)):
            payload = [_scalar_key(part) for part in value]
        elif isinstance(value, dict):
            payload = {key: _scalar_key(part) for key, part in value.items()}
        else:
            payload = str(value)
        return json.dumps([type(value).__name__, payload], sort_keys=True, ensure_ascii=False)


def _member_key(values: tuple[Any, ...]) -> str:
    keys = [_scalar_key(value) for value in values]
    return keys[0] if len(keys) == 1 else json.dumps(["tuple", keys], ensure_ascii=False)


def _quote_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False) if isinstance(value, str) else member_caption(value)


def display_member_tuples(tuples: list[tuple[Any, ...]]) -> list[tuple[str, str]]:
    """Return opaque keys and unique captions in the original row order."""
    return _display_member_tuples(tuples, [_member_key(values) for values in tuples])


def _display_member_tuples(tuples: list[tuple[Any, ...]], keys: list[str]) -> list[tuple[str, str]]:
    members: dict[str, tuple[Any, ...]] = {}
    captions: dict[str, str] = {}
    for key, values in zip(keys, tuples):
        label = " - ".join(map(member_caption, values))
        if key not in captions or label < captions[key]:
            members[key], captions[key] = values, label
    details = {
        key: _quote_text(values[0]) if len(values) == 1
        else "[" + ", ".join(map(_quote_text, values)) + "]"
        for key, values in members.items()
    }
    # Prefer SQL null, empty text and typed scalars over literal spellings.
    ordered_keys = sorted(members, key=lambda key: (
        sum(isinstance(value, str) and value != "" for value in members[key]), key,
    ))
    unique = _unique_captions(captions, details, ordered_keys)
    return [(key, unique[key]) for key in keys]


def _unique_captions(
    captions: dict[str, str], details: dict[str, str], ordered_keys: Iterable[str],
) -> dict[str, str]:
    captions = dict(captions)
    reserved = set(captions.values())
    assigned: set[str] = set()
    for key in ordered_keys:
        label = captions[key]
        if label not in assigned:
            assigned.add(label)
            continue
        detailed = details[key]
        candidate = detailed
        suffix = 2
        while candidate in reserved:
            candidate = f"{detailed} [{suffix}]"
            suffix += 1
        captions[key] = candidate
        reserved.add(candidate)
    return captions


def display_members(values: list[Any]) -> list[tuple[str, str]]:
    return display_member_tuples([(value,) for value in values])


def wire_members(tuples: list[tuple[Any, ...]]) -> list[ResultMember]:
    return [{"key": key, "label": label} for key, label in display_member_tuples(tuples)]


def wire_column_members(
    columns: Iterable[str], rows: Sequence[Mapping[str, Any]],
    *, column_types: Mapping[str, str | None] | None = None,
    jsonb_values_decoded: bool = False,
) -> ResultMembers:
    result: ResultMembers = {}
    for column in columns:
        tuples = [(row.get(column),) for row in rows]
        declaration = (column_types or {}).get(column)
        if declaration and declaration.strip().casefold() == "jsonb":
            # The source driver returns JSONB text and the workarea driver
            # returns native values. Decode only source text, for identity.
            keys = [
                _scalar_key(canonical_jsonb_identity_value(
                    value if jsonb_values_decoded else decode_jsonb_source_value(value),
                ))
                for (value,) in tuples
            ]
            result[column] = [{"key": key, "label": label} for key, label in _display_member_tuples(tuples, keys)]
        else:
            result[column] = wire_members(tuples)
    return result


def column_members(
    column: str, values: list[Any], members: ResultMembers | None,
) -> list[tuple[str, str]]:
    known = (members or {}).get(column)
    if known is not None:
        return [(member["key"], member["label"]) for member in known]
    return display_members(values)


def combined_members(columns: list[str], members: ResultMembers) -> list[ResultMember]:
    """Use full-result column captions in a compound chart axis."""
    if len(columns) == 1:
        return members[columns[0]]
    keys = []
    captions = {}
    details = {}
    for parts in zip(*(members[column] for column in columns)):
        key = json.dumps(["tuple", [part["key"] for part in parts]], ensure_ascii=False)
        labels = [part["label"] for part in parts]
        keys.append(key)
        captions[key] = " - ".join(labels)
        details[key] = json.dumps(labels, ensure_ascii=False)
    unique = _unique_captions(captions, details, sorted(captions))
    return [{"key": key, "label": unique[key]} for key in keys]


def member_label_overrides(
    rows: Sequence[Mapping[str, Any]], members: ResultMembers,
    *, for_table: bool = False,
) -> list[dict[str, str]]:
    """Keep raw cells and carry captions that the consumer cannot reproduce."""
    labels: list[dict[str, str]] = [{} for _ in rows]
    for column, entries in members.items():
        for override, row, entry in zip(labels, rows, entries):
            value = row.get(column)
            # Tables and clipboard serializers have different defaults for
            # nulls, empty text, booleans and other non-integer scalars.
            needs_caption = for_table and (type(value) not in {str, int} or value == "")
            if needs_caption or entry["label"] != member_caption(value):
                override[column] = entry["label"]
    return labels if any(labels) else []
