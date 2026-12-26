"""Literal member search across the governed member-discovery query."""
import pytest

from _fact_group_questions_fixture import publish
from test_field_compatibility_persona_surface_real_postgres import _add_persona, _isolated_schema

pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.real_snapshot_resolver]


@pytest.mark.parametrize("execution_context", [False, True])
async def test_member_search_reaches_past_the_page_and_matches_text_literally(monkeypatch, execution_context):
    from sqlalchemy import text
    from _field_surface_fixture import seed_groups
    from src.api import discover_members as discovery
    from src.api.query_contracts import DiscoverMembersRequest
    from src.execution import dispatcher
    from src.semantic.snapshot_resolver import reset_request_pins
    from test_field_compatibility_persona_surface_real_postgres import _TENANT, _user

    cap = 2
    system_setting = dispatcher.system_snapshot_get
    monkeypatch.setattr(dispatcher, "system_snapshot_get",
                        lambda key: cap if key == "result.max_rows" else system_setting(key))
    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema, single=True)
        user = _user("tenant_admin")
        reset_request_pins()
        request = DiscoverMembersRequest(
            model_id=str(ids.model), dimension_name="merchant", execution_context=execution_context,
        )
        async with factory() as db:
            db.info["tenant_id"] = _TENANT
            await db.execute(text(f'INSERT INTO "{schema}".fact_payment VALUES (\'N\', \'Gamma\', 1, 0)'))
            await db.commit()

            async def search(term):
                return await discovery._handle_discover_members(
                    request.model_copy(update={"search": term}), db, current_user=user)

            # A search runs inside the governed member query before the limit,
            # so it reaches members past the first page; its text is literal.
            beyond_page = await search("amm")
            await db.execute(text(f'INSERT INTO "{schema}".fact_payment VALUES '
                                  '(\'N\', \'Gamma Two\', 1, 0), (\'N\', \'Gamma Three\', 1, 0)'))
            await db.commit()
            limited = await search("Gam")
            wildcard = await search("%")
        assert [member["value"] for member in beyond_page.members] == ["Gamma"]
        assert beyond_page.complete is True and beyond_page.truncated is False
        assert [member["value"] for member in limited.members] == ["Gamma", "Gamma Three"]
        assert limited.complete is False and limited.truncated is True
        assert wildcard.members == [] and wildcard.complete is True


@pytest.mark.parametrize("execution_context", [False, True])
@pytest.mark.parametrize("column_type", ["integer", "uuid"])
async def test_member_search_matches_the_text_of_typed_members(execution_context, column_type):
    """A member search matches each member's text form, so integer and UUID
    members past the first page are found, keep their own typed identity, and
    stay inside the persona's governed member domain (Bug-18528)."""
    import uuid
    from sqlalchemy import text
    from _field_surface_fixture import seed_groups
    from shared.db.models import ModelColumn
    from src.api import discover_members as discovery
    from src.api.query_contracts import DiscoverMembersRequest
    from src.semantic.snapshot_resolver import reset_request_pins
    from test_field_compatibility_persona_surface_real_postgres import _TENANT, _user

    numbers = range(1, 101)
    keys = list(numbers) if column_type == "integer" else [uuid.uuid5(uuid.NAMESPACE_OID, str(n)) for n in numbers]
    async with _isolated_schema() as (factory, schema):
        ids = await seed_groups(factory, schema, single=True)
        async with factory() as db:
            await db.execute(text(f'TRUNCATE "{schema}".fact_payment'))
            await db.execute(text(f'ALTER TABLE "{schema}".fact_payment ALTER COLUMN merchant '
                                  f'TYPE {column_type} USING NULL'))
            await db.execute(text(f'INSERT INTO "{schema}".fact_payment '
                                  f'VALUES (:region, CAST(:key AS {column_type}), 1, 0)'),
                             [{"region": "N" if n % 2 else "S", "key": key} for n, key in zip(numbers, keys)])
            (await db.get(ModelColumn, ids.c_pay_merchant)).data_type = column_type
            await db.commit()
        await publish(factory, ids)
        north = await _add_persona(factory, ids, default_filters={str(ids.d_region_name): "North"},
                                   included_dimension_ids=[str(ids.d_merchant), str(ids.d_region_name)])
        ordered = sorted(keys)
        # The last North member: past the first page of 50 for both types.
        target = max(key for n, key in zip(numbers, keys) if n % 2) if column_type == "uuid" else 87
        searched = str(target)[-12:] if column_type == "uuid" else "87"
        hidden = next(key for n, key in zip(numbers, keys) if n % 2 == 0 and key > ordered[49])
        user = _user("tenant_admin")
        reset_request_pins()

        async def discover(*, search=None, persona_id=None, limit=50):
            request = DiscoverMembersRequest(
                model_id=str(ids.model), dimension_name="merchant", execution_context=execution_context,
                limit=limit, search=search, persona_id=persona_id,
            )
            async with factory() as db:
                db.info["tenant_id"] = _TENANT
                return await discovery._handle_discover_members(request, db, current_user=user)

        first_page = await discover()
        everything = {str(member["value"]): member for member in (await discover(limit=100)).members}
        found = await discover(search=searched)
        governed = await discover(search=searched, persona_id=north)
        withheld = await discover(search=str(hidden)[-12:] if column_type == "uuid" else str(hidden), persona_id=north)
    assert first_page.truncated is True and str(target) not in {str(m["value"]) for m in first_page.members}
    expected = [str(key) for key in ordered if searched in str(key)]
    assert [str(member["value"]) for member in found.members] == expected
    # The search returns each member as unsearched discovery does: same key, value and reference.
    for member in found.members:
        original = everything[str(member["value"])]
        assert {k: member[k] for k in ("key", "value", "member_ref")} == {
            k: original[k] for k in ("key", "value", "member_ref")}
    north_keys = {str(key) for n, key in zip(numbers, keys) if n % 2}
    assert [str(m["value"]) for m in governed.members] == [key for key in expected if key in north_keys]
    assert str(target) in north_keys and governed.members
    assert [str(m["value"]) for m in withheld.members if str(m["value"]) == str(hidden)] == []
