"""ML17 / F-018-13: deprecated named sets must not reach BI clients, and
certified sets carry a governance marker in MDSCHEMA_SETS."""
from src.dax.mdschema import _rows_sets


def test_rows_sets_marks_certified_in_description():
    rows = _rows_sets(
        "Cat",
        [
            {"name": "A", "certification_status": "certified", "description": "Top sellers"},
            {"name": "B", "certification_status": "draft", "description": "Working set"},
            {"name": "C", "certification_status": "shared", "description": ""},
        ],
    )
    by_name = {r["SET_NAME"]: r for r in rows}
    assert by_name["A"]["DESCRIPTION"].startswith("[Certified]")
    assert "Top sellers" in by_name["A"]["DESCRIPTION"]
    # Drafts carry no marker.
    assert "[Certified]" not in by_name["B"]["DESCRIPTION"]
    # Bug-6264 (authority named_sets.py:238-241): "shared" is certified-
    # equivalent and MUST carry the marker, even with an empty base description.
    assert by_name["C"]["DESCRIPTION"].startswith("[Certified]")
