"""Decode delimited evidence as received at the model boundary."""

import json
import re


def prompt_data(prompt: str) -> list:
    values = re.findall(r"<<<UNTRUSTED_DATA\n([^\n]+)\nUNTRUSTED_DATA>>>", prompt)
    assert len(values) == prompt.count("<<<UNTRUSTED_DATA") == prompt.count("UNTRUSTED_DATA>>>")
    return [json.loads(value) for value in values]
