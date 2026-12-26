"""Coverage gate: every process-flow step id has a catalogue scenario."""
from __future__ import annotations

from src.eval.catalogue import load_catalogue
from src.eval.coverage import specification_ids, uncovered_ids


def test_catalogue_covers_every_specification_step_id():
    entries = load_catalogue()
    missing = uncovered_ids(entries)
    assert missing == [], f"catalogue has no scenario covering {missing}"


def test_specification_ids_include_exits_and_c7r():
    ids = specification_ids()
    for required in ("F1", "A1", "B5", "C7", "C7r", "C12", "D3", "U4", "X-OK", "X-REFUSE"):
        assert required in ids
