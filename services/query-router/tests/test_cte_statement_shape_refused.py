"""A statement with a WITH clause is refused where only a flat statement is served."""
from __future__ import annotations

import pytest

from src.rewrite.calendar_support import layer_semi_additive
from src.rewrite.period_operations import layer_period_operations


def test_a_time_comparison_over_a_with_clause_is_refused():
    sql = "WITH a AS (SELECT 1 AS v) SELECT TESSALLITE_PERIOD(v) FROM a"
    with pytest.raises(Exception, match="time comparison in this statement shape"):
        layer_period_operations(sql, {}, {})


def test_a_semi_additive_measure_over_a_with_clause_is_refused():
    sql = "WITH a AS (SELECT 1 AS v) SELECT TESSALLITE_SEMI_ADDITIVE(v) FROM a"
    with pytest.raises(Exception, match="semi-additive measure in this statement shape"):
        layer_semi_additive(sql)
