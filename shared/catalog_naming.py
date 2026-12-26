"""Qualified model catalog and field spelling shared with XMLA."""

import re

_UNQUOTED_FIELD = re.compile(
    r"(?P<catalog>[A-Za-z][A-Za-z0-9_-]*(?:__[A-Za-z0-9_-]+){2,})\.(?P<field>[A-Za-z_][A-Za-z0-9_]*)"
)

CATALOG_PART_SEPARATOR = "__"
# Persisted tenant/project/model/persona slugs allow 64 characters each;
# a fact-group slug allows 128. All five parts can appear in one catalogue.
CATALOG_NAME_MAX_LENGTH = 4 * 64 + 128 + 4 * len(CATALOG_PART_SEPARATOR)

# A published field (dimension, measure, calculated field, KPI) keeps its model
# name, which the model schemas persist with up to 255 characters. An inline
# KPI field is published behind this prefix.
FIELD_NAME_MAX_LENGTH = 255
KPI_FIELD_PREFIX = "[KPI] "


def refuse_catalog_separator(slug: str, *, label: str = "Slug") -> None:
    """Raise ``ValueError`` when a new slug holds the separator of catalogue names.

    Excel and Power BI address a model as ``tenant__project__model``. A name
    with two underscores in a row makes that text readable in two ways: the
    sign-in would take another tenant from it, and two models could share one
    catalogue name. Only a name that is being given is checked, by creation,
    rename or import. A name that already exists is never refused.
    """
    if CATALOG_PART_SEPARATOR in slug:
        raise ValueError(
            f"{label} '{slug}' has two underscores in a row. Excel and Power BI use them to "
            "separate the workspace, project and model names. Use a single underscore instead."
        )


def jdbc_adapter_relation_name(model_slug: str, table_alias: str) -> str:
    """The catalogue spelling of a declared table inside one model."""
    def identifier(value: str) -> str:
        value = re.sub(r"[^a-z0-9_]+", "_", value.lower())
        value = re.sub(r"_+", "_", value).strip("_")
        return f"field_{value}" if value and value[0].isdigit() else value

    alias = identifier(table_alias)
    return f"{identifier(model_slug)}__{alias}" if alias else ""


def build_catalog_name(
    tenant_slug: str, project_slug: str, model_slug: str, persona_slug: str = "",
    fact_group_slug: str = "",
) -> str:
    """Tenant, project, model, then the persona and the fact group when the catalogue is a view of one."""
    parts = [part for part in (tenant_slug, project_slug, model_slug) if part]
    parts += [part for part in (persona_slug, fact_group_slug) if part]
    return CATALOG_PART_SEPARATOR.join(parts)


def catalog_views(personas, fact_groups):
    """Every catalogue of one model as (persona, fact group, label suffix).

    ``fact_groups`` maps a persona slug ("" for the whole model) to the groups
    that caller can use. A model with fewer than two groups has no group view.
    """
    views = []
    for persona in [None, *[p for p in personas if p.get("slug")]]:
        slug = persona["slug"] if persona else ""
        label = f' ({persona.get("description") or persona.get("name") or slug})' if persona else ""
        views.append((persona, None, label))
        for group in fact_groups.get(slug) or []:
            views.append((persona, group, f' {group["name"]}{label}'))
    return views


def split_qualified_field(name: str) -> tuple[str, str] | None:
    """Split at the field dot; catalog components may themselves contain `__`."""
    catalog, dot, field = name.rpartition(".")
    if not dot or not catalog or not field:
        return None
    return catalog, field


def quote_hyphenated_catalog_fields(sql: str) -> str:
    """Quote a qualified catalog containing a hyphen without changing literals."""
    result: list[str] = []
    index = 0
    while index < len(sql):
        start = index
        if sql.startswith("--", index):
            end = sql.find("\n", index)
            index = len(sql) if end < 0 else end
        elif sql.startswith("/*", index):
            end = sql.find("*/", index + 2)
            index = len(sql) if end < 0 else end + 2
        elif sql[index] in {"'", '"'}:
            quote = sql[index]
            index += 1
            while index < len(sql):
                if quote == "'" and sql[index] == "\\" and index + 1 < len(sql):
                    index += 2
                    continue
                if sql[index] == quote:
                    index += 1
                    if index < len(sql) and sql[index] == quote:
                        index += 1
                        continue
                    break
                index += 1
        else:
            match = _UNQUOTED_FIELD.match(sql, index)
            if (match is not None and "-" in match.group("catalog")
                    and "--" not in match.group("catalog")
                    and (index == 0 or not (sql[index - 1].isalnum() or sql[index - 1] in {'_', '.', '"'}))):
                result.append(f'"{match.group("catalog")}".{match.group("field")}')
                index = match.end()
                continue
            index += 1
        result.append(sql[start:index])
    return "".join(result)
