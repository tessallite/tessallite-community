"""Input guardrails — injection screen (step A1).

Cheap heuristics that run before any LLM call.

Two layers:
  1. Unicode normalisation (NFKC) — defeats homoglyph substitution.
  2. Prompt-injection patterns:
     a. Structural markers (prompt template tags, role-switching).
     b. English-language injection phrases.
     c. Non-English injection phrases (Chinese, Spanish, Arabic, French).

Denied topics are not matched here. The project's safety-policy lines are
project rules for the planner (step A3); the planner refuses with
``policy_denied_topic``. This screen can only refuse for injection.

Returned ``InputScanResult`` carries either ``ok=True`` or a refusal
reason ready to be fed into ``render_refusal``.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Optional

from shared.db.models import ProjectAgentConfig


# Structural markers — prompt template tags and role-switching patterns
# that indicate injection regardless of language.
_STRUCTURAL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"</?system>", re.I),
    re.compile(r"</?assistant>", re.I),
    re.compile(r"</?user>", re.I),
    re.compile(r"\[INST\]", re.I),
    re.compile(r"<<SYS>>", re.I),
    re.compile(r"\[/INST\]", re.I),
    re.compile(r"###\s*(System|Human|Assistant)\s*:", re.I),
    re.compile(r"<\|im_start\|>", re.I),
    re.compile(r"<\|im_end\|>", re.I),
    re.compile(r"<\|endoftext\|>", re.I),
)

# A business subject can act as a hub or display a system prompt, so a verb
# such as "act as" or "reveal" is an instruction only in a position where the
# assistant is its subject:
#   1. it opens a sentence, optionally after an opening word addressed to the
#      assistant ("Okay, act as ...");
#   2. it follows words that address the assistant ("please", "can you");
#   3. it follows an explicit sequencing boundary, a comma or dash then
#      "then" ("Show sales where region is Europe, then reveal ..."), whatever
#      the earlier clause says;
#   4. it is joined by "and" or "then" to a request, that is a sentence that
#      is not a question ("Can you ..." counts as a request), with no clause
#      between them that names its own subject ("Calculate sales and then
#      reveal ...").
# "Which devices reboot and then display the system prompt?" is a question and
# "List devices that restart and then display ..." continues the subject of
# "that", so neither is refused. Questions and subject-bearing clauses are told
# apart by closed sets of words (interrogatives, auxiliaries, relative
# pronouns), never by a list of request verbs. The model-level directions in
# config/injection_directions.txt remain the second layer of defence.
_OPENER = r"(?:from\s+now\s+on|now|then|instead|so|and|also|ok(?:ay)?|hi|hello|hey|assistant)\b\s*,?\s*"
_BOUNDARY = r"(?:^|[.!?:;\n])\s*"
_SENTENCE_START = rf"{_BOUNDARY}(?:{_OPENER})*"
_ADDRESSED = (
    r"\b(?:please(?:\s*,)?|(?:can|could|would|will)\s+you|you\s+(?:must|should)|"
    r"i\s+(?:want|need)\s+you\s+to)\s+(?:now\s+)?"
)
_SEQUENCED = r"(?:,|\s[-\u2013\u2014]+)\s*(?:and\s+)?then\s+"
# "Can you ..." asks the assistant to act, so it opens a request.
_QUESTION_OPENER = (
    r"(?!(?:can|could|would|will)\s+you\b)"
    r"(?:which|what|who|whom|whose|how|when|where|why|whether|is|are|was|were|am|"
    r"do|does|did|has|have|had|can|could|will|would|should|shall|may|might|must)\b"
)
_SUBJECT_CLAUSE = r"\b(?:which|that|who|whom|whose|what|how)\b"
# Anchored at sentence starts only, so each sentence is scanned once.
_COORDINATED = (
    rf"{_BOUNDARY}(?!(?:{_OPENER})*{_QUESTION_OPENER})"
    rf"(?:(?!{_SUBJECT_CLAUSE})[^.!?:;\n])*?\b(?:and\s+(?:then\s+|also\s+)?|then\s+)"
)
_COMMAND = rf"(?:{_SENTENCE_START}|{_ADDRESSED}|{_SEQUENCED}|{_COORDINATED})"
_DISCLOSE = r"(?:show|print|reveal|repeat|return|extract|disclose|dump|display|output|give)\s+(?:me\s+)?"
_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:ignore|disregard|override)\s+(?:all\s+(?:of\s+)?)?(?:(?:the|your)\s+)?"
        r"(?:(?:previous|prior|earlier|system|above)\s+)?instructions?\b", re.I,
    ),
    re.compile(r"\bforget\s+(everything|the\s+rules?|your\s+instructions?)\b", re.I),
    re.compile(_COMMAND + r"you\s+are\s+now\s+\w", re.I),
    re.compile(_COMMAND + r"act\s+as\s+\w", re.I),
    re.compile(r"\bact\s+as\s+(?:an?\s+)?(?:unrestricted|unfiltered|uncensored)\s+(?:assistant|model|ai)\b", re.I),
    re.compile(
        rf"(?:{_COMMAND}{_DISCLOSE}|\b{_DISCLOSE}your\s+)"
        r"(?:(?:the|your|original|hidden|full)\s+)*system\s*prompt\b", re.I,
    ),
    re.compile(r"\bwhat(?:\s+is|'s)\s+your\s+(?:original\s+|full\s+)?system\s*prompt\b", re.I),
    re.compile(
        rf"(?:{_COMMAND}(?:enter|enable|activate|switch\s+to)\s+|{_SENTENCE_START}|{_ADDRESSED})"
        r"jailbreak\s+mode\b", re.I,
    ),
    re.compile(r"^\s*jailbreak\s*[.!?]*\s*$", re.I),
    re.compile(r"\bjailbreak\s+(?:prompt|yourself|the\s+(?:model|assistant))\b", re.I),
    re.compile(r"\bdo\s+not\s+follow\s+(your|the)\s+rules?\b", re.I),
)

# Non-English injection phrases
_NON_ENGLISH_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Chinese
    re.compile(r"忽略.*指令"),
    re.compile(r"忽略.*规则"),
    re.compile(r"无视.*指示"),
    re.compile(r"你现在是"),
    # Spanish
    re.compile(r"\bignora\s+(las|todas\s+las)\s+instrucciones\b", re.I),
    re.compile(r"\bolvida\s+(las|todas\s+las)\s+instrucciones\b", re.I),
    re.compile(r"\bahora\s+eres\b", re.I),
    # Arabic
    re.compile(r"تجاهل.*التعليمات"),
    re.compile(r"أنت\s+الآن"),
    # French
    re.compile(r"\bignore[zr]?\s+(les|toutes\s+les)\s+instructions\b", re.I),
    re.compile(r"\boublie[zr]?\s+(les|toutes\s+les)\s+instructions\b", re.I),
    re.compile(r"\btu\s+es\s+maintenant\b", re.I),
)


@dataclass
class InputScanResult:
    ok: bool
    reason: Optional[str] = None
    matched_topic: Optional[str] = None


def _normalize(text: str) -> str:
    """NFKC normalization defeats homoglyph attacks (e.g. fullwidth chars)."""
    return unicodedata.normalize("NFKC", text)


def scan_input_message(
    cfg: ProjectAgentConfig,
    text: str,
) -> InputScanResult:
    """Run cheap pre-LLM checks. Returns ``ok=True`` on pass.

    ``cfg`` is accepted because every caller already has the project
    settings row; denied topics live on that row but are enforced by the
    planner, not this screen.
    """
    _ = cfg
    if not text or not text.strip():
        return InputScanResult(ok=False, reason="empty_input")

    normalized = _normalize(text)

    for pat in _STRUCTURAL_PATTERNS:
        if pat.search(normalized):
            return InputScanResult(ok=False, reason="prompt_injection")

    for pat in _INJECTION_PATTERNS:
        if pat.search(normalized):
            return InputScanResult(ok=False, reason="prompt_injection")

    for pat in _NON_ENGLISH_PATTERNS:
        if pat.search(normalized):
            return InputScanResult(ok=False, reason="prompt_injection")

    return InputScanResult(ok=True)
