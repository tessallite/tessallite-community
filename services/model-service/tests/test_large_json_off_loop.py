"""A large JSON answer is built off the event loop, in pieces, byte for byte
as FastAPI would build it.

A project export with history is tens of megabytes. Encoded on the event
loop it kept every other request to the model service waiting. Asserted here
on where the work runs and how it is cut, never on elapsed time.
"""
from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime, timezone

import pytest
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from src.api import _large_json


def _bundle() -> dict:
    version = {
        "id": uuid.uuid4(),
        "created_at": datetime(2026, 10, 9, 12, 0, tzinfo=timezone.utc),
        "snapshot_json": {
            "tables": [{"id": "t1", "alias": "café ☃", "n": 1.5, "x": None}],
            "aggregates": [{"id": i, "grain": ["a", "b"]} for i in range(5)],
            "model": {"deep": {"deeper": {"deepest": [1, 2, {"k": True}]}}},
        },
    }
    return {
        "format": "tessallite-project/v2",
        "models": [
            {"model": {"slug": "m"}, "model_versions": [version, dict(version)]},
            {"model": {"slug": "empty"}, "model_versions": [], "tables": {}},
        ],
        "test_metadata": None,
        # A mapping with keys that are not text is encoded whole, as before.
        "by_number": {1: "one", 2: "two"},
    }


def test_the_bytes_are_the_ones_fastapi_would_send():
    bundle = _bundle()
    expected = JSONResponse(content=jsonable_encoder(bundle)).body
    assert _large_json.encode_json_in_pieces(bundle) == expected
    assert json.loads(expected)["models"][0]["model_versions"][0]["snapshot_json"][
        "tables"
    ][0]["alias"] == "café ☃"


def test_no_single_encoding_call_receives_the_bundle_or_a_whole_version(monkeypatch):
    """The encoder gives the interpreter back between pieces only if no piece
    is the whole answer: each call gets at most one section of one version."""
    seen: list[object] = []
    real = _large_json._dumps

    def _spy(value):
        seen.append(value)
        return real(value)

    monkeypatch.setattr(_large_json, "_dumps", _spy)
    _large_json.encode_json_in_pieces(_bundle())
    containers = [v for v in seen if isinstance(v, (dict, list))]
    assert containers, "the snapshot sections were not encoded"
    for value in containers:
        assert not (isinstance(value, dict) and "models" in value)
        assert not (isinstance(value, dict) and "snapshot_json" in value)
        assert not (isinstance(value, dict) and "aggregates" in value)


@pytest.mark.asyncio
async def test_the_answer_is_encoded_on_a_worker_thread(monkeypatch):
    encoded_on: list[int] = []
    real = _large_json.encode_json_in_pieces

    def _spy(value):
        encoded_on.append(threading.get_ident())
        return real(value)

    monkeypatch.setattr(_large_json, "encode_json_in_pieces", _spy)
    response = await _large_json.json_response_off_loop({"a": [1, 2]})
    assert encoded_on and threading.get_ident() not in encoded_on
    assert response.media_type == "application/json"
    assert response.body == b'{"a":[1,2]}'
