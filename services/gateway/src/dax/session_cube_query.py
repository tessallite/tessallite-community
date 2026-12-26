"""Lower private grouping coordinates to the existing governed query owner.

No numeric value is combined here. Each requested coordinate is a source
member selection at the requested grain; SUM, AVG, distinct count, variants
and security remain the router's operations. The adapter adds only the
client-declared coordinate to each returned row.
"""
from __future__ import annotations

import copy
import itertools
import math
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.simplify import simplify

from shared.connector_qualify import quote_identifier
from shared.saved_query import saved_query_over_model
from shared.semantic.hierarchy_resolver import resolve_hierarchy_dimension_map
from src.dax.cube_model import hierarchy_unique_name_for
from src.dax.member_uname import (
    member_key_identity,
    member_uname_has_typed_key,
    parse_member_uname,
    resolve_legacy_member_key_path,
)
from src.dax.session_cubes import BoundSessionCube, object_name, reference_parts
from src.dax.subtotal_engine import GROUPING_MARKER_PREFIX


def _grouping_key_literal(value: Any) -> exp.Expression:
    # sqlglot converts Decimal to a string literal by default, and its
    # Literal.number negates through abs(), which rounds to 28 digits.
    if isinstance(value, Decimal) and value.is_finite():
        literal = exp.Literal(this=str(value.copy_abs()), is_string=False)
        return exp.Neg(this=literal) if value.is_signed() else literal
    return exp.convert(value)


def _constant(node) -> tuple[bool, Any]:
    """``(True, value)`` for a literal, typed: text, number (Decimal), bool or NULL."""
    if isinstance(node, exp.Paren):
        return _constant(node.this)
    if isinstance(node, exp.Null):
        return True, None
    if isinstance(node, exp.Boolean):
        return True, bool(node.this)
    if isinstance(node, exp.Literal):
        if node.is_string:
            return True, str(node.this)
        try:
            number = Decimal(str(node.this))
        except InvalidOperation:
            return False, None
        return (True, number) if number.is_finite() else (False, None)
    if isinstance(node, exp.Neg):
        known, value = _constant(node.this)
        if known and isinstance(value, Decimal):
            return True, value.copy_negate()
    return False, None


def _order_by_columns(tree: exp.Select, columns: dict[str, exp.Column]) -> exp.Order | None:
    """The plain column terms of the ORDER BY that name one of *columns*, rewritten to it."""
    order = tree.args.get("order")
    terms = []
    for term in order.expressions if order else ():
        if isinstance(term.this, exp.Column) and term.this.name in columns:
            term = term.copy()
            term.set("this", columns[term.this.name].copy())
            terms.append(term)
    return exp.Order(expressions=terms) if terms else None


def _decide_constants(node):
    """Decide a comparison between two member keys here, by typed identity.

    A grouping coordinate reaches the filter as a constant. Two constants of
    one kind (text, number or boolean) are decided here, so the source is not
    asked to compare two constants; numbers compare by value (5.00 equals 5).
    Constants of different kinds are not decided by their text: the comparison
    is left as written for the source to answer.
    """
    if isinstance(node, (exp.EQ, exp.NEQ)):
        (left_known, left), (right_known, right) = _constant(node.this), _constant(node.expression)
        if left_known and right_known:
            if left is None or right is None:
                return exp.null()
            if type(left) is not type(right):
                return node
            return exp.convert(
                (member_key_identity(left) == member_key_identity(right)) == isinstance(node, exp.EQ)
            )
    if isinstance(node, exp.In) and node.args.get("query") is None:
        known, value = _constant(node.this)
        options = [_constant(option) for option in node.expressions]
        if known and options and all(option_known for option_known, _value in options):
            if value is None:
                return exp.null()
            present = [option for _known, option in options if option is not None]
            if any(type(option) is not type(value) for option in present):
                return node
            if member_key_identity(value) in {member_key_identity(option) for option in present}:
                return exp.true()
            # Bug-11587: SQL three-valued logic. No match with a NULL option
            # is UNKNOWN, so NOT IN excludes the member as well.
            if any(option is None for _known, option in options):
                return exp.null()
            return exp.false()
    return node


