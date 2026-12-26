"""Bug-10154 — one fact, one answer: when did this cube's data last change?

The Execute response stamps ``CubeInfo/LastDataUpdate`` with the model's real
refresh time (F-002-10). ``MDSCHEMA_CUBES.LAST_DATA_UPDATE`` stayed on the static
config stamp, so the gateway contradicted itself. Excel re-reads MDSCHEMA_CUBES
after every cube-function value and keys its cube-function cache on it.
"""
from __future__ import annotations

from src.dax import mdschema
from src.dax.mdx_execute import _build_olap_info, _normalize_cube_timestamp
from src.trust_metadata import model_trust

CATALOG = "acme-demo__project1__demo"
REFRESHED = "2026-09-19T02:44:09.123456+00:00"


def _execute_side_stamp(last_data_update: str | None) -> str:
    xml = _build_olap_info(
        CATALOG, [], [], [], None, {}, [], last_data_update=last_data_update,
    )
    return xml.split("<LastDataUpdate", 1)[1].split(">", 1)[1].split("<", 1)[0]


def test_restricted_cube_row_reports_the_model_refresh_time():
    rows = mdschema._rows_cubes(CATALOG, [], {"last_refreshed_at": REFRESHED})
    assert rows[0]["LAST_DATA_UPDATE"] == "2026-09-19T02:44:09"


def test_discover_and_execute_agree_on_the_same_instant():
    """The contract itself: both protocol surfaces give Excel one answer."""
    discover = mdschema._rows_cubes(
        CATALOG, [], {"last_refreshed_at": REFRESHED},
    )[0]["LAST_DATA_UPDATE"]
    assert discover == _execute_side_stamp(REFRESHED)


def test_both_sides_fall_back_to_the_same_stamp_without_a_refresh_time():
    discover = mdschema._rows_cubes(CATALOG, [], None)[0]["LAST_DATA_UPDATE"]
    assert discover == _execute_side_stamp(None)
    assert discover == mdschema._meta_modified()


def test_unparseable_refresh_time_falls_back_rather_than_emitting_garbage():
    assert _normalize_cube_timestamp("") == ""
    rows = mdschema._rows_cubes(CATALOG, [], {"last_refreshed_at": ""})
    assert rows[0]["LAST_DATA_UPDATE"] == mdschema._meta_modified()


def test_unrestricted_list_uses_each_models_own_refresh_time():
    models = [
        {"tenant_slug": "acme-demo", "project_slug": "project1", "slug": "demo",
         "display_name": "Demo", "personas": [],
         "trust_meta": {"last_refreshed_at": "2026-09-19T02:44:09"}},
        {"tenant_slug": "acme-demo", "project_slug": "project1", "slug": "modely",
         "display_name": "Model Y", "personas": []},
    ]
    by_cube = {
        r["CUBE_NAME"]: r["LAST_DATA_UPDATE"]
        for r in mdschema._rows_cubes("", models)
    }
    assert by_cube["acme-demo__project1__demo"] == "2026-09-19T02:44:09"
    # A model with no trust record keeps the config stamp, never another
    # model's refresh time.
    assert by_cube["acme-demo__project1__modely"] == mdschema._meta_modified()


def test_a_data_refresh_does_not_change_the_schema_date():
    row = mdschema._rows_cubes(CATALOG, [], {"last_refreshed_at": REFRESHED})[0]
    assert row["LAST_SCHEMA_UPDATE"] == mdschema._meta_modified()


def test_a_deployment_dates_the_schema_the_same_in_the_cube_list_and_in_a_result():
    """Bug-19606: an open workbook reads the field list again only when this
    date is newer, so a new deployment must move it."""
    deployed = "2026-12-23T22:10:05.250000Z"
    model = {"tenant_slug": "acme-demo", "project_slug": "project1", "slug": "demo",
             "personas": [], "trust_meta": {"last_refreshed_at": REFRESHED}, "last_deployed_at": deployed}
    result = _build_olap_info(CATALOG, [], [], [], None, {}, [], last_deployed_at=deployed)
    dates = {
        result.split("<LastSchemaUpdate", 1)[1].split(">", 1)[1].split("<", 1)[0],
        mdschema._rows_cubes("", [model])[0]["LAST_SCHEMA_UPDATE"],
        mdschema._rows_cubes(CATALOG, [], model_trust(model))[0]["LAST_SCHEMA_UPDATE"],
    }
    assert dates == {"2026-12-23T22:10:05"}
