"""How an XMLA catalog is named and matched (Bug-9825).

A model slug is unique only WITHIN a project, and a project slug only within a
tenant. XMLA published and resolved catalogs by bare model slug or display name
and returned the FIRST match, so with two accessible projects that each contain
a ``sales`` model, Excel could bind a workbook to plausible data from the wrong
project and nothing in the response said so. Wrong numbers, silently.

The name is therefore the qualifying combination that IS unique — tenant,
project, model, and the persona and fact group for a view. Catalogues resolve
only by this qualified name or the model id. Bare model slugs, legacy persona
names and display names never resolve. A qualified name fitting several views
is refused rather than resolved by list order.

The name stays readable on purpose. It is what a client shows in its database
list, and, because MDSCHEMA_CUBES sets CUBE_NAME to the catalog name, in its
cube list too — so carrying the persona here is what gives the user a visible
viewpoint to pick.
"""
from __future__ import annotations

from shared.catalog_naming import (
    CATALOG_NAME_MAX_LENGTH, CATALOG_PART_SEPARATOR, build_catalog_name, catalog_views,
)

__all__ = [
    "AmbiguousCatalogError",
    "CATALOG_NAME_MAX_LENGTH",
    "CATALOG_PART_SEPARATOR",
    "build_catalog_name",
    "catalog_views",
]

class AmbiguousCatalogError(Exception):
    """A qualified catalog name matched more than one accessible model or view.

    Raised instead of picking one. Silently choosing a match is the defect
    Bug-9825 describes: the caller receives real data from a model it did not
    ask for, and nothing in the response says so.
    """

    def __init__(self, catalog: str, matches: list[str], *, views: bool = False):
        self.catalog = catalog
        self.matches = matches
        if views:
            super().__init__(
                f"Catalog {catalog!r} is ambiguous: it fits more than one view of the "
                f"model ({', '.join(matches)}). Give the persona and the fact group "
                f"different names."
                if not any(match.startswith("model ") for match in matches) else
                f"Catalog {catalog!r} is ambiguous: it fits more than one catalogue "
                f"({', '.join(matches)}). Give the model, the persona or the fact group "
                f"a different name."
            )
            return
        super().__init__(
            f"Catalog {catalog!r} is ambiguous: it matches {len(matches)} "
            f"accessible models ({', '.join(matches)}). Connect using the full "
            f"tenant{CATALOG_PART_SEPARATOR}project{CATALOG_PART_SEPARATOR}model "
            f"name shown in the catalog list."
        )
