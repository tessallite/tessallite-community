"""Bug-10325: an absent applies_to_roles is written as SQL NULL, not JSON null.

The table's shape check (migration 0035) requires ``applies_to_roles IS NULL``
for user_mapping rules; JSON ``null`` violated it, so no user-mapping rule could
be created through the API. Test escape: API tests use a mock session with no
constraints. Guard: this file (the bind value) plus the model-service handler
test for the error message
(services/model-service/tests/test_bug10480_row_security_constraint_errors.py,
Bug-10486). Tier: T2.
"""
from sqlalchemy.dialects import postgresql

from shared.db.models import RowSecurityRule


def test_absent_roles_bind_as_sql_null():
    column_type = RowSecurityRule.__table__.c.applies_to_roles.type
    assert column_type.none_as_null is True
    bind = column_type.bind_processor(postgresql.dialect())
    assert (bind(None) if bind else None) is None
    assert bind(["analyst"]) == '["analyst"]'


def test_cleared_recipe_program_binds_as_sql_null():
    """Same class: a cleared shared-calculation program must read as absent."""
    from shared.db.models import ProjectCrossModelRecipe

    for name in ("semantic_program", "combine"):
        column_type = ProjectCrossModelRecipe.__table__.c[name].type
        assert column_type.none_as_null is True


def test_unique_constraint_named_as_migration_0035_bug_10486():
    """The API maps this constraint name to 409; create_all must produce it too."""
    names = {c.name for c in RowSecurityRule.__table__.constraints}
    assert "uq_row_security_rules_model_name" in names
