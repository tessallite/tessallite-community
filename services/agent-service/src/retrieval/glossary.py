"""Bounded A3 grounding retrieval.

This module may inspect the current question and bounded conversation
context solely to rank already-admissible grounding evidence for the
planner (process-flow Bug-10109). Entries are restricted to the caller's
allowed model surface and to approved, visible, medium/high-confidence
glossary rows before relevance ranking.

It is a candidate-evidence generator, not an analytical intent resolver.
Results from this module must not directly choose or mutate models,
measures, dimensions, filters, sort, limits, tools, query shapes, or
presentations. Lexical overlap scores are internal ranking signals only.

Token-overlap baseline (no vector store). For each allow-listed model we
read the model service’s published glossary, score against the user question + conversation
history, and return matches with score > 0 (Bug-7931 — no zero-score
padding; irrelevant cards are distractors, not context).

The prompt assembler chooses between three glossary modes based on an
attention budget (spec 3.4): the FULL glossary in the stable cacheable
prefix when it fits, a compact TERM INDEX (always-on) plus score>0
retrieved cards otherwise, or retrieval-only above the index budget. This
module supplies the primitives — ``list_glossary_cards`` (full,
deterministic order), plus the pure derivations
``term_index_from_cards`` and ``score_cards`` — and leaves the
policy to the assembler.

Prompt field names come from the query router's persona-visible executor
surface, loaded by ``exec.model_surface.load_executor_surfaces``.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from uuid import UUID

import httpx

from shared.config.bootstrap import system_snapshot_get
from shared.config.settings import get_settings
from shared.schemas.pydantic_models import GlossaryEntryResponse

logger = logging.getLogger(__name__)

_TOP_K = 20
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")


@dataclass
class GlossaryCard:
    model_id: UUID
    term: str
    definition: str
    synonyms: list[str]
    sample_values: list[str] | None = None
    # Bug-7931 rendering detail — carry the model slug so the assembler can
    # prefix cards with the stable slug instead of the volatile UUID (which
    # also makes the full-glossary prefix human-legible and cache-stable).
    model_slug: str | None = None


@dataclass
class GlossaryTermIndexEntry:
    """One line of the always-on compact term index (two-tier mode): the term,
    its synonyms, and the model slug it belongs to. Definitions are NOT
    included — the full card is retrieved on demand when relevant."""
    model_id: UUID
    model_slug: str | None
    term: str
    synonyms: list[str]


@dataclass
class AliasMapBlock:
    model_id: UUID
    pairs: dict[str, str]


def _tokens(text: str) -> set[str]:
    return {t.lower() for t in _TOKEN_RE.findall(text or "") if len(t) > 1}


def _score(query_tokens: set[str], entry_tokens: set[str]) -> int:
    if not query_tokens or not entry_tokens:
        return 0
    return len(query_tokens & entry_tokens)


def _card_token_bag(c: GlossaryCard) -> set[str]:
    bag = (
        _tokens(c.term)
        | _tokens(c.definition)
        | _tokens(" ".join(c.synonyms))
    )
    if c.sample_values:
        bag |= _tokens(" ".join(str(v) for v in c.sample_values))
    return bag


def score_cards(
    cards: list[GlossaryCard],
    user_message: str,
    conversation_context: str = "",
    top_k: int = _TOP_K,
) -> list[GlossaryCard]:
    """A3: rank already-admissible cards by token overlap with the question and
    bounded conversation context; return only positive-score cards (Bug-7931),
    capped at ``top_k``.

    Pure function: candidate evidence only. Does not resolve terms into plan
    fields and does not expose overlap counts as semantic confidence.
    """
    qtokens = _tokens(user_message) | _tokens(conversation_context)
    scored = [
        (_score(qtokens, _card_token_bag(c)), c)
        for c in cards
    ]
    # Bug-7931 — drop zero-score cards entirely. A zero-overlap card is a
    # candidate wrong term-resolution (distractor), not useful shape context;
    # the always-on full glossary / term index (assembler policy) is the
    # correct way to expose model shape.
    positive = [(s, c) for s, c in scored if s > 0]
    positive.sort(key=lambda t: (-t[0], t[1].term.lower()))
    return [c for _s, c in positive[:top_k]]


def term_index_from_cards(
    cards: list[GlossaryCard],
) -> list[GlossaryTermIndexEntry]:
    """Derive the compact always-on term index (term + synonyms, no
    definitions) from already-loaded cards (two-tier mode, spec 3.4.2): the
    planner always knows THAT a term exists and what it maps to; full cards are
    retrieved by relevance into the per-turn suffix. Order follows the cards'
    (already deterministic) order."""
    return [
        GlossaryTermIndexEntry(
            model_id=c.model_id,
            model_slug=c.model_slug,
            term=c.term,
            synonyms=c.synonyms,
        )
        for c in cards
    ]


async def list_glossary_cards(
    project_id: UUID,
    models: dict[UUID, tuple[str, list[tuple[str, str]]]],
    headers: dict[str, str],
) -> list[GlossaryCard]:
    """Read the owner’s deployed glossary under the caller’s bearer and choices."""
    if not models:
        return []
    entries = []
    timeout = system_snapshot_get("metadata.field_surface_timeout_seconds")
    async with httpx.AsyncClient(timeout=timeout) as client:
        for model_id, (slug, params) in models.items():
            url = f"{get_settings().MODEL_SERVICE_URL}/api/v1/projects/{project_id}/models/{model_id}/glossary"
            try:
                response = await client.get(url, headers=headers, params=[*params, ("for_agent", "true")])
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload, list):
                    raise ValueError("Invalid glossary response")
                rows = [GlossaryEntryResponse.model_validate(row) for row in payload]
                if any(row.model_id != model_id for row in rows):
                    raise ValueError("Glossary response belongs to another model")
            except (httpx.HTTPError, TypeError, ValueError):
                logger.warning("Published glossary unavailable for model %s", model_id)
                continue
            entries.extend(
                (slug, row) for row in rows if row.confidence in (None, "medium", "high")
            )
    entries.sort(key=lambda item: (item[0] or str(item[1].model_id), item[1].term.lower(), str(item[1].id)))
    return [
        GlossaryCard(
            model_id=row.model_id,
            term=row.term,
            definition=row.definition,
            synonyms=sorted(row.synonyms),
            sample_values=row.sample_values,
            model_slug=slug,
        )
        for slug, row in entries
    ]


async def retrieve_alias_maps(
    deployed: dict[UUID, dict[str, str]],
) -> list[AliasMapBlock]:
    """Use the same snapshot as the profile, even during concurrent deployment."""
    return [
        AliasMapBlock(model_id=model_id, pairs=dict(pairs))
        for model_id, pairs in sorted(deployed.items()) if pairs
    ]
