"""JSONB storage for live and versioned persona parameter overrides."""

import json
from decimal import Decimal

from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.types import TypeDecorator


def _member(value):
    # JSONB expands positive exponents to integer tokens. Keep one fractional
    # digit so json.loads recovers a float, including when exporting a version
    # as raw JSON text. Decimal expands the shortest round-tripping spelling
    # without introducing any binary floating-point approximation digits.
    if isinstance(value, float) and "e+" in str(value):
        return format(Decimal(str(value)), "f") + ".0"
    return json.dumps(value)


def _object(fields, encode):
    return "{" + ",".join(
        json.dumps(key) + ":" + encode(key, value) for key, value in fields.items()
    ) + "}"


def _filter(key, value):
    if key.startswith("@") and isinstance(value, list):
        return "[" + ",".join(map(_member, value)) + "]"
    return json.dumps(value)


def _persona(key, value):
    if key == "default_filters" and isinstance(value, dict):
        return _object(value, _filter)
    return json.dumps(value)


def _snapshot(key, value):
    if key == "personas" and isinstance(value, list):
        return "[" + ",".join(
            _object(row, _persona) if isinstance(row, dict) else json.dumps(row)
            for row in value
        ) + "]"
    return json.dumps(value)


class PersonaJSONB(TypeDecorator):
    """Keep native JSONB storage, operators and reads. Only adapt write tokens."""

    impl = JSONB
    cache_ok = True

    def __init__(self, *, snapshot=False):
        super().__init__()
        self.snapshot = snapshot

    def coerce_compared_value(self, op, value):
        return self.impl.coerce_compared_value(op, value)

    def bind_processor(self, dialect):
        normal = self.impl_instance.bind_processor(dialect)
        encode = _snapshot if self.snapshot else _filter

        def process(value):
            if isinstance(value, dict):
                return _object(value, encode)
            return normal(value)

        return process
