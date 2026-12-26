"""A large JSON answer, built without holding the service's event loop.

The model service answers every request on one event loop. Turning a
project export (tens of megabytes) into JSON on that loop keeps every other
request waiting. ``json_response_off_loop`` does the same work on a worker
thread (``asyncio.to_thread``, as the service does for its other blocking
work) and in pieces, so the loop gets the interpreter back between pieces.

The bytes are the ones FastAPI's own JSON answer would hold: the same
``jsonable_encoder`` pass and the same ``json.dumps`` options.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi.encoders import jsonable_encoder
from fastapi.responses import Response

#: How deep the value is taken apart before a piece is encoded in one call.
#: A project bundle reaches a version's snapshot sections at this depth
#: (bundle, models, model, model_versions, version, snapshot_json, section).
_PIECE_DEPTH = 7


def _dumps(value: Any) -> str:
    """One piece, with the options of ``starlette.responses.JSONResponse``."""
    return json.dumps(
        value, ensure_ascii=False, allow_nan=False, indent=None,
        separators=(",", ":"),
    )


def _pieces(value: Any, depth: int, out: list[str]) -> None:
    if depth > 0 and isinstance(value, dict) and all(
        isinstance(key, str) for key in value
    ):
        out.append("{")
        for index, (key, item) in enumerate(value.items()):
            out.append(("," if index else "") + _dumps(key) + ":")
            _pieces(item, depth - 1, out)
        out.append("}")
    elif depth > 0 and isinstance(value, list):
        out.append("[")
        for index, item in enumerate(value):
            if index:
                out.append(",")
            _pieces(item, depth - 1, out)
        out.append("]")
    else:
        out.append(_dumps(value))


def encode_json_in_pieces(value: Any) -> bytes:
    """``value`` as JSON bytes. Runs synchronously: call it on a worker thread."""
    out: list[str] = []
    _pieces(jsonable_encoder(value), _PIECE_DEPTH, out)
    return "".join(out).encode("utf-8")


async def json_response_off_loop(value: Any) -> Response:
    """A JSON answer for ``value``, encoded on a worker thread."""
    body = await asyncio.to_thread(encode_json_in_pieces, value)
    return Response(content=body, media_type="application/json")