class SessionCubeQuery:
    """One Execute's bound view, member context and query budget.

    This state is request-local. Only original definitions live in the session
    store; field grants, member populations and values are never cached here
    across tokens, personas, model versions or requests.
    """

    def __init__(
        self, view: BoundSessionCube, source_dimensions: list[dict],
        source_hierarchies: list[dict], *, model_slug: str,
        query_budget: int, member_limit: int,
        member_predicate: Callable[[list[list[tuple[str, Any]]]], str],
        other_caption: str,
    ):
        self.view = view
        self.other_caption = other_caption
        self.measure_names = {measure["name"] for measure in view.measures}
        self.model_slug = model_slug
        self.query_budget = query_budget
        self.member_limit = member_limit
        self.member_predicate = member_predicate
        self.queries = 0
        self.source_context: dict[str, Any] = {}
        self.source_metadata: dict[str, Any] = {}
        self.populations: dict[str, list[dict]] = {}
        self.source_selections: list[list[list[tuple[str, Any]]]] = []
        self.columns: dict[str, str] = {
            m["name"]: m["session_source_name"] for m in view.measures
        }
        self.dimensions: list[dict] = []
        self.hierarchies: list[dict] = []
        self.groupings: dict[str, dict] = {}
        _, source_levels, _ = resolve_hierarchy_dimension_map(
            source_dimensions, source_hierarchies,
        )
        for dimension in view.dimensions:
            if dimension.get("source") != "hierarchy":
                self.dimensions.append(copy.deepcopy(dimension))
                self.columns[dimension["name"]] = dimension["session_source_name"]
                self._source_selection(dimension, [dimension["session_source_name"]])
                continue
            original = dimension.get("session_source_dimension") or dimension
            source_name = original.get("session_source_name") or original["name"]
            original_levels = sorted(original.get("levels") or [], key=lambda x: x.get("ordinal", 0))
            source_level_columns = (
                source_levels.get(source_name.lower()) if original.get("source") == "hierarchy" else None
            )
            source_names = [
                source_level_columns.get(str(level["name"]).lower())
                for level in original_levels
            ] if source_level_columns else [source_name]
            if any(name is None for name in source_names):
                raise ValueError("A grouped source level cannot be resolved on the served model.")
            hierarchy = copy.deepcopy(dimension)
            hierarchy["levels"] = [
                {"name": level["name"], "ordinal": index,
                 "session_grouping": bool(level.get("session_grouping"))}
                for index, level in enumerate(dimension.get("levels") or [])
            ]
            self.hierarchies.append(hierarchy)
            if dimension.get("session_source_dimension"):
                self.groupings[dimension["name"]] = {
                    "dimension": dimension, "source_names": source_names,
                    "source_level_names": [level["name"] for level in original_levels],
                    "source_types": [
                        str(level.get("data_type") or original.get("data_type") or "").strip().casefold()
                        for level in (original_levels or [original])
                    ],
                }
            else:
                self._source_selection(dimension, source_names)
                for level, source_name in zip(hierarchy["levels"], source_names):
                    self.columns[f'{hierarchy["name"]}.{level["name"]}'] = source_name

        # Use the same level resolver as translation, subtotal planning and
        # response building, including its unambiguous bare-level aliases.
        _, levels, _ = resolve_hierarchy_dimension_map(self.dimensions, self.hierarchies)
        for hierarchy in self.hierarchies:
            mapping = levels[hierarchy["name"].lower()]
            grouping = self.groupings.get(hierarchy["name"])
            if grouping is not None:
                grouping["level_columns"] = [mapping[level["name"].lower()] for level in hierarchy["levels"]]
            else:
                for level in hierarchy["levels"]:
                    qualified = f'{hierarchy["name"]}.{level["name"]}'
                    if qualified in self.columns:
                        self.columns[mapping[level["name"].lower()]] = self.columns[qualified]

    def _source_selection(self, dimension, source_names):
        selections = []
        for part in (dimension.get("session_definition") or {}).get("content", []):
            if part["kind"] != "member":
                continue
            _, _, grammar, keys = parse_member_uname(part["name"])
            if grammar not in {"key", "caption"} or not keys or len(keys) > len(source_names):
                raise ValueError("A source slice must name a member of its declared hierarchy.")
            selections.append(list(zip(source_names, keys)))
        if selections:
            self.source_selections.append(selections)

    async def _source(self, execute: Callable[..., Awaitable[dict]], **kwargs) -> dict:
        self.queries += 1
        if self.queries > self.query_budget:
            raise ValueError("The grouping request exceeds the existing subtotal query budget. Narrow the selection.")
        if self.source_selections:
            # Constrain the model relation before a saved query's projection,
            # grouping, ranking or limit, even inside report-filter subqueries.
            kwargs["sql"] = saved_query_over_model(
                kwargs["sql"], self.model_slug,
                model_filters=[self.member_predicate(selection) for selection in self.source_selections],
            )
        result = await execute(**kwargs)
        if result.get("truncated"):
            raise ValueError("The grouping request needs complete member context; the source result was truncated.")
        context = {key: result[key] for key in ("executed_deployed_version_id", "executed_deploy_epoch")
                   if key in result}
        if self.source_context and context != self.source_context:
            raise ValueError("The model deployment changed while the grouped answer was being read. Refresh and try again.")
        self.source_context = context
        # A synthetic view can combine several source reads. Its last child
        # alone cannot establish the fact group of the assembled answer.
        self.source_metadata = {
            key: value for key, value in result.items()
            if key not in {"rows", "columns", "executed_fact_group_id"}
        }
        return result

    def _declared_groups(self, grouping: dict) -> dict[int, list]:
        """Each grouping level's declared groups: (name, parent level, parent
        group, member key paths), read once per view from the CREATE statement."""
        if "declared_groups" in grouping:
            return grouping["declared_groups"]
        declaration = grouping["dimension"]["session_definition"]
        group_members: dict[int, list[tuple[str, int, str | None, list[tuple[tuple[Any, ...], bool, str | None]]]]] = defaultdict(list)
        written_levels = [part for part in declaration["content"] if part["kind"] == "level"
                          and object_name(part["name"]) != "(All)"]
        positions = {object_name(level["name"]).casefold(): i for i, level in enumerate(written_levels)}

        def member_paths(content):
            paths = []
            for element in content:
                if element["kind"] == "group":
                    paths.extend(member_paths(element["content"]))
                elif element["kind"] == "member":
                    _, level_name, grammar, keys = parse_member_uname(element["name"])
                    if grammar not in {"key", "caption"} or not keys:
                        raise ValueError("A group must select source members with complete keys.")
                    paths.append((
                        tuple(keys), member_uname_has_typed_key(element["name"]),
                        level_name,
                    ))
            return paths

        def groups(content, parent=None, parent_index=-1):
            for element in content:
                if element["kind"] != "group":
                    continue
                parts = reference_parts(element["name"])
                index = positions[parts[0][1].casefold()]
                if index <= parent_index:
                    raise ValueError("A nested group must be below its declared parent level.")
                group_name = parts[-1][1]
                group_members[index].append((group_name, parent_index, parent, member_paths(element["content"])))
                groups(element["content"], group_name, index)

        groups(declaration["content"])
        for declared in group_members.values():
            for group, *_rest in declared:
                if group.casefold() == self.other_caption.casefold():
                    # One name would stand for the group and for the items outside it.
                    raise ValueError(f'A group cannot be named "{group}": that name holds the items '
                                     "outside every group. Rename the group.")
        grouping["declared_groups"] = group_members
        return group_members

    def level_values(self, grouping: dict, raw: tuple, *, partial: bool = False) -> list:
        """The member a source key path has at each level of the grouped hierarchy.

        A grouping level holds the one group that lists the member, under the
        member's group at the parent level. Every member outside the groups
        sits under one member per parent, as Excel shows it ("Other").
        ``partial`` stops at the deepest source level the key path reaches.
        """
        group_members = self._declared_groups(grouping)
        keys = tuple(raw)
        from src.dax.member_uname import member_key_prefix_matches
        values: list = []
        source_index = 0
        group_values_by_level: dict[int, Any] = {}
        for index, level in enumerate(grouping["dimension"]["levels"]):
            if level.get("session_grouping"):
                if partial and source_index >= len(raw):
                    break
                def legacy_path(path, typed, level_name):
                    if typed:
                        return path
                    if "source_row_paths" in grouping:
                        return resolve_legacy_member_key_path(
                            path, level_name=level_name,
                            level_names=grouping.get("source_level_names") or [],
                            row_paths=grouping["source_row_paths"],
                        )
                    return resolve_legacy_member_key_path(
                        path, grouping.get("source_key_domains") or [],
                        level_name=level_name,
                        level_names=grouping.get("source_level_names") or [],
                        expected_prefix=keys,
                    )

                matches = [group for group, parent_level_index, parent_group, paths in group_members[index]
                           if (parent_group is None or parent_group == group_values_by_level.get(parent_level_index))
                           and any(member_key_prefix_matches(
                               keys, legacy_path(path, typed, level_name)
                           ) for path, typed, level_name in paths)]
                if len(matches) > 1:
                    raise ValueError("A source member belongs to two groups at the same hierarchy coordinate.")
                value = matches[0] if matches else self.other_caption
                group_values_by_level[index] = value
            else:
                if source_index >= len(raw):
                    if partial:
                        break
                    raise ValueError("A grouping view declares more source levels than its source hierarchy.")
                value = raw[source_index]
                source_index += 1
            values.append(value)
        return values

    async def _population(self, grouping: dict, execute, kwargs) -> list[dict]:
        name = grouping["dimension"]["name"]
        if name in self.populations:
            return self.populations[name]
        source_names = grouping["source_names"]
        columns = ", ".join(quote_identifier("postgres", column) for column in source_names)
        result = await self._source(
            execute, **{**kwargs, "sql": f'SELECT DISTINCT {columns} FROM '
                        f'{quote_identifier("postgres", self.model_slug)} ORDER BY {columns} '
                        f'LIMIT {self.member_limit + 1}',
                        "grouping_sets": None, "caption_dimensions": None},
        )
        rows = result.get("rows") or []
        if len(rows) > self.member_limit:
            # Bug-11342: every item of the field is read, whatever the report
            # filters, so filtering first does not bring a field under the limit.
            raise ValueError("This field has more items than a grouped view supports, "
                             "even when the PivotTable is filtered. Ask for a grouping in the model.")
        # Restore declared source keys before matching saved typed group paths.
        source_types = grouping.get("source_types") or []
        from shared.typed_member_ref import decode_member_source_value
        def source_value(index, value):
            declared_type = source_types[index] if index < len(source_types) else None
            return decode_member_source_value(value, declared_type)
        # Use the actual, complete source population to resolve legacy textual
        # keys against declared key types. Mixed-type spelling collisions remain
        # ambiguous and fail closed rather than placing rows in Other.
        source_rows = [
            tuple(source_value(index, row.get(column))
                  for index, column in enumerate(source_names))
            for row in rows
        ]
        grouping["source_row_paths"] = source_rows
        source_key_domains = []
        for index in range(len(source_names)):
            seen, domain = set(), []
            for raw in source_rows:
                value = raw[index]
                identity = member_key_identity(value)
                if identity not in seen:
                    seen.add(identity)
                    domain.append(value)
            source_key_domains.append(domain)
        grouping["source_key_domains"] = source_key_domains
        levels = grouping["dimension"]["levels"]
        population = []
        for row, raw in zip(rows, source_rows):
            level_values = self.level_values(grouping, raw)
            values, source_columns = {}, {}
            source_index = 0
            for index, level in enumerate(levels):
                source_column = None
                if not level.get("session_grouping"):
                    source_column = source_names[source_index]
                    source_index += 1
                values[grouping["level_columns"][index]] = level_values[index]
                source_columns[grouping["level_columns"][index]] = source_column
            population.append({"values": values, "source_columns": source_columns,
                               "path": list(zip(source_names, raw))})
        population = self._in_view_order(grouping, population)
        self.populations[name] = population
        return population

    def _in_view_order(self, grouping: dict, population: list[dict]) -> list[dict]:
        """Order members as Analysis Services does: under each parent the groups
        as declared, then the ungrouped rest, and source members in source order."""
        declared = self._declared_groups(grouping)
        first_seen: dict[tuple, int] = {}

        def rank(item):
            path, ranks = (), []
            for index, column in enumerate(grouping["level_columns"]):
                value = item["values"][column]
                path += (member_key_identity(value),)
                names = [group[0] for group in declared[index]] if index in declared else []
                ranks.append(names.index(value) if value in names else
                             len(names) + first_seen.setdefault(path, len(first_seen)))
            return ranks

        return sorted(population, key=rank)

    async def execute(self, execute, **kwargs) -> dict:
        """Lower every main/subtotal/denominator query through one funnel."""
        tree = sqlglot.parse_one(kwargs["sql"], read="postgres")
        if not isinstance(tree, exp.Select):
            raise ValueError("A grouping view requires a SELECT over its model.")
        if kwargs.get("grouping_sets"):
            grain_union = [expression.name for expression in tree.args["group"].expressions]
            rows, names = [], []
            for grain in kwargs["grouping_sets"]:
                query = tree.copy()
                query.set("order", _order_by_columns(tree, {name: exp.column(name, quoted=True) for name in grain}))
                query.set("expressions", [expression.copy() for expression in tree.expressions
                                          if expression.alias_or_name not in grain_union
                                          or expression.alias_or_name in grain])
                query.set("group", exp.Group(expressions=[exp.column(c, quoted=True) for c in grain])
                          if grain else exp.Group(expressions=[exp.Tuple(expressions=[])]))
                result = await self.execute(execute, **{**kwargs, "sql": query.sql(dialect="postgres"), "grouping_sets": None})
                names = list(dict.fromkeys([*grain_union, *[GROUPING_MARKER_PREFIX + d for d in grain_union], *result["columns"]]))
                for row in result["rows"]:
                    rows.append({**{d: None for d in grain_union}, **row,
                                 **{GROUPING_MARKER_PREFIX + d: int(d not in grain) for d in grain_union}})
            return {**self.source_metadata, "columns": names, "rows": rows}

        used = {column.name for column in tree.find_all(exp.Column)}
        selected_groups = [group for group in self.groupings.values()
                           if used.intersection(group["level_columns"])]
        if not selected_groups:
            def rename(node):
                if isinstance(node, exp.Column) and node.name in self.columns:
                    return exp.column(self.columns[node.name], quoted=True)
                return node
            original_columns = [expression.alias_or_name for expression in tree.expressions]
            tree = tree.transform(rename)
            for expression, label in zip(tree.expressions, original_columns):
                if isinstance(expression, exp.Column) and expression.name != label:
                    expression.replace(exp.alias_(expression.copy(), label, quoted=True))
            return await self._source(execute, **{**kwargs, "sql": tree.sql(dialect="postgres")})
        if tree.args.get("limit") is not None or tree.args.get("offset") is not None:
            # Each coordinate is its own governed query; none of them can rank the view.
            raise ValueError("A top or bottom filter is not available on a grouping view. "
                             "Remove the filter, or apply it on the model's own fields.")
        group = tree.args.get("group")
        distinct = tree.args.get("distinct")
        # Bug-11740: SELECT DISTINCT without GROUP BY groups by its projected columns.
        grain = ({expression.name for expression in group.expressions} if group else
                 {expression.name for expression in tree.expressions if isinstance(expression, exp.Column)}
                 if distinct and not distinct.args.get("on") else set())
        alternatives = []
        for grouping in selected_groups:
            population = await self._population(grouping, execute, kwargs)
            # The requested coordinate includes filter-only levels too. Keeping
            # those here lets a leaf, parent and All query use the same selection.
            active = [column for column in grouping["level_columns"] if column in grain]
            buckets = {}
            for item in population:
                # JSONB grouping values may be mappings/lists. Group by the
                # established stable typed identity while retaining raw values
                # for emitted coordinates and source predicates.
                key = tuple(member_key_identity(item["values"][column]) for column in active)
                buckets.setdefault(key, {"values": {column: item["values"][column] for column in active}, "members": []})["members"].append(item)
            # Ordinary coordinates have a declared source grain. Batch them at
            # that grain; private coordinates retain an exact union query.
            # A leaf beneath a private parent can share a query within that
            # parent's context too. Only identity is attached here, never a
            # measure value computed from other measure values.
            contexts = {}
            for coordinate in buckets.values():
                source_columns = {
                    column: coordinate["members"][0]["source_columns"][column]
                    for column in active
                    if coordinate["members"][0]["source_columns"][column] is not None
                    and all(member["source_columns"][column] == coordinate["members"][0]["source_columns"][column]
                            for member in coordinate["members"])
                }
                fixed = {column: value for column, value in coordinate["values"].items()
                         if column not in source_columns}
                key = (
                    tuple(source_columns.items()),
                    tuple((column, member_key_identity(value)) for column, value in fixed.items()),
                )
                context = contexts.setdefault(key, {"values": fixed, "source_columns": source_columns, "members": []})
                context["members"].extend(coordinate["members"])
            alternatives.append(list(contexts.values()))
        # Every combination of the groups' source members becomes one predicate
        # below. Their number is the product of the populations, so it is
        # bounded before anything is built, by the limit one population has.
        if math.prod(sum(len(coordinate["members"]) for coordinate in alternative)
                     for alternative in alternatives) > self.member_limit:
            raise ValueError("The grouping request combines too many members. Narrow the selection.")
        out_rows, out_columns = [], [expression.alias_or_name for expression in tree.expressions]
        # Bug-11740: answered from the governed member keys only when the query
        # is a grouping of those keys (GROUP BY or DISTINCT) with no HAVING;
        # every other shape keeps governed execution below.
        dimension_only = (
            len(selected_groups) == 1
            and used <= set(selected_groups[0]["level_columns"])
            and all(isinstance(expression, exp.Column) for expression in tree.expressions)
            and bool(grain) and tree.args.get("having") is None
        )
        for combination in itertools.product(*alternatives):
            values = {column: value for coordinate in combination for column, value in coordinate["values"].items()}
            source_columns = {column: source for coordinate in combination
                              for column, source in coordinate["source_columns"].items()}
            query = tree.copy()
            original_where = tree.args.get("where")
            query.set("where", None)

            def lower(node):
                if isinstance(node, exp.Column):
                    if node.name in values:
                        return _grouping_key_literal(values[node.name])
                    if node.name in source_columns:
                        return exp.column(source_columns[node.name], quoted=True)
                    if node.name in self.columns:
                        return exp.column(self.columns[node.name], quoted=True)
                return node

            if dimension_only:
                surviving = []
                folded = True
                for (member,) in itertools.product(*(coordinate["members"] for coordinate in combination)):
                    member_values = member["values"]

                    def lower_filter(node):
                        if isinstance(node, exp.Column) and node.name in member_values:
                            return _grouping_key_literal(member_values[node.name])
                        return lower(node)

                    condition = (simplify(original_where.this.transform(lower_filter).transform(_decide_constants))
                                 if original_where else exp.true())
                    if not isinstance(condition, (exp.Null, exp.Boolean)):
                        folded = False
                        break
                    if condition == exp.true():
                        surviving.append(member)
                if folded:
                    if not surviving:
                        continue
                    if source_columns:
                        seen_rows = set()
                        for member in surviving:
                            row = {
                                **{column: member["values"][column] for column in source_columns if column in out_columns},
                                **{column: value for column, value in values.items() if column in grain or column in out_columns},
                            }
                            row_key = tuple(member_key_identity(row.get(column)) for column in out_columns)
                            if row_key not in seen_rows:
                                seen_rows.add(row_key)
                                out_rows.append(row)
                    else:
                        out_rows.append({
                            column: value for column, value in values.items()
                            if column in grain or column in out_columns
                        })
                    continue

            # Constants identify the coordinate only in gateway result rows.
            # Remove them from SQL rather than changing a semantic projection
            # into a calculated field or binding it against a full model.
            visible = [expression.copy() for expression in tree.expressions
                       if not (isinstance(expression, exp.Column) and expression.name in values)]
            visible = [exp.alias_(expression, expression.name, quoted=True)
                       if isinstance(expression, exp.Column) and expression.name in {**self.columns, **source_columns}
                       else expression for expression in visible]
            query.set("expressions", visible)
            query = query.transform(lower)
            if group:
                source_grain = [expression.transform(lower) for expression in group.expressions
                                if expression.name not in values]
                bare_measure = any(
                    isinstance((expression.this if isinstance(expression, exp.Alias) else expression), exp.Column)
                    and (expression.this if isinstance(expression, exp.Alias) else expression).name in self.measure_names
                    for expression in visible
                )
                source_grain = list(dict.fromkeys(source_grain))
                query.set("group", exp.Group(expressions=source_grain) if source_grain else
                          exp.Group(expressions=[exp.Tuple(expressions=[])]) if bare_measure else None)
            # The axis lists members as the rows bring them, so each coordinate
            # keeps the requested order of the source columns it still groups by.
            query.set("order", _order_by_columns(tree, {
                expression.name: lowered for expression in tree.find_all(exp.Column)
                if expression.name in grain and isinstance(lowered := lower(expression), exp.Column)
            }))
            query.set("limit", None)
            predicates = []
            if original_where is None:
                # These independent populations are rectangular by construction.
                # Keep each hierarchy's exact union rather than expanding leaves.
                predicates.append(exp.and_(*[
                    sqlglot.parse_one(self.member_predicate([member["path"] for member in coordinate["members"]]),
                                      read="postgres")
                    for coordinate in combination
                ]))
            for members in (itertools.product(*(coordinate["members"] for coordinate in combination))
                            if original_where else ()):
                member_values = {column: value for member in members for column, value in member["values"].items()}

                def lower_filter(node):
                    if isinstance(node, exp.Column) and node.name in member_values:
                        return _grouping_key_literal(member_values[node.name])
                    return lower(node)

                condition = (simplify(original_where.this.transform(lower_filter).transform(_decide_constants))
                             if original_where else exp.true())
                if isinstance(condition, (exp.Null, exp.Boolean)) and condition != exp.true():
                    continue
                source_conditions = [sqlglot.parse_one(self.member_predicate([member["path"]]), read="postgres")
                                     for member in members]
                predicates.append(exp.and_(*source_conditions, condition))
            if not predicates:
                continue
            query.set("where", exp.Where(this=exp.or_(*predicates)))
            if not query.expressions:
                query.select(exp.Literal.number(1), copy=False)
                query.set("distinct", exp.Distinct())
            result = await self._source(execute, **{**kwargs, "sql": query.sql(dialect="postgres"), "grouping_sets": None})
            # Result values are opaque. Only semantic aliases/coordinates change.
            inverse = {source: alias for alias, source in self.columns.items() if alias in out_columns}
            for row in result.get("rows") or []:
                out_rows.append({**{inverse.get(column, column): value for column, value in row.items()},
                                 **{column: value for column, value in values.items() if column in grain or column in out_columns}})
        out_rows = await self._in_requested_order(out_rows, tree, selected_groups, grain, execute, kwargs)
        return {**self.source_metadata, "columns": out_columns, "rows": out_rows}

    async def _in_requested_order(self, rows, tree, selected_groups, grain, execute, kwargs) -> list[dict]:
        """Rows of several coordinates in the order the query asks for.

        Each coordinate brings its rows sorted, but one coordinate can hold rows
        of several parents ("Other" of each country), and a field ordered before
        a grouped one is spread over them. A grouped level follows the view; for
        another field the source gives its member order, in one query over that
        field alone."""
        order = tree.args.get("order")
        terms = [term for term in (order.expressions if order else ())
                 if isinstance(term.this, exp.Column) and term.this.name in grain]
        grouped = {column: grouping for grouping in selected_groups for column in grouping["level_columns"]}
        while terms and terms[-1].this.name not in grouped:
            terms.pop()
        if len(rows) < 2 or not terms:
            return rows

        def positions(members, columns):
            known: dict[tuple, int] = {}
            for member in members:
                known.setdefault(tuple(member_key_identity(member[column]) for column in columns), len(known))
            return known

        keys = []
        for term in terms:
            name = term.this.name
            if name in grouped:
                levels = grouped[name]["level_columns"]
                columns = [column for column in levels[:levels.index(name) + 1] if column in grain]
                members = [item["values"] for item in await self._population(grouped[name], execute, kwargs)]
                sign = -1 if term.args.get("desc") else 1
            else:
                alone = tree.copy()
                for part in ("having", "distinct"):
                    alone.set(part, None)
                alone.set("expressions", [exp.column(name, quoted=True)])
                alone.set("group", exp.Group(expressions=[exp.column(name, quoted=True)]))
                alone.set("order", exp.Order(expressions=[term.copy()]))
                members = (await self.execute(execute, **{**kwargs, "sql": alone.sql(dialect="postgres")}))["rows"]
                columns, sign = [name], 1
            keys.append((columns, positions(members, columns), sign))

        return sorted(rows, key=lambda row: [
            sign * known.get(tuple(member_key_identity(row.get(column)) for column in columns), len(known))
            for columns, known, sign in keys
        ])

    async def member_data(self, execute, kwargs: dict, restrictions: dict) -> dict:
        """Give the existing rowset owner the same coordinate tree as Execute."""
        references = [value for key, values in restrictions.items()
                      if key.upper() in {"HIERARCHY_UNIQUE_NAME", "LEVEL_UNIQUE_NAME", "MEMBER_UNIQUE_NAME"}
                      for value in values]
        result = {}
        for grouping in self.groupings.values():
            dimension = grouping["dimension"]
            hierarchy = hierarchy_unique_name_for(dimension)
            if references and not any(reference == hierarchy or reference.startswith(hierarchy + ".")
                                      for reference in references):
                continue
            population = await self._population(grouping, execute, kwargs)
            levels = dimension["levels"]
            by_level = {str(index): {} for index in range(len(levels))}
            for item in population:
                path = []
                for index, column in enumerate(grouping["level_columns"]):
                    value = item["values"][column]
                    path.append(value)
                    identity = tuple(member_key_identity(value) for value in path)
                    by_level[str(index)].setdefault(identity, {
                        "name": path[-1], "key": path[-1], "caption": path[-1],
                        "key_path": list(path), "parent": path[-2] if index else "",
                        "level": levels[index]["name"],
                    })
            members = {}
            for index, values in by_level.items():
                members[index] = [dict(member, ordinal=ordinal) for ordinal, member in enumerate(values.values())]
            result[hierarchy] = {"members_by_level": members, "members": members.get("0", []),
                            "levels": [level["name"] for level in levels]}
        return result
