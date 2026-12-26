"""Bug-6602: Excel freezes when selecting/expanding a dimension over XMLA.

Root cause (Fable diagnostic ``fable-xmla-excel-cube-shape.md`` §3): the XMLA
MDSCHEMA_MEMBERS discover handler
(``xmla_server._load_discover_member_data``) narrowed the dimensions it
fetches ONLY on ``DIMENSION_UNIQUE_NAME`` / ``HIERARCHY_UNIQUE_NAME``
restrictions. MSOLAP member requests issued by Excel when expanding a
hierarchy restrict by ``MEMBER_UNIQUE_NAME`` (+ ``TREE_OP``) or
``LEVEL_UNIQUE_NAME`` alone -- both ignored -- so ONE expand fanned out to a
full ``SELECT DISTINCT ... LIMIT 100000`` source scan for EVERY dimension in
the model, uncached, and streamed a multi-MB SOAP payload synchronously.

These tests pin the three quick-win fixes (all gateway ``src/dax`` only):

1. Restriction-aware narrowing -- a MEMBER/LEVEL-only restricted discover
   queries only the owning dimension, not all dimensions (kills the fan-out).
2. Short-TTL member + metadata caches -- a repeat discover during one Excel
   gesture does not re-run the source scan / metadata N+1.
3. Bounded first-page enumeration -- a high-cardinality flat dimension is
   capped to a bounded page instead of streaming the whole 100k result.

Correctness invariants preserved: the correct members for the requested
hierarchy still come back, persona scoping (persona_id) still flows through,
and the cache is keyed by (model, persona, dimension, restriction) so no
cross-persona leak.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.dax import xmla_server  # noqa: E402
from src.dax import member_cache  # noqa: E402

# Note: the member/metadata caches are reset before/after every test by the
# autouse fixture in ``tests/conftest.py`` (process-global cache isolation), so
# no per-file reset fixture is needed here.


_DIMS = [
    {"name": "Region", "source": "column"},
    {"name": "Product", "source": "column"},
    {"name": "Customer", "source": "column"},
]


def _patch_flat_members(monkeypatch, calls, *, count=1):
    async def fake_get_dimension_members(
        model_id, dimension_name, tenant_slug, jwt_token, *, persona_id=None,
        limit=None,
    ):
        calls.append((dimension_name, persona_id))
        return {
            "members": [{"name": f"m{i}"} for i in range(count)],
            "levels": [dimension_name],
            "complete": True,
        }

    monkeypatch.setattr(
        xmla_server, "get_dimension_members", fake_get_dimension_members,
    )


class TestNarrowing:
    """Quick win 1 -- restriction-aware narrowing kills the all-dims fan-out."""

    @pytest.mark.asyncio
    async def test_member_unique_name_narrows_to_one_dimension(self, monkeypatch):
        """A MEMBER_UNIQUE_NAME-only restriction (what Excel sends on expand)
        must fetch members for ONLY the owning dimension, not every dimension.
        """
        calls: list[tuple[str, str | None]] = []
        _patch_flat_members(monkeypatch, calls)

        result = await xmla_server._load_discover_member_data(
            model_id="m1",
            project_id="p1",
            dimensions=_DIMS,
            tenant_slug="acme",
            jwt_token="tok",
            restrictions={"MEMBER_UNIQUE_NAME": ["[Dimensions].[Region].[West]"]},
        )

        fetched = [c[0] for c in calls]
        assert fetched == ["Region"], (
            f"Expected narrowing to only [Region]; fanned out to {fetched}"
        )
        assert set(result) == {"[Dimensions].[Region]"}

    @pytest.mark.asyncio
    async def test_level_unique_name_narrows_to_one_dimension(self, monkeypatch):
        """A LEVEL_UNIQUE_NAME-only restriction narrows to the owning dim."""
        calls: list[tuple[str, str | None]] = []
        _patch_flat_members(monkeypatch, calls)

        await xmla_server._load_discover_member_data(
            model_id="m1",
            project_id="p1",
            dimensions=_DIMS,
            tenant_slug="acme",
            jwt_token="tok",
            restrictions={"LEVEL_UNIQUE_NAME": ["[Dimensions].[Product].[Product]"]},
        )

        fetched = [c[0] for c in calls]
        assert fetched == ["Product"], (
            f"Expected narrowing to only [Product]; fanned out to {fetched}"
        )

    @pytest.mark.asyncio
    async def test_dimension_unique_name_still_narrows(self, monkeypatch):
        """Regression guard: the pre-existing DIMENSION_UNIQUE_NAME narrowing
        must keep working."""
        calls: list[tuple[str, str | None]] = []
        _patch_flat_members(monkeypatch, calls)

        await xmla_server._load_discover_member_data(
            model_id="m1",
            project_id="p1",
            dimensions=_DIMS,
            tenant_slug="acme",
            jwt_token="tok",
            restrictions={"DIMENSION_UNIQUE_NAME": ["[Customer]"]},
        )

        assert [c[0] for c in calls] == ["Customer"]

    @pytest.mark.asyncio
    async def test_dotted_dimension_name_narrows_correctly(self, monkeypatch):
        """R2 finding: narrowing must be bracket-aware. A dimension whose name
        contains a literal '.' must still resolve from a MEMBER_UNIQUE_NAME
        restriction (a naive split('.') would parse the wrong name and return
        zero members)."""
        calls: list[tuple[str, str | None]] = []
        _patch_flat_members(monkeypatch, calls)
        dims = [
            {"name": "Sales.Region", "source": "column"},
            {"name": "Product", "source": "column"},
        ]

        result = await xmla_server._load_discover_member_data(
            model_id="m1",
            project_id="p1",
            dimensions=dims,
            tenant_slug="acme",
            jwt_token="tok",
            restrictions={
                "MEMBER_UNIQUE_NAME": ["[Sales.Region].[Sales.Region].[West]"],
            },
        )

        assert [c[0] for c in calls] == ["Sales.Region"], (
            f"Dotted dimension name must resolve; fetched {[c[0] for c in calls]}"
        )
        assert set(result) == {"[Dimensions].[Sales.Region]"}

    @pytest.mark.asyncio
    async def test_no_restriction_still_enumerates_all(self, monkeypatch):
        """With no dim/hier/member/level restriction the handler still
        enumerates every dimension (the legitimate 'browse all' case)."""
        calls: list[tuple[str, str | None]] = []
        _patch_flat_members(monkeypatch, calls)

        await xmla_server._load_discover_member_data(
            model_id="m1",
            project_id="p1",
            dimensions=_DIMS,
            tenant_slug="acme",
            jwt_token="tok",
            restrictions={},
        )

        assert sorted(c[0] for c in calls) == ["Customer", "Product", "Region"]

    @pytest.mark.asyncio
    async def test_measures_level_restriction_fetches_no_dimensions(self, monkeypatch):
        """Bug-6802: a LEVEL_UNIQUE_NAME=[Measures] restriction (a legitimate
        MSOLAP probe that names NO real Tessallite dimension) must fetch NO
        dimension members — never fan a full DISTINCT source scan out to every
        dimension. Failing NARROW: a restriction owning no dimension owns no
        members."""
        calls: list[tuple[str, str | None]] = []
        _patch_flat_members(monkeypatch, calls)

        result = await xmla_server._load_discover_member_data(
            model_id="m1",
            project_id="p1",
            dimensions=_DIMS,
            tenant_slug="acme",
            jwt_token="tok",
            restrictions={"LEVEL_UNIQUE_NAME": ["[Measures]"]},
        )

        assert calls == [], (
            f"a [Measures] level restriction must fan out to NO dimension; "
            f"fetched {[c[0] for c in calls]} (Bug-6802 fail-wide)"
        )
        assert result == {}

    @pytest.mark.asyncio
    async def test_unparseable_member_restriction_fetches_no_dimensions(self, monkeypatch):
        """Bug-6802: any MEMBER_UNIQUE_NAME the grammar cannot parse to a
        [Dim].[Hier] owner must fetch NO dimension members, not every one."""
        calls: list[tuple[str, str | None]] = []
        _patch_flat_members(monkeypatch, calls)

        result = await xmla_server._load_discover_member_data(
            model_id="m1",
            project_id="p1",
            dimensions=_DIMS,
            tenant_slug="acme",
            jwt_token="tok",
            # A single-bracket / malformed reference -> grammar "invalid".
            restrictions={"MEMBER_UNIQUE_NAME": ["[NotARealDimensionRef]"]},
        )

        assert calls == [], (
            f"an unparseable member restriction must fan out to NO dimension; "
            f"fetched {[c[0] for c in calls]} (Bug-6802 fail-wide)"
        )
        assert result == {}


class TestMemberCache:
    """Quick win 2 -- short-TTL member cache de-dups the discover burst."""

    @pytest.mark.asyncio
    async def test_repeat_discover_hits_cache(self, monkeypatch):
        """A second identical discover within the TTL must not re-run the
        source fetch."""
        calls: list[tuple[str, str | None]] = []
        _patch_flat_members(monkeypatch, calls)

        restrictions = {"MEMBER_UNIQUE_NAME": ["[Dimensions].[Region].[West]"]}
        kw = dict(
            model_id="m1", project_id="p1", dimensions=_DIMS, freshness_key="current",
            tenant_slug="acme", jwt_token="tok", restrictions=restrictions,
        )
        first = await xmla_server._load_discover_member_data(**kw)
        second = await xmla_server._load_discover_member_data(**kw)

        assert len(calls) == 1, (
            f"Second discover should hit cache; got {len(calls)} fetches"
        )
        assert first == second

        async def after_policy_edit(model_id, dimension_name, tenant_slug, jwt_token, **kwargs):
            return {"members": [{"name": "Current member"}], "levels": [dimension_name], "complete": True}

        monkeypatch.setattr(xmla_server, "get_dimension_members", after_policy_edit)
        third = await xmla_server._load_discover_member_data(**{**kw, "freshness_key": "policy-2"})
        assert third["[Dimensions].[Region]"]["members"] == [{"name": "Current member"}]

        uncached = await xmla_server._load_discover_member_data(**{**kw, "freshness_key": ""})
        # Only a cached list carries the prepared name lookup (Bug-19527).
        assert uncached == {
            name: {key: value for key, value in data.items() if key != "member_lookup"}
            for name, data in third.items()
        }


    @pytest.mark.asyncio
    async def test_cache_keyed_by_persona(self, monkeypatch):
        """Two personas must NOT share cached member data -- a restricted
        persona must never see another persona's enumeration."""
        calls: list[tuple[str, str | None]] = []
        _patch_flat_members(monkeypatch, calls)

        restrictions = {"MEMBER_UNIQUE_NAME": ["[Dimensions].[Region].[West]"]}
        base = dict(
            model_id="m1", project_id="p1", dimensions=_DIMS, freshness_key="current",
            tenant_slug="acme", jwt_token="tok", restrictions=restrictions,
        )
        await xmla_server._load_discover_member_data(persona_id="persona-a", **base)
        await xmla_server._load_discover_member_data(persona_id="persona-b", **base)

        personas = [c[1] for c in calls]
        assert personas == ["persona-a", "persona-b"], (
            "Different personas must each trigger their own scoped fetch "
            f"(no cross-persona cache reuse); got {personas}"
        )

    @pytest.mark.asyncio
    async def test_cache_keyed_by_principal_no_cross_user_rls_leak(self, monkeypatch):
        """CRITICAL (Bug-6602 R1 finding 1): member discovery compiles ROW-LEVEL
        SECURITY from the caller's Principal, not the persona. Two DIFFERENT
        users sharing the SAME persona (here the business base, persona_id=None)
        must NOT share a cache entry, or one user's row-filtered member list
        would be served to another user -- a cross-user data leak. Different
        JWTs (identities) must each trigger their own scoped fetch.
        """
        fetches: list[str] = []

        async def fake_get_dimension_members(
            model_id, dimension_name, tenant_slug, jwt_token, *, persona_id=None,
            limit=None,
        ):
            # Return identity-specific members to make a leak observable.
            fetches.append(jwt_token)
            return {
                "members": [{"name": f"{jwt_token}-member"}],
                "levels": [dimension_name],
                "complete": True,
            }

        monkeypatch.setattr(
            xmla_server, "get_dimension_members", fake_get_dimension_members,
        )

        restrictions = {"MEMBER_UNIQUE_NAME": ["[Dimensions].[Region].[West]"]}
        base = dict(
            model_id="m1", project_id="p1", dimensions=_DIMS, freshness_key="current",
            tenant_slug="acme", restrictions=restrictions, persona_id=None,
        )
        r_user_a = await xmla_server._load_discover_member_data(
            jwt_token="jwt-user-a", **base,
        )
        r_user_b = await xmla_server._load_discover_member_data(
            jwt_token="jwt-user-b", **base,
        )

        assert fetches == ["jwt-user-a", "jwt-user-b"], (
            "Each distinct principal must fetch its own row-security-scoped "
            f"member list (no cross-user cache reuse); got {fetches}"
        )
        # User B must receive B's members, never A's cached list.
        assert r_user_b["[Dimensions].[Region]"]["members"][0]["name"] == "jwt-user-b-member"
        assert r_user_a["[Dimensions].[Region]"]["members"][0]["name"] == "jwt-user-a-member"


