"""Diagnostic rules for presentation labels derived from returned fields."""


def presentation_rule(fields: list[str], label: str) -> str:
    return f"values {', '.join(fields)} are labelled as {label} for presentation"
