"""Reference names shared by authoring and deployed lookup."""

import re

# New or renamed SQL lists use a single unquoted identifier token; deployed
# snapshots can still contain quoted names with internal spaces.
_SQL_LIST_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def reference_key(name: str) -> str:
    """Keep an authored prefix, or supply the one used in SQL."""
    return "@" + name.removeprefix("@").lower()


def reference_spellings(name: str) -> tuple[str, ...]:
    """Stored spellings that resolve to this key, for locked authoring checks."""
    key = reference_key(name)
    return (key,) if key.startswith("@@") else (key[1:], key)


def validate_set_name(name: str, list_type: str | None) -> None:
    """Validate an authored or edited named-set name."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("A named set needs a non-empty name.")
    if list_type == "sql_fixed" and not _SQL_LIST_NAME.fullmatch(name):
        raise ValueError(
            f"Named list reference name must start with a letter or underscore "
            f"and contain only letters, digits, or underscores (got '{name}'). "
            f"Use display_name for a human-readable label."
        )


def validate_deployed_set_name(name: object, list_type: str | None) -> None:
    """Validate a deployed named-set identity for serving lookup.

    MDX sets retain any non-empty authored name (such as ``@@Board``).
    Deployed SQL lists can be addressed bare (``@Channels``) or quoted
    (``@"Top 10 Channels by Volume"``), so internal spaces remain valid while
    blank names, surrounding spaces and repeated ``@`` sigils are rejected.
    """
    if not isinstance(name, str) or not name.strip():
        raise ValueError("A named set needs a non-empty name.")
    if list_type == "sql_fixed":
        named_query_name(name)


def named_query_name(name: str) -> str:
    """Quoted SQL references allow internal spaces. Only one optional sigil is syntax."""
    if not isinstance(name, str):
        raise ValueError("Use a non-empty Named Query name without surrounding spaces or repeated @.")
    bare = name.removeprefix("@")
    if not bare or bare != bare.strip() or bare.startswith("@"):
        raise ValueError("Use a non-empty Named Query name without surrounding spaces or repeated @.")
    return name
