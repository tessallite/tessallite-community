"""An MDX function the gateway does not translate is refused, never dropped (Bug-12844)."""
import pytest

from src.dax.mdx_calc_members import evaluate_calc_members, parse_calc_members
from src.dax.mdx_validators import check_unsupported_mdx_constructs
from src.dax.ts_mdx_parser import parse_mdx

GEO = "[Geo].[Geography]"


@pytest.mark.parametrize("label, expr, name", [
    ("ROWS axis", f"Exists({GEO}.[City].Members, {{{GEO}.[Country].&[AE]}})", "Exists"),
    ("WHERE clause", "(Ytd([Time].[Calendar].[Month].&[2025]&[3]))", "Ytd"),
    ("subselect", f"{{Ancestor({GEO}.[City].&[Dubai], {GEO}.[Country])}}", "Ancestor"),
    # in text the parser cannot read ('[' inside a name), PBI-R1-F08
    ("ROWS axis", f"{{[Measures].[[KPI] Net]}} * Exists({GEO}.[City].Members, {{}})", "Exists"),
])
def test_an_untranslated_function_is_refused_by_name(label, expr, name):
    with pytest.raises(ValueError, match=rf"Unsupported MDX function '{name}\(\)'"):
        check_unsupported_mdx_constructs(expr, label)


@pytest.mark.parametrize("expr", [
    f"Generate({GEO}.[Country].Members, Ascendants({GEO}.CurrentMember))",
    f"NonEmpty({GEO}.[Country].Members, {{[Measures].[Sales]}})",
    "[Time].[Calendar].[Month].&[2025]&[3].Lag(1)",
    "{[Measures].[[KPI] Net Revenue]}",  # does not parse; no call in it
])
def test_translated_functions_pass(expr):
    check_unsupported_mdx_constructs(expr, "ROWS axis")


@pytest.mark.parametrize("formula", [
    "UCase([Geo].[Country].CurrentMember.Name)",
    '[Geo].[Country].CurrentMember.Properties("KEY")',
    "[Geo].[Country].CurrentMember.UniqueName",
])
def test_a_calculated_member_that_cannot_be_evaluated_is_refused_not_blank(formula):
    mdx = (f"WITH MEMBER [Measures].[X] AS {formula} "
           "SELECT {[Measures].[X]} ON COLUMNS, [Geo].[Country].Members ON ROWS FROM [demo]")
    with pytest.raises(ValueError, match="Unsupported MDX calculated expression"):
        evaluate_calc_members(parse_calc_members(parse_mdx(mdx).with_members),
                              [{"Country": "AE", "Sales": 5.0}], ["Sales"], ["Country"])
