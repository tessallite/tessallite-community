"""Binding failures shared by semantic renderers and the query router."""


class SemanticBindingError(ValueError):
    """Raised when a measure or dimension name cannot be resolved."""

    def __init__(self, message: str, *, reason: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason
