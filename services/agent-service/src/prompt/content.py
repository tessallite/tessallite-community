"""Load shipped prompt content at startup, preserving all significant whitespace."""
from pathlib import Path


def prompt_text(filename: str) -> str:
    path = Path(__file__).resolve().parents[2] / "config" / "prompts" / filename
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        raise ValueError(f"Empty prompt file: {path}")
    return text
