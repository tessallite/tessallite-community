from shared.catalog_naming import quote_hyphenated_catalog_fields, split_qualified_field


def test_qualified_catalog_field_keeps_catalog_intact():
    assert split_qualified_field("acme-demo__project1__modely.region") == (
        "acme-demo__project1__modely", "region",
    )


def test_hyphenated_catalog_quoting_skips_literals_and_comments():
    sql = (
        "SELECT acme-demo__project1__modely.region, "
        "'acme-demo__project1__modely.region' "
        "FROM model -- acme-demo__project1__modely.region\n"
    )
    quoted = quote_hyphenated_catalog_fields(sql)
    assert quoted.startswith('SELECT "acme-demo__project1__modely".region')
    assert "'acme-demo__project1__modely.region'" in quoted
    assert "-- acme-demo__project1__modely.region" in quoted
    assert quote_hyphenated_catalog_fields(
        "SELECT value--demo__project1__modely.region\nFROM model"
    ) == "SELECT value--demo__project1__modely.region\nFROM model"
