"""Lane 13: the agent prepares queries and presents returned values only."""
from __future__ import annotations

import ast
from pathlib import Path


SRC = Path(__file__).resolve().parents[1] / "src"
REMOVED = (
    "evaluate_combine", "CompoundQueryToolCall", "share_of_total",
    "_composition_share_rows", "_outside_persona_scope", "src.recipes",
    "list_model_attributes", "_load_hidden_column_ids", "_load_hidden_uda_ids",
    "_is_visible",
)
ROW_MODULES = {"planning", "narrate", "judge", "exec"}


def test_disclosure_is_one_diagnostic_rule():
    """The owner moved per-value answer notes to one rule in diagnostics."""
    from src.planning.disclosure import presentation_rule

    assert presentation_rule(["year", "quarter"], "Year/Quarter") == (
        "values year, quarter are labelled as Year/Quarter for presentation"
    )


def _row_mutations(path: Path, source: str) -> list[tuple[str | None, str, str]]:
    tree = ast.parse(source)
    found = []
    owners: dict[int, str | None] = {}

    class FunctionOwners(ast.NodeVisitor):
        current: str | None = None

        def generic_visit(self, node):
            owners[id(node)] = self.current
            super().generic_visit(node)

        def visit_FunctionDef(self, node):
            previous = self.current
            self.current = node.name
            self.generic_visit(node)
            self.current = previous

        visit_AsyncFunctionDef = visit_FunctionDef

    FunctionOwners().visit(tree)
    row_returning = {
        node.name for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.returns is not None and "list[dict" in ast.unparse(node.returns)
    }
    for node in ast.walk(tree):
        function = owners.get(id(node))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            receiver = node.func.value
            if isinstance(receiver, ast.Name) and (
                receiver.id in {"row", "updated", "shaped"}
                or function in row_returning and receiver.id != "units"
            ):
                if node.func.attr in {"update", "setdefault", "__setitem__"}:
                    found.append((function, receiver.id, node.func.attr))
        if not isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        for target in targets:
            if isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name):
                if (
                    target.value.id in {"row", "updated", "shaped"}
                    or function in row_returning and target.value.id != "units"
                ):
                    found.append((function, target.value.id, ast.unparse(target.slice)))
    return found


def test_agent_has_no_retired_calculation_or_visibility_symbols():
    """Restoring a removed tool, arithmetic fixture or name gate must fail."""
    sources = {p: p.read_text() for p in SRC.rglob("*.py")}
    for path, source in sources.items():
        assert not any(symbol in source for symbol in REMOVED), path


def test_row_mutations_are_only_disclosed_period_presentations():
    """Any added number/key fails; the two presentation relabels require disclosure."""
    allowed = {
        ("planning/shape.py", "_shape_rows", "row", "period_col"),
        ("exec/query.py", "format_grained_dimension_values", "updated", "alias"),
        ("narrate/formatting.py", "format_rows", "new_row", "col"),
    }
    seen = set()
    for folder in ROW_MODULES:
        for path in (SRC / folder).rglob("*.py"):
            source = path.read_text()
            relative = path.relative_to(SRC).as_posix()
            for function, variable, key in _row_mutations(path, source):
                item = (relative, function, variable, key)
                assert item in allowed, f"Undisclosed or numeric row key: {item}"
                seen.add(item)
    assert seen == allowed

    shape = (SRC / "planning/shape.py").read_text()
    query = (SRC / "exec/query.py").read_text()
    assert "presentation_rule(" in shape
    assert "contract._presentation_disclosures.append(" in shape
    assert "presentation_rule(" in query
    assert "disclosures.append(note)" in query
    assert "if alias in updated:" in query
    assert "for col in columns:" in (SRC / "narrate/formatting.py").read_text()


def test_structural_guard_rejects_added_numeric_and_undisclosed_key():
    """The AST guard must detect both a calculated measure and a stray label."""
    for line in ('row["share"] = 0.25', 'row["period_extra"] = "2026-Q1"'):
        source = "def bad(rows):\n    row = dict(rows[0])\n    " + line + "\n    return [row]\n"
        assert all(
            ("planning/shape.py", function, variable, key) not in {
                ("planning/shape.py", "_shape_rows", "row", "period_col"),
                ("exec/query.py", "format_grained_dimension_values", "updated", "alias"),
            }
            for function, variable, key in _row_mutations(SRC / "planning/shape.py", source)
        )
