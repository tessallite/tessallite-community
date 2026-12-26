"""Faithful SQLAlchemy scalar-result view for query-router test doubles."""
from __future__ import annotations

from collections.abc import Iterable
from unittest.mock import AsyncMock, MagicMock

from sqlalchemy.exc import MultipleResultsFound, NoResultFound


class ScalarResult:
    """Small, copy-preserving subset of SQLAlchemy ``ScalarResult``.

    The scalar projection is deliberately separate from the outer ``Result``
    fake. That boundary prevents query-router tests from masking an invalid
    use of Result-only accessors after ``scalars()``.
    """

    def __init__(self, rows: Iterable[object]):
        self._rows = list(rows)

    def all(self) -> list[object]:
        return list(self._rows)

    def first(self) -> object | None:
        return self._rows[0] if self._rows else None

    def one(self) -> object:
        if not self._rows:
            raise NoResultFound
        if len(self._rows) > 1:
            raise MultipleResultsFound
        return self._rows[0]

    def one_or_none(self) -> object | None:
        if len(self._rows) > 1:
            raise MultipleResultsFound
        return self._rows[0] if self._rows else None

    def unique(self) -> "ScalarResult":
        return self


def empty_metadata_session() -> AsyncMock:
    """An async session whose SQLAlchemy results and savepoint factories are synchronous."""
    result = MagicMock()
    result.all.return_value = []
    result.first.return_value = None
    result.scalar_one_or_none.return_value = None
    result.scalars.return_value = ScalarResult(())
    return AsyncMock(
        info={},
        get=AsyncMock(return_value=None),
        execute=AsyncMock(return_value=result),
        begin_nested=MagicMock(),
    )
