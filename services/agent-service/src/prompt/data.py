"""Role-independent framing for untrusted prompt inputs."""
from __future__ import annotations

import json
from typing import Any


def data_block(value: Any) -> str:
    """One JSON value per block. Content cannot close it or add headings."""
    encoded = json.dumps(value, default=str, ensure_ascii=False)
    encoded = (encoded.replace("<<<", r"\u003c\u003c\u003c")
               .replace(">>>", r"\u003e\u003e\u003e")
               .replace("\u2028", r"\u2028").replace("\u2029", r"\u2029")
               .replace("\x85", r"\u0085"))
    return f"<<<UNTRUSTED_DATA\n{encoded}\nUNTRUSTED_DATA>>>"