class TestBoundedEnumeration:
    """Quick win 3 -- a high-cardinality flat dim browse is capped to a page,
    but a targeted specific-member lookup is never truncated."""

    @pytest.mark.asyncio
    async def test_flat_browse_bounded_to_page_limit(self, monkeypatch):
        """A whole-level BROWSE of a flat dimension returning more than the page
        limit is truncated to the bounded first page (no multi-MB payload)."""
        limit = xmla_server._member_page_limit()
        calls: list[tuple[str, str | None]] = []
        _patch_flat_members(monkeypatch, calls, count=limit + 500)

        # DIMENSION_UNIQUE_NAME browse (no specific member) -> capped.
        result = await xmla_server._load_discover_member_data(
            model_id="m1",
            project_id="p1",
            dimensions=_DIMS,
            tenant_slug="acme",
            jwt_token="tok",
            restrictions={"DIMENSION_UNIQUE_NAME": ["[Region]"]},
        )

        members = result["[Dimensions].[Region]"]["members"]
        assert len(members) == limit, (
            f"A flat browse must be capped to the page limit {limit}; "
            f"got {len(members)}"
        )

    @pytest.mark.asyncio
    async def test_specific_member_lookup_not_truncated(self, monkeypatch):
        """R1 finding 2: a targeted MEMBER_UNIQUE_NAME lookup must NOT be capped,
        or a flat member beyond the page boundary would silently vanish from the
        pivot. The whole level is returned (downstream _rows_members filters to
        the one requested member)."""
        limit = xmla_server._member_page_limit()
        calls: list[tuple[str, str | None]] = []
        _patch_flat_members(monkeypatch, calls, count=limit + 500)

        result = await xmla_server._load_discover_member_data(
            model_id="m1",
            project_id="p1",
            dimensions=_DIMS,
            tenant_slug="acme",
            jwt_token="tok",
            restrictions={"MEMBER_UNIQUE_NAME": ["[Dimensions].[Region].[West]"]},
        )

        members = result["[Dimensions].[Region]"]["members"]
        assert len(members) == limit + 500, (
            "A specific-member lookup must not be truncated so a member beyond "
            f"the browse page is still resolvable; got {len(members)}"
        )


class TestCacheEviction:
    """Bounded memory (R2 Fable finding 1): one-shot keys (per-token principal,
    per-drill restriction) are never re-read to trigger read-time expiry, so
    ``put`` must sweep + bound the cache or it grows without limit."""

    def test_member_cache_bounded_by_max_entries(self, monkeypatch):
        monkeypatch.setattr(member_cache, "_MEMBER_MAX_ENTRIES", 3)
        for i in range(50):
            member_cache.put_member_data(f"key-{i}", {"members": [i]})
        assert len(member_cache._member_cache) <= 3, (
            f"member cache must stay bounded; grew to "
            f"{len(member_cache._member_cache)}"
        )
        # The most recent writes survive (oldest evicted first).
        assert member_cache.get_member_data("key-49") == {"members": [49]}

    def test_metadata_cache_bounded_by_max_entries(self, monkeypatch):
        monkeypatch.setattr(member_cache, "_METADATA_MAX_ENTRIES", 2)
        for i in range(20):
            member_cache.put_metadata(f"mkey-{i}", ([], [], []))
        assert len(member_cache._metadata_cache) <= 2


