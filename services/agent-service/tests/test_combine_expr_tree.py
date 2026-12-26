"""The agent recipe evaluator was retired with compound queries (Bug-10363)."""
from pathlib import Path
import src.tools.spec as spec


def test_agent_has_no_recipe_evaluator_dependency():
    """Replaces expression arithmetic tests: the agent cannot import its old evaluator."""
    source = Path(spec.__file__).read_text()
    assert "src.recipes" not in source
