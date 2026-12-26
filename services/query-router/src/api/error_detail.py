"""Translate typed semantic refusals into client error details."""

from shared.filter_member_limit import FilterMemberLimitError


def client_bind_error_detail(exc: ValueError) -> str | dict[str, str | int]:
    """Preserve producer-declared refusal types and SQLSTATE."""
    from src.ir.logical_query import UnsupportedComposedQueryError

    if isinstance(exc, FilterMemberLimitError):
        return {"message": str(exc), "error_type": exc.error_type, "selected": exc.selected, "limit": exc.limit}
    error_type = getattr(exc, "error_type", None)
    if not (isinstance(error_type, str) and error_type) and isinstance(
        exc, UnsupportedComposedQueryError
    ):
        from src.api.query_contracts import _composed_query_unsupported_detail

        return _composed_query_unsupported_detail(exc)
    if isinstance(error_type, str) and error_type:
        return {"message": str(exc), "error_type": error_type}
    sqlstate = getattr(exc, "sqlstate", None)
    if isinstance(sqlstate, str) and sqlstate:
        return {"message": str(exc), "sqlstate": sqlstate}
    return str(exc)
