"""Optional Looker suggestion-source hints."""
from __future__ import annotations

from typing import Any

from .common import lookml_identifier


def suggestion_hints(snapshot: dict[str, Any]) -> dict[str, tuple[str, str]]:
    """Return hints only where the model explicitly carries Looker semantics.

    Tessallite named sets are MDX set definitions. A fixed-member or top-N set
    is not equivalent to Looker's distinct-value suggestion query, so no
    mapping is inferred. An importer or future modeller field may put
    ``looker_suggest_dimension`` and ``looker_suggest_explore`` into a named
    set's builder definition to request lossless emission.
    """
    hints: dict[str, tuple[str, str]] = {}
    for named_set in snapshot.get("named_sets") or []:
        definition = named_set.get("builder_definition") or {}
        target = definition.get("looker_target_dimension")
        dimension = definition.get("looker_suggest_dimension")
        explore = definition.get("looker_suggest_explore")
        if target and dimension and explore:
            hints[lookml_identifier(str(target))] = (
                lookml_identifier(str(dimension)),
                lookml_identifier(str(explore)),
            )
    return hints
