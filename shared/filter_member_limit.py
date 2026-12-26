"""The one limit on how many members a user's filter may select on a field."""
from __future__ import annotations

from collections.abc import Hashable, Iterable

from shared.config.settings import get_settings


class FilterMemberLimitError(ValueError):
    """A filter selects more members than FILTER_MEMBER_LIMIT allows."""

    error_type = "filter_member_limit"

    def __init__(self, field: str, selected: int, limit: int) -> None:
        self.selected = selected
        self.limit = limit
        super().__init__(
            f"The filter on {field} selects {selected:,} members. The limit is {limit:,}. "
            "Filter on a higher level, use a condition such as a range, "
            "or remove the filter to see everything."
        )


def require_filter_member_limit(field: str, members: Iterable[Hashable]) -> None:
    """Refuse a filter that names too many distinct members; never shorten it.

    Pass only members that a filter names. Members that rows or columns list
    are not a filter and have no limit here.
    """
    selected = len(set(members))
    limit = get_settings().FILTER_MEMBER_LIMIT
    if selected > limit:
        raise FilterMemberLimitError(field, selected, limit)
