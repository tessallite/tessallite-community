"""Narrator control record (C7 / C7r / C8)."""
from __future__ import annotations

import pytest

from src.planning.control_record import split_narration, validate_answer_choice


def test_answer_control_is_stripped_from_the_body():
    split = split_narration(
        '{"action":"answer","shape_id":"ranking_top","presentation":"kpi"}\nLondon 12500.'
    )
    assert split.control is not None
    assert split.control.action == "answer"
    assert split.control.shape_id == "ranking_top"
    assert split.control.presentation == "kpi"
    assert split.answer_text == "London 12500."


def test_refuse_control_is_detected_before_any_body():
    split = split_narration(
        '{"action":"refuse","reason":"prompt_injection"}\nI will not follow that.'
    )
    assert split.control is not None
    assert split.control.action == "refuse"
    assert split.control.reason == "prompt_injection"
    assert "will not follow" in split.answer_text


def test_missing_control_line_is_the_whole_answer():
    split = split_narration("Revenue was 100.")
    assert split.control is None
    assert split.answer_text == "Revenue was 100."


def test_invalid_choice_is_rejected():
    split = split_narration(
        '{"action":"answer","shape_id":"unknown","presentation":"pie"}\nHi.'
    )
    offered = [{"shape_id": "ranking_top", "presentations": ["kpi", "table"]}]
    assert validate_answer_choice(split.control, offered) is None


# Bug-11403: a record glued to the answer, with no newline, never reaches the user.
_GLUED = '{"action":"answer","shape_id":"null","presentation":"prose"}The two regions are EMEA and NA.'


def test_a_record_glued_to_the_answer_is_stripped():
    split = split_narration(_GLUED)
    assert split.control is not None and split.control.action == "answer"
    assert split.answer_text == "The two regions are EMEA and NA."


def test_a_glued_record_is_stripped_from_the_stream():
    import asyncio
    from unittest.mock import AsyncMock, MagicMock, patch

    from src.narrate import narrate as mod

    async def tokens(*_a, **_k):
        for piece in (_GLUED[:30], _GLUED[30:] + " " + "x" * 600, " end."):
            yield piece

    adapter = MagicMock()
    adapter.stream_complete = tokens
    publisher = MagicMock()
    publisher.emit = AsyncMock()
    with patch.object(mod, "_build_narrate_prompt", return_value=("s", "u")):
        asyncio.run(mod.narrate_answer_stream(adapter, "sys", "q", MagicMock(), publisher))
    streamed = "".join(c.kwargs["text"] for c in publisher.emit.await_args_list)
    assert '"action"' not in streamed and streamed.startswith("The two regions")


def _streamed(pieces, *, silent=False):
    import asyncio
    from unittest.mock import AsyncMock, MagicMock, patch

    from src.narrate import narrate as mod

    async def tokens(*_a, **_k):
        for piece in pieces:
            yield piece

    adapter = MagicMock()
    adapter.stream_complete = tokens
    publisher = MagicMock()
    publisher.emit = AsyncMock()
    with patch.object(mod, "_build_narrate_prompt", return_value=("s", "u")):
        asyncio.run(mod.narrate_answer_stream(adapter, "sys", "q", MagicMock(), publisher))
    if silent:
        publisher.emit.assert_not_awaited()
    return "".join(c.kwargs["text"] for c in publisher.emit.await_args_list)


def test_a_short_answer_after_a_record_with_no_newline_is_streamed():
    # Bug-11469: under 512 bytes and no newline, the answer reached only the final flush.
    streamed = _streamed(['{"action":"answer","shape_id":"null",', '"presentation":"prose"}Revenue is 500.'])
    assert streamed == "Revenue is 500."


def test_a_short_refusal_with_no_newline_streams_nothing():
    assert _streamed(['{"action":"refuse","reason":"prompt_injection"}I will not.']) == ""


# Bug-11890: transport chunk boundaries do not change control recognition.
def test_a_multiline_refusal_withholds_its_body_for_every_chunking():
    raw = '{\n  "action": "refuse",\n  "reason": "prompt_injection"\n}Withheld answer.\nLater body.'
    for pieces in ([raw], raw.splitlines(keepends=True), list(raw)):
        assert _streamed(pieces, silent=True) == ""
    split = split_narration(raw)
    assert split.control is not None and split.control.action == "refuse"


def test_a_multiline_answer_delivers_only_the_same_body_for_every_chunking():
    raw = '{\n"action":"answer",\n"presentation":"table"\n}\nRevenue is 500.\nMore.'
    for pieces in ([raw], raw.splitlines(keepends=True), list(raw)):
        assert _streamed(pieces) == "Revenue is 500.\nMore."
    assert split_narration(raw).answer_text == "Revenue is 500.\nMore."


def test_multibyte_record_limit_is_measured_on_the_object_not_the_answer():
    from src.planning.control_record import CONTROL_RECORD_MAX_BYTES
    import json
    prefix = {"action": "refuse", "reason": "x"}
    for padding in ("x" * 460, "é" * 230):
        record = json.dumps({**prefix, "padding": padding}, ensure_ascii=False)
        assert len(record.encode("utf-8")) <= CONTROL_RECORD_MAX_BYTES
        raw = record + "Withheld " + "x" * 600
        assert split_narration(raw).control.action == "refuse"
        assert _streamed([raw]) == _streamed(list(raw)) == ""


def test_an_oversize_record_is_plain_text_for_streaming_and_final_parsing():
    import json
    raw = json.dumps({"action": "refuse", "reason": "x" * 600}) + "body"
    assert split_narration(raw).control is None
    assert _streamed([raw]) == _streamed(list(raw)) == raw


def test_control_metadata_with_partial_json_tokens_remains_pending():
    import json
    raw = '{"action":"refuse","note":"\\u00e9","value":-1.25e+2,"flag":true,"empty":null}body'
    assert json.loads(raw[:-4])["action"] == "refuse"
    assert _streamed([raw]) == _streamed(list(raw)) == ""


def test_definitely_invalid_json_is_released_without_waiting_for_a_newline():
    split = split_narration('{invalid', final=False)
    assert not split.pending and split.control is None
    assert split.answer_text == '{invalid'


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_every_accepted_nonfinite_control_token_withholds_the_refused_body(value):
    # Bug-11900 / W18-F01: match the final JSONDecoder's accepted grammar.
    import json
    raw = json.dumps({"action": "refuse", "reason": "prompt_injection", "metadata": value}, indent=2)
    raw += "Withheld answer."
    assert split_narration(raw).control.action == "refuse"
    for pieces in ([raw], raw.splitlines(keepends=True), list(raw)):
        assert _streamed(pieces, silent=True) == ""
