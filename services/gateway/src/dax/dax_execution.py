"""Request-local admission and concurrency for the existing DAX planner."""
from __future__ import annotations

import asyncio

from .tabular_model import CONFIG


class DaxExecution:
    """``text_order(sql, fields)`` answers whether the source orders the named
    text columns of ``sql`` as a DAX answer does (Bug-13175); without it a
    TOPN on text is cut by the gateway, never by the source."""

    def __init__(self, text_order=None) -> None:
        self.text_order = text_order
        self.max_statements = int(CONFIG["dax"]["max_governed_statements"])
        self.max_parallel = int(CONFIG["dax"]["max_parallel_statements"])
        if min(self.max_statements, self.max_parallel) < 1:
            raise ValueError("DAX statement and concurrency limits must be positive.")
        self._original = self._bounded = None

    def admit(self, statements: int) -> None:
        if statements > self.max_statements:
            raise ValueError(
                f"DAX request requires too many governed statements; at most {self.max_statements} are allowed."
            )

    def bind(self, execute):
        # Table variables memoize by callback identity across EVALUATEs.
        if execute is self._bounded or execute is self._original:
            return self._bounded
        semaphore = asyncio.Semaphore(self.max_parallel)
        submitted = 0

        async def bounded(sql):
            nonlocal submitted
            submitted += 1
            self.admit(submitted)
            async with semaphore:
                return await execute(sql)

        self._original, self._bounded = execute, bounded
        return bounded
