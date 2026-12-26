"""Count of governed checks for one field-list build; request-local."""
from __future__ import annotations

import contextvars
import time
from dataclasses import dataclass, field


@dataclass
class FieldSurfaceBuild:
    started: float = field(default_factory=time.monotonic)
    checks: int = 0
    built: bool = False


current_build: contextvars.ContextVar[FieldSurfaceBuild | None] = contextvars.ContextVar(
    "field_surface_build", default=None,
)


def count_check() -> None:
    state = current_build.get()
    if state is not None:
        state.checks += 1