def _discover_xml(request_type: str, catalog: str, restriction_xml: str = "") -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Discover xmlns="urn:schemas-microsoft-com:xml-analysis">
      <RequestType>{request_type}</RequestType>
      <Restrictions><RestrictionList>{restriction_xml}</RestrictionList></Restrictions>
      <Properties><PropertyList><Catalog>{catalog}</Catalog></PropertyList></Properties>
    </Discover>
  </soap:Body>
</soap:Envelope>"""


class TestMetadataCache:
    """Quick win 4 -- short-TTL metadata cache eliminates the per-Discover
    hierarchy-detail N+1. Cross-PRINCIPAL isolation (the real caller-variance
    guard) lives in ``TestMetadataCacheCallerVariance``; the tests here use one
    JWT and vary only the CATALOG persona. Lane 15.2 deliberately replaces the
    gateway allow-list trim: these now verify router-bound ids filter metadata
    AFTER the per-principal cache read.
    """

    def _patch_metadata(self, monkeypatch, counters, persona_for_catalog):
        from src.dax import xmla_server as xs
        from defusedxml import ElementTree as ET

        _DIMENSIONS = [
            {"id": "r1", "name": "Region", "source": "column"},
            {"id": "r2", "name": "Product", "source": "column"},
            {"id": "r3", "name": "Customer", "source": "column"},
        ]

        async def fake_resolve_model_id(catalog, tenant_slug, jwt_token):
            persona = persona_for_catalog(catalog)
            return "meta-model-1", "proj-1", persona, "v1"

        async def fake_freshness(model_id, project_id, tenant_slug, jwt_token, *, persona_id):
            return {
                "model_id": model_id, "model_slug": "meta_model", "project_slug": "project",
                "status": "active", "deployed_version_id": "v1", "deploy_epoch": 1,
                "security_epoch": 0, "persona_slug": "restricted" if persona_id else None,
                "kpi_fingerprint": "policy-1",
            }

        async def fake_measures(model_id, tenant_slug, jwt_token, **kw):
            counters["measures"] += 1
            return [{"id": "m1", "name": "Revenue", "default_agg": "sum"}]

        async def fake_dimensions(model_id, tenant_slug, jwt_token, **kw):
            counters["dimensions"] += 1
            return [dict(d) for d in _DIMENSIONS]

        async def fake_hierarchies(model_id, tenant_slug, jwt_token, **kw):
            counters["hierarchies"] += 1
            return []

        async def fake_surface(
            model_id, jwt_token, *, persona_id=None,
            deployed_version_id=None, freshness_key="",
        ):
            return {
                "measures": {"m1"},
                "dimensions": {"r1"} if persona_id == "persona-restricted" else {"r1", "r2", "r3"},
                "hierarchies": set(),
            }

        async def fake_list_all(tenant_slug, jwt_token):
            return [{
                "id": "meta-model-1", "project_id": "proj-1", "project_slug": "project",
                "slug": "meta_model", "deployed_version_id": "v1", "deploy_epoch": 1,
                "security_epoch": 0, "trust_meta": {},
            }]

        monkeypatch.setattr(xs, "_resolve_model_id", fake_resolve_model_id)
        monkeypatch.setattr(xs, "get_kpi_catalogue_freshness", fake_freshness)
        monkeypatch.setattr(xs, "get_model_measures", fake_measures)
        monkeypatch.setattr(xs, "get_model_dimensions", fake_dimensions)
        monkeypatch.setattr(xs, "get_model_hierarchies", fake_hierarchies)
        monkeypatch.setattr(xs, "get_model_field_surface", fake_surface)
        monkeypatch.setattr(xs, "list_all_models_for_tenant", fake_list_all)
        return xs, ET

    @pytest.mark.asyncio
    async def test_repeat_discover_skips_metadata_n_plus_one(self, monkeypatch):
        """Two Discovers for the same (tenant, model) must fetch measures /
        dimensions / hierarchies only ONCE -- the second hits the metadata cache,
        eliminating the per-hierarchy N+1."""
        counters = {"measures": 0, "dimensions": 0, "hierarchies": 0}
        xs, ET = self._patch_metadata(
            monkeypatch, counters, persona_for_catalog=lambda c: None,
        )

        xml = _discover_xml("MDSCHEMA_DIMENSIONS", "meta_model")
        for _ in range(2):
            root = ET.fromstring(xml)
            method_el = xs._find_method(root)
            response = await xs._handle_discover(method_el, tenant_slug="acme", jwt_token="tok")
            assert b"<row>" in response.body

        assert counters == {"measures": 1, "dimensions": 1, "hierarchies": 1}, (
            f"Metadata must be fetched once and cached; got {counters}"
        )

    @pytest.mark.asyncio
    async def test_catalog_persona_trim_applied_after_cache_read(self, monkeypatch):
        """Lane 15.2 replaces gateway CATALOG-persona trimming with the router's
        bound ids. Ordering still matters: the bound ids must filter the
        metadata AFTER the cache read. With one JWT, two Discovers to different
        catalog personas share cached metadata. A restricted Discover must not
        poison that entry, so a later base Discover still sees the full list.
        The fake model-service returns a constant list to isolate this order."""
        counters = {"measures": 0, "dimensions": 0, "hierarchies": 0}

        def persona_for_catalog(catalog):
            if catalog.endswith("_restricted"):
                # Restricted persona: only Region (id r1) is allowed.
                return {
                    "id": "persona-restricted",
                    "slug": "restricted",
                    "includes_hidden_columns": False,
                    "included_dimension_ids": ["r1"],
                    "included_measure_ids": [],
                }
            return None  # business base

        xs, ET = self._patch_metadata(monkeypatch, counters, persona_for_catalog)

        # Bug-6603: MDSCHEMA_DIMENSIONS now collapses standalone attribute dims into
        # one [Dimensions] group node, so the per-dimension trim is asserted against
        # MDSCHEMA_HIERARCHIES instead — each attribute keeps its own [Dimensions].[Name]
        # hierarchy, and the SAME persona-trimmed cube list drives both rowsets, so
        # this is the same raw-before-trim guard.

        # 1) Restricted persona Discover first -- would cache a trimmed list if
        #    trimming ran before the cache write.
        restricted = _discover_xml("MDSCHEMA_HIERARCHIES", "meta_model_restricted")
        root = ET.fromstring(restricted)
        resp_r = await xs._handle_discover(
            xs._find_method(root), tenant_slug="acme", jwt_token="tok",
        )
        body_r = resp_r.body.decode()
        assert "[Dimensions].[Region]" in body_r
        assert "[Product]" not in body_r, "restricted persona must not see Product"

        # 2) Business-base Discover second -- must see the FULL catalogue, proving
        #    the cache held raw (untrimmed) metadata.
        base = _discover_xml("MDSCHEMA_HIERARCHIES", "meta_model")
        root = ET.fromstring(base)
        resp_b = await xs._handle_discover(
            xs._find_method(root), tenant_slug="acme", jwt_token="tok",
        )
        body_b = resp_b.body.decode()
        assert "[Dimensions].[Region]" in body_b
        assert "[Dimensions].[Product]" in body_b, (
            "business base must see all dimensions; a persona-trimmed list "
            "leaked through the metadata cache (raw-before-trim violated)"
        )
        assert "[Dimensions].[Customer]" in body_b
        # Bug-6628: persona_id is now part of the cache key, so the
        # restricted persona catalog (persona_id='persona-restricted') and
        # the business base catalog (persona_id=None) are separate cache
        # entries. Two fetches is correct because the model-service
        # returns persona-scoped metadata server-side. The N+1 elimination
        # still holds for the SAME catalog's connect burst.
        assert counters["dimensions"] == 2, (
            f"metadata must be fetched once per persona variant; got {counters}"
        )

    @pytest.mark.asyncio
    async def test_metadata_helper_faults_and_does_not_cache_partial_failure(
        self, monkeypatch,
    ):
        """R7-01: required metadata is atomic and a failure is retryable.

        A hierarchy failure must not turn the successful measure/dimension reads
        into an apparently valid but incomplete catalogue. The partial result is
        not cached, so the next request retries every producer.
        """
        from src.dax import xmla_server as xs

        counters = {"measures": 0, "dimensions": 0, "hierarchies": 0}

        async def fake_measures(model_id, tenant_slug, jwt_token, **kw):
            counters["measures"] += 1
            return [{"id": "m1", "name": "Revenue"}]

        async def fake_dimensions(model_id, tenant_slug, jwt_token, **kw):
            counters["dimensions"] += 1
            return [{"id": "d1", "name": "Region"}]

        async def failing_hierarchies(model_id, tenant_slug, jwt_token, **kw):
            counters["hierarchies"] += 1
            raise RuntimeError("simulated hierarchy-detail fetch failure")

        monkeypatch.setattr(xs, "get_model_measures", fake_measures)
        monkeypatch.setattr(xs, "get_model_dimensions", fake_dimensions)
        monkeypatch.setattr(xs, "get_model_hierarchies", failing_hierarchies)

        kw = dict(
            model_id="mm-1", project_id="p1", tenant_slug="acme", jwt_token="tok",
            deployed_version_id="v1", freshness_key="policy-1",
        )
        with pytest.raises(xs.XmlaMetadataUnavailableError):
            await xs._load_model_metadata_cached(**kw)

        # Not cached: a partial (failed) result must not be frozen for the TTL.
        # The key must match the production key exactly (per-principal, F-1), or
        # this probes a key that is never written and passes vacuously.
        meta_key = xs._model_metadata_cache_key(
            "mm-1", "acme", "tok", None, "v1", "policy-1",
        )
        assert member_cache.get_metadata(meta_key) is None

        # Next call re-fetches (no stale/partial cache hit).
        with pytest.raises(xs.XmlaMetadataUnavailableError):
            await xs._load_model_metadata_cached(**kw)
        assert counters["measures"] == 2, (
            f"a failed fetch must not be cached; re-fetch expected, got {counters}"
        )

    def test_metadata_unavailable_fault_is_retryable_and_structured(self):
        """R7-01: clients receive a SOAP fault, never a successful empty rowset."""
        from src.dax import xmla_server as xs

        response = xs._metadata_unavailable_fault()

        assert response.status_code == 200
        assert response.headers["retry-after"] == "1"
        body = response.body.decode("utf-8")
        assert "XMLAnalysisError.0xc1010000" in body
        assert "did not return an incomplete catalogue" in body


class TestMetadataCacheCallerVariance:
    """F-1 (Fable 2026-07-07, HIGH): the model-service list endpoints
    AUTO-RESOLVE the caller's effective persona from the JWT and apply the
    persona allow-list AND CLS restricted-column exclusion (Bug-6141) BEFORE
    responding, so the SAME ``(tenant, model)`` endpoint returns DIFFERENT
    measure/dimension NAMES per caller. Keying the metadata cache on
    ``(tenant, model)`` alone let an admin-primed (unfiltered) snapshot serve
    CLS-restricted names to a restricted viewer — or a viewer-primed (trimmed)
    snapshot truncate the admin's catalogue — for the TTL window. The cache must
    be scoped per calling principal.

    These tests model the model-service caller-dependence the earlier suites
    could not see (they returned a constant list regardless of JWT): the fakes
    below vary their result by ``jwt_token`` exactly as ``resolve_effective_persona``
    + CLS filtering do in production.
    """

    def _patch(self, monkeypatch, *, counters=None):
        from src.dax import xmla_server as xs

        def _measures_for(jwt):
            # Admin (unrestricted) sees the CLS-backed measure "SecretMargin";
            # the restricted viewer's persona excludes it (Bug-6141).
            if jwt == "jwt-admin":
                return [
                    {"id": "m1", "name": "Revenue"},
                    {"id": "m2", "name": "SecretMargin"},
                ]
            return [{"id": "m1", "name": "Revenue"}]

        async def fake_measures(model_id, tenant_slug, jwt_token, **kw):
            if counters is not None:
                counters["measures"] += 1
            return [dict(m) for m in _measures_for(jwt_token)]

        async def fake_dimensions(model_id, tenant_slug, jwt_token, **kw):
            if counters is not None:
                counters["dimensions"] += 1
            return [{"id": "d1", "name": "Region"}]

        async def fake_hierarchies(model_id, tenant_slug, jwt_token, **kw):
            if counters is not None:
                counters["hierarchies"] += 1
            return []

        monkeypatch.setattr(xs, "get_model_measures", fake_measures)
        monkeypatch.setattr(xs, "get_model_dimensions", fake_dimensions)
        monkeypatch.setattr(xs, "get_model_hierarchies", fake_hierarchies)
        return xs

    @pytest.mark.asyncio
    async def test_admin_primed_cache_never_leaks_restricted_name_to_viewer(
        self, monkeypatch,
    ):
        xs = self._patch(monkeypatch)
        kw = dict(model_id="mm-1", project_id="p1", tenant_slug="acme", freshness_key="policy-1")

        # 1) Admin primes the cache with the UNFILTERED list.
        admin_m, _, _ = await xs._load_model_metadata_cached(
            jwt_token="jwt-admin", **kw,
        )
        assert any(m["name"] == "SecretMargin" for m in admin_m)

        # 2) Restricted viewer reads within the TTL — must get ITS OWN filtered
        #    list, never the admin's cached CLS-restricted name.
        viewer_m, _, _ = await xs._load_model_metadata_cached(
            jwt_token="jwt-viewer", **kw,
        )
        names = {m["name"] for m in viewer_m}
        assert "SecretMargin" not in names, (
            "CLS-restricted measure name leaked to a restricted viewer via the "
            "admin-primed metadata cache (F-1)"
        )
        assert names == {"Revenue"}

    @pytest.mark.asyncio
    async def test_viewer_primed_cache_does_not_truncate_admin_catalogue(
        self, monkeypatch,
    ):
        """Reverse prime order: a restricted viewer must not poison the cache so
        that a later admin gets a silently truncated catalogue."""
        xs = self._patch(monkeypatch)
        kw = dict(model_id="mm-1", project_id="p1", tenant_slug="acme", freshness_key="policy-1")

        viewer_m, _, _ = await xs._load_model_metadata_cached(
            jwt_token="jwt-viewer", **kw,
        )
        assert {m["name"] for m in viewer_m} == {"Revenue"}

        admin_m, _, _ = await xs._load_model_metadata_cached(
            jwt_token="jwt-admin", **kw,
        )
        assert any(m["name"] == "SecretMargin" for m in admin_m), (
            "admin catalogue truncated by a viewer-primed metadata cache (F-1)"
        )

    @pytest.mark.asyncio
    async def test_same_principal_still_shares_cache_n_plus_one_preserved(
        self, monkeypatch,
    ):
        """The freeze fix must survive: two fetches by the SAME principal in one
        connect burst hit the cache once (N+1 elimination intact)."""
        counters = {"measures": 0, "dimensions": 0, "hierarchies": 0}
        xs = self._patch(monkeypatch, counters=counters)
        kw = dict(model_id="mm-1", project_id="p1", tenant_slug="acme", freshness_key="policy-1")

        await xs._load_model_metadata_cached(jwt_token="jwt-admin", **kw)
        await xs._load_model_metadata_cached(jwt_token="jwt-admin", **kw)

        assert counters == {"measures": 1, "dimensions": 1, "hierarchies": 1}, (
            f"same-principal burst must reuse the cache; got {counters}"
        )


class TestHierarchyLevelSkew:
    """F-2 (Fable 2026-07-07): the model-service preview removes persona-excluded
    levels and indexes the served level into that FILTERED list, so for a caller
    whose auto-resolved persona differs from the catalog persona the level it
    returns can differ from the gateway's ``expand_level`` (computed against the
    UNFILTERED level list). Members must be labelled by the level the preview
    ACTUALLY served, never filed under the wrong (persona-excluded) level.
    """

    _DIM = {
        "name": "Calendar",
        "source": "hierarchy",
        "hierarchy_id": "h1",
        "levels": [
            {"name": "Year", "ordinal": 0},
            {"name": "Quarter", "ordinal": 1},
            {"name": "Month", "ordinal": 2},
        ],
    }

    @pytest.mark.asyncio
    async def test_members_labelled_by_preview_served_level(self, monkeypatch):
        async def fake_preview(**kw):
            # Persona excluded Quarter; asked for gateway index 1 (Quarter) the
            # model-service serves MONTH members from its filtered [Year, Month].
            return {
                "members": [
                    {"key_value": "Jan", "caption": "Jan", "level_name": "Month"},
                ],
                "levels": ["Year", "Month"],
            }

        monkeypatch.setattr(xmla_server, "get_hierarchy_preview", fake_preview)

        result = await xmla_server._load_hierarchy_member_data(
            model_id="m1",
            project_id="p1",
            dimension=dict(self._DIM),
            tenant_slug="acme",
            jwt_token="tok",
            restrictions={"LEVEL_UNIQUE_NAME": ["[Hierarchies].[Calendar].[Quarter]"]},
            persona_id="persona-x",
        )

        by_level = result["members_by_level"]
        # Fix: Month members land at the Month index (2), NOT the Quarter index
        # (1) the gateway asked for.
        assert "2" in by_level and by_level["2"][0]["level"] == "Month", (
            f"members must be filed under the served level; got {by_level}"
        )
        assert "1" not in by_level, (
            "Month members were mislabelled under the Quarter level (F-2 skew)"
        )

    @pytest.mark.asyncio
    async def test_common_path_unchanged_when_preview_matches(self, monkeypatch):
        """No-skew regression: when the preview serves the requested level, the
        label is unchanged (members stay at ``expand_level``)."""
        async def fake_preview(**kw):
            return {
                "members": [
                    {"key_value": "Q1", "caption": "Q1", "level_name": "Quarter"},
                ],
                "levels": ["Year", "Quarter", "Month"],
            }

        monkeypatch.setattr(xmla_server, "get_hierarchy_preview", fake_preview)

        result = await xmla_server._load_hierarchy_member_data(
            model_id="m1",
            project_id="p1",
            dimension=dict(self._DIM),
            tenant_slug="acme",
            jwt_token="tok",
            restrictions={"LEVEL_UNIQUE_NAME": ["[Hierarchies].[Calendar].[Quarter]"]},
            persona_id=None,
        )
        by_level = result["members_by_level"]
        assert "1" in by_level and by_level["1"][0]["level"] == "Quarter"


class TestCacheDisable:
    """R3 Fable finding 1: a non-positive TTL must FULLY disable a cache -- put
    must no-op too, or a 'disabled' cache silently accumulates dead entries."""

    def test_put_member_no_ops_when_ttl_disabled(self, monkeypatch):
        monkeypatch.setattr(member_cache, "_MEMBER_TTL_SECONDS", 0)
        member_cache.put_member_data("k", {"members": [1]})
        assert len(member_cache._member_cache) == 0
        assert member_cache.get_member_data("k") is None

    def test_put_metadata_no_ops_when_ttl_disabled(self, monkeypatch):
        monkeypatch.setattr(member_cache, "_METADATA_TTL_SECONDS", 0)
        member_cache.put_metadata("k", ([], [], []))
        assert len(member_cache._metadata_cache) == 0


@pytest.mark.asyncio
@pytest.mark.no_field_surface_stub
async def test_native_group_deployment_and_principal_isolate_existing_caches(monkeypatch):
    import json
    import httpx
    from src import router_client as rc

    calls = []
    failed = False

    def upstream(request):
        calls.append(request)
        body = json.loads(request.content) if request.content else {}
        group = body.get("fact_group_id") or request.url.params.get("fact_group_id")
        version = request.url.params.get("expected_deployed_version_id", "")
        label = f'{group}:{request.headers["Authorization"]}:{version}'
        if failed:
            return httpx.Response(503, json={"detail": "Unavailable"})
        if request.url.path.endswith("/discover/members"):
            return httpx.Response(200, json={"members": [{"name": label}], "levels": ["Region"]})
        if request.url.path.endswith("/dimensions"):
            return httpx.Response(200, json=[{"id": "region", "name": "Region", "description": label}])
        if request.url.path.endswith("/measures"):
            return httpx.Response(200, json=[{
                "id": "revenue", "name": "Revenue", "display_currency": "EUR" if version == "v1" else "GBP",
            }])
        if request.url.path.endswith("/field-surface"):
            return httpx.Response(200, json={
                "measures": [label], "dimensions": ["region"],
                "hierarchies": [], "hidden_measures": [], "hidden_dimensions": [],
                "deployed_version_id": version or None,
                "cacheable_with_model_revision": True,
            })
        return httpx.Response(200, json=[])

    real_client = httpx.AsyncClient
    monkeypatch.setattr(rc.httpx, "AsyncClient", lambda *a, **kw: real_client(
        transport=httpx.MockTransport(upstream), **kw))
    monkeypatch.setattr(xmla_server, "get_model_hierarchies", rc.get_model_hierarchies)

    for version, currency in (("v1", "EUR"), ("v2", "GBP")):
        measures, _, _ = await xmla_server._load_model_metadata_cached(
            model_id="m1", project_id="p1", tenant_slug="acme", jwt_token="principal-b",
            persona_id="persona", deployed_version_id=version,
        )
        assert measures[0]["display_currency"] == currency
    calls.clear()

    async def read(group, version, jwt="principal-a", foreign_version="foreign-v1"):
        token = rc.xmla_query_scope.set({
            "model_id": "m1", "fact_group_id": group,
            "model_fact_groups": {"foreign": "foreign-group"},
            "deployed_versions": {"m1": version, "foreign": foreign_version},
        })
        try:
            meta = await xmla_server._load_model_metadata_cached(
                model_id="m1", project_id="p1", tenant_slug="acme", jwt_token=jwt,
                persona_id="persona", deployed_version_id=version, freshness_key=version,
            )
            members = await xmla_server._load_discover_member_data(
                model_id="m1", project_id="p1", dimensions=_DIMS[:1], tenant_slug="acme",
                jwt_token=jwt, persona_id="persona", restrictions={}, freshness_key=version,
            )
            surface = await rc.get_model_field_surface(
                "m1", jwt, persona_id="persona", deployed_version_id=version, freshness_key=version,
            )
            return meta[1][0]["description"], members["[Dimensions].[Region]"]["members"][0]["name"], surface["measures"]
        finally:
            rc.xmla_query_scope.reset(token)

    first = await read("group-a", "v1")
    assert first == ("group-a:Bearer principal-a:v1", "group-a:Bearer principal-a:", {"group-a:Bearer principal-a:v1"})
    calls.clear()
    assert await read("group-a", "v1") == first
    assert calls == []  # Real responses reused only under identical current context.
    assert await read("group-b", "v1") == (
        "group-b:Bearer principal-a:v1", "group-b:Bearer principal-a:", {"group-b:Bearer principal-a:v1"})
    assert await read("group-a", "v2") == (
        "group-a:Bearer principal-a:v2", "group-a:Bearer principal-a:", {"group-a:Bearer principal-a:v2"})
    assert await read("group-a", "v1", jwt="principal-b") == (
        "group-a:Bearer principal-b:v1", "group-a:Bearer principal-b:", {"group-a:Bearer principal-b:v1"})
    calls.clear()
    assert await read("group-a", "v1", foreign_version="foreign-v2") == first
    assert any(r.url.path.endswith("/discover/members") for r in calls)
    # A failed new-scope fetch must not borrow the successful cache entries.
    failed = True
    with pytest.raises(xmla_server.XmlaMetadataUnavailableError):
        await read("unavailable", "v1")
    failed = False
    assert (await read("unavailable", "v1"))[0] == "unavailable:Bearer principal-a:v1"


@pytest.mark.asyncio
async def test_repeated_excel_measure_discovers_reuse_owner_loads(monkeypatch):
    """Bug-13356/Bug-13357: one session reuses catalogue and KPI loads, with identical rowsets."""
    from defusedxml import ElementTree as ET
    from src import router_client as rc

    rc._reset_metadata_caches_for_tests()
    calls = {"catalogue": 0, "kpis": 0}

    async def catalogue(tenant_slug, jwt_token):
        calls["catalogue"] += 1
        return ([{
            "id": "m1", "project_id": "p1", "project_slug": "project",
            "slug": "model", "deployed_version_id": "v1",
        }], ())

    async def metadata(**kwargs):
        return (
            [{"id": "revenue", "name": "Revenue", "default_agg": "sum"}],
            [{"id": "region", "name": "Region", "source": "column"}],
            [],
        )

    async def surface(*args, **kwargs):
        return {"measures": {"revenue"}, "dimensions": {"region"}, "hierarchies": set()}

    async def kpis(*args, **kwargs):
        calls["kpis"] += 1
        return []

    async def freshness(*args, **kwargs):
        return {
            "model_id": "m1", "model_slug": "model", "project_slug": "project", "status": "active",
            "deployed_version_id": "v1", "deploy_epoch": 1,
            "persona_slug": "auto-persona", "kpi_fingerprint": "unchanged",
        }

    async def unexpected_member_fetch(**kwargs):
        raise AssertionError("A measure self lookup cannot read source dimension members")

    monkeypatch.setattr(rc, "_list_all_models_for_tenant_uncached", catalogue)
    monkeypatch.setattr(xmla_server, "_load_model_metadata_cached", metadata)
    monkeypatch.setattr(xmla_server, "get_model_field_surface", surface)
    monkeypatch.setattr(xmla_server, "get_model_kpis", kpis)
    monkeypatch.setattr(xmla_server, "get_kpi_catalogue_freshness", freshness)
    monkeypatch.setattr(xmla_server, "_load_discover_member_data", unexpected_member_fetch)
    try:
        for rowset, restriction in (
            ("MDSCHEMA_MEMBERS", "<MEMBER_UNIQUE_NAME>[Measures].[Revenue]</MEMBER_UNIQUE_NAME>"),
            ("MDSCHEMA_MEASURES", "<MEASURE_UNIQUE_NAME>[Measures].[Revenue]</MEASURE_UNIQUE_NAME>"),
        ):
            request = ET.fromstring(_discover_xml(rowset, "acme__project__model", restriction))
            first = await xmla_server._handle_discover(
                xmla_server._find_method(request), "acme", "jwt-a", session_id="excel-1",
            )
            second = await xmla_server._handle_discover(
                xmla_server._find_method(request), "acme", "jwt-a", session_id="excel-1",
            )
            assert first.status_code == second.status_code == 200
            assert first.body == second.body
            assert b"Revenue" in first.body
            assert b"Region" not in first.body
        assert calls == {"catalogue": 1, "kpis": 1}
    finally:
        rc._reset_metadata_caches_for_tests()


@pytest.mark.asyncio
async def test_mixed_discover_reuses_fresh_catalogue_and_skips_static_model_loads(monkeypatch):
    """Bug-13356: mixed Excel rowsets share one owner load and check every current identity."""
    from defusedxml import ElementTree as ET
    from src import router_client as rc

    rc._reset_metadata_caches_for_tests()
    state = {"version": "v1", "policy": "policy-1"}
    calls = {"catalogue": 0, "measures": 0, "dimensions": 0, "hierarchies": 0,
             "named_sets": 0, "property_builds": 0,
             "surface": [], "freshness": 0}
    original_build = xmla_server.build_discover_response

    def build(*args, **kwargs):
        if kwargs.get("request_type") == "MDSCHEMA_PROPERTIES":
            calls["property_builds"] += 1
        return original_build(*args, **kwargs)

    async def catalogue(tenant_slug, jwt_token):
        calls["catalogue"] += 1
        return ([{"id": "m1", "project_id": "p1", "project_slug": "project",
                  "slug": "model", "deployed_version_id": state["version"]}], ())

    async def freshness(*args, **kwargs):
        calls["freshness"] += 1
        return {"model_id": "m1", "model_slug": "model", "project_slug": "project", "status": "active",
                "deployed_version_id": state["version"], "deploy_epoch": 1,
                "persona_slug": None, "kpi_fingerprint": state["policy"]}

    async def measures(*args, **kwargs):
        calls["measures"] += 1
        return [{"id": "revenue", "name": "Revenue", "default_agg": "sum"}]

    async def dimensions(*args, **kwargs):
        calls["dimensions"] += 1
        return [{"id": "region", "name": "Region", "source": "column"}]

    async def hierarchies(*args, **kwargs):
        calls["hierarchies"] += 1
        return []

    async def surface(*args, **kwargs):
        calls["surface"].append((kwargs.get("deployed_version_id"), kwargs.get("freshness_key")))
        return {"measures": {"revenue"}, "dimensions": {"region"}, "hierarchies": set()}

    async def kpis(*args, **kwargs):
        return []

    async def named_sets(*args, **kwargs):
        calls["named_sets"] += 1
        return []

    monkeypatch.setattr(rc, "_list_all_models_for_tenant_uncached", catalogue)
    monkeypatch.setattr(xmla_server, "get_kpi_catalogue_freshness", freshness)
    monkeypatch.setattr(xmla_server, "get_model_measures", measures)
    monkeypatch.setattr(xmla_server, "get_model_dimensions", dimensions)
    monkeypatch.setattr(xmla_server, "get_model_hierarchies", hierarchies)
    monkeypatch.setattr(xmla_server, "get_model_field_surface", surface)
    monkeypatch.setattr(xmla_server, "get_model_kpis", kpis)
    monkeypatch.setattr(xmla_server, "get_model_named_sets", named_sets)
    monkeypatch.setattr(xmla_server, "build_discover_response", build)

    async def discover(rowset):
        request = ET.fromstring(_discover_xml(rowset, "acme__project__model"))
        return await xmla_server._handle_discover(
            xmla_server._find_method(request), "acme", "jwt-a", session_id="excel-1",
        )

    static = ("DISCOVER_PROPERTIES", "DISCOVER_SCHEMA_ROWSETS", "DISCOVER_LITERALS")
    mixed = (*static, "MDSCHEMA_MEASURES", "MDSCHEMA_PROPERTIES", "MDSCHEMA_HIERARCHIES", "MDSCHEMA_SETS")
    try:
        first = [await discover(rowset) for rowset in static]
        assert all(response.status_code == 200 for response in first)
        assert calls["freshness"] == 3
        assert (calls["measures"], calls["dimensions"], calls["hierarchies"], calls["surface"]) == (0, 0, 0, [])
        baseline = {rowset: (await discover(rowset)).body for rowset in mixed}
        assert calls["freshness"] == 10
        assert calls["catalogue"] == 1
        assert (calls["measures"], calls["dimensions"], calls["hierarchies"]) == (1, 1, 1)
        assert calls["named_sets"] == 1
        assert calls["property_builds"] == 1
        ((version, first_revision),) = set(calls["surface"])
        assert version == "v1" and first_revision and len(calls["surface"]) == 4
        for rowset in mixed:
            assert (await discover(rowset)).body == baseline[rowset]
        assert calls["freshness"] == 17
        assert calls["catalogue"] == 1
        assert (calls["measures"], calls["dimensions"], calls["hierarchies"]) == (1, 1, 1)
        assert calls["named_sets"] == 1
        assert calls["property_builds"] == 1

        state["policy"] = "policy-2"
        assert (await discover("MDSCHEMA_PROPERTIES")).status_code == 200
        version, next_revision = calls["surface"][-1]
        assert version == "v1" and next_revision != first_revision
        assert (calls["measures"], calls["dimensions"], calls["hierarchies"]) == (2, 2, 2)
        assert (await discover("MDSCHEMA_SETS")).status_code == 200
        assert calls["named_sets"] == 2
        assert calls["property_builds"] == 2
        assert (await discover("DISCOVER_PROPERTIES")).body == baseline["DISCOVER_PROPERTIES"]
        assert calls["freshness"] == 20
        state["version"] = "v2"
        assert (await discover("MDSCHEMA_MEASURES")).status_code == 200
        version, deployed_revision = calls["surface"][-1]
        assert version == "v2" and deployed_revision != next_revision
        assert calls["catalogue"] >= 2  # stale listing is bypassed after deploy
        assert calls["freshness"] == 22  # deploy mismatch gets one live recheck
    finally:
        rc._reset_metadata_caches_for_tests()


@pytest.mark.asyncio
async def test_deployed_kpi_metadata_cache_separates_persona_principal_and_version(monkeypatch):
    """Bug-13356/Bug-13357: KPI metadata never crosses a persona, principal, or deploy key."""
    calls = []

    async def kpis(model_id, tenant_slug, jwt_token, *, project_id, persona_id):
        calls.append((jwt_token, persona_id))
        return [{"name": f"{jwt_token}:{persona_id}:{version[0]}"}]

    monkeypatch.setattr(xmla_server, "get_model_kpis", kpis)
    version = ["v1"]

    async def read(jwt, persona, deployed):
        return await xmla_server._load_model_kpis_cached(
            model_id="m1", project_id="p1", tenant_slug="acme",
            jwt_token=jwt, persona_id=persona, deployed_version_id=deployed,
            freshness_key=deployed,
        )

    first = await read("jwt-a", "persona-a", "v1")
    assert await read("jwt-a", "persona-a", "v1") == first
    assert calls == [("jwt-a", "persona-a")]
    assert await read("jwt-a", "persona-b", "v1") != first
    assert await read("jwt-b", "persona-a", "v1") != first
    version[0] = "v2"
    assert await read("jwt-a", "persona-a", "v2") != first
    assert len(calls) == 4


@pytest.mark.asyncio
async def test_deployed_named_sets_reuse_separates_persona_principal_and_policy(monkeypatch):
    """Bug-13356: a governed set list is reused only for its current caller and policy."""
    calls = []

    async def named_sets(model_id, tenant_slug, jwt_token, *, project_id, persona_id):
        calls.append((jwt_token, persona_id))
        return [{"name": f"{jwt_token}:{persona_id}:{len(calls)}"}]

    monkeypatch.setattr(xmla_server, "get_model_named_sets", named_sets)

    async def read(jwt, persona, policy, deployed="v1"):
        return await xmla_server._load_model_named_sets_cached(
            model_id="m1", project_id="p1", tenant_slug="acme", jwt_token=jwt,
            persona_id=persona, deployed_version_id=deployed,
            freshness_key=policy,
        )

    first = await read("jwt-a", "persona-a", "policy-1")
    assert await read("jwt-a", "persona-a", "policy-1") == first
    assert calls == [("jwt-a", "persona-a")]
    assert await read("jwt-a", "persona-b", "policy-1") != first
    assert await read("jwt-b", "persona-a", "policy-1") != first
    assert await read("jwt-a", "persona-a", "policy-2") != first
    assert await read("jwt-a", "persona-a", "policy-2", "v2") != first
    assert len(calls) == 5


@pytest.mark.asyncio
async def test_freshness_client_sends_service_scope_and_separate_caller_token(monkeypatch):
    from src import router_client as rc

    sent = {}

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {"model_id": "model-id", "kpi_fingerprint": "digest"}

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        async def get(self, url, *, headers, params):
            sent.update(url=url, headers=headers, params=params)
            return Response()

    monkeypatch.setattr(rc.httpx, "AsyncClient", Client)
    monkeypatch.setattr(rc, "decode_access_token", lambda token: {"tenant_id": "acme"})
    def mint(**kwargs):
        sent["scope"] = kwargs
        return "service-jwt"

    monkeypatch.setattr(rc, "create_service_access_token", mint)
    result = await rc.get_kpi_catalogue_freshness(
        "model-id", "project-id", "acme", "caller-jwt", persona_id="persona-id",
    )
    assert result["kpi_fingerprint"] == "digest"
    assert sent["url"].endswith("/internal/kpi-catalogue/projects/project-id/models/model-id/freshness")
    assert sent["headers"]["X-Tessallite-Caller-Token"] == "caller-jwt"
    assert sent["headers"]["Authorization"] == "Bearer service-jwt"
    assert sent["scope"]["tenant_id"] == "acme"
    assert sent["scope"]["scopes"] == [rc.SCOPE_KPI_CATALOGUE_FRESHNESS]
    assert sent["params"] == {"persona_id": "persona-id"}


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["unpublish", "delete", "policy"])
async def test_live_kpi_change_withdraws_second_discover(monkeypatch, change):
    from defusedxml import ElementTree as ET
    from src import router_client as rc

    rc._reset_metadata_caches_for_tests()
    state = {"fingerprint": "before", "visible": True}
    calls = {"kpis": 0, "freshness": 0}

    async def catalogue(*args):
        return ([{"id": "m1", "project_id": "p1", "project_slug": "project",
                  "slug": "model", "deployed_version_id": "v1"}], ())

    async def freshness(*args, **kwargs):
        calls["freshness"] += 1
        return {"model_id": "m1", "model_slug": "model", "project_slug": "project", "status": "active",
                "deployed_version_id": "v1", "deploy_epoch": 1,
                "persona_slug": None, "kpi_fingerprint": state["fingerprint"]}

    async def metadata(**kwargs):
        return ([{"id": "revenue", "name": "Revenue", "default_agg": "sum"}], [], [])

    async def surface(*args, **kwargs):
        return {"measures": {"revenue"}, "dimensions": set(), "hierarchies": set()}

    async def kpis(*args, **kwargs):
        calls["kpis"] += 1
        return ([{"id": "k1", "name": "revenue_kpi", "display_name": "Revenue KPI",
                 "expression": 'measure("Revenue")', "target_type": "static",
                 "target_value": 100, "parent_kpi_id": None}]
                if state["visible"] else [])

    monkeypatch.setattr(rc, "_list_all_models_for_tenant_uncached", catalogue)
    monkeypatch.setattr(xmla_server, "get_kpi_catalogue_freshness", freshness)
    monkeypatch.setattr(xmla_server, "_load_model_metadata_cached", metadata)
    monkeypatch.setattr(xmla_server, "get_model_field_surface", surface)
    monkeypatch.setattr(xmla_server, "get_model_kpis", kpis)
    request = ET.fromstring(_discover_xml("MDSCHEMA_KPIS", "acme__project__model"))
    try:
        first = await xmla_server._handle_discover(
            xmla_server._find_method(request), "acme", "jwt-a",
        )
        assert first.status_code == 200 and b"Revenue KPI" in first.body
        state.update(fingerprint=change, visible=False)
        second = await xmla_server._handle_discover(
            xmla_server._find_method(request), "acme", "jwt-a",
        )
        assert second.status_code == 200 and b"Revenue KPI" not in second.body
        assert calls == {"kpis": 2, "freshness": 2}
    finally:
        rc._reset_metadata_caches_for_tests()


@pytest.mark.asyncio
async def test_deploy_between_discovers_reloads_current_catalogue(monkeypatch):
    from defusedxml import ElementTree as ET
    from src import router_client as rc

    rc._reset_metadata_caches_for_tests()
    version = ["v1"]
    calls = {"catalogue": 0}

    async def catalogue(*args):
        calls["catalogue"] += 1
        return ([{"id": "m1", "project_id": "p1", "project_slug": "project",
                  "slug": "model", "deployed_version_id": version[0]}], ())

    async def freshness(*args, **kwargs):
        return {"model_id": "m1", "model_slug": "model", "project_slug": "project", "status": "active",
                "deployed_version_id": version[0], "deploy_epoch": 1 if version[0] == "v1" else 2,
                "persona_slug": None, "kpi_fingerprint": version[0]}

    async def metadata(**kwargs):
        return ([{"id": version[0], "name": version[0], "default_agg": "sum"}], [], [])

    async def surface(*args, **kwargs):
        return {"measures": {version[0]}, "dimensions": set(), "hierarchies": set()}

    async def kpis(*args, **kwargs):
        return []

    monkeypatch.setattr(rc, "_list_all_models_for_tenant_uncached", catalogue)
    monkeypatch.setattr(xmla_server, "get_kpi_catalogue_freshness", freshness)
    monkeypatch.setattr(xmla_server, "_load_model_metadata_cached", metadata)
    monkeypatch.setattr(xmla_server, "get_model_field_surface", surface)
    monkeypatch.setattr(xmla_server, "get_model_kpis", kpis)
    request = ET.fromstring(_discover_xml("MDSCHEMA_MEASURES", "acme__project__model"))
    try:
        first = await xmla_server._handle_discover(
            xmla_server._find_method(request), "acme", "jwt-a",
        )
        assert first.status_code == 200 and b"v1" in first.body
        version[0] = "v2"
        second = await xmla_server._handle_discover(
            xmla_server._find_method(request), "acme", "jwt-a",
        )
        assert second.status_code == 200 and b"v2" in second.body
        assert b"v1" not in second.body
        assert calls["catalogue"] >= 2  # the stale listing was bypassed
    finally:
        rc._reset_metadata_caches_for_tests()


@pytest.fixture
def live_discover_catalogue(monkeypatch):
    """Bug-13356: owner listing and freshness can change between XMLA requests."""
    from defusedxml import ElementTree as ET
    from src import router_client as rc

    rc._reset_metadata_caches_for_tests()
    state = {"project_slug": "project", "access_a": True, "exists_a": True,
             "access_b": True, "exists_b": True, "modeler": True}
    calls = {"freshness": 0, "named_sets": 0}

    async def catalogue(*_args):
        models = []
        if state["access_a"] and state["exists_a"]:
            models.append({"id": "m1", "project_id": "p1", "project_slug": state["project_slug"],
                           "slug": "model", "deployed_version_id": "v1"})
        if state["access_b"] and state["exists_b"]:
            models.append({"id": "m2", "project_id": "p1", "project_slug": state["project_slug"],
                           "slug": "other", "deployed_version_id": "v1"})
        return models, ()

    async def freshness(*_args, **_kwargs):
        calls["freshness"] += 1
        return {"model_id": "m1", "model_slug": "model", "project_slug": state["project_slug"],
                "status": "active", "deployed_version_id": "v1", "deploy_epoch": 1,
                "persona_slug": None, "kpi_fingerprint": "modeler" if state["modeler"] else "viewer"}

    async def metadata(**_kwargs):
        return [], [], []

    async def surface(*_args, **_kwargs):
        return {"measures": set(), "dimensions": set(), "hierarchies": set()}

    async def empty(*_args, **_kwargs):
        return []

    async def fact_group_views(*_args, **_kwargs):
        return {}

    async def named_sets(*_args, **_kwargs):
        calls["named_sets"] += 1
        return ([{"name": "Draft Set", "expression": "{}", "certification_status": "draft"}]
                if state["modeler"] else [])

    monkeypatch.setattr(rc, "_list_all_models_for_tenant_uncached", catalogue)
    monkeypatch.setattr(xmla_server, "get_kpi_catalogue_freshness", freshness)
    monkeypatch.setattr(xmla_server, "_load_model_metadata_cached", metadata)
    monkeypatch.setattr(xmla_server, "get_model_field_surface", surface)
    monkeypatch.setattr(xmla_server, "get_model_personas", empty)
    monkeypatch.setattr(xmla_server, "get_model_fact_group_views", fact_group_views)
    monkeypatch.setattr(xmla_server, "get_model_named_sets", named_sets)

    async def discover(rowset, catalog="acme__project__model", restriction=""):
        request = ET.fromstring(_discover_xml(rowset, catalog, restriction))
        return await xmla_server._handle_discover(
            xmla_server._find_method(request), "acme", "jwt-a",
        )

    yield state, calls, discover
    rc._reset_metadata_caches_for_tests()


@pytest.mark.asyncio
@pytest.mark.parametrize("rowset", ["MDSCHEMA_CATALOGS", "DBSCHEMA_CATALOGS"])
@pytest.mark.parametrize("change", ["access_b", "exists_b"])
async def test_catalogue_restriction_uses_live_listing_for_another_model(
    live_discover_catalogue, rowset, change,
):
    """Bug-13356: removing B from the owner's list withdraws B on the next Discover."""
    state, calls, discover = live_discover_catalogue
    restriction = "<CATALOG_NAME>acme__project__other</CATALOG_NAME>"
    first = await discover(rowset, restriction=restriction)
    assert first.status_code == 200 and b"acme__project__other" in first.body
    state[change] = False  # owner list after revocation or deletion
    second = await discover(rowset, restriction=restriction)
    assert second.status_code == 200 and b"acme__project__other" not in second.body
    assert calls["freshness"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("rowset", ["MDSCHEMA_CATALOGS", "DBSCHEMA_CATALOGS"])
@pytest.mark.parametrize("change", ["access_a", "exists_a"])
async def test_last_catalogue_revocation_returns_no_restricted_row(
    live_discover_catalogue, rowset, change,
):
    """Bug-13356: the last revoked or deleted model leaves no catalogue row."""
    state, calls, discover = live_discover_catalogue
    state["access_b"] = False
    restriction = "<CATALOG_NAME>acme__project__model</CATALOG_NAME>"
    first = await discover(rowset, restriction=restriction)
    assert first.status_code == 200 and b"acme__project__model" in first.body
    state[change] = False
    second = await discover(rowset, restriction=restriction)
    assert second.status_code == 200 and b"acme__project__model" not in second.body
    assert calls["freshness"] == 0


@pytest.mark.asyncio
async def test_project_rename_refuses_old_catalogue_on_next_discover(live_discover_catalogue):
    """Bug-13356: a cached old project name is never a valid live handshake."""
    state, calls, discover = live_discover_catalogue
    first = await discover("DISCOVER_PROPERTIES")
    assert first.status_code == 200 and b"Fault" not in first.body
    state["project_slug"] = "renamed"
    second = await discover("DISCOVER_PROPERTIES")
    assert second.status_code == 404 and b"Fault" in second.body
    assert calls["freshness"] == 2


@pytest.mark.asyncio
async def test_modeler_demotion_withdraws_draft_set_on_next_discover(live_discover_catalogue):
    """Bug-13356: the owner's live role change invalidates draft set reuse."""
    state, calls, discover = live_discover_catalogue
    first = await discover("MDSCHEMA_SETS")
    assert first.status_code == 200 and b"Draft Set" in first.body
    state["modeler"] = False
    second = await discover("MDSCHEMA_SETS")
    assert second.status_code == 200 and b"Draft Set" not in second.body
    assert calls == {"freshness": 2, "named_sets": 2}


@pytest.mark.asyncio
async def test_repeat_member_discovery_reads_the_new_deployment_immediately(monkeypatch):
    """Bug-14466."""
    from defusedxml import ElementTree as ET

    version, epoch, member = "v1", 1, "North"

    async def models(*args, **kwargs):
        return [{"id": "m1", "project_id": "p1", "project_slug": "project",
                 "slug": "model", "deployed_version_id": version,
                 "deploy_epoch": epoch, "security_epoch": 1}]

    async def freshness(*args, **kwargs):
        return {
            "model_id": "m1", "model_slug": "model", "project_slug": "project", "status": "active",
            "deployed_version_id": version, "deploy_epoch": epoch, "security_epoch": 1,
            "member_cacheable": True, "persona_slug": None,
            "kpi_fingerprint": f"{version}/{epoch}",
        }

    async def metadata(**kwargs):
        return [], [{"id": "region", "name": "Region", "source": "column"}], []

    async def surface(*args, **kwargs):
        return {"measures": set(), "dimensions": {"region"}, "hierarchies": set()}

    async def members(*args, **kwargs):
        return {"members": [{"name": member, "value": member, "key": member}], "complete": True}

    monkeypatch.setattr(xmla_server, "list_all_models_for_tenant", models)
    monkeypatch.setattr(xmla_server, "get_kpi_catalogue_freshness", freshness)
    monkeypatch.setattr(xmla_server, "_load_model_metadata_cached", metadata)
    monkeypatch.setattr(xmla_server, "get_model_field_surface", surface)
    monkeypatch.setattr(xmla_server, "get_dimension_members", members)
    element = ET.fromstring(_discover_xml(
        "MDSCHEMA_MEMBERS", "acme__project__model",
        "<HIERARCHY_UNIQUE_NAME>[Dimensions].[Region]</HIERARCHY_UNIQUE_NAME>",
    ))
    method = xmla_server._find_method(element)

    async def browse():
        response = await xmla_server._handle_discover(method, "acme", "jwt", session_id="excel")
        data = ET.fromstring(response.body)
        assert data.find(".//{*}Fault") is None, response.body
        return {caption.text for caption in data.findall(".//{*}MEMBER_CAPTION")}

    assert "North" in await browse()
    member = "South"
    assert "North" in await browse()
    version, epoch = "v2", 2
    captions = await browse()
    assert "South" in captions and "North" not in captions
    epoch, member = 3, "West"
    captions = await browse()
    assert "West" in captions and "South" not in captions
