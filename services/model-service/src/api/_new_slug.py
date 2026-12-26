"""The catalogue-name rule as an API refusal."""
from fastapi import HTTPException, status

from shared.catalog_naming import refuse_catalog_separator


def refuse_ambiguous_slug(slug: str) -> None:
    """Answer 422 when a new tenant, project or model slug breaks the rule."""
    try:
        refuse_catalog_separator(slug)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc),
        ) from exc
