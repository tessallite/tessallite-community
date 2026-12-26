"""Model -> cube mapping (Bug-6603).

Single source of truth for the XMLA cube SHAPE that every MDSCHEMA rowset
builder and the DISCOVER dimensions builder consumes. Before this module the
cube shape was re-derived ad hoc in half a dozen places, and the model's
hierarchy definitions were grafted in as *detached pseudo-dimensions* that
lost their id, captions, and time typing — so in Excel every dimension read as
a single flat one-level hierarchy and calendar/user hierarchies were neither
time-typed nor persona-scoped correctly (Fable diagnostic symptoms 1 & 2).

What this module produces
-------------------------
``build_cube_dimensions(raw_dimensions, hierarchy_defs)`` returns ONE ordered
list of *cube dimension* dicts that the ``mdschema._rows_*`` builders read.
Each entry carries the correct, pre-computed shape:

- **Attribute (flat) dimensions** — one Tessallite ``Dimension`` (a single
  column) becomes a dimension whose only hierarchy is an *attribute hierarchy*
  (``HIERARCHY_ORIGIN = 2``). SSAS/Excel renders origin-2 as a plain attribute
  field, not a spurious "user-defined one-level hierarchy" (symptom 1).
- **User-defined / calendar hierarchies** — each ``HierarchyDefinition`` becomes
  a dimension whose hierarchy is a *user hierarchy* (``HIERARCHY_ORIGIN = 1``)
  with its ORDERED multi-level levels. ``is_time_dim`` is derived from
  ``dimension_kind == "time"`` (mirroring
  ``shared/semantic/hierarchy_resolver``), so the calendar's Year>Quarter>
  Month>Day levels are typed from their declared ``time_unit`` and Excel treats them
  as a real time hierarchy (symptom 2). The hierarchy's ``id`` is preserved so
  persona ``included_hierarchy_ids`` scoping works instead of silently deleting
  every hierarchy.

Field-list grouping (decision 2026-07-07)
-----------------------------------------
The Excel/BI field list is grouped to mirror the Tessallite excel-plugin: all
STANDALONE flat attribute dimensions collapse into ONE ``[Dimensions]`` group node,
each user/calendar HIERARCHY keeps its own node, and KPIs are their own native
group. The grouping key chosen was NOT source-table or display-folder (the earlier
open question) but a single ``[Dimensions]`` umbrella — see
``docs/questions/questions_xmla-dimension-grouping.md``.

Grouping sets ``DIMENSION_UNIQUE_NAME`` (``dimension_unique_name_for``), and the
whole unique-name tree follows from it. Bug-9771: XMLA/MDX requires a hierarchy's
unique name to be prefixed by the unique name of the dimension that OWNS it, so a
grouped standalone attribute publishes ``[Dimensions].[account_type]``, its levels
``[Dimensions].[account_type].[account_type]``, and its members are built from the
hierarchy name in turn. Member discovery
(``xmla_server._load_discover_member_data``) and the Execute axis / member
unique-name layer (Bug-3617) consume those same names, so they stay consistent —
but they are NOT "unchanged by grouping", and any reasoning that assumes a fixed
``[Name].[Name]`` form is wrong. Each standalone dimension remains its OWN
attribute hierarchy under the group (it is NOT flattened to a single attribute).
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import Enum
from itertools import pairwise

from typing import Any

from shared.config.bootstrap import system_snapshot_get
from src.dax.member_uname import synthetic_all_member_uname
from src.dax.ts_mdx_parser import MdxReference, encode_for_reference, parse_mdx_expression

# HIERARCHY_ORIGIN (MD_ORIGIN) bit values used by SSAS / MSOLAP.
#   1 = MD_ORIGIN_USER_DEFINED  — a modeller-authored multi-level hierarchy
#   2 = MD_ORIGIN_ATTRIBUTE     — the system attribute hierarchy of one column
ORIGIN_USER_DEFINED = "1"
ORIGIN_ATTRIBUTE = "2"
# MD_ORIGIN_ATTRIBUTE | MD_ORIGIN_KEY_ATTRIBUTE: the attribute hierarchy a
# dimension is keyed on. Excel bases a Timeline on a key attribute of a time
# dimension whose member value is a date ([MS-XLSX] Timeline Cache; ECMA-376
# cacheHierarchy keyAttribute / memberValueDatatype).
ORIGIN_KEY_ATTRIBUTE = "6"

# OLE DB type indicators used for level and member-value typing.
DBTYPE_WSTR = "130"
DBTYPE_DATE = "7"
_DAY_UNIT = "day"

# Bug-6603 (field-list grouping decision, 2026-07-07): the Excel/BI field list must
# mirror the excel-plugin's grouped sections — STANDALONE dimensions gathered into ONE
# group, HIERARCHIES in their own group(s), KPIs in their own group. In SSAS a client
# groups the field list by the DIMENSION_UNIQUE_NAME *column*, so grouping is achieved
# by giving every standalone attribute dimension one shared containing dimension node
# named ``[Dimensions]`` while each user/calendar hierarchy keeps its own node (which
# preserves its per-dimension time typing).
#
# SUPERSEDED IN PART by Bug-9771. This block used to state that HIERARCHY / LEVEL /
# MEMBER unique names were "deliberately LEFT as ``[Name].[Name]``" so that grouping
# touched the DIMENSION_UNIQUE_NAME column ONLY. That is no longer true and must not be
# relied on: XMLA/MDX requires a hierarchy's unique name to be prefixed by the unique
# name of the dimension that OWNS it, so a grouped attribute now publishes
# ``[Dimensions].[account_type]`` (and its levels nest under that). See
# ``hierarchy_unique_name_for`` for the governing contract. Grouping therefore changes
# the whole unique-name tree, not one column.
STANDALONE_GROUP_NAME = "Dimensions"
STANDALONE_GROUP_UNIQUE_NAME = f"[{STANDALONE_GROUP_NAME}]"

# Bug-6891 (user decision 2026-07-10, supersedes the hierarchies-own-node part
# of the 2026-07-07 grouping decision): multi-level user/calendar hierarchies
# collapse into ONE [Hierarchies] group node so the field list reads
# measures / KPIs / Dimensions / Hierarchies. The claim that grouping remains
# "the DIMENSION_UNIQUE_NAME column only" was superseded by Bug-9771 — see the
# Bug-6603 block above; hierarchy and level unique names are prefixed by the
# group node they belong to.
# Level time typing survives via MDSCHEMA_LEVELS; the group node itself is
# DIMENSION_TYPE 3 (mixed content), like [Dimensions].
HIERARCHY_GROUP_NAME = "Hierarchies"
HIERARCHY_GROUP_UNIQUE_NAME = f"[{HIERARCHY_GROUP_NAME}]"

# Bug-9878 (owner decision 2026-09-05, option D "embedded date hierarchies"):
# everything time-typed -- the flat date/timestamp attributes AND the calendar
# hierarchies built over them -- lives in ONE ``[Time]`` dimension node of
# DIMENSION_TYPE 1, the SSAS "Date dimension" shape (attributes and user
# hierarchies of one time dimension side by side). Before this the flat time
# attributes each kept a top-level node of their own (five stray peers of
# [Dimensions] and [Hierarchies] in Excel's field list) while their calendar
# hierarchies sat under [Hierarchies]. One typed node keeps Excel's date
# Timeline filter (it needs a time-typed dimension) and removes the clutter.
# [Hierarchies] keeps the non-time user hierarchies (Geography Channel).
TIME_GROUP_NAME = "Time"
TIME_GROUP_UNIQUE_NAME = f"[{TIME_GROUP_NAME}]"


def model_field_name_from_reference(parts: tuple[str, ...]) -> str:
    """Extract a candidate field name from a wire or internal reference."""
    first = parts[0].casefold()
    if len(parts) > 1 and first in {
        "measures", STANDALONE_GROUP_NAME.casefold(),
        TIME_GROUP_NAME.casefold(), HIERARCHY_GROUP_NAME.casefold(),
    }:
        return parts[1]
    return parts[0]


def field_list_grouping_enabled() -> bool:
    """Whether the field-list grouping above is applied (Bug-9788).

    Defaults TRUE -- the shipped behaviour, and a user decision.

    GROUPING IS NOT THE SAVE-CORRUPTION CAUSE. Do not re-derive that hypothesis
    from this flag's existence. Two independent pieces of evidence in this
    repository disprove it:

    - ``work/evidence/save-regression-2026-08-29/README.md`` — the workbook that
      SAVED CORRECTLY (``Book1-SAVED-OK-27aug.xlsx``) already carried 72
      hierarchies under ``[Dimensions]``, i.e. grouping was ENABLED. The only
      structural difference from the corrupted file is ``allUniqueName``
      (0 vs 85), which Bug-9772 introduced by advertising ``ALL_MEMBER``
      (Bug-9789).
    - ``work/sessions/2026-08-29-160000.md`` — a live test with grouping OFF
      still failed to save, and grouping is recorded there under "Hypotheses
      ELIMINATED, each on evidence -- do not retry".

    The flag is retained as a controlled INTERACTION test for the current
    post-Bug-9771 save/reopen path (Bug-9788), not as a suspected root cause. It
    is a config value rather than a code edit so a flip costs a container
    restart, not a rebuild.

    An environment variable wins over the config file. A deployed container's
    source tree is read-only, so the file alone would need a rebuild per flip;
    the variable makes the experiment a restart. It is also the right home for a
    per-deployment switch regardless.
    """
    import os as _os

    _env = _os.environ.get("TESSALLITE_XMLA_FIELD_LIST_GROUPING")
    if _env is not None and _env.strip() != "":
        return _env.strip().lower() not in {"0", "false", "no", "off"}
    try:
        from src.dax.xmla_config import MDSCHEMA_CONFIG as _c
        return bool(_c.get("field_list_grouping", {}).get("enabled", True))
    except Exception:
        # Fail to the SHIPPED behaviour: a missing or malformed config must not
        # silently change the cube shape every client has already cached.
        return True


def is_excel_xmla_client(
    *,
    client_app_name: str | None = None,
    properties: dict | None = None,
) -> bool:
    """Return whether the XMLA request originates from native Excel/MSOLAP."""
    app_name = client_app_name or ""
    if properties:
        app_name = str(properties.get("SspropInitAppName") or app_name)
    return "excel" in app_name.strip().lower()


def advertise_all_member(
    *,
    client_app_name: str | None = None,
    properties: dict | None = None,
) -> bool:
    """Whether ``MDSCHEMA_HIERARCHIES`` emits the ``ALL_MEMBER`` column.

    For Excel this is one element of the single ``native-all`` wire contract
    and is never decided on its own: the axis coordinate (``rollup_wire_mode``)
    and the member-property enumeration (``advertise_member_properties``) move
    with it. It is always advertised to Excel. ``TESSALLITE_XMLA_ALL_MEMBER``
    cannot move Excel; it remains an emergency suppression override for other
    clients only. The legacy ``calculated-total`` profile was retired
    (Bug-9874).

    History, kept because this flag was flipped six times between 2026-08-29
    and 2026-09-03 on the belief that advertising it refused ``SaveAs``
    ("Document not saved.", ~50 ms, no file activity): added by ``c8cef7195``,
    removed by ``450565d65``, restored by ``0daca7c35``, removed by
    ``de820dd72``, restored by Bug-9789's controlled A/B. Every one of those
    observations was real and every conclusion drawn from them was wrong.
    ``ALL_MEMBER`` was never the cause. It decides whether Excel mounts the
    ``(All)`` level as a field; with it advertised the level is implicit, and
    the intrinsic member properties enumerated by ``MDSCHEMA_PROPERTIES`` -
    which Excel treats as custom properties needing pivot-cache fields - then
    have nothing to bind to, so the OOXML writer refuses. Remove those rows
    and the native shape saves, as a real engine's does. Bisected one Discover
    variable per rebuild on 2026-09-03 (`probe_save_formats`), confirmed
    against the Power BI Desktop engine, recorded on Bug-9772 and in
    ``docs/architecture/architecture_excel-hierarchy-contract.md``, "Why Excel
    receives no intrinsic member properties".

    The two-flat-attribute save (Bug-9788) and the two- and three-dimension
    saves (Bug-9789) were the same defect and pass on ``native-all``
    (harness 16-4, 16-5, 16-16..16-20, 17, 18; 2026-09-04).
    """
    import os as _os

    if is_excel_xmla_client(
        client_app_name=client_app_name,
        properties=properties,
    ):
        # Bug-9772: one element of Excel's single wire contract, paired with
        # rollup_wire_mode. TESSALLITE_XMLA_ALL_MEMBER cannot move Excel.
        return True

    _env = _os.environ.get("TESSALLITE_XMLA_ALL_MEMBER")
    if _env is not None and _env.strip() != "":
        return _env.strip().lower() not in {"0", "false", "no", "off"}

    return True


def suppress_rollup_all_member(
    client_app_name: str | None = None,
    properties: dict | None = None,
) -> bool:
    """Omit All-grain tuples from rollup Execute axes (Bug-9788 pairing).

    ``ALL_MEMBER`` advertising and rollup All-grain tuples are ONE paired wire
    contract, not two independent switches. A client whose DISCOVER omitted
    ``ALL_MEMBER`` must not receive All members as Execute axis data: Excel's
    pivot-cache writer refuses ``Workbook.SaveAs`` outright ("Document not
    saved.", a sub-60 ms synchronous refusal with no dialog) when the axis
    carries All members its metadata never declared.

    Proven live on ALEX, 2026-09-02 (Bug-9788): one gateway image, only
    ``TESSALLITE_XMLA_SUPPRESS_ROLLUP_ALL`` changed between runs —

        env unset (decoupled default False)  -> 16-16 and 16-20 save FAIL
        env=true  (paired suppression)       -> 16-16, 16-20 and all controls PASS

    with ``[XMLA-9644] dropped 6/41`` / ``6/16`` log lines proving the All rows
    were live on the exact failing queries. The failing set — two or more flat
    attribute hierarchies on one axis — is exactly the set that reaches the
    multi-hierarchy rollup path, the only Execute path that still emitted
    unadvertised All members. A saved workbook shows Excel happily persists the
    ``[(All)]`` LEVEL cacheField and the All DEFAULT_MEMBER name with
    ``allUniqueName`` absent; only All members as axis DATA break the writer.

    The decoupling this reverts (450565d65, "restore native Excel rollups")
    traded that save failure for visible subtotal rows. The subtotal-display
    gap is real but belongs to Bug-9772; a refused save is strictly worse than
    a blank subtotal, and the blank rows carry NO wrong numbers (verified from
    the saved grid: detail averages source-computed, All rows empty).

    The Excel pairing is not overrideable, mirroring ``advertise_all_member``:
    an environment flag must not be able to split a wire contract known to
    make workbooks unsaveable. For other clients
    ``TESSALLITE_XMLA_SUPPRESS_ROLLUP_ALL`` remains an explicit emergency
    switch; otherwise suppression simply follows ``advertise_all_member`` so
    DISCOVER and Execute stay consistent for every client.
    """
    return rollup_wire_mode(
        client_app_name=client_app_name, properties=properties,
    ) is RollupWireMode.SUPPRESS


@dataclass(frozen=True)
class XmlaClientProfile:
    """The complete wire contract for one client, decided in one place.

    Excel's contract has three elements that were once three independent
    switches — and every regression in the Bug-9772/9788/9789 history came
    from flipping one without the others. They are one object now; the
    per-element accessors below are derived views of it, not decisions.
    """

    advertise_all_member: bool
    rollup_wire_mode: "RollupWireMode"
    advertise_kpis: bool
    advertise_member_properties: bool


def xmla_client_profile(
    client_app_name: str | None = None,
    properties: dict | None = None,
) -> "XmlaClientProfile":
    """Resolve the wire contract for this client.

    Excel gets the one measured profile, ``native-all`` (Bug-9772; the
    legacy ``calculated-total`` profile was retired by Bug-9874):
    ``ALL_MEMBER`` advertised, native All on the axis, and NO
    intrinsic member-property rows. The last element is what lets the OOXML
    pivot-cache writer persist the native shape: with the ``(All)`` level
    implicit, every enumerated property is a field Excel cannot serialise and
    ``SaveAs`` is refused in ~50 ms. A real engine (SSAS, Power BI) lists no
    intrinsic properties either. Measured 2026-09-04: save ``.xlsx`` → close →
    reopen → refresh → correct totals, one properly parented total per group.

    KPI discovery follows ``advertise_kpis_in_discover`` (Bug-9830).
    Other clients: native All advertised and returned, intrinsic properties
    enumerated as before; the emergency ``TESSALLITE_XMLA_SUPPRESS_ROLLUP_ALL``
    / ``TESSALLITE_XMLA_ALL_MEMBER`` overrides apply to them only.
    """
    return XmlaClientProfile(
        advertise_all_member=advertise_all_member(
            client_app_name=client_app_name, properties=properties,
        ),
        rollup_wire_mode=rollup_wire_mode(
            client_app_name=client_app_name, properties=properties,
        ),
        advertise_kpis=advertise_kpis_in_discover(
            client_app_name=client_app_name, properties=properties,
        ),
        advertise_member_properties=advertise_member_properties(
            client_app_name=client_app_name, properties=properties,
        ),
    )


class RollupWireMode(str, Enum):
    """How an aggregate (grain -1) coordinate is represented on the wire.

    One owner for a decision that used to be split across independent
    booleans — which is how Excel repeatedly ended up with Discover and
    Execute disagreeing.
    """

    NATIVE_ALL = "native_all"            # MEMBER_TYPE=2 synthetic All member
    SUPPRESS = "suppress"                # drop the aggregate rows entirely


EXCEL_PROFILE_NATIVE_ALL = "native-all"
"""The only Excel wire profile (Bug-9772; Bug-9874 retired ``calculated-total``).

Excel's wire contract is one paired thing: ``ALL_MEMBER`` advertised in
Discover, the native All member as every aggregate coordinate on the Execute
axis, and no intrinsic member-property rows. Six separate regressions came
from flipping one element alone, which is why none is individually
overridable for Excel. Measured on ALEX with ``probe_save_formats`` and the
persistence ladder: Excel mounts the data level only, keeps ``(All)``
implicit, renders one correctly parented total per group with the
hierarchy's own caption, and saves ``.xlsx``.
"""


def rollup_wire_mode(
    client_app_name: str | None = None,
    properties: dict | None = None,
) -> RollupWireMode:
    """Aggregate-coordinate representation for this client (Bug-9772).

    Native Excel always gets ``NATIVE_ALL`` (the ``native-all`` profile):
    every source-computed subtotal and grand-total row sits on the native All
    member, ``ALL_MEMBER`` is advertised, and the intrinsic member-property
    rowset is omitted; the workbook saves as .xlsx and survives
    reopen/refresh. The elements move together with ``advertise_all_member``
    and ``advertise_member_properties``; none is environment-overridable on
    its own for Excel — the whole point is one coherent contract.

    Other clients keep native All. ``TESSALLITE_XMLA_SUPPRESS_ROLLUP_ALL``
    remains an explicit emergency switch for them; otherwise suppression simply
    follows ``advertise_all_member`` so Discover and Execute stay consistent.
    """
    import os as _os

    if is_excel_xmla_client(
        client_app_name=client_app_name,
        properties=properties,
    ):
        return RollupWireMode.NATIVE_ALL

    _env = _os.environ.get("TESSALLITE_XMLA_SUPPRESS_ROLLUP_ALL")
    if _env is not None and _env.strip() != "":
        forced = _env.strip().lower() not in {"0", "false", "no", "off"}
        return RollupWireMode.SUPPRESS if forced else RollupWireMode.NATIVE_ALL
    if advertise_all_member(
        client_app_name=client_app_name,
        properties=properties,
    ):
        return RollupWireMode.NATIVE_ALL
    return RollupWireMode.SUPPRESS


def advertise_member_properties(
    *,
    client_app_name: str | None = None,
    properties: dict | None = None,
) -> bool:
    """Whether ``MDSCHEMA_PROPERTIES`` enumerates intrinsic member properties.

    Excel gets none: Excel treats every PROPERTY_TYPE=1 row as a custom
    member property that needs a pivot-cache field, and with the ``(All)``
    level implicit those fields cannot be serialised — the sole cause of the
    native-shape ``.xlsx`` refusal (Bug-9772 bisect, 2026-09-03/04). Every
    other client keeps the enumeration it always had.
    """
    return not is_excel_xmla_client(
        client_app_name=client_app_name,
        properties=properties,
    )


def advertise_kpis_in_discover(
    *,
    client_app_name: str | None = None,
    properties: dict | None = None,
) -> bool:
    """Whether ``MDSCHEMA_KPIS`` emits any rows for this client.

    ``TESSALLITE_XMLA_KPIS`` remains an emergency override. The supported
    default enables KPI discovery for Excel, while the row builder applies the
    executable-value/persona/deployed-snapshot eligibility contract so an empty
    or hidden KPI is never advertised (Bug-9830).
    """
    import os as _os

    _env = _os.environ.get("TESSALLITE_XMLA_KPIS")
    if _env is not None and _env.strip() != "":
        return _env.strip().lower() not in {"0", "false", "no", "off"}

    return True


def include_empty_value_kpis(
    *,
    client_app_name: str | None = None,
    properties: dict | None = None,
) -> bool:
    """Deprecated compatibility alias for the KPI discovery switch.

    Empty values are filtered by the shared XMLA KPI eligibility path, not by
    this switch. ``TESSALLITE_XMLA_KPIS`` is still honored for emergency
    containment.
    """
    return advertise_kpis_in_discover(
        client_app_name=client_app_name,
        properties=properties,
    )


def is_standalone_attribute(dimension: dict[str, Any]) -> bool:
    """True when a cube dimension is a standalone flat attribute.

    Only genuinely flat single-attribute dimensions (attribute-hierarchy origin)
    share the one ``[Dimensions]`` group node. Any multi-level structure — a user
    or calendar hierarchy (``source == "hierarchy"``) OR a dimension that carries
    its own multi-level shape (user-defined origin) — keeps its OWN dimension node
    so its levels and per-dimension time typing are preserved. Resolving via
    :func:`hierarchy_origin_for` keeps this in lock-step with the SSAS grammar the
    ``_rows_hierarchies`` builder emits (origin 2 = attribute, origin 1 = hierarchy).

    A flat TIME dimension (``is_time_dim``) is not a standalone attribute
    either: it belongs to the time-typed ``[Time]`` node (Bug-9878), whose
    DIMENSION_TYPE 1 agrees with the hierarchy row and keeps Excel's Timeline.
    """
    return (
        dimension.get("source") != "hierarchy"
        and not dimension.get("is_time_dim")
        and hierarchy_origin_for(dimension) == ORIGIN_ATTRIBUTE
    )


def is_time_group_member(dimension: dict[str, Any]) -> bool:
    """True when a cube dimension belongs to the shared ``[Time]`` node
    (Bug-9878): a flat time attribute or a calendar/time hierarchy."""
    return bool(dimension.get("is_time_dim"))


def default_time_group_member(
    time_members: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """The member of the ``[Time]`` group a client is told is its default.

    1. The time hierarchy the modeller chose as the model's default time
       hierarchy (``is_default_time``), when this caller can see it.
    2. Otherwise the first date dimension: a single date field (not a
       hierarchy), first by name, the order the field list shows them in.
    3. A group that holds hierarchies only: the first of them by name.

    The order is stated here, not inherited from the order a list happened to
    arrive in, so the answer is the same on every request.
    """
    if not time_members:
        return None
    chosen = [member for member in time_members if member.get("is_default_time")]
    if chosen:
        return chosen[0]

    def by_name(member: dict[str, Any]) -> tuple[str, str]:
        name = str(member.get("name") or "")
        return (name.casefold(), name)

    date_fields = [
        member for member in time_members
        if hierarchy_origin_for(member) == ORIGIN_ATTRIBUTE
    ]
    return min(date_fields or time_members, key=by_name)


def is_grouped_hierarchy(dimension: dict[str, Any]) -> bool:
    """True when a cube dimension is a multi-level NON-time user hierarchy that
    collapses into the shared ``[Hierarchies]`` group node (Bug-6891). Time
    hierarchies belong to ``[Time]`` (Bug-9878, see ``is_time_group_member``)."""
    return (
        hierarchy_origin_for(dimension) == ORIGIN_USER_DEFINED
        and not is_time_group_member(dimension)
    )


def dimension_unique_name_for(dimension: dict[str, Any]) -> str:
    """DIMENSION_UNIQUE_NAME (the field-list group key column) for a cube dimension.

    Standalone attributes collapse to the shared ``[Dimensions]`` group;
    every time-typed field -- flat date attributes and calendar hierarchies --
    collapses to the shared, time-typed ``[Time]`` group (Bug-9878);
    the remaining multi-level user hierarchies collapse to the shared
    ``[Hierarchies]`` group (Bug-6891).

    This value is the ROOT of the whole unique-name tree, not an isolated
    grouping column. Bug-9771: ``hierarchy_unique_name_for`` prefixes the
    hierarchy with whatever this returns, levels nest under the hierarchy, and
    member unique names are built from the hierarchy name — so grouping changes
    all four. The earlier claim that hierarchy/level/member names "stay
    ``[<name>].[<name>]``" is FALSE; see ``hierarchy_unique_name_for``.
    """
    # A session view explicitly declares this protocol identity. It is not a
    # model field name or another field-list grouping policy (Bug-10927).
    if dimension.get("xmla_dimension_unique_name"):
        return str(dimension["xmla_dimension_unique_name"])
    # Bug-9788: when grouping is switched off every dimension keeps its OWN node.
    # The hierarchy/level/member unique names follow from this function through
    # hierarchy_unique_name_for, so the whole cube stays internally consistent in
    # either mode -- the point of the flag is to change ONE structural variable,
    # not to produce a half-grouped cube. (The known-good workbook did NOT record
    # the ungrouped shape: Book1-SAVED-OK-27aug.xlsx saved WITH grouping on.)
    if field_list_grouping_enabled():
        if is_standalone_attribute(dimension):
            return STANDALONE_GROUP_UNIQUE_NAME
        if is_time_group_member(dimension):
            return TIME_GROUP_UNIQUE_NAME
        if is_grouped_hierarchy(dimension):
            return HIERARCHY_GROUP_UNIQUE_NAME
    # Bug-6746/Bug-6806: escape ``]`` in the name so a dimension literally named
    # with a ``]`` produces a valid MDX unique name the escape-aware parse path
    # reads back correctly.
    name = str(dimension.get("name", "")).replace("]", "]]")
    return f"[{name}]"


def hierarchy_unique_name_for(dimension: dict[str, Any]) -> str:
    """HIERARCHY_UNIQUE_NAME for a cube dimension — the WIRE form.

    Bug-9771: XMLA/MDX object naming requires a hierarchy's unique name to be
    prefixed by the unique name of the dimension that OWNS it::

        HIERARCHY_UNIQUE_NAME == <DIMENSION_UNIQUE_NAME>.<hierarchy name>

    (Real SSAS: dimension ``[Product]`` owns ``[Product].[Color]``.)

    The Bug-6603/Bug-6891 grouping set ``DIMENSION_UNIQUE_NAME`` to the shared
    ``[Dimensions]`` / ``[Hierarchies]`` group node but deliberately left the
    hierarchy unique name as ``[Name].[Name]`` so the Execute and member
    discovery paths would not have to change. That combination is not
    expressible in the grammar: ``[account_type].[account_type]`` declares an
    owning dimension ``[account_type]`` which does NOT exist in
    MDSCHEMA_DIMENSIONS (only the group nodes and the flat time dims do). Excel
    cannot resolve the owner, and falls back to the level-0 caption — which is
    why every grouped flat attribute rendered as ``(All)`` in the PivotTable
    Rows drop zone.

    Deriving the hierarchy name from ``dimension_unique_name_for`` makes the
    two columns consistent BY CONSTRUCTION, so the grammar holds for grouped
    and ungrouped fields alike. For a field that already keeps its own
    dimension node (the flat time dimensions) this returns exactly what it
    always did, ``[business_date].[business_date]`` — those were already
    conformant, which is why they never showed the ``(All)`` symptom.

    This is the WIRE name. Internally the gateway still addresses hierarchies
    as ``[Name].[Name]``; ``mdx_execute`` maps between the two at the response
    boundary and ``xmla_server`` normalises inbound MDX, so no member/axis
    resolution logic has to learn the grouped form.
    """
    if dimension.get("xmla_hierarchy_unique_name"):
        return str(dimension["xmla_hierarchy_unique_name"])
    name = str(dimension.get("name", "")).replace("]", "]]")
    return f"{dimension_unique_name_for(dimension)}.[{name}]"


def internal_hierarchy_unique_name_for(dimension: dict[str, Any]) -> str:
    """The INTERNAL ``[Name].[Name]`` hierarchy bracket for a cube dimension.

    This is the form every parser, member builder and axis resolver in
    ``mdx_execute`` works in (see :func:`hierarchy_unique_name_for` for why the
    wire form differs). Kept here so producer and consumer derive both names
    from ONE definition instead of re-spelling the bracket grammar.
    """
    name = str(dimension.get("name", "")).replace("]", "]]")
    return f"[{name}].[{name}]"


def _levels_are_multi(levels: Any) -> bool:
    """True when a level list describes more than one data level."""
    if not isinstance(levels, list):
        return False
    count = 0
    for lvl in levels:
        if isinstance(lvl, dict):
            if str(lvl.get("name", "")).strip():
                count += 1
        elif str(lvl).strip():
            count += 1
        if count > 1:
            return True
    return False


def _normalize_levels(levels: Any) -> list[dict[str, Any]]:
    """Return ordered ``[{name, ordinal, time_unit, data_type}]`` from a hierarchy's levels.

    Accepts the model-service ``HierarchyLevelResponse`` shape (dicts with
    ``name``/``ordinal``/``time_unit``) and is defensive about bare-string
    level lists. Ordering is by ``ordinal`` so ``LEVEL_NUMBER`` comes out
    monotonic in the builders.
    """
    if not isinstance(levels, list):
        return []
    detailed: list[dict[str, Any]] = []
    for idx, lvl in enumerate(levels):
        if isinstance(lvl, dict):
            name = str(lvl.get("name", "")).strip()
            if not name:
                continue
            key_attribute = lvl.get("key_attribute")
            detailed.append({
                "name": name,
                "ordinal": int(lvl.get("ordinal", idx) or 0),
                "time_unit": lvl.get("time_unit"),
                # The level key's column type, when the model service gives it.
                "data_type": lvl.get("data_type") or (
                    key_attribute.get("data_type")
                    if isinstance(key_attribute, dict) else None
                ),
            })
        else:
            name = str(lvl).strip()
            if not name:
                continue
            detailed.append({"name": name, "ordinal": idx, "time_unit": None})
    detailed.sort(key=lambda item: item["ordinal"])
    return detailed


def is_date_data_type(data_type: Any) -> bool:
    """True for a calendar-date or timestamp column type (``date``,
    ``datetime``, ``timestamp``, ``timestamp with time zone``, ...)."""
    text = str(data_type or "").strip().lower()
    return "date" in text or "timestamp" in text


def _is_date_grain(unit: Any, data_type: Any) -> bool:
    """A day-grain field whose values are dates: declared at day grain and
    typed as a date, or typed by nothing at all (a derived date field carries
    no column type)."""
    if str(unit or "").strip().lower() != _DAY_UNIT:
        return False
    return is_date_data_type(data_type) or not str(data_type or "").strip()


def date_level_names(dimension: dict[str, Any]) -> frozenset[str]:
    """Names of a cube dimension's levels whose members are calendar dates.

    The single owner of "this level is a date" (Bug-10924): the schema rowsets
    type such a level as a date and the Execute axis types its member values
    the same way, so the two can never disagree. Only time dimensions have
    date levels: the Day level of a time hierarchy, and the one level of a
    flat date or timestamp field.
    """
    if not dimension.get("is_time_dim"):
        return frozenset()
    levels = dimension.get("levels")
    if dimension.get("source") == "hierarchy" or _levels_are_multi(levels):
        return frozenset(
            str(level.get("name"))
            for level in levels or []
            if isinstance(level, dict) and level.get("name")
            and _is_date_grain(level.get("time_unit"), level.get("data_type"))
        )
    name = str(dimension.get("name") or "")
    data_type = dimension.get("data_type")
    if name and (
        is_date_data_type(data_type)
        or _is_date_grain(dimension.get("time_grain"), data_type)
    ):
        return frozenset({name})
    return frozenset()


def is_date_key_attribute(dimension: dict[str, Any]) -> bool:
    """True for a flat date field of the time dimension: the attribute a
    Timeline is based on."""
    return (
        dimension.get("source") != "hierarchy"
        and not _levels_are_multi(dimension.get("levels"))
        and bool(date_level_names(dimension))
    )


def advertised_hierarchy_origin(dimension: dict[str, Any]) -> str:
    """HIERARCHY_ORIGIN / LEVEL_ORIGIN as advertised to clients.

    :func:`hierarchy_origin_for` stays the structural answer (attribute or
    user hierarchy) every grouping decision reads; a flat date field is
    additionally advertised as a key attribute.
    """
    if is_date_key_attribute(dimension):
        return ORIGIN_KEY_ATTRIBUTE
    return hierarchy_origin_for(dimension)


def hierarchy_origin_for(dimension: dict[str, Any]) -> str:
    """Resolve HIERARCHY_ORIGIN for a cube dimension dict.

    Explicit ``hierarchy_origin`` (set by :func:`build_cube_dimensions`) wins.
    Otherwise derive from shape so direct builder callers (and unit tests that
    pass raw dicts) still get the correct SSAS grammar: a multi-level dimension
    is a user-defined hierarchy (origin 1); a single-column dimension is an
    attribute hierarchy (origin 2).
    """
    explicit = dimension.get("hierarchy_origin")
    if explicit:
        return str(explicit)
    if dimension.get("source") == "hierarchy":
        return ORIGIN_USER_DEFINED
    if _levels_are_multi(dimension.get("levels")):
        return ORIGIN_USER_DEFINED
    return ORIGIN_ATTRIBUTE


def _level_key_ids(level: dict[str, Any]) -> set[str]:
    logical_keys = level.get("key_dimension_ids")
    if logical_keys is not None:
        return {str(key) for key in logical_keys}
    key = (level.get("key_attribute") or {}).get("id") or level.get("key_attribute_id")
    return {str(key)} if key else set()


def _is_level_key_attribute(
    dimension: dict[str, Any], key_ids: set[str],
) -> bool:
    """Match an admitted dimension identity to a hierarchy level's key."""
    dim_ids = {
        str(dimension.get(field) or "").strip()
        for field in ("id", "user_defined_attribute_id", "source_column_id")
    } - {""}
    return bool(dim_ids & key_ids)


def build_cube_dimensions(
    raw_dimensions: list[dict[str, Any]],
    hierarchy_defs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Map model metadata to the ordered XMLA cube-dimension list.

    Attribute dimensions come first (in model order), then user-defined and
    calendar hierarchies. An attribute and a hierarchy can share a model name
    and still belong to different XMLA namespaces. Coalesce only entries that
    describe the same XMLA hierarchy, such as a projected session hierarchy
    and its explicitly named result column.
    """
    by_identity: dict[str, dict[str, Any]] = {}

    # Flat member names normally are the column's own distinct keys. A key
    # used by a hierarchy level with a display attribute can instead have
    # display MEMBER_NAMEs, which may repeat. Keep that existing producer
    # contract and conservatively make no name-uniqueness promise for it.
    display_key_ids: set[str] = set()
    for hierarchy in hierarchy_defs:
        for level in hierarchy.get("levels") or []:
            if not isinstance(level, dict):
                continue
            has_display = level.get("has_display_attribute")
            if has_display is None:
                has_display = any(
                    attribute.get("role") == "display"
                    for attribute in level.get("attributes") or []
                    if isinstance(attribute, dict)
                )
            if has_display:
                display_key_ids.update(_level_key_ids(level))

    for item in raw_dimensions:
        name = str(item.get("name", "")).strip()
        if not name:
            continue
        enriched = dict(item)
        enriched.setdefault("source", "dimension")
        enriched["member_names_are_keys"] = bool(
            item.get("is_backed_attribute") if item.get("is_backed_attribute") is not None
            else item.get("source_column_id") or item.get("user_defined_attribute_id")
        ) and not _is_level_key_attribute(item, display_key_ids)
        # A plain Tessallite dimension is one column -> attribute hierarchy.
        # (If a raw dim already carries multi-levels, honour that as a user
        # hierarchy.)
        enriched["hierarchy_origin"] = (
            ORIGIN_USER_DEFINED
            if _levels_are_multi(enriched.get("levels"))
            else ORIGIN_ATTRIBUTE
        )
        by_identity[hierarchy_unique_name_for(enriched).casefold()] = enriched

    cube_hierarchies: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    for hierarchy in hierarchy_defs:
        name = str(hierarchy.get("name", "")).strip()
        if not name:
            continue
        levels = _normalize_levels(hierarchy.get("levels"))
        kind = hierarchy.get("dimension_kind")
        is_time = str(kind or "").strip().lower() == "time"
        hid = str(hierarchy.get("id", ""))
        cube_hier: dict[str, Any] = {
            "name": name,
            "source": "hierarchy",
            "hierarchy_id": hid,
            "id": hid,
            "display_name": hierarchy.get("display_name") or name,
            "description": hierarchy.get("description") or "",
            "is_hidden": bool(hierarchy.get("is_hidden", False)),
            "is_time_dim": is_time,
            "dimension_kind": kind,
            "calendar_type": hierarchy.get("calendar_type"),
            "levels": levels,
            "hierarchy_origin": ORIGIN_USER_DEFINED,
            "is_default_time": is_time and bool(hierarchy.get("is_default_time")),
        }
        for field in ("xmla_dimension_unique_name", "xmla_hierarchy_unique_name"):
            if hierarchy.get(field):
                cube_hier[field] = hierarchy[field]
        if hierarchy.get("model_hierarchy_name"):
            cube_hier["model_hierarchy_name"] = hierarchy["model_hierarchy_name"]
        cube_hierarchies[hierarchy_unique_name_for(cube_hier).casefold()] = (cube_hier, hierarchy)

    reserved = by_identity.keys() | cube_hierarchies.keys()
    for identity, (cube_hier, hierarchy) in cube_hierarchies.items():
        existing = by_identity.get(identity)
        level_keys = {
            key for level in hierarchy.get("levels") or [] if isinstance(level, dict)
            for key in _level_key_ids(level)
        }
        if (
            existing is not None
            and is_time_group_member(cube_hier)
            and is_time_group_member(existing)
            and hierarchy_origin_for(existing) == ORIGIN_ATTRIBUTE
            and not existing.get("xmla_hierarchy_unique_name")
            and not _is_level_key_attribute(existing, level_keys)
        ):
            # Preserve the calendar hierarchy's published name. The flat field
            # keeps its model name for SQL and gets a distinct Time identity.
            owner = dimension_unique_name_for(existing)
            name = existing["name"].replace("]", "]]")
            suffix = " (Attribute)"
            alternate = f"{owner}.[{name}{suffix}]"
            number = 1
            while alternate.casefold() in reserved:
                number += 1
                suffix = f" (Attribute {number})"
                alternate = f"{owner}.[{name}{suffix}]"
            reserved.add(alternate.casefold())
            by_identity.pop(identity)
            by_identity[alternate.casefold()] = {
                **existing,
                "xmla_hierarchy_unique_name": alternate,
                "display_name": (existing.get("display_name") or existing["name"]) + suffix,
            }
            existing = None
        if existing is not None:
            # Merge: keep the real dimension's identity, adopt the hierarchy
            # shape. dimension_id lets persona included_dimension_ids still
            # match; hierarchy_id/id lets included_hierarchy_ids match.
            merged = dict(existing)
            merged.update({
                "source": "hierarchy",
                "hierarchy_id": cube_hier["hierarchy_id"],
                "dimension_id": str(existing.get("id", "")),
                "id": cube_hier["id"] or str(existing.get("id", "")),
                "levels": cube_hier["levels"],
                "hierarchy_origin": ORIGIN_USER_DEFINED,
                "is_time_dim": cube_hier["is_time_dim"] or bool(existing.get("is_time_dim")),
                "dimension_kind": cube_hier["dimension_kind"] or existing.get("dimension_kind"),
                "calendar_type": (
                    cube_hier["calendar_type"] or existing.get("calendar_type")
                ),
                "is_default_time": cube_hier["is_default_time"],
                "display_name": (
                    existing.get("display_name") or cube_hier["display_name"]
                ),
                # Bug-6803: preserve the hierarchy's is_hidden flag on merge.
                "is_hidden": (
                    bool(existing.get("is_hidden")) or cube_hier["is_hidden"]
                ),
            })
            if not (existing.get("effective_description") or existing.get("description")):
                merged["description"] = cube_hier["description"]
            # A declared protocol identity belongs to the hierarchy; a same-named
            # dimension (for example a result-column alias) must not drop it.
            for field in ("xmla_dimension_unique_name", "xmla_hierarchy_unique_name"):
                if cube_hier.get(field):
                    merged[field] = cube_hier[field]
            by_identity[identity] = merged
        else:
            by_identity[identity] = cube_hier

    # Bug-6890: a date-embedded/time hierarchy materialises each grain level
    # as its own Dimension row (e.g. "Year (updated_at Calendar)"). Those rows
    # are the hierarchy's OWN levels — advertising them again as standalone
    # attribute hierarchies duplicated every calendar level in Excel's field
    # list. Drop a raw attribute dimension when a visible TIME hierarchy owns
    # it as a level key attribute. Scoped to time hierarchies only: for
    # regular hierarchies (e.g. category > product) the level attributes are
    # real model dimensions users legitimately browse flat. Execute metadata
    # is unaffected — it reads the raw dimension list, so hierarchy-level SQL
    # resolution still finds the grain columns.
    #
    # Bug-10608 / Bug-10628: the key attribute's NAME is only unique per table,
    # and a name never says what a field is. A raw dimension is a level's own
    # attribute only when its attribute id is one of the level keys' ids.
    covered_level_key_ids: set[str] = set()
    for hierarchy in hierarchy_defs:
        kind = str(hierarchy.get("dimension_kind") or "").strip().lower()
        if kind != "time" or bool(hierarchy.get("is_hidden", False)):
            continue
        for lvl in hierarchy.get("levels") or []:
            if not isinstance(lvl, dict):
                continue
            covered_level_key_ids.update(_level_key_ids(lvl))
    return [
        dimension for dimension in by_identity.values()
        if not covered_level_key_ids or dimension.get("source") == "hierarchy"
        or not _is_level_key_attribute(dimension, covered_level_key_ids)
    ]


__all__ = [
    "ORIGIN_USER_DEFINED",
    "ORIGIN_ATTRIBUTE",
    "STANDALONE_GROUP_NAME",
    "STANDALONE_GROUP_UNIQUE_NAME",
    "TIME_GROUP_NAME",
    "TIME_GROUP_UNIQUE_NAME",
    "is_time_group_member",
    "build_cube_dimensions",
    "hierarchy_origin_for",
    "is_standalone_attribute",
    "dimension_unique_name_for",
    "hierarchy_unique_name_for",
    "internal_hierarchy_unique_name_for",
]


import re



def _normalize_cube_timestamp(value: Any, *, preserve_fraction: bool = False) -> str:
    """Normalise a model refresh/schema timestamp to the CubeInfo string form.

    Accepts ISO-8601 (``2026-07-15T09:30:00`` / with fractional seconds / ``Z``)
    and returns ``YYYY-MM-DDTHH:MM:SS`` (xs:dateTime with the ``T`` separator).
    The XSD declares LastDataUpdate/LastSchemaUpdate as ``xs:dateTime``, so the
    ``T`` is required — MSOLAP rejects a space separator with a parse error.
    Tabular result cells can retain fractional seconds.
    Returns "" for an empty/unparseable value so the caller can fall back.
    """
    if not value:
        return ""
    s = str(value).strip()
    if not s:
        return ""
    cleaned = s.replace(" ", "T")
    if not preserve_fraction:
        cleaned = cleaned.split(".", 1)[0]
    # Drop any trailing timezone marker: a ``Z`` or a numeric ``+HH:MM`` /
    # ``-HH:MM`` offset (a TIMESTAMPTZ .isoformat() with zero microseconds yields
    # e.g. ``2026-07-01T08:30:00+00:00``). Only strip the offset AFTER the time,
    # never the date's own hyphens.
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1]
    else:
        _m = re.search(r'[+-]\d{2}:?\d{2}$', cleaned)
        if _m:
            cleaned = cleaned[:_m.start()]
    return cleaned.strip()


def schema_update_stamp(deployed_at: Any) -> str:
    """When the structure of a model last changed: its latest deployment.

    A client keeps the field list it has until this date is newer. The cube
    list and every result take it from here, so they cannot disagree.
    """
    return max(str(system_snapshot_get("xmla.metadata_modified_at")), _normalize_cube_timestamp(deployed_at))


def wire_hierarchy_map(
    dimensions_meta: list[dict[str, Any]] | None,
    hierarchy_defs: list[dict[str, Any]] | None,
) -> dict[str, str]:
    """Map INTERNAL ``[Name].[Name]`` hierarchy brackets to their WIRE form.

    Bug-9771. The field-list grouping puts standalone attributes under a shared
    ``[Dimensions]`` dimension node (and multi-level hierarchies under
    ``[Hierarchies]``), so their conformant wire hierarchy name is
    ``[Dimensions].[account_type]`` — see ``cube_model.hierarchy_unique_name_for``
    for why the previous ``[account_type].[account_type]`` broke Excel's field
    captions.

    Every parser, member builder and axis resolver in this module works in the
    INTERNAL form, so rather than reteaching ~10 bracket-parsing sites the
    grouped grammar, the translation happens once at the response boundary
    (outbound) and once on the incoming statement (inbound, in ``xmla_server``).
    Only entries whose wire form actually differs are returned, so an ungrouped
    field (the flat time dimensions) costs nothing and is left untouched.

    Fails LOUD. An earlier version swallowed exceptions and returned an empty
    map, which is the most dangerous possible behaviour here: DISCOVER would
    already have advertised the WIRE names while Execute silently fell back to
    INTERNAL ones, reproducing exactly the identity mismatch this bridge exists
    to remove — intermittently, with a 200 and no fault. A naming failure must
    surface as a fault, not as a subtly wrong response.
    """
    from src.dax.cube_model import build_cube_dimensions

    return wire_hierarchy_map_from_cube_dims(
        build_cube_dimensions(
            list(dimensions_meta or []), list(hierarchy_defs or []),
        )
    )


def wire_hierarchy_map_from_cube_dims(
    cube_dims: list[dict[str, Any]] | None,
) -> dict[str, str]:
    """Map legacy internal spellings using an already-built cube.

    Named-set discovery passes the same cube dimensions it advertises.
    Execute gives collisions distinct planner names before building its map.
    """
    out: dict[str, str] = {}
    seen_wire: dict[str, str] = {}
    for d in cube_dims or []:
        if not str(d.get("name") or "").strip():
            continue
        internal = internal_hierarchy_unique_name_for(d)
        wire = hierarchy_unique_name_for(d)
        # Two fields collapsing onto ONE wire identity would make the axis
        # ambiguous and silently mis-route members between them. Refuse.
        prior = seen_wire.get(wire)
        if prior is not None and prior != internal:
            raise ValueError(
                "Bug-9771: duplicate XMLA hierarchy identity "
                f"{wire!r} generated by both {prior!r} and {internal!r}. "
                "Two fields cannot share one hierarchy unique name."
            )
        seen_wire[wire] = internal
        if wire != internal:
            out[internal] = wire
    return out


def mdx_hierarchy_head(namespace: str, field: str) -> str:
    """The ``[namespace].[field]`` head of a hierarchy, brackets escaped."""
    return ".".join("[" + part.replace("]", "]]") + "]" for part in (namespace, field))


def rename_hierarchy_heads(
    text: str, references: Iterable[MdxReference], heads: Mapping[str, str],
) -> str:
    """Rename every hierarchy head the parser reads in *text* that *heads* maps.

    *heads* maps a case-folded ``[a].[b]`` head to its replacement. A head is
    the first two name segments of a reference, matched without letter case as
    MDX names are; text inside a string literal that is not MDX is never read,
    and a replacement inside a StrTo* string is escaped for that string. The
    inbound wire translation and the named-set rowset share this one rule.
    """
    replacements: dict[tuple[int, int], str] = {}
    for reference in references:
        segments = reference.node.segments
        if (
            len(segments) < 2
            or not all(segment.kind == "name" and segment.text for segment in segments[:2])
            or not segments[1].dotted
        ):
            continue
        target = heads.get(mdx_hierarchy_head(segments[0].text, segments[1].text).casefold())
        if target is not None:
            replacements[(segments[0].start, segments[1].end)] = encode_for_reference(target, reference)
    return _replace_spans(text, replacements)


def _replace_spans(text: str, replacements: Mapping[tuple[int, int], str]) -> str:
    for (start, end), target in sorted(replacements.items(), reverse=True):
        text = text[:start] + target + text[end:]
    return text


def qualify_hierarchy_names(
    text: str, references: Iterable[MdxReference], cube_dimensions: Iterable[dict[str, Any]],
    set_names: frozenset[str] = frozenset(), member_spans: frozenset[tuple[int, int]] = frozenset(),
) -> str:
    """Write a hierarchy named without its dimension by its unique name.

    ``[Geography Channel].[Country]`` -> ``[Hierarchies].[Geography Channel].[Country]``

    A name that is already a hierarchy's wire or internal head is kept, and so
    is a name no hierarchy has. *set_names* (case-folded) are named sets, which
    a name standing alone means first. At *member_spans* (spans in *text*) a
    member or set is read, where a hierarchy, by either name, is its default
    member, the All member. The All member written with its level,
    ``[(All)].[All]``, is written ``[All]``. Raises ``ValueError`` when several
    hierarchies have the name, and when a hierarchy's name follows a first part
    that names nothing in the model.
    """
    heads: set[str] = set()
    wires: dict[str, dict[str, None]] = {}
    namespaces = {
        name.casefold() for name in ("Measures", STANDALONE_GROUP_NAME, HIERARCHY_GROUP_NAME, TIME_GROUP_NAME)
    }
    for dimension in cube_dimensions:
        namespaces.add(str(dimension.get("model_hierarchy_name") or "").casefold())
        wire = hierarchy_unique_name_for(dimension)
        heads.update((wire.casefold(), internal_hierarchy_unique_name_for(dimension).casefold()))
        published = parse_mdx_expression(wire).nodes[0].segments[-1].text
        wires.setdefault(published.casefold(), {})[wire] = None
    all_member = synthetic_all_member_uname("")
    replacements: dict[tuple[int, int], str] = {}
    for reference in references:
        segments = reference.node.segments
        if not segments or segments[0].kind not in {"name", "ident"}:
            continue
        for level, member in pairwise(segments[1:]):
            if member.kind == "name" and (level.text.casefold(), member.text.casefold()) == ("(all)", "all"):
                replacements[(level.start, member.end)] = encode_for_reference("[All]", reference)
        name = segments[0].text
        is_member = (segments[0].start, segments[-1].end) in member_spans
        two_names = len(segments) > 1 and segments[1].kind == "name"
        if two_names and mdx_hierarchy_head(name, segments[1].text).casefold() in heads:
            if len(segments) == 2 and is_member:
                replacements[(segments[1].end, segments[1].end)] = encode_for_reference(all_member, reference)
            continue
        matches = list(wires.get(name.casefold(), ()))
        if not matches and two_names and name.casefold() not in namespaces:
            named = sorted(wires.get(segments[1].text.casefold(), ()))
            if named:
                raise ValueError(
                    f"The model has no hierarchy {mdx_hierarchy_head(name, segments[1].text)}. "
                    f"Write {' or '.join(named)}."
                )
        if not matches or (not two_names and name.casefold() in set_names):
            continue
        if len(matches) > 1:
            raise ValueError(
                f"The name [{name.replace(']', ']]')}] matches several hierarchies: "
                f"{', '.join(sorted(matches))}. Write the full name of the one you mean."
            )
        full = matches[0]
        if len(segments) == 1 and is_member:
            full += all_member
        replacements[(segments[0].start, segments[0].end)] = encode_for_reference(full, reference)
    return _replace_spans(text, replacements)
