"""Request size limits shared by the agent API schemas."""
import json
from pathlib import Path

_LIMITS = json.loads(
    (Path(__file__).resolve().parents[2] / "config" / "input_limits.json").read_text(encoding="utf-8")
)
RUBRIC_BYTES = _LIMITS["rubric_bytes"]
FEEDBACK_CHARACTERS = _LIMITS["feedback_characters"]
